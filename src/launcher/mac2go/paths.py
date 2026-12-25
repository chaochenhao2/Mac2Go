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


def _ctl_dir_for_reims_ctl(vm_dir: Path) -> str:
    """传给 reims-ctl `--dir` 的 VM 目录路径。

    reims-ctl 在 Linux 上会把 QMP socket 放在 VM 目录里（`<dir>/qmp.sock`，仅当该路径
    不足 100 字节）；但共享 exFAT 分区不支持 Unix socket（QEMU -qmp bind 会 EPERM）。
    把路径用 `/./` 填充到 >= 100 字节后，reims-ctl 会改用 XDG_RUNTIME_DIR（tmpfs）下
    的哈希 .qmp socket，而路径本身仍解析到同一个目录。
    """
    raw = str(vm_dir)
    if len(raw) + len("/qmp.sock") >= 100:
        return raw
    parent, _, name = raw.rpartition("/")
    pad = ""
    while len(parent + pad + "/" + name) + len("/qmp.sock") < 100:
        pad += "/."
    return parent + pad + "/" + name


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

        self.logs_dir = self.data_dir / "logs"
        self.config_dir = self.data_dir / "config"
        self.cache_dir = self.data_dir / "cache"
        self.home_dir = self.data_dir / "home"

        # 共享 exFAT 分区（/var/lib/mac2go/shared，由 mac2go-data-mount 挂载）：
        # 如果有，就把 macOS 虚拟磁盘、恢复镜像以及 WiFi/状态配置放到这个 exFAT 分区里，
        # 和用户的普通文件在一起，Windows / macOS 插上移动硬盘也能直接看到并使用剩余空间；
        # 重刷系统镜像（只写 p1/p2）时 WiFi 等配置不会丢，同时增量写盘也不会碰这个分区。
        share = self.data_dir / "shared"
        self.shared_dir: Path | None = None
        try:
            if (share / ".mac2go-ready").exists() and os.access(share, os.W_OK):
                self.shared_dir = share
        except OSError:
            self.shared_dir = None

        if self.shared_dir is not None:
            root = self.shared_dir / "Mac2Go"
            self.vms_dir = root
            self.vm_dir = root / "macos"
            self.xdg_data_dir = root / "data"
            self.installers_dir = self.xdg_data_dir / "reims-ctl" / "installers"
            self.settings_dir = root / "config"
        else:
            self.vms_dir = self.data_dir / "vms"
            self.vm_dir = self.vms_dir / VM_NAME
            self.xdg_data_dir = self.data_dir / "data"
            self.installers_dir = self.xdg_data_dir / "reims-ctl" / "installers"
            self.settings_dir = self.data_dir

        self.wifi_json = self.settings_dir / "wifi.json"
        self.state_json = self.settings_dir / "state.json"
        # 启动偏好（网络 / 模式 / 分辨率 / 自动启动开关）：存在且通过校验才自动启动
        self.preferences_json = self.settings_dir / "preferences.json"
        # reims-ctl 的注册表（vms.toml / install.toml 等）也放到共享分区，重刷系统镜像后
        # 仍能认出 p3 上的现有 VM，不会因为丢注册表把已下载/已安装的 VM 当作空盘重建。
        self.xdg_config_dir = self.settings_dir

        # 给 reims-ctl 用的目录路径（共享 exFAT 上做路径长度填充以避开 socket 限制）
        self.vm_dir_ctl = _ctl_dir_for_reims_ctl(self.vm_dir)

        for d in (
            self.logs_dir,
            self.vms_dir,
            self.vm_dir,
            self.config_dir,
            self.xdg_data_dir,
            self.cache_dir,
            self.home_dir,
            self.settings_dir,
        ):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    @property
    def storage_note(self) -> str:
        if self.shared_dir is not None:
            return f"共享 exFAT 分区：{self.shared_dir}（macOS 磁盘、恢复镜像、WiFi 配置与你的普通文件都在这里）"
        return f"未检测到共享 exFAT 分区：macOS 磁盘放在根分区 {self.data_dir}"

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
