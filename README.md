# Mac2Go — 让任何电脑跑上 macOS

一个可随身携带的 Linux-To-Go 系统（刷进 U 盘到处插）：开机自动加载驱动、配置网络、检测 GPU，自动判断用 **GPU 直通（VFIO）** 还是 **Reims vGPU（Metal → Vulkan 转译）**，然后全屏启动带显卡加速的 macOS 虚拟机。

- 仓库：https://github.com/chaochenhao2/Mac2Go
- 发行版（预构建 10G raw 镜像，7z 分卷）：https://github.com/chaochenhao2/Mac2Go/releases/latest 。下载 `mac2go-*.img.7z.001` 和 `.002` 到同一目录，解压 `.001` 得 `mac2go.img`，再写入 U 盘/移动硬盘（或 Windows 用 `tools/flash_usb.py`）。

- 虚拟机里按 **`Ctrl + Win + Alt + Shift`** 随时切回 Linux 终端（tty2），再按一次切回 macOS。
- WiFi 配置、已保存网络、macOS 虚拟机磁盘都持久化在启动盘里，换电脑也能带着走。
- **移动硬盘布局**：10G 基础镜像 DD 写入 ≥32G 移动硬盘后，首次启动会自动在盘尾未分配空间创建 **exFAT 共享分区（卷标 LABEL=MAC2GOSHARE，exFAT 卷标最长 11 字符）** 并挂到 `/var/lib/mac2go/shared`：
  - macOS 虚拟磁盘、恢复镜像放在 `MAC2GO_SHARE/Mac2Go/` 里，和你的普通文件同分区
  - **WiFi 配置、状态与启动偏好**（`wifi.json` / `state.json` / `preferences.json`）放在共享分区 `Mac2Go/config/`，重刷系统镜像也不会丢；写盘工具增量更新时也不会碰这个分区
  - Windows / macOS 插上移动硬盘可直接读写该 exFAT 分区放文件
  - 小盘（如 10G 测试镜像）没有多余空间时自动退化到根 ext4，不影响启动
- **增量写盘**：`python tools/flash_usb.py --disk 1` 只在 U 盘上写与镜像不同的块（保留共享分区、WiFi 配置与其它分区），不再每次整盘重写，保护 U 盘。
- **启动偏好 `preferences.json`**：完整向导完成后写入（网络 / 模式 / 分辨率 / 自动启动开关）。下次开机检测到**有效偏好**就直接像 BIOS 一样自动进入（不再显示欢迎/向导页）：先扫描 WiFi 找到偏好 SSID 并自动连接，换电脑自动适配分辨率与 GPU 模式并更新偏好；偏好 WiFi 搜不到/连不上时，有网线自动切有线，否则询问 WiFi 或跳过；**安装阶段必须联网**（不能跳过）。没有有效偏好时才进入完整设置向导。
- **卡死取证**：虚拟机运行时 `grim` 每 5 秒截取一次屏幕到 `/var/lib/mac2go/logs/screen-latest.png`（保留上一张 `screen-prev.png`）；同时每 5 秒采样 QEMU 的主机侧网络连接与 CPU 占用写入 `logs/vm-net.log`，panic/卡死重启后可以从 U 盘读取最后画面和联网状态。
- **Reims vGPU 版本**：使用 2026-12-25 nightly（`481482c`），包含上游修复「其它 App 占满 Metal 编译线程导致 WindowServer/扫描输出卡死」（12 月 17 日版本早于该修复）。
- **TSC 自动修复多核（tscsync，无询问）**：部分 AMD 平台（如 Ryzen 7 H 255）CPU 间 TSC 有约 0.85 秒偏移，Linux 会禁用 TSC 时钟源，KVM 让多 vCPU guest TSC 漂移，导致 macOS 触发 XNU `fq_codel_dq` panic（画面定格、8 vCPU 自旋）。启动器会自动检测 CPU（含微码）与 TSC：
  - 有问题时**自动**本次用 1 vCPU 并把 tscsync 设为 `mode=sync`，下次开机 Linux 启动前对齐各核 TSC，成功后自动恢复多核；
  - 同步失败时第一次自动多给一次重试（清 hang guard 再试），**连续两次失败**才按该 CPU 永久 1 核并禁用 tscsync；早期版本误记的永久单核（缺少诊断报告版本）升级后会自动重试一次 sync；
  - 每个 CPU（含微码）的状态记在共享分区 `preferences.json` 的 `tsc.by_cpu`，旧 CPU 记录保留并存；BIOS/微码更新后 key 变化会自动重新尝试 sync；TSC 正常的 CPU 不处理、不询问，直接多核；
  - 内核命令行带 `tsc=nowatchdog`（启动时的 TSC warp 检查仍然生效；同步失败仍会回退 HPET；避免同步成功后又被 clocksource watchdog 事后禁用 TSC）；
  - 诊断：`tscsync-report.service` 会先挂载 efivarfs 读取 `TscSyncResult`，读不到时读驱动写到 ESP 的 `EFI/tscsync/last-report.txt`，并记录 `available_clocksource`、ESP 状态文件、uptime/mtime 与内核 TSC 日志到共享分区 `Mac2Go/logs/tscsync-result.txt`；也可手动运行 `tscsync-status`；
  - QEMU 运行期后台轻量采样，启发式只写日志，只有确认 guest RAM 出现 XNU panic 文本才自动切 1 核重启并记录。
- **保护根文件系统 / 跟随 macOS 关机重启 /  watchdog**：
  - 启动 macOS 前尝试把 Linux 根 ext4 重新挂为只读（运行期日志改放 p3 `Mac2Go/logs`、`home` 改挂 p3/tmpfs，journald 改 volatile，/tmp 等用 tmpfs）；真机目前 remount 仍报 `EBUSY mount point is busy`（根分区实际还是 rw），日志会记录根设备上的精确可写 fd / 共享可写 mmap 占用者、相关挂载表与 `fuser -vm /` 输出，用于继续定位后修复；
  - 后台监听 QEMU QMP：在 macOS 里选「关机」→ 等 QEMU 停止后 Linux 真正关机；选「重新启动」→ 等 QEMU 断电后 Linux 真正重启（真机已验证生效）；
  - 系统关机/重启前向 `/dev/watchdog*` 写 magic close，避免 `watchdog0: watchdog did not stop!` 警告。
- **启动衔接优化**：TUI 启动后会一直显示“正在启动 macOS…等待 QEMU 窗口出现”，直到 sway 窗口树里检测到 QEMU 窗口才退出终端（等待上限 90 秒，每 15 秒记录当前 sway 窗口列表）；同时去掉启动阶段全局 `sync`、缓存已校验的 OpenCore 补丁并跳过重复解析、TUI 关闭前先完成启动准备，缩短到 QEMU 窗口出现的时间。
- **宣传视频（本地生成，不纳入仓库）**：`python video/make_promo.py --render` 用 Pillow + numpy 程序化生成 1080p30 / 45 秒宣传片 `video/mac2go-promo.mp4`（`video/` 已 gitignore）；极简纪录片风格——炭黑底、暖白与单一琥珀强调色、Noto Serif SC 900 大标题、胶片颗粒与暗角，主体是真实 TUI 截图（`out/test/shot-05.png`）与脱敏后的真实运行日志，音频为低频 drone + 稀疏铃声 + 打字点击；`--preview` 可导出关键帧，`video/poster.png` 为封面。
- **联网校时与 DNS**：连上网络后自动 NTP 校时（失败用 HTTP `Date` 兜底）；启动 VM 前探测支持 Apple HTTPS(TYPE65) 记录的公共 DNS（如 223.5.5.5/119.29.29.29）并放到 `/etc/resolv.conf` 第一位，避免 QEMU slirp 只用运营商 DNS 导致 macOS 在线安装器卡死在「正在载入安装信息」（上游 issue #286）。
- 启动失败（例如在没有真实 GPU 的嵌套虚拟机里）会自动回退 `vmware-svga` 重试一次，仍失败则在退回终端时显示错误摘要并写入 `logs/last-error.txt`。
- OpenCore 默认带内核 `-v` 详细启动；`vm-start` 前会自动把 reims-ctl 的 `opencore.qcow2` 转为自备 raw 镜像并给 `config.plist` 追加 AMD_Vanilla 的 “Remove non-monotonic time panic” 内核补丁（AMD 宿主机 KVM 必需）。
- 全程不依赖 WSL。

> 说明：本项目只是把开源上游（[steelbrain/reims-vgpu](https://github.com/steelbrain/reims-vgpu)、Arch Linux 等）组装成一个开箱即用的随身系统。macOS 的 EULA 不允许在非 Apple 硬件上运行，本项目仅供技术研究与学习；macOS 安装介质由 Apple 官方服务器下载，本项目不分发任何 Apple 二进制。

## 启动流程

```
上电
 └─ systemd-boot / UEFI 启动 Linux（Arch 内核 7.3.x + 全量驱动/固件，按设备 modalias 由 udev 懒加载）
     ├─ mac2go-hotkeyd      （root）抢占所有物理键盘做全局热键：Ctrl+Win+Alt+Shift 切 VT
     ├─ mac2go-data.service 挂载持久分区（LABEL=MAC2GO_DATA）到 /var/lib/mac2go
     └─ tty1 自动登录 liveuser → sway（最小 Wayland 图形栈）
         └─ foot 全屏终端：`mac2go tui`
             1. 网络向导
                - 检测网卡；有线已插线 → 倒计时 10 秒自动用有线（DHCP），可按 W 改用无线
                - 否则进入无线流程：扫描附近 WiFi，列表置顶显示"已保存"网络
                - 选网 / 输密码 / 手动输入隐藏网络 → 连接 → 写入持久化 wifi.json（共享 exFAT 分区 `Mac2Go/config/wifi.json`，重刷系统保留）
             2. 硬件检测
                - 列出 GPU / IOMMU 状态
                - 有可直通的 AMD 独显 → 直通模式；否则 → Reims vGPU 模式
             3. 检测启动分区（/var/lib/mac2go）里有没有 macOS 虚拟磁盘
                - 有已装好的系统 / 已有现成 disk.qcow2 → 直接由 OpenCore 启动（不下载、不重建）
                - 只有待安装环境（已挂恢复镜像）→ 直接进入恢复界面继续安装
                - 什么都没有 → 首次流程：下载 Apple 恢复镜像（约 1 GB）→ 建 OpenCore + 虚拟磁盘 → 进恢复界面安装
                  （OpenCore / OcBinaryData / OVMF 约 23 MiB 已内置在系统里，首次直接解压/种子到缓存，不用从 GitHub 下载）
                - 上次首次安装中途被打断留下的空盘会自动清理后继续（已下载的恢复镜像复用）
                - 按本机 CPU/内存/分辨率自动设置 vCPU、内存、无边框全屏分辨率
             4. 启动
                - swaymsg 把 QEMU 窗口铺满全屏（无边框霸屏）
                - 虚拟机退出后自动退回 Linux 终端
                - 装完 macOS 后在终端执行 `mac2go eject` 弹出恢复镜像，下次启动就直接进已装好的 macOS
```

## 目录结构

```
src/launcher/         Python 启动器（curses TUI：网络向导 / 硬件检测 / 虚拟机编排）
src/hotkeyd/          全局热键守护进程（evdev + uinput，切 VT）
rootfs/               叠加到目标 Linux 根文件系统的文件（sway 配置、systemd 单元、脚本）
scripts/              构建脚本（在 Linux 构建机里运行）
tools/                宿主机侧辅助脚本（无 WSL：用 QEMU 驱动构建机）
docs/                 架构与构建说明
```

## 热键与终端

| 场景 | 操作 |
|---|---|
| macOS 全屏中切回 Linux 终端 | `Ctrl + Win + Alt + Shift`（tty1 → tty2） |
| 从 Linux 终端回到 macOS | 再按一次热键，或在 tty2 执行 `mac2go back` |
| 强制关闭虚拟机 | tty2 执行 `mac2go stop` |
| 查看虚拟机状态 | tty2 执行 `mac2go status` |

## 构建与测试

见 [docs/architecture.md](docs/architecture.md) 与 [AGENTS.md](AGENTS.md)。当前阶段：

1. [ ] 下载依赖：`reims-vgpu` Linux 预编译包（254 MB）+ Arch Linux 构建机 ISO
2. [ ] 在 QEMU（WHPX，无 WSL）里启动 Arch 构建机
3. [ ] 用 pacstrap 构建最小根文件系统（内核/全量固件与模块/mesa/Vulkan/sway/NetworkManager/音频）
4. [ ] 安装 reims-vgpu 二进制与 guest kexts，写入 `rootfs/` 叠加层
5. [ ] 生成可引导磁盘镜像（ESP + ext4 根分区，systemd-boot）
6. [ ] QEMU 冒烟测试：启动 → 向导 → 网络 → 硬件检测 → 启动虚拟机
7. [ ] 真机（Ryzen 7 H 255 + Radeon 780M）U 盘启动实测（由用户执行）

## 已知限制

- **磁盘空间**：本机 C 盘剩 ~11 GB、D 盘剩 ~17 GB。构建最小系统镜像够用；但安装完整 macOS 需要 30–40 GB，建议用 U 盘/移动硬盘作为目标盘。
- **直通分支**：只有存在可隔离的 AMD 独显（且宿主机有另一块显示 GPU）才会启用；本机只有 Radeon 780M 核显，走 Reims vGPU。直通分支代码已预留，但未在独显机器上实测。
- **Reims vGPU 仍是 Beta**：不同显卡/驱动下稳定性有差异，失败时可回退 `vmware-svga`（无 GPU 加速）排查。
