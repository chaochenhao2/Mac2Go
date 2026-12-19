#!/usr/bin/env python3
"""在 Windows 的 QEMU 里冒烟测试构建出的 Mac2Go 镜像（UEFI + OVMF）。

- 通过 QMP 定时截屏（screendump -> PNG），保存到 out/test/
- 串口输出保存到 out/test/serial.log，便于排查启动问题

用法：python tools/run_test_vm.py [--seconds 90] [--mem 6144] [--smp 4] [--vga virtio]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
OUT_DIR = WORKSPACE / "out"
TEST_DIR = OUT_DIR / "test"
IMAGE = OUT_DIR / "mac2go.img"

QEMU = Path("D:/Program Files/qemu/qemu-system-x86_64.exe")
OVMF_CODE = Path("D:/_work/reims-cache/ovmf2/usr/share/edk2/x64/OVMF_CODE.4m.fd")
OVMF_VARS = Path("D:/_work/reims-cache/ovmf2/usr/share/edk2/x64/OVMF_VARS.4m.fd")

QMP_PORT = 5597
SERIAL_PORT = 5598


def ppm_to_png(ppm: bytes, png_path: Path) -> None:
    # 解析 P6 PPM
    idx = 0
    tokens: list[bytes] = []
    while len(tokens) < 4:
        while idx < len(ppm) and ppm[idx : idx + 1].isspace():
            idx += 1
        if ppm[idx : idx + 1] == b"#":
            while idx < len(ppm) and ppm[idx : idx + 1] != b"\n":
                idx += 1
            continue
        start = idx
        while idx < len(ppm) and not ppm[idx : idx + 1].isspace():
            idx += 1
        tokens.append(ppm[start:idx])
    assert tokens[0] == b"P6", "不是 P6 PPM"
    w, h, maxv = int(tokens[1]), int(tokens[2]), int(tokens[3])
    idx += 1  # 单个空白
    data = ppm[idx : idx + w * h * 3]
    raw = bytearray()
    stride = w * 3
    for y in range(h):
        raw.append(0)
        raw.extend(data[y * stride : (y + 1) * stride])

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 6))
    png += chunk(b"IEND", b"")
    png_path.write_bytes(png)


class Qmp:
    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.f = self.sock.makefile("rwb")
        self._read_greeting()

    def _read_greeting(self) -> None:
        line = self.f.readline()
        if b"QMP" not in line:
            raise RuntimeError(f"QMP greeting 异常: {line!r}")

    def cmd(self, exec_name: str, arguments: dict | None = None) -> dict:
        req = {"execute": exec_name}
        if arguments:
            req["arguments"] = arguments
        self.f.write((json.dumps(req) + "\n").encode())
        self.f.flush()
        while True:
            line = self.f.readline()
            if not line:
                raise RuntimeError("QMP 连接断开")
            obj = json.loads(line)
            if "return" in obj or "error" in obj:
                return obj

    def screendump(self, path: Path) -> bool:
        try:
            r = self.cmd("screendump", {"filename": str(path).replace("\\", "/")})
            return "return" in r
        except Exception as exc:
            print(f"[qmp] screendump 失败: {exc}")
            return False

    def send_keys(self, keys: list[str], hold_ms: int = 50) -> None:
        """发送按键序列，例如 ["ret"] 或 ["a", "b", "ret"]。"""
        for k in keys:
            self.cmd("send-key", {"keys": [{"type": "qcode", "data": k}], "hold-time": hold_ms})
            time.sleep(0.08)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=75)
    ap.add_argument("--mem", default="6144")
    ap.add_argument("--smp", default="4")
    ap.add_argument("--vga", default="virtio", choices=["virtio", "std", "qxl", "none"])
    ap.add_argument("--shot-interval", type=float, default=8)
    ap.add_argument("--keys", default="", help="启动后自动发送的按键，逗号分隔，如 ret,down,ret")
    ap.add_argument("--keys-at", type=float, default=20, help="第几秒开始发送按键")
    ap.add_argument("--script", default="", help="定时按键脚本，如 42:ret,58:ret,68:ret（秒:qcode）")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--image", default=str(IMAGE), help="要启动的 raw/qcow2 镜像路径（默认 out/mac2go.img）")
    args = ap.parse_args()

    image_path = Path(args.image)
    if not image_path.exists():
        raise SystemExit(f"镜像不存在: {image_path}")
    TEST_DIR.mkdir(parents=True, exist_ok=True)
    vars_copy = TEST_DIR / "OVMF_VARS.fd"
    shutil.copyfile(OVMF_VARS, vars_copy)
    serial_log = TEST_DIR / "serial.log"
    serial_log.write_bytes(b"")

    cmd = [
        str(QEMU), "-accel", "whpx",
        "-machine", "q35",
        "-m", args.mem, "-smp", args.smp,
        "-drive", f"if=pflash,format=raw,readonly=on,file={OVMF_CODE}",
        "-drive", f"if=pflash,format=raw,file={vars_copy}",
        "-drive", f"file={image_path},format={'qcow2' if str(image_path).lower().endswith('.qcow2') else 'raw'},if=virtio,cache=unsafe",
        "-nic", "user,model=e1000e",
        "-qmp", f"tcp:127.0.0.1:{QMP_PORT},server=on,wait=off",
        "-serial", f"tcp:127.0.0.1:{SERIAL_PORT},server=on,wait=off",
        "-display", "none",
        "-no-reboot",
    ]
    if args.vga == "virtio":
        cmd += ["-vga", "virtio"]
    elif args.vga == "std":
        cmd += ["-vga", "std"]
    elif args.vga == "qxl":
        cmd += ["-vga", "qxl"]
    elif args.vga == "none":
        cmd += ["-vga", "none"]
    print("[test] 启动 QEMU：", " ".join(cmd))
    proc = subprocess.Popen(cmd)
    stop = threading.Event()

    def serial_reader() -> None:
        deadline = time.time() + 15
        sock = None
        while time.time() < deadline:
            try:
                sock = socket.create_connection(("127.0.0.1", SERIAL_PORT), timeout=2)
                break
            except OSError:
                time.sleep(0.2)
        if not sock:
            print("[test] 连不上串口")
            return
        sock.settimeout(0.2)
        with open(serial_log, "ab") as f:
            while not stop.is_set():
                try:
                    data = sock.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                f.write(data)
                f.flush()
                sys.stdout.write(data.decode("utf-8", errors="replace"))
                sys.stdout.flush()

    t = threading.Thread(target=serial_reader, daemon=True)
    t.start()

    try:
        time.sleep(3)
        qmp = None
        for _ in range(30):
            try:
                qmp = Qmp(QMP_PORT)
                qmp.cmd("qmp_capabilities")
                break
            except Exception:
                time.sleep(0.3)
        if not qmp:
            print("[test] 连不上 QMP")
            return 1
        start = time.time()
        shot = 0
        keys_sent = False
        keys = [k.strip() for k in args.keys.split(",") if k.strip()]
        scripted: list[tuple[float, str]] = []
        for item in args.script.split(","):
            if ":" in item:
                t_s, k = item.split(":", 1)
                scripted.append((float(t_s), k.strip()))
        scripted.sort()
        script_idx = 0
        while time.time() - start < args.seconds:
            elapsed = time.time() - start
            time.sleep(min(args.shot_interval, max(0.2, args.seconds - elapsed)))
            elapsed = time.time() - start
            ppm = TEST_DIR / f"shot-{shot:02d}.ppm"
            png = TEST_DIR / f"shot-{shot:02d}.png"
            if qmp.screendump(ppm) and ppm.exists():
                try:
                    ppm_to_png(ppm.read_bytes(), png)
                    ppm.unlink()
                    print(f"\n[test] {elapsed:5.1f}s 截图 -> {png}")
                except Exception as exc:
                    print(f"\n[test] 截图转换失败: {exc}")
            shot += 1
            if keys and not keys_sent and elapsed >= args.keys_at:
                print(f"\n[test] 发送按键: {keys}")
                qmp.send_keys(keys)
                keys_sent = True
            while script_idx < len(scripted) and elapsed >= scripted[script_idx][0]:
                _, k = scripted[script_idx]
                print(f"\n[test] {elapsed:5.1f}s 发送按键: {k}")

                def type_text(s: str) -> None:
                    # 逐字符输入文本（小写字母/数字/空格/常见符号）
                    qmap = {" ": "spc", ".": "dot", "/": "slash", "-": "minus", "_": "shift+minus",
                            "=": "equal", ":": "shift+semicolon", ";": "semicolon", ",": "comma",
                            "'": "apostrophe", "$": "shift+4", "(": "shift+9", ")": "shift+0",
                            "|": "shift+backslash"}
                    for ch in s:
                        code = qmap.get(ch, ch)
                        if len(ch) == 1 and ch.isupper():
                            code = "shift+" + ch.lower()
                        if "+" in code:
                            qmp.cmd("send-key", {"keys": [{"type": "qcode", "data": p} for p in code.split("+")],
                                                 "hold-time": 40})
                        else:
                            qmp.cmd("send-key", {"keys": [{"type": "qcode", "data": code}], "hold-time": 30})
                        time.sleep(0.05)

                if k.startswith("text="):
                    type_text(k[5:])
                elif k.startswith("cmd="):
                    type_text(k[4:])
                    time.sleep(0.25)
                    qmp.send_keys(["ret"])
                elif "+" in k:
                    # 组合键：如 ctrl+alt+shift+meta_l，同时按下
                    qmp.cmd("send-key", {"keys": [{"type": "qcode", "data": p} for p in k.split("+")],
                                         "hold-time": 120})
                else:
                    qmp.send_keys([k])
                script_idx += 1
        if proc.poll() is None:
            print("\n[test] 测试时间到，关闭 QEMU")
        else:
            print(f"\n[test] QEMU 已自行退出，返回码 {proc.returncode}")
    finally:
        stop.set()
        if not args.keep:
            try:
                proc.terminate()
                proc.wait(timeout=8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
