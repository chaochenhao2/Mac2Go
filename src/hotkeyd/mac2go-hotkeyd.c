// mac2go-hotkeyd —— 全局热键守护进程（root）
//
// 为什么要在 evdev 层做：Reims vGPU 的 QEMU 窗口（Wayland）被点击后会抓走整个键盘，
// sway 的快捷键收不到。因此这里在核心输入层 grab 所有物理键盘，经 uinput 虚拟键盘
// 原样转发，同时监听 Control + Super(Win) + Alt + Shift 四个修饰键同时按下：
//   按下瞬间在 tty1（sway / macOS 全屏）与 tty2（Linux 终端）之间切换。
//
// 构建：gcc -O2 -Wall -Wextra -o mac2go-hotkeyd mac2go-hotkeyd.c
// 用法：mac2go-hotkeyd [--tty-a 1] [--tty-b 2]
//
// 说明：只 grab 键盘类设备（含 KEY_A..KEY_Z，且不带绝对坐标），鼠标/触控板不碰。
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <linux/uinput.h>
#include <linux/vt.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>

#define MAX_DEVS 64
#define VIRT_NAME "mac2go-hotkeyd virtual keyboard"

typedef struct {
    int fd;
    char path[64];
} Dev;

static Dev devs[MAX_DEVS];
static int ndevs = 0;
static int uinput_fd = -1;
static int tty_a = 1;
static int tty_b = 2;
static volatile sig_atomic_t running = 1;

static bool ctrl_l, ctrl_r, meta_l, meta_r, alt_l, alt_r, shift_l, shift_r;
static bool chord_active = false;

static void on_signal(int sig) {
    (void)sig;
    running = 0;
}

static void logmsg(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fprintf(stderr, "mac2go-hotkeyd: ");
    vfprintf(stderr, fmt, ap);
    fprintf(stderr, "\n");
    fflush(stderr);
    va_end(ap);
}

static bool test_bit(int bit, const unsigned long *bits) {
    return (bits[bit / (8 * sizeof(unsigned long))] >> (bit % (8 * sizeof(unsigned long)))) & 1UL;
}

static int active_vt(void) {
    FILE *f = fopen("/sys/class/tty/tty0/active", "r");
    if (!f) return -1;
    char buf[32] = {0};
    if (!fgets(buf, sizeof buf, f)) {
        fclose(f);
        return -1;
    }
    fclose(f);
    if (strncmp(buf, "tty", 3) != 0) return -1;
    return atoi(buf + 3);
}

static void toggle_vt(void) {
    int cur = active_vt();
    int target = (cur == tty_a) ? tty_b : tty_a;
    logmsg("hotkey: active tty=%d -> switch to tty=%d", cur, target);
    int fd = open("/dev/tty0", O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        logmsg("open /dev/tty0 failed: %s", strerror(errno));
        return;
    }
    if (ioctl(fd, VT_ACTIVATE, target) != 0)
        logmsg("VT_ACTIVATE(%d) failed: %s", target, strerror(errno));
    if (ioctl(fd, VT_WAITACTIVE, target) != 0)
        logmsg("VT_WAITACTIVE(%d) failed: %s", target, strerror(errno));
    close(fd);
}

static bool is_modifier(int code) {
    switch (code) {
    case KEY_LEFTCTRL: case KEY_RIGHTCTRL:
    case KEY_LEFTMETA: case KEY_RIGHTMETA:
    case KEY_LEFTALT: case KEY_RIGHTALT:
    case KEY_LEFTSHIFT: case KEY_RIGHTSHIFT:
        return true;
    default:
        return false;
    }
}

static void update_modifier(int code, int value) {
    bool down = value != 0; /* 1 按下 / 2 自动重复 都算按下 */
    switch (code) {
    case KEY_LEFTCTRL: ctrl_l = down; break;
    case KEY_RIGHTCTRL: ctrl_r = down; break;
    case KEY_LEFTMETA: meta_l = down; break;
    case KEY_RIGHTMETA: meta_r = down; break;
    case KEY_LEFTALT: alt_l = down; break;
    case KEY_RIGHTALT: alt_r = down; break;
    case KEY_LEFTSHIFT: shift_l = down; break;
    case KEY_RIGHTSHIFT: shift_r = down; break;
    default: break;
    }
    bool all = (ctrl_l || ctrl_r) && (meta_l || meta_r) && (alt_l || alt_r) && (shift_l || shift_r);
    if (all && !chord_active) {
        chord_active = true;
        toggle_vt();
    } else if (!all) {
        chord_active = false;
    }
}

static void reset_modifiers(void) {
    ctrl_l = ctrl_r = meta_l = meta_r = alt_l = alt_r = shift_l = shift_r = false;
    chord_active = false;
}

static int create_uinput(void) {
    int fd = open("/dev/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) fd = open("/dev/input/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        logmsg("open /dev/uinput failed: %s", strerror(errno));
        return -1;
    }
    ioctl(fd, UI_SET_EVBIT, EV_KEY);
    ioctl(fd, UI_SET_EVBIT, EV_SYN);
    ioctl(fd, UI_SET_EVBIT, EV_MSC);
    for (int k = 1; k < KEY_MAX; k++) ioctl(fd, UI_SET_KEYBIT, k);
    ioctl(fd, UI_SET_EVBIT, EV_LED);
    ioctl(fd, UI_SET_LEDBIT, LED_NUML);
    ioctl(fd, UI_SET_LEDBIT, LED_CAPSL);
    ioctl(fd, UI_SET_LEDBIT, LED_SCROLLL);

    struct uinput_setup usetup;
    memset(&usetup, 0, sizeof usetup);
    usetup.id.bustype = BUS_USB;
    usetup.id.vendor = 0x1209;
    usetup.id.product = 0x0001;
    usetup.id.version = 1;
    snprintf(usetup.name, sizeof usetup.name, "%s", VIRT_NAME);
    if (ioctl(fd, UI_DEV_SETUP, &usetup) != 0)
        logmsg("UI_DEV_SETUP failed: %s", strerror(errno));
    if (ioctl(fd, UI_DEV_CREATE) != 0) {
        logmsg("UI_DEV_CREATE failed: %s", strerror(errno));
        close(fd);
        return -1;
    }
    usleep(200000);
    logmsg("uinput virtual keyboard created");
    return fd;
}

static bool is_keyboard_fd(int fd, const char *path) {
    unsigned long evbits[(EV_MAX + 8 * sizeof(unsigned long)) / (8 * sizeof(unsigned long))];
    memset(evbits, 0, sizeof evbits);
    if (ioctl(fd, EVIOCGBIT(0, sizeof evbits), evbits) < 0) return false;
    if (!test_bit(EV_KEY, evbits)) return false;

    unsigned long keybits[(KEY_MAX + 8 * sizeof(unsigned long)) / (8 * sizeof(unsigned long))];
    memset(keybits, 0, sizeof keybits);
    if (ioctl(fd, EVIOCGBIT(EV_KEY, sizeof keybits), keybits) < 0) return false;
    if (!test_bit(KEY_A, keybits) || !test_bit(KEY_Z, keybits) ||
        !test_bit(KEY_ENTER, keybits) || !test_bit(KEY_SPACE, keybits))
        return false;

    /* 排除触摸屏 / 带绝对坐标的设备 */
    unsigned long absbits[(ABS_MAX + 8 * sizeof(unsigned long)) / (8 * sizeof(unsigned long))];
    memset(absbits, 0, sizeof absbits);
    if (ioctl(fd, EVIOCGBIT(EV_ABS, sizeof absbits), absbits) > 0 &&
        test_bit(ABS_X, absbits))
        return false;

    char name[256] = {0};
    if (ioctl(fd, EVIOCGNAME(sizeof name), name) >= 0) {
        if (strcmp(name, VIRT_NAME) == 0) return false;
    }
    (void)path;
    return true;
}

static bool already_open(const char *path) {
    for (int i = 0; i < ndevs; i++)
        if (strcmp(devs[i].path, path) == 0) return true;
    return false;
}

static void scan_devices(void) {
    for (int i = ndevs - 1; i >= 0; i--) {
        if (devs[i].fd < 0) {
            devs[i] = devs[ndevs - 1];
            ndevs--;
        }
    }
    DIR *d = opendir("/dev/input");
    if (!d) return;
    struct dirent *de;
    while ((de = readdir(d)) != NULL) {
        if (strncmp(de->d_name, "event", 5) != 0) continue;
        char path[64];
        snprintf(path, sizeof path, "/dev/input/%s", de->d_name);
        if (already_open(path)) continue;
        if (ndevs >= MAX_DEVS) break;
        int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) continue;
        if (!is_keyboard_fd(fd, path)) {
            close(fd);
            continue;
        }
        if (ioctl(fd, EVIOCGRAB, 1) != 0) {
            logmsg("EVIOCGRAB %s failed: %s", path, strerror(errno));
            close(fd);
            continue;
        }
        char name[256] = {0};
        ioctl(fd, EVIOCGNAME(sizeof name), name);
        devs[ndevs].fd = fd;
        snprintf(devs[ndevs].path, sizeof devs[ndevs].path, "%s", path);
        ndevs++;
        logmsg("grabbed keyboard %s (%s)", path, name[0] ? name : "?");
    }
    closedir(d);
}

static void forward_events(const struct input_event *ev, ssize_t n) {
    if (uinput_fd < 0) return;
    for (ssize_t i = 0; i < n; i++) {
        if (ev[i].type == EV_KEY && is_modifier(ev[i].code))
            update_modifier(ev[i].code, ev[i].value);
    }
    /* 只转发 EV_KEY / EV_SYN / EV_MSC，避免物理键盘的 LED 状态干扰 */
    struct input_event out[64];
    int k = 0;
    for (ssize_t i = 0; i < n; i++) {
        if (ev[i].type == EV_KEY || ev[i].type == EV_SYN || ev[i].type == EV_MSC) {
            out[k++] = ev[i];
            if (k == 64) {
                (void)!write(uinput_fd, out, (size_t)k * sizeof out[0]);
                k = 0;
            }
        }
    }
    if (k > 0) (void)!write(uinput_fd, out, (size_t)k * sizeof out[0]);
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--tty-a") == 0 && i + 1 < argc) tty_a = atoi(argv[++i]);
        else if (strcmp(argv[i], "--tty-b") == 0 && i + 1 < argc) tty_b = atoi(argv[++i]);
        else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            fprintf(stderr, "usage: %s [--tty-a N] [--tty-b N]\n", argv[0]);
            return 0;
        }
    }
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal;
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    uinput_fd = create_uinput();
    if (uinput_fd < 0) return 1;

    scan_devices();
    logmsg("started: tty %d <-> tty %d, grabbed %d keyboard(s)", tty_a, tty_b, ndevs);

    while (running) {
        struct pollfd pfds[MAX_DEVS];
        for (int i = 0; i < ndevs; i++) {
            pfds[i].fd = devs[i].fd;
            pfds[i].events = POLLIN;
            pfds[i].revents = 0;
        }
        int pr = poll(pfds, (nfds_t)ndevs, 1000);
        if (pr < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (pr == 0) {
            scan_devices();
            continue;
        }
        for (int i = 0; i < ndevs; i++) {
            if (!(pfds[i].revents & (POLLIN | POLLERR | POLLHUP))) continue;
            struct input_event ev[64];
            ssize_t n = read(devs[i].fd, ev, sizeof ev);
            if (n < 0) {
                if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) continue;
                logmsg("lost %s: %s", devs[i].path, strerror(errno));
                close(devs[i].fd);
                devs[i].fd = -1;
                reset_modifiers();
                continue;
            }
            if (n == 0) continue;
            forward_events(ev, n / (ssize_t)sizeof ev[0]);
        }
    }

    for (int i = 0; i < ndevs; i++)
        if (devs[i].fd >= 0) close(devs[i].fd);
    if (uinput_fd >= 0) {
        ioctl(uinput_fd, UI_DEV_DESTROY);
        close(uinput_fd);
    }
    logmsg("stopped");
    return 0;
}
