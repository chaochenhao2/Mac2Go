# AGENTS.md — 给接手本项目的 AI / 开发者的说明

## 项目目标

Mac2Go：做一个**可随身携带（Linux-To-Go）** 的 Linux 系统，开机全自动：

1. 加载驱动（全量模块/固件打包，udev 按设备懒加载）→ 最小图形环境（sway + Wayland）
2. 运行启动器 TUI：
   - 网络向导：有线插线则倒计时自动选有线；否则扫描 WiFi，列出已保存网络，输入密码，持久化到 Linux 启动分区
   - 硬件检测：判定 GPU 直通（VFIO）还是 Reims vGPU
   - 配置并全屏启动 QEMU 里的 macOS
3. 全局热键 `Ctrl + Win + Alt + Shift` 在 macOS（tty1 sway/QEMU）与 Linux 终端（tty2）之间切换

## 硬性约束（用户要求）

- **不要用 WSL**。构建走「QEMU 虚拟机里跑 Linux 构建机」的路线；Windows 侧用 Git Bash + Python。
- 用户默认 Python 3.13 系统环境，硬盘很紧（C 剩 ~11 GB，D 剩 ~17 GB），别随意下大文件到 C 盘；缓存放 `D:\_work\`。
- 说话用中文；回复简洁。
- 每次改动要同步更新 README.md / AGENTS.md，并 `git add` + `git commit`（git 路径：`D:\Program Files\Git\cmd\git.exe`）。
- 从 GitHub 下载慢：用 `https://gh-proxy.org/https://github.com/...`（注意是 `.org`，不是 `.com`），curl 需要 `--ssl-no-revoke`。Arch 包从 `https://mirrors.tuna.tsinghua.edu.cn/archlinux/` 下（快）。
- 用户偏好：UI / 提示用中文；不自己替用户做真机测试，硬件实测交给用户，本地只做 QEMU 冒烟测试。

## 上游与事实（2026-12-19 调研）

- `steelbrain/reims-vgpu`（Reims vGPU）：QEMU 虚拟 GPU `reims-graphics-pci`，Metal → Vulkan（metal2vulkan）。预编译发行包当前使用 `reims-vgpu-2026-12-25.481482c-linux-x86_64.tar.gz`（279 MB，nightly，含 WindowServer 编译卡死修复）内含 `reims-ctl`、`reims-util`、改过的 QEMU（内建 reims-vgpu 设备）、guest kexts 与 option ROM（旧 `2026-12-17.85d71eb` 备份在 `D:\_work\reims-cache\`）。Linux 版在 Debian 13 构建，需 glibc ≥ 2.41、Vulkan 驱动。系统内核要求 ≥ 6.13、KVM、`/dev/udmabuf`。
- Reims OS：CachyOS/Arch 系 live ISO（`archiso` 构建，sway + foot + NetworkManager + Calamares + reims-vgpu），可直接参考其包列表（`D:\_work\reims-cache\reimsos.pkgs.txt`）与 live 会话脚本（`D:\_work\reims-cache\profile\`）。
- `reims-ctl` 常用命令：`create NAME --macos tahoe [--dir DIR] --cpus N --memory 8G --resolution 1920x1080 --borderless true --gpu auto --audio true`；`set NAME --resolution WxH --borderless true ...`；`start NAME`（开窗口；Linux 上 QEMU 跑在 systemd 用户 scope `reims-ctl-NAME.scope`，需要用户级 systemd + sway 会话）；`command NAME -o launch.sh` 可导出实际 QEMU 命令；`gpus` 列出可用 GPU；`list --json`。
- 状态目录：`XDG_CONFIG_HOME`（`vms.toml`、`install.toml`）、`XDG_DATA_HOME`（`vms/NAME`、`qemu/`、`installers/`）、`XDG_CACHE_HOME`。
- 窗口：`REIMS_VGPU_WINDOW_BORDERLESS=1` / `--borderless`；`--resolution` 为桌面点数。Linux 上键盘被抓给 guest，`Ctrl+Alt+Super` 释放。因此全局热键必须在 evdev 层做（`src/hotkeyd/mac2go-hotkeyd.c`）。
- 本机硬件：AMD Ryzen 7 H 255（8C16T）+ Radeon 780M 核显，29.8 GB 内存；`D:\Program Files\qemu\qemu-system-x86_64.exe`（支持 `whpx`）；无独显 → 本机只能走 vGPU。Reims 官方在 Radeon 780M 上测过 macOS 26 Linux 版。

## 代码地图

- `src/launcher/mac2go/`：
  - `__main__.py` 子命令入口（`tui` / `vm-start` / `back` / `stop` / `status` / `logs` / `doctor`）
  - `paths.py` 持久目录与路径（`/var/lib/mac2go`，可用 `MAC2GO_DATA_DIR` 覆盖）
  - `store.py` `wifi.json` / `state.json` / `preferences.json` 原子读写（0600；共享 exFAT 忽略 chmod）
  - `tui.py` curses 组件（标题/菜单/输入框/确认页/倒计时）
  - `netwizard.py` 网卡分类、有线 DHCP、WiFi 扫描/连接/保存
  - `hwdetect.py` GPU / IOMMU / vfio 检测与模式判定、分辨率探测
  - `vmm.py` reims-ctl 封装、首次建 VM、启动命令、直通分支、`vm-start` 主循环
  - `wizard.py` 把上面串起来的主 TUI 流程
- `src/hotkeyd/mac2go-hotkeyd.c`：evdev 抓键盘 → uinput 转发 → 监听 Control+Super+Alt+Shift → 切 VT1/VT2
- `rootfs/`：会覆盖/新增到目标根文件系统的文件（`/etc/mac2go/*`、systemd 单元、`/usr/local/bin/*`、`/etc/profile.d/*`）
- `scripts/`：`build-in-builder.sh`（在 Arch 构建机里跑：分区/格式化/ pacstrap / 装 reims-vgpu / 叠加 rootfs / 装 systemd-boot）、`arch-mirrorlist`、`builder-bootstrap.sh`
- `tools/`：Windows 侧：`build_qemu.py`（拉起构建机并自动执行构建脚本）、`run_test_vm.py`（用 QEMU+OVMF 启动产出的镜像做冒烟测试、截图）

## 构建环境备忘（Windows 侧，无 WSL）

- 构建机：Arch Linux 官方 ISO（TUNA 下载），QEMU `-accel whpx` 启动；串口 `-serial tcp:127.0.0.1:PORT,server=on,wait=off` 自动登录 root 跑构建脚本。
- 目标盘：用 `qemu-img create -f raw out/mac2go.img 12G`（稀疏）直接作为构建机的第二块盘，构建机内对 `/dev/vdb` 分区安装，产出即可直接给 QEMU / `dd` 用。
- 依赖包清单与首次构建产物都在 `scripts/` 与 `docs/architecture.md` 维护，改动后同步更新。

## 当前进度（随做随更）

- [x] 调研上游与 Reims OS profile；恢复分享对话上下文
- [x] 下载依赖：`alpine-virt.iso`（68MB，构建机）、`archlinux-bootstrap.tar.zst`（128MB）、`reims-vgpu-2026-12-17.85d71eb-linux-x86_64.tar.gz`（254MB）、`bundled/` 三件 OpenCore/OcBinaryData/OVMF（共 23MiB，SHA-256 校验）
- [x] 启动器 / 热键守护 / rootfs 叠加层 / QEMU 无 WSL 构建流水线（`python tools/build.py --fresh --size 10G`，约 2.5 分钟产出 `out/mac2go.img`）
- [x] QEMU+OVMF 冒烟测试通过（`python tools/run_test_vm.py`）：
  - UEFI→systemd-boot→Arch 7.3.9→sway+foot 中文 TUI
  - 有线插线自动倒计时→NetworkManager DHCP→ping 通外网
  - 硬件检测（virtio GPU / llvmpipe / IOMMU 判断）
  - 启动分区磁盘检测三种状态（fresh / installer / installed）界面正确
  - 首次创建：Apple 恢复镜像下载（可断点续传）→ 本地 OpenCore 构建（内置缓存，不联网）→ 建盘 → 「准备启动」页
  - 热键 `Ctrl+Win+Alt+Shift` 成功切到 tty2（root 终端 + `mac2go logs`）
  - 关键修复：`/run/mac2go` 无写权限（改用 `$XDG_RUNTIME_DIR/mac2go/launch.json`）；`reims-ctl start` 立即返回导致 sway 被关（改为轮询 VM 状态直到停止）
- [x] 移动硬盘 / Linux-To-Go 布局（2026-12-19）：
  - 10G 基础镜像 DD 到 ≥32G 移动硬盘后，首次启动 `mac2go-data-mount` 自动在盘尾未分配空间建 exFAT 分区（GPT 分区名 `MAC2GO_SHARE`，**卷标 `MAC2GOSHARE`**——exFAT 卷标上限 11 字符，之前用 MAC2GO_SHARE 12 字符导致 mkfs 失败），挂载到 `/var/lib/mac2go/shared`
  - 有共享分区时 `Paths` 把 `vm_dir=shared/Mac2Go/macos`、`xdg_data_dir=shared/Mac2Go/data`（恢复镜像在 `reims-ctl/installers`）、`settings_dir=shared/Mac2Go/config`（`wifi.json`/`state.json`，重刷镜像不丢），logs/缓存仍在 root ext4 的 `/var/lib/mac2go`；普通文件也可放 exFAT 任意位置，Windows/macOS 可直接读写
  - 虚拟磁盘上限 `--disk-size` 自动按共享分区剩余空间取 `max(24G, min(128G, free-8G))`
  - 小盘/10G 测试镜像无未分配空间时自动退化到根分区路径
  - initramfs 补 `ehci_pci ehci_hcd uhci_hcd ohci_pci exfat`（USB2 移动硬盘可引导）；安装 `exfatprogs`
  - `vm_start_main`：`reims-vgpu` 启动失败或 VM 8s 内退出 → 自动 `reims-ctl set --graphics vmware-svga` 重试一次；都失败写 `logs/last-error.txt`，`mac2go-session` 在 sway 退出后把错误摘要打印到 tty1
  - 验证：`qemu-img convert -S 4M out/mac2go.img ext-test.qcow2 && qemu-img resize ext-test.qcow2 24G` 模拟大移动硬盘，首次启动自动建分区+格式化+挂载成功，二次启动按卷标自动挂载；10G 小盘回归正常（截图 `out/test/ext-second-boot.png`、`out/test/small-disk-boot.png`）
  - 踩坑：Windows 用 Python `write_text` 改 `rootfs/` 脚本会写成 CRLF，导致 `/usr/local/bin/*` shebang 失效（systemd status=203/EXEC），改完必须确保 rootfs 脚本 LF
- [x] U 盘真机首测（2026-12-19，29G hp x796w，Ryzen 7 H 255 + 780M）：
  - UEFI 引导、TUI、WiFi 向导、硬件检测、共享 exFAT 分区（`MAC2GOSHARE`）自动创建+挂载、下载 recovery (960MB) 与转换 installer.img (2.5GB)、OpenCore 构建全部成功；VM 目录确实落在共享分区 `/var/lib/mac2go/shared/Mac2Go/macos`
  - 问题：点「准备启动」后没有日志就退回 tty1 shell；且随后 `reboot` 卡住、强制断电导致 ext4 journal recovery。已从 U 盘只读解析日志确认 logs 目录为空（vm-start 可能根本没写日志/日志因断电丢失）
  - 加固：新增 `/usr/local/bin/mac2go-vm-run` 包装脚本（先日志、设 dbus、exec vm-start）、`tui.log` 记录「准备启动」按键与 spawn、所有日志 O_SYNC、vm-start 异常落盘、失败附 KVM/udmabuf/gpus 诊断、`_vm_state` 按 `reims-ctl show` 的 state 字段判断
  - 复测（2026-12-19，重写 U 盘后，只覆盖前 10G，p3 exFAT 保留）：新日志落盘成功，`logs/last-error.txt` + `vm-start.log` 显示真正原因：
    - `start failed: QEMU failed to start`，`bind(unix:/var/lib/mac2go/shared/Mac2Go/macos/qmp.sock): Operation not permitted`
    - 真因：reims-ctl 在 Linux 上把 QMP socket 放 VM 目录里（路径 <100 字节时），内核 exFAT 不支持 Unix socket；路径 ≥100 字节时 reims-ctl 会改用 `XDG_RUNTIME_DIR` 下的哈希 `.qmp`（tmpfs）
    - 修复（`paths.py`）：`_ctl_dir_for_reims_ctl` / `Paths.vm_dir_ctl`，共享 exFAT 时给 `reims-ctl create --dir` 的路径用 `/./` 填充到 ≥ 91 字节（`<dir>/qmp.sock` ≥ 100），TUI 与内部仍用干净 `paths.vm_dir`；验证 reims-ctl 读取 vms.toml 不会规范化掉 `/./`
    - 注：U 盘 p3 旧数据（recovery dmg/installer）仍在，新 root 无 vms.toml 时 inspect_vm 按 stale 清理 `macos` 目录并重建 VM（recovery dmg 位于 data/installers 会被复用）
    - QEMU 冒烟验证（`ext-test.qcow2` 24G 模拟共享盘，nested KVM）：完整向导走通（wired 自动、下载恢复镜像 961MB、转换 installer.img 2.7GB、建 VM）；按 Enter 后 `vm-start.log` 显示 `mac: started; keeping the session alive until the VM stops`，`mac2go status` 显示 `mac: running (pid 694)`，不再有 QMP socket EPERM；`reims-ctl show` 的 directory 为 `/./` 填充路径。测试机只有 llvmpipe，画面黑但 VM 保持运行；真机 GPU 实测交给用户
- [x] OpenCore 开启内核详细启动 `-v`（用户要求，2026-12-19）：
  - reims-ctl 不暴露该开关，但其子进程 `reims-util opencore` 支持 `--verbose-boot`（自动给 boot-args 追加 `-v`）
  - 新增 `rootfs/usr/local/bin/mac2go-reims-util` 包装脚本（含 `opencore` 参数时追加 `--verbose-boot`，其余透传）；`scripts/target-setup.sh` 把 `/opt/reims-vgpu/bin/reims-util` 改名为 `reims-util.real`，`/opt/reims-vgpu/bin/reims-util` 与 `/usr/bin/reims-util` 软链到包装脚本，并加入 chmod 755 列表
- [x] WiFi 配置迁移到共享 exFAT + 增量写盘（2026-12-19，用户要求「不要每次刻盘都全部重写，伤 U 盘」「存的 WiFi 没用上」）：
  - 根因：之前整盘写前 10G 会用镜像的 GPT 覆盖主 GPT（丢 p3 分区项），下次启动 `mac2go-data-mount` 重建/格式化 p3 → 旧恢复镜像丢失要重下；且 `wifi.json` 在 root ext4 被重写清掉
  - `paths.py`：共享分区存在时 `settings_dir=shared/Mac2Go/config`，`wifi_json`/`state_json` 放这里；`store.py` 的 chmod 捕获 exFAT 不支持的 OSError
  - 新增 `tools/flash_usb.py`（Windows，管理员）：增量模式要求目标盘 p1/p2 起止扇区与镜像一致；4MiB 读盘、1MiB 对比只写变化块；GPT 用镜像 p1/p2 项替换（同步新 PARTUUID 以匹配 root=PARTUUID）并保留额外分区（主 GPT 丢 p3 项时从盘尾备份 GPT 找回），备份 GPT 同步更新；p3 数据区完全不碰；布局不一致时必须 `--full` 才整盘重写（会抹掉共享分区）
  - 使用：`python tools/flash_usb.py --disk 1 --image out/mac2go.img --log ... --progress ...`（需提权锁定并卸载目标盘卷）
- [x] 修复 WiFi `Insufficient privileges`（2026-12-20）：
  - 根因：`mac2go-live-user` 用了 bash 内置变量名 `GROUPS`，赋值失效 → useradd/usermod 实际加的是 gid 0，liveuser 组为 `1000(liveuser),0(root)`，缺少 wheel/video/input/render/audio/kvm；非 sudo 的 nmcli 走 polkit 被拒时报 Insufficient privileges
  - 修复：`DEV_GROUPS` 变量；新增 `rootfs/etc/polkit-1/rules.d/50-mac2go-network.rules` 对 liveuser/wheel 放行 NetworkManager 动作；`netwizard.py` 新增 `nm_run()`（sudo 优先，Insufficient privileges 自动退回当前用户重试）、`priv()`/连接细节写 `logs/net.log`、`is_online()` 补 TCP 探测
  - QEMU 验证：`id` 显示 liveuser 组为 `1000(liveuser),983(video),987(render),990(kvm),992(input),995(audio),998(wheel)`；不带 sudo 执行 `nmcli connection add type dummy ...` 成功（polkit 规则生效）
- [x] 修复 macOS 内核 `Non-monotonic time` panic（2026-12-20）：
  - 现象：真机 `-v` 启动到 ACPI/CPU 初始化后 panic：`panic(cpu 1 caller ...): Non-monotonic time: Invoke at 0x..., runnable at 0x...`（`sched_prio.c`），发生在 PCI 枚举前后；原因是 AMD 宿主机多核 TSC 轻微不同步触发 XNU 断言
  - 对照证据：Windows Reims-Go（`M:\WSMData\WSM-Runtime\vms\wsm-default`，WHPX 同机同 780M）能正常启动且 OpenCore 没打任何 AMD 补丁（boot-args `keepsyms=1 tlbto_us=0 vti=9`，Kernel>Patch 只有 2 条 Hide the VM）；WHPX 的 guest TSC 稳定，Linux KVM `+invtsc` 才会触发 non-monotonic，所以 Linux 仍需补丁
  - 修复（补丁版本 2）：`ocimage.py` 在 `vm-start` 前把干净 `opencore.qcow2` 转 raw `opencore-mac2go.img`（版本变化强制重转），纯 Python 解析 GPT+FAT32 改写 `EFI/OC/config.plist`：移除旧 Mac2Go 补丁后追加 3 条 AMD_Vanilla 补丁并保留 `ReplaceMask`（Visual 12.0+；Visual 12.0–26.3; laobamac/PR #215 26.4+ 偏移 0x490），boot-args 仅兜底 `-v`（去掉 `TSC_sync_margin=0`）；更新 `vm.toml` 的 `q35.opencore/opencore_format=raw`，标记版本 `2`
  - 踩坑：版本 1 的 `ReplaceMask` 写成了空 bytes，OpenCore 把 Replace 前半段 0x00 覆盖进内核指令导致 OpenCore 交给 XNU 后立刻卡死无日志；版本 2 已核对每条 Find/Mask/Replace/ReplaceMask 等长（20/20/20/20、13/13/13/13、13/13/13/13）
  - 离线验证：对真机 U 盘提取的 `opencore.qcow2` 转 raw 调 `patch_raw_image`：config.plist 19024→21673 字节，补丁 2→5 条，boot-args 含 `-v`，重复调用会替换旧 Mac2Go 条目
  - 补丁版本 3（2026-12-20）：加入 AMD_Vanilla PR #215 / laobamac a174cca 的 `IOPCIFamily probeBusGated | Disable 10 bit tags | 26.0+`（CaseySJ，PR 评论确认在 macOS 26.7.1 / Darwin 25.6.0 上可全新安装）；boot-args 自动加 `debug=0x100`（panic 不自动重启，方便抓屏）；再次复测 Recovery 里没抹盘直接点重装会重启（disk.qcow2 始终 196,992 字节没被写过），提示用户必须先在磁盘工具抹成 APFS/GUID；29G U 盘 p3 仅约 16G 可用，装 Tahoe 至少要 40G 以上空间
  - 真机 U 盘实测数据（p3 exFAT 仍完整保留，WiFi 已写入 `/Mac2Go/config/wifi.json`）：`logs/qemu.log` 显示 QEMU 正常用 Radeon 780M RADV + Reims vGPU 启动、窗口打开；recovery 镜像 960MB、installer.img 2.66GB 都在 `Mac2Go/` 下
  - 增量写盘已实现在有 p3 的 U 盘上保留 `MAC2GO_SHARE`（日志「保留的额外分区：MAC2GO_SHARE」）；本次重刷镜像（加 ocimage）增量写入约 4.5GB，续写只补 19MB，p3/WiFi/recovery 未动
  - 首次实测（2026-12-19）：扫描 10238MB、写入 4461MB（省 56.4%），用时 385s；此前整盘写已把 U 盘主/备份 GPT 的 p3 项都覆盖，工具日志「保留的额外分区：无」，所以这次启动仍会重建格式化 p3（需最后一次重下 recovery + 重输 WiFi）；之后 p3 存在 GPT 里，增量写会保留分区与数据
- [x] 真机进入 macOS Recovery（2026-12-20，补丁版本 2 生效）：
  - 用户确认已能进 Recovery；进 Recovery 后点「重新安装 macOS → 继续 → 正在载入安装信息」会重启，`serial.log` 出现第二次 OpenCore 启动（`BdsDxe` 两次），这是安装流程的下一阶段（重启进安装器），不是崩溃；当时 QEMU 在重启 18 秒后被 pid1 SIGTERM（用户手动关机/重启宿主机），未能看到后续是否继续安装
  - 变慢根因：`vms.toml` 仍在根分区，增量刷镜像后丢失 → `inspect_vm` 把 p3 上已有 VM 当 `stale` 清掉重建（重新转换 installer.img 等），且 TUI 每页都要按 Enter
  - 改进：`reimsctl.base_env` 的 `XDG_CONFIG_HOME` 改用 `paths.xdg_config_dir`（共享 exFAT 时为 `Mac2Go/config`，与 wifi/state 同目录），reims-ctl 注册表/迁移状态跨重刷保留
  - 新增 `reimsctl.ensure_registry`：共享分区已有 `macos/vm.toml` 但注册表缺失时自动补 `[[vm]] name="mac" dir=<填充路径>`，不再当空盘重建；`inspect_vm` 开头调用
  - 新增自动启动（`wizard.py`）：`inspect_vm` 得到 installed/installer/importable 且 `state.json` 有 `last_mode` + `last_resolution` 时，显示 3 秒倒计时页（不按任意键则自动继续；按任意键才进设置向导）→ `_auto_net` 静默连有线或已保存 WiFi（失败不阻塞）→ `ensure_vm` → 直接全屏启动；`MAC2GO_WIZARD=1` 可强制走交互向导
  - 自动网络日志写 `/var/lib/mac2go/logs/net.log`
  - 精简 TUI（2026-12-20，用户反馈 Enter 太多）：默认走「快速流程」（`_fast_boot`）：启动只显示 2 秒欢迎/状态页（不按键自动继续；按任意键才进完整设置向导），硬件每 boot 自动检测（换电脑自动适配分辨率/模式并更新 state.json），网络自动（已连接/有线/已保存 WiFi 自动连；都不行才弹 WiFi 选择列表），之后直接 `ensure_vm` → 全屏启动；跳过欢迎/硬件/检测/准备启动页。首次使用同样无多余 Enter（仅选网络/输密码）。`netwizard` 连接成功即直接返回，不再要求按 Enter 继续；自动流程对已保存 WiFi 先扫描可见性，避免不在范围内白等超时；`ensure_vm` 失败页可按 N 重新选网
  - `_vm_disk_size_gb` 修正：不再强制 ≥24G 而超物理可用空间，改为 `max(8, min(128, free-4))`；29G U 盘实测 p3 可用仅约 16G，Tahoe 装完需 ≥40G
- [x] 启动偏好 `preferences.json`（2026-12-25，用户要求）：
  - `paths.preferences_json = settings_dir/preferences.json`（共享分区 `Mac2Go/config/preferences.json`）；`store.py` 新增 `preferences()` / `save_preferences()` / `clear_preferences()`
  - 有效偏好判定 `_pref_valid`：文件存在、`auto_start == true`、`net.kind` 合法、`mode` 合法、`resolution` 为 `WxH`、`net.kind == "wifi"` 时 SSID 必须已保存密码；无效则直接走现有完整向导（在启动前写入偏好）；有效才显示 2 秒自动启动页并进 `_fast_boot`
  - `_fast_boot`：换电脑时按 `hwdetect.detect` 自动适配 mode/resolution 并写回偏好；网络按偏好执行（偏好 wifi 只自动连该 SSID；不可用时若有网线自动切有线并更新偏好，否则弹 `wifi_picker` 可跳过；偏好 wired 失败时尝试已保存可见 WiFi 否则询问；none 不自动联网）
  - 安装阶段（`vm_state.kind` 为 fresh/stale/installer/orphan）必须联网：不允许跳过，会停在「安装阶段必须联网」页；`installed/importable` 可离线；完整向导跳过网络后检测到安装阶段也会强制重新选网；`_ask_net` 负责询问有线/WiFi 及安装阶段强制联网
  - `mac2go status` 显示当前启动偏好；`cmd_status` 的 Store 传入 preferences 路径
  - 文档：`docs/architecture.md` 4.3、`README.md`；`mac2go status` 显示偏好
  - 2026-12-25 已 `python tools/build.py --fresh --size 10G` 构建成功（`MAC2GO_BUILD_OK`），并用增量写盘刷入 U 盘（`C:\WINDOWS\system32\sudo` 提权运行 `tools/flash_usb.py --disk 1`；写入 4460.0MB，保留 `MAC2GO_SHARE`，用时 393s，`DONE`）；Windows UAC 已关闭时不要用 `Start-Process -Verb RunAs`，直接用系统内置 `sudo`（内联模式，已验证可提权）
- [x] 偏好流程真机反馈修复 + OpenCore 补丁 v4 / 屏幕取证（2026-12-25 真机数据）：
  - U 盘日志确认：本次启动时 `preferences.json` 尚不存在（`tui.log`: 未自动启动（未找到偏好文件 preferences.json），进入完整设置向导），完整向导结束后才写入偏好（wifi `CMCC-629-5G`、vgpu、3072x1920），所以这次进了向导是首次正常行为；下次开机应直接走偏好自动流程
  - 真机卡死证据：`disk.qcow2` 经 `discard=unmap` 抹盘回收后仍 196992 字节（文件小不能证明没写盘）；`serial.log` 仅 OpenCore handoff（正常，macOS 不走串口）；`qemu.log` 显示 QEMU 启动后约 73s 才出现 guest vGPU driver（`-v` 日志会停一会，属 vGPU 初始化，非卡死）；`vm-start.log` 显示 `debug=0x100` 下 panic 会停屏（不再自动重启），与用户“这次卡死而不是重启”一致；`IOPCIFamily probeBusGated` 补丁 v3 漏 `Base` 符号导致可能打错位置
  - 修复 v4：`ocimage.py` `PATCH_VERSION="4"`，补 `Base=__ZN11IOPCIBridge13probeBusGatedEP14probeBusParams`，新增 PR #215 `IOPCIIsHotplugPort`（Base `__ZN17IOPCIConfigurator18IOPCIIsHotplugPortEP16IOPCIConfigEntry`），离线测试 config.plist 19024→23425 字节、5 条补丁、Base 正确
  - 自动流程：有效偏好不再显示 2 秒欢迎页，直接 `_fast_boot`；`netwizard.scan_wifi_retry`（最多 3 次、22s、rfkill unblock）冷启动重试扫描；`_wifi_pref_auto` 扫描到偏好 SSID 才连接、连接超时 25s 失败重试一次、扫描完全无结果时按保存凭据直连兜底
  - 屏幕取证：`rootfs/usr/local/bin/mac2go-screen-watch`（`grim` 每 5 秒截屏到 `/var/lib/mac2go/logs/screen-latest.png`，上一帧 `screen-prev.png`）+ `mac2go-vm-run` 后台启动；`packages.txt` 加 `grim`；`target-setup.sh` chmod 列表加入
  - 2026-12-25 已重新构建（`MAC2GO_BUILD_OK`）并增量刷入 U 盘（写入 6093.0MB，保留 `MAC2GO_SHARE`，DONE）；U 盘 `preferences.json` 仍在（wifi CMCC-629-5G / vgpu / 3072x1920），下次启动应直接自动流程
- [x] 偏好自动流程真机生效 + 「正在载入安装信息」卡死取证（2026-12-26）：
  - 真机日志：`tui.log` 显示 `检测到有效偏好，直接进入快速流程`、`vm_state=installer`；`net.log` 显示扫描 18 个网络后直接连上偏好 `CMCC-629-5G`，未进向导；`screen-latest.png` 记录到最后画面是安装器窗口「安装 macOS Tahoe / 正在载入安装信息…」（非 panic，`debug=0x100` 下没有 panic 文本），最后两帧完全一致（界面冻结）；`disk.qcow2` 247MB（抹盘已写 APFS 元数据），逻辑大小 24G；`qemu.log` 无错误，QEMU 运行约 5m38s，guest vGPU 驱动在启动后 ~92s 初始化完成（黑屏/日志停顿属 vGPU 初始化）
  - 发现主机系统时钟比真实时间快约 8 小时（Linux 把 Windows 本地时间 RTC 当 UTC，NTP 未校时），传给 macOS 的 RTC 时间同样偏移；在线恢复安装器（`macOS-Tahoe-online-installer.dmg`）需要 guest 联网向 Apple 拉取安装信息，时间/DNS/guest 网络任一异常都可能卡在「正在载入安装信息」
  - 修复：`scripts/target-setup.sh` enable `systemd-timesyncd` + `rootfs/etc/systemd/timesyncd.conf.d/99-mac2go.conf`（aliyun/tencent/apple NTP）；`netwizard.sync_clock()` 联网后强制 `timedatectl set-ntp true`/重启 timesyncd 并等同步，失败用 `curl -sI` 的 HTTP Date 兜底 `date -u -s` 校时；`netwizard.ensure_host_dns()` 检测 DNS，无 nameserver 时写 223.5.5.5/119.29.29.29/1.1.1.1 兜底；wizard 快速/完整流程联网后调用并记日志
  - 新增 `rootfs/usr/local/bin/mac2go-vm-netwatch`（vm-run 后台启动）：每 5s 采样 QEMU 的 host TCP peers（`ss -tnp`）和 CPU ticks 写 `logs/vm-net.log`，用于判断 guest 是否在联网/是否死机；`mac2go logs` 加 `vm-net.log` / `screen-watch.log`
  - 2026-12-26 已重新构建并增量刷入 U 盘（写入 5819.0MB，保留 `MAC2GO_SHARE`，DONE）
- [x] 「正在载入安装信息」真正根因定位与修复（2026-12-26，上游 issue #286 完全一致）：
  - 新镜像真机：偏好自动进 QEMU、NTP 成功（`tui.log`: `时钟同步：NTP 已同步（UTC 2026-12-26 02:24:11）`，主机 UTC 实际正确；macOS 恢复环境顶栏按 UTC 显示为 02:24，比北京时间慢 8 小时只是时区显示，非时钟错误）、Guest vGPU 驱动 02:27:49 起来、界面可操作（鼠标能动）但安装器「正在载入安装信息…」转圈停住；QEMU 仅运行约 4 分钟（02:24:16–02:28:16Z），无 panic/错误，`debug=0x100` 未触发
  - 根因：QEMU 用户态网络（libslirp）只把 guest DNS 查询转发给主机 `/etc/resolv.conf` 第一个 IPv4 nameserver，不重试不回退；当时运营商 DNS `211.136.192.6` 对 Apple 的 HTTPS(TYPE65) 查询返回空应答（实测 `swscan.apple.com A=6 HTTPS=0`），而 `223.5.5.5`（A=6 HTTPS=3）、`119.29.29.29`（A=6 HTTPS=5）正常；在线恢复安装器需要 guest 联网向 Apple 拉取安装信息，DNS 异常导致「正在载入安装信息」卡死（与 steelbrain/reims-vgpu issue #286 症状/原因一致）
  - 修复：`rootfs/etc/NetworkManager/conf.d/99-mac2go-dns.conf` 设 `dns=none`（不让 NM 覆盖 resolv.conf）；`netwizard.ensure_host_dns()` 改为按序探测 `223.5.5.5 / 119.29.29.29 / 1.1.1.1 / 原 nameserver` 对 `swscan.apple.com` 的 A 与 HTTPS(65) 查询，选能同时返回记录的公共 DNS 写在 `/etc/resolv.conf` 第一位；wizard 在联网后、启动 VM 前调用（日志见 `net.log` 的 `DNS 探测 ...`）
  - 断电日志丢失修复：上一轮硬断电导致 ext4 未回放日志，`vm-net.log` 只读到头两行、截图文件异常；`mac2go-vm-netwatch` 改为 O_SYNC 写并同时记录 TCP/UDP peers 与每 5 秒 CPU ticks；`mac2go-screen-watch` 每次写日志/移动截图后执行 `sync`
  - 另注：`vm-net.log` 里 QEMU 启动到 guest `cpu_ticks_5s` 有一轮为 0 是正常（未运行阶段的采样）；新镜像中 `ocimage` 命中补丁版本 4 缓存，不再重复转 raw
  - 2026-12-26 已重新构建（`MAC2GO_BUILD_OK`）并增量刷入 U 盘（第一次写盘 err=21 中断，重跑续写 DONE：写入 4660.0MB，保留 `MAC2GO_SHARE`）；U 盘偏好/已抹盘 `disk.qcow2` 仍在
- [ ] 真机（Ryzen 7 H 255 + Radeon 780M）复测：偏好自动直进 QEMU；在线安装器在公共 DNS 下是否能过「正在载入安装信息」（上游 issue #286 评论显示在线安装需下载约 7GB，且可能因长下载丢连接失败，最终稳定方案仍是 `--offline` 完整安装器或更大空间）；若仍卡死读 `logs/vm-net.log`（看 tcp/udp peers 是否有 Apple 连接）、`logs/screen-latest.png`、`logs/net.log`；注意 29G U 盘 p3 仅约 16G 可用，Tahoe 真装需 ≥64G（建议 128G）盘
- [ ] 2026-12-26 晚新镜像真机（DNS 修复后）：
  - `net.log`: `DNS 探测 223.5.5.5: swscan.apple.com A=11 HTTPS(65)=3`，已写 resolv.conf 首选 223.5.5.5；NTP 成功 UTC 03:17:49（主机真实时间正确）
  - `vm-net.log`：guest 确实连上 Apple（17.179.124.120:443、17.57.145.139:5223 APNs、23.11.38.161:80、`120.232.104.155:443`=swscan/mesu.apple.com、`120.241.224.167:443`、`183.240.239.20:80`=xp.apple.com 等），CPU 活跃（5s ticks 500~5855）；`screen-prev=恢复主菜单`，`screen-latest=安装器正在载入安装信息`，QEMU 日志 03:23:15Z 硬断电结束
  - 关键观察：Apple 更新/CDN 连接从 03:22:57Z 才开始，03:23:15Z 就断电，安装器打开后仅 ~15–20 秒用户就断电了；在线安装器加载信息阶段主线程同步等待时转圈会停，可能只是还在下载/校验（上游称在线安装会下载 ~7GB）
    - 待验证：让用户到「正在载入安装信息」后至少等 5–10 分钟；若仍不动，再给 `vm-netwatch` 加 `ss -tinp` 字节计数判断是真下载还是 TLS 卡住；`screen-watch.log` 记录每帧 md5 判断画面是否刷新
- [x] 升级 Reims vGPU 修复 macOS UI 冻结（2026-12-26）：
  - 用户反馈：不是下载等待，UI 完全停住、点击无反应（鼠标是 QEMU/宿主光标），macOS 系统/WindowServer 冻结；日志对照：QEMU 进程 CPU 仍忙且连上 Apple CDN，但 `metal2vulkan-degrade-device-color-conversion` 在 InstallAssistant 启动后停止增长（显示刷新基本冻结），符合图形/WindowServer 被阻塞
  - 上游提交：`bd76181 Leave a compile thread for another context`（2026-12-21，编译池被其它 context 占满时扫描输出/WindowServer 回复被卡住；每个 context 最多占 N-1 个 worker）、`914667a Grant the scanout without waiting for every app`（2026-12-23，扫描输出 grant 不再等所有 app 的编译）；我们原来用的 2026-12-17.85d71eb 早于这些修复；另有 `73be55c`、`c9ee353` 等后续修复
  - 升级：下载 `reims-vgpu-2026-12-25.481482c-linux-x86_64.tar.gz`（279,216,652 字节，SHA-256 `44bb1c147c3cedfdf80b844d16218f4205dbd94451c226adde69c4ddb377f807` 校验通过）替换 `D:\_work\reims-cache\reims-vgpu-linux-x86_64.tar.gz`，旧 12-17 包备份为 `reims-vgpu-2026-12-17.85d71eb-linux-x86_64.tar.gz`；未动 Windows 的 Reims-Go/WSMData
  - 新包 `reims-ctl 2026-12-25.481482c (481482ca)`；首次启动时新 reims-ctl 会自动把 `opencore-mac2go.img` 里旧的 Reims guest kext 替换为当前版本的 kext（保留自定义 config/补丁）
  - 已重新构建（`MAC2GO_BUILD_OK`，110s）并增量刷入 U 盘（写入 6463.0MB，保留 `MAC2GO_SHARE`，DONE）
- [x] 新 Reims 首次真机：仍卡且很卡 → 发现 guest kexts 没换成新版（2026-12-26）：
  - `vm-start.log` 显示新 `reims-ctl` 已把旧 raw 镜像驱动合并到 `<vm_dir>/opencore.img` 并修改 vm.toml，但我们的 `ocimage.ensure_patched_opencore` 仍按旧逻辑把 vm.toml 重置回 `opencore-mac2go.img`（并从干净的 `opencore.qcow2` 重转，里面是旧 12-17 kexts），同时留下 `opencore.img` 导致下一次 `reims-ctl start` 报 `directory holds .../opencore.img, which is not the OpenCore image its settings name ...` 拒绝更新；结果 VM 实际运行「旧 12-17 guest kexts + 新 12-25 host」，表现 GPU 很卡/冻结
  - 修复：`ocimage.ensure_patched_opencore` 改为读取 vm.toml 当前 `opencore`/`opencore_format`，若已是 raw（如 `opencore.img`）就地对当前文件应用/确认补丁，只有 qcow2 才转换为 raw `opencore-mac2go.img` 并改 vm.toml；marker 记录 `PATCH_VERSION:文件名`；`vmm.ensure_vm` 调用 `reims-ctl set` 前先 `_cleanup_oc_conflict` 删除未被 vm.toml 引用的残留 `opencore.img`/`opencore.new.*`，并把 set 超时加到 240s（首次合并 128MB 镜像耗时几十秒）
  - 已重新构建（`MAC2GO_BUILD_OK`）并增量刷入 U 盘（写入 6428.0MB，保留 `MAC2GO_SHARE`，DONE）；下一次启动应先 `reims-ctl set` 合并新 kexts 到 `opencore.img`（vm-start.log 应出现 `kept its OpenCore image, with reims-vgpu's macOS drivers ... replaced by this reims-ctl's`），再由 ocimage 给该 raw 文件打补丁后启动
- [x] 真机验证新版 guest kexts 生效（2026-12-26）：
  - `vm-start.log` 显示 ocimage 清理了残留 `opencore.img`，随后 `[opencore.img] OC 补丁完成 ... config.plist 23425 -> 23429`；QEMU 用 `opencore.img` 启动；用户反馈「GPU 回来了」（不卡了），但打开安装器仍停在「正在载入安装信息…」
  - 当时曾误判为在线下载/校验慢；**后续通过 Arch Linux 里的 AI 会话（导出 `opencode.txt`）从 guest 内存中取出 panic 才确认真正根因**（见下一条）
- [x] 真正根因与永久修复：宿主机 TSC 不稳定导致 XNU `fq_codel` panic（2026-12-26，来自 U 盘 Arch 会话经验）：
  - 现象：8 vCPU 下点「重新安装 macOS」/InstallAssistant 打开后，画面立刻定格（转圈停、点击无反应、鼠标可能是 QEMU 宿主光标），8 个 vCPU 线程 100% 自旋、`disk.qcow2` 无变化、AppleVirtIO 网络连接在跑；`NSSoftLinking Quartz framework` 日志是正常噪音，不是原因
  - 证据：通过 QMP `info registers -a` 看到 7 个 vCPU 停在 XNU `mp_kdp_wait()`（panic 等待），从 QEMU 进程 guest RAM memfd（如 `/proc/<pid>/fd/13`，16GiB）里扫出 panic 文本：
    `panic(cpu 3 caller ...): assertion failed: now >= *pkt_enq_time, file: .../bsd/net/classq/classq_fq_codel.c, line 1127 @uipc_socket.c:8260`，栈：`fq_codel_dq → fq_if_flow_feedback → ifclassq_dequeue → IONetworkInterface::dequeueOutputPackets → AppleVirtIONetwork::outputStart`，在 InstallAssistant 启动触发 `ifnet_attach` 网络输出时触发
  - 宿主机原因：AMD Ryzen 7 H 255（Hawk Point/8840HS 同类）固件/内核 bug，CPU0 的 TSC 比 CPU1–15 落后约 3.228e9 周期（~851ms）；Arch 启动日志 `Measured 3228296498 cycles TSC warp between CPUs, turning off TSC clock`，host clocksource 变成 `hpet`（`/sys/devices/system/clocksource/clocksource0/available_clocksource` 无 `tsc`），KVM 日志 `kvm: SMP vm created on host with unstable TSC; guest TSC will not be reliable`，进入全局 unreliable-TSC 补偿路径；即使把 QEMU 绑到 CPU1–15 也无效（`tsc_unstable` 是全局标志）
  - 失败尝试：注入 `Lilu.kext` v1.7.2 + `ForgedInvariant.kext` v1.5.0（源放 `/usr/share/mac2go/kexts`，ocimage 写入 `EFI/OC/Kexts` 和 `Kernel.Add`，patch 版本 5），日志确认 kext 加载（`ForgedInvariant TSCSyncer` banner，uptime 1.303s），但 8 vCPU 下仍在 InstallAssistant 启动时 panic；**不要继续把 ForgedInvariant 当修复依赖**
  - 有效修复（已验证）：当宿主机 `available_clocksource` 不含 `tsc` 时强制 VM 只用 **1 个 vCPU**（所有时间戳来自单 CPU，不再有跨 vCPU TSC 比较）；1 vCPU 下 installer 能通过 Continue → 许可协议 → 选盘界面（磁盘列表出现 `macOS Base System` 与虚拟盘）；8 vCPU 约在 uptime 141–187s 必 panic
    - `vmm.py` 新增 `_host_tsc_unstable()` + `sizing()` 中 `if _host_tsc_unstable(): cpus = 1`；`ensure_vm` 提示中注明强制单核原因
    - 已从 Arch 会话把修复同步进仓库（Arch 里 AI 只改了 U 盘 live rootfs 的 `/usr/local/lib/mac2go/mac2go/vmm.py`；若重建镜像不同步会被覆盖）；同时把 `ocimage` 改为 raw 镜像每次启动都校验补丁（幂等无变化不重写 config），避免 reims-ctl 合并/重建后丢补丁
    - U 盘上当前 `opencore.img` 已被 Arch 会话注入 Lilu/ForgedInvariant（marker `5:opencore.img`，备份 `/var/lib/mac2go/cache/backups/opencore.img.pre-tsc-fix`）；随 1 vCPU 修复一并保留但不再需要（无害）
    - 已重新构建（`MAC2GO_BUILD_OK`）并增量刷入 U 盘（第一次 err=21，重跑续写 DONE：写入 988MB，保留 `MAC2GO_SHARE`，用时 161s）；U 盘 p3 上 Arch 会话留下的 `opencore.img` 和日志保留
  - 另：reboot 时提示先杀进程，是因为 QEMU 跑在 sway/foot cgroup 而非 systemd 用户 scope；`mac2go-live-user` 已加 liveuser linger + 启动 `user@1000.service`，让 reims-ctl 将 QEMU 放进用户 scope，关机/重启时能正常结束 VM；**启动 `user@1000.service` 必须 `systemctl --no-block`**（同步等待会卡在 `mac2go-live-user.service` Before=getty@tty1，启动停在 ext4 fsck `MAC2GO: clean` 画面，TUI 不运行、日志为空）
  - 存储仍是独立阻塞：当前 U 盘 p3 仅 19G/剩 ~16G、`disk.qcow2` 24G，真装 Tahoe 需要 ≥40–45G 可用；只验证流程不受影响，真装需换 ≥64G（建议 128G）盘
  - 经验：遇到「界面定格但 QEMU CPU 满/有网络连接」先不要猜下载或 UI；用 QMP 读 vCPU 寄存器 + 从 guest RAM memfd 找 panic 文本，比截图/转圈可靠；macOS 恢复环境无串口，只能这样取证
- [x] 自动 TSC 多核修复（tscsync）+ 按 CPU 自动状态机（2026-12-26）：
  - 无 UI 询问、全自动闭环：`src/launcher/mac2go/tscfix.py` 在 `wizard._main` 开头 `prepare_boot()` 检测 CPU（vendor/family/model/stepping/**microcode**/model name，key 含微码）与 `available_clocksource` 是否缺 `tsc`；状态记在 `preferences.json` 的 `tsc.by_cpu[cpu_key]`（旧 CPU/旧微码条目保留并存，不覆盖删除）
  - 首次发现 TSC 问题（CPU key 无记录）：本次 `vmm.sizing()` 自动 1 vCPU；写 `stage=pending_sync/fail_count=0`，并自动把 ESP 的 tscsync 配置写为 `mode=sync`（清 `disabled`）；下次开机 systemd-boot 先运行 tscsync 对齐 TSC → Linux 保留 `tsc` → 状态 `sync_ok`，默认恢复多核
  - 同步失败：下次开机仍 HPET 记第一次失败（`fail_count=1`，保持 `pending_sync`，`force_retry=True` 清 hang guard 再写 `mode=sync`，多给一次单核开机重试）；**连续第二次仍失败**才记 `single_permanent`、写 `mode=off`+`disabled` 禁用 tscsync，`vmm.sizing()` 以后对当前 CPU key 永远 1 vCPU；BIOS/微码更新改变 `microcode` 会生成新 key → 自动重新尝试一次 sync（旧 key 永久单核条目保留）
  - QEMU 运行期 watchdog（`vmm._run_vm_once` 轮询调 `tscfix.watch_tick`）：仅 vCPU>1 时每 2 秒轻量采样 vCPU 线程占用、`screen-latest.png` md5、`disk.qcow2` 变化；启发式（全 vCPU 忙 + 画面/磁盘 120s 未变）**只写日志，绝不停止 VM**（安装器下载/校验可能合法满足）；启发式命中后才带 60s 冷却做**一次**只读 guest RAM memfd 扫描（`nice -n 19 ionice -c 3 grep -aob` 找 `classq_fq_codel.c`/`panic(cpu `，避免每 5 秒扫 16GB 拖死机器）；只有确认到 panic 文本才调用 `on_qemu_tsc_panic`：按同样连续两次失败逻辑更新状态，自动 `reims-ctl stop --force` → `reims-ctl set --cpus 1` → 重新启动本次 VM；读不到 panic 文本则不动手
  - 构建：`scripts/tscsync/tscsync.c`（Zanasin/tscsync v2.2.4，MIT，附 LICENSE）随 `scripts/` 进载荷；`target-setup.sh` 临时安装 `gcc binutils gnu-efi` 编译 `tscsyncx64.efi` 到 `/boot/EFI/systemd/drivers/tscsyncx64.efi`，初始化 `/boot/EFI/tscsync/options`=`mode=off` + `disabled`（首次检测到问题后自动启用），编译后移除临时编译包；rootfs 新增 `usr/local/libexec/tscsync-report`、`usr/local/bin/tscsync-status`、`etc/tscsync.conf`、`etc/systemd/system/tscsync-report.service`（清除 hang guard、报告写 `/run/tscsync-result.txt`），`target-setup.sh` 启用服务
  - 诊断：`tscsync-status` 查看 `current clocksource`/kernel TSC 日志/`RESULT: all APs in sync`；失败时看 `logs/tui.log` 的 `[tscfix] TSC 自动决策`、`logs/vm-start.log`、`/run/tscsync-result.txt`；换网卡（e1000）不根治：`fq_codel` 是 XNU 通用 ifclassq，跨 CPU 发包都可能触发
  - 已重新构建（`MAC2GO_BUILD_OK`，171s；日志确认生成的 `tscsyncx64.efi` 为 PE32+ EFI boot service driver，190891 字节，ESP 初始 `options=mode=off` + `disabled`）并增量刷入 U 盘（写入 4756.0MB，保留 `MAC2GO_SHARE`，DONE）；另修复 `mac2go-live-user` 同步启动 `user@1000.service` 导致启动卡在 fsck `MAC2GO: clean` 画面（改为 `--no-block`，`46427e0`，刷盘写入 4318MB）
  - **2026-12-27 用户确认“虚拟机卡死成功解决”**，但读 U 盘 `preferences.json` 发现 `tsc.problem=true / stage=pending_sync / fail_count=1 / attempts=2`：说明 tscsync sync 两次都未生效，目前实际靠 `vmm.sizing()` 自动 1 vCPU 保证不 panic，**多核恢复尚未真机验证成功**；已在 `tscsync-report` 增加把 `/run/tscsync-result.txt` 复制到 p3 `Mac2Go/logs/tscsync-result.txt`，下次开机根据它和 `tscsync-status` 诊断驱动是否被 systemd-boot 加载/是否 sync；另注意 fail_count 已=1，再失败一次会按设计转 `single_permanent`（若修好驱动需删除对应 `tsc.by_cpu` 条目或换微码 key 重试）
- [x] 避免 ext4 重复修复 + 跟随 macOS 关机/重启 + 关闭硬件 watchdog（2026-12-27）：
  - 根因：VM 运行期间 Linux 根 ext4 仍 rw，日志/截图不断写入，长按断电必然留下 dirty journal，下次开机 fsck 清 orphan inode 停在 `MAC2GO: clean` 画面
  - 解决：`vmm.vm_start_main` 在启动 QEMU 前 `sync` 并 `mount -o remount,ro /`，VM 停止/失败回到 tty1 时再 remount rw；VM 期间可写数据全部外移：`mac2go-data-mount` 把 `/var/lib/mac2go/logs` bind 到 p3 `Mac2Go/logs`（exFAT 无 journal，硬断电不 fsck；无共享分区则 tmpfs）；`journald` 改 `Storage=volatile`（`rootfs/etc/systemd/journald.conf.d/99-mac2go.conf`）；fstab 把 `/tmp`、`/var/lib/NetworkManager`、`/var/lib/systemd/timesync` 挂 tmpfs；`mac2go`/`mac2go-vm-run` 设 `PYTHONDONTWRITEBYTECODE=1`
  - 新增 `src/launcher/mac2go/qemupower.py`：后台连接 QEMU QMP 事件；`SHUTDOWN reason=guest-shutdown` → 等 QEMU 退出/VM 停止后执行 Linux `systemctl poweroff`；`SHUTDOWN reason=guest-reset` 或运行 >10s 后的 `RESET` → 先 `reims-ctl stop --force` 等 QEMU 断电，再执行 Linux `systemctl reboot`，根分区保持 ro 不污染 ext4；日志 `vm-start.log` 有 `[qemupower]`
  - 看门狗无法停止：新增 `rootfs/usr/lib/systemd/system-shutdown/mac2go-shutdown`（系统真正 reboot/poweroff 前向 `/dev/watchdog*` 写 `V` magic close + `sync`），修复 `watchdog0: watchdog did not stop!`
  - 已重新构建（`MAC2GO_BUILD_OK`）并增量刷盘（第一次 err=21，重跑 DONE 写入 4114MB，保留 `MAC2GO_SHARE`）
- [x] 缩短 TUI 关闭到 QEMU 窗口出现的黑屏空档（2026-12-27）：
  - 实测日志（p3 `Mac2Go/logs/vm-start.log`）：wrapper 08:47:26 → vm-start 08:47:45（19s）→ ocimage 08:48:11（26s），加上根只读 remount 前的全局 `sync`/启动流程，总共黑屏约 45s
  - 原因：① `mac2go-screen-watch` 启动时和每帧都调用全局 `sync`，把 p3/qcow2 脏数据整盘 flush，阻塞同一 U 盘上的 Python 启动/文件读取；② `ocimage` 每次启动都解析 128MB `opencore.img`（原 marker 只比版本+文件名）；③ TUI `spawn_vm` 后 0.6 秒就退出 foot，之后 QEMU 窗口出现前只有黑屏背景；④ `_remount_root` 的 `sync` 也是全局 flush
  - 修复：`screen-watch` 去掉所有 `sync` 并延后 5 秒开始截屏；`ocimage` marker 改为 `PATCH_VERSION:文件名:size:mtime_ns`，未变化直接跳过（reims-ctl 重建/合并改 mtime 才重打）；`_remount_root` 用 `sync -f /` 只同步根 ext4；新增 TUI 等待页 `wizard._wait_qemu_window()`：`ui.busy` 显示“正在等待 QEMU 窗口出现”，通过 `swaymsg -t get_tree` 检测到 QEMU 窗口后再退出 foot（最长 30 秒）
  - 另发现 `[rootfs] remount root ro rc=32 mount: /: mount point is busy`：根只读尚未成功（`home` 下发现 reims-vgpu `.cache` 写入、根仍有可写打开者）；`mac2go-data-mount` 新增把 `/var/lib/mac2go/home` bind 到 p3 `Mac2Go/home`（否则 tmpfs），`journald`/`/var/log/journal` 加 tmpfs，`_remount_root` 增加 `_root_writable_holders()` 日志（列出仍可写打开根分区文件的进程/路径），下次开机看 `vm-start.log` 定位并修到 remount rc=0
  - 已重新构建（`MAC2GO_BUILD_OK`，171s）并增量刷盘（写入 4517MB，DONE，保留 `MAC2GO_SHARE`）
- [x] 真机复测（2026-12-27 新镜像，qemupower 生效）+ 下一轮诊断/修复：
  - 用户确认：**Linux 已跟随 macOS 关机/重启**（`vm-start.log`：`[qemupower] 检测到 guest 请求 poweroff（SHUTDOWN reason=guest-shutdown）` → `systemctl poweroff rc=0`；第二次 `guest 请求 reboot（RESET event）` → stop force → `systemctl reboot`）
  - 黑屏空档定位：新镜像 `wrapper/vm-start/ocimage` 同一秒完成（08:47 旧镜像的启动开销已消除）；`reims-ctl start` 自身约 30 秒才真正拉起 QEMU（09:25:17 调 start，`qemu.log`：`started mac at 2026-12-27 09:25:49 +0800`），原 `_wait_qemu_window` 30s 在 09:25:47 超时，比 QEMU 早 2 秒；且 `_qemu_window_visible` 只匹配 qemu/reims 关键字。修复：等待上限 90s、提示文案注明 Reims vGPU 准备 20–40 秒、每 15s 日志记录 sway 窗口列表、窗口判定改为“除 foot/mac2go-tui 外任意普通 con 窗口”
  - 根只读仍失败：`[rootfs] remount root ro rc=32 mount: /: mount point is busy`。旧 `_root_writable_holders` 未按设备过滤，名单全是 foot/dbus/pipewire 的 memfd（tmpfs），没看到真凶。修复诊断：用 `st_dev == stat("/")` 精确匹配根设备上的 O_WRONLY/O_RDWR fd + 可写共享 mmap（解析 `/proc/*/maps` 的 dev），额外记录 `/proc/self/mountinfo` 中 `/`、`/boot`、`/var/lib/mac2go*` 挂载来源，remount 失败后记录 `fuser -vm /`
  - tscsync 仍显示 hpet：`preferences.json` 在 17:25 到 `single_permanent`（fail_count=2, attempts=3）；`tscsync-result.txt` 显示 `tscsync.efi did not run on this boot`，但**这是假象**——精简镜像里 systemd 263 二进制无 `efivarfs` 字符串（未自动挂载 efivarfs），`tscsync-report` 的 `[ -r /sys/firmware/efi/efivars/TscSyncResult-... ]` 读不到。已确认内置 systemd-boot 263 会自动加载 `EFI/systemd/drivers/*x64.efi`（QEMU+OVMF+vvfat 冒烟：驱动运行，ESP 出现 `pending`+`returned1`）；宿主机 CPUID 实测 family 0x19、`invariant_tsc=1`、`tsc_adjust=0`，不会被拒绝 sync
  - 修复：① `scripts/tscsync/tscsync.c` 驱动模式额外把报告写到 ESP `/EFI/tscsync/last-report.txt`（`report_li`/`report_write_esp`，`save_report` 调用）；② `tscsync-report` 先尝试 `mount -t efivarfs efivarfs /sys/firmware/efi/efivars`，仍读不到 efivar 时读 `last-report.txt`，并记录 `current/available_clocksource`、efivars TscSync*、uptime、last-report mtime、ESP 文件列表、`/proc/cmdline`、`dmesg` 的 TSC/clocksource 行；③ `tscfix.RETRY_REV=2`：旧 `single_permanent` 条目缺 `retry_rev` 时自动改 `pending_sync/fail_count=0` 并 `mode=sync` 重试一次（连续两次失败才再次永久单核）；④ `arch.conf` 内核参数加 `tsc=nowatchdog`（启动 warp 检查仍生效，避免 clocksource watchdog 事后丢弃已同步的 TSC）；⑤ 离线测试 `retry_upgraded → retry_sync → to_single_permanent → keep_single_permanent → sync_succeeded` 全通过
  - 待下次真机：读 `Mac2Go/logs/tscsync-result.txt`（看 RESULT / 内核 TSC 日志，判断是同步失败还是 watchdog）、`vm-start.log` 的 `[rootfs]` 行（看 fuser/占用者）
- [ ] 可选改进：macOS 恢复环境时间显示为 UTC（时区未设置），可在 OpenCore NVRAM/系统设置里设时区；线上安装器如仍不稳定，考虑支持大容量盘时的 `reims-ctl create --macos 26.6.2 --offline --network false` + `install-macos.sh` 离线流程
- [ ] 真机（Ryzen 7 H 255 + Radeon 780M）外接移动硬盘启动实测（交给用户）：建议 ≥32G，DD/raw 模式写入 `out/mac2go.img`，UEFI 引导 + 关闭 Secure Boot + 开启 SVM
- [ ] 直通（AMD 独显）分支在独显机器上验证
- 注意：当前 `out/mac2go.img` 是 10G 基础镜像，写到更大移动硬盘会自动获得 exFAT 共享分区给 macOS 磁盘/恢复镜像/普通文件；在 10G 测试盘内装完整 macOS 空间不够（约需 30–40G）
- [x] GitHub 仓库与发行版（2026-12-27）：仓库 https://github.com/chaochenhao2/Mac2Go（public，main 已推送）；Release `v2026.12.27` 上传 10G raw 镜像的 7z 分卷 `mac2go-2026-12-27.img.7z.001`（1.99GB）+ `.002`（475MB）。构建产物 GitHub Release 单文件上限 2GiB，故用 `7z a -t7z -v1900m` 分卷；`gh` 环境里 `GH_TOKEN`（ghu_）无 createRepository 权限，需 `unset GH_TOKEN` 用 keyring 的 gho_ 账号；全局 git 配置有 `url.https://gh-proxy.org/https://github.com/.insteadOf=https://github.com/`，推送时用临时 `GIT_CONFIG_GLOBAL=D:/_work/gitconfig_github`（仅含 gh credential helper）直连 github.com；`gh release create` 需显式 `-R chaochenhao2/Mac2Go`（否则 gh 因 remote 被代理改写报未知主机）
- [x] 本地宣传视频（2026-12-27；同日按用户反馈「一股廉价的AI感」重做）：`video/` 已加入 `.gitignore`（不入库）；`python video/make_promo.py --render` 用 Pillow + numpy 程序化生成 1080p30 / 45 秒宣传片 `video/mac2go-promo.mp4`（H.264 + 合成 AAC 背景音乐），`--preview` 导出关键帧；`video/poster.png`（t=2.8s）为封面
  - 美术方向：弃用蓝紫渐变/星空网格/发光大字/圆角卡片图标模板，改为近黑炭底 + 暖白 + 单一琥珀强调色的极简纪录片/编辑风；胶片颗粒（3 张轮播噪声）+ 暗角；细线分隔；硬切 + 位移动效
  - 字体：`C:/Windows/Fonts/NotoSerifSC-VF.ttf`（可变字体，加载后 `set_variation_by_axes([900])` 取最粗）做中文大标题；`CascadiaMono.ttf` 做工程标签（**不含中文**，中文必须用 `Noto Sans SC Medium (TrueType).otf` 或 Serif）；`Source Han Serif SC Heavy (TrueType).ttf` 实测会缺 `U`、全角标点等字形出现 tofu，别用
  - 画面主体用真实素材：`out/test/shot-05.png`（1280x800 真实 TUI 欢迎页，裁 `(0,0,1280,470)` 并压暗底色后缩到 1140x419 嵌入）；runtime 场景是 `tui.log/vm-start.log/net.log` 里脱敏后的真实日志行（已去除 WiFi SSID / IP）
  - 音频：低频 drone（55Hz/110Hz 轻微失谐 + 慢呼吸）+ 低频带通空气噪声 + 场景 sub hit + 稀疏 FM 玻璃铃声（A 小调，交替声道 + 回声）+ 与 problem 打字 / runtime 行出现同步的 click + 转场气声；tanh(×2.0) 软限幅、峰值 0.90（mean ≈ -20 dB / max ≈ -0.8 dB）
  - 码率经验：每帧轮播颗粒噪声在 CRF 18 下码率可达 25 Mbps（45s 约 138MB），ffmpeg 必须加 `-crf 21 -maxrate 7M -bufsize 14M`（当前 45s ≈ 26.5MB / 4.9 Mbps）；噪声强度已压到 `abs(n)*7, 上限 13`
  - 早期版本注意点（保留备查）：Consolas/`consolab.ttf` 不含中文，`⇄` 缺字形用 `→`
