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

- `steelbrain/reims-vgpu`（Reims vGPU）：QEMU 虚拟 GPU `reims-graphics-pci`，Metal → Vulkan（metal2vulkan）。预编译发行包 `reims-vgpu-2026-12-17.85d71eb-linux-x86_64.tar.gz`（254 MB）内含 `reims-ctl`、`reims-restore`、`reims-util`、改过的 QEMU（内建 reims-vgpu 设备）、guest kexts 与 option ROM。Linux 版在 Debian 13 构建，需 glibc ≥ 2.41、Vulkan 驱动。系统内核要求 ≥ 6.13、KVM、`/dev/udmabuf`。
- Reims OS：CachyOS/Arch 系 live ISO（`archiso` 构建，sway + foot + NetworkManager + Calamares + reims-vgpu），可直接参考其包列表（`D:\_work\reims-cache\reimsos.pkgs.txt`）与 live 会话脚本（`D:\_work\reims-cache\profile\`）。
- `reims-ctl` 常用命令：`create NAME --macos tahoe [--dir DIR] --cpus N --memory 8G --resolution 1920x1080 --borderless true --gpu auto --audio true`；`set NAME --resolution WxH --borderless true ...`；`start NAME`（开窗口；Linux 上 QEMU 跑在 systemd 用户 scope `reims-ctl-NAME.scope`，需要用户级 systemd + sway 会话）；`command NAME -o launch.sh` 可导出实际 QEMU 命令；`gpus` 列出可用 GPU；`list --json`。
- 状态目录：`XDG_CONFIG_HOME`（`vms.toml`、`install.toml`）、`XDG_DATA_HOME`（`vms/NAME`、`qemu/`、`installers/`）、`XDG_CACHE_HOME`。
- 窗口：`REIMS_VGPU_WINDOW_BORDERLESS=1` / `--borderless`；`--resolution` 为桌面点数。Linux 上键盘被抓给 guest，`Ctrl+Alt+Super` 释放。因此全局热键必须在 evdev 层做（`src/hotkeyd/mac2go-hotkeyd.c`）。
- 本机硬件：AMD Ryzen 7 H 255（8C16T）+ Radeon 780M 核显，29.8 GB 内存；`D:\Program Files\qemu\qemu-system-x86_64.exe`（支持 `whpx`）；无独显 → 本机只能走 vGPU。Reims 官方在 Radeon 780M 上测过 macOS 26 Linux 版。

## 代码地图

- `src/launcher/mac2go/`：
  - `__main__.py` 子命令入口（`tui` / `vm-start` / `back` / `stop` / `status` / `logs` / `doctor`）
  - `paths.py` 持久目录与路径（`/var/lib/mac2go`，可用 `MAC2GO_DATA_DIR` 覆盖）
  - `store.py` `wifi.json` / `state.json` 原子读写（0600）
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
- [ ] 下载 `reims-vgpu-linux-x86_64.tar.gz`（`D:\_work\reims-cache\`）与 Arch ISO
- [ ] 编写启动器 / 热键 / rootfs / 构建脚本
- [ ] QEMU 冒烟测试（无 GPU 时用 llvmpipe 至少跑通启动与 TUI）
- [ ] 真机 U 盘测试（交给用户）
