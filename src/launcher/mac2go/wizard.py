"""主 TUI 流程：欢迎 → 网络向导 → 硬件检测 → 准备 VM → 全屏启动。"""

from __future__ import annotations

import curses
import json
import os
import shutil
import time

from . import hwdetect, netwizard, tscfix, tui, vmm
from .netwizard import run_cmd
from .paths import Paths
from .store import Store

ENTER_KEYS = ("\n", "\r", curses.KEY_ENTER)


def run_tui() -> None:
    paths = Paths()
    store = Store(paths.wifi_json, paths.state_json, paths.preferences_json)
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


def _pref_valid(pref, store: Store) -> tuple[bool, str]:
    """偏好文件存在且字段完整、有意义才允许自动启动。"""
    if not isinstance(pref, dict):
        return False, "未找到偏好文件 preferences.json"
    if pref.get("auto_start") is not True:
        return False, "偏好里自动启动已关闭"
    net = pref.get("net")
    if not isinstance(net, dict):
        return False, "偏好缺少网络配置"
    kind = net.get("kind")
    if kind not in ("wired", "wifi", "none"):
        return False, "偏好里的网络类型无效"
    if kind == "wifi":
        ssid = str(net.get("ssid") or "")
        if not ssid:
            return False, "偏好 WiFi 缺少 SSID"
        if ssid not in store.wifi_map():
            return False, f"偏好 WiFi「{ssid}」没有保存密码"
    if pref.get("mode") not in ("vgpu", "passthrough"):
        return False, "偏好缺少有效的显卡模式"
    res = str(pref.get("resolution") or "")
    parts = res.split("x")
    if len(parts) != 2 or not all(p.isdigit() and int(p) > 0 for p in parts):
        return False, "偏好缺少有效分辨率"
    return True, ""


def _make_pref(net: netwizard.NetResult, mode: str, resolution: str, gpu_pci: str) -> dict:
    return {
        "version": 1,
        "auto_start": True,
        "net": {
            "kind": net.kind,
            "iface": net.iface,
            "ssid": net.ssid if net.kind == "wifi" else "",
        },
        "mode": mode,
        "resolution": resolution,
        "gpu_pci": gpu_pci,
    }


def _wired_auto(ui: tui.UI, ifaces: dict, label: str = "自动网络") -> netwizard.NetResult | None:
    """有网线（carrier）就自动用有线联网；没有或失败返回 None。"""
    wired_up = [w for w in ifaces["wired"] if w["carrier"]]
    if not wired_up:
        return None
    iface = wired_up[0]["name"]
    if netwizard.ipv4_of(iface):
        _log_auto_net(f"{label}：有线 {iface} 已联网")
        return netwizard.NetResult("wired", iface, online=netwizard.is_online())
    ui.busy("启动 macOS", "连接网络", f"检测到有线网络 {iface}，正在连接…")
    ok, msg = netwizard.connect_wired(iface, timeout=12)
    _log_auto_net(f"{label}（有线 {iface}）：{ok} {msg}")
    if ok:
        return netwizard.NetResult("wired", iface, online=netwizard.is_online(), detail=msg)
    return None


def _wifi_connect_entry(ui: tui.UI, store: Store, entry: dict, iface: str,
                        wifi_names: list[str], timeout: float = 25) -> netwizard.NetResult | None:
    ssid = str(entry.get("ssid") or "")
    if not ssid:
        return None
    hidden = bool(entry.get("hidden", False))
    saved_iface = str(entry.get("iface") or "")
    use_iface = saved_iface if saved_iface in wifi_names else iface
    ui.busy("启动 macOS", "连接网络", f"正在连接已保存的 WiFi：{ssid}…")
    ok, msg = netwizard.connect_wifi(use_iface, ssid, entry.get("psk") or None,
                                     hidden=hidden, timeout=timeout)
    if not ok and "密码错误" not in msg:
        _log_auto_net(f"自动网络（WiFi {ssid}）首次连接失败，重试一次：{msg}")
        ui.busy("启动 macOS", "连接网络", f"正在重试连接 WiFi：{ssid}…")
        ok, msg = netwizard.connect_wifi(use_iface, ssid, entry.get("psk") or None,
                                         hidden=hidden, timeout=timeout)
    _log_auto_net(f"自动网络（WiFi {ssid}）：{ok} {msg}")
    if ok:
        store.save_wifi(ssid, entry.get("psk") or "", hidden=hidden,
                        security=str(entry.get("security") or ""), iface=use_iface)
        return netwizard.NetResult("wifi", use_iface, ssid, netwizard.is_online(), msg)
    return None


def _wifi_pref_auto(ui: tui.UI, store: Store, pref_net: dict, ifaces: dict) -> netwizard.NetResult | None:
    """按偏好 WiFi 自动联网：先扫描，找到偏好 SSID 才连接；不在范围/连不上返回 None。"""
    wifi_names = [w["name"] for w in ifaces["wireless"]]
    if not wifi_names:
        return None
    iface = wifi_names[0]
    cur = _wifi_current(iface)
    if cur and netwizard.ipv4_of(iface):
        _log_auto_net(f"自动网络：WiFi {cur} 已连接")
        return netwizard.NetResult("wifi", iface, cur, online=netwizard.is_online())
    pref_ssid = str(pref_net.get("ssid") or "")
    if not pref_ssid:
        return None
    saved = store.wifi_map()
    entry = saved.get(pref_ssid)
    ui.busy("启动 macOS", "扫描 WiFi", f"正在扫描并查找偏好 WiFi：{pref_ssid}…")
    scanned, err = netwizard.scan_wifi_retry(iface, attempts=3, timeout=22)
    visible = {n["ssid"] for n in scanned}
    _log_auto_net(f"偏好 WiFi 扫描完成：发现 {len(scanned)} 个网络，偏好「{pref_ssid}」"
                  f"{'可见' if pref_ssid in visible else '不可见'}，err={err!r}")
    if entry is not None:
        hidden = bool(entry.get("hidden", False))
        if pref_ssid not in visible and not hidden:
            if not scanned:
                # 扫描没有任何结果（冷启动/扫描失败）：直接用已保存凭据尝试连接一次
                _log_auto_net(f"扫描无结果，直接尝试连接偏好 WiFi {pref_ssid}")
                return _wifi_connect_entry(ui, store, entry, iface, wifi_names, timeout=25)
            _log_auto_net(f"偏好 WiFi {pref_ssid} 不在扫描结果中")
            return None
        return _wifi_connect_entry(ui, store, entry, iface, wifi_names, timeout=25)
    if pref_ssid in visible:
        # wifi.json 里没密码（可能只在 NetworkManager 里有配置）：尝试用现有配置连接
        return _wifi_connect_entry(ui, store, {"ssid": pref_ssid}, iface, wifi_names, timeout=25)
    _log_auto_net(f"偏好 WiFi {pref_ssid} 不在扫描结果中")
    return None


def _wifi_any_auto(ui: tui.UI, store: Store, ifaces: dict, prefer_ssid: str = "") -> netwizard.NetResult | None:
    """自动尝试已保存且可见的 WiFi（偏好 SSID 优先，最多尝试 2 个）。"""
    wifi_names = [w["name"] for w in ifaces["wireless"]]
    if not wifi_names:
        return None
    iface = wifi_names[0]
    cur = _wifi_current(iface)
    if cur and netwizard.ipv4_of(iface):
        _log_auto_net(f"自动网络：WiFi {cur} 已连接")
        return netwizard.NetResult("wifi", iface, cur, online=netwizard.is_online())
    scanned, _err = netwizard.scan_wifi_retry(iface, attempts=2, timeout=20)
    visible = {n["ssid"] for n in scanned}
    entries = sorted(store.wifi_entries(), key=lambda e: (0 if e.get("ssid") == prefer_ssid else 1))
    tried = 0
    for entry in entries:
        ssid = str(entry.get("ssid") or "")
        if not ssid:
            continue
        if not bool(entry.get("hidden", False)) and ssid not in visible:
            continue
        if tried >= 2:
            break
        tried += 1
        net = _wifi_connect_entry(ui, store, entry, iface, wifi_names)
        if net:
            return net
    return None


def _ask_net(ui: tui.UI, store: Store, ifaces: dict, require_net: bool,
             reason: str = "") -> netwizard.NetResult | None:
    """自动联网失败后询问用户：有线不行就弹 WiFi 选择；返回 None 表示用户退出。"""
    while True:
        net = _wired_auto(ui, ifaces, "自动网络（有线）")
        if net:
            return net
        wifi_names = [w["name"] for w in ifaces["wireless"]]
        if wifi_names:
            _log_auto_net("弹出 WiFi 选择" + (f"（{reason}）" if reason else ""))
            net = netwizard.wifi_picker(ui, store, wifi_names[0])
            if net.kind != "none":
                return net
            if not require_net:
                return net
        if not require_net:
            return netwizard.NetResult("none")
        lines: list[tuple[str, int]] = []
        if reason:
            lines.append((reason, tui.C_WARN))
            lines.append(("", 0))
        lines += [
            ("当前处于 macOS 安装阶段，必须联网才能继续下载/安装。", tui.C_ERR),
            ("", 0),
            ("请插上网线，或选择可用的 WiFi。", 0),
        ]
        key = ui.info_page("网络", "安装阶段必须联网", lines, hints="Enter 重新检测   Q 退出到终端")
        if key in ("q", "Q", "\x1b"):
            return None
        ifaces = netwizard.classify_interfaces()


def _pref_net_flow(ui: tui.UI, store: Store, pref: dict, require_net: bool) -> netwizard.NetResult | None:
    """按偏好联网。返回 None 表示在“安装阶段必须联网”页面用户选择退出。"""
    pref_net = pref.get("net") if isinstance(pref.get("net"), dict) else {}
    kind = pref_net.get("kind", "none")
    if kind not in ("wired", "wifi", "none"):
        kind = "none"
    if not netwizard.has_nmcli():
        if not require_net:
            return netwizard.NetResult("none")
        while True:
            key = ui.info_page("网络", "安装阶段必须联网", [
                ("系统中找不到 nmcli，无法管理网络。", tui.C_ERR),
                ("当前处于 macOS 安装阶段，必须联网才能继续。", 0),
            ], hints="R 重试   Q 退出到终端")
            if key in ("q", "Q", "\x1b"):
                return None
            if netwizard.has_nmcli():
                break
    ifaces = netwizard.classify_interfaces()
    if kind == "wired":
        net = _wired_auto(ui, ifaces, "自动网络（偏好：有线）")
        if net:
            return net
        _log_auto_net("偏好有线不可用，尝试已保存 WiFi")
        net = _wifi_any_auto(ui, store, ifaces, prefer_ssid=str(pref_net.get("ssid") or ""))
        if net:
            return net
        if require_net:
            return _ask_net(ui, store, ifaces, True, "偏好有线不可用")
        _log_auto_net("偏好有线/无线均不可用，已安装系统离线启动")
        return netwizard.NetResult("none")
    if kind == "wifi":
        net = _wifi_pref_auto(ui, store, pref_net, ifaces)
        if net:
            return net
        # 偏好 WiFi 没搜到/连不上：有网线就自动切有线
        net = _wired_auto(ui, ifaces, "偏好 WiFi 不可用，自动切有线")
        if net:
            return net
        _log_auto_net("偏好 WiFi 不可用且没有可用的有线网络")
        return _ask_net(ui, store, ifaces, require_net, "偏好 WiFi 不在范围内或无法连接，且没有插网线")
    # 偏好不自动联网
    if require_net:
        return _ask_net(ui, store, ifaces, True, "偏好未指定网络")
    return netwizard.NetResult("none")


def _sway_con_windows() -> list[tuple[str, str]]:
    """返回 sway 窗口树里所有普通窗口的 (app_id, name)。"""
    if not (os.environ.get("SWAYSOCK") and shutil.which("swaymsg")):
        return []
    rc, out = run_cmd(["swaymsg", "-t", "get_tree", "-r"], timeout=3)
    if rc != 0 or not out:
        return []
    try:
        tree = json.loads(out)
    except ValueError:
        return []
    wins: list[tuple[str, str]] = []

    def walk(n) -> None:
        if not isinstance(n, dict):
            return
        if n.get("type") == "con":
            aid = str(n.get("app_id") or "").strip()
            name = str(n.get("name") or "").strip()
            if aid or name:
                wins.append((aid, name))
        for key in ("nodes", "floating_nodes"):
            for c in n.get(key) or []:
                walk(c)

    walk(tree)
    return wins


def _qemu_window_visible() -> bool:
    """sway 窗口树里是否已经出现 QEMU 窗口（除启动向导终端外的窗口）。"""
    for aid, name in _sway_con_windows():
        al, nl = aid.lower(), name.lower()
        if al in ("foot", "mac2go-tui"):
            continue
        if "qemu" in al or "reims" in al or "qemu" in nl or "reims" in nl or "macos" in nl:
            return True
        # 非启动向导终端的任何普通窗口都视为 QEMU 窗口（reims-vgpu 窗口的 app_id/标题不固定）
        if aid or name:
            return True
    return False


def _wait_qemu_window(ui: tui.UI, paths: Paths, timeout: float = 90.0) -> None:
    """保持 TUI 的“正在启动”画面，直到 QEMU 窗口出现再关闭终端，避免长黑屏空档。"""
    spins = "◐◓◑◒"
    t0 = time.monotonic()
    i = 0
    last_report = 0.0
    while time.monotonic() - t0 < timeout:
        if _qemu_window_visible():
            _tui_log(paths, f"检测到 QEMU 窗口（等待 {time.monotonic() - t0:.1f}s），关闭启动向导终端")
            return
        i += 1
        try:
            ui.busy("启动 macOS", "启动 macOS",
                    f"正在启动 macOS 虚拟机（Reims vGPU 准备约 20–40 秒）{spins[i % len(spins)]}…")
        except curses.error:
            pass
        elapsed = time.monotonic() - t0
        if elapsed - last_report >= 15:
            last_report = elapsed
            _tui_log(paths, f"等待 QEMU 窗口 {elapsed:.0f}s：当前 sway 窗口={_sway_con_windows()}")
        time.sleep(0.3)
    _tui_log(paths, f"等待 QEMU 窗口超时（{timeout:.0f}s），关闭启动向导终端；sway 窗口={_sway_con_windows()}")


def _fast_boot(ui: tui.UI, paths: Paths, store: Store, vm_state: vmm.VmState,
               hw: dict, pref: dict) -> None:
    """有有效偏好时的无按键主流程：换电脑自动适配 → KVM 检查 → 按偏好联网 → ensure_vm → 全屏启动。"""
    mode, resolution, gpu_pci = _hw_choice(hw)
    # 换电脑：分辨率 / GPU 能力变化时自动适配并把新偏好写回，不弹确认
    if (pref.get("mode") != mode or pref.get("resolution") != resolution
            or str(pref.get("gpu_pci") or "") != gpu_pci):
        _tui_log(paths, f"硬件变化，自动适配偏好：{pref.get('mode')}@{pref.get('resolution')} → {mode}@{resolution}")
        pref["mode"], pref["resolution"], pref["gpu_pci"] = mode, resolution, gpu_pci
        store.save_preferences(pref)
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
    # 安装阶段（未装好 / installer 安装盘）必须联网；已装好的系统可离线启动
    require_net = vm_state.kind not in ("installed", "importable")
    _tui_log(paths, f"快速流程：按偏好联网（mode={mode}, 分辨率={resolution}, "
                    f"vm_state={vm_state.kind}, 必须联网={require_net}）")
    net = _pref_net_flow(ui, store, pref, require_net)
    if net is None:
        _quit(ui)
        return

    def apply_net(res: netwizard.NetResult) -> None:
        if res.kind == "wired":
            store.update_state(last_net="wired", last_iface=res.iface, last_ssid="")
        elif res.kind == "wifi":
            store.update_state(last_net="wifi", last_iface=res.iface, last_ssid=res.ssid)
        else:
            store.update_state(last_net="none")
        if res.kind in ("wired", "wifi"):
            pref["net"] = {
                "kind": res.kind,
                "iface": res.iface,
                "ssid": res.ssid if res.kind == "wifi" else "",
            }
            store.save_preferences(pref)

    apply_net(net)
    if net.kind in ("wired", "wifi"):
        dns_msg = netwizard.ensure_host_dns()
        _log_auto_net(f"主机网络诊断：online={netwizard.is_online()} dns={dns_msg}")
        clock_msg = netwizard.sync_clock()
        _tui_log(paths, f"时钟同步：{clock_msg}")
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
            net = _pref_net_flow(ui, store, pref, True)
            if net is None:
                _quit(ui)
                return
            apply_net(net)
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
    pref["mode"], pref["resolution"], pref["gpu_pci"] = mode, resolution, gpu_pci
    store.save_preferences(pref)
    _tui_log(paths, f"启动 macOS：mode={mode} 分辨率={resolution} 网络={net.kind}")
    ui.busy("启动 macOS", "启动 macOS", "正在把画面切到 macOS 全屏窗口…")
    vmm.spawn_vm(paths)
    _wait_qemu_window(ui, paths)


def _main(stdscr, paths: Paths, store: Store) -> None:
    ui = tui.UI(stdscr)
    try:
        # 全自动 TSC 检查：无问题不处理；有问题自动写状态并安排下次开机 tscsync，
        # 本次由 vmm.sizing() 自动 1 vCPU；连续两次失败则永久单核（无任何 UI 询问）。
        try:
            tscfix.prepare_boot(store, paths)
        except Exception as exc:
            _tui_log(paths, f"tscfix 启动检查异常（忽略）：{exc!r}")
        # 偏好判定：只有 preferences.json 存在且字段完整、有意义（WiFi 已保存密码等）才自动启动；
        # 没有有效偏好直接进入完整设置向导（不显示自动启动欢迎页）。
        pref = store.preferences()
        pref_ok, pref_reason = _pref_valid(pref, store)
        force_wizard = os.environ.get("MAC2GO_WIZARD") == "1"
        if pref_ok and not force_wizard:
            # 有效偏好：像 BIOS 一样不再显示欢迎/向导页，直接进入自动流程
            # （扫描 WiFi → 找到偏好 SSID 自动连接 → ensure_vm → 全屏启动 QEMU）
            vm_now = vmm.inspect_vm(paths)
            hw_now = hwdetect.detect(paths)
            _tui_log(paths, "检测到有效偏好，直接进入快速流程")
            _fast_boot(ui, paths, store, vm_now, hw_now, pref)
            return
        else:
            why = "MAC2GO_WIZARD=1" if (pref_ok and force_wizard) else pref_reason
            _tui_log(paths, f"未自动启动（{why}），进入完整设置向导")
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

        # 安装阶段（首次/安装盘）必须联网；已装好的系统允许离线
        if vm_state.kind not in ("installed", "importable") and net.kind == "none":
            _log_auto_net("完整向导：安装阶段必须联网，重新选择网络")
            net = _ask_net(ui, store, netwizard.classify_interfaces(), True,
                           "之前跳过了网络，但安装阶段必须联网")
            if net is None:
                _quit(ui)
                return
            if net.kind == "wired":
                store.update_state(last_net="wired", last_iface=net.iface, last_ssid="")
            elif net.kind == "wifi":
                store.update_state(last_net="wifi", last_iface=net.iface, last_ssid=net.ssid)
            else:
                store.update_state(last_net="none")

        if net.kind in ("wired", "wifi"):
            dns_msg = netwizard.ensure_host_dns()
            _log_auto_net(f"主机网络诊断：online={netwizard.is_online()} dns={dns_msg}")
            clock_msg = netwizard.sync_clock()
            _tui_log(paths, f"时钟同步：{clock_msg}")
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

        # 完整向导完成 → 写入 preferences.json，下次开机按偏好自动进入
        # 保留已有的 tsc 自动状态记录（首次写入偏好时也不能丢掉）
        new_pref = _make_pref(net, mode, resolution, gpu_pci)
        old_pref = store.preferences()
        if isinstance(old_pref, dict) and isinstance(old_pref.get("tsc"), dict):
            new_pref["tsc"] = old_pref["tsc"]
        store.save_preferences(new_pref)
        _tui_log(paths, f"写入启动偏好：网络={net.kind} 模式={mode} 分辨率={resolution}")
        ui.busy("3/3 虚拟机", "启动 macOS", "正在把画面切到 macOS 全屏窗口…")
        vmm.spawn_vm(paths)
        _tui_log(paths, "spawn_vm 已调用，等待 vm-run 接管")
        _wait_qemu_window(ui, paths)
        # _main 返回后 curses 结束 → foot 关闭 → 只剩 QEMU 无边框窗口铺满屏幕
    except KeyboardInterrupt:
        _quit(ui)
    except curses.error:
        _quit(ui)
