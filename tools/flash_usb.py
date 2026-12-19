"""把 out/mac2go.img 写入 U 盘 / 移动硬盘（Windows，需要管理员权限）。

增量模式（默认）：
  * 要求目标盘现有 GPT 里的 p1(ESP) / p2(root) 起止扇区与镜像一致；
  * 按 4MiB 读目标盘、按 1MiB 对比，只写内容不同的块，其余原样不动（少写很多，保护 U 盘）；
  * 目标盘上的其它分区（p3 共享 exFAT MAC2GO_SHARE）原样保留：
      - 只用镜像里的 p1/p2 GPT 分区项替换目标盘的 p1/p2 项（更新 PARTUUID 以匹配新系统），
        其它分区项（p3 等）保留；若主 GPT 的 p3 项被旧镜像覆盖丢失，则从盘尾备份 GPT 恢复；
      - 备份 GPT 一并更新保持一致。
  * 布局不一致时拒绝写入（除非加 --full，会整盘重写并抹掉 p3 共享分区）。

用法：
  python tools/flash_usb.py --disk 1 --image out/mac2go.img [--full] [--log LOG] [--progress PROG]
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import os
import struct
import sys
import time
import zlib

SECTOR = 512
CHUNK = 4 * 1024 * 1024
SUB = 1024 * 1024

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 1
FILE_SHARE_WRITE = 2
OPEN_EXISTING = 3
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_FLAG_WRITE_THROUGH = 0x80000000
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_UNLOCK_VOLUME = 0x0009001C
FSCTL_DISMOUNT_VOLUME = 0x00090020
IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C


class DISK_EXTENT(ctypes.Structure):
    _fields_ = [("DiskNumber", wt.DWORD),
                ("StartingOffset", ctypes.c_longlong),
                ("ExtentLength", ctypes.c_longlong)]


class VOLUME_DISK_EXTENTS(ctypes.Structure):
    _fields_ = [("NumberOfDiskExtents", wt.DWORD),
                ("Extents", DISK_EXTENT * 8)]


def make_logger(path):
    def log(msg):
        line = time.strftime("[%H:%M:%S] ") + msg
        if path:
            with open(path, "a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
        try:
            print(line, flush=True)
        except Exception:
            pass
    return log


# ---------------------------------------------------------------- GPT 解析/构造

def gpt_header_parse(buf):
    if len(buf) < 92 or buf[:8] != b"EFI PART":
        return None
    rev, hsize = struct.unpack_from("<II", buf, 8)
    if hsize < 92 or hsize > len(buf):
        return None
    crc_saved = struct.unpack_from("<I", buf, 16)[0]
    tmp = bytearray(buf[:hsize])
    tmp[16:20] = b"\0\0\0\0"
    crc_ok = (zlib.crc32(tmp) & 0xFFFFFFFF) == crc_saved
    my_lba, alt_lba, first_usable, last_usable = struct.unpack_from("<QQQQ", buf, 24)
    ent_lba, num, esize, ent_crc = struct.unpack_from("<QIII", buf, 72)
    return {
        "raw": bytes(buf[:hsize]), "hsize": hsize, "rev": rev, "crc_ok": crc_ok,
        "my_lba": my_lba, "alt_lba": alt_lba,
        "first_usable": first_usable, "last_usable": last_usable,
        "disk_guid": bytes(buf[56:72]),
        "ent_lba": ent_lba, "num": num, "esize": esize, "ent_crc": ent_crc,
    }


def gpt_entries_parse(raw, num, esize):
    out = []
    if len(raw) < num * esize:
        raw = raw + b"\0" * (num * esize - len(raw))
    for i in range(num):
        e = raw[i * esize:(i + 1) * esize]
        if e[:16] == b"\0" * 16:
            out.append(None)
            continue
        fl, ll = struct.unpack_from("<QQ", e, 32)
        name = e[56:128].decode("utf-16le", "replace").rstrip("\0")
        out.append({"i": i, "first": fl, "last": ll, "name": name,
                    "type": bytes(e[:16]).hex(), "uniq": bytes(e[16:32]).hex(), "raw": bytes(e)})
    return out


def gpt_header_build(base_raw, hsize, entries_raw, ent_lba, num, esize,
                     my_lba=None, alt_lba=None, disk_guid=None,
                     first_usable=None, last_usable=None):
    hdr = bytearray(base_raw[:hsize])
    hdr[0:8] = b"EFI PART"
    if hsize == 92:
        struct.pack_into("<II", hdr, 8, 0x00010000, 92)
    else:
        struct.pack_into("<I", hdr, 12, hsize)
    if my_lba is not None:
        struct.pack_into("<Q", hdr, 24, my_lba)
    if alt_lba is not None:
        struct.pack_into("<Q", hdr, 32, alt_lba)
    if first_usable is not None:
        struct.pack_into("<Q", hdr, 40, first_usable)
    if last_usable is not None:
        struct.pack_into("<Q", hdr, 48, last_usable)
    if disk_guid is not None:
        hdr[56:72] = disk_guid
    struct.pack_into("<QIII", hdr, 72, ent_lba, num, esize, zlib.crc32(entries_raw) & 0xFFFFFFFF)
    hdr[16:20] = b"\0\0\0\0"
    struct.pack_into("<I", hdr, 16, zlib.crc32(hdr) & 0xFFFFFFFF)
    return bytes(hdr)


def read_image_gpt(path):
    with open(path, "rb") as f:
        f.seek(SECTOR)
        hdr = gpt_header_parse(f.read(SECTOR))
        if hdr is None or not hdr["crc_ok"]:
            raise RuntimeError("镜像 GPT 头无效")
        elen = ((hdr["num"] * hdr["esize"] + SECTOR - 1) // SECTOR) * SECTOR
        f.seek(hdr["ent_lba"] * SECTOR)
        raw = f.read(elen)
    hdr["entries_raw"] = raw
    hdr["entries"] = gpt_entries_parse(raw, hdr["num"], hdr["esize"])
    return hdr


# ---------------------------------------------------------------- 物理盘读写

class Disk:
    def __init__(self, disk_no, log):
        self.log = log
        self.disk_no = disk_no
        self.dev = rf"\\.\PhysicalDrive{disk_no}"
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k = self.k32
        k.CreateFileW.restype = ctypes.c_void_p
        k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                  wt.DWORD, wt.DWORD, ctypes.c_void_p]
        k.DeviceIoControl.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                      ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        k.DeviceIoControl.restype = wt.BOOL
        k.FindFirstVolumeW.restype = ctypes.c_void_p
        k.FindFirstVolumeW.argtypes = [wt.LPWSTR, wt.DWORD]
        k.FindNextVolumeW.restype = wt.BOOL
        k.FindNextVolumeW.argtypes = [ctypes.c_void_p, wt.LPWSTR, wt.DWORD]
        k.FindVolumeClose.argtypes = [ctypes.c_void_p]
        k.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        k.ReadFile.restype = wt.BOOL
        k.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        k.WriteFile.restype = wt.BOOL
        k.SetFilePointerEx.argtypes = [ctypes.c_void_p, ctypes.c_longlong, ctypes.c_void_p, wt.DWORD]
        k.SetFilePointerEx.restype = wt.BOOL
        k.GetFileSizeEx.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_longlong)]
        k.GetFileSizeEx.restype = wt.BOOL
        self.locked = []
        self.h = None
        self._lock_volumes()
        h = k.CreateFileW(self.dev, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                          None, OPEN_EXISTING, FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH, None)
        if not h or h == ctypes.c_void_p(-1).value:
            err = ctypes.get_last_error()
            self.close()
            raise RuntimeError(f"打开 {self.dev} 失败 err={err}（需要管理员权限）")
        self.h = h
        size = ctypes.c_longlong(0)
        ret = wt.DWORD(0)
        if not k.DeviceIoControl(h, IOCTL_DISK_GET_LENGTH_INFO, None, 0,
                                 ctypes.byref(size), ctypes.sizeof(size), ctypes.byref(ret), None):
            self.close()
            raise RuntimeError(f"获取磁盘大小失败 err={ctypes.get_last_error()}")
        self.size = size.value
        self._rw_buf = ctypes.create_string_buffer(CHUNK + 4096)
        self._rw_addr = (ctypes.addressof(self._rw_buf) + 4095) & ~4095
        log(f"打开 {self.dev} 大小 {self.size / 1048576:.0f}MB")

    def _lock_volumes(self):
        k = self.k32
        buf = ctypes.create_unicode_buffer(1024)
        hfind = k.FindFirstVolumeW(buf, 1024)
        if not hfind or hfind == ctypes.c_void_p(-1).value:
            return
        while True:
            vol = buf.value.rstrip("\\")
            if vol:
                hv = k.CreateFileW(vol, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                   None, OPEN_EXISTING, 0, None)
                if hv and hv != ctypes.c_void_p(-1).value:
                    exts = VOLUME_DISK_EXTENTS()
                    ret = wt.DWORD(0)
                    ok = k.DeviceIoControl(hv, IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, None, 0,
                                           ctypes.byref(exts), ctypes.sizeof(exts), ctypes.byref(ret), None)
                    disks = [exts.Extents[i].DiskNumber for i in range(exts.NumberOfDiskExtents)] if ok else []
                    if self.disk_no in disks:
                        ok_lock = k.DeviceIoControl(hv, FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
                        err_lock = ctypes.get_last_error()
                        ok_dis = k.DeviceIoControl(hv, FSCTL_DISMOUNT_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
                        err_dis = ctypes.get_last_error()
                        self.log(f"卷 {vol}（磁盘 {disks}）：lock={ok_lock}(err {err_lock}) dismount={ok_dis}(err {err_dis})")
                        self.locked.append(hv)
                    else:
                        k.CloseHandle(hv)
                else:
                    self.log(f"打开卷 {vol} 失败 err={ctypes.get_last_error()}")
            if not k.FindNextVolumeW(hfind, buf, 1024):
                break
        k.FindVolumeClose(hfind)
        self.log(f"锁定 {self.locked.__len__()} 个卷")

    def read(self, offset, length):
        if offset % SECTOR or length % SECTOR:
            raise ValueError("非对齐读取")
        remain = length
        out = bytearray()
        pos = offset
        while remain > 0:
            n = min(CHUNK, remain)
            if not self.k32.SetFilePointerEx(self.h, pos, None, 0):
                raise RuntimeError(f"seek 失败 err={ctypes.get_last_error()}")
            got = wt.DWORD(0)
            ok = self.k32.ReadFile(self.h, ctypes.c_void_p(self._rw_addr), n, ctypes.byref(got), None)
            if not ok:
                raise RuntimeError(f"ReadFile 失败 offset={pos} err={ctypes.get_last_error()}")
            if got.value == 0:
                break
            out += ctypes.string_at(self._rw_addr, got.value)
            pos += got.value
            remain -= got.value
        return bytes(out)

    def write(self, offset, data):
        if offset % SECTOR:
            raise ValueError("非对齐写入")
        if len(data) % SECTOR:
            data = data + b"\0" * (SECTOR - len(data) % SECTOR)
        remain = len(data)
        pos = offset
        view = memoryview(data)
        while remain > 0:
            n = min(CHUNK, remain)
            chunk = view[len(data) - remain:len(data) - remain + n]
            ctypes.memmove(self._rw_addr, bytes(chunk), n)
            if not self.k32.SetFilePointerEx(self.h, pos, None, 0):
                raise RuntimeError(f"seek 失败 err={ctypes.get_last_error()}")
            w = wt.DWORD(0)
            ok = self.k32.WriteFile(self.h, ctypes.c_void_p(self._rw_addr), n, ctypes.byref(w), None)
            if not ok or w.value != n:
                raise RuntimeError(f"WriteFile 失败 offset={pos} ok={ok} written={w.value} err={ctypes.get_last_error()}")
            pos += n
            remain -= n

    def close(self):
        k = self.k32
        if self.h:
            k.CloseHandle(self.h)
            self.h = None
        for hv in self.locked:
            try:
                ret = wt.DWORD(0)
                k.DeviceIoControl(hv, FSCTL_UNLOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
            except Exception:
                pass
            k.CloseHandle(hv)
        self.locked = []


# ---------------------------------------------------------------- 同步逻辑

def progress_writer(path):
    state = {"t": 0.0}
    def put(text, force=False):
        if not path:
            return
        now = time.time()
        if not force and now - state["t"] < 0.4:
            return
        state["t"] = now
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text + "\n")
        except OSError:
            pass
    return put


def read_target_gpt(disk):
    hb = disk.read(SECTOR, SECTOR)
    prim = gpt_header_parse(hb)
    if prim is None:
        return None, None, None, None
    elen = ((prim["num"] * prim["esize"] + SECTOR - 1) // SECTOR) * SECTOR
    try:
        praw = disk.read(prim["ent_lba"] * SECTOR, elen)
    except Exception:
        praw = b""
    total_sectors = disk.size // SECTOR
    b_header = None
    b_raw = None
    try:
        bh = disk.read((total_sectors - 1) * SECTOR, SECTOR)
        b_header = gpt_header_parse(bh)
        if b_header is not None:
            blen = ((b_header["num"] * b_header["esize"] + SECTOR - 1) // SECTOR) * SECTOR
            b_raw = disk.read(b_header["ent_lba"] * SECTOR, blen)
    except Exception:
        b_header = None
        b_raw = None
    return prim, praw, b_header, b_raw


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="out/mac2go.img")
    ap.add_argument("--disk", type=int, default=1)
    ap.add_argument("--full", action="store_true", help="整盘重写（会抹掉共享分区 p3）")
    ap.add_argument("--log", default=None)
    ap.add_argument("--progress", default=None)
    args = ap.parse_args()

    if args.log:
        open(args.log, "w", encoding="utf-8").close()
    log = make_logger(args.log)
    progress = progress_writer(args.progress)
    t0 = time.time()
    ok_all = False
    summary = ""
    disk = None
    try:
        img = args.image
        img_size = os.path.getsize(img)
        ig = read_image_gpt(img)
        img_parts = [e for e in ig["entries"] if e is not None]
        if not img_parts:
            raise RuntimeError("镜像没有分区")
        log(f"镜像 {img} 大小 {img_size / 1048576:.0f}MB，分区：" +
            ", ".join(f"{p['name']}({p['first']}..{p['last']})" for p in img_parts))

        disk = Disk(args.disk, log)
        prim, praw, bhead, braw = read_target_gpt(disk)
        if prim is None and not args.full:
            raise RuntimeError("目标盘没有有效 GPT；如确认是空盘/可清空盘，请加 --full")
        if prim is not None:
            tparts = [e for e in gpt_entries_parse(praw, prim["num"], prim["esize"]) if e is not None]
            log("目标盘主 GPT 分区：" +
                (", ".join(f"{p['name']}({p['first']}..{p['last']})" for p in tparts) or "（空）"))
            if bhead is not None and braw is not None:
                tbparts = [e for e in gpt_entries_parse(braw, bhead["num"], bhead["esize"]) if e is not None]
                log("目标盘备份 GPT 分区：" +
                    (", ".join(f"{p['name']}({p['first']}..{p['last']})" for p in tbparts) or "（空）"))
            else:
                tbparts = []
        else:
            tparts, tbparts = [], []

        can_incr = False
        if not args.full and prim is not None and prim["crc_ok"] and prim["esize"] == ig["esize"] and prim["num"] == ig["num"]:
            # 镜像里的每个分区都必须在目标盘（主或备份 GPT）里找到起止扇区相同的项
            pool = {(p["first"], p["last"]) for p in tparts} | {(p["first"], p["last"]) for p in tbparts}
            can_incr = all((p["first"], p["last"]) in pool for p in img_parts)

        if args.full or not can_incr:
            if not args.full:
                raise RuntimeError("目标盘分区布局与镜像不一致；如确认要整盘重写（会抹掉共享分区），请加 --full")
            log("整盘写入模式（覆盖前 10GB 镜像范围）")
            size = img_size
            done = 0
            with open(img, "rb") as f:
                while True:
                    data = f.read(CHUNK)
                    if not data:
                        break
                    disk.write(done, data)
                    done += len(data)
                    dt = max(time.time() - t0, 0.001)
                    progress(f"{done / size * 100:.1f}% {done / 1048576:.0f}/{size / 1048576:.0f}MB {done / 1048576 / dt:.1f}MB/s")
            ok_all = True
            summary = f"DONE 整盘写入 {size / 1048576:.0f}MB in {time.time() - t0:.0f}s"
        else:
            # ---- 1. 合并 GPT：镜像的 p1/p2 项 + 目标盘保留的额外分区（主 GPT 丢失则取备份 GPT）
            num, esize = prim["num"], prim["esize"]
            slots = [b"\0" * esize] * num
            img_ranges = set()
            for p in img_parts:
                if p["i"] >= num:
                    raise RuntimeError("镜像分区项超出 GPT 表容量")
                slots[p["i"]] = p["raw"]
                img_ranges.add((p["first"], p["last"]))
            extras = []
            seen_ranges = set()
            for p in list(tparts) + list(tbparts):
                key = (p["first"], p["last"])
                if key in img_ranges or key in seen_ranges:
                    continue
                if p["first"] * SECTOR < img_size:  # 与镜像数据区重叠的旧项丢弃
                    continue
                seen_ranges.add(key)
                extras.append(p)
            for p in extras:
                free = next((i for i in range(num) if slots[i] == b"\0" * esize), None)
                if free is None:
                    raise RuntimeError("GPT 分区项已满，无法保留额外分区")
                slots[free] = p["raw"]
            new_entries = b"".join(slots)
            log("保留的额外分区：" + (", ".join(f"{p['name']}({p['first']}..{p['last']})" for p in extras) or "无"))

            # 写主 GPT
            if new_entries != praw or not prim["crc_ok"]:
                new_hdr = gpt_header_build(prim["raw"], prim["hsize"], new_entries,
                                           prim["ent_lba"], num, esize,
                                           my_lba=prim["my_lba"], alt_lba=prim["alt_lba"],
                                           disk_guid=prim["disk_guid"],
                                           first_usable=prim["first_usable"], last_usable=prim["last_usable"])
                disk.write(prim["ent_lba"] * SECTOR, new_entries)
                disk.write(SECTOR, new_hdr)
                log("主 GPT 已更新（p1/p2 分区项来自镜像，PARTUUID 已同步）")
            else:
                log("主 GPT 无需修改")
            # 写备份 GPT（盘尾）
            total_sectors = disk.size // SECTOR
            b_ent_lba = total_sectors - 33
            backup_valid = bhead is not None and braw is not None and bhead["crc_ok"]
            if backup_valid and braw == new_entries and bhead["ent_lba"] == b_ent_lba:
                log("备份 GPT 无需修改")
            else:
                base_raw = bhead["raw"] if backup_valid else prim["raw"]
                b_hsize = bhead["hsize"] if backup_valid else prim["hsize"]
                bhdr = gpt_header_build(base_raw, b_hsize, new_entries, b_ent_lba, num, esize,
                                        my_lba=total_sectors - 1, alt_lba=1,
                                        disk_guid=prim["disk_guid"],
                                        first_usable=prim["first_usable"], last_usable=prim["last_usable"])
                disk.write(b_ent_lba * SECTOR, new_entries)
                disk.write((total_sectors - 1) * SECTOR, bhdr)
                log("备份 GPT 已更新")

            # ---- 2. 内容对比同步：只写不同的 1MiB 块
            ranges = [(p["first"] * SECTOR, (p["last"] - p["first"] + 1) * SECTOR) for p in img_parts]
            total = sum(ln for _, ln in ranges)
            scanned = 0
            written = 0
            log(f"开始对比 p1/p2 数据区 {total / 1048576:.0f}MB（只写变化块）")
            with open(img, "rb", buffering=0) as f:
                for start, length in ranges:
                    off = start
                    end = start + length
                    while off < end:
                        n = min(CHUNK, end - off)
                        f.seek(off)
                        data = f.read(n)
                        if len(data) != n:
                            raise RuntimeError("读取镜像失败")
                        cur = disk.read(off, n)
                        if cur != data:
                            for s in range(0, n, SUB):
                                a = data[s:s + SUB]
                                if cur[s:s + SUB] != a:
                                    disk.write(off + s, a)
                                    written += len(a)
                        scanned += n
                        off += n
                        dt = max(time.time() - t0, 0.001)
                        saved = (scanned - written) / max(scanned, 1) * 100
                        progress(f"{scanned / total * 100:.1f}% 扫描 {scanned / 1048576:.0f}/{total / 1048576:.0f}MB "
                                 f"已写 {written / 1048576:.1f}MB 省 {saved:.1f}%")
            ok_all = True
            summary = (f"DONE 增量完成：扫描 {total / 1048576:.0f}MB，写入 {written / 1048576:.1f}MB"
                       f"（省 {(total - written) / max(total, 1) * 100:.1f}%），用时 {time.time() - t0:.0f}s")
        log(summary)
    except Exception as exc:
        summary = f"ERROR {exc}"
        log(summary)
    finally:
        if disk is not None:
            disk.close()
        progress(summary, force=True)
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
