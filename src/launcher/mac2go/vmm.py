"""虚拟机编排：宿主机准备、首次建 VM、设置、启动（vGPU / 直通）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import paths as pth
from . import reimsctl
from . import tui
from .netwizard import priv, run_cmd

def _launch_file() -> Path:
    """启动参数文件放在当前用户可写的 runtime 目录（liveuser 不能写 /run/mac2go）。"""
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / "mac2go"
    return base / "launch.json"


# ---------------------------------------------------------------- 宿主机准备

def host_prepare(paths) -> tuple[bool, str]:
    """sysctl / udmabuf / kvm 检查。返回 (kvm可用, 说明)。"""
    p = priv()
    if shutil.which("modprobe"):
        run_cmd(p + ["modprobe", "udmabuf"], timeout=10)
        run_cmd(p + ["modprobe", "kvm-amd"], timeout=10)
        run_cmd(p + ["modprobe", "kvm-intel"], timeout=10)
    udmabuf = Path("/dev/udmabuf")
    if udmabuf.exists():
        run_cmd(p + ["chmod", "0666", "/dev/udmabuf"], timeout=5)
    run_cmd(p + ["sysctl", "-w", "vm.max_map_count=2097152"], timeout=5)

    kvm = Path("/dev/kvm")
    if not kvm.exists():
        return False, "未找到 /dev/kvm：请确认 BIOS 已开启虚拟化（AMD SVM / Intel VT-x）"
    if not os.access(kvm, os.R_OK | os.W_OK):
        run_cmd(p + ["chmod", "0666", "/dev/kvm"], timeout=5)
    if not os.access(kvm, os.R_OK | os.W_OK):
        return False, "当前用户无法读写 /dev/kvm（权限不足）"
    return True, "KVM 可用"


def _host_tsc_unstable() -> bool:
    """宿主机 TSC 被内核标记为不可靠时（如 CPU 间 TSC 存在固有偏移），KVM 会让 guest 的
    多 vCPU TSC 各自补偿、互相漂移；macOS 的 fq_codel 会因跨 CPU 时间戳倒退直接 panic。
    此时必须让 VM 只用 1 个 vCPU，保证所有时间戳来自同一时间线。"""
    try:
        avail = Path(
            "/sys/devices/system/clocksource/clocksource0/available_clocksource"
        ).read_text(encoding="utf-8", errors="replace").split()
    except OSError:
        return False
    return "tsc" not in avail


def sizing() -> tuple[int, str]:
    cpus_env = os.environ.get("MAC2GO_VM_CPUS")
    mem_env = os.environ.get("MAC2GO_VM_MEMORY")
    ncpu = os.cpu_count() or 4
    cpus = max(2, min(8, ncpu // 2))
    mem_kb = 0
    try:
        for line in open("/proc/meminfo", encoding="utf-8"):
            if line.startswith("MemTotal:"):
                mem_kb = int(line.split()[1])
                break
    except OSError:
        pass
    total_gb = mem_kb / 1024 / 1024 if mem_kb else 8.0
    if total_gb >= 24:
        vm_gb = 16
    elif total_gb >= 14:
        vm_gb = 12
    elif total_gb >= 10:
        vm_gb = 8
    elif total_gb >= 8:
        vm_gb = 6
    else:
        vm_gb = 4
    try:
        if cpus_env:
            cpus = max(1, int(cpus_env))
    except ValueError:
        pass
    # 宿主机 TSC 不稳定（多核会 panic）或该 CPU 已被标记永久单核（连续两次同步失败）→ 1 vCPU
    try:
        from . import tscfix as _tscfix
        force_single = _tscfix.host_tsc_unstable() or _tscfix.current_is_permanent_single()
    except Exception:
        force_single = _host_tsc_unstable()
    if force_single:
        cpus = 1
    mem_str = mem_env or f"{vm_gb}G"
    return cpus, mem_str


# ---------------------------------------------------------------- 状态检测

@dataclass
class VmState:
    kind: str          # installed / installer / importable / orphan / fresh
    detail: str        # 中文说明
    allocated_gb: float = 0.0
    disk: str = ""
    installer: str = ""


def _disk_allocated_gb(path: Path) -> float:
    """磁盘文件实际占用的空间（稀疏文件看 st_blocks，而不是逻辑大小）。"""
    try:
        st = path.stat()
        blocks = getattr(st, "st_blocks", 0)
        return (blocks * 512) / (1024 ** 3) if blocks else 0.0
    except OSError:
        return 0.0


def _parse_show(out: str) -> dict:
    info: dict[str, str] = {}
    for line in out.splitlines():
        m = re.match(r"^\s+([a-z][a-z0-9_ -]*?)\s{2,}(.+?)\s*$", line)
        if m:
            info[m.group(1).strip()] = m.group(2).strip()
    return info


def inspect_vm(paths) -> VmState:
    """检查启动分区（/var/lib/mac2go）上的 macOS 虚拟机状态。

    已装好 / 已有现成磁盘 → 直接由 OpenCore 启动，不下载 recovery、不重建；
    完全没有 → fresh，需要下载恢复镜像、创建 OpenCore 与虚拟磁盘并进入安装流程。
    """
    disk_default = paths.vm_dir / "disk.qcow2"

    # 共享分区上已有 VM 目录但注册表缺失（重刷系统后）：自动补登记，避免被当成空盘重建
    reimsctl.ensure_registry(paths)

    if reimsctl.vm_exists(paths, pth.VM_NAME):
        rc, out = reimsctl.run_ctl(["show", pth.VM_NAME], paths, timeout=30)
        info = _parse_show(out) if rc == 0 else {}
        installer = info.get("installer", "")
        has_installer = bool(installer) and installer.lower() not in ("none", "-", "(none)", "")
        disk_field = info.get("disk", "disk.qcow2")
        disk_name = disk_field.split()[0] if disk_field else "disk.qcow2"
        disk_path = paths.vm_dir / disk_name
        alloc = _disk_allocated_gb(disk_path)
        if has_installer:
            return VmState(
                "installer",
                f"检测到恢复安装镜像（{installer}）：直接启动进入 macOS 安装界面",
                alloc, str(disk_path), installer,
            )
        return VmState(
            "installed",
            f"检测到启动分区上已安装的 macOS 磁盘（已用约 {alloc:.1f} GB）：直接用 OpenCore 启动，不下载、不重建",
            alloc, str(disk_path),
        )

    # 不在 reims-ctl 注册表里，但启动分区上已经有磁盘文件
    if disk_default.exists():
        alloc = _disk_allocated_gb(disk_default)
        if alloc >= 3.0:
            return VmState(
                "importable",
                f"发现启动分区上的现成 macOS 磁盘（已用约 {alloc:.1f} GB）：就地导入（不复制）并用 OpenCore 启动",
                alloc, str(disk_default),
            )
        # 没有注册记录且磁盘几乎是空的：上次首次安装中途被打断（如下载 OpenCore 时断电/退出）
        return VmState(
            "stale",
            f"发现上次中断留下的空虚拟磁盘（仅占用 {alloc:.1f} GB，无 reims-ctl 记录）：将清理后继续首次安装（已下载的恢复镜像会复用）",
            alloc, str(disk_default),
        )

    return VmState(
        "fresh",
        "未检测到 macOS 虚拟磁盘：将向 Apple 下载恢复镜像（约 1 GB）、创建 OpenCore 与虚拟磁盘并进入安装流程",
        0.0, "",
    )


BUNDLED_REIMS_UTIL_CACHE = "/usr/share/mac2go/reims-util-cache"


def seed_reims_util_cache(paths) -> int:
    """把系统内置的 OpenCore/OcBinaryData/OVMF 缓存种子到 reims-util 的缓存目录。

    reims-util 用固定 SHA-256 校验缓存文件，命中后就不再联网下载（解决 GitHub / Arch Archive 慢）。
    返回本次复制的文件数；已存在（按大小判断）则跳过。
    """
    src = Path(BUNDLED_REIMS_UTIL_CACHE)
    if not src.is_dir():
        return 0
    dst = paths.cache_dir / "reims-util"
    try:
        dst.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0
    copied = 0
    for f in sorted(src.iterdir()):
        if not f.is_file():
            continue
        target = dst / f.name
        try:
            if target.exists() and target.stat().st_size == f.stat().st_size:
                continue
            shutil.copyfile(f, target)
            copied += 1
        except OSError:
            continue
    return copied


def _vm_create_args(cpus: int, memory: str, resolution: str, graphics: str) -> list[str]:
    return [
        "--cpus", str(cpus),
        "--memory", memory,
        "--resolution", resolution,
        "--borderless", "true",
        "--gpu", "auto",
        "--graphics", graphics,
        "--audio", "true",
        "--logs", "true",
    ]


def _vm_disk_size_gb(paths) -> int:
    """按 vm_dir 所在分区（共享 exFAT 分区优先）的剩余空间，选一个合适的 macOS 虚拟磁盘上限。"""
    try:
        free_gb = shutil.disk_usage(paths.vm_dir).free / (1024 ** 3)
    except OSError:
        free_gb = 32.0
    # 不超过实际可用空间；上限 128G（Tahoe 完整安装至少需要约 40G 可用空间）
    return max(8, min(128, int(free_gb - 4)))


def _cleanup_oc_conflict(paths) -> None:
    """清理会阻塞 reims-ctl 合并 guest kexts 的残留临时镜像。

    新版本 reims-ctl 合并驱动时会写 <vm_dir>/opencore.img；如果 vm.toml 仍指向别的镜像
    而该文件已存在，reims-ctl 会拒绝更新（提示目录里有个不是当前设置名的 OpenCore 镜像）。
    这里在调用 reims-ctl set 前删除未被引用的临时镜像。
    """
    vm_dir: Path = paths.vm_dir
    toml = vm_dir / "vm.toml"
    try:
        text = toml.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    m = re.search(r'(?m)^\s*opencore\s*=\s*"([^"]+)"', text)
    current = Path(m.group(1)).name if m else ""
    for temp_name in ("opencore.img", "opencore.new.img", "opencore.new.qcow2"):
        if temp_name == current:
            continue
        p = vm_dir / temp_name
        if p.exists():
            try:
                p.unlink()
                _log_line(paths, f"[ocimage] 清理残留 {temp_name}（当前 vm.toml 指向 {current or '未设置'}）")
            except OSError:
                pass


def ensure_vm(ui: tui.UI, paths, mode: str, resolution: str) -> tuple[bool, str]:
    """按启动分区现状准备虚拟机：已有系统直接启动；没有才下载 recovery 并创建。"""
    step = "3/3 虚拟机"
    ctl = reimsctl.find_ctl()
    if not ctl:
        return False, "找不到 reims-ctl，请检查 reims-vgpu 是否已正确安装"

    _cleanup_oc_conflict(paths)
    cpus, memory = sizing()
    graphics = "reims-vgpu" if mode == "vgpu" else "vmware-svga"

    def show_line(line: str) -> None:
        if line.strip():
            ui.busy(step, "准备 macOS 虚拟机", tui.truncate(line.strip(), max(20, ui.size()[1] - 8)))

    # 先把内置的 OpenCore / OcBinaryData / OVMF 缓存种子到 reims-util 缓存目录
    seed_reims_util_cache(paths)

    state = inspect_vm(paths)
    action = "direct"
    if state.kind == "stale":
        # 上次首次安装中断留下的空盘 + 无注册记录：清理后重新走首次安装（不会丢失用户系统）
        try:
            shutil.rmtree(paths.vm_dir, ignore_errors=True)
        except OSError:
            pass
        state = VmState("fresh", state.detail)

    if state.kind == "importable":
        action = "import"
        cmd = ["create", pth.VM_NAME, "--dir", paths.vm_dir_ctl,
               "--disk", state.disk, "--disk-mode", "in-place"]
        opencore = paths.vm_dir / "opencore.qcow2"
        ovmf = paths.vm_dir / "OVMF_CODE.fd"
        if opencore.exists() and ovmf.exists():
            cmd += ["--opencore", str(opencore)]
        cmd += _vm_create_args(cpus, memory, resolution, graphics)
        ui.busy(step, "准备 macOS 虚拟机", "发现现成的 macOS 磁盘，正在就地导入 reims-ctl（不复制磁盘）…")
        rc, out = reimsctl.run_ctl(cmd, paths, timeout=None, on_line=show_line)
        if rc != 0:
            tail = "\n".join(out.splitlines()[-6:]) if out else "未知错误"
            return False, (
                f"导入现成 macOS 磁盘失败（退出码 {rc}）：\n{tail}\n"
                f"磁盘：{state.disk}\n目录：{paths.vm_dir}"
            )
    elif state.kind == "fresh":
        action = "fresh"
        disk_gb = _vm_disk_size_gb(paths)
        cmd = ["create", pth.VM_NAME, "--dir", paths.vm_dir_ctl, "--macos", "tahoe",
               "--disk-size", f"{disk_gb}G"] + \
              _vm_create_args(cpus, memory, resolution, graphics)
        ui.busy(step, "准备 macOS 虚拟机",
                "未检测到已装好的 macOS：正在向 Apple 下载恢复镜像（约 1 GB）并创建 OpenCore / 虚拟磁盘…")
        rc, out = reimsctl.run_ctl(cmd, paths, timeout=None, on_line=show_line)
        if rc != 0:
            tail = "\n".join(out.splitlines()[-6:]) if out else "未知错误"
            return False, f"创建虚拟机失败（退出码 {rc}）：\n{tail}"

    # installed / installer / 刚导入或刚创建：统一刷新本次启动设置（不触碰磁盘内容）
    args = ["set", pth.VM_NAME] + _vm_create_args(cpus, memory, resolution, graphics)
    rc, out = reimsctl.run_ctl(args, paths, timeout=240)
    if rc != 0:
        tail = out.splitlines()[-1] if out else "未知错误"
        return False, f"应用虚拟机设置失败：{tail}"

    if action == "fresh":
        note = "首次安装：已创建虚拟机，启动后进入 macOS 恢复界面（先抹掉磁盘，再重装 macOS）"
    else:
        note = state.detail
    mode_text = "GPU 直通(vfio)" if mode == "passthrough" else "Reims vGPU"
    tsc_note = ""
    if cpus == 1:
        try:
            from . import tscfix as _tscfix
            if _tscfix.current_is_permanent_single():
                tsc_note = "（TSC 同步修复连续失败，永久单核）"
            elif _tscfix.host_tsc_unstable():
                tsc_note = "（宿主机 TSC 不稳定，本次单核；下次开机自动尝试 tscsync 修复）"
        except Exception:
            if _host_tsc_unstable():
                tsc_note = "（宿主机 TSC 不稳定，强制单核避免 macOS 网络栈 panic）"
    return True, f"{note}\n资源：CPU {cpus} 核{tsc_note} · 内存 {memory} · 分辨率 {resolution} · 模式 {mode_text}"


# ---------------------------------------------------------------- 启动

def write_launch(payload: dict) -> None:
    p = _launch_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def read_launch() -> dict:
    try:
        return json.loads(_launch_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"mode": "vgpu"}


def spawn_vm(paths) -> None:
    """从 TUI 里把虚拟机启动交给 sway 会话（独立于 foot 进程）。

    用独立的包装脚本 /usr/local/bin/mac2go-vm-run：它先写日志、设置 user dbus 环境，
    再 exec python 的 vm-start；即使 python 启动前就失败也能在日志里看到痕迹。
    """
    runner = "/usr/local/bin/mac2go-vm-run"
    sway_sock = os.environ.get("SWAYSOCK")
    if sway_sock and shutil.which("swaymsg"):
        rc, out = run_cmd(["swaymsg", "exec", runner], timeout=10)
        if rc == 0:
            return
        _log_line(paths, f"swaymsg exec {runner} 失败: rc={rc} out={out!r}; 改用 Popen")
    # 没有 sway（调试场景）直接后台起
    subprocess.Popen([runner], start_new_session=True)


def _log_line(paths, text: str) -> None:
    """同步追加写日志（O_SYNC），即使很快断电/强制关机也不容易丢。"""
    try:
        fd = os.open(str(paths.logs_dir / "vm-start.log"),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_SYNC", 0), 0o644)
        try:
            os.write(fd, (text + "\n").encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
    except OSError:
        pass


def _diag_summary(paths) -> list[str]:
    """失败时把关键环境信息记下来，方便排查（KVM / udmabuf / GPU）。"""
    out = [
        f"/dev/kvm: {'存在' if Path('/dev/kvm').exists() else '不存在'}",
        f"/dev/udmabuf: {'存在' if Path('/dev/udmabuf').exists() else '不存在'}",
    ]
    try:
        rc, gpus = reimsctl.run_ctl(["gpus"], paths, timeout=20)
        if gpus:
            out.append("reims-ctl gpus: " + " | ".join(gpus.splitlines()[-4:]))
    except Exception:
        pass
    return out


def _close_sway() -> None:
    if os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
        run_cmd(["swaymsg", "exit"], timeout=10)


def _root_writable_holders() -> list[str]:
    """精确列出占用根文件系统的可写句柄（open fd / 可写共享 mmap）。

    memfd / tmpfs / p3 bind 等其它文件系统通过 st_dev 排除，避免上次那样
    名单被 pipewire 的 memfd 占满、看不到真正持有者。
    """
    out: list[str] = []
    try:
        root_dev = os.stat("/").st_dev
    except OSError:
        return out
    try:
        pids = [p for p in Path("/proc").iterdir() if p.name.isdigit()]
    except OSError:
        return out
    for pd in pids:
        pid = pd.name
        try:
            comm = (pd / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            comm = "?"
        try:
            fds = list((pd / "fd").iterdir())
        except OSError:
            fds = []
        for fd in fds:
            try:
                st = os.stat(fd)
                target = os.readlink(fd)
            except OSError:
                continue
            if st.st_dev != root_dev:
                continue
            try:
                info = (pd / "fdinfo" / fd.name).read_text(encoding="utf-8", errors="replace")
                flags = 0
                for line in info.splitlines():
                    if line.startswith("flags:"):
                        flags = int(line.split(":", 1)[1].strip(), 8)
                        break
            except (OSError, ValueError):
                continue
            if flags & 3:  # O_WRONLY=1 / O_RDWR=2
                out.append(f"fd {pid}({comm}):{target}")
        try:
            maps = (pd / "maps").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            maps = []
        for line in maps:
            parts = line.split(None, 5)
            if len(parts) < 6:
                continue
            perms, dev_s = parts[1], parts[3]
            if "w" not in perms or "s" not in perms:
                continue
            try:
                major, minor = (int(x, 16) for x in dev_s.split(":", 1))
                makedev = getattr(os, "makedev", lambda ma, mi: (ma << 8) | mi)
                if makedev(major, minor) != root_dev:
                    continue
            except (ValueError, OSError):
                continue
            out.append(f"mmap {pid}({comm}):{parts[5].strip()}")
        if len(out) >= 40:
            return out
    return out


def _mount_summary() -> str:
    """记录根/持久目录的实际挂载来源，确认 logs/home 确实不在根 ext4 上。"""
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    want = ("/", "/boot")
    res: list[str] = []
    for ln in lines:
        parts = ln.split()
        if len(parts) < 10 or "-" not in parts:
            continue
        mp = parts[4]
        if mp not in want and not mp.startswith("/var/lib/mac2go"):
            continue
        try:
            i = parts.index("-")
            fstype, source = parts[i + 1], parts[i + 2]
        except (ValueError, IndexError):
            fstype, source = "?", "?"
        res.append(f"{mp}<-{source}({fstype})")
    return " ".join(res)


def _remount_root(paths, readonly: bool) -> bool:
    """VM 运行前把根 ext4 挂成只读（运行期写入都在 p3/ESP/tmpfs），避免硬断电后重复 fsck。"""
    target = "ro" if readonly else "rw"
    if readonly:
        holders = _root_writable_holders()
        _log_line(paths, f"[rootfs] 根分区可写占用者: {holders if holders else '无'}")
        _log_line(paths, f"[rootfs] 相关挂载: {_mount_summary()}")
    # 只同步根文件系统所在 fs，避免全盘 sync 长时间 flush p3/qcow2 卡住启动
    run_cmd(priv() + ["sync", "-f", "/"], timeout=30)
    rc, out = run_cmd(priv() + ["mount", "-o", f"remount,{target}", "/"], timeout=20)
    _log_line(paths, f"[rootfs] remount root {target} rc={rc} {(out or '').strip()[:160]}")
    if rc != 0 and readonly:
        _rc, fout = run_cmd(priv() + ["fuser", "-vm", "/"], timeout=20)
        _log_line(paths, f"[rootfs] fuser -vm /: {(fout or '').strip()[:1500]}")
    return rc == 0


def _host_power_action(paths, action: str) -> None:
    """guest 在 macOS 里关机/重启后，让 Linux 执行真正的关机/重启。"""
    verb = "poweroff" if action == "poweroff" else "reboot"
    _log_line(paths, f"[qemupower] guest 请求 {action}：Linux 执行 systemctl {verb}（根分区保持只读）")
    run_cmd(priv() + ["sync"], timeout=30)
    rc, out = run_cmd(priv() + ["systemctl", "--no-block", verb], timeout=20)
    _log_line(paths, f"[qemupower] systemctl {verb} rc={rc} {(out or '').strip()[:200]}")


def _vm_state(paths) -> str:
    """reims-ctl show 的 state 一行，例如 'running (pid 674)' / 'stopped: ...'。"""
    rc, out = reimsctl.run_ctl(["show", pth.VM_NAME], paths, timeout=20)
    if rc != 0:
        return ""
    info = _parse_show(out)
    state = info.get("state", "")
    if not state:
        for line in out.splitlines():
            m = re.match(r"^\s*state\s+(.+?)\s*$", line)
            if m:
                state = m.group(1).strip()
                break
    return state.lower()


def _write_last_error(paths, lines: list[str]) -> None:
    try:
        text = "\n".join(lines) + "\n"
        fd = os.open(str(paths.logs_dir / "last-error.txt"),
                     os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_SYNC", 0), 0o644)
        try:
            os.write(fd, text.encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
    except OSError:
        pass


def _clear_last_error(paths) -> None:
    try:
        (paths.logs_dir / "last-error.txt").unlink()
    except OSError:
        pass


def _run_vm_once(paths, min_alive: float = 8.0, allow_tsc_restart: bool = True,
                 power_watcher=None) -> tuple[bool, str]:
    """启动一次 VM 并等它结束。返回 (是否稳定运行过, 错误摘要)。"""
    rc, out = reimsctl.run_ctl(
        ["start", pth.VM_NAME], paths, timeout=None,
        on_line=lambda line: _log_line(paths, line),
    )
    if rc != 0:
        tail = [l for l in (out or "").strip().splitlines() if l.strip()]
        return False, f"reims-ctl start 失败 (rc={rc}): " + (tail[-1] if tail else "")
    # reims-ctl start 在 QEMU 启动后就返回；这里必须保持 sway（以及 QEMU 的窗口）
    # 存活，直到虚拟机真正停止，否则会立刻把 macOS 窗口关掉。
    _log_line(paths, "mac: started; keeping the session alive until the VM stops ...")
    t0 = time.time()
    seen_running = False
    stopped_checks = 0
    state = ""
    watch_state = None
    while True:
        time.sleep(2)
        state = _vm_state(paths)
        running = state.startswith(("running", "paused")) or (
            "(pid " in state and not state.startswith("stopped"))
        action = power_watcher.get_action() if power_watcher is not None else None
        if action == "reboot" and running:
            _log_line(paths, "[qemupower] guest 请求重启：停止当前 QEMU（等待断电），随后 Linux 真重启")
            reimsctl.run_ctl(["stop", pth.VM_NAME, "--force"], paths, timeout=120,
                             on_line=lambda line: _log_line(paths, line))
            for _ in range(30):
                st = _vm_state(paths)
                if not (st.startswith(("running", "paused"))
                        or ("(pid " in st and not st.startswith("stopped"))):
                    break
                time.sleep(1)
            return True, ""
        if running:
            seen_running = True
            stopped_checks = 0
            if allow_tsc_restart:
                try:
                    from . import tscfix as _tscfix
                    if watch_state is None:
                        watch_state = _tscfix.watch_new(paths)
                    res = _tscfix.watch_tick(paths, watch_state)
                    if res and res.get("action") == "panic_confirmed":
                        _log_line(paths, f"[tscfix] 确认 guest XNU panic：{res.get('match', '')}；"
                                          "自动停止当前 VM，改为 1 vCPU 重启")
                        reimsctl.run_ctl(["stop", pth.VM_NAME, "--force"], paths, timeout=120,
                                         on_line=lambda line: _log_line(paths, line))
                        for _ in range(30):
                            st = _vm_state(paths)
                            if not (st.startswith(("running", "paused"))
                                    or ("(pid " in st and not st.startswith("stopped"))):
                                break
                            time.sleep(1)
                        rc2, out2 = reimsctl.run_ctl(
                            ["set", pth.VM_NAME, "--cpus", "1"], paths, timeout=240,
                            on_line=lambda line: _log_line(paths, line),
                        )
                        _log_line(paths, f"[tscfix] reims-ctl set --cpus 1 rc={rc2} "
                                          f"{(out2 or '').strip()[-200:]}")
                        return _run_vm_once(paths, min_alive=min_alive, allow_tsc_restart=False,
                                            power_watcher=power_watcher)
                except Exception as exc:
                    _log_line(paths, f"[tscfix] watchdog 异常: {exc!r}")
        else:
            if not seen_running and time.time() - t0 < 30:
                continue  # 刚启动还没进入 running 状态，多等一会
            stopped_checks += 1
            if stopped_checks >= 2:
                break
    alive = time.time() - t0
    action = power_watcher.get_action() if power_watcher is not None else None
    _log_line(paths, f"=== VM session ended: state={state!r} seen_running={seen_running} alive={alive:.1f}s action={action!r} ===")
    if action in ("poweroff", "reboot") and seen_running:
        return True, ""
    if not seen_running or alive < min_alive:
        return False, f"VM 未能稳定启动（state={state!r}，仅运行 {alive:.1f}s）"
    return True, ""


def _set_graphics(paths, graphics: str) -> tuple[bool, str]:
    rc, out = reimsctl.run_ctl(["set", pth.VM_NAME, "--graphics", graphics], paths,
                               timeout=180, on_line=lambda line: _log_line(paths, line))
    return rc == 0, (out or "").strip()


def vm_start_main() -> int:
    paths = pth.Paths()
    payload = read_launch()
    mode = payload.get("mode", "vgpu")
    _clear_last_error(paths)
    _log_line(paths, f"=== vm-start mode={mode} {time.strftime('%F %T')} ===")
    # 给 reims-ctl 生成的 OpenCore 镜像打上 AMD_Vanilla 的 “Remove non-monotonic time panic”
    # 内核补丁（转成 raw 自备镜像，reims-ctl 会在后续启动中保留其 config）。
    try:
        from . import ocimage
        ocimage.ensure_patched_opencore(paths)
    except Exception as exc:
        _log_line(paths, f"[ocimage] 异常: {exc!r}")

    # VM 运行前把根 ext4 挂为只读（运行期日志在 p3/tmpfs，ESP 与 p3 仍是独立可写挂载）。
    # 这样无论用户长按电源还是正常重启，根 ext4 都会保持 clean，不再每次开机 fsck 修复。
    _remount_root(paths, True)

    watcher = None
    try:
        from . import qemupower
        watcher = qemupower.QemuPowerWatcher(paths, lambda m: _log_line(paths, m))
        watcher.start()
    except Exception as exc:
        _log_line(paths, f"[qemupower] 启动监听失败: {exc!r}")

    code = 1
    if mode == "passthrough":
        code = start_passthrough(payload, paths)
        if code != 0:
            _write_last_error(paths, [
                "GPU passthrough VM failed to start.",
                "Run 'mac2go logs' for details.",
            ])
    else:
        ok, err = _run_vm_once(paths, power_watcher=watcher)
        if ok:
            code = 0
        else:
            _log_line(paths, f"reims-vgpu 启动失败: {err}")
            _log_line(paths, "=== 回退：改用 vmware-svga（无 GPU 加速）重试一次 ===")
            set_ok, set_out = _set_graphics(paths, "vmware-svga")
            if set_ok:
                ok2, err2 = _run_vm_once(paths, power_watcher=watcher)
                if ok2:
                    code = 0
                else:
                    _log_line(paths, f"vmware-svga 回退也失败: {err2}")
                    _write_last_error(paths, [
                        "macOS VM failed to start with Reims vGPU, and the vmware-svga fallback also failed.",
                        f"  reims-vgpu: {err}",
                        f"  fallback  : {err2}",
                        "Run 'mac2go logs' for details: /var/lib/mac2go/logs/vm-start.log",
                    ] + _diag_summary(paths))
            else:
                _log_line(paths, f"切换 vmware-svga 失败: {set_out[-300:]}")
                _write_last_error(paths, [
                    "macOS VM failed to start with Reims vGPU.",
                    f"  reims-vgpu: {err}",
                    "Switching to vmware-svga fallback failed.",
                    "Run 'mac2go logs' for details: /var/lib/mac2go/logs/vm-start.log",
                ] + _diag_summary(paths))

    guest_action = watcher.get_action() if watcher is not None else None
    if watcher is not None:
        watcher.stop()
    if guest_action in ("poweroff", "reboot"):
        _log_line(paths, f"=== vm-start 跟随 guest 执行 Linux {guest_action} ===")
        _host_power_action(paths, guest_action)
        return 0

    _remount_root(paths, False)
    _log_line(paths, f"=== vm-start exit code={code} ===")
    _close_sway()
    return code


# ---------------------------------------------------------------- 直通（实验）

def _sys_write(path: str, value: str) -> bool:
    p = priv()
    rc, _ = run_cmd(p + ["sh", "-c", f"printf '%s' '{value}' > {path}"], timeout=10)
    return rc == 0


def _bind_vfio(devs: list[str]) -> tuple[bool, str]:
    p = priv()
    run_cmd(p + ["modprobe", "vfio-pci"], timeout=10)
    for dev in devs:
        drv_link = Path("/sys/bus/pci/devices") / dev / "driver"
        if drv_link.exists():
            drv = os.path.basename(os.path.realpath(drv_link))
            _sys_write(f"/sys/bus/pci/drivers/{drv}/unbind", dev)
        _sys_write(f"/sys/bus/pci/devices/{dev}/driver_override", "vfio-pci")
        if not _sys_write("/sys/bus/pci/drivers/vfio-pci/bind", dev):
            return False, f"无法把 {dev} 绑定到 vfio-pci"
    return True, ""


def _group_passthrough_devices(gpu_pci: str) -> list[str]:
    link = Path("/sys/bus/pci/devices") / gpu_pci / "iommu_group"
    if not link.exists():
        return [gpu_pci]
    group = os.path.basename(os.path.realpath(link))
    devs = []
    try:
        for dev in sorted(os.listdir(f"/sys/kernel/iommu_groups/{group}/devices")):
            cls = int((Path("/sys/bus/pci/devices") / dev / "class").read_text().strip(), 16)
            vendor = int((Path("/sys/bus/pci/devices") / dev / "vendor").read_text().strip(), 16)
            if vendor == 0x1002 and ((cls >> 16) == 0x03 or (cls >> 8) == 0x0403):
                devs.append(dev)
    except (OSError, ValueError):
        return [gpu_pci]
    return devs or [gpu_pci]


def start_passthrough(payload: dict, paths) -> int:
    """AMD 独显直通（实验性，未在独显机器实测）。

    思路：用 reims-ctl 生成的基础 QEMU 命令脚本去掉虚拟显卡设备，换成 vfio-pci，
    并把 IOMMU 组内的 GPU/音频功能绑定到 vfio-pci。macOS 通过直通显卡的物理输出口显示。
    """
    gpu_pci = payload.get("gpu_pci") or ""
    _log_line(paths, f"passthrough gpu={gpu_pci}")
    if not gpu_pci:
        _log_line(paths, "直通失败：没有记录 GPU PCI 地址")
        return 2
    devs = _group_passthrough_devices(gpu_pci)
    ok, why = _bind_vfio(devs)
    if not ok:
        _log_line(paths, f"直通失败：{why}")
        return 3

    script = paths.logs_dir / "passthrough-launch.sh"
    rc, out = reimsctl.run_ctl(["command", pth.VM_NAME, "-o", str(script)], paths, timeout=60)
    if rc != 0 or not script.exists():
        _log_line(paths, f"直通失败：reims-ctl command 失败 {out}")
        return 4

    text = script.read_text(encoding="utf-8", errors="replace")
    # 去掉虚拟显卡参数（不同 QEMU 版本参数形式可能不同，尽量覆盖）
    text = re.sub(r"-device\s+vmware-svga[^\n\\]*", "", text)
    text = re.sub(r"-vga\s+\S+", "", text)
    text = re.sub(r"-device\s+reims-graphics-pci[^\n\\]*", "", text)
    vfio_args = " ".join(f"-device vfio-pci,host={d}" for d in devs)
    # 在 qemu-system 行尾续行处追加设备参数
    if "qemu-system-x86_64" in text:
        # 在第一个 qemu-system 调用行前插入设备参数（用 shell 变量最简单）
        text = text.replace("qemu-system-x86_64", f"QEMU_VFIO='{vfio_args}' qemu-system-x86_64", 1)
    script.write_text(text, encoding="utf-8")
    os.chmod(script, 0o755)
    _log_line(paths, f"直通启动脚本: {script}，设备: {devs}")
    try:
        rc = subprocess.run(["bash", str(script)], timeout=None).returncode
    except OSError as exc:
        _log_line(paths, f"直通 QEMU 启动失败: {exc}")
        return 5
    return rc
