# Mac2Go 架构与构建说明

## 1. 总览

```
┌──────────────────────────── 目标盘 out/mac2go.img（可 dd 到 U 盘 / 直接 QEMU 启动）────────────────────────────┐
│ GPT                                                                                                          │
│  ├─ /dev/vda1  1 GiB  FAT32  label=MAC2GO_ESP  → /boot   systemd-boot + 内核 + initramfs                     │
│  └─ /dev/vda2  其余   ext4   label=MAC2GO      → /       Arch Linux 根文件系统 + /var/lib/mac2go（持久数据） │
└──────────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 移动硬盘 / exFAT 共享分区布局

- 基础镜像 10G：`vda1` ESP 1G + `vda2` root ext4 9G（GPT 末尾在 10G 处）
- 用 DD/raw 模式写到更大的移动硬盘后，首次启动 `mac2go-data-mount` 会：
  1. `sgdisk -e` 把备份 GPT 挪到盘尾
  2. 检测最后一个分区之后的未分配空间（≥2GiB）→ `parted mkpart MAC2GO_SHARE exfat` + `mkfs.exfat -L MAC2GOSHARE`
  3. 挂载到 `/var/lib/mac2go/shared`（`uid=1000,gid=1000,umask=022`），创建 `Mac2Go/macos`、`Mac2Go/data`
- `Paths`（`src/launcher/mac2go/paths.py`）检测到 `/var/lib/mac2go/shared/.mac2go-ready` 时：
  - `vm_dir` = `shared/Mac2Go/macos`（disk.qcow2 / installer.img / opencore.qcow2 / OVMF）
  - `xdg_data_dir` = `shared/Mac2Go/data`（恢复镜像在 `Mac2Go/data/reims-ctl/installers`）
  - `settings_dir` = `shared/Mac2Go/config` → `wifi.json` / `state.json` 落在共享 exFAT 上（重刷镜像不丢）；`store.py` 写入时忽略 exFAT 不支持的 chmod
  - logs/缓存仍留在 root ext4 的 `/var/lib/mac2go/`
  - 虚拟磁盘上限 `--disk-size` 按共享分区剩余空间自动取（`max(24G, min(128G, free-8G))`）
- 没有共享分区（小盘 / 10G 测试镜像）时自动退化到旧的根分区路径 `/var/lib/mac2go/vms/mac`。
- 写盘工具 `tools/flash_usb.py`（Windows，需管理员）：默认增量模式 —— 要求目标盘 p1/p2 起止扇区与镜像一致，按 4MiB 读盘、1MiB 对比只写变化块；主 GPT 用镜像的 p1/p2 分区项（同步 PARTUUID 供 root=PARTUUID）并保留额外分区（主 GPT 丢失 p3 项时从盘尾备份 GPT 找回），备份 GPT 同步更新；p3 共享 exFAT 数据区完全不碰（WiFi 配置、恢复镜像、VM 磁盘都在里面）。布局不一致需 `--full` 才整盘重写。
- `vm_start_main`：`reims-vgpu` 启动失败或 VM 在 8s 内退出 → 自动 `set --graphics vmware-svga` 重试一次；都失败写 `logs/last-error.txt`，`mac2go-session` 在 sway 退出后把摘要打印到 tty1。

### 启动/诊断日志（2026-12-19 加固）

- `wizard.py` 在关键节点用 O_SYNC 写 `/var/lib/mac2go/logs/tui.log`（ensure_vm 成功、「准备启动」页按键、spawn_vm 调用）
- 「准备启动」页按 Enter 后由 `spawn_vm` 执行 `swaymsg exec /usr/local/bin/mac2go-vm-run`；该 shell 包装脚本先写日志、设置 `DBUS_SESSION_BUS_ADDRESS`、再 `exec python3 -m mac2go vm-start`，stdout/stderr 全部追加到 `/var/lib/mac2go/logs/vm-start.log`
- `vm-start` 未捕获异常写 `vm-start-crash.log` + `last-error.txt` 并退出 sway；`_log_line`/`_write_last_error` 都同步落盘
- `_vm_state` 解析 `reims-ctl show` 的 `state` 字段（`running (pid N)` / `paused` 视为运行中）
- 启动失败时 `last-error.txt` 附带 KVM / udmabuf / `reims-ctl gpus` 摘要；`mac2go logs` 显示 tui.log、vm-start.log、last-error.txt 与崩溃日志

### 共享 exFAT 上的 QMP socket（2026-12-19 真机日志定位）

- 真机 U 盘日志：QEMU 启动即失败，`bind(unix:/var/lib/mac2go/shared/Mac2Go/macos/qmp.sock): Operation not permitted`。原因是 reims-ctl 在 Linux 上会优先把 QMP socket 放在 VM 目录里（`<dir>/qmp.sock`，仅当该路径 < 100 字节），而内核 exFAT 不支持 Unix socket。
- reims-ctl 自带规避逻辑：当 `<dir>/qmp.sock` 路径长度 ≥ 100 字节时，改用 `XDG_RUNTIME_DIR`（tmpfs）下按目录哈希命名的 `<hash>.qmp`。
- 修复（`paths.py` 的 `_ctl_dir_for_reims_ctl` → `Paths.vm_dir_ctl`）：仅传给 `reims-ctl create --dir` 的路径在共享 exFAT 时用 `/./` 填充到 ≥ 91 字节（如 `/var/lib/mac2go/shared/Mac2Go/./.../macos`），路径仍解析到同一目录；TUI 展示和本程序内部仍用干净的 `paths.vm_dir`。注册表（vms.toml）原样保存该填充路径，reims-ctl 读取时不会去掉 `/./`。
- QEMU 冒烟验证（24G 模拟共享盘 + nested KVM）：向导完整建 VM 后按 Enter，QEMU 在共享 exFAT 上成功启动并保持 `running`，`vm-start.log` 无 EPERM；测试机仅有 llvmpipe，画面为黑屏属预期。

### AMD/KVM 非单调时间 panic（Non-monotonic time）

- 真机复测（2026-12-20，Ryzen 7 H 255 + 780M）：`-v` 后看到内核启动到 CPU 调度阶段 panic：
  `panic(cpu 1 ...): Non-monotonic time: Invoke at ..., runnable at ...`（`sched_prio.c`）。这是 AMD 平台多核 TSC 轻微不同步触发 XNU 单调时间断言；AMD_Vanilla 的 “Remove non-monotonic time panic”（Visual）内核补丁把调度器里的 panic 分支 NOP 掉。
- reims-ctl 生成的 `opencore.qcow2` 不含该补丁且不接受自定义 config；但 reims-ctl 会保留“用户自备的 raw OpenCore 镜像”的 config（见上游 `opencore.rs` 的 `mergeable_set` / `renew_keeping`：只按需替换 guest kext 文件，其余补丁/驱动/设置不动）。
- 对照 Windows 上可正常运行的 Reims-Go（`M:\WSMData\WSM-Runtime\vms\wsm-default`，WHPX + 同一个 780M）：它的 `opencore.qcow2`（config 19200 字节）boot-args 只有 `keepsyms=1 tlbto_us=0 vti=9`，Kernel>Patch 只有 2 条 “Hide the VM”，确实没有 AMD 补丁；WHPX 给 guest 的 TSC 稳定，而 Linux KVM 的 `+invtsc` 在这台 AMD 机器上会触发 non-monotonic panic，所以 Linux 侧仍需要 AMD 补丁。
- 实现（`src/launcher/mac2go/ocimage.py`）：`vm-start` 启动前调用 `ensure_patched_opencore`：
  1. 用 qemu-img 把干净的 `opencore.qcow2` 转为 raw `opencore-mac2go.img`（补丁版本变化时强制重新转换，避免在旧 config 上叠加）；
  2. 纯 Python 解析 GPT + FAT32，改写 `EFI/OC/config.plist`：先移除旧的 Mac2Go 补丁，再追加 3 条（**必须保留 `ReplaceMask`**，只把末尾 6/7 字节改成 `66 90` NOP）：
     - Visual `thread_quantum_expire/thread_unblock/thread_invoke`（Darwin 21.0.0–25.99.99）
     - Visual `thread_invoke/thread_dispatch`（Darwin 21.0.0–25.3.99，旧偏移 0x488）
     - laobamac/PR #215 `thread_invoke/thread_dispatch`（Darwin 25.4.0–25.99.99，macOS 26.4+ 偏移 0x490）
     - 兜底确保 boot-args 有 `-v`；不再加 `TSC_sync_margin=0`；
  3. 更新 `vm.toml` 的 `q35.opencore=opencore-mac2go.img`、`opencore_format=raw`，写 `.mac2go-oc-patched`（版本 `2`）。
- 踩坑：补丁版本 1 漏写了 `ReplaceMask`，OpenCore 把 `Replace` 前半段 0x00 当成指令（`add [rax],al`）覆盖进内核，导致 OpenCore 交给 XNU 后立刻卡死且没有内核日志；版本 2 已修复并核对 Find/Mask/Replace/ReplaceMask 均为 20/20/20/20 与 13/13/13/13 字节。
- 之后 reims-ctl 启动/更新 processor 名称（原地改 config.plist）或合并 kext 时都会保留这些补丁。

### WiFi 权限（Insufficient privileges）

- 真机反馈（2026-12-20）：WiFi 连接报 `Error: Failed to add/activate new connection: Insufficient privileges`。
- 排查：`mac2go-live-user` 里把 `GROUPS` 当变量名，但它是 bash 内置数组变量，赋值无效；`useradd/usermod --groups "$GROUPS"` 实际拿到 gid 0，导致 liveuser 只被加进 `root` 组，缺少 `wheel,video,input,render,audio,kvm`（`id` 输出 `groups=1000(liveuser),0(root)`），且 polkit 对非 sudo 的 nmcli 请求可能拒绝。
- 修复：
  - `mac2go-live-user` 改用 `DEV_GROUPS`，liveuser 正确加入 `wheel,video,input,render,audio,kvm`；
  - 新增 `/etc/polkit-1/rules.d/50-mac2go-network.rules`：liveuser（及 wheel）对 `org.freedesktop.NetworkManager.*` 无认证放行；
  - `netwizard.py` 新增 `nm_run()`：优先 `sudo -n nmcli`（不依赖密码），遇到 `Insufficient privileges` 且带 sudo 时自动退回当前用户重试（配合 polkit 规则）；`priv()` / 连接失败细节写入 `/var/lib/mac2go/logs/net.log`（`mac2go logs` 也会显示）；`is_online()` ping 失败时补 TCP 探测。
- 说明：liveuser 本来就是自动登录 + NOPASSWD sudo 的本地用户，放宽 NM polkit 不扩大实际权限。

### OpenCore 内核详细启动（-v）

- 需求：卡在苹果 logo 时能看到内核/驱动输出。reims-util 的 `opencore` 子命令支持 `--verbose-boot`（自动给 boot-args 追加 `-v`），但 reims-ctl 调用它时不暴露该开关。
- 实现：`rootfs/usr/local/bin/mac2go-reims-util` 包装脚本透传所有参数，仅当参数里含 `opencore` 子命令且未带 `--verbose-boot` 时在末尾追加 `--verbose-boot`；`scripts/target-setup.sh` 将 `/opt/reims-vgpu/bin/reims-util` 改名为 `reims-util.real`，把 `/opt/reims-vgpu/bin/reims-util` 与 `/usr/bin/reims-util` 都软链到包装脚本。
- 效果：reims-ctl create / update-opencore / start 中任何重生成 OpenCore 镜像的路径都会经过包装脚本，镜像默认带 `-v`；非 `opencore` 子命令（installer 下载等）行为不变。

启动链：

1. UEFI → systemd-boot → `vmlinuz-linux`（Arch 7.3.x）+ `initramfs-linux.img`（含 USB/NVMe/SATA/文件系统驱动，不带 autodetect，便于到处插）
2. systemd：
   - `mac2go-data.service`：确定 `/var/lib/mac2go`（整盘根分区可直接写；live 场景会找 `LABEL=MAC2GO_DATA` 挂载）
   - `mac2go-live-user.service`：创建免密 `liveuser`（加入 wheel,video,input,render,audio,kvm 组，sudo NOPASSWD）
   - `mac2go-hotkeyd.service`：全局热键守护（root）
   - `NetworkManager.service`、`getty@tty1`（自动登录 liveuser）、`getty@tty2`（自动登录 root）
3. tty1 登录 shell → `/etc/profile.d/mac2go-tty1.sh` → `mac2go-session` → `sway --config /etc/mac2go/sway.conf`
4. sway 启动 `mac2go-tui-sway`：`foot` 全屏终端运行 `mac2go tui`（Python curses 向导）
5. 向导流程：
   - 欢迎页（显示持久目录状态）
   - **网络向导**（`netwizard.py`）：
     - 枚举 `/sys/class/net` 物理网卡（有线/无线）
     - 有线已插线（`carrier==1`）→ 10 秒倒计时自动选有线（`nmcli device connect` + DHCP + ping 连通性检查）；按 `W` 改用无线，`S` 跳过
     - 无线：`nmcli device wifi list --rescan yes` 扫描，合并 `wifi.json` 与 NetworkManager 已保存配置，已保存网络置顶（★已保存）；支持选网、输密码（掩码、Tab 显隐）、手动输入隐藏 SSID；成功后写入 `/var/lib/mac2go/wifi.json`（0600）
   - **硬件检测**（`hwdetect.py`）：
     - 读 `/sys/class/drm/card*/device` 的 vendor/device/driver/boot_vga/IOMMU 组
     - 调 `reims-ctl gpus` 获取 Vulkan GPU 名称与 ICD
     - 判定：IOMMU + vfio-pci + 非 boot_vga 的 AMD 独显 + IOMMU 组干净 → `passthrough`；否则 `vgpu`
     - 检测屏幕分辨率（`/sys/class/drm/card*-*/modes`，可被 `MAC2GO_RESOLUTION` 覆盖）
   - **检测启动分区上的 macOS 虚拟磁盘**（`vmm.inspect_vm`）：
     - 已注册且 `reims-ctl show mac` 的 `installer none` → 已安装 → 直接 OpenCore 启动
     - 已注册且挂着恢复镜像（installer 非 none）→ 直接启动进入恢复安装界面
     - 未注册但 `/var/lib/mac2go/vms/mac/disk.qcow2` 实际占用 ≥3 GB → 就地导入（`--disk-mode in-place`，不复制）后 OpenCore 启动
     - 都没有 → 首次流程（fresh）
   - **准备虚拟机**（`vmm.py`/`reimsctl.py`）：
     - 开跑前 `seed_reims_util_cache()`：把内置在 `/usr/share/mac2go/reims-util-cache/` 的三个固定文件（`OpenCore-1.0.8-RELEASE.zip`、`OcBinaryData-32500d5e…zip`、`edk2-ovmf-202608-1-any.pkg.tar.zst`，已按上游固定 SHA-256 校验）复制到 `/var/lib/mac2go/cache/reims-util/`；reims-util 校验命中后**不再联网下载**（GitHub / Arch Archive 在国内很慢，约 23 MiB 直接内置）
     - 环境变量固定：`XDG_CONFIG_HOME/XDG_DATA_HOME/XDG_CACHE_HOME/HOME` 全指向 `/var/lib/mac2go`
     - fresh：`reims-ctl create mac --dir /var/lib/mac2go/vms/mac --macos tahoe ...`（向 Apple 下载恢复镜像 + 建 OpenCore 与 128G 稀疏磁盘）
     - 其余情况不下载、不重建，只 `reims-ctl set mac --cpus --memory --resolution --borderless true --audio true --logs true --graphics ...`
     - vCPU / 内存按本机自动取（`sizing()`，可 `MAC2GO_VM_CPUS`/`MAC2GO_VM_MEMORY` 覆盖）
     - 装完系统后在 tty2 执行 `mac2go eject` 弹出恢复镜像，下次启动即直接进入已安装的 macOS
   - **启动**：写 `/run/mac2go/launch.json`，`swaymsg exec /usr/local/bin/mac2go vm-start`，然后 TUI 退出 → foot 关闭 → QEMU 无边框窗口铺满屏幕
6. `mac2go vm-start`：运行 `reims-ctl start mac`（注意：该命令在 QEMU 启动后立即返回，所以随后每 2 秒轮询 `reims-ctl show mac` 的 `state` 直到虚拟机停止，期间保持 sway/QEMU 窗口存活），日志写 `/var/lib/mac2go/logs/vm-start.log`；虚拟机停止后 `swaymsg exit`，sway 结束会回到 tty1 登录 shell
   - 启动参数文件写在 `$XDG_RUNTIME_DIR/mac2go/launch.json`（liveuser 不能写 `/run/mac2go`）
7. 热键守护 `mac2go-hotkeyd`（C，静态 musl 二进制）：
   - 扫描 `/dev/input/event*`，挑出键盘（有 KEY_A..KEY_Z/ENTER/SPACE，无 ABS_X；排除自己的 uinput 设备），`EVIOCGRAB` 抢占
   - 把 EV_KEY/EV_SYN/EV_MSC 原样写入 `/dev/uinput` 虚拟键盘，Wayland/QEMU 照常收到输入
   - 监听 Control + Super + Alt + Shift 四修饰键同时按下（边沿触发），通过 `/dev/tty0` 的 `VT_ACTIVATE/VT_WAITACTIVE` 在 tty1/tty2 之间切换
8. tty2：root shell + `/etc/profile.d/mac2go-tty2.sh` 提示；可用 `mac2go back|stop|status|logs|doctor`

## 2. 目录与文件

| 路径 | 作用 |
|---|---|
| `src/launcher/mac2go/__main__.py` | 子命令：tui / vm-start / back / stop / status / logs / doctor |
| `src/launcher/mac2go/paths.py` | `/var/lib/mac2go` 路径解析、持久性判定 |
| `src/launcher/mac2go/store.py` | `wifi.json` / `state.json` 原子写入（0600；共享 exFAT 上忽略 chmod） |
| `src/launcher/mac2go/tui.py` | curses 组件（中文宽字符安全裁剪/折行、菜单、输入框、信息页） |
| `src/launcher/mac2go/netwizard.py` | 网络向导全套逻辑 |
| `src/launcher/mac2go/hwdetect.py` | GPU/IOMMU/vfio/分辨率检测与模式判定 |
| `src/launcher/mac2go/reimsctl.py` | reims-ctl 查找、环境、`gpus`/`list`/流式执行 |
| `src/launcher/mac2go/vmm.py` | 宿主机准备、建 VM、启动、直通分支（实验） |
| `src/launcher/mac2go/wizard.py` | 主流程与界面 |
| `src/hotkeyd/mac2go-hotkeyd.c` | 全局热键守护 |
| `rootfs/` | 叠加到目标根的文件（sway/foot 配置、systemd 单元、profile.d、udev、sysctl、启动脚本） |
| `scripts/packages.txt` | Arch 包清单（含 reims-vgpu 运行时依赖） |
| `scripts/builder-run.sh` | 在 Alpine 构建机里：apk 装工具→分区→mkfs→解包 bootstrap→编译 hotkeyd→chroot |
| `scripts/target-setup.sh` | 在 Arch chroot 里：pacman 安装、mkinitcpio、解包 reims-vgpu 到 `/opt/reims-vgpu`、叠加 rootfs、enable 单元、systemd-boot、fstab |
| `tools/build.py` | Windows 侧：复制载荷、提取 Alpine 内核、启动 QEMU+WHPX、串口自动化执行 builder-run.sh |
| `tools/run_test_vm.py` | Windows 侧：OVMF 启动产出镜像，QMP 截屏 + 串口日志 |
| `tools/flash_usb.py` | Windows 侧（需管理员）：增量写盘 —— 只写变化块、保留共享分区 p3 与 WiFi 配置、同步 GPT p1/p2 项；`--full` 才整盘重写 |

## 3. 构建依赖（均已缓存在 `D:\_work\reims-cache\`）

| 文件 | 大小 | 来源 |
|---|---|---|
| `alpine-virt.iso`（3.25.1） | 68 MB | 清华 Alpine 镜像（仅作构建机，内存运行） |
| `archlinux-bootstrap.tar.zst`（2026.12.01） | 128 MB | 清华 Arch 镜像（目标根底包 + pacman） |
| `reims-vgpu-linux-x86_64.tar.gz`（2026-12-25.481482c nightly） | 279 MB | GitHub release（gh-proxy.org 加速）；SHA-256 `44bb1c14...f807`；旧 12-17 包备份在 `D:\_work\reims-cache\` |
| `bundled/OpenCore-1.0.8-RELEASE.zip` | 10.1 MiB | acidanthera/OpenCorePkg（内置进系统，免首次联网） |
| `bundled/OcBinaryData-32500d5e….zip` | 7.8 MiB | acidanthera/OcBinaryData（内置，picker 图标/开机音） |
| `bundled/edk2-ovmf-202608-1-any.pkg.tar.zst` | 5.2 MiB | archive.archlinux.org（reims-util 固定版本 OVMF，内置） |
| `ovmf2/usr/share/edk2/x64/OVMF_CODE.4m.fd` 等 | ~10 MB | 清华 Arch extra `edk2-ovmf`（测试虚拟机用） |

`python tools/build.py --fetch-only` 负责下载并校验 `bundled/` 三个文件；`tools/build.py` 构建时会放进 vvfat 载荷盘的 `usercache/`，由 `target-setup.sh` 装到 `/usr/share/mac2go/reims-util-cache/` 并预置到 `/var/lib/mac2go/cache/reims-util/`。

构建命令（无需 WSL）：

```bash
python tools/build.py --fresh --size 10G
python tools/run_test_vm.py --seconds 80
```

## 4. 已知问题 / 待办

- 直通分支（`vmm.start_passthrough`）为实验实现：用 `reims-ctl command` 导出 QEMU 脚本后替换显卡设备为 `vfio-pci`，尚未在 AMD 独显机器上实测。
- 真实硬件（Ryzen 7 H 255 + Radeon 780M）上的 Reims vGPU 性能/稳定性需用户上机实测（QEMU 测试机只能验证启动链与向导界面，Vulkan 只有 llvmpipe）。
- 安装完整 macOS 需要 30–40 GB 磁盘；当前 10G 镜像只够到 macOS 恢复界面。后续可做 U 盘镜像时扩大根分区或自动创建 MAC2GO_DATA 分区。
- `reims-ctl` 首次 `create` 需联网下载约 1 GB 恢复镜像，依赖网络向导配置好网络。

## 4.1 自动启动与跨重刷持久化（2026-12-20）

- `reims-ctl` 的 `XDG_CONFIG_HOME` 改指向 `settings_dir`（共享 exFAT 上即 `Mac2Go/config`，与 `wifi.json`/`state.json` 同目录），`vms.toml`、迁移状态跨重刷系统镜像保留。
- 若共享分区已有 `Mac2Go/macos/vm.toml` 但注册表缺失（例如从旧镜像升级首次启动），`reimsctl.ensure_registry` 自动补写 `[[vm]] name="mac" dir=...`（路径保持 `/./` 填充），不再把已有 VM 当 `stale` 清掉重建。
- 自动启动：已有 VM（installed/installer/importable）且 `state.json` 里有 `last_mode`/`last_resolution` 时，TUI 只显示 3 秒倒计时（期间按任意键可进设置向导），随后静默联网（有线优先，否则尝试最多 2 个已保存 WiFi）、确保 VM 设置并直接全屏启动；`MAC2GO_WIZARD=1` 可强制交互向导。首次装完之前仍走完整向导。
- 恢复安装点「重新安装 macOS → 继续 → 正在载入安装信息」后重启是正常阶段（OpenCore 会第二次启动进入安装器），不要断电，等待它继续。

## 4.2 最省按键的启动流程（2026-12-20）

- 默认走 `_fast_boot`：2 秒信息页（无按键自动继续；按任意键才进入完整设置向导）→ 自动检测硬件（换电脑自动适配分辨率/模式，结果写回 state.json）→ `_fast_net`（已激活连接/有线/IP 地址直接使用；否则扫描附近 WiFi，仅尝试可见的已保存 WiFi，失败才弹 `wifi_picker` 选择列表；输完密码连上即自动继续）→ `ensure_vm` → 全屏启动。首次使用也只多一步选网络，不再逐页按 Enter。
- 完整交互向导仍保留：在 2 秒信息页按任意键，或 `MAC2GO_WIZARD=1`。
- 完整向导里连接 WiFi/有线成功后也直接继续，不再要求按 Enter；`S` 仍可跳过网络。
- `ensure_vm` 失败页支持 R 重试 / N 重新选网 / Q 退出；虚拟磁盘大小按 `max(8, min(128, free-4))` 计算，避免超过物理剩余空间。

## 4.3 启动偏好 preferences.json（2026-12-25）

- 新文件 `paths.preferences_json` = `settings_dir/preferences.json`（共享 exFAT 时为 `Mac2Go/config/preferences.json`，跨重刷保留）。结构：`{"version":1,"auto_start":true,"net":{"kind":"wired|wifi|none","iface":"...","ssid":"..."},"mode":"vgpu|passthrough","resolution":"WxH","gpu_pci":"...","updated_at":...}`。
- 只有文件存在且字段完整有意义才自动启动：`auto_start == true`、`net.kind` 合法、`mode` 合法、`resolution` 为 `WxH`、`net.kind == "wifi"` 时该 SSID 必须在 `wifi.json` 里已保存密码。**没有有效偏好 → 直接进入现有完整设置向导**（不再显示自动启动页）；完整向导在启动前写入 `preferences.json`。
- 有效偏好 → **不再显示欢迎/自动启动页，直接进入 `_fast_boot`**（要求像 BIOS 一样自动进 QEMU）：
  - 每次 `hwdetect.detect` 重算模式/分辨率；与偏好不同（换电脑）→ 自动适配并写回 `preferences.json`，不弹确认。
  - 网络按偏好执行：`wifi` 先 `scan_wifi_retry`（最多 3 次、每次 22s，冷启动网络管理器未就绪也不会直接误判）扫描，找到偏好 SSID 才用保存密码连接（超时 25s，失败非密码错误重试一次）；若扫描完全无结果则直接按保存凭据尝试连接；确实不在范围/连不上时有网线（carrier）就自动切有线并更新偏好，否则弹出 WiFi 选择（可跳过）；`wired` 有线不可用时尝试已保存且可见的 WiFi，否则询问；`none` 不自动联网。
  - **安装阶段必须联网**：`vm_state.kind` 为 `fresh / stale / installer / orphan` 时不允许跳过网络，跳过会停在「安装阶段必须联网」页要求重新检测/选网或退出；`installed / importable` 可离线启动。完整向导在跳过网络后检测到安装阶段时也会强制重新选网。
  - 联网成功后把最终网络（例如 WiFi 不可用切到有线）写回偏好；启动前再次保存模式/分辨率。

## 4.7 TSC 自动修复与多核回退（2026-12-26）

部分 AMD 平台（实测 Ryzen 7 H 255）CPU0 与其它 CPU 的 TSC 相差约 3.2e9 周期（~851ms），Linux 内核把 TSC 标记为不稳定并把 clocksource 切到 `hpet`（`available_clocksource` 不再含 `tsc`）。此时 KVM 每次 vCPU 进入都会重算 TSC，多 vCPU guest 的 TSC 各自漂移；macOS XNU 的 `fq_codel` 网络队列用跨 CPU 的 TSC 时间戳比较，触发 `assertion failed: now >= *pkt_enq_time`（`classq_fq_codel.c:1127`）panic，表现为安装器画面定格但 8 个 vCPU 100% 自旋。向 OpenCore 注入 Lilu + ForgedInvariant 已证实无法阻止该 panic。

### 首选修复：tscsync（UEFI 启动前对齐 TSC）
- 构建期 `target-setup.sh` 临时安装 `gcc binutils gnu-efi`，把 `scripts/tscsync/tscsync.c`（Zanasin/tscsync v2.2.4，MIT）编译成 systemd-boot 驱动 `/boot/EFI/systemd/drivers/tscsyncx64.efi`；同时安装 `tscsync-report.service`、`tscsync-report`、`tscsync-status`、`/etc/tscsync.conf`。
- 镜像初始为禁用状态：`/boot/EFI/tscsync/options`=`mode=off`、存在 `disabled`；只有检测到 TSC 问题后才由状态机自动写 `mode=sync` 清除 `disabled`。
- `tscfix.prepare_boot()`（`wizard._main` 开头调用）按 CPU key（vendor/family/model/stepping/**microcode**/model name）把状态存到 `preferences.json` 的 `tsc.by_cpu`，旧 key 保留：
  - 无问题：记 `normal`，不处理、默认多核；
  - 首次遇到问题：本次 1 vCPU + 写 `pending_sync/fail_count=0` 并自动启用 tscsync `mode=sync` → 下次开机 Linux 保留 `tsc`，记 `sync_ok` 自动多核；
  - 同步后仍 HPET：第一次失败保持 `pending_sync`（`force_retry=True` 清 hang guard 再写 sync，多给一次单核开机重试）；连续第二次失败才记 `single_permanent`、写 `mode=off`+`disabled`，`vmm.sizing()` 对该 CPU key 永久返回 1 vCPU；microcode 变化产生新 key → 自动重新尝试一次 sync，旧永久单核条目仍保留。
  - **升级重试（`tscfix.RETRY_REV = 2`，2026-12-27）**：旧版本记下的 `single_permanent` 条目没有 `retry_rev`，上次真机诊断时 `tscsync-report` 因 efivarfs 未挂载而误报“did not run”，不能证明同步真失败；读取到缺少 `retry_rev` 的旧永久单核记录时自动清状态改为 `pending_sync/fail_count=0` 并重新 `mode=sync`（再连续两次失败才重新永久单核）。
  - **诊断增强（2026-12-27）**：`scripts/tscsync/tscsync.c` 在驱动模式下额外把文本报告写到 ESP `/EFI/tscsync/last-report.txt`（`save_report` → `report_write_esp`）；`rootfs/usr/local/libexec/tscsync-report` 先尝试挂载 `efivarfs`，仍读不到 `TscSyncResult` 时读 `last-report.txt`（并记录其 mtime/uptime 判断是否本次开机），同时记录 `current/available_clocksource`、ESP 上 `options/disabled/pending/returned*` 列表、`/proc/cmdline` 与 `dmesg` 里全部 TSC/clocksource 行，并复制到 p3 `Mac2Go/logs/tscsync-result.txt`。
  - **内核命令行加 `tsc=nowatchdog`（2026-12-27）**：上游 README 指出存在“warp 检查通过（说明 tscsync 已对齐）但随后被 clocksource watchdog 以频率偏移/CPU 间漂移为由禁用 TSC”的情况；`tsc=nowatchdog` 只关闭启动后的 watchdog，不跳过启动时 warp 检查，同步失败仍回退 HPET。真机实测 CPUID：family 0x19、`invariant_tsc=1`、`tsc_adjust=0`，tscsync 不会因硬件不在支持范围而拒绝 sync。
- 兜底：`vmm.sizing()` 若 `tscfix.host_tsc_unstable()` 或 `tscfix.current_is_permanent_single()` 为真则 `cpus=1`；TSC 正常的机器默认多核。

### QEMU 运行期 watchdog
- `vmm._run_vm_once` 轮询（仅 VM cpus>1）调用 `tscfix.watch_tick()`：每 2 秒轻量读取 vCPU 线程占用、`logs/screen-latest.png` md5、`disk.qcow2` 元数据。
- 启发式（全 vCPU 忙 + 画面/磁盘 120 秒不变）**只写日志，不停止 VM**（安装器下载/校验可能合法满足）。命中后才做一次只读 guest RAM memfd 扫描（`nice -n 19 ionice -c 3 grep -aob` 找 `classq_fq_codel.c`/`panic(cpu `，60 秒冷却；不再每 5 秒扫 16GB）。
- 只有确认到 XNU panic 文本才 `on_qemu_tsc_panic`：同样按连续两次失败逻辑更新状态，然后 `reims-ctl stop --force` → `reims-ctl set --cpus 1` → 重启本次 VM；未确认 panic 不动手。
- 换网卡（e1000）不根治：`fq_codel` 是 XNU 通用 ifclassq 队列，跨 CPU 发包都可能触发；reboot 残留 QEMU 由 `mac2go-live-user` 开启 liveuser linger + `user@1000.service`（QEMU 进 systemd 用户 scope）解决；启动 `user@` 必须 `systemctl --no-block`，否则会卡在 fsck 画面。

### 根 ext4 保护、跟随 guest 关机/重启、watchdog（2026-12-27）
- **根分区只读运行**：`vm_start_main` 在 `ocimage` 完成后执行 `sync -f /; mount -o remount,ro /` 再启动 QEMU；VM 正常退出/失败回 tty1 时 remount rw。VM 期间只能写独立挂载：`/boot` ESP、p3 exFAT、`/run`/tmpfs；其中日志 `/var/lib/mac2go/logs` 与 `home` 由 `mac2go-data-mount` bind 到 p3 `Mac2Go/logs`、`Mac2Go/home`（无共享分区退化 tmpfs），journald 设 `Storage=volatile`，`/tmp`、`/var/lib/NetworkManager`、`/var/lib/systemd/timesync`、`/var/log/journal` 由 fstab 挂 tmpfs，Python 禁止写 `__pycache__`。目标：长按断电后根 ext4 保持 clean，不再每次开机 fsck 恢复。
- **现状（2026-12-27 真机）**：`mount -o remount,ro /` 仍返回 `rc=32 mount: /: mount point is busy.`。上一次 `_root_writable_holders()` 未按设备过滤，名单被 foot/dbus/pipewire 的 memfd（tmpfs）占满导致看不到真凶；已改为用 `st_dev == stat("/")` 精确匹配根设备上的 O_WRONLY/O_RDWR fd 与 **可写共享 mmap**，并记录 `/proc/self/mountinfo` 中 `/`、`/boot`、`/var/lib/mac2go*` 的实际挂载来源、remount 失败后追加 `fuser -vm /` 输出。下次开机看 `vm-start.log` 的 `[rootfs]` 行即可定位并修复。
- **QMP 跟随关机/重启**（`qemupower.py` + `vmm._run_vm_once`）：后台线程连接 QEMU QMP socket（从 `/proc/<pid>/cmdline` `-qmp unix:...` 或 `/run/user/*/reims-ctl/*.qmp` 获取）。`SHUTDOWN reason=guest-shutdown` → 等 QEMU 退出/VM 状态停止后 `systemctl --no-block poweroff`；`SHUTDOWN reason=guest-reset` 或运行 >10s 的 `RESET` 事件 → 先 `reims-ctl stop --force` 等 QEMU 停止（保证 guest 断电、不重新进系统），再 `systemctl --no-block reboot`；根 ext4 保持 ro（设计目标；当前真机 remount 仍 EBUSY，实际仍 rw，见本节下方诊断）。
- **watchdog 停止**：`rootfs/usr/lib/systemd/system-shutdown/mac2go-shutdown` 由 systemd 在真正 reboot/poweroff 前执行，向 `/dev/watchdog*` 写 `V` magic close 并 `sync`，避免 `watchdog0: watchdog did not stop!`。
- **启动黑屏空档优化（2026-12-27）**：`screen-watch` 不再每帧/启动时全局 `sync`（会把 p3/qcow2 整盘 flush 阻塞同 U 盘启动），并延后 5s 首帧；`ocimage` marker 用 `版本:文件名:size:mtime_ns` 跳过未变化的 128MB raw 解析；`_remount_root` 用 `sync -f /` 只刷根 ext4；`wizard._wait_qemu_window()` 保持 TUI 启动页直到 `swaymsg -t get_tree` 看到 QEMU 窗口再关 foot。
- **真机复测（2026-12-27，新镜像）**：`wrapper/vm-start/ocimage` 都在同一秒内完成（黑屏根因已从“启动慢”变为 **`reims-ctl start` 自身要约 30 秒才真正拉起 QEMU**：09:25:17 调 start，`qemu.log` 记录 `started mac at 09:25:49`，原 30s 等待恰好在 QEMU 出现前 2 秒超时）；`_wait_qemu_window` 超时提高到 **90s**、提示“Reims vGPU 准备约 20–40 秒”，并每 15s 记录当前 sway 窗口列表（`app_id`/`name`）；窗口判定放宽为“除 `foot`/`mac2go-tui` 外的任意普通 con 窗口”，避免 reims-vgpu 窗口 app_id/标题不固定导致检测不到。内置 263 版 systemd-boot 的 `EFI/systemd/drivers/*x64.efi` 自动加载已用 QEMU+OVMF+vvfat 冒烟验证（驱动确实运行并写 `pending`→`returned1`）。`qemupower` 在真机成功跟随 macOS 关机/重启（`[qemupower] 检测到 guest 请求 poweroff/reboot` → `systemctl poweroff/reboot rc=0`）。

## 4.6 slirp DNS 与在线安装器卡死修复（2026-12-26）

- 真机新镜像：NTP 已把主机时钟校准（`tui.log` 记录 UTC 02:24:11，与真实 UTC 一致；macOS 恢复环境顶栏按 UTC 显示、比北京时间慢 8 小时只是时区显示）；偏好自动进 QEMU；但 InstallAssistant 卡在「正在载入安装信息…」，转圈停止、鼠标可动、无 panic；QEMU 仅运行约 4 分钟。
- 根因（与 steelbrain/reims-vgpu issue #286 一致）：QEMU 用户态网络 libslirp 只把 guest DNS 查询转发到主机 `/etc/resolv.conf` 第一个 IPv4 nameserver，不重试不回退；运营商 DNS `211.136.192.6` 对 Apple 的 HTTPS(TYPE65) 记录返回空应答（实测 `swscan.apple.com A=6 HTTPS=0`），`223.5.5.5`（A=6 HTTPS=3）/`119.29.29.29`（A=6 HTTPS=5）正常。在线恢复安装器（~1GB 在线恢复镜像）安装时要联网向 Apple 拉取安装信息/资产，DNS 异常导致卡死。
- 修复：
  - `rootfs/etc/NetworkManager/conf.d/99-mac2go-dns.conf`：`[main] dns=none`，不让 NM 覆盖 `/etc/resolv.conf`；
  - `netwizard.ensure_host_dns()`：对 `swscan.apple.com` 探测候选 DNS（223.5.5.5、119.29.29.29、1.1.1.1、原 nameserver）的 A 与 HTTPS(TYPE65)，选同时有应答的写在 resolv.conf 第一位，日志写入 `net.log`（`DNS 探测 ...` / `已写入 /etc/resolv.conf`）；wizard 联网后、ensure_vm 前调用；
  - `mac2go-vm-netwatch` 改为 O_SYNC 逐行写（含 TCP/UDP peers 与每 5 秒 CPU ticks）；`mac2go-screen-watch` 写日志/移动截图后 `sync`，避免硬断电 ext4 未回放丢诊断。

## 4.5 校时 / DNS / QEMU 网络采样（2026-12-26）

- 真机发现主机时钟比真实时间快约 8 小时（RTC 本地时间被当 UTC，NTP 未校时），QEMU 默认把主机 UTC 传给 macOS；在线恢复安装器（~1GB 在线恢复镜像）安装时需要 guest 联网拉取 Apple 安装信息，卡在「正在载入安装信息…」可能与此有关。
- 联网后 `wizard` 调用 `netwizard.ensure_host_dns()`（检测 `getent hosts`，`/etc/resolv.conf` 无 nameserver 时写 223.5.5.5/119.29.29.29/1.1.1.1 兜底）与 `netwizard.sync_clock()`（`timedatectl set-ntp true` + 重启 `systemd-timesyncd` 等待同步；失败用 `curl -sI` 的 HTTP `Date` 头走 `date -u -s` 兜底，并 `hwclock --systohc --utc`），结果写入 `tui.log`/`net.log`。
- `target-setup.sh` 启用 `systemd-timesyncd.service`，`rootfs/etc/systemd/timesyncd.conf.d/99-mac2go.conf` 配置 aliyun/tencent/apple NTP。
- `mac2go-vm-netwatch`（`mac2go-vm-run` 后台启动）每 5 秒采样 `ss -tnp` 中 QEMU 的远端连接与 `/proc/<pid>/stat` CPU ticks，写 `logs/vm-net.log`；配合 `mac2go-screen-watch` 的 `screen-latest.png` 判断卡死时 guest 是否在联网/是否还占用 CPU。

## 4.4 OpenCore 补丁修正与卡死取证（2026-12-25）

- 补丁版本 4（`ocimage.PATCH_VERSION="4"`）：版本 3 的 `IOPCIFamily probeBusGated` 漏写了 `Base` 符号名（`__ZN11IOPCIBridge13probeBusGatedEP14probeBusParams`），OpenCore 会在整个 kext 里匹配可能打错位置；已补上 `Base`，并加入 PR #215 的 `IOPCIIsHotplugPort | Fix PCI bus enumeration on AM5 | 13.0+`（Base `__ZN17IOPCIConfigurator18IOPCIIsHotplugPortEP16IOPCIConfigEntry`）。`debug=0x100` 会让 panic 停在屏幕而不是自动重启（解释了“这次卡死不是重启”）。
- 屏幕取证：`mac2go-vm-run` 启动 `/usr/local/bin/mac2go-screen-watch`，QEMU 运行期间 `grim` 每 5 秒截屏覆盖 `logs/screen-latest.png`（上一帧留 `screen-prev.png`），日志 `logs/screen-watch.log`；`packages.txt` 增加 `grim`。真机若仍卡死，读取 U 盘根分区 `/var/lib/mac2go/logs/` 即可看到最后画面/panic 文本。
- 已知耗时：`qemu.log` 显示 QEMU 启动后约 70–120 秒 Reims vGPU guest kext 才完成驱动初始化（`the guest's driver went on ... after its read of VERSION`），期间 `-v` 日志会停住，属于 vGPU 初始化而非死机；`ocimage` 在补丁版本变化后的首次启动需把 `opencore.qcow2` 转 raw 并改写（~40s），之后命中 `.mac2go-oc-patched` 标记会跳过。
