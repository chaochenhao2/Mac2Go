#!/bin/sh
# 在 Alpine live 构建机里运行（由 tools/build.py 通过串口自动执行）。
# 目标盘：/dev/vda
#   vda1  1G  ESP (FAT32, label MAC2GO_ESP)  -> /boot (systemd-boot + 内核)
#   vda2  剩余 ext4 (label MAC2GO)            -> /（根文件系统 + /var/lib/mac2go 持久数据）
# 两个只读 vvfat 盘：
#   /dev/vdb -> /mnt/payload  （工程脚本与 rootfs 叠加层）
#   /dev/vdc -> /mnt/cache    （archlinux-bootstrap.tar.zst、reims-vgpu tar.gz）
set -eu

PAYLOAD=/mnt/payload
CACHE=/mnt/cache
TARGET=/mnt/target

log() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
fail() { printf '\n\033[1;31mMAC2GO_BUILD_FAIL: %s\033[0m\n' "$*"; poweroff -f >/dev/null 2>&1 || true; exit 1; }
trap 'fail "脚本在第 $LINENO 行失败"' EXIT

log "挂载只读载荷盘"
mkdir -p "$PAYLOAD" "$CACHE"
modprobe vfat 2>/dev/null || true
modprobe nls_cp437 2>/dev/null || true
modprobe nls_iso8859_1 2>/dev/null || true
modprobe nls_utf8 2>/dev/null || true

mount_vfat() {
    # 已挂载则直接成功（外层可能已经挂好载荷盘）
    if grep -qs " $2 " /proc/mounts; then
        echo "$2 已挂载"
        return 0
    fi
    # QEMU vvfat 可能带分区表（/dev/vdb1）也可能直接是裸 FAT（/dev/vdb）
    for part in "$1"1 "$1"2 "$1"; do
        if mount -t vfat -o ro "$part" "$2" 2>/dev/null; then
            echo "mounted $part at $2"
            return 0
        fi
    done
    return 1
}
mount_vfat /dev/vdb "$PAYLOAD" || fail "挂载载荷盘 /dev/vdb 到 $PAYLOAD 失败"
mount_vfat /dev/vdc "$CACHE" || fail "挂载缓存盘 /dev/vdc 到 $CACHE 失败"
ls "$PAYLOAD" | head
ls -la "$CACHE" | head

log "配置 Alpine 软件源（清华镜像）并安装分区/压缩/编译工具"
MAJMIN=$(cut -d. -f1,2 /etc/alpine-release)
cat > /etc/apk/repositories <<EOF
https://mirrors.tuna.tsinghua.edu.cn/alpine/v${MAJMIN}/main
https://mirrors.tuna.tsinghua.edu.cn/alpine/v${MAJMIN}/community
EOF
apk add --no-cache parted e2fsprogs dosfstools util-linux tar zstd gcc musl-dev linux-headers bash xz || fail "apk add 失败"

log "分区 /dev/vda"
parted -s -a optimal /dev/vda mklabel gpt \
    mkpart ESP fat32 1MiB 1025MiB \
    mkpart root ext4 1025MiB 100% \
    set 1 esp on || fail "parted 失败"
partprobe /dev/vda 2>/dev/null || true
sleep 1
ls -la /dev/vda* || true
mkfs.vfat -F 32 -n MAC2GO_ESP /dev/vda1 || fail "mkfs.vfat 失败"
mkfs.ext4 -F -q -L MAC2GO /dev/vda2 || fail "mkfs.ext4 失败"

log "挂载目标分区并解包 Arch Linux bootstrap"
mkdir -p "$TARGET"
mount /dev/vda2 "$TARGET" || fail "挂载根分区失败"

tar --zstd --xattrs --xattrs-include='*' -xf "$CACHE/archlinux-bootstrap.tar.zst" -C "$TARGET" || fail "解包 bootstrap 失败"
TOP=$(ls -d "$TARGET"/root.* 2>/dev/null | head -n1 || true)
if [ -n "$TOP" ]; then
    # 用 bash 处理 dotglob，把 bootstrap 顶层根目录内容上移
    bash -c "shopt -s dotglob nullglob; mv '$TOP'/* '$TARGET'/ && rmdir '$TOP'"
fi
# bootstrap 解包完成后再挂 ESP（否则 /mnt/target/boot 被占住，mv 会 EBUSY）
mkdir -p "$TARGET/boot"
mount /dev/vda1 "$TARGET/boot" || fail "挂载 ESP 失败"

log "写入清华 Arch 镜像源与 DNS"
cat > "$TARGET/etc/pacman.d/mirrorlist" <<'EOF'
Server = https://mirrors.tuna.tsinghua.edu.cn/archlinux/$repo/os/$arch
EOF
cp /etc/resolv.conf "$TARGET/etc/resolv.conf"

log "准备 chroot 环境"
mount -t proc proc "$TARGET/proc" || true
mount --rbind /sys "$TARGET/sys" || true
mount --rbind /dev "$TARGET/dev" || true
mkdir -p "$TARGET/run"

log "编译全局热键守护进程（musl 静态链接，可跨发行版运行）"
mkdir -p "$TARGET/usr/local/bin"
gcc -O2 -Wall -Wextra -static -o "$TARGET/usr/local/bin/mac2go-hotkeyd" \
    "$PAYLOAD/src/hotkeyd/mac2go-hotkeyd.c" || fail "编译 mac2go-hotkeyd 失败"
chmod 755 "$TARGET/usr/local/bin/mac2go-hotkeyd"

log "拷贝构建载荷到目标根"
rm -rf "$TARGET/root/mac2go-payload"
mkdir -p "$TARGET/root/mac2go-payload"
cp -a "$PAYLOAD/rootfs" "$TARGET/root/mac2go-payload/rootfs"
cp -a "$PAYLOAD/scripts" "$TARGET/root/mac2go-payload/scripts"
cp -a "$PAYLOAD/src" "$TARGET/root/mac2go-payload/src"
[ -d "$PAYLOAD/usercache" ] && cp -a "$PAYLOAD/usercache" "$TARGET/root/mac2go-payload/usercache"
cp "$CACHE/reims-vgpu-linux-x86_64.tar.gz" "$TARGET/root/mac2go-payload/reims-vgpu.tar.gz"

log "进入 Arch chroot 执行 target-setup.sh"
chroot "$TARGET" /usr/bin/env -i HOME=/root TERM=linux PATH=/usr/local/sbin:/usr/local/bin:/usr/bin:/bin \
    /bin/bash -e /root/mac2go-payload/scripts/target-setup.sh || fail "target-setup.sh 失败"

log "清理挂载"
sync
umount "$TARGET/boot" 2>/dev/null || umount -l "$TARGET/boot" 2>/dev/null || true
umount -R "$TARGET" 2>/dev/null || umount -l "$TARGET" 2>/dev/null || true

trap - EXIT
log "构建完成"
echo "MAC2GO_BUILD_OK"
poweroff -f >/dev/null 2>&1 || true
