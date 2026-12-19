#!/usr/bin/env python3
"""在 Windows 上构建 Mac2Go 目标磁盘镜像（不用 WSL）。

流程：
  1. 把工程里的 rootfs / scripts / src 复制到 D:/_work/mac2go-payload（vvfat 载荷盘）
  2. 从 Alpine virt ISO 里提取 vmlinuz-virt / initramfs-virt（7z）
  3. 用 QEMU + WHPX 启动 Alpine 构建机：Alpine initramfs 直接跑在内存里，
     挂载载荷盘与缓存盘，把目标盘（out/mac2go.img，即 /dev/vda）分区格式化，
     解包 Arch Linux bootstrap，chroot 安装软件包与 Mac2Go 文件
  4. 通过串口自动登录 root 并执行 scripts/builder-run.sh，实时输出日志

用法（在工程根目录）：
  python tools/build.py              # 增量：已有 out/mac2go.img 则保留
  python tools/build.py --fresh      # 删除旧镜像重新构建
  python tools/build.py --size 10G   # 目标镜像大小（默认 10G）
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
CACHE_DIR = Path("D:/_work/reims-cache")
PAYLOAD_DIR = Path("D:/_work/mac2go-payload")
# vvfat 缓存盘只放构建真正需要的三个大文件（vvfat 对目录大小有限制，不能把杂项都塞进去）
VVFAT_CACHE_DIR = Path("D:/_work/mac2go-cache")
OUT_DIR = WORKSPACE / "out"
IMAGE_PATH = OUT_DIR / "mac2go.img"
LOG_PATH = OUT_DIR / "build.log"

QEMU = Path("D:/Program Files/qemu/qemu-system-x86_64.exe")
QEMU_IMG = Path("D:/Program Files/qemu/qemu-img.exe")
SEVEN_ZIP = Path("D:/Program Files/7-Zip/7z.exe")

ALPINE_ISO = CACHE_DIR / "alpine-virt.iso"
BOOTSTRAP = CACHE_DIR / "archlinux-bootstrap.tar.zst"
REIMS_TAR = CACHE_DIR / "reims-vgpu-linux-x86_64.tar.gz"
KERNEL_DIR = CACHE_DIR / "alpine-extract"
PORT = 5599


def stage_payload() -> None:
    if PAYLOAD_DIR.exists():
        shutil.rmtree(PAYLOAD_DIR)
    PAYLOAD_DIR.mkdir(parents=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".git")
    for name in ("rootfs", "scripts", "src"):
        shutil.copytree(WORKSPACE / name, PAYLOAD_DIR / name, ignore=ignore)
    print(f"[build] 载荷已复制到 {PAYLOAD_DIR}")


def extract_alpine_boot() -> tuple[Path, Path]:
    if KERNEL_DIR.exists():
        shutil.rmtree(KERNEL_DIR)
    KERNEL_DIR.mkdir(parents=True)
    print("[build] 提取 Alpine 内核与 initramfs …")
    cmd = [str(SEVEN_ZIP), "x", "-y", f"-o{KERNEL_DIR}", str(ALPINE_ISO),
           "boot/vmlinuz-virt", "boot/initramfs-virt"]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"7z 提取失败:\n{r.stdout}\n{r.stderr}")
    kernel = next(KERNEL_DIR.rglob("vmlinuz-virt"), None)
    initrd = next(KERNEL_DIR.rglob("initramfs-virt"), None)
    if not kernel or not initrd:
        listing = list(KERNEL_DIR.rglob("*"))
        raise SystemExit(f"没找到 vmlinuz-virt / initramfs-virt，已提取: {[str(p) for p in listing[:20]]}")
    print(f"[build] 内核 {kernel} ({kernel.stat().st_size} 字节)，initramfs {initrd}")
    return kernel, initrd


def ensure_image(size: str, fresh: bool) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if fresh and IMAGE_PATH.exists():
        IMAGE_PATH.unlink()
    if not IMAGE_PATH.exists():
        print(f"[build] 创建目标镜像 {IMAGE_PATH} ({size}) …")
        r = subprocess.run([str(QEMU_IMG), "create", "-f", "raw", str(IMAGE_PATH), size],
                           capture_output=True, text=True, errors="replace")
        if r.returncode != 0:
            raise SystemExit(f"创建镜像失败: {r.stdout}\n{r.stderr}")
    else:
        print(f"[build] 复用已有镜像 {IMAGE_PATH}")
    # 空间检查
    free = shutil.disk_usage(str(OUT_DIR)).free
    print(f"[build] out 所在分区剩余空间 {free / 1024**3:.1f} GiB")


class SerialSession:
    def __init__(self, port: int, log_file: Path) -> None:
        self.port = port
        self.log_file = log_file
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.sock: socket.socket | None = None
        self.thread: threading.Thread | None = None

    def connect(self, timeout: float = 20) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
                break
            except OSError:
                time.sleep(0.3)
        if self.sock is None:
            raise SystemExit("连不上 QEMU 串口，构建机可能没有启动")
        self.sock.settimeout(0.2)
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()

    def _reader(self) -> None:
        assert self.sock is not None
        f = open(self.log_file, "ab")
        while not self.stop.is_set():
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            f.write(data)
            f.flush()
            with self.lock:
                self.buf.extend(data)
            sys.stdout.write(data.decode("utf-8", errors="replace"))
            sys.stdout.flush()
        f.close()

    def send(self, text: str) -> None:
        assert self.sock is not None
        self.sock.sendall(text.encode("utf-8"))

    def wait_for(self, needles: list[str], timeout: float, start: int = 0) -> tuple[int, str]:
        """等待任意一个子串出现；返回 (匹配位置, 匹配到的串)。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                text = self.buf[start:].decode("utf-8", errors="replace")
            for n in needles:
                if n in text:
                    return start + len(text[:text.index(n)].encode("utf-8")), n
            time.sleep(0.2)
        tail = self.buf[-2000:].decode("utf-8", errors="replace")
        raise TimeoutError(f"等待 {needles} 超时，最后输出：\n{tail}")

    def close(self) -> None:
        self.stop.set()
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass


def run_build(timeout: float, keep_running: bool) -> int:
    kernel, initrd = extract_alpine_boot()
    ensure_image(SIZE, FRESH)

    LOG_PATH.write_bytes(b"")

    VVFAT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for src in (ALPINE_ISO, BOOTSTRAP, REIMS_TAR):
        dst = VVFAT_CACHE_DIR / src.name
        if dst.exists() and dst.stat().st_size == src.stat().st_size:
            continue
        if dst.exists():
            dst.unlink()
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)
    print(f"[build] vvfat 缓存目录: {VVFAT_CACHE_DIR} ({sum(p.stat().st_size for p in VVFAT_CACHE_DIR.iterdir()) / 1048576:.1f} MiB)")

    # 相对 D:\ 的路径，避免 vvfat 解析盘符冒号
    payload_rel = "_work/mac2go-payload"
    cache_rel = "_work/mac2go-cache"
    image_rel = str(IMAGE_PATH).replace("\\", "/")

    cmd = [
        str(QEMU),
        "-accel", "whpx",
        "-smp", "4", "-m", "4096",
        "-kernel", str(kernel), "-initrd", str(initrd),
        "-append",
        "console=ttyS0,115200 quiet "
        "modules=loop,squashfs,sd-mod,usb-storage,sr_mod,virtio_blk,virtio_net,virtio_pci,virtio_scsi,"
        "vfat,nls_cp437,nls_iso8859_1,nls_utf8",
        "-drive", f"file={ALPINE_ISO},format=raw,media=cdrom,readonly=on",
        "-drive", f"file={image_rel},format=raw,if=virtio,cache=unsafe",
        "-drive", f"file=fat:rw:{payload_rel},format=raw,if=virtio",
        "-drive", f"file=fat:rw:{cache_rel},format=raw,if=virtio",
        "-nic", "user,model=virtio-net-pci",
        "-serial", f"tcp:127.0.0.1:{PORT},server=on,wait=off",
        "-display", "none",
        "-no-reboot",
    ]
    print("[build] 启动 QEMU 构建机：", " ".join(cmd))
    proc = subprocess.Popen(cmd, cwd="D:/")
    sess = SerialSession(PORT, LOG_PATH)
    rc = 1
    try:
        sess.connect(timeout=30)
        pos, _ = sess.wait_for(["login:", "MAC2GO_BUILD_OK", "MAC2GO_BUILD_FAIL"], timeout=120)
        if _ != "login:":
            raise SystemExit(f"构建机异常结束: {_}")
        time.sleep(0.5)
        sess.send("root\n")
        sess.wait_for(["~ #", "# "], timeout=60, start=pos)
        time.sleep(0.3)
        # 关闭串口回显，避免命令行里的标记文本被当作输出匹配
        sess.send("stty -echo\n")
        time.sleep(0.5)
        init_cmd = (
            "mkdir -p /mnt/payload /mnt/cache; modprobe vfat; modprobe nls_cp437; "
            "modprobe nls_iso8859_1; modprobe nls_utf8; "
            "ip link set eth0 up 2>/dev/null; udhcpc -i eth0 -q -n -t 4 >/dev/null 2>&1; "
            "printf 'nameserver 10.0.2.3\\n' > /etc/resolv.conf; "
            "ip -4 addr show eth0 | grep inet; cat /etc/resolv.conf; "
            "ls -l /dev/vd*; "
            "OK=; for d in /dev/vdb1 /dev/vdb2 /dev/vdb; do "
            "mount -t vfat -o ro \"$d\" /mnt/payload 2>/dev/null && OK=$d && break; done; "
            "if [ -z \"$OK\" ]; then echo MAC2GO_PAYLOAD_MOUNT_FAIL; "
            "else echo MAC2GO_PAYLOAD_READY; sh /mnt/payload/scripts/builder-run.sh 2>&1; "
            "echo MAC2GO_SHELL_RC=$?; fi\n"
        )
        time.sleep(0.5)
        sess.send(init_cmd)
        pos2, marker = sess.wait_for(
            ["MAC2GO_PAYLOAD_READY", "MAC2GO_PAYLOAD_MOUNT_FAIL", "MAC2GO_BUILD_OK", "MAC2GO_BUILD_FAIL"],
            timeout=120,
        )
        if marker != "MAC2GO_PAYLOAD_READY":
            print(f"[build] 载荷挂载阶段就出问题：{marker}")
            return 1
        try:
            _, marker = sess.wait_for(
                ["MAC2GO_BUILD_OK", "MAC2GO_BUILD_FAIL", "MAC2GO_SHELL_RC="],
                timeout=timeout, start=pos2,
            )
        except TimeoutError as exc:
            print(f"[build] 构建超时：{exc}")
            return 2
        print(f"\n[build] 结束标记：{marker}")
        rc = 0 if marker == "MAC2GO_BUILD_OK" else 3
        time.sleep(4)
    finally:
        sess.close()
        if not keep_running:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    return rc


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true", help="删除旧镜像重新构建")
    ap.add_argument("--size", default="10G", help="目标镜像大小（默认 10G；稀疏写入，实际占用取决于系统体积）")
    ap.add_argument("--timeout", type=float, default=3600, help="构建超时秒数")
    ap.add_argument("--keep-running", action="store_true", help="结束后不关闭 QEMU（调试用）")
    args = ap.parse_args()
    SIZE = args.size
    FRESH = args.fresh
    for p in (QEMU, QEMU_IMG, SEVEN_ZIP):
        if not p.exists():
            raise SystemExit(f"缺少工具: {p}")
    for p in (ALPINE_ISO, BOOTSTRAP, REIMS_TAR):
        if not p.exists():
            raise SystemExit(f"缺少缓存文件: {p}")
    stage_payload()
    sys.exit(run_build(args.timeout, args.keep_running))
