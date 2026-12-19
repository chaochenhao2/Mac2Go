# tty2（Linux 终端）：打印可用命令提示（Linux 控制台字体没有中文，这里用 ASCII）
if [ "$(tty)" = "/dev/tty2" ] && [ -z "${MAC2GO_TTY2_SHOWN:-}" ]; then
    export MAC2GO_TTY2_SHOWN=1
    cat <<'EOF'

============================================================
 Mac2Go - Linux terminal (tty2)

   macOS runs fullscreen on tty1.
   Press Ctrl+Win+Alt+Shift again to switch back.

   mac2go back     return to the macOS screen (tty1)
   mac2go stop     force power off the macOS VM
   mac2go eject    eject recovery installer after macOS is installed
   mac2go status   show VM / network status
   mac2go logs     show startup logs
   mac2go doctor   self-check (reims-ctl / KVM / Vulkan / network)
   reims-ctl show mac   VM details (disk / installer / state)

   Persistent data: /var/lib/mac2go/  (WiFi config, VM disk)
============================================================
EOF
fi
