"""硬件检测：GPU、IOMMU、VFIO 可行性、显示分辨率。

模式判定规则：
- 直通（vfio）优先条件：IOMMU 已启用 + 有 vfio-pci 模块 + 存在一块非主显示（非 boot_vga）
  的 AMD 独显 + 其 IOMMU 组只包含 GPU 自身功能（显示/音频）+ 宿主机还有另一块显示 GPU。
  macOS 原生只支持部分 AMD 显卡，所以 NVIDIA / Intel 独显不用于直通。
- 否则走 Reims vGPU（Metal → Vulkan），核显（如 Radeon 780M）也能用。
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import reimsctl

VENDORS = {
    0x1002: "AMD",
    0x8086: "Intel",
    0x10DE: "NVIDIA",
    0x1A03: "ASPEED",
    0x1234: "QEMU",
    0x1AF4: "Red Hat",
    0x1414: "Microsoft",
    0x15AD: "VMware",
    0x1B36: "Red Hat",
    0x102B: "Matrox",
}


@dataclass
class Gpu:
    pci: str = ""
    vendor: int = 0
    device: int = 0
    driver: str = ""
    boot_vga: bool = False
    iommu_group: int = -1
    name: str = ""
    vulkan_icd: str = ""

    @property
    def vendor_name(self) -> str:
        return VENDORS.get(self.vendor, f"0x{self.vendor:04x}")

    @property
    def label(self) -> str:
        base = self.name or f"{self.vendor_name} GPU"
        return f"{base} [{self.vendor:04x}:{self.device:04x}]"


def _read(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default


def _read_hex(path: Path) -> int:
    txt = _read(path)
    try:
        return int(txt, 16)
    except ValueError:
        return 0


def _read_int(path: Path, default: int = 0) -> int:
    try:
        return int(_read(path))
    except ValueError:
        return default


def list_gpus() -> list[Gpu]:
    gpus: list[Gpu] = []
    seen: set[str] = set()
    for card in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
        name = os.path.basename(card)
        if not re.fullmatch(r"card\d+", name):
            continue
        dev = Path(card) / "device"
        if not dev.exists():
            continue
        real = os.path.realpath(dev)
        pci = os.path.basename(real)
        if not re.match(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$", pci):
            pci = f"drm-{name}"
        if pci in seen:
            continue
        seen.add(pci)
        driver_link = dev / "driver"
        driver = os.path.basename(os.path.realpath(driver_link)) if driver_link.exists() else ""
        group_link = Path("/sys/bus/pci/devices") / pci / "iommu_group"
        group = -1
        if group_link.exists():
            try:
                group = int(os.path.basename(os.path.realpath(group_link)))
            except ValueError:
                group = -1
        gpus.append(Gpu(
            pci=pci,
            vendor=_read_hex(dev / "vendor"),
            device=_read_hex(dev / "device"),
            driver=driver,
            boot_vga=_read_int(dev / "boot_vga") == 1,
            iommu_group=group,
        ))
    return gpus


def iommu_enabled() -> bool:
    try:
        groups = os.listdir("/sys/kernel/iommu_groups")
    except OSError:
        return False
    return len(groups) > 0


def vfio_available() -> bool:
    for pattern in (
        "/usr/lib/modules/*/kernel/drivers/vfio/vfio.ko*",
        "/usr/lib/modules/*/kernel/drivers/vfio/pci/vfio-pci.ko*",
        "/lib/modules/*/kernel/drivers/vfio/pci/vfio-pci.ko*",
    ):
        if glob.glob(pattern):
            return True
    # 有些内核把 vfio-pci 内建
    return Path("/sys/bus/pci/drivers/vfio-pci").exists()


def _dev_class(pci: str) -> int:
    txt = _read(Path("/sys/bus/pci/devices") / pci / "class")
    try:
        return int(txt, 16)
    except ValueError:
        return 0


def _group_devices(group: int) -> list[str]:
    if group < 0:
        return []
    p = Path("/sys/kernel/iommu_groups") / str(group) / "devices"
    try:
        return sorted(os.listdir(p))
    except OSError:
        return []


def _group_is_safe(gpu: Gpu) -> tuple[bool, str]:
    if gpu.iommu_group < 0:
        return False, "该显卡没有独立的 IOMMU 组"
    devs = _group_devices(gpu.iommu_group)
    if not devs:
        return False, "读取不到 IOMMU 组内设备"
    bad = []
    for pci in devs:
        cls = _dev_class(pci)
        vendor = _read_hex(Path("/sys/bus/pci/devices") / pci / "vendor")
        is_display = (cls >> 16) == 0x03
        is_audio = (cls >> 16) == 0x04 and ((cls >> 8) & 0xFF) == 0x03
        if vendor != gpu.vendor or not (is_display or is_audio):
            bad.append(pci)
    if bad:
        return False, "IOMMU 组里混有其他设备（" + ", ".join(bad[:3]) + "），需要 ACS 拆分"
    return True, ""


def pick_passthrough_gpu(gpus: list[Gpu]) -> tuple[Gpu | None, str]:
    if not iommu_enabled():
        return None, "IOMMU 未启用"
    if not vfio_available():
        return None, "缺少 vfio-pci 模块"
    others = [g for g in gpus if g.boot_vga] or gpus
    for g in gpus:
        if g.boot_vga:
            continue
        if g.vendor != 0x1002:
            continue  # macOS 原生只有部分 AMD 独显能直通
        host_has_display = any(o.pci != g.pci and o.boot_vga for o in gpus)
        if not host_has_display:
            continue
        ok, why = _group_is_safe(g)
        if ok:
            return g, ""
    if not any(not g.boot_vga for g in gpus):
        return None, "只有一块显卡（核显/主显卡），直通后宿主机没有显示输出"
    if not any(g.vendor == 0x1002 and not g.boot_vga for g in gpus):
        return None, "没有可直通的 AMD 独显（macOS 原生仅支持部分 AMD 显卡）"
    return None, "独显的 IOMMU 组不满足直通条件"


def detect_resolution() -> str:
    override = os.environ.get("MAC2GO_RESOLUTION", "").strip()
    if re.fullmatch(r"\d{3,5}x\d{3,5}", override):
        return override
    best = ""
    for status_file in sorted(glob.glob("/sys/class/drm/card[0-9]*-*/status")):
        if _read(Path(status_file)) != "connected":
            continue
        modes_file = Path(status_file).with_name("modes")
        try:
            modes = modes_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            modes = []
        for m in modes:
            m = m.strip()
            if re.fullmatch(r"\d{3,5}x\d{3,5}", m):
                # 取像素面积最大的模式作为全屏分辨率
                try:
                    w, h = (int(x) for x in m.split("x"))
                except ValueError:
                    continue
                if not best:
                    best = m
                else:
                    bw, bh = (int(x) for x in best.split("x"))
                    if w * h > bw * bh:
                        best = m
                break
        if best:
            break
    return best or "1920x1080"


def detect(paths) -> dict:
    gpus = list_gpus()
    iommu = iommu_enabled()
    vfio = vfio_available()
    rc_gpus = reimsctl.gpus(paths)
    # 用 reims-ctl 报的 GPU 名字和 Vulkan ICD 回填到 sysfs 列表
    for item in rc_gpus:
        v = item.get("vendor")
        d = item.get("device")
        for g in gpus:
            if g.vendor == v and g.device == d:
                g.name = item.get("name", g.name)
                g.vulkan_icd = item.get("icd", "")
    vk_real = [x for x in rc_gpus if not x.get("is_cpu")]
    llvmpipe_only = bool(rc_gpus) and not vk_real

    pt_gpu, pt_reason = pick_passthrough_gpu(gpus)
    if pt_gpu is not None:
        mode = "passthrough"
        mode_reason = f"可直通：{pt_gpu.label}"
    else:
        mode = "vgpu"
        mode_reason = "使用 Reims vGPU（Metal → Vulkan）"

    force = os.environ.get("MAC2GO_FORCE_MODE", "").strip().lower()
    if force == "vgpu":
        mode = "vgpu"
        mode_reason = "手动选择：Reims vGPU（Metal → Vulkan）"
    elif force == "passthrough" and pt_gpu is not None:
        mode = "passthrough"
        mode_reason = f"手动选择直通：{pt_gpu.label}"

    return {
        "gpus": gpus,
        "iommu": iommu,
        "vfio": vfio,
        "rc_gpus": rc_gpus,
        "vk_real": vk_real,
        "llvmpipe_only": llvmpipe_only,
        "mode": mode,
        "mode_reason": mode_reason,
        "passthrough_gpu": pt_gpu,
        "passthrough_reason": pt_reason,
        "resolution": detect_resolution(),
    }
