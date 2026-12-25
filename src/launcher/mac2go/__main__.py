"""mac2go 命令行入口。

子命令：
  tui        默认；运行启动向导（在 sway + foot 里执行）
  vm-start   由 swaymsg exec 拉起的前台进程：启动 QEMU 并等待退出，然后关闭 sway
  back       切回 tty1（macOS / sway 所在虚拟终端）
  stop       强制关闭 macOS 虚拟机
  status     显示当前状态（VM、网络、持久分区）
  logs       查看启动日志
  doctor     自检：依赖、权限、Vulkan、KVM 等
"""

from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

from . import __version__, hwdetect, netwizard, reimsctl, vmm, wizard
from .paths import Paths, VM_NAME
from .store import Store


def _chvt(n: int) -> bool:
    try:
        import fcntl
        fd = os.open("/dev/tty0", os.O_RDWR)
        try:
            fcntl.ioctl(fd, 0x5606, n)  # VT_ACTIVATE
            fcntl.ioctl(fd, 0x5607, n)  # VT_WAITACTIVE
        finally:
            os.close(fd)
        return True
    except OSError:
        rc, _ = netwizard.run_cmd(netwizard.priv() + ["chvt", str(n)], timeout=5)
        return rc == 0


def cmd_back() -> int:
    ok = _chvt(1)
    print("已切回 macOS 画面（tty1）" if ok else "切换失败：需要 root 权限")
    return 0 if ok else 1


def cmd_eject() -> int:
    paths = Paths()
    code, out = reimsctl.run_ctl(["eject", VM_NAME], paths, timeout=60)
    print(out or ("已弹出安装镜像（下次启动直接进入 macOS）" if code == 0 else f"弹出失败（退出码 {code}）"))
    return code


def cmd_stop() -> int:
    paths = Paths()
    code, out = reimsctl.run_ctl(["stop", VM_NAME, "--force"], paths, timeout=90)
    print(out or ("已发送强制关机" if code == 0 else f"停止失败（退出码 {code}）"))
    return code


def cmd_status() -> int:
    paths = Paths()
    store = Store(paths.wifi_json, paths.state_json, paths.preferences_json)
    print(f"Mac2Go {__version__}")
    print(f"持久目录: {paths.data_dir}  ({'持久 ✔' if paths.persistent else (paths.note or '临时')})")
    if shutil.which("ip"):
        rc, out = netwizard.run_cmd(["ip", "-brief", "addr"], timeout=5)
        print("网络接口:\n" + out)
    st = store.state()
    if st:
        print("上次配置: " + ", ".join(f"{k}={v}" for k, v in st.items()))
    pref = store.preferences()
    if pref:
        pnet = pref.get("net") if isinstance(pref.get("net"), dict) else {}
        print("启动偏好: " + ", ".join([
            f"auto_start={pref.get('auto_start')}",
            f"net={pnet.get('kind')}({pnet.get('ssid', '')})",
            f"mode={pref.get('mode')}",
            f"resolution={pref.get('resolution')}",
        ]))
    else:
        print(f"启动偏好: 无（{paths.preferences_json} 不存在，下次进完整向导）")
    rc, out = reimsctl.run_ctl(["show", VM_NAME], paths, timeout=30)
    print("虚拟机:\n" + (out if out else "（尚未创建）"))
    return 0


def cmd_logs() -> int:
    paths = Paths()
    for name in ("tui.log", "vm-start.log", "last-error.txt", "vm-start-crash.log", "tui-crash.log",
                 "net.log", "vm-net.log", "screen-watch.log"):
        p = paths.logs_dir / name
        if p.exists() and p.stat().st_size > 0:
            print(f"===== {p} =====")
            print("\n".join(p.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]))
    p = Path("/tmp/mac2go-session.log")
    if p.exists():
        print(f"===== {p} =====")
        print("\n".join(p.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]))
    return 0


def cmd_doctor() -> int:
    paths = Paths()
    ok_all = True

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal ok_all
        if not ok:
            ok_all = False
        print(f"[{'ok' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))

    check("持久目录", paths.persistent, str(paths.data_dir) + (" " + paths.note if paths.note else ""))
    ctl = reimsctl.find_ctl()
    check("reims-ctl", bool(ctl), ctl or "未找到")
    check("KVM (/dev/kvm)", Path("/dev/kvm").exists())
    check("udmabuf (/dev/udmabuf)", Path("/dev/udmabuf").exists())
    hw = hwdetect.detect(paths)
    check("Vulkan 硬件 GPU", bool(hw["vk_real"]), ", ".join(g["name"] for g in hw["vk_real"]) or "无（可能只有 llvmpipe）")
    check("IOMMU", hw["iommu"], "已启用" if hw["iommu"] else "未启用（直通不可用，vGPU 不需要）")
    check("sway", bool(shutil.which("sway")), shutil.which("sway") or "未安装")
    check("nmcli", bool(shutil.which("nmcli")), netwizard.nl())
    print(f"模式: {hw['mode']} — {hw['mode_reason']}；分辨率 {hw['resolution']}")
    return 0 if ok_all else 1


def _log_crash(filename: str = "tui-crash.log") -> None:
    import traceback
    try:
        d = Paths().logs_dir
        d.mkdir(parents=True, exist_ok=True)
        with open(d / filename, "a", encoding="utf-8") as f:
            f.write(f"\n==== {time.strftime('%F %T')} ====\n")
            traceback.print_exc(file=f)
    except Exception:
        pass


def _log_tui_exception() -> None:
    _log_crash("tui-crash.log")


def _run_vm_start() -> int:
    try:
        return vmm.vm_start_main()
    except Exception:
        import traceback
        _log_crash("vm-start-crash.log")
        try:
            vmm._write_last_error(Paths(), [
                "vm-start crashed before starting the VM.",
                traceback.format_exc().strip().splitlines()[-1],
                "Details: /var/lib/mac2go/logs/vm-start-crash.log",
            ])
        except Exception:
            pass
        try:
            vmm._close_sway()
        except Exception:
            pass
        return 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "tui"
    if cmd == "tui":
        try:
            wizard.run_tui()
        except Exception:
            _log_tui_exception()
            # 异常时保持 foot 窗口不立刻关闭，把堆栈显示在屏幕上方便排查
            import traceback
            traceback.print_exc()
            print("\n\n[Mac2Go] 启动器异常，详情已写入 /var/lib/mac2go/logs/tui-crash.log")
            print("按回车关闭此窗口。")
            try:
                input()
            except Exception:
                time.sleep(20)
            return 1
        return 0
    if cmd == "vm-start":
        return _run_vm_start()
    if cmd == "back":
        return cmd_back()
    if cmd == "eject":
        return cmd_eject()
    if cmd == "stop":
        return cmd_stop()
    if cmd == "status":
        return cmd_status()
    if cmd == "logs":
        return cmd_logs()
    if cmd == "doctor":
        return cmd_doctor()
    if cmd in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if cmd in ("-V", "--version"):
        print(__version__)
        return 0
    print(f"未知子命令: {cmd}\n{__doc__}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
