"""监听 QEMU QMP 事件：检测 macOS 内的“关机/重新启动”，让 Linux 跟着真正关机/重启。

- macOS 关机：QMP `SHUTDOWN` reason=guest-shutdown → 等 QEMU 进程退出/VM 停止后
  由 vm-start 执行 `systemctl poweroff`。
- macOS 重新启动：QMP `SHUTDOWN` reason=guest-reset（或运行一段时间后的 `RESET`）
  → 立即停止 QEMU（避免它重新启动 guest），再由 vm-start 执行 `systemctl reboot`。
  这样 Linux 会在 guest 断电后、重新开机前真正重启。
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path


def _find_qemu_pid() -> int | None:
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return None
    for p in entries:
        if not p.name.isdigit():
            continue
        try:
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ")
        except OSError:
            continue
        if b"qemu-system-x86_64" in cmd or b"reims-vgpu/qemu" in cmd:
            return int(p.name)
    return None


def _find_qmp(paths, pid: int) -> str | None:
    try:
        args = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        args = []
    for i, a in enumerate(args):
        if a == b"-qmp" and i + 1 < len(args):
            spec = args[i + 1].decode("utf-8", errors="replace")
            if "unix:" in spec:
                path = spec.split("unix:", 1)[1].split(",", 1)[0]
                if Path(path).exists():
                    return path
    cands: list[Path] = []
    try:
        for d in Path("/run/user").glob("*/reims-ctl"):
            cands.extend(d.glob("*.qmp"))
    except OSError:
        pass
    try:
        cands.extend(paths.vm_dir.glob("*.qmp"))
    except Exception:
        pass
    if cands:
        try:
            return str(max(cands, key=lambda p: p.stat().st_mtime))
        except OSError:
            return str(cands[0])
    return None


class QemuPowerWatcher(threading.Thread):
    """后台线程：连接 QEMU QMP，记录 guest 关机/重启请求。"""

    def __init__(self, paths, log_fn):
        super().__init__(daemon=True)
        self.paths = paths
        self.log_fn = log_fn
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._action: str | None = None
        self._start_mono = time.monotonic()

    def stop(self) -> None:
        self._stop_event.set()

    def get_action(self) -> str | None:
        with self._lock:
            return self._action

    def _set_action(self, action: str, why: str) -> None:
        with self._lock:
            if self._action is not None:
                return
            self._action = action
        try:
            self.log_fn(f"[qemupower] 检测到 guest 请求 {action}（{why}）")
        except Exception:
            pass

    def _handle_obj(self, obj: dict) -> None:
        ev = obj.get("event")
        data = obj.get("data") or {}
        if ev == "SHUTDOWN":
            reason = str(data.get("reason") or "")
            if reason == "guest-shutdown":
                self._set_action("poweroff", f"SHUTDOWN reason={reason}")
            elif reason in ("guest-reset",):
                self._set_action("reboot", f"SHUTDOWN reason={reason}")
        elif ev == "RESET":
            # QEMU 启动初期也可能发 RESET，忽略最初 10 秒；之后视为 guest 请求重启
            if time.monotonic() - self._start_mono >= 10:
                self._set_action("reboot", "RESET event")

    def _run_session(self, qmp_path: str) -> None:
        buf = bytearray()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            sock.connect(qmp_path)
            sock.sendall(b'{"execute":"qmp_capabilities"}\r\n')

            def next_obj():
                while not self._stop_event.is_set():
                    nl = buf.find(b"\n")
                    if nl >= 0:
                        line = bytes(buf[:nl]).strip()
                        del buf[:nl + 1]
                        if not line:
                            continue
                        try:
                            return json.loads(line.decode("utf-8", errors="replace"))
                        except ValueError:
                            continue
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        return None
                    buf.extend(chunk)
                return None

            while not self._stop_event.is_set():
                obj = next_obj()
                if obj is None:
                    return
                if isinstance(obj, dict) and "event" in obj:
                    self._handle_obj(obj)

    def run(self) -> None:
        while not self._stop_event.is_set():
            pid = _find_qemu_pid()
            if pid is None:
                time.sleep(1.0)
                continue
            qmp = _find_qmp(self.paths, pid)
            if not qmp:
                time.sleep(1.0)
                continue
            try:
                self._run_session(qmp)
            except OSError:
                time.sleep(1.0)
            except Exception as exc:
                try:
                    self.log_fn(f"[qemupower] QMP 监听异常: {exc!r}")
                except Exception:
                    pass
                time.sleep(1.0)
