"""wifi.json / state.json 的持久化读写。

wifi.json 结构：
{
  "version": 1,
  "networks": [
    {"ssid": "...", "psk": "...", "hidden": false, "security": "wpa-psk", "iface": "wlan0", "last_used": 1766000000}
  ]
}
state.json 记录上次成功的选择（模式、分辨率、上次网络等）。
preferences.json 记录启动偏好：
{
  "version": 1,
  "auto_start": true,
  "net": {"kind": "wifi", "iface": "wlan0", "ssid": "..."},
  "mode": "vgpu",
  "resolution": "1920x1080",
  "gpu_pci": ""
}
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any


def _load_json(path: Path, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path: Path, data: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            # 共享 exFAT 分区不支持 chmod，忽略即可（文件内容照常持久化）
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


class Store:
    def __init__(self, wifi_path: Path, state_path: Path, preferences_path: Path | None = None) -> None:
        self.wifi_path = wifi_path
        self.state_path = state_path
        self.preferences_path = preferences_path or (state_path.parent / "preferences.json")

    # ---- wifi ----
    def wifi_map(self) -> dict[str, dict]:
        raw = _load_json(self.wifi_path, {"version": 1, "networks": []})
        result: dict[str, dict] = {}
        for entry in raw.get("networks", []):
            ssid = entry.get("ssid")
            if isinstance(ssid, str) and ssid:
                result[ssid] = entry
        return result

    def wifi_entries(self) -> list[dict]:
        entries = list(self.wifi_map().values())
        entries.sort(key=lambda e: float(e.get("last_used", 0) or 0), reverse=True)
        return entries

    def save_wifi(self, ssid: str, psk: str | None, *, hidden: bool = False,
                  security: str = "", iface: str = "") -> None:
        networks = self.wifi_map()
        old = networks.get(ssid, {})
        networks[ssid] = {
            "ssid": ssid,
            "psk": psk or "",
            "hidden": bool(hidden) or bool(old.get("hidden", False)),
            "security": security or old.get("security", ""),
            "iface": iface or old.get("iface", ""),
            "last_used": int(time.time()),
        }
        ordered = sorted(networks.values(), key=lambda e: float(e.get("last_used", 0) or 0), reverse=True)
        _save_json(self.wifi_path, {"version": 1, "networks": ordered})

    def forget_wifi(self, ssid: str) -> None:
        networks = self.wifi_map()
        if ssid in networks:
            del networks[ssid]
            _save_json(self.wifi_path, {"version": 1, "networks": list(networks.values())})

    # ---- state ----
    def state(self) -> dict:
        return _load_json(self.state_path, {})

    def update_state(self, **kwargs: Any) -> None:
        data = self.state()
        data.update(kwargs)
        _save_json(self.state_path, data)

    # ---- preferences ----
    def preferences(self) -> dict | None:
        """读取偏好文件；不存在或不是 JSON 对象时返回 None。"""
        data = _load_json(self.preferences_path, None)
        return data if isinstance(data, dict) else None

    def save_preferences(self, data: dict) -> None:
        out = dict(data)
        out["version"] = 1
        out["updated_at"] = int(time.time())
        _save_json(self.preferences_path, out)

    def clear_preferences(self) -> None:
        try:
            self.preferences_path.unlink()
        except OSError:
            pass
