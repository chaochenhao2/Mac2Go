"""reims-ctl 的定位、环境变量封装与输出解析。"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
from typing import Callable

CANDIDATE_PATHS = [
    "/usr/local/bin/reims-ctl",
    "/usr/bin/reims-ctl",
    "/opt/reims-vgpu/bin/reims-ctl",
    "/usr/local/lib/reims-vgpu/bin/reims-ctl",
    "/usr/lib/reims-vgpu/reims-ctl",
]


def find_ctl() -> str | None:
    env = os.environ.get("MAC2GO_REIMS_CTL")
    if env and os.path.isfile(env) and os.access(env, os.X_OK):
        return env
    found = shutil.which("reims-ctl")
    if found:
        return found
    for p in CANDIDATE_PATHS:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    for pattern in ("/opt/reims*/**/reims-ctl", "/usr/local/reims*/**/reims-ctl"):
        hits = glob.glob(pattern, recursive=True)
        if hits:
            return hits[0]
    return None


def ensure_registry(paths) -> bool:
    """共享 exFAT 上已有 VM 目录（含 vm.toml）但 reims-ctl 注册表缺失时补写注册项。

    重刷系统镜像后根分区的旧注册表会丢，但 p3 上的 VM 文件都还在；这里只补一条
    name → dir（用 /./ 填充后的路径，避开 exFAT 的 Unix socket 限制），不重建任何文件。
    """
    vm_toml = paths.vm_dir / "vm.toml"
    if not vm_toml.is_file():
        return False
    registry = paths.xdg_config_dir / "reims-ctl" / "vms.toml"
    try:
        registry.parent.mkdir(parents=True, exist_ok=True)
        text = registry.read_text(encoding="utf-8") if registry.exists() else ""
        if re.search(r'^\s*name\s*=\s*"mac"\s*$', text, re.M):
            return False
        entry = f'[[vm]]\nname = "mac"\ndir = "{paths.vm_dir_ctl}"\n'
        if text and not text.endswith("\n"):
            text += "\n"
        registry.write_text(text + entry, encoding="utf-8")
        return True
    except OSError:
        return False


def base_env(paths) -> dict:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(paths.xdg_config_dir)
    env["XDG_DATA_HOME"] = str(paths.xdg_data_dir)
    env["XDG_CACHE_HOME"] = str(paths.cache_dir)
    env["HOME"] = str(paths.home_dir)
    env["REIMS_VGPU_WINDOW_BORDERLESS"] = "1"
    env.setdefault("LANG", "C.UTF-8")
    uid = os.getuid()
    if not env.get("XDG_RUNTIME_DIR"):
        env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"
    parts = env.get("PATH", "").split(os.pathsep)
    for extra in ("/usr/local/bin", "/usr/bin", "/bin"):
        if extra not in parts:
            parts.insert(0, extra)
    env["PATH"] = os.pathsep.join(parts)
    ctl = find_ctl()
    if ctl:
        ctl_dir = os.path.dirname(ctl)
        if ctl_dir not in parts:
            env["PATH"] = ctl_dir + os.pathsep + env["PATH"]
    return env


def run_ctl(args: list[str], paths, *, timeout: float | None = 60,
            on_line: Callable[[str], None] | None = None) -> tuple[int, str]:
    ctl = find_ctl()
    if not ctl:
        return 127, "找不到 reims-ctl（尚未安装 reims-vgpu）"
    cmd = [ctl] + args
    env = base_env(paths)
    if on_line is not None:
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", bufsize=1, env=env,
            )
        except OSError as exc:
            return 126, f"启动 reims-ctl 失败: {exc}"
        lines: list[str] = []
        timeout_hit = False
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                lines.append(line)
                try:
                    on_line(line)
                except Exception:
                    pass
                if timeout is not None and proc.poll() is None:
                    # 逐行读取时无法严格超时，交给上层在回调里处理
                    pass
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            timeout_hit = True
            proc.kill()
            rc = 124
            lines.append("命令超时")
        return rc, "\n".join(lines)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           errors="replace", env=env)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, "命令超时"
    except OSError as exc:
        return 126, f"启动 reims-ctl 失败: {exc}"


def gpus(paths) -> list[dict]:
    rc, out = run_ctl(["gpus"], paths, timeout=25)
    result: list[dict] = []
    if rc != 0:
        return result
    for line in out.splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        m = re.match(r"^\s*(\d+)\.\s+(.*?)\s*\[([0-9a-fA-F]+):([0-9a-fA-F]+)\]\s+(.*\S)\s*$", line)
        if not m:
            continue
        idx, name, vid, did, icd = m.groups()
        vendor = int(vid, 16)
        device = int(did, 16)
        is_cpu = vendor == 0x10005 or "llvmpipe" in name.lower() or "lavapipe" in name.lower()
        result.append({
            "index": int(idx),
            "name": name.strip(),
            "vendor": vendor,
            "device": device,
            "icd": icd.strip(),
            "is_cpu": is_cpu,
        })
    return result


def vm_list(paths) -> list[dict]:
    rc, out = run_ctl(["list", "--json"], paths, timeout=30)
    if rc == 0:
        try:
            data = json.loads(out)
            if isinstance(data, dict):
                data = data.get("vms", data.get("items", []))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)]
        except ValueError:
            pass
    # 退化到文本表格
    rc, out = run_ctl(["list"], paths, timeout=30)
    vms: list[dict] = []
    if rc == 0:
        for line in out.splitlines()[1:]:
            parts = line.split()
            if parts:
                vms.append({"name": parts[0], "state": parts[1] if len(parts) > 1 else ""})
    return vms


def vm_exists(paths, name: str) -> bool:
    for vm in vm_list(paths):
        if vm.get("name") == name or vm.get("Name") == name:
            return True
    return False


def run_script(cmd: list[str], paths, *, timeout: float | None = None,
               on_line: Callable[[str], None] | None = None) -> tuple[int, str]:
    """在 reims-ctl 的持久化环境变量下执行任意命令（非 reims-ctl）。"""
    env = base_env(paths)
    if on_line is not None:
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace", bufsize=1, env=env)
        except OSError as exc:
            return 126, str(exc)
        lines: list[str] = []
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            lines.append(line)
            try:
                on_line(line)
            except Exception:
                pass
        return proc.wait(), "\n".join(lines)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           errors="replace", env=env)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, "命令超时"
    except OSError as exc:
        return 126, str(exc)
