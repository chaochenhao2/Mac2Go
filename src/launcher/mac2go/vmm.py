"""虚拟机编排：宿主机准备、首次建 VM、设置、启动（vGPU / 直通）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import paths as pth
from . import reimsctl
from . import tui
from .netwizard import priv, run_cmd

LAUNCH_FILE = "/run/mac2go/launch.json"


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
    mem_str = mem_env or f"{vm_gb}G"
    return cpus, mem_str


# ---------------------------------------------------------------- 创建 / 设置

def ensure_vm(ui: tui.UI, paths, mode: str, resolution: str) -> tuple[bool, str]:
    """确保名为 mac 的 VM 存在并应用设置。可能触发首次下载 macOS 恢复镜像（约 1 GB）。"""
    step = "3/3 虚拟机"
    ctl = reimsctl.find_ctl()
    if not ctl:
        return False, "找不到 reims-ctl，请检查 reims-vgpu 是否已正确安装"

    cpus, memory = sizing()
    graphics = "reims-vgpu" if mode == "vgpu" else "vmware-svga"

    def show_line(line: str) -> None:
        if line.strip():
            ui.busy(step, "准备 macOS 虚拟机", tui.truncate(line.strip(), max(20, ui.size()[1] - 8)))

    if not reimsctl.vm_exists(paths, pth.VM_NAME):
        cmd = [
            "create", pth.VM_NAME,
            "--dir", str(paths.vm_dir),
            "--macos", "tahoe",
            "--cpus", str(cpus),
            "--memory", memory,
            "--resolution", resolution,
            "--borderless", "true",
            "--gpu", "auto",
            "--graphics", graphics,
            "--audio", "true",
            "--logs", "true",
        ]
        ui.busy(step, "准备 macOS 虚拟机", "首次运行：向 Apple 申请 macOS 恢复镜像（约 1 GB）并创建磁盘 / OpenCore…")
        rc, out = reimsctl.run_ctl(cmd, paths, timeout=None, on_line=show_line)
        if rc != 0:
            tail = "\n".join(out.splitlines()[-6:]) if out else "未知错误"
            return False, f"创建虚拟机失败（退出码 {rc}）：\n{tail}"

    # 每次启动前刷新设置
    args = [
        "set", pth.VM_NAME,
        "--cpus", str(cpus),
        "--memory", memory,
        "--resolution", resolution,
        "--borderless", "true",
        "--audio", "true",
        "--logs", "true",
        "--gpu", "auto",
        "--graphics", graphics,
    ]
    rc, out = reimsctl.run_ctl(args, paths, timeout=120)
    if rc != 0:
        tail = out.splitlines()[-1] if out else "未知错误"
        return False, f"应用虚拟机设置失败：{tail}"
    return True, f"CPU {cpus} 核 · 内存 {memory} · 分辨率 {resolution} · 模式 {mode}"


# ---------------------------------------------------------------- 启动

def write_launch(payload: dict) -> None:
    p = Path(LAUNCH_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def read_launch() -> dict:
    try:
        return json.loads(Path(LAUNCH_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"mode": "vgpu"}


def spawn_vm(paths) -> None:
    """从 TUI 里把虚拟机启动交给 sway 会话（独立于 foot 进程）。"""
    sway_sock = os.environ.get("SWAYSOCK")
    if sway_sock and shutil.which("swaymsg"):
        rc, out = run_cmd(["swaymsg", "exec", "/usr/local/bin/mac2go vm-start"], timeout=10)
        if rc == 0:
            return
    # 没有 sway（调试场景）直接后台起
    subprocess.Popen(["/usr/local/bin/mac2go", "vm-start"], start_new_session=True)


def _log_line(paths, text: str) -> None:
    try:
        with open(paths.logs_dir / "vm-start.log", "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError:
        pass


def _close_sway() -> None:
    if os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
        run_cmd(["swaymsg", "exit"], timeout=10)


def vm_start_main() -> int:
    paths = pth.Paths()
    payload = read_launch()
    mode = payload.get("mode", "vgpu")
    _log_line(paths, f"=== vm-start mode={mode} {time.strftime('%F %T')} ===")
    code = 1
    if mode == "passthrough":
        code = start_passthrough(payload, paths)
    else:
        rc, out = reimsctl.run_ctl(
            ["start", pth.VM_NAME], paths, timeout=None,
            on_line=lambda line: _log_line(paths, line),
        )
        code = rc
        if rc != 0:
            _log_line(paths, f"reims-ctl start 失败: {out[-2000:] if out else ''}")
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
