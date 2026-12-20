"""主 TUI 流程：欢迎 → 网络向导 → 硬件检测 → 准备 VM → 全屏启动。"""

from __future__ import annotations

import curses
import os
import shutil
import time

from . import hwdetect, netwizard, tui, vmm
from .netwizard import run_cmd
from .paths import Paths
from .store import Store

ENTER_KEYS = ("\n", "\r", curses.KEY_ENTER)


def run_tui() -> None:
    paths = Paths()
    store = Store(paths.wifi_json, paths.state_json)
    curses.wrapper(_main, paths, store)


def _splash(ui: tui.UI, paths: Paths) -> bool:
    """返回 False 表示用户要求退出。"""
    art = [
        "╭──────────────────────────────────────────────────────────────╮",
        "│                                                              │",
        "│                  M A C 2 G O   ·   macOS                     │",
        "│                                                              │",
        "│          让任何电脑用上 macOS · 随身 Linux-To-Go             │",
        "│                                                              │",
        "╰──────────────────────────────────────────────────────────────╯",
    ]
    y = ui._header("", "欢迎")
    bottom = ui._footer("Enter 开始   Q 退出到终端")
    h, w = ui.size()
    maxw = max(20, w - 2)
    row = y + 1
    for line in art:
        if row >= bottom:
            break
        ui.center(row, tui.truncate(line, maxw), ui.color(tui.C_ACCENT, curses.A_BOLD))
        row += 1
    row += 1
    if paths.persistent:
        persist_line = f"持久化目录 {paths.data_dir}：已就绪 ✔（WiFi 配置与 macOS 磁盘保存在启动分区）"
        persist_pair = tui.C_OK
    else:
        persist_line = paths.note or "当前为临时目录，配置不会保存"
        persist_pair = tui.C_WARN
    for text, pair in [
        (persist_line, persist_pair),
        (paths.storage_note, tui.C_OK if paths.shared_dir is not None else tui.C_DIM),
        ("", 0),
        ("流程：网络设置 → 硬件检测 → 准备并全屏启动 macOS", 0),
        ("进入 macOS 后，按 Ctrl + Win + Alt + Shift 可随时切回 Linux 终端（tty2）", tui.C_DIM),
    ]:
        for part in tui.wrap(text, maxw):
            if row >= bottom:
                break
            ui.center(row, part, ui.color(pair))
            row += 1
    ui.refresh()
    key = ui.wait_key(-1)
    return key not in ("q", "Q", "\x1b")


def _format_hw_lines(hw: dict) -> list[tuple[str, int]]:
    lines: list[tuple[str, int]] = []
    if hw["gpus"]:
        for g in hw["gpus"]:
            tags = []
            if g.boot_vga:
                tags.append("主显示")
            if g.driver:
                tags.append(f"驱动 {g.driver}")
            if g.vulkan_icd:
                tags.append("Vulkan")
            if g.vendor == 0x1002 and not g.boot_vga:
                tags.append("AMD 独显")
            lines.append((f"GPU：{g.label}   " + (" · ".join(tags) if tags else ""), 0))
    else:
        lines.append(("未检测到 DRM 显卡（可能缺少显卡驱动）", tui.C_WARN))
    for item in hw["rc_gpus"]:
        mark = "CPU 软件渲染" if item["is_cpu"] else "硬件加速"
        lines.append((f"Vulkan：{item['name']}  [{mark}]", tui.C_DIM))
    if not hw["rc_gpus"]:
        lines.append(("Vulkan：未发现可用驱动（vGPU 可能无法启动）", tui.C_WARN))
    lines.append(("", 0))
    lines.append((f"IOMMU：{'已启用' if hw['iommu'] else '未启用'}    "
                  f"vfio-pci：{'可用' if hw['vfio'] else '不可用'}    "
                  f"屏幕分辨率：{hw['resolution']}", tui.C_DIM))
    lines.append(("", 0))
    if hw["mode"] == "passthrough":
        lines.append((f"建议模式：GPU 直通（vfio-pci） — {hw['mode_reason']}", tui.C_OK))
    else:
        lines.append(("采用模式：Reims vGPU（Metal → Vulkan）", tui.C_OK))
        if hw["mode_reason"] and not hw["mode_reason"].startswith("使用 Reims vGPU"):
            lines.append((hw["mode_reason"], tui.C_OK))
        if hw["passthrough_reason"]:
            lines.append((f"未启用直通的原因：{hw['passthrough_reason']}", tui.C_DIM))
        if hw["llvmpipe_only"]:
            lines.append(("警告：只检测到 llvmpipe 软件渲染，vGPU 性能可能非常慢", tui.C_WARN))
    return lines


def _hw_page(ui: tui.UI, paths: Paths) -> tuple[str, str, str] | None:
    """显示硬件检测结果，返回 (mode, resolution, gpu_pci) 或 None（用户退出）。"""
    while True:
        hw = hwdetect.detect(paths)
        lines = _format_hw_lines(hw)
        hints = "Enter 继续"
        if hw["passthrough_gpu"] is not None:
            hints += "   M 切换 直通/vGPU"
        hints += "   Q 退出到终端"
        key = ui.info_page("2/3 硬件", "硬件检测结果", lines, hints=hints)
        if key in ENTER_KEYS:
            gpu_pci = ""
            if hw["mode"] == "passthrough" and hw["passthrough_gpu"] is not None:
                gpu_pci = hw["passthrough_gpu"].pci
            return hw["mode"], hw["resolution"], gpu_pci
        if key in ("m", "M") and hw["passthrough_gpu"] is not None:
            current = hw["mode"]
            os.environ["MAC2GO_FORCE_MODE"] = "vgpu" if current == "passthrough" else "passthrough"
            continue
        if key in ("q", "Q", "\x1b"):
            return None


def _vm_state_lines(state: vmm.VmState, paths: Paths) -> list[tuple[str, int]]:
    if state.kind in ("installed", "installer", "importable"):
        tone = tui.C_OK
    elif state.kind == "orphan":
        tone = tui.C_ERR
    else:
        tone = tui.C_WARN  # fresh / stale
    lines: list[tuple[str, int]] = [
        (f"持久分区：{paths.data_dir}", tui.C_DIM),
        ("", 0),
        (state.detail, tone),
        ("", 0),
    ]
    if state.kind in ("installed", "installer", "importable"):
        lines.append(("→ 直接由 OpenCore 启动 macOS（不下载恢复镜像、不重建磁盘）", tui.C_OK))
    elif state.kind in ("fresh", "stale"):
        lines += [
            ("→ 首次安装流程：下载恢复镜像 → 创建 OpenCore 与虚拟磁盘 → 启动进入恢复界面", 0),
            ("→ 进入恢复界面后：用磁盘工具抹掉磁盘，再选择重装 macOS", tui.C_DIM),
            ("→ 需要联网下载约 1 GB 的恢复镜像", tui.C_DIM),
        ]
    return lines


def _tui_log(paths: Paths, msg: str) -> None:
    """向导关键节点日志（同步写），排查“怎么回到 shell 了”这类问题用。"""
    try:
        import os as _os
        line = f"{time.strftime('%F %T')} {msg}\n".encode("utf-8", errors="replace")
        fd = _os.open(str(paths.logs_dir / "tui.log"),
                      _os.O_WRONLY | _os.O_CREAT | _os.O_APPEND | getattr(_os, "O_SYNC", 0), 0o644)
        try:
            _os.write(fd, line)
        finally:
            _os.close(fd)
    except OSError:
        pass


def _quit(ui: tui.UI) -> None:
    """退出 TUI：关闭 foot 后让 sway 也退出，回到 tty 登录 shell。"""
    if os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
        run_cmd(["swaymsg", "exit"], timeout=10)


def _hw_choice(hw: dict) -> tuple[str, str, str]:
    """按当前硬件自动给出 (mode, resolution, gpu_pci)；换电脑时会自动适配。"""
    mode = str(hw["mode"])
    resolution = str(hw["resolution"])
    gpu = hw.get("passthrough_gpu")
    gpu_pci = gpu.pci if mode == "passthrough" and gpu is not None else ""
    return mode, resolution, gpu_pci


def _wifi_current(iface: str) -> str:
    """当前网卡上已激活的 WiFi 名称（NetworkManager active connection）。"""
    rc, out = netwizard.nm_run(["-t", "-f", "NAME,DEVICE,TYPE", "connection", "show", "--active"], timeout=8)
    if rc != 0:
        return ""
    for line in out.splitlines():
        f = netwizard.terse_split(line)
        if len(f) >= 3 and f[1] == iface and f[2].startswith("802-11-wireless"):
            return f[0]
    return ""


def _log_auto_net(msg: str) -> None:
    try:
        import os as _os
        d = Paths().logs_dir
        d.mkdir(parents=True, exist_ok=True)
        line = f"{time.strftime('%F %T')} {msg}\n".encode("utf-8", errors="replace")
        fd = _os.open(str(d / "net.log"), _os.O_WRONLY | _os.O_CREAT | _os.O_APPEND | getattr(_os, "O_SYNC", 0), 0o644)
        try:
            _os.write(fd, line)
        finally:
            _os.close(fd)
    except OSError:
        pass


def _fast_net(ui: tui.UI, store: Store) -> netwizard.NetResult:
    """省按键联网：已有连接直接用；有线自动连；已保存 WiFi 自动连；都不行才弹 WiFi 选择。"""
    if not netwizard.has_nmcli():
        return netwizard.NetResult("none")
    ifaces = netwizard.classify_interfaces()
    wired_up = [w for w in ifaces["wired"] if w["carrier"]]
    if wired_up:
        iface = wired_up[0]["name"]
        if netwizard.ipv4_of(iface):
            _log_auto_net(f"网络：有线 {iface} 已联网")
            return netwizard.NetResult("wired", iface, online=netwizard.is_online())
        ui.busy("启动 macOS", "连接网络", f"检测到有线网络 {iface}，正在连接…")
        ok, msg = netwizard.connect_wired(iface, timeout=12)
        _log_auto_net(f"自动网络（有线 {iface}）：{ok} {msg}")
        if ok:
            return netwizard.NetResult("wired", iface, online=netwizard.is_online(), detail=msg)
    wifi_names = [w["name"] for w in ifaces["wireless"]]
    if wifi_names:
        iface = wifi_names[0]
        cur = _wifi_current(iface)
        if cur and netwizard.ipv4_of(iface):
            _log_auto_net(f"网络：WiFi {cur} 已连接")
            return netwizard.NetResult("wifi", iface, cur, online=netwizard.is_online())
        # 先快速看附近有哪些网络：不在范围内的已保存 WiFi 直接跳过，避免白等超时
        scanned, _err = netwizard.scan_wifi(iface, timeout=12)
        visible = {n["ssid"] for n in scanned}
        tried = 0
        for entry in store.wifi_entries():
            ssid = str(entry.get("ssid") or "")
            if not ssid:
                continue
            if visible and not bool(entry.get("hidden", False)) and ssid not in visible:
                continue
            if tried >= 2:
                break
            tried += 1
            saved_iface = str(entry.get("iface") or "")
            use_iface = saved_iface if saved_iface in wifi_names else iface
            ui.busy("启动 macOS", "连接网络", f"正在连接已保存的 WiFi：{ssid}…")
            ok, msg = netwizard.connect_wifi(
                use_iface, ssid, entry.get("psk") or None,
                hidden=bool(entry.get("hidden", False)), timeout=12,
            )
            _log_auto_net(f"自动网络（WiFi {ssid}）：{ok} {msg}")
            if ok:
                store.save_wifi(ssid, entry.get("psk") or "", hidden=bool(entry.get("hidden", False)),
                                security=str(entry.get("security") or ""), iface=use_iface)
                return netwizard.NetResult("wifi", use_iface, ssid, netwizard.is_online(), msg)
        _log_auto_net("已保存 WiFi 都不可用，弹出 WiFi 选择")
        return netwizard.wifi_picker(ui, store, iface)
    return netwizard.NetResult("none")


def _fast_boot(ui: tui.UI, paths: Paths, store: Store, vm_state: vmm.VmState, hw: dict) -> None:
    """无按键主流程：KVM 检查 → 自动/最少交互联网 → ensure_vm → 直接全屏启动。"""
    mode, resolution, gpu_pci = _hw_choice(hw)
    while True:
        kvm_ok, kvm_msg = vmm.host_prepare(paths)
        if kvm_ok:
            break
        key = ui.info_page("虚拟机", "KVM 不可用", [
            (kvm_msg, tui.C_ERR),
            ("", 0),
            ("没有硬件虚拟化加速，macOS 虚拟机无法启动。", 0),
            ("请在 BIOS 里开启 AMD SVM / Intel VT-x，然后重启再试。", tui.C_DIM),
        ], hints="R 重新检测   Q 退出到终端")
        if key not in ("r", "R"):
            _quit(ui)
            return
    _tui_log(paths, f"快速流程：开始联网（mode={mode}, 分辨率={resolution}, vm_state={vm_state.kind}）")
    net = _fast_net(ui, store)
    if net.kind == "wired":
        store.update_state(last_net="wired", last_iface=net.iface)
    elif net.kind == "wifi":
        store.update_state(last_net="wifi", last_iface=net.iface, last_ssid=net.ssid)
    else:
        store.update_state(last_net="none")
    while True:
        ok, msg = vmm.ensure_vm(ui, paths, mode, resolution)
        if ok:
            _tui_log(paths, "ensure_vm 成功")
            break
        key = ui.info_page("准备失败", "准备 macOS 虚拟机失败", [
            ("准备 macOS 虚拟机失败：", tui.C_ERR),
            (msg, 0),
            ("", 0),
            (f"详细日志目录：{paths.logs_dir}", tui.C_DIM),
            ("如果是首次运行，需要联网才能向 Apple 下载恢复镜像。", tui.C_DIM),
        ], hints="R 重试   N 重新选择网络   Q 退出到终端")
        if key in ("n", "N"):
            net = _fast_net(ui, store)
            if net.kind == "wired":
                store.update_state(last_net="wired", last_iface=net.iface)
            elif net.kind == "wifi":
                store.update_state(last_net="wifi", last_iface=net.iface, last_ssid=net.ssid)
            else:
                store.update_state(last_net="none")
            continue
        if key not in ("r", "R"):
            _quit(ui)
            return
    payload = {
        "mode": mode,
        "resolution": resolution,
        "gpu_pci": gpu_pci,
        "net": net.kind,
        "iface": net.iface,
        "ssid": net.ssid,
    }
    vmm.write_launch(payload)
    store.update_state(last_mode=mode, last_resolution=resolution, last_gpu_pci=gpu_pci)
    _tui_log(paths, f"启动 macOS：mode={mode} 分辨率={resolution} 网络={net.kind}")
    ui.busy("启动 macOS", "启动 macOS", "正在把画面切到 macOS 全屏窗口…")
    vmm.spawn_vm(paths)
    time.sleep(0.6)


def _main(stdscr, paths: Paths, store: Store) -> None:
    ui = tui.UI(stdscr)
    try:
        if os.environ.get("MAC2GO_WIZARD") != "1":
            vm_now = vmm.inspect_vm(paths)
            hw_now = hwdetect.detect(paths)
            st = store.state()
            configured = (
                vm_now.kind in ("installed", "installer", "importable")
                and bool(st.get("last_mode")) and bool(st.get("last_resolution"))
            )
            mode, resolution, _gpu = _hw_choice(hw_now)
            mode_label = "GPU 直通（vfio-pci）" if mode == "passthrough" else "Reims vGPU"
            lines: list[tuple[str, int]] = []
            if configured:
                lines.append(("检测到已配置好的 macOS，马上自动启动", tui.C_OK))
                lines.append((vm_now.detail, 0))
            else:
                lines.append(("首次使用：接下来只需选择网络，其余全自动", tui.C_OK))
                lines.append(("偏好（网络、模式、分辨率）会写入移动硬盘，下次开机只会在换网络时询问", tui.C_DIM))
            lines += [
                ("", 0),
                (f"硬件：{mode_label} · 分辨率 {resolution}（换电脑会自动适配）", 0),
            ]
            if configured:
                if st.get("last_net") == "wifi":
                    lines.append((f"网络：自动连接已保存的 WiFi「{st.get('last_ssid','')}」，不可用时再弹出选择", 0))
                elif st.get("last_net") == "wired":
                    lines.append(("网络：优先自动使用有线，否则自动连已保存 WiFi", 0))
            if vm_now.kind in ("fresh", "installer") or not configured:
                lines.append(("提示：进入 Recovery 后先用磁盘工具抹掉虚拟磁盘（APFS/GUID），再重新安装 macOS", tui.C_DIM))
            lines.append(("无需按 Enter；2 秒内按任意键才进入完整设置向导", tui.C_DIM))
            key = ui.info_page("自动启动" if configured else "欢迎", "Mac2Go", lines,
                               hints="2 秒后自动继续…", timeout_ms=2000)
            if key is None:
                _tui_log(paths, "进入快速流程")
                _fast_boot(ui, paths, store, vm_now, hw_now)
                return
            _tui_log(paths, f"欢迎页按键 {key!r}，进入完整设置向导")
        if not _splash(ui, paths):
            _quit(ui)
            return

        net = netwizard.run(ui, store, paths)
        if net.kind == "wired":
            store.update_state(last_net="wired", last_iface=net.iface)
        elif net.kind == "wifi":
            store.update_state(last_net="wifi", last_iface=net.iface, last_ssid=net.ssid)
        else:
            store.update_state(last_net="none")

        hw = _hw_page(ui, paths)
        if hw is None:
            _quit(ui)
            return
        mode, resolution, gpu_pci = hw

        while True:
            kvm_ok, kvm_msg = vmm.host_prepare(paths)
            if kvm_ok:
                break
            key = ui.info_page("3/3 虚拟机", "KVM 不可用", [
                (kvm_msg, tui.C_ERR),
                ("", 0),
                ("没有硬件虚拟化加速，macOS 虚拟机无法启动。", 0),
                ("请在 BIOS 里开启 AMD SVM / Intel VT-x，然后重启再试。", tui.C_DIM),
                (f"如果只是想在软件模拟下测试，可运行：MAC2GO_DEBUG=1 mac2go", tui.C_DIM),
            ], hints="R 重新检测   Q 退出到终端")
            if key not in ("r", "R"):
                _quit(ui)
                return

        # 检查启动分区上是否已有装好的 macOS 虚拟磁盘：有 → 直接 OpenCore 启动；没有 → 下载/创建/安装
        vm_state = vmm.inspect_vm(paths)
        key = ui.info_page("3/3 虚拟机", "检测 macOS 虚拟磁盘", _vm_state_lines(vm_state, paths),
                           hints="Enter 继续   Q 退出到终端")
        if key in ("q", "Q", "\x1b"):
            _quit(ui)
            return

        while True:
            ok, msg = vmm.ensure_vm(ui, paths, mode, resolution)
            if ok:
                _tui_log(paths, "ensure_vm 成功")
                break
            key = ui.info_page("3/3 虚拟机", "准备 macOS 虚拟机失败", [
                ("准备 macOS 虚拟机失败：", tui.C_ERR),
                (msg, 0),
                ("", 0),
                (f"详细日志目录：{paths.logs_dir}", tui.C_DIM),
                ("如果是首次运行，需要联网才能向 Apple 下载恢复镜像。", tui.C_DIM),
            ], hints="R 重试   Q 退出到终端")
            if key not in ("r", "R"):
                _quit(ui)
                return

        payload = {
            "mode": mode,
            "resolution": resolution,
            "gpu_pci": gpu_pci,
            "net": net.kind,
            "iface": net.iface,
            "ssid": net.ssid,
        }
        vmm.write_launch(payload)
        store.update_state(last_mode=mode, last_resolution=resolution, last_gpu_pci=gpu_pci)

        msg_lines = msg.splitlines()
        lines = [
            ("即将全屏启动 macOS 虚拟机", tui.C_OK),
            (f"模式：{'GPU 直通（vfio-pci，实验性）' if mode == 'passthrough' else 'Reims vGPU（Metal → Vulkan）'}", 0),
            (f"分辨率：{resolution}（无边框全屏）", 0),
            (msg_lines[0] if msg_lines else "", 0),
            (msg_lines[1] if len(msg_lines) > 1 else "", tui.C_DIM),
            ("", 0),
            ("启动后：", tui.C_ACCENT),
            ("  · 鼠标点击画面即可把键盘交给 macOS", 0),
            ("  · 按 Ctrl + Win + Alt + Shift 随时切回 Linux 终端（tty2）", 0),
            ("  · 在终端里输入 mac2go back 可回到 macOS，mac2go stop 可强制关机", 0),
        ]
        if vm_state.kind in ("fresh", "installer"):
            lines.append(("  · 首次/安装阶段：在恢复界面用磁盘工具抹掉磁盘，再重装 macOS；装完在终端执行 reims-ctl eject mac", tui.C_DIM))
        _tui_log(paths, f"显示「准备启动」页（mode={mode}, vm_state={vm_state.kind}）")
        key = ui.info_page("3/3 虚拟机", "准备启动", lines,
                           hints="Enter 立即启动   Q 退出到终端")
        _tui_log(paths, f"「准备启动」页按键: {key!r}")
        if key in ("q", "Q", "\x1b"):
            _tui_log(paths, "用户选择退出到终端（Q/Esc）")
            _quit(ui)
            return

        ui.busy("3/3 虚拟机", "启动 macOS", "正在把画面切到 macOS 全屏窗口…")
        vmm.spawn_vm(paths)
        _tui_log(paths, "spawn_vm 已调用，等待 vm-run 接管")
        time.sleep(0.6)
        # _main 返回后 curses 结束 → foot 关闭 → 只剩 QEMU 无边框窗口铺满屏幕
    except KeyboardInterrupt:
        _quit(ui)
    except curses.error:
        _quit(ui)
