"""给 reims-ctl 生成的 OpenCore 镜像打补丁。

背景（2026-12-20 真机复测）：macOS 26（Darwin 25）在 AMD 宿主机 KVM 下启动到早期调度时
会 panic：
    panic(cpu 1 ...): Non-monotonic time: invoke at ..., runnable at ... @sched_prio.c
这是 AMD 平台上多核 TSC 轻微不同步触发 XNU 的单调时间断言（黑苹果社区经典问题）。
AMD_Vanilla 提供了 “Remove non-monotonic time panic” 的内核补丁，把调度器里跳到 panic 的
分支替换成 NOP。

reims-ctl 自己生成的 opencore.qcow2 不含这个补丁，也不接受自定义 config.plist；
但 reims-ctl 会保留“用户自备的 raw OpenCore 镜像”的 config（只按需替换 guest kext 文件，
见 crates/reims-ctl/src/opencore.rs 的 mergeable_set / renew_keeping）。
所以这里在启动前把 reims-ctl 生成的 opencore.qcow2 转成 raw（opencore-mac2go.img），
用纯 Python 解析 GPT + FAT32 直接改写 EFI/OC/config.plist 追加这两条内核补丁，
并把 vm.toml 的 q35.opencore / opencore_format 指向它。
"""

from __future__ import annotations

import os
import plistlib
import re
import struct
import subprocess
import tempfile
from pathlib import Path

PATCH_VERSION = "4"

ESP_TYPE_GUID = bytes.fromhex("28732ac11ff8d211ba4b00a0c93ec93b")

# AMD_Vanilla 的 “Remove non-monotonic time panic” 补丁（原样照抄，ReplaceMask 不能省！）。
# 之前版本漏了 ReplaceMask，OpenCore 会把 Replace 前面的 0x00 字节当作 add [rax],al 覆盖进内核代码，
# 导致 OpenCore 交给 XNU 后立刻卡死且没有任何内核日志。
# 第 3 条来自 AMD_Vanilla PR #215：Darwin 25.4.0+（macOS 26.4+）thread 结构偏移从 0x488 变为 0x490，
# 旧 Find 模式匹配不到，必须用新掩码模式，否则仍会 panic。
OC_PATCHES = [
    {
        "Arch": "x86_64",
        "Base": "",
        "Comment": "Visual | thread_quantum_expire, thread_unblock, thread_invoke | Remove non-monotonic time panic | 12.0+ (Mac2Go)",
        "Count": 3,
        "Enabled": True,
        "Find": bytes.fromhex("48000000020000480000580000000f0000000000"),
        "Identifier": "kernel",
        "Limit": 0,
        "Mask": bytes.fromhex("ff00000fffffffff0000ff000000ff0000000000"),
        "MaxKernel": "25.99.99",
        "MinKernel": "21.0.0",
        "Replace": bytes.fromhex("0000000000000000000000000000669066906690"),
        "ReplaceMask": bytes.fromhex("0000000000000000000000000000ffffffffffff"),
        "Skip": 0,
    },
    {
        "Arch": "x86_64",
        "Base": "",
        "Comment": "Visual | thread_invoke, thread_dispatch | Remove non-monotonic time panic | 12.0-26.3 (Mac2Go)",
        "Count": 2,
        "Enabled": True,
        "Find": bytes.fromhex("480000800400000f0000000000"),
        "Identifier": "kernel",
        "Limit": 0,
        "Mask": bytes.fromhex("480000f0ffffffff0000000000"),
        "MaxKernel": "25.3.99",
        "MinKernel": "21.0.0",
        "Replace": bytes.fromhex("00000000000000669066906690"),
        "ReplaceMask": bytes.fromhex("00000000000000ffffffffffff"),
        "Skip": 0,
    },
    {
        "Arch": "x86_64",
        "Base": "__ZN11IOPCIBridge13probeBusGatedEP14probeBusParams",
        "Comment": "CaseySJ | probeBusGated | Disable 10 bit tags | 26.0+ (Mac2Go)",
        "Count": 1,
        "Enabled": True,
        "Find": bytes.fromhex("e0117340"),
        "Identifier": "com.apple.iokit.IOPCIFamily",
        "Limit": 0,
        "Mask": bytes.fromhex("f0fffff0"),
        "MaxKernel": "25.99.99",
        "MinKernel": "25.0.0",
        "Replace": bytes.fromhex("00000200"),
        "ReplaceMask": bytes.fromhex("00000f00"),
        "Skip": 0,
    },
    {
        "Arch": "x86_64",
        "Base": "__ZN17IOPCIConfigurator18IOPCIIsHotplugPortEP16IOPCIConfigEntry",
        "Comment": "CaseySJ | IOPCIIsHotplugPort | Fix PCI bus enumeration on AM5 | 13.0+ (Mac2Go)",
        "Count": 1,
        "Enabled": True,
        "Find": bytes.fromhex("8400754b"),
        "Identifier": "com.apple.iokit.IOPCIFamily",
        "Limit": 0,
        "Mask": bytes.fromhex("ff00ffff"),
        "MaxKernel": "25.99.99",
        "MinKernel": "22.0.0",
        "Replace": bytes.fromhex("0000eb00"),
        "ReplaceMask": bytes.fromhex("0000ff00"),
        "Skip": 0,
    },
    {
        "Arch": "x86_64",
        "Base": "",
        "Comment": "laobamac | thread_invoke, thread_dispatch | Remove non-monotonic time panic | 26.4+ (Mac2Go)",
        "Count": 2,
        "Enabled": True,
        "Find": bytes.fromhex("480000900400000f0000000000"),
        "Identifier": "kernel",
        "Limit": 0,
        "Mask": bytes.fromhex("480000f0ffffffff0000000000"),
        "MaxKernel": "25.99.99",
        "MinKernel": "25.4.0",
        "Replace": bytes.fromhex("00000000000000669066906690"),
        "ReplaceMask": bytes.fromhex("00000000000000ffffffffffff"),
        "Skip": 0,
    },
]


# ---------------------------------------------------------------- GPT

def _find_esp(path: Path) -> tuple[int, int]:
    """返回 (ESP 字节偏移, 长度)。"""
    with open(path, "rb") as f:
        f.seek(512)
        hdr = f.read(92)
        if hdr[:8] != b"EFI PART":
            raise RuntimeError("OpenCore 镜像没有 GPT")
        ent_lba, num, esize = struct.unpack_from("<QII", hdr, 72)
        f.seek(ent_lba * 512)
        ents = f.read(num * esize)
    for i in range(num):
        e = ents[i * esize:(i + 1) * esize]
        if e[:16] == ESP_TYPE_GUID:
            fl, ll = struct.unpack_from("<QQ", e, 32)
            return fl * 512, (ll - fl + 1) * 512
    raise RuntimeError("OpenCore 镜像里没有 ESP 分区")


# ---------------------------------------------------------------- FAT32

class Fat32:
    def __init__(self, path: Path, part_off: int, part_len: int):
        self.path = path
        self.part_off = part_off
        self.f = open(path, "r+b")
        self.f.seek(part_off)
        bs = self.f.read(512)
        if bs[510:512] != b"\x55\xaa":
            raise RuntimeError("ESP 不是 FAT 文件系统")
        self.bps = struct.unpack_from("<H", bs, 11)[0]
        self.spc = bs[13]
        self.rsvd = struct.unpack_from("<H", bs, 14)[0]
        self.nfats = bs[16]
        totsec = struct.unpack_from("<I", bs, 32)[0]
        self.fatsz = struct.unpack_from("<I", bs, 36)[0]
        self.root_cl = struct.unpack_from("<I", bs, 44)[0]
        self.fsinfo = struct.unpack_from("<H", bs, 48)[0]
        self.cluster_size = self.bps * self.spc
        self.fat_off = part_off + self.rsvd * self.bps
        self.data_off = part_off + (self.rsvd + self.nfats * self.fatsz) * self.bps
        self.max_cluster = (len(self.f.read()) if False else 0) or 0
        self.f.seek(self.fat_off)
        self.fat = bytearray(self.f.read(self.fatsz * self.bps))
        # 最大簇号（按分区容量与 FAT 大小估算）
        total_bytes = part_len
        n_data_clusters = max(0, (total_bytes - (self.rsvd + self.nfats * self.fatsz) * self.bps) // self.cluster_size)
        self.max_cl = min(n_data_clusters + 2, len(self.fat) // 4)

    def close(self):
        self.f.close()

    def _cl_off(self, cl: int) -> int:
        return self.data_off + (cl - 2) * self.cluster_size

    def fat_get(self, cl: int) -> int:
        return struct.unpack_from("<I", self.fat, cl * 4)[0] & 0x0FFFFFFF

    def fat_set(self, cl: int, val: int):
        # 保留高 4 位
        old = struct.unpack_from("<I", self.fat, cl * 4)[0]
        new = (old & 0xF0000000) | (val & 0x0FFFFFFF)
        struct.pack_into("<I", self.fat, cl * 4, new)

    def chain(self, cl: int) -> list[int]:
        out = []
        seen = set()
        while 2 <= cl < 0x0FFFFFF8 and cl not in seen and cl < self.max_cl:
            out.append(cl)
            seen.add(cl)
            cl = self.fat_get(cl)
        return out

    def _read_cluster(self, cl: int) -> bytes:
        self.f.seek(self._cl_off(cl))
        return self.f.read(self.cluster_size)

    def read_dir(self, cl: int) -> bytes:
        data = bytearray()
        for c in self.chain(cl):
            data += self._read_cluster(c)
        return bytes(data)

    @staticmethod
    def _lfn_chars(entry: bytes) -> str:
        raw = entry[1:11] + entry[14:26] + entry[28:32]
        try:
            s = raw.decode("utf-16le", errors="ignore")
        except Exception:
            s = ""
        return s.replace("\x00", "").replace("\uffff", "")

    def find_path(self, parts: list[str]):
        """返回 (目录项数据偏移, 8.3 名偏移所在绝对偏移, 起始簇, 大小, 父目录簇, 目录项 32 字节)。

        路径不存在返回 None。
        """
        cl = self.root_cl
        parent_cl = None
        path_parts = [p for p in parts if p]
        for idx, comp in enumerate(path_parts):
            data = self.read_dir(cl)
            lfn_map: dict[int, str] = {}
            found = None
            last_lfn_seq = None
            for off in range(0, len(data) - 31, 32):
                e = data[off:off + 32]
                b0 = e[0]
                if b0 == 0x00:
                    break
                if b0 == 0xE5:
                    lfn_map.clear()
                    continue
                attr = e[11]
                if attr == 0x0F:
                    seq = b0 & 0x1F
                    lfn_map[seq] = self._lfn_chars(e)
                    last_lfn_seq = seq
                    continue
                if attr & 0x08:  # 卷标
                    lfn_map.clear()
                    continue
                # 8.3 名
                base = e[0:8].decode("ascii", errors="ignore").rstrip(" ")
                ext = e[8:11].decode("ascii", errors="ignore").rstrip(" ")
                sfn = base + (("." + ext) if ext else "")
                long_name = "".join(lfn_map.get(i, "") for i in range(1, max(lfn_map) + 1)) if lfn_map else sfn
                lfn_map.clear()
                name = long_name or sfn
                if name.lower() == comp.lower() or sfn.lower() == comp.lower():
                    hi = struct.unpack_from("<H", e, 20)[0]
                    lo = struct.unpack_from("<H", e, 26)[0]
                    first = (hi << 16) | lo
                    size = struct.unpack_from("<I", e, 28)[0]
                    is_dir = bool(attr & 0x10)
                    found = (off, first, size, is_dir)
                    break
            if found is None:
                return None
            off, first, size, is_dir = found
            if idx == len(path_parts) - 1:
                entry_off = self._dir_entry_abs(cl, off)
                return {"entry_off": entry_off, "first": first, "size": size, "is_dir": is_dir}
            if not is_dir or first < 2:
                return None
            parent_cl = cl
            cl = first
        return None

    def _dir_entry_abs(self, dir_cl: int, off_in_dir: int) -> int:
        # 目录可能跨多个簇
        chain = self.chain(dir_cl)
        csize = self.cluster_size
        ci = off_in_dir // csize
        inner = off_in_dir % csize
        return self._cl_off(chain[ci]) + inner

    def read_file(self, cl: int, size: int) -> bytes:
        data = bytearray()
        for c in self.chain(cl):
            data += self._read_cluster(c)
            if len(data) >= size:
                break
        return bytes(data[:size])

    def write_file(self, entry: dict, data: bytes):
        csize = self.cluster_size
        need = max(1, (len(data) + csize - 1) // csize)
        old_chain = self.chain(entry["first"]) if entry["first"] >= 2 else []
        chain = list(old_chain)
        # 需要更多簇：扫描 FAT 找空闲簇
        if len(chain) < need:
            scan = 2
            while len(chain) < need and scan < self.max_cl:
                if self.fat_get(scan) == 0 and scan not in chain:
                    chain.append(scan)
                scan += 1
            if len(chain) < need:
                raise RuntimeError("FAT32 空间不足，无法写入新的 config.plist")
        # 需要更少簇：释放多余簇
        freed = chain[need:]
        chain = chain[:need]
        for c in freed:
            self.fat_set(c, 0)
        # 链接
        for i, c in enumerate(chain):
            self.fat_set(c, chain[i + 1] if i + 1 < len(chain) else 0x0FFFFFFF)
        # 写数据（不足部分簇内填 0）
        padded = data + b"\0" * (len(chain) * csize - len(data))
        for i, c in enumerate(chain):
            self.f.seek(self._cl_off(c))
            self.f.write(padded[i * csize:(i + 1) * csize])
        # 写回所有 FAT 副本
        fat_bytes = bytes(self.fat)
        for i in range(self.nfats):
            self.f.seek(self.fat_off + i * self.fatsz * self.bps)
            self.f.write(fat_bytes)
        # 更新目录项：首簇 + 大小
        first = chain[0]
        self.f.seek(entry["entry_off"])
        e = bytearray(self.f.read(32))
        struct.pack_into("<H", e, 20, (first >> 16) & 0xFFFF)
        struct.pack_into("<H", e, 26, first & 0xFFFF)
        struct.pack_into("<I", e, 28, len(data))
        self.f.seek(entry["entry_off"])
        self.f.write(bytes(e))
        self._update_fsinfo()
        self.f.flush()
        os.fsync(self.f.fileno())

    def _update_fsinfo(self):
        if not self.fsinfo:
            return
        off = self.part_off + self.fsinfo * self.bps
        self.f.seek(off)
        buf = bytearray(self.f.read(512))
        if len(buf) < 512 or buf[0:4] != b"RRaA":
            return
        # 重新统计空闲簇
        free = 0
        for cl in range(2, self.max_cl):
            if self.fat_get(cl) == 0:
                free += 1
        struct.pack_into("<I", buf, 488, free)
        struct.pack_into("<I", buf, 492, 2)
        self.f.seek(off)
        self.f.write(bytes(buf))


# ---------------------------------------------------------------- 补丁逻辑

def patch_raw_image(raw_path: Path, extra_boot_arg: str = "") -> str:
    """就地给 raw OpenCore 镜像的 EFI/OC/config.plist 追加 non-monotonic 补丁。

    返回一句摘要（用于日志）。重复调用安全（已存在则跳过）。
    """
    raw_path = Path(raw_path)
    esp_off, esp_len = _find_esp(raw_path)
    fat = Fat32(raw_path, esp_off, esp_len)
    try:
        ent = fat.find_path(["EFI", "OC", "config.plist"])
        if ent is None:
            raise RuntimeError("OpenCore 镜像里找不到 EFI/OC/config.plist")
        if ent["size"] > 2 * 1024 * 1024:
            raise RuntimeError("config.plist 大小异常")
        raw_xml = fat.read_file(ent["first"], ent["size"])
        cfg = plistlib.loads(raw_xml)
        config_changed = False
        kernel = cfg.setdefault("Kernel", {})
        patches = list(kernel.get("Patch", []) or [])
        # 去掉旧版本（可能缺 ReplaceMask 的）Mac2Go 补丁，再按当前定义重新追加
        own_comments = {p["Comment"] for p in OC_PATCHES}
        new_patches = [p for p in patches if not (isinstance(p, dict) and str(p.get("Comment", "")) in own_comments)]
        added = len(OC_PATCHES)
        for p in OC_PATCHES:
            new_patches.append(dict(p))
        if new_patches != patches:
            kernel["Patch"] = new_patches
            config_changed = True

        # 确保 boot-args 带 -v（--verbose-boot 应该已经加了，这里兜底）
        try:
            nvram_add = cfg["NVRAM"]["Add"]["7C436110-AB2A-4BBB-A880-FE41995C9F82"]
            ba = str(nvram_add.get("boot-args", ""))
            parts = ba.split()
            if "-v" not in parts:
                parts.append("-v")
                config_changed = True
            if extra_boot_arg and extra_boot_arg not in parts:
                parts.append(extra_boot_arg)
                config_changed = True
            if config_changed:
                nvram_add["boot-args"] = " ".join(parts)
        except (KeyError, TypeError):
            pass

        if not config_changed:
            return f"OC 补丁已是最新：{added} 条补丁（AMD_Vanilla 非单调时间 + IOPCIFamily）"

        new_xml = plistlib.dumps(cfg, fmt=plistlib.FMT_XML, sort_keys=False)
        # plistlib 输出可能比原文件大，write_file 会分配新簇
        fat.write_file(ent, new_xml)
        return f"OC 补丁完成：写入 {added} 条补丁（AMD_Vanilla 非单调时间 + IOPCIFamily），config.plist {ent['size']} -> {len(new_xml)} 字节"
    finally:
        fat.close()


def _find_qemu_img() -> str | None:
    cands = ["/opt/reims-vgpu/qemu/bin/qemu-img"]
    for c in cands:
        if os.access(c, os.X_OK):
            return c
    from shutil import which
    return which("qemu-img")


def _log(paths, msg: str) -> None:
    try:
        import time as _t
        line = f"{_t.strftime('%F %T')} [ocimage] {msg}\n".encode("utf-8", errors="replace")
        fd = os.open(str(paths.logs_dir / "vm-start.log"),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_SYNC", 0), 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


def ensure_patched_opencore(paths) -> bool:
    """启动前调用：确保 VM 当前的 OpenCore 镜像打了补丁。

    新版本 reims-ctl 会自动把旧 raw 镜像里的 guest kexts 合并到 ``<vm_dir>/opencore.img``
    并把 vm.toml 指向它；这里必须跟随 vm.toml 当前指向的 raw 镜像就地打补丁，不能把它重置回
    旧的 ``opencore-mac2go.img``（否则新驱动永远不生效，旧 guest kext 配新 host 会 GPU 卡顿/冻结）。
    仅当当前镜像是 qcow2（首次或全新 VM）时，才转换为 raw ``opencore-mac2go.img`` 并改 vm.toml。
    """
    vm_dir: Path = paths.vm_dir
    vm_toml = vm_dir / "vm.toml"
    if not vm_toml.exists():
        return False
    marker = vm_dir / ".mac2go-oc-patched"
    try:
        text = vm_toml.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    m_oc = re.search(r'(?m)^\s*opencore\s*=\s*"([^"]+)"', text)
    m_fmt = re.search(r'(?m)^\s*opencore_format\s*=\s*"([^"]+)"', text)
    cur_name = Path(m_oc.group(1)).name if m_oc else ""
    cur_fmt = (m_fmt.group(1).strip().lower() if m_fmt else "qcow2")

    marker_text = ""
    try:
        if marker.exists():
            marker_text = marker.read_text().strip()
    except OSError:
        marker_text = ""

    # 当前是 raw 镜像（可能是 reims-ctl 刚合并新 kexts 的 opencore.img）：用
    # 补丁版本 + 文件名 + 大小 + mtime_ns 记录指纹；文件没变（绝大多数启动）直接跳过，
    # 避免每次启动都解析 128MB raw 镜像拖慢 VM 启动；reims-ctl 合并/重建会改 mtime → 重打。
    if cur_name and cur_fmt == "raw":
        cur_path = vm_dir / cur_name
        if cur_path.exists():
            try:
                st = cur_path.stat()
                want = f"{PATCH_VERSION}:{cur_name}:{st.st_size}:{st.st_mtime_ns}"
                if marker_text == want:
                    return True
                msg = patch_raw_image(cur_path, extra_boot_arg="debug=0x100")
                _log(paths, f"[{cur_name}] {msg}")
                st2 = cur_path.stat()
                marker.write_text(f"{PATCH_VERSION}:{cur_name}:{st2.st_size}:{st2.st_mtime_ns}\n",
                                  encoding="utf-8")
                return True
            except Exception as exc:
                _log(paths, f"OpenCore 补丁失败（{cur_name}）: {exc!r}")
                return False

    # 版本变化或首次/qcow2：从干净的 opencore.qcow2 转 raw 并改 vm.toml
    raw_path = vm_dir / "opencore-mac2go.img"
    qcow = vm_dir / "opencore.qcow2"
    qemu_img = _find_qemu_img()
    if not qemu_img:
        _log(paths, "找不到 qemu-img，跳过 OpenCore 补丁")
        return False
    if not qcow.exists():
        _log(paths, "找不到 opencore.qcow2，跳过 OpenCore 补丁")
        return False
    tmp_raw = vm_dir / "opencore-mac2go.img.tmp"
    try:
        r = subprocess.run([qemu_img, "convert", "-f", "qcow2", "-O", "raw", str(qcow), str(tmp_raw)],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
        if r.returncode != 0:
            _log(paths, f"qemu-img convert 失败: {r.stdout.decode('utf-8', 'replace')[-300:]}")
            try:
                tmp_raw.unlink()
            except OSError:
                pass
            return False
        os.replace(tmp_raw, raw_path)
    except Exception as exc:
        _log(paths, f"qemu-img convert 异常: {exc!r}")
        return False
    _log(paths, f"opencore.qcow2 已重新转为 raw: opencore-mac2go.img（补丁版本 {PATCH_VERSION}）")

    try:
        msg = patch_raw_image(raw_path, extra_boot_arg="debug=0x100")
        _log(paths, msg)
    except Exception as exc:
        _log(paths, f"OpenCore 补丁失败: {exc!r}")
        return False

    # 更新 vm.toml 指向 raw 镜像
    try:
        new_text = re.sub(r'(?m)^(\s*opencore\s*=\s*)"[^"]*"', r'\1"opencore-mac2go.img"', text)
        new_text = re.sub(r'(?m)^(\s*opencore_format\s*=\s*)"[^"]*"', r'\1"raw"', new_text)
        if new_text != text:
            vm_toml.write_text(new_text, encoding="utf-8")
        st_raw = raw_path.stat()
        marker.write_text(f"{PATCH_VERSION}:opencore-mac2go.img:{st_raw.st_size}:{st_raw.st_mtime_ns}\n",
                          encoding="utf-8")
    except OSError as exc:
        _log(paths, f"更新 vm.toml 失败: {exc!r}")
        return False
    _log(paths, "已设置 vm.toml: q35.opencore=opencore-mac2go.img, opencore_format=raw")
    return True
