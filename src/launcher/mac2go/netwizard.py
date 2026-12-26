"""网络向导：有线自动优先（倒计时），否则扫描 WiFi → 选择/输入密码 → 保存。

依赖 NetworkManager（nmcli）与 wpa_supplicant；Reims OS / 我们的根文件系统已内置。
已保存的 WiFi（SSID + 密码）同时写入持久分区 /var/lib/mac2go/wifi.json（0600）。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import tui
from .store import Store

WIRED_COUNTDOWN = 10  # 秒


@dataclass
class NetResult:
    kind: str = "none"          # wired / wifi / none
    iface: str = ""
    ssid: str = ""
    online: bool = False
    detail: str = ""


# ---------------------------------------------------------------- 基础设施

def run_cmd(args: list[str], timeout: float = 15, text_input: str | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(
            args, input=text_input, capture_output=True, text=True,
            timeout=timeout, errors="replace",
        )
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode, out.strip()
    except FileNotFoundError:
        return 127, f"未找到命令: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, "命令超时"
    except OSError as exc:
        return 126, f"执行失败: {exc}"


def nl() -> str:
    return shutil.which("nmcli") or "/usr/bin/nmcli"


def has_nmcli() -> bool:
    return Path(nl()).exists()


_SUDO: list[str] | None = None


def _net_log(msg: str) -> None:
    """网络向导关键诊断写入 /var/lib/mac2go/logs/net.log（同步写）。"""
    try:
        d = Path("/var/lib/mac2go/logs")
        d.mkdir(parents=True, exist_ok=True)
        line = f"{time.strftime('%F %T')} {msg}\n".encode("utf-8", errors="replace")
        fd = os.open(str(d / "net.log"),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_SYNC", 0), 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


def priv() -> list[str]:
    """返回以 root 运行命令所需的前缀（[] 表示当前就是 root）。"""
    global _SUDO
    if _SUDO is not None:
        return _SUDO
    if os.geteuid() == 0:
        _SUDO = []
    elif shutil.which("sudo"):
        rc, out = run_cmd(["sudo", "-n", "true"], timeout=8)
        _SUDO = ["sudo", "-n"] if rc == 0 else []
        _net_log(f"priv probe: euid={os.geteuid()} sudo_rc={rc} out={out[:120]!r} -> {_SUDO!r}")
    else:
        _SUDO = []
        _net_log(f"priv probe: euid={os.geteuid()} sudo not found in PATH={os.environ.get('PATH','')!r}")
    return _SUDO


def nm_run(args: list[str], timeout: float = 15) -> tuple[int, str]:
    """运行 nmcli：优先带 sudo；若返回 Insufficient privileges 再退回当前用户（配合 polkit 规则）。"""
    p = priv()
    rc, out = run_cmd(p + [nl()] + args, timeout=timeout)
    if rc != 0 and p and ("Insufficient privileges" in out or "not authorized" in out.lower()):
        _net_log(f"nm_run sudo 被拒，退回当前用户重试：nmcli {' '.join(args)[:160]} | {out[:160]!r}")
        rc2, out2 = run_cmd([nl()] + args, timeout=timeout)
        if rc2 == 0 or out2:
            return rc2, out2
    return rc, out


def terse_split(line: str) -> list[str]:
    """解析 nmcli -t 的转义冒号格式。"""
    fields, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            fields.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    fields.append("".join(cur))
    return fields


def _read_int(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8", errors="replace").strip())
    except (OSError, ValueError):
        return -1


def classify_interfaces() -> dict[str, list[dict]]:
    """枚举物理网卡。有线：/sys/class/net/<n>/device 存在且非无线；无线：有 wireless/phy80211。"""
    wired: list[dict] = []
    wireless: list[dict] = []
    root = Path("/sys/class/net")
    try:
        names = sorted(os.listdir(root))
    except OSError:
        names = []
    for name in names:
        if name == "lo":
            continue
        base = root / name
        if not (base / "device").exists():
            continue  # 虚拟接口（docker0、tun 等）
        if (base / "wireless").exists() or (base / "phy80211").exists():
            wireless.append({
                "name": name,
                "operstate": _read_text(base / "operstate"),
            })
        else:
            wired.append({
                "name": name,
                "carrier": _read_int(base / "carrier") == 1,
                "operstate": _read_text(base / "operstate"),
                "speed": _read_int(base / "speed"),
            })
    return {"wired": wired, "wireless": wireless}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def ipv4_of(iface: str) -> str:
    rc, out = run_cmd(["ip", "-4", "-o", "addr", "show", "dev", iface, "scope", "global"], timeout=5)
    if rc != 0:
        return ""
    for part in out.split():
        if "/" in part and part.split("/")[0].count(".") == 3:
            return part.split("/")[0]
    return ""


def wait_for_ip(iface: str, timeout: float = 20) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ip = ipv4_of(iface)
        if ip:
            return ip
        time.sleep(0.5)
    return ""


def is_online() -> bool:
    if shutil.which("ping"):
        for host in ("223.5.5.5", "1.1.1.1", "8.8.8.8"):
            # 用 root 执行，避免普通用户缺少 cap_net_raw 时 ping 报权限错误
            rc, _ = run_cmd(priv() + ["ping", "-c", "1", "-W", "2", host], timeout=5)
            if rc == 0:
                return True
    # ping 不可用/无权限时退回 TCP 探测
    import socket
    for host, port in (("223.5.5.5", 53), ("1.1.1.1", 443)):
        try:
            with socket.create_connection((host, port), timeout=2):
                return True
        except OSError:
            continue
    return False


def _dns_resolves() -> bool:
    for name in ("osrecovery.apple.com", "www.apple.com", "www.baidu.com"):
        rc, out = run_cmd(["getent", "hosts", name], timeout=6)
        if rc == 0 and out.strip():
            return True
    return False


def _dns_probe(server: str, name: str, qtype: int, timeout: float = 1.8) -> int:
    """向指定 DNS 服务器发一个 UDP 查询，返回应答的 Answer 条数（-1 表示失败/超时）。"""
    import random
    import socket
    import struct
    try:
        tid = random.randint(0, 65535)
        hdr = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
        qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.split(".")) + b"\x00"
        body = qname + struct.pack(">HH", qtype, 1)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(hdr + body, (server, 53))
            data, _ = s.recvfrom(4096)
        if len(data) < 12:
            return -1
        tid2, flags, _qd, an = struct.unpack(">HHHH", data[:8])
        if tid2 != tid or (flags & 0xF) != 0:
            return -1
        return an
    except OSError:
        return -1


def _write_resolv_conf(content: str) -> bool:
    safe = content.replace("'", "'\\''")
    rc, _out = run_cmd(priv() + ["sh", "-c", f"printf '%s' '{safe}' > /etc/resolv.conf"], timeout=5)
    return rc == 0


def ensure_host_dns() -> str:
    """为 QEMU slirp 选择可用 DNS 并写入 /etc/resolv.conf。

    libslirp 只会把 guest 的 DNS 请求转发给主机 resolv.conf 的第一个 IPv4 nameserver，
    不重试也不回退；部分运营商 DNS 对 Apple 的 HTTPS(TYPE65) 记录返回空应答，会让
    macOS 在线安装器卡死在「正在载入安装信息」。这里按顺序探测公共 DNS，优先选择
    能同时解析 A 与 HTTPS(TYPE65) 的服务器并置于第一位。
    """
    candidates = ["223.5.5.5", "119.29.29.29", "1.1.1.1"]
    try:
        cur = Path("/etc/resolv.conf").read_text(encoding="utf-8", errors="replace")
    except OSError:
        cur = ""
    for line in cur.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "nameserver" and "." in parts[1] and parts[1] not in candidates:
            candidates.append(parts[1])
    scored: list[tuple[str, int, int]] = []
    for srv in candidates:
        a = _dns_probe(srv, "swscan.apple.com", 1)
        https = _dns_probe(srv, "swscan.apple.com", 65)
        scored.append((srv, a, https))
        _net_log(f"DNS 探测 {srv}: swscan.apple.com A={a} HTTPS(65)={https}")
        if a > 0 and https > 0:
            break
    best = next((x for x in scored if x[1] > 0 and x[2] > 0), None)
    if best is None:
        best = next((x for x in scored if x[1] > 0), None)
    if best is None:
        _net_log("DNS 探测失败：没有可用的支持 Apple 记录的 DNS")
        return "DNS 仍不可用"
    chosen = best[0]
    lines = ["# Generated by Mac2Go (QEMU slirp 只用第一个 IPv4 nameserver)", f"nameserver {chosen}"]
    for srv in ("223.5.5.5", "119.29.29.29"):
        if srv != chosen:
            lines.append(f"nameserver {srv}")
    content = "\n".join(lines) + "\n"
    ok = _write_resolv_conf(content)
    _net_log(f"已写入 /etc/resolv.conf：首选 DNS {chosen}（A={best[1]} HTTPS={best[2]}）ok={ok}")
    if not ok:
        return "DNS 写入失败"
    extra = "（支持 Apple HTTPS 记录）" if best[2] > 0 else "（HTTPS 记录为空，可能影响在线安装）"
    return f"首选 DNS {chosen}{extra}"


_clock_synced = False


def _utc_now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def sync_clock(wait: float = 10) -> str:
    """联网后强制校时（systemd-timesyncd → HTTP Date 兜底），保证传给 macOS 的 RTC 时间正确。"""
    global _clock_synced
    before = _utc_now()
    p = priv()
    run_cmd(p + ["timedatectl", "set-ntp", "true"], timeout=8)
    run_cmd(p + ["systemctl", "restart", "systemd-timesyncd"], timeout=12)
    deadline = time.time() + wait
    while time.time() < deadline:
        rc, out = run_cmd(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], timeout=5)
        if rc == 0 and out.strip().lower() == "yes":
            _clock_synced = True
            after = _utc_now()
            _net_log(f"时钟同步成功（NTP）：UTC {before} -> {after}")
            return f"NTP 已同步（UTC {after}）"
        time.sleep(1)
    # HTTP Date 兜底（NTP 被网络阻断或服务不可用时）
    from email.utils import parsedate_to_datetime
    from datetime import timezone as _tz
    for url in ("https://www.baidu.com", "https://www.apple.com", "https://osrecovery.apple.com"):
        rc, out = run_cmd(["curl", "-sI", "--max-time", "8", url], timeout=12)
        if rc != 0 or not out:
            _net_log(f"HTTP 校时请求失败 {url}: rc={rc} {out[:100]!r}")
            continue
        for line in out.splitlines():
            if line.lower().startswith("date:"):
                raw = line.split(":", 1)[1].strip()
                try:
                    dt = parsedate_to_datetime(raw).astimezone(_tz.utc)
                    iso = dt.strftime("%Y-%m-%d %H:%M:%S")
                    rc2, out2 = run_cmd(p + ["date", "-u", "-s", iso], timeout=8)
                    _net_log(f"HTTP Date 校时 {url}: {raw!r} -> UTC {iso} rc={rc2} {out2[:80]!r}")
                    if rc2 == 0:
                        run_cmd(p + ["hwclock", "--systohc", "--utc"], timeout=8)
                        _clock_synced = True
                        after = _utc_now()
                        return f"已用 HTTP Date 校时（UTC {before} -> {after}）"
                except Exception as exc:
                    _net_log(f"解析 HTTP Date 失败: {exc!r}")
                break
    after = _utc_now()
    _net_log(f"时钟同步失败，保持 UTC {after}")
    return f"时钟未同步（UTC {after}）"


# ---------------------------------------------------------------- 有线

def connect_wired(iface: str, timeout: float = 30) -> tuple[bool, str]:
    nm_run(["device", "set", iface, "managed", "yes"], timeout=8)
    rc, out = nm_run(["--wait", str(int(timeout)), "device", "connect", iface], timeout=timeout + 15)
    ip = wait_for_ip(iface, timeout=15)
    if rc == 0 and ip:
        return True, f"已连接，IP 地址 {ip}"
    if ip:
        return True, f"已连接，IP 地址 {ip}"
    detail = out.splitlines()[-1] if out else "未知错误"
    return False, f"连接失败：{detail}"


# ---------------------------------------------------------------- 无线

def scan_wifi(iface: str, timeout: float = 25) -> tuple[list[dict], str]:
    """扫描附近 WiFi。返回 (网络列表, 错误信息)。"""
    if shutil.which("rfkill"):
        run_cmd(priv() + ["rfkill", "unblock", "wifi"], timeout=5)
    nm_run(["radio", "wifi", "on"], timeout=8)
    nm_run(["device", "set", iface, "managed", "yes"], timeout=8)
    rc, out = nm_run(["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                      "ifname", iface, "--rescan", "yes"], timeout=timeout)
    nets: dict[str, dict] = {}
    if out:
        for line in out.splitlines():
            fields = terse_split(line)
            if len(fields) < 4:
                continue
            in_use, ssid, sig_s, sec = fields[0], fields[1], fields[2], fields[3]
            ssid = ssid.strip("\x00")
            if not ssid:
                continue
            try:
                sig = int(sig_s)
            except ValueError:
                sig = 0
            old = nets.get(ssid)
            if old is None or sig > old["signal"]:
                nets[ssid] = {
                    "ssid": ssid,
                    "signal": sig,
                    "security": "" if sec in ("", "--") else sec,
                    "in_use": in_use.strip() == "*",
                }
    if not nets and rc != 0:
        detail = out.splitlines()[-1] if out else "扫描失败"
        return [], detail
    return sorted(nets.values(), key=lambda n: n["signal"], reverse=True), ""


def scan_wifi_retry(iface: str, attempts: int = 3, timeout: float = 22) -> tuple[list[dict], str]:
    """冷启动时 NetworkManager / 网卡可能还没就绪：多次扫描直到拿到结果。"""
    nets: list[dict] = []
    err = ""
    for i in range(max(1, attempts)):
        nets, err = scan_wifi(iface, timeout=timeout)
        if nets:
            if i:
                _net_log(f"scan_wifi_retry 第 {i + 1}/{attempts} 次成功，发现 {len(nets)} 个网络")
            return nets, ""
        _net_log(f"scan_wifi_retry 第 {i + 1}/{attempts} 次无结果 err={err!r}")
        if i + 1 < attempts:
            time.sleep(2)
    return nets, err


def nm_profiles() -> set[str]:
    """NetworkManager 里已保存的 WiFi 连接名（802-11-wireless）。"""
    rc, out = nm_run(["-t", "-f", "NAME,TYPE", "connection", "show"], timeout=10)
    saved: set[str] = set()
    if rc == 0:
        for line in out.splitlines():
            fields = terse_split(line)
            if len(fields) >= 2 and fields[1].startswith("802-11-wireless"):
                saved.add(fields[0])
    return saved


def connect_wifi(iface: str, ssid: str, psk: str | None, hidden: bool = False,
                 timeout: float = 45) -> tuple[bool, str]:
    # 同名旧配置可能存着旧密码，先删掉，确保用本次输入的密码
    if psk is not None:
        nm_run(["connection", "delete", "id", ssid], timeout=8)
    args = ["--wait", str(int(timeout)), "device", "wifi", "connect", ssid]
    if psk:
        args += ["password", psk]
    args += ["ifname", iface]
    if hidden:
        args += ["hidden", "yes"]
    rc, out = nm_run(args, timeout=timeout + 15)
    ip = wait_for_ip(iface, timeout=20)
    if rc == 0 and ip:
        return True, f"已连接，IP 地址 {ip}"
    if ip and rc == 0:
        return True, f"已连接，IP 地址 {ip}"
    detail = out.splitlines()[-1] if out else "未知错误"
    _net_log(f"connect_wifi 失败 ssid={ssid!r} iface={iface} rc={rc} priv={priv()!r} out={out[:400]!r}")
    if "Secrets were required" in out or "password" in out.lower() or "No network with SSID" in out:
        return False, "连接失败：密码错误或信号太弱"
    if "Insufficient privileges" in out:
        return False, "连接失败：权限不足（nmcli 被拒绝），请看 /var/lib/mac2go/logs/net.log"
    return False, f"连接失败：{detail}"


def signal_bars(sig: int) -> str:
    if sig >= 75:
        return "▂▄▆█"
    if sig >= 50:
        return "▂▄▆_"
    if sig >= 25:
        return "▂▄__"
    return "▂___"


# ---------------------------------------------------------------- UI

def _wired_countdown(ui: tui.UI, iface: str, has_wifi: bool) -> str:
    """有线已插线：倒计时结束自动选有线。返回 wired / wireless / skip。"""
    start = time.monotonic()
    total = WIRED_COUNTDOWN
    while True:
        elapsed = time.monotonic() - start
        left = max(0.0, total - elapsed)
        if left <= 0:
            return "wired"
        h, w = ui.size()
        y = ui._header("1/3 网络", "有线连接")
        bottom = ui._footer("Enter 立即使用有线   W 改用无线   S 跳过网络")
        row = y + 1
        bar_w = max(10, min(40, w - 16))
        filled = int(bar_w * (1 - left / total))
        bar = "█" * filled + "░" * (bar_w - filled)
        lines = [
            ("检测到网线已连接 ✔", tui.C_OK),
            (f"网卡：{iface}  链路已连通", 0),
            ("", 0),
            (f"{int(left + 0.999)} 秒后自动使用有线网络（DHCP）", tui.C_ACCENT),
            (f"  [{bar}]", tui.C_ACCENT),
            ("", 0),
            ("如果想改用 WiFi，按 W（" + ("可用" if has_wifi else "未检测到无线网卡") + "）", tui.C_DIM),
        ]
        for text, pair in lines:
            if row >= bottom:
                break
            ui.put(row, 3, tui.truncate(text, max(8, w - 6)), ui.color(pair))
            row += 1
        ui.refresh()
        key = ui.wait_key(100)
        if key is None:
            continue
        if key in ("\n", "\r", curses_key_enter()):
            return "wired"
        if key in ("w", "W"):
            return "wireless" if has_wifi else "wired"
        if key in ("s", "S", "\x1b"):
            return "skip"


def curses_key_enter() -> int:
    import curses
    return curses.KEY_ENTER


def _wired_flow(ui: tui.UI, iface: str, has_wifi: bool) -> tuple[str, Optional[NetResult]]:
    """处理有线连接。返回 ("done", NetResult) 或 ("wifi", None) 或 ("none", NetResult)。"""
    while True:
        ui.busy("1/3 网络", "有线连接", f"正在通过 {iface} 获取 IP 地址…")
        ok, msg = connect_wired(iface)
        online = ok and is_online()
        if ok:
            # 连上就直接继续，不再要求按 Enter
            return ("done", NetResult("wired", iface=iface, online=online, detail=msg))
        lines = ["有线连接失败", msg,
                 f"互联网连通性：{'正常 ✔' if online else '未检测到（可能需要认证或网线未通外网）'}"]
        hints = "Enter/R 重试" + ("   W 改用无线" if has_wifi else "") + "   S 跳过网络"
        key = ui.message("1/3 网络", "有线连接", lines, hints=hints, tone=tui.C_ERR)
        if key in ("\n", "\r", curses_key_enter()):
            continue
        if key in ("r", "R"):
            continue
        if key in ("w", "W") and has_wifi:
            return ("wifi", None)
        if key in ("s", "S", "\x1b"):
            return ("none", NetResult("none"))


def _wifi_flow(ui: tui.UI, store: Store, iface: str) -> tuple[str, Optional[NetResult]]:
    """无线流程。返回 ("done", NetResult) / ("wifi", None) 重试 / ("none", NetResult)。"""
    if not has_nmcli():
        key = ui.message("1/3 网络", "缺少 NetworkManager",
                         ["系统中找不到 nmcli，无法管理 WiFi。", "可以跳过网络继续，或重试。"],
                         hints="R 重试   S 跳过网络", tone=tui.C_ERR)
        if key in ("r", "R"):
            return ("wifi", None)
        return ("none", NetResult("none"))

    selected = 0
    error_note = ""
    while True:
        ui.busy("1/3 网络", "无线网络", f"正在扫描附近的 WiFi（{iface}）…")
        scanned, scan_err = scan_wifi(iface)
        saved_map = store.wifi_map()
        nm_saved = nm_profiles()
        saved_ssids = set(saved_map.keys()) | nm_saved
        by_ssid = {n["ssid"]: n for n in scanned}

        entries: list[dict] = []
        # 已保存的优先（按最近使用时间排序），即使不在扫描结果里也列出来
        for e in store.wifi_entries():
            ssid = e["ssid"]
            s = by_ssid.pop(ssid, None)
            entries.append({
                "ssid": ssid,
                "saved": True,
                "signal": s["signal"] if s else -1,
                "security": s["security"] if s else e.get("security", ""),
                "in_use": bool(s and s["in_use"]),
                "hidden": bool(e.get("hidden", False)),
                "psk_known": bool(e.get("psk")),
            })
        for ssid in sorted(nm_saved - set(x["ssid"] for x in entries)):
            s = by_ssid.pop(ssid, None)
            entries.append({
                "ssid": ssid,
                "saved": True,
                "signal": s["signal"] if s else -1,
                "security": (s["security"] if s else ""),
                "in_use": bool(s and s["in_use"]),
                "hidden": False,
                "psk_known": False,
            })
        # 其余附近网络
        for s in sorted(by_ssid.values(), key=lambda n: n["signal"], reverse=True):
            entries.append({
                "ssid": s["ssid"],
                "saved": False,
                "signal": s["signal"],
                "security": s["security"],
                "in_use": s["in_use"],
                "hidden": False,
                "psk_known": False,
            })

        items: list[dict] = []
        for e in entries:
            sig = "已保存" if e["saved"] else ""
            if e["signal"] >= 0:
                bars = signal_bars(e["signal"])
                label = f"{bars}  {e['ssid']}"
            else:
                label = f"▁▁▁▁  {e['ssid']}"
            sub_parts = []
            if e["in_use"]:
                sub_parts.append("● 已连接")
            if e["security"]:
                sub_parts.append("加密")
            else:
                sub_parts.append("开放")
            if e["saved"]:
                sub_parts.append("★已保存")
            if e["hidden"]:
                sub_parts.append("隐藏网络")
            if e["signal"] < 0:
                sub_parts.append("不在范围内")
            items.append({"label": label, "tag": "  ".join(sub_parts), "raw": e})
        items.append({"label": "⌨  手动输入隐藏网络（SSID）", "tag": "", "raw": None, "action": "manual"})

        context: list[tuple[str, int]] = []
        if error_note:
            context.append((error_note, tui.C_ERR))
        if scan_err:
            context.append((f"扫描提示：{scan_err}", tui.C_WARN))
        context.append((f"无线网卡：{iface}    附近发现 {len(scanned)} 个网络", tui.C_DIM))

        hints = "↑↓ 选择   Enter 连接   R 重新扫描   M 手动输入   S 跳过网络"
        action, val = ui.menu("1/3 网络", "选择无线网络", items, hints=hints,
                              selected=min(selected, len(items) - 1), context=context)
        if action == "key":
            key = val
            if key in ("r", "R"):
                error_note = ""
                continue
            if key in ("m", "M"):
                selected = len(items) - 1
                action, val = "select", len(items) - 1
            elif key in ("s", "S", "\x1b"):
                return ("none", NetResult("none"))
            else:
                continue
        selected = int(val)
        item = items[selected]
        if item.get("action") == "manual":
            res = _manual_wifi(ui, store, iface)
            if res is not None:
                return res
            continue
        entry = item["raw"]
        ssid = entry["ssid"]
        psk: str | None = None
        hidden = bool(entry.get("hidden"))
        if entry["saved"] and entry["psk_known"]:
            psk = saved_map[ssid].get("psk") or None
        elif entry["security"]:
            psk = _ask_password(ui, ssid)
            if psk is None:
                continue
        # 连接
        while True:
            ui.busy("1/3 网络", "连接 WiFi", f"正在连接 {ssid} …")
            ok, msg = connect_wifi(iface, ssid, psk, hidden=hidden)
            online = ok and is_online()
            if ok:
                # 连上就直接继续，不再要求按 Enter
                store.save_wifi(ssid, psk or "", hidden=hidden,
                                security=entry.get("security", ""), iface=iface)
                store.update_state(last_net="wifi", last_ssid=ssid, last_iface=iface)
                return ("done", NetResult("wifi", iface=iface, ssid=ssid, online=online, detail=msg))
            lines = [f"网络：{ssid}", msg,
                     f"互联网连通性：{'正常 ✔' if online else '未检测到（可能需要网页认证）'}"]
            key = ui.message("1/3 网络", "连接 WiFi 失败", lines,
                             hints="Enter 重试   P 重新输入密码   Esc 返回列表", tone=tui.C_ERR)
            if key in ("p", "P"):
                psk = _ask_password(ui, ssid)
                if psk is None:
                    break
                continue
            if key in ("r", "R", "\n", "\r", curses_key_enter()):
                if not ok:
                    # 失败后 Enter = 重试；若之前没输过密码（已保存网络），这次让用户重新输入
                    if psk is None and entry.get("security"):
                        psk = _ask_password(ui, ssid)
                        if psk is None:
                            break
                    continue
            if key == "\x1b":
                break
            break
        error_note = ""
        continue


def _ask_password(ui: tui.UI, ssid: str) -> str | None:
    while True:
        val = ui.input("1/3 网络", "输入 WiFi 密码", f"WiFi：{ssid}", masked=True,
                       note="请输入该网络的密码（WPA/WPA2/WPA3，一般至少 8 位）。",
                       hints="Enter 确认   Tab 显示/隐藏   Esc 取消")
        if val is None:
            return None
        if len(val) < 8:
            ui.message("1/3 网络", "密码太短",
                       [f"WPA 密码通常至少 8 位（你输入了 {len(val)} 位）。", "按任意键重新输入。"],
                       tone=tui.C_WARN)
            continue
        return val


def _manual_wifi(ui: tui.UI, store: Store, iface: str) -> Optional[tuple[str, NetResult]]:
    ssid = ui.input("1/3 网络", "手动输入隐藏网络", "SSID（区分大小写）",
                    note="用于不广播 SSID 的网络。", hints="Enter 确认   Esc 返回")
    if ssid is None:
        return None
    psk = _ask_password(ui, ssid)
    if psk is None:
        return None
    while True:
        ui.busy("1/3 网络", "连接 WiFi", f"正在连接隐藏网络 {ssid} …")
        ok, msg = connect_wifi(iface, ssid, psk, hidden=True)
        online = ok and is_online()
        if ok:
            store.save_wifi(ssid, psk, hidden=True, security="", iface=iface)
            store.update_state(last_net="wifi", last_ssid=ssid, last_iface=iface)
            return ("done", NetResult("wifi", iface=iface, ssid=ssid, online=online, detail=msg))
        lines = [f"网络：{ssid}（隐藏）", msg,
                 f"互联网连通性：{'正常 ✔' if online else '未检测到'}"]
        key = ui.message("1/3 网络", "连接 WiFi 失败", lines,
                         hints="Enter/R 重试   Esc 返回列表", tone=tui.C_ERR)
        if key in ("\x1b",):
            return None
        if key in ("r", "R", "\n", "\r", curses_key_enter()):
            continue
        return None


def wifi_picker(ui: tui.UI, store: Store, iface: str = "") -> NetResult:
    """直接打开 WiFi 选择列表（自动流程里已保存网络连不上、需要用户重新选时用）。"""
    if not iface:
        names = [w["name"] for w in classify_interfaces()["wireless"]]
        if not names:
            return NetResult("none")
        iface = names[0]
    while True:
        action, res = _wifi_flow(ui, store, iface)
        if res is not None:
            return res


def run(ui: tui.UI, store: Store, paths) -> NetResult:
    """网络向导总入口。"""
    while True:
        ifaces = classify_interfaces()
        wired_up = [w for w in ifaces["wired"] if w["carrier"]]
        wifi_names = [w["name"] for w in ifaces["wireless"]]

        if wired_up:
            iface = wired_up[0]["name"]
            choice = _wired_countdown(ui, iface, bool(wifi_names))
            if choice == "skip":
                return NetResult("none")
            if choice == "wireless" and wifi_names:
                action, res = _wifi_flow(ui, store, wifi_names[0])
                if res is not None:
                    return res
                continue
            action, res = _wired_flow(ui, iface, bool(wifi_names))
            if res is not None:
                return res
            if action == "wifi" and wifi_names:
                action2, res2 = _wifi_flow(ui, store, wifi_names[0])
                if res2 is not None:
                    return res2
            continue

        if wifi_names:
            action, res = _wifi_flow(ui, store, wifi_names[0])
            if res is not None:
                return res
            continue

        key = ui.message("1/3 网络", "未检测到可用网络",
                         ["没有发现已插线的有线网卡，也没有找到无线网卡。",
                          "可以重新检测，或跳过网络继续（首次准备 macOS 安装镜像时需要联网）。"],
                         hints="R 重新检测   S 跳过网络继续", tone=tui.C_WARN)
        if key in ("s", "S", "\x1b"):
            return NetResult("none")
