"""路径与持久化目录。

默认持久化根目录是 /var/lib/mac2go（systemd 的 mac2go-data.service 会把
LABEL=MAC2GO_DATA 的分区挂到这里；如果是整盘镜像安装，它直接位于可写的根分区上）。
可以用环境变量 MAC2GO_DATA_DIR 覆盖（测试用）。
"""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "Mac2Go"
VM_NAME = "mac"
DATA_PARTITION_LABEL = "MAC2GO_DATA"

# 决定“根分区是否持久可写”的假目录列表：这些目录在只读/overlay 的 live 环境里也能看到，
# 但写进去不会保留。我们的判定放在 runtime 模块里。
_FALLBACK_DIR = Path("/tmp/mac2go-data")


def preferred_data_dir() -> Path:
    return Path(os.environ.get("MAC2GO_DATA_DIR", "/var/lib/mac2go"))


def is_root_writable() -> bool:
    """根文件系统是 ext4/xfs/btrfs/f2fs 时认为写入会持久化（整盘镜像场景）。"""
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                device, mountpoint, fstype = parts[0], parts[1], parts[2]
                if mountpoint == "/":
                    return fstype in ("ext4", "ext3", "xfs", "btrfs", "f2fs", "ntfs3")
    except OSError:
        pass
    return False


class Paths:
    """一次解析好所有路径；在程序启动时调用一次，之后全局复用。"""

    def __init__(self) -> None:
        want = preferred_data_dir()
        self.persistent = True
        self.note = ""
        try:
            want.mkdir(parents=True, exist_ok=True)
            probe = want / ".mac2go-write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            self.data_dir = want
        except OSError:
            self.data_dir = _FALLBACK_DIR
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.persistent = False
            self.note = "持久分区不可写，已退回临时目录（重启后配置丢失）"

        # 即便能写，如果根是 overlay/squashfs 且没挂到 MAC2GO_DATA，也提醒不持久
        if self.persistent and not is_root_writable():
            try:
                mountpoint = self._find_mount_source(self.data_dir)
            except OSError:
                mountpoint = ""
            if mountpoint in ("overlay", "tmpfs", "ramfs", "squashfs"):
                self.persistent = False
                self.note = "未找到持久化分区：本次配置写入临时层，重启后丢失"

        self.wifi_json = self.data_dir / "wifi.json"
        self.state_json = self.data_dir / "state.json"
        self.logs_dir = self.data_dir / "logs"
        self.vms_dir = self.data_dir / "vms"
        self.vm_dir = self.vms_dir / VM_NAME
        self.config_dir = self.data_dir / "config"
        self.xdg_data_dir = self.data_dir / "data"
        self.cache_dir = self.data_dir / "cache"
        self.home_dir = self.data_dir / "home"
        self.installers_dir = self.data_dir / "data" / "reims-ctl" / "installers"
        for d in (
            self.logs_dir,
            self.vms_dir,
            self.config_dir,
            self.xdg_data_dir,
            self.cache_dir,
            self.home_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _find_mount_source(path: Path) -> str:
        target = str(path.resolve())
        best = ("", "")
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp, fstype = parts[1], parts[2]
                if target == mp or target.startswith(mp.rstrip("/") + "/"):
                    if len(mp) >= len(best[0]):
                        best = (mp, fstype)
        return best[1]


# 运行时全局
RUNTIME_DIR = Path("/run/mac2go")
