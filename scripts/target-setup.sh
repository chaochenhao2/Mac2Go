#!/bin/bash
# 在目标根文件系统（chroot）里执行：安装 Arch 软件包、配置内核/initramfs、安装
# reims-vgpu、叠加 Mac2Go 文件与 systemd 单元、装 systemd-boot。
set -euo pipefail
export LC_ALL=C
PAYLOAD=/root/mac2go-payload
ROOTFS="$PAYLOAD/rootfs"

log() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

log "初始化 pacman 密钥环并全面更新"
sed -i 's/^#ParallelDownloads.*/ParallelDownloads = 8/' /etc/pacman.conf || true
sed -i 's/^#Color/Color/' /etc/pacman.conf || true
# 只保留清华源
cat > /etc/pacman.d/mirrorlist <<'EOF'
Server = https://mirrors.tuna.tsinghua.edu.cn/archlinux/$repo/os/$arch
Server = https://mirrors.ustc.edu.cn/archlinux/$repo/os/$arch
Server = https://mirrors.aliyun.com/archlinux/$repo/os/$arch
EOF
if ! pacman-key --list-keys >/dev/null 2>&1 || [ -z "$(pacman-key --list-keys 2>/dev/null | head -n1)" ]; then
    log "生成 pacman keyring"
    pacman-key --init || true
    pacman-key --populate archlinux || true
fi
if ! pacman -Sy --noconfirm archlinux-keyring; then
    log "密钥环更新失败，临时关闭签名校验继续"
    cp /etc/pacman.conf /etc/pacman.conf.bak
    sed -i 's/^SigLevel.*/SigLevel = Never/' /etc/pacman.conf
    pacman -Sy --noconfirm archlinux-keyring
fi
pacman -Syu --noconfirm archlinux-keyring || true

log "安装软件包"
mapfile -t PKGS < <(grep -vE '^\s*(#|$)' "$PAYLOAD/scripts/packages.txt")
pacman -S --noconfirm --needed "${PKGS[@]}"

log "基础系统配置"
echo 'LANG=C.UTF-8' > /etc/locale.conf
echo 'en_US.UTF-8 UTF-8' > /etc/locale.gen
locale-gen || true
echo 'KEYMAP=us' > /etc/vconsole.conf
echo 'mac2go' > /etc/hostname
cat > /etc/hosts <<'EOF'
127.0.0.1 localhost
::1 localhost
127.0.1.1 mac2go.localdomain mac2go
EOF
ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime
hwclock --systohc 2>/dev/null || true

# 持久数据目录
mkdir -p /var/lib/mac2go/vms /var/lib/mac2go/logs /var/lib/mac2go/config /var/lib/mac2go/data /var/lib/mac2go/cache /var/lib/mac2go/home
chown -R 1000:1000 /var/lib/mac2go

log "安装 reims-vgpu（预编译发行包）"
rm -rf /opt/reims-vgpu
tar -xzf "$PAYLOAD/reims-vgpu.tar.gz" -C /opt
TOP=$(ls -d /opt/reims-vgpu-* 2>/dev/null | head -n1)
[ -n "$TOP" ] && mv "$TOP" /opt/reims-vgpu
[ -d /opt/reims-vgpu/bin ] || { echo "reims-vgpu 发行包结构异常：找不到 /opt/reims-vgpu/bin" >&2; ls -la /opt/reims-vgpu >&2 || true; exit 1; }
printf '# Mac2Go 打包：由系统更新，reims-ctl update 不自行编译\nupdate = "sudo pacman -Syu"\n' > /opt/reims-vgpu/packaged.toml
chmod 644 /opt/reims-vgpu/packaged.toml
ln -sf /opt/reims-vgpu/bin/reims-ctl /usr/bin/reims-ctl
# reims-util 换成 Mac2Go 包装脚本：opencore 子命令自动追加 --verbose-boot（内核 -v）
if [ -e /opt/reims-vgpu/bin/reims-util ] && [ ! -e /opt/reims-vgpu/bin/reims-util.real ]; then
    mv /opt/reims-vgpu/bin/reims-util /opt/reims-vgpu/bin/reims-util.real
fi
if [ -e /opt/reims-vgpu/bin/reims-util.real ]; then
    ln -sf /usr/local/bin/mac2go-reims-util /opt/reims-vgpu/bin/reims-util
    ln -sf /usr/local/bin/mac2go-reims-util /usr/bin/reims-util
elif [ -e /opt/reims-vgpu/bin/reims-util ]; then
    ln -sf /opt/reims-vgpu/bin/reims-util /usr/bin/reims-util
fi
[ -e /opt/reims-vgpu/bin/reims-restore ] && ln -sf /opt/reims-vgpu/bin/reims-restore /usr/bin/reims-restore
chmod 755 /opt/reims-vgpu/bin/reims-ctl /opt/reims-vgpu/bin/reims-restore 2>/dev/null || true
[ -e /opt/reims-vgpu/bin/reims-util.real ] && chmod 755 /opt/reims-vgpu/bin/reims-util.real
if [ -e /opt/reims-vgpu/bin/reims-util ] && [ ! -L /opt/reims-vgpu/bin/reims-util ]; then chmod 755 /opt/reims-vgpu/bin/reims-util; fi

# 上游要求的内核参数与设备规则
mkdir -p /usr/lib/modules-load.d /usr/lib/tmpfiles.d /etc/udev/rules.d
printf '# The guest memory reaches the GPU through /dev/udmabuf (reims-ctl doctor).\nudmabuf\n' > /usr/lib/modules-load.d/reims-vgpu.conf
cat > /usr/lib/tmpfiles.d/reims-vgpu.conf <<'EOF'
# MGLRU's min_ttl_ms off, so the kernel kills no VM's QEMU with RAM free (reims-vgpu).
w /sys/kernel/mm/lru_gen/min_ttl_ms - - - - 0
# udmabuf's list_limit up from 1,024 (reims-vgpu).
w /sys/module/udmabuf/parameters/list_limit - - - - 32768
EOF
printf '# reims-ctl: USB devices for VMs (reims-ctl usb --help)\nSUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{bDeviceClass}!="09", GROUP="kvm", MODE="0664", TAG+="uaccess"\n' > /etc/udev/rules.d/70-reims-ctl-usb.rules

log "配置 mkinitcpio（可移植：不带 autodetect，显式带 USB/NVMe/SATA/文件系统驱动）"
cp /etc/mkinitcpio.conf /etc/mkinitcpio.conf.orig
sed -i -E 's|^MODULES=.*|MODULES=(xhci_pci xhci_hcd ehci_pci ehci_hcd uhci_hcd ohci_pci usb_storage uas nvme nvme_core ahci sd_mod vfat exfat nls_cp437 nls_iso8859_1 nls_utf8 ext4 squashfs overlay virtio_blk virtio_pci virtio_scsi virtio_net usbhid hid_generic)|' /etc/mkinitcpio.conf
sed -i -E 's|^HOOKS=.*|HOOKS=(base udev microcode modconf keyboard block filesystems fsck)|' /etc/mkinitcpio.conf
mkinitcpio -P

log "内置 reims-util 离线缓存（OpenCore / OcBinaryData / OVMF，SHA-256 已校验）"
if [ -d "$PAYLOAD/usercache" ]; then
    mkdir -p /usr/share/mac2go/reims-util-cache
    cp -f "$PAYLOAD/usercache"/* /usr/share/mac2go/reims-util-cache/
    chmod 644 /usr/share/mac2go/reims-util-cache/*
    # 同时也预置到持久数据目录的缓存位置（首次启动无需再复制；独立数据分区时由启动器补种）
    mkdir -p /var/lib/mac2go/cache/reims-util
    cp -f "$PAYLOAD/usercache"/* /var/lib/mac2go/cache/reims-util/
    chmod 644 /var/lib/mac2go/cache/reims-util/*
    chown -R 1000:1000 /var/lib/mac2go/cache
    du -sh /usr/share/mac2go/reims-util-cache /var/lib/mac2go/cache/reims-util
else
    echo "警告：载荷中没有 usercache，首次创建 OpenCore 时仍需联网下载" >&2
fi

log "叠加 Mac2Go rootfs 文件"
cp -a "$ROOTFS"/. /
# 可执行权限
for f in mac2go mac2go-session mac2go-tui-sway mac2go-data-mount mac2go-live-user mac2go-vm-run mac2go-reims-util mac2go-screen-watch mac2go-vm-netwatch tscsync-status; do
    [ -e "/usr/local/bin/$f" ] && chmod 755 "/usr/local/bin/$f"
done
[ -e /usr/local/bin/mac2go-hotkeyd ] && chmod 755 /usr/local/bin/mac2go-hotkeyd
[ -e /usr/local/libexec/tscsync-report ] && chmod 755 /usr/local/libexec/tscsync-report
[ -e /usr/lib/systemd/system-shutdown/mac2go-shutdown ] && chmod 755 /usr/lib/systemd/system-shutdown/mac2go-shutdown
chmod 644 /etc/tscsync.conf 2>/dev/null || true
chmod 644 /etc/systemd/journald.conf.d/99-mac2go.conf 2>/dev/null || true
mkdir -p /usr/local/lib/mac2go
rm -rf /usr/local/lib/mac2go/mac2go
cp -a "$PAYLOAD/src/launcher/mac2go" /usr/local/lib/mac2go/mac2go
chmod -R a+rX /usr/local/lib/mac2go
# python 预编译（可选，加快首次启动）
python3 -m compileall -q /usr/local/lib/mac2go || true

# /etc/profile.d 与 systemd drop-in 权限（配置文件不能带可执行位）
chmod 644 /etc/profile.d/mac2go-tty1.sh /etc/profile.d/mac2go-tty2.sh 2>/dev/null || true
find /etc/systemd/system -name '*.conf' -exec chmod 644 {} + 2>/dev/null || true
find /etc/systemd/system /etc/udev/rules.d /etc/mac2go /etc/sysctl.d -type f -name '*' -exec chmod 644 {} + 2>/dev/null || true

log "启用 systemd 单元"
systemctl mask systemd-firstboot.service || true
systemctl enable mac2go-data.service mac2go-live-user.service mac2go-hotkeyd.service tscsync-report.service
systemctl enable NetworkManager.service
# 联网后 NTP 校时（避免 RTC 被当成 UTC 导致系统/传给 macOS 的时间偏移）
systemctl enable systemd-timesyncd.service
systemctl enable getty@tty1.service getty@tty2.service || true
# 不需要 sshd 常驻（调试时可由 tty2 手动 systemctl start sshd）
systemctl disable sshd.service 2>/dev/null || true

log "写入 /etc/fstab"
PART_ROOT=$(blkid -s PARTUUID -o value /dev/vda2)
PART_ESP=$(blkid -s PARTUUID -o value /dev/vda1)
mkdir -p /tmp /var/lib/NetworkManager /var/lib/systemd/timesync /var/log/journal /var/lib/mac2go/logs
chmod 1777 /tmp
cat > /etc/fstab <<EOF
PARTUUID=$PART_ROOT  /      ext4  rw,noatime  0 1
PARTUUID=$PART_ESP   /boot  vfat  rw,noatime  0 2
tmpfs  /tmp  tmpfs  rw,nosuid,nodev,mode=1777,size=512M  0 0
tmpfs  /var/lib/NetworkManager  tmpfs  rw,nosuid,nodev,size=16M  0 0
tmpfs  /var/lib/systemd/timesync  tmpfs  rw,nosuid,nodev,size=4M  0 0
tmpfs  /var/log/journal  tmpfs  rw,nosuid,nodev,size=32M  0 0
EOF

log "安装 systemd-boot 到 ESP 并写入启动项"
mkdir -p /boot/EFI/BOOT /boot/loader/entries
cp /usr/lib/systemd/boot/efi/systemd-bootx64.efi /boot/EFI/BOOT/BOOTX64.EFI
mkdir -p /boot/EFI/systemd
cp /usr/lib/systemd/boot/efi/systemd-bootx64.efi /boot/EFI/systemd/systemd-bootx64.efi

log "编译 tscsync UEFI 驱动（修复 AMD 宿主机 TSC 不同步，systemd-boot 菜单前运行）"
pacman -S --noconfirm --needed gcc binutils gnu-efi
LIBEFI=$(find /usr/lib /usr/lib64 -name 'libefi.a' 2>/dev/null | head -n1 || true)
LIBGNUEFI=$(find /usr/lib /usr/lib64 -name 'libgnuefi.a' 2>/dev/null | head -n1 || true)
CRT0=$(find /usr/lib /usr/lib64 -name 'crt0-efi-x86_64.o' 2>/dev/null | head -n1 || true)
TSC_LDS=$(find /usr/lib /usr/lib64 /usr/include -name 'elf_x86_64_efi.lds' 2>/dev/null | head -n1 || true)
EFI_HDR=$(find /usr/include -path '*/efi/efi.h' 2>/dev/null | head -n1 || true)
if [ -z "$LIBEFI" ] || [ -z "$LIBGNUEFI" ] || [ -z "$CRT0" ] || [ -z "$TSC_LDS" ] || [ -z "$EFI_HDR" ]; then
    echo "tscsync 编译依赖路径缺失: LIBEFI=$LIBEFI LIBGNUEFI=$LIBGNUEFI CRT0=$CRT0 LDS=$TSC_LDS EFI_HDR=$EFI_HDR" >&2
    find /usr/lib /usr/include -path '*gnu-efi*' -o -name 'libefi.a' -o -name 'efi.h' 2>/dev/null | head -30 >&2 || true
    exit 1
fi
EFI_INC=$(dirname "$EFI_HDR")
EFI_LIB=$(dirname "$LIBEFI")
GNUEFI_LIB=$(dirname "$LIBGNUEFI")
gcc -I"$EFI_INC" -I"$EFI_INC/x86_64" -I"$EFI_INC/protocol" \
    -DCONFIG_x86_64 -DGNU_EFI_USE_MS_ABI -std=c11 -maccumulate-outgoing-args \
    -mno-red-zone -mno-avx -mgeneral-regs-only -fPIC -fPIE -O2 -Wall -Wextra \
    -fno-strict-aliasing -ffreestanding -fno-stack-protector -fno-merge-all-constants \
    -fshort-wchar -c "$PAYLOAD/scripts/tscsync/tscsync.c" -o /tmp/tscsync.o
ld -nostdlib --warn-common --no-undefined --fatal-warnings --build-id=sha1 \
    -z norelro -z nocombreloc -pie -Bsymbolic --no-dynamic-linker \
    -L"$EFI_LIB" -L"$GNUEFI_LIB" -T "$TSC_LDS" "$CRT0" /tmp/tscsync.o -o /tmp/tscsync.so \
    -lefi -lgnuefi "$(gcc -print-libgcc-file-name)"
objcopy -j .text -j .sdata -j .data -j .dynamic -j .rodata -j .rel -j .rela \
    -j .rel.* -j .rela.* -j .rel* -j .rela* -j .areloc -j .reloc \
    -O efi-bsdrv-x86_64 --subsystem=11 /tmp/tscsync.so /tmp/tscsyncx64.efi
file /tmp/tscsyncx64.efi 2>/dev/null || ls -la /tmp/tscsyncx64.efi
mkdir -p /boot/EFI/systemd/drivers /boot/EFI/tscsync
install -m 0644 /tmp/tscsyncx64.efi /boot/EFI/systemd/drivers/tscsyncx64.efi
# 初始禁用驱动：首次在有 TSC 问题的 CPU 上启动后，由启动器自动检测并启用 sync
printf 'mode=off\n' > /boot/EFI/tscsync/options
: > /boot/EFI/tscsync/disabled
rm -f /boot/EFI/tscsync/pending /boot/EFI/tscsync/returned1 /boot/EFI/tscsync/returned2 /boot/EFI/tscsync/returned3
ls -la /boot/EFI/systemd/drivers /boot/EFI/tscsync
pacman -Rns --noconfirm gcc binutils gnu-efi >/dev/null 2>&1 || true
cat > /boot/loader/loader.conf <<'EOF'
default arch.conf
timeout 1
console-mode max
editor no
EOF
cat > /boot/loader/entries/arch.conf <<EOF
title   Mac2Go (Arch Linux)
linux   /vmlinuz-linux
initrd  /initramfs-linux.img
options root=PARTUUID=$PART_ROOT rw rootfstype=ext4 quiet loglevel=3 console=tty0 tsc=nowatchdog
EOF
[ -f /boot/vmlinuz-linux ] && [ -f /boot/initramfs-linux.img ] || { echo "内核或 initramfs 缺失" >&2; ls -la /boot >&2; exit 1; }
ls -la /boot /boot/loader/entries

log "验证 reims-ctl 可运行"
ldd /opt/reims-vgpu/bin/reims-ctl 2>/dev/null | grep "not found" || true
ldd /opt/reims-vgpu/qemu/bin/qemu-system-x86_64 2>/dev/null | grep "not found" || true
if reims-ctl --version; then
    echo "reims-ctl --version 正常"
else
    echo "警告：reims-ctl --version 运行失败（可能缺少共享库），稍后需检查 THIRD-PARTY 依赖" >&2
fi

log "清理临时载荷"
rm -rf "$PAYLOAD"
sync
echo "target-setup 完成"
