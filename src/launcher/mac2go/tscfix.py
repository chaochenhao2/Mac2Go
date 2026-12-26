"""宿主机 TSC 自动检测与修复状态机（全自动，无 UI 询问）。

背景：部分 AMD 平台（实测 Ryzen 7 H 255）CPU0 的 TSC 比其它核落后约 0.85 秒，
Linux 会把 TSC 标记为不稳定并切到 HPET，KVM 随之让多 vCPU guest 的 TSC 漂移，
macOS XNU 在 fq_codel 网络队列触发 `now >= *pkt_enq_time` panic。

流程（按 CPU 型号 + 微码记录在 preferences.json 的 tsc 字段）：
1. 启动时 `prepare_boot()` 检测宿主机 TSC 与当前 CPU：
   - 无问题：记 normal，不处理，默认多核；
   - 首次发现有问题：本次 1 vCPU（`vmm.sizing()` 兜底），写 pending_sync 并把
     tscsync 配置成 mode=sync，下次开机 Linux 启动前自动对齐 TSC；
   - 下次开机同步成功（available_clocksource 含 tsc）：记 sync_ok，恢复多核；
   - 同步后仍回退 HPET：第一次失败保持 pending_sync 并重试一次（清 hang guard），
     连续第二次失败才记 single_permanent（禁用 tscsync，永久 1 vCPU）；
   - CPU key 含 microcode，微码/BIOS 更新后 key 变化会重新尝试一次 sync。
2. VM 运行期间 `watch_tick()` 做轻量采样（vCPU 是否全忙、画面/磁盘是否久未变化），
   启发式命中只写日志，不停止 VM；命中后才带节流扫一次 guest RAM 找 XNU panic
   文本（classq_fq_codel.c / panic(cpu），确认后才自动停 VM、改为 1 vCPU 重启并
   记录失败次数（同样连续两次失败才永久单核）。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
from pathlib import Path

from .netwizard import priv, run_cmd
from .paths import Paths
from .store import Store

STAGE_NORMAL = "normal"
STAGE_PENDING = "pending_sync"
STAGE_OK = "sync_ok"
STAGE_SINGLE = "single_permanent"

# 状态机/诊断规则版本：旧版本记录为 single_permanent 但缺少新版完整报告时，
# 升级后允许重新尝试一次 sync（避免早期把“诊断缺失”误判成同步失败）。
RETRY_REV = 2

TSC_LOG = "tui.log"


# ---------------------------------------------------------------- 基础检测

def _log(paths, msg: str) -> None:
    try:
        d = paths.logs_dir if paths is not None else Path("/var/lib/mac2go/logs")
        d.mkdir(parents=True, exist_ok=True)
        line = f"{time.strftime('%F %T')} [tscfix] {msg}\n".encode("utf-8", errors="replace")
        fd = os.open(str(d / TSC_LOG),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_SYNC", 0), 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


def cpu_info() -> dict:
    """读取当前 CPU 的型号/微码信息，生成用于记录偏好的稳定 key。"""
    path = Path(os.environ.get("MAC2GO_PROC_CPUINFO") or "/proc/cpuinfo")
    fields: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                if fields:
                    break
                continue
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            fields[k.strip().lower()] = v.strip()
    except OSError:
        pass
    vendor = fields.get("vendor_id", "unknown") or "unknown"
    family = fields.get("cpu family", "0") or "0"
    model = fields.get("model", "0") or "0"
    stepping = fields.get("stepping", "0") or "0"
    microcode = (fields.get("microcode", "") or "").strip().lower() or "none"
    name = fields.get("model name", "") or "Unknown CPU"
    key = f"{vendor}|fam{family}|model{model}|step{stepping}|ucode{microcode}|{name}"
    return {
        "key": key,
        "vendor": vendor,
        "family": family,
        "model": model,
        "stepping": stepping,
        "microcode": microcode,
        "model_name": name,
    }


def _clock_dir() -> Path:
    return Path(os.environ.get("MAC2GO_CLOCKSOURCE_DIR")
                or "/sys/devices/system/clocksource/clocksource0")


def host_tsc_unstable() -> bool:
    """宿主机内核标记 TSC 不可靠（available_clocksource 里没有 tsc）即为 True。"""
    try:
        avail = (_clock_dir() / "available_clocksource").read_text(
            encoding="utf-8", errors="replace").split()
    except OSError:
        return False
    return "tsc" not in avail


# ---------------------------------------------------------------- 偏好/状态读写

def store_for_paths(paths) -> Store:
    return Store(paths.wifi_json, paths.state_json, paths.preferences_json)


def _load_pref(store: Store) -> dict:
    data = store.preferences()
    if not isinstance(data, dict):
        data = {"version": 1}
    tsc = data.get("tsc")
    if not isinstance(tsc, dict):
        tsc = {}
    by_cpu = tsc.get("by_cpu")
    if not isinstance(by_cpu, dict):
        by_cpu = {}
    tsc["by_cpu"] = by_cpu
    data["tsc"] = tsc
    return data


def get_entry(store: Store, cpu_key: str) -> dict | None:
    ent = _load_pref(store)["tsc"]["by_cpu"].get(cpu_key)
    return ent if isinstance(ent, dict) else None


def record_stage(store: Store, cpu: dict, stage: str, problem: bool,
                 fail_count: int = 0, attempts: int | None = None) -> dict:
    """更新当前 CPU 的 TSC 状态；旧 CPU key 的条目保留并存。"""
    data = _load_pref(store)
    by_cpu = data["tsc"]["by_cpu"]
    old = by_cpu.get(cpu["key"]) if isinstance(by_cpu.get(cpu["key"]), dict) else {}
    if attempts is None:
        attempts = int(old.get("attempts", 0) or 0)
    ent = {
        "cpu_model": cpu.get("model_name", ""),
        "microcode": cpu.get("microcode", "none"),
        "problem": bool(problem),
        "stage": stage,
        "fail_count": int(fail_count),
        "attempts": int(attempts),
        "retry_rev": RETRY_REV,
        "updated_at": int(time.time()),
    }
    by_cpu[cpu["key"]] = ent
    cur = dict(ent)
    cur["cpu_key"] = cpu["key"]
    data["tsc"]["current"] = cur
    store.save_preferences(data)
    return ent


def current_is_permanent_single(store: Store | None = None) -> bool:
    """当前 CPU 是否已被标记为永久单核（连续两次同步失败）。"""
    try:
        if store is None:
            paths = Paths()
            store = store_for_paths(paths)
        cpu = cpu_info()
        ent = get_entry(store, cpu["key"])
        return bool(ent and ent.get("stage") == STAGE_SINGLE)
    except Exception:
        return False


# ---------------------------------------------------------------- ESP / tscsync 控制

def _esp_root() -> Path:
    return Path(os.environ.get("MAC2GO_BOOT_DIR") or "/boot")


def _esp_files() -> tuple[Path, Path, Path, Path]:
    root = _esp_root()
    state = root / "EFI" / "tscsync"
    driver = root / "EFI" / "systemd" / "drivers" / "tscsyncx64.efi"
    return state, state / "options", state / "disabled", driver


def _read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _root_run(args: list[str], timeout: float = 15, text_input: str | None = None) -> tuple[int, str]:
    return run_cmd(priv() + args, timeout=timeout, text_input=text_input)


def apply_driver_choice(choice: str, force_retry: bool = False) -> tuple[bool, str]:
    """写入 ESP 上的 tscsync 配置。choice: sync / single。"""
    state_dir, options, disabled, driver = _esp_files()
    if not driver.exists():
        return False, f"找不到 tscsync 驱动：{driver}"
    rc, out = _root_run(["mkdir", "-p", str(state_dir)], timeout=10)
    if rc != 0:
        return False, f"创建 {state_dir} 失败：{out[:120]}"
    cur_opts = _read_text(options)
    if choice == "sync":
        # 如果 disabled 存在且 options 已经是 mode=sync，多半是 tscsync 自己的 hang guard
        # 判定异常后禁用的：首次发现/普通调用不擅自清掉；第一次失败后的重试允许 force_retry。
        if disabled.exists() and cur_opts == "mode=sync" and not force_retry:
            return False, "tscsync 被 hang guard 禁用（disabled 存在），本次不覆盖"
        for name in ("disabled", "pending", "returned1", "returned2", "returned3"):
            _root_run(["rm", "-f", str(state_dir / name)], timeout=10)
        rc, out = _root_run(["tee", str(options)], timeout=10, text_input="mode=sync\n")
        if rc != 0:
            return False, f"写 {options} 失败：{out[:120]}"
        return True, "已设置 tscsync mode=sync（下次开机对齐 TSC）"
    if choice == "single":
        for name in ("pending", "returned1", "returned2", "returned3"):
            _root_run(["rm", "-f", str(state_dir / name)], timeout=10)
        rc, out = _root_run(["tee", str(options)], timeout=10, text_input="mode=off\n")
        if rc != 0:
            return False, f"写 {options} 失败：{out[:120]}"
        rc, out = _root_run(["touch", str(disabled)], timeout=10)
        if rc != 0:
            return False, f"创建 {disabled} 失败：{out[:120]}"
        return True, "已禁用 tscsync（保持单核）"
    return False, f"未知选择：{choice}"


# ---------------------------------------------------------------- 启动决策

def prepare_boot(store: Store, paths) -> dict:
    """启动时自动决定 TSC 状态（无交互）。必须在 VM 启动前调用。"""
    cpu = cpu_info()
    problem = host_tsc_unstable()
    entry = get_entry(store, cpu["key"])
    stage = entry.get("stage") if entry else None
    fail_count = int(entry.get("fail_count", 0) or 0) if entry else 0
    attempts = int(entry.get("attempts", 0) or 0) if entry else 0
    action = ""
    apply_ok = True
    apply_msg = ""

    if not entry:
        stage = None

    if problem:
        if stage == STAGE_SINGLE:
            if int(entry.get("retry_rev", 0) or 0) < RETRY_REV:
                # 旧版永久单核记录：当时缺少驱动报告，可能并非真实同步失败；
                # 升级后自动再给一次 sync 机会（仍然连续失败两次才会再次永久单核）。
                fail_count = 0
                attempts += 1
                stage = STAGE_PENDING
                apply_ok, apply_msg = apply_driver_choice("sync", force_retry=True)
                record_stage(store, cpu, STAGE_PENDING, True, fail_count, attempts)
                action = "retry_upgraded"
            else:
                apply_ok, apply_msg = apply_driver_choice("single")
                record_stage(store, cpu, STAGE_SINGLE, True, fail_count, attempts)
                action = "keep_single_permanent"
        elif stage == STAGE_PENDING:
            # 上次已写 sync 但本次仍 HPET：算一次失败；第一次失败给一次重试机会
            fail_count += 1
            attempts += 1
            if fail_count >= 2:
                stage = STAGE_SINGLE
                apply_ok, apply_msg = apply_driver_choice("single")
                record_stage(store, cpu, STAGE_SINGLE, True, fail_count, attempts)
                action = "to_single_permanent"
            else:
                apply_ok, apply_msg = apply_driver_choice("sync", force_retry=True)
                record_stage(store, cpu, STAGE_PENDING, True, fail_count, attempts)
                action = "retry_sync"
        elif stage == STAGE_OK:
            # 之前成功过但本次又 TSC 不稳定：按一次新失败处理，再给一次重试
            fail_count = 1
            attempts += 1
            stage = STAGE_PENDING
            apply_ok, apply_msg = apply_driver_choice("sync", force_retry=True)
            record_stage(store, cpu, STAGE_PENDING, True, fail_count, attempts)
            action = "regressed_retry_sync"
        else:
            # 首次在该 CPU/微码上发现 TSC 问题：本次 1 核，写 sync 下次开机修复
            fail_count = 0
            attempts = 1
            stage = STAGE_PENDING
            apply_ok, apply_msg = apply_driver_choice("sync")
            record_stage(store, cpu, STAGE_PENDING, True, fail_count, attempts)
            action = "first_pending_sync"
    else:
        if stage == STAGE_PENDING:
            stage = STAGE_OK
            fail_count = 0
            record_stage(store, cpu, STAGE_OK, False, fail_count, attempts)
            action = "sync_succeeded"
        elif stage == STAGE_OK:
            fail_count = 0
            record_stage(store, cpu, STAGE_OK, False, fail_count, attempts)
            action = "sync_ok"
        elif stage == STAGE_SINGLE:
            # 永久单核：保持决定（vmm.sizing() 会强制 1 核）
            record_stage(store, cpu, STAGE_SINGLE, False, fail_count, attempts)
            action = "keep_single_permanent"
        elif stage == STAGE_NORMAL:
            record_stage(store, cpu, STAGE_NORMAL, False, fail_count, attempts)
            action = "normal"
        else:
            stage = STAGE_NORMAL
            record_stage(store, cpu, STAGE_NORMAL, False, 0, attempts)
            action = "normal_recorded"

    _log(paths, f"TSC 自动决策：cpu={cpu['model_name']} ucode={cpu['microcode']} "
                f"problem={problem} stage={stage} fail_count={fail_count} action={action} "
                f"apply={apply_ok} {apply_msg}")
    return {
        "cpu": cpu,
        "problem": problem,
        "stage": stage,
        "fail_count": fail_count,
        "attempts": attempts,
        "action": action,
        "apply_ok": apply_ok,
        "apply_msg": apply_msg,
    }


# ---------------------------------------------------------------- QEMU 运行期 watchdog

def _vm_toml_value(paths, key: str, default: str = "") -> str:
    try:
        text = (paths.vm_dir / "vm.toml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return default
    m = re.search(rf'(?m)^\s*{re.escape(key)}\s*=\s*"?([^"\n]+)"?', text)
    return m.group(1).strip() if m else default


def vm_cpus(paths) -> int:
    try:
        return int(_vm_toml_value(paths, "cpus", "0"))
    except ValueError:
        return 0


def _find_qemu_pid() -> int | None:
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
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


def _vcpu_threads(pid: int) -> list[int]:
    out: list[int] = []
    tdir = Path(f"/proc/{pid}/task")
    try:
        tids = list(tdir.iterdir())
    except OSError:
        return out
    for t in tids:
        try:
            comm = (t / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if re.match(r"^CPU\s+\d+/KVM", comm):
            out.append(int(t.name))
    return out


def _thread_ticks(pid: int, tid: int) -> int | None:
    try:
        s = Path(f"/proc/{pid}/task/{tid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    idx = s.rfind(")")
    if idx < 0:
        return None
    rest = s[idx + 2:].split()
    if len(rest) < 13:
        return None
    try:
        return int(rest[11]) + int(rest[12])
    except ValueError:
        return None


def _all_vcpu_busy(pid: int, state: dict, now: float) -> bool | None:
    """所有 vCPU 线程近一次采样是否都高负载；线程信息不可用时返回 None。"""
    tids = _vcpu_threads(pid)
    if not tids:
        return None
    prev = state.get("vcpu_prev") or {}
    cur: dict[str, tuple[int, float]] = {}
    busy = 0
    known = 0
    for tid in tids:
        ticks = _thread_ticks(pid, tid)
        if ticks is None:
            continue
        cur[str(tid)] = (ticks, now)
        old = prev.get(str(tid))
        if old:
            dt = now - old[1]
            if dt > 0.5:
                # CLK_TCK 通常为 100
                usage = ((ticks - old[0]) / 100.0) / dt
                known += 1
                if usage >= 0.85:
                    busy += 1
    state["vcpu_prev"] = cur
    if known < len(tids) or known == 0:
        return None
    return busy == len(tids)


def _screen_info(paths) -> tuple[str | None, float]:
    p = paths.logs_dir / "screen-latest.png"
    try:
        data = p.read_bytes()
        return hashlib.md5(data).hexdigest(), p.stat().st_mtime
    except OSError:
        return None, 0.0


def _disk_sig(paths) -> tuple | None:
    name = _vm_toml_value(paths, "disk", "disk.qcow2").split()[0]
    p = paths.vm_dir / name
    try:
        st = p.stat()
        return (st.st_size, getattr(st, "st_blocks", 0), st.st_mtime_ns)
    except OSError:
        return None


def scan_guest_panic(pid: int, timeout: float = 60.0) -> str | None:
    """只读扫描 QEMU guest RAM memfd，查找 XNU panic 文本（Linux 下 root/sudo）。"""
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        fds = list(fd_dir.iterdir())
    except OSError:
        return None
    candidates: list[str] = []
    for p in fds:
        try:
            target = os.readlink(p)
        except OSError:
            continue
        if "memfd" not in target.lower():
            continue
        try:
            sz = os.stat(p).st_size
        except OSError:
            continue
        if sz >= 1_000_000_000:
            candidates.append(str(p))
    if not candidates:
        return None
    for path in candidates[:2]:
        args: list[str] = []
        if shutil.which("nice"):
            args += ["nice", "-n", "19"]
        if shutil.which("ionice"):
            args += ["ionice", "-c", "3"]
        args += ["grep", "-aob", "-m1", "-e", "classq_fq_codel.c", "-e", "panic(cpu ", path]
        rc, out = run_cmd(priv() + args, timeout=timeout)
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0][:200]
    return None


def watch_new(paths) -> dict:
    return {
        "screen_md5": None,
        "screen_since": time.monotonic(),
        "disk_sig": None,
        "disk_since": time.monotonic(),
        "heuristic_logged": False,
        "scan_done": False,
        "last_scan": 0.0,
        "vcpu_prev": {},
        "pid": None,
    }


def _watch_reset_window(state: dict, now: float) -> None:
    state["heuristic_logged"] = False
    state["scan_done"] = False


def watch_tick(paths, state: dict, store: Store | None = None) -> dict | None:
    """每约 5 秒调用：轻量采样；启发式只写日志，只有确认 panic 文本才返回动作。"""
    if vm_cpus(paths) <= 1:
        return None
    pid = _find_qemu_pid()
    if pid is None:
        state["pid"] = None
        return None
    now = time.monotonic()
    if state.get("pid") != pid:
        state["pid"] = pid
        state["screen_md5"] = None
        state["disk_sig"] = None
        state["screen_since"] = now
        state["disk_since"] = now
        state["heuristic_logged"] = False
        state["scan_done"] = False
        state["vcpu_prev"] = {}

    md5, _mtime = _screen_info(paths)
    if md5 is not None and md5 != state.get("screen_md5"):
        state["screen_md5"] = md5
        state["screen_since"] = now
        _watch_reset_window(state, now)
    elif md5 is not None and state.get("screen_md5") is None:
        state["screen_md5"] = md5
        state["screen_since"] = now

    dsig = _disk_sig(paths)
    if dsig is not None and dsig != state.get("disk_sig"):
        state["disk_sig"] = dsig
        state["disk_since"] = now
        _watch_reset_window(state, now)
    elif dsig is not None and state.get("disk_sig") is None:
        state["disk_sig"] = dsig
        state["disk_since"] = now

    busy = _all_vcpu_busy(pid, state, now)
    if busy is None:
        return None
    screen_static = (md5 is not None) and (now - state["screen_since"] >= 120)
    disk_static = (dsig is not None) and (now - state["disk_since"] >= 120)
    if not (busy and screen_static and disk_static):
        return None

    if not state.get("heuristic_logged"):
        state["heuristic_logged"] = True
        _log(paths, "疑似 QEMU 冻结（启发式：vCPU 全忙 + 画面/磁盘 120 秒未变）；只记录，等待扫描 guest panic 文本")
    if state.get("scan_done"):
        return None
    if now - float(state.get("last_scan") or 0.0) < 60:
        return None
    state["scan_done"] = True
    state["last_scan"] = now
    _log(paths, f"开始只读扫描 guest RAM（pid={pid}，最多 60 秒，nice/ionice 降优先级）")
    match = scan_guest_panic(pid)
    if not match:
        _log(paths, "guest RAM 扫描未找到 XNU panic 文本，不停止 VM")
        return None
    _log(paths, f"确认 guest XNU panic：{match}")
    res = on_qemu_tsc_panic(paths, store)
    return {"action": "panic_confirmed", "match": match, "result": res}


def on_qemu_tsc_panic(paths, store: Store | None = None) -> dict:
    """确认 guest TSC panic 后更新状态（连续两次失败才永久单核）。"""
    if store is None:
        store = store_for_paths(paths)
    cpu = cpu_info()
    entry = get_entry(store, cpu["key"]) or {}
    fail_count = int(entry.get("fail_count", 0) or 0) + 1
    attempts = int(entry.get("attempts", 0) or 0) + 1
    if fail_count >= 2:
        stage = STAGE_SINGLE
        ok, msg = apply_driver_choice("single")
    else:
        stage = STAGE_PENDING
        ok, msg = apply_driver_choice("sync", force_retry=True)
    record_stage(store, cpu, stage, True, fail_count, attempts)
    _log(paths, f"因确认 guest panic 更新 TSC 状态：stage={stage} fail_count={fail_count} "
                f"attempts={attempts} apply={ok} {msg}")
    return {"stage": stage, "fail_count": fail_count, "attempts": attempts, "ok": ok, "msg": msg}
