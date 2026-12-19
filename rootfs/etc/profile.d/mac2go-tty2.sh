# tty2（Linux 终端）：打印可用命令提示
if [ "$(tty)" = "/dev/tty2" ] && [ -z "${MAC2GO_TTY2_SHOWN:-}" ]; then
    export MAC2GO_TTY2_SHOWN=1
    cat <<'EOF'

============================================================
 Mac2Go — Linux 终端 (tty2)

   macOS 在 tty1 全屏运行（按 Ctrl+Win+Alt+Shift 切过去）

   mac2go back     回到 macOS 画面 (tty1)
   mac2go stop     强制关闭 macOS 虚拟机
   mac2go eject    安装完 macOS 后弹出恢复镜像（下次直接启动已装好的系统）
   mac2go status   查看虚拟机 / 网络状态
   mac2go logs     查看启动日志
   mac2go doctor   自检（reims-ctl / KVM / Vulkan / 网络）
   reims-ctl show mac   查看虚拟机详情（disk / installer / 状态）

   配置文件 / WiFi 密码保存在：/var/lib/mac2go/
============================================================
EOF
fi
