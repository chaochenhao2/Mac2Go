# tty1 自动登录 liveuser 后直接进入 sway（启动向导 / macOS 全屏画面）
if [ "$(id -un)" = "liveuser" ] && [ "$(tty)" = "/dev/tty1" ] && [ -z "${WAYLAND_DISPLAY:-}" ] && [ -z "${MAC2GO_SESSION_DONE:-}" ]; then
    exec /usr/local/bin/mac2go-session
fi
