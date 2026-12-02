#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
efi2img - Pack a single .efi file into a Ventoy-bootable ESP disk image.

The output is layout-compatible with Ventoy's official `espack` tool:

    LBA 0        protective MBR (0xEE)  /  real MBR (0xEF, with -m)
    LBA 1        primary GPT header
    LBA 2..33    primary GPT partition table (128 entries)
    LBA 34..63   zero padding (partition aligned to 64 sectors / 32 KiB)
    LBA 64..     FAT16 ESP partition, containing  \EFI\BOOT\BOOTX64.EFI
    last 40      backup GPT (7 zero + 32 entries + 1 header), GPT mode only
    last 8       zero sectors, MBR mode only

Pure Python 3.6+, no third-party packages, no root, no mkfs/dd/mtools.
"""

import argparse
import datetime
import os
import struct
import sys
import tempfile
import uuid
import zlib

SECTOR = 512
PART_LBA = 64                 # ESP partition starts here in every espack image
GPT_PRE_SECTORS = 40          # 7 zero + 32 partition entries + 1 backup header
MBR_TAIL_SECTORS = 8          # MBR_APPEND_SECTOR in espack
ROOT_ENTRIES = 512            # FAT16 fixed root directory
ROOT_DIR_SECTORS = ROOT_ENTRIES * 32 // SECTOR
RESERVED_SECTORS = 1
NUM_FATS = 2
MIN_FAT16_CLUSTERS = 4085
MAX_FAT16_CLUSTERS = 65524
VOL_LABEL_DEFAULT = "ESP"
ESP_GUID = uuid.UUID("c12a7328-f81f-11d2-ba4b-00a0c93ec93b")
VERSION = "1.0"

ARCH_FILES = {
    "x64":  "BOOTX64.EFI",
    "ia32": "BOOTIA32.EFI",
    "aa64": "BOOTAA64.EFI",
    "arm":  "BOOTARM.EFI",
}
_83_OK = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$%'-@~`!(){}^#&")


def fail(msg):
    raise SystemExit("efi2img: error: " + msg)


def crc32(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def align_up(n, a):
    return (n + a - 1) // a * a


# ---------------------------------------------------------------------------
# 8.3 short names and DOS timestamps
# ---------------------------------------------------------------------------

def to_83(filename):
    """Convert e.g. 'BOOTX64.EFI' into the 11-byte on-disk form b'BOOTX64EFI'."""
    name = os.path.basename(filename).upper()
    if "." in name:
        base, ext = name.rsplit(".", 1)
    else:
        base, ext = name, ""
    if not base or len(base) > 8 or len(ext) > 3:
        fail("filename %r does not fit FAT 8.3 (max 8 chars before '.', 3 after)" % filename)
    if any(c not in _83_OK for c in base + ext):
        fail("filename %r contains characters not allowed in a FAT 8.3 name" % filename)
    return (base.ljust(8) + ext.ljust(3)).encode("ascii")


def pretty_83(name11):
    """Turn b'BOOTX64 EFI' back into the readable 'BOOTX64.EFI'."""
    base = name11[:8].rstrip()
    ext = name11[8:].rstrip()
    return base + ("." + ext if ext else "")


def normalize_label(label):
    s = "".join(c for c in label.upper() if c in _83_OK or c == " ")
    s = s.strip()[:11]
    if not s:
        s = VOL_LABEL_DEFAULT
    return s.ljust(11).encode("ascii")


def dos_stamp(now=None):
    now = now or datetime.datetime.now()
    year = max(1980, min(2107, now.year))
    date = ((year - 1980) << 9) | (now.month << 5) | now.day
    time = (now.hour << 11) | (now.minute << 5) | (now.second // 2)
    return time, date


def dir_entry(name11, attr, cluster, size, stamp):
    """One 32-byte FAT directory entry."""
    time, date = stamp
    e = bytearray(32)
    e[0:11] = name11
    e[11] = attr
    struct.pack_into("<H", e, 14, time)            # create time
    struct.pack_into("<H", e, 16, date)            # create date
    struct.pack_into("<H", e, 18, date)            # last access date
    struct.pack_into("<H", e, 20, (cluster >> 16) & 0xFFFF)
    struct.pack_into("<H", e, 22, time)            # write time
    struct.pack_into("<H", e, 24, date)            # write date
    struct.pack_into("<H", e, 26, cluster & 0xFFFF)
    struct.pack_into("<I", e, 28, size & 0xFFFFFFFF)
    return bytes(e)


# ---------------------------------------------------------------------------
# Partition tables
# ---------------------------------------------------------------------------

def chs_word(sector_id, n_heads, n_sectors=63):
    """Pack (head, sector, cylinder) into the two CHS bytes of an MBR entry."""
    cyl = min(1023, sector_id // (n_sectors * n_heads))
    head = (sector_id // n_sectors) % n_heads
    sec = sector_id % n_sectors + 1
    return head, ((cyl << 6) | (sec & 0x3F)) & 0xFFFF, cyl


def build_mbr(disksectors, partsectors, protective):
    """Return a 512-byte MBR, protective (GPT) or real (0xEF ESP)."""
    m = bytearray(SECTOR)
    # 4-byte disk signature at 0x1B8, same location espack uses
    m[0x1B8:0x1BC] = os.urandom(4)
    if protective:
        e = bytearray(16)
        e[0] = 0x00
        e[1] = 0
        struct.pack_into("<H", e, 2, 1)            # start CHS 0/0/1
        e[4] = 0xEE
        e[5] = 254
        struct.pack_into("<H", e, 6, 0xFFFF)       # end CHS 1023/254/63
        struct.pack_into("<I", e, 8, 1)
        struct.pack_into("<I", e, 12, min(disksectors - 1, 0xFFFFFFFF))
        m[446:462] = e
    else:
        n_heads = 8
        while disksectors // 63 // n_heads > 1024:
            n_heads *= 2
            if n_heads >= 255:
                n_heads = 255
                break
        e = bytearray(16)
        e[0] = 0x80
        sh, sw, _ = chs_word(PART_LBA, n_heads)
        eh, ew, _ = chs_word(PART_LBA + partsectors - 1, n_heads)
        e[1] = sh
        struct.pack_into("<H", e, 2, sw)
        e[4] = 0xEF
        e[5] = eh
        struct.pack_into("<H", e, 6, ew)
        struct.pack_into("<I", e, 8, PART_LBA)
        struct.pack_into("<I", e, 12, partsectors)
        m[446:462] = e
    m[510] = 0x55
    m[511] = 0xAA
    return bytes(m)


def gpt_tables(disksectors, partsectors, label11):
    """Return (primary header, partition table, backup header)."""
    parttbl = bytearray(128 * 128)
    entry = bytearray(128)
    entry[0:16] = ESP_GUID.bytes_le
    entry[16:32] = uuid.uuid4().bytes_le
    struct.pack_into("<Q", entry, 32, PART_LBA)
    struct.pack_into("<Q", entry, 40, PART_LBA + partsectors - 1)
    struct.pack_into("<Q", entry, 48, 0)
    name = label11.decode("ascii").rstrip().encode("utf-16-le")[:72]
    entry[56:56 + len(name)] = name
    parttbl[0:128] = entry

    head = bytearray(SECTOR)
    head[0:8] = b"EFI PART"
    head[8:12] = b"\x00\x00\x01\x00"               # version 1.0
    struct.pack_into("<I", head, 12, 92)            # header length
    struct.pack_into("<I", head, 16, 0)             # CRC (filled later)
    struct.pack_into("<Q", head, 24, 1)             # primary header LBA
    struct.pack_into("<Q", head, 32, disksectors - 1)
    struct.pack_into("<Q", head, 40, 34)            # first usable LBA
    struct.pack_into("<Q", head, 48, disksectors - 34)
    head[56:72] = uuid.uuid4().bytes_le             # disk GUID
    struct.pack_into("<Q", head, 72, 2)             # partition table LBA
    struct.pack_into("<I", head, 80, 128)
    struct.pack_into("<I", head, 84, 128)
    struct.pack_into("<I", head, 88, crc32(parttbl))
    struct.pack_into("<I", head, 16, crc32(head[:92]))

    backup = bytearray(head)
    struct.pack_into("<Q", backup, 24, disksectors - 1)
    struct.pack_into("<Q", backup, 32, 1)
    struct.pack_into("<Q", backup, 72, disksectors - 33)
    struct.pack_into("<I", backup, 16, 0)
    struct.pack_into("<I", backup, 16, crc32(backup[:92]))
    return bytes(head), bytes(parttbl), bytes(backup)


# ---------------------------------------------------------------------------
# FAT16 volume
# ---------------------------------------------------------------------------

def fat16_geometry(partsectors):
    """Pick sectors-per-cluster and FAT size so the volume is a legal FAT16."""
    chosen = None
    for spc in (1, 2, 4, 8, 16, 32, 64):
        fatsz = 1
        for _ in range(64):
            data_sectors = partsectors - RESERVED_SECTORS - NUM_FATS * fatsz - ROOT_DIR_SECTORS
            if data_sectors <= 0:
                break
            clusters = data_sectors // spc
            need = ((clusters + 2) * 2 + SECTOR - 1) // SECTOR
            if need <= fatsz:
                if MIN_FAT16_CLUSTERS <= clusters <= MAX_FAT16_CLUSTERS:
                    chosen = (spc, fatsz, clusters, data_sectors)
                break
            fatsz = need
        if chosen:
            break
    if not chosen:
        fail("input is too large for a FAT16 ESP (limit ~2 GiB); split the file or use espack")
    return chosen


def build_fat16(partsectors, label11, name83, payload, volid):
    """Return (bytes_of_partition_start, info_dict).

    The returned bytes cover DBR + FAT1 + FAT2 + root dir + clusters 2..N,
    all contiguous. Unused trailing clusters are left as sparse zero bytes.
    """
    spc, fatsz, clusters, data_sectors = fat16_geometry(partsectors)
    cluster_size = spc * SECTOR
    data_start = RESERVED_SECTORS + NUM_FATS * fatsz + ROOT_DIR_SECTORS

    # ---- DBR / BPB -------------------------------------------------------
    dbr = bytearray(SECTOR)
    dbr[0:3] = b"\xEB\x3C\x90"
    dbr[3:11] = b"EFI2IMG "
    struct.pack_into("<H", dbr, 11, SECTOR)         # bytes per sector
    dbr[13] = spc                                   # sectors per cluster
    struct.pack_into("<H", dbr, 14, RESERVED_SECTORS)
    dbr[16] = NUM_FATS
    struct.pack_into("<H", dbr, 17, ROOT_ENTRIES)
    if partsectors <= 0xFFFF:
        struct.pack_into("<H", dbr, 19, partsectors)
        struct.pack_into("<I", dbr, 32, 0)
    else:
        struct.pack_into("<H", dbr, 19, 0)
        struct.pack_into("<I", dbr, 32, partsectors)
    dbr[21] = 0xF8                                  # media
    struct.pack_into("<H", dbr, 22, fatsz)          # FAT size in sectors
    struct.pack_into("<H", dbr, 24, 63)             # sectors per track
    struct.pack_into("<H", dbr, 26, 255)            # number of heads
    struct.pack_into("<I", dbr, 28, PART_LBA)       # hidden sectors
    dbr[36] = 0x80                                  # drive number
    dbr[38] = 0x29                                  # extended boot signature
    struct.pack_into("<I", dbr, 39, volid)
    dbr[43:54] = label11
    dbr[54:62] = b"FAT16   "
    dbr[510:512] = b"\x55\xAA"

    # ---- cluster allocation ---------------------------------------------
    n_file_clusters = max(1, align_up(len(payload), cluster_size) // cluster_size)
    first_file_cluster = 4                          # 2 = \EFI, 3 = \EFI\BOOT
    last_file_cluster = first_file_cluster + n_file_clusters - 1
    if last_file_cluster > clusters + 1:
        fail("internal error: not enough clusters for the payload")

    fat = bytearray(fatsz * SECTOR)
    struct.pack_into("<H", fat, 0, 0xFFF8)          # FAT[0]: media descriptor
    struct.pack_into("<H", fat, 1 * 2, 0xFFFF)      # FAT[1]: reserved
    # \EFI and \EFI\BOOT are one cluster each and must terminate their own chains.
    for c in (2, 3):
        struct.pack_into("<H", fat, c * 2, 0xFFFF)
    # The EFI file owns clusters 4..last_file_cluster.
    for c in range(first_file_cluster, last_file_cluster):
        struct.pack_into("<H", fat, c * 2, c + 1)
    struct.pack_into("<H", fat, last_file_cluster * 2, 0xFFFF)

    # ---- directory entries ----------------------------------------------
    stamp = dos_stamp()
    root = bytearray(ROOT_DIR_SECTORS * SECTOR)
    root[0:32] = dir_entry(label11, 0x08, 0, 0, stamp)          # volume label
    root[32:64] = dir_entry(b"EFI        ", 0x10, 2, 0, stamp)   # \EFI

    efi_dir = bytearray(cluster_size)
    efi_dir[0:32] = dir_entry(b".          ", 0x10, 2, 0, stamp)
    efi_dir[32:64] = dir_entry(b"..         ", 0x10, 0, 0, stamp)
    efi_dir[64:96] = dir_entry(b"BOOT       ", 0x10, 3, 0, stamp)

    boot_dir = bytearray(cluster_size)
    boot_dir[0:32] = dir_entry(b".          ", 0x10, 3, 0, stamp)
    boot_dir[32:64] = dir_entry(b"..         ", 0x10, 2, 0, stamp)
    boot_dir[64:96] = dir_entry(name83, 0x20, first_file_cluster, len(payload), stamp)

    # ---- assemble contiguous prefix -------------------------------------
    out = bytearray()
    out += dbr
    out += fat
    out += fat
    out += root
    out += efi_dir
    out += boot_dir
    out += payload
    pad = n_file_clusters * cluster_size - len(payload)
    if pad:
        out += b"\x00" * pad

    info = {
        "spc": spc, "fatsz": fatsz, "clusters": clusters,
        "cluster_size": cluster_size, "data_start": data_start,
        "first_file_cluster": first_file_cluster,
        "n_file_clusters": n_file_clusters,
        "name83": name83, "size": len(payload),
    }
    return bytes(out), info


# ---------------------------------------------------------------------------
# Whole image
# ---------------------------------------------------------------------------

def calc_part_size(payload_len, extra_mb):
    """Mirror espack's calc_part_size(): 64 KiB granularity + headroom."""
    size = align_up(payload_len, 64 * 1024)
    size += 2 * 64 * 1024                    # two directories
    size = align_up(size, 64 * 1024)
    if size < 5 * 1024 * 1024:              # FAT16 minimum
        size = 5 * 1024 * 1024
    mb = size // (1024 * 1024)
    size += (1024 * 1024) if mb <= 512 else (2 * 1024 * 1024)
    size += max(0, extra_mb) * 1024 * 1024
    return size


def build_image(out_path, payload, name83, label11, style, extra_mb):
    partsize = calc_part_size(len(payload), extra_mb)
    partsectors = partsize // SECTOR
    gpt = style == "gpt"
    tail = GPT_PRE_SECTORS if gpt else MBR_TAIL_SECTORS
    disksectors = PART_LBA + partsectors + tail
    disksize = disksectors * SECTOR

    prefix, finfo = build_fat16(partsectors, label11, name83, payload,
                                struct.unpack("<I", os.urandom(4))[0])

    if len(prefix) > partsize:
        fail("internal error: FAT content exceeds partition size")

    mbr = build_mbr(disksectors, partsectors, protective=gpt)
    if gpt:
        head, parttbl, backup = gpt_tables(disksectors, partsectors, label11)

    with open(out_path, "wb") as f:
        f.write(mbr)
        if gpt:
            f.write(head)
            f.write(parttbl)
        f.seek(PART_LBA * SECTOR)
        f.write(prefix)
        if gpt:
            tail_off = (PART_LBA + partsectors) * SECTOR
            f.seek(tail_off + 7 * SECTOR)
            f.write(parttbl)
            f.seek(tail_off + 39 * SECTOR)
            f.write(backup)
        f.truncate(disksize)

    return {
        "path": out_path, "disksize": disksize, "disksectors": disksectors,
        "partsize": partsize, "partsectors": partsectors, "style": style,
        "label": label11.decode("ascii").rstrip(),
        "name": name83.decode("ascii").rstrip(),
        "fat": finfo,
    }


# ---------------------------------------------------------------------------
# Reader / verifier (used by --info and --selftest)
# ---------------------------------------------------------------------------

def gpt_head_crc_ok(head):
    """Verify a GPT header's own CRC (only the 4-byte CRC field is zeroed)."""
    tmp = head[:16] + b"\x00\x00\x00\x00" + head[20:92]
    return crc32(tmp) == struct.unpack_from("<I", head, 16)[0]


def read_dirent(buf, off):
    e = buf[off:off + 32]
    if len(e) < 32 or e[0] == 0x00:
        return None
    if e[0] == 0xE5:
        return "deleted"
    cluster = struct.unpack_from("<H", e, 20)[0] << 16 | struct.unpack_from("<H", e, 26)[0]
    size = struct.unpack_from("<I", e, 28)[0]
    return {
        "name": e[0:11].decode("ascii", "replace"), "attr": e[11],
        "cluster": cluster, "size": size,
    }


def inspect_image(path):
    with open(path, "rb") as f:
        blob = f.read()
    if len(blob) < SECTOR:
        fail("not a disk image: %s" % path)
    mbr = blob[:SECTOR]
    if mbr[510:512] != b"\x55\xAA":
        fail("missing MBR signature")
    ptype = mbr[446 + 4]
    style = "GPT" if ptype == 0xEE else ("MBR" if ptype == 0xEF else "unknown(0x%02X)" % ptype)

    result = {"style": style, "disksize": len(blob), "disksectors": len(blob) // SECTOR}
    if ptype == 0xEE:
        head = blob[SECTOR:2 * SECTOR]
        if head[0:8] != b"EFI PART":
            fail("bad primary GPT signature")
        if not gpt_head_crc_ok(head):
            fail("primary GPT header CRC mismatch")
        tbl = blob[2 * SECTOR:34 * SECTOR]
        if crc32(tbl) != struct.unpack_from("<I", head, 88)[0]:
            fail("GPT partition table CRC mismatch")
        start = struct.unpack_from("<Q", tbl, 32)[0]
        last = struct.unpack_from("<Q", tbl, 40)[0]
        result["gpt_part_lba"] = start
        result["gpt_last_lba"] = last
        backup_head = blob[-SECTOR:]
        if backup_head[0:8] != b"EFI PART":
            fail("bad backup GPT signature")
        if not gpt_head_crc_ok(backup_head):
            fail("backup GPT header CRC mismatch")
    else:
        start = struct.unpack_from("<I", mbr, 446 + 8)[0]
        result["mbr_part_lba"] = start

    part = blob[start * SECTOR:]
    dbr = part[:SECTOR]
    if dbr[510:512] != b"\x55\xAA":
        fail("missing FAT boot sector signature")
    bps = struct.unpack_from("<H", dbr, 11)[0]
    spc = dbr[13]
    reserved = struct.unpack_from("<H", dbr, 14)[0]
    nfats = dbr[16]
    rootent = struct.unpack_from("<H", dbr, 17)[0]
    tot16 = struct.unpack_from("<H", dbr, 19)[0]
    tot32 = struct.unpack_from("<I", dbr, 32)[0]
    fatsz = struct.unpack_from("<H", dbr, 22)[0]
    hidden = struct.unpack_from("<I", dbr, 28)[0]
    partsectors = tot16 or tot32
    if bps != SECTOR or nfats != NUM_FATS or reserved != RESERVED_SECTORS:
        fail("unexpected FAT geometry")
    root_sectors = rootent * 32 // SECTOR
    data_start = reserved + nfats * fatsz + root_sectors
    cluster_size = spc * SECTOR

    result.update({
        "part_lba": start, "part_sectors": partsectors, "part_size": partsectors * SECTOR,
        "label": dbr[43:54].decode("ascii").rstrip(), "fstype": dbr[54:62].decode("ascii").rstrip(),
        "bps": bps, "spc": spc, "fatsz": fatsz, "hidden": hidden,
        "volid": "0x%08X" % struct.unpack_from("<I", dbr, 39)[0],
        "data_start": data_start, "cluster_size": cluster_size,
    })

    fat = part[reserved * SECTOR:(reserved + fatsz) * SECTOR]
    root = part[(reserved + nfats * fatsz) * SECTOR:data_start * SECTOR]

    def cluster_off(c):
        return (data_start + (c - 2) * spc) * SECTOR

    def cluster_bytes(c):
        return part[cluster_off(c):cluster_off(c) + cluster_size]

    def list_dir(c):
        return cluster_bytes(c)

    def fat_eof(c):
        return struct.unpack_from("<H", fat, c * 2)[0] >= 0xFFF8

    root_e = read_dirent(root, 32)      # \EFI is the 2nd entry (0 = volume label)
    if not root_e or root_e["name"].strip() != "EFI" or not (root_e["attr"] & 0x10):
        fail("\\EFI directory entry not found")
    if not fat_eof(root_e["cluster"]):
        fail("\\EFI directory cluster is not terminated (broken FAT chain)")
    efi = list_dir(root_e["cluster"])
    boot_e = read_dirent(efi, 64)
    if not boot_e or boot_e["name"].strip() != "BOOT" or not (boot_e["attr"] & 0x10):
        fail("\\EFI\\BOOT directory entry not found")
    if not fat_eof(boot_e["cluster"]):
        fail("\\EFI\\BOOT directory cluster is not terminated (broken FAT chain)")
    boot = list_dir(boot_e["cluster"])
    file_e = read_dirent(boot, 64)
    if not file_e or not (file_e["attr"] & 0x20):
        fail("EFI file entry not found under \\EFI\\BOOT")

    # walk the FAT16 chain
    data = bytearray()
    c = file_e["cluster"]
    seen = set()
    while 2 <= c < 0xFFF0 and c not in seen:
        seen.add(c)
        data += cluster_bytes(c)
        c = struct.unpack_from("<H", fat, c * 2)[0]
    chain_len = len(seen)
    if chain_len * cluster_size < file_e["size"] or (chain_len - 1) * cluster_size >= file_e["size"]:
        fail("file cluster chain length does not match the file size")
    data = bytes(data[:file_e["size"]])
    result["files"] = [{
        "name": pretty_83(file_e["name"]), "name83": file_e["name"],
        "size": file_e["size"], "cluster": file_e["cluster"], "data": data,
    }]
    return result


def print_info(i, verbose=True):
    print("  partition style : %s" % i["style"])
    print("  image size      : %d bytes (%d sectors)" % (i["disksize"], i["disksectors"]))
    print("  ESP partition   : LBA %d, %d sectors (%d bytes)" %
          (i["part_lba"], i["part_sectors"], i["part_size"]))
    print("  volume label    : %s" % i["label"])
    print("  filesystem      : %s, %d bytes/sector, %d sector(s)/cluster, FAT size %d sectors" %
          (i["fstype"], i["bps"], i["spc"], i["fatsz"]))
    print("  hidden sectors  : %d   volume id: %s" % (i["hidden"], i["volid"]))
    for f in i["files"]:
        print("  file            : \\EFI\\BOOT\\%s  (%d bytes, first cluster %d, 8.3: %s)" %
              (f["name"], f["size"], f["cluster"], f["name83"]))
    if verbose and i["style"] == "GPT":
        print("  GPT CRC         : primary header / partition table / backup header OK")


def selftest():
    payload = (b"MZ" + bytes(range(256)) * 97 + b"EFI2IMG-SELFTEST")[:25000]
    label = normalize_label("TESTESP")
    name = to_83("BOOTX64.EFI")
    tmp = os.path.join(tempfile.gettempdir(), "efi2img_selftest.img")
    try:
        for style in ("gpt", "mbr"):
            s = build_image(tmp, payload, name, label, style, 2)
            i = inspect_image(tmp)
            assert i["style"] == ("GPT" if style == "gpt" else "MBR"), "partition style"
            assert i["part_lba"] == PART_LBA, "partition LBA"
            assert i["fstype"] == "FAT16", "FAT type"
            assert len(i["files"]) == 1, "file count"
            assert i["files"][0]["data"] == payload, "payload round-trip"
            assert i["files"][0]["name"] == "BOOTX64.EFI", "8.3 name"
            assert i["files"][0]["name83"] == "BOOTX64 EFI", "on-disk 8.3 name"
            print("  [%s] OK  %d bytes image, payload %d bytes round-trip" %
                  (style.upper(), s["disksize"], len(payload)))
        return 0
    except AssertionError as e:
        print("  FAIL: %s" % e)
        return 1
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def guess_arch(path):
    s = os.path.basename(path).lower()
    if any(k in s for k in ("ia32", "x86_32", "i386", "x86-32")):
        return "ia32"
    if any(k in s for k in ("aa64", "aarch64", "arm64")):
        return "aa64"
    if "arm" in s:
        return "arm"
    return "x64"


def parse_size_mb(v):
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer number of MiB")
    if n < 0 or n > 4096:
        raise argparse.ArgumentTypeError("must be between 0 and 4096")
    return n


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="efi2img",
        description="Pack a single .efi into a Ventoy-bootable ESP disk image (espack-compatible).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  efi2img shell.efi                 -> shell.img\n"
            "  efi2img memtest.efi -o tools.img  -> tools.img\n"
            "  efi2img bootaa64.efi             -> BOOTAA64.EFI inside the image\n"
            "  efi2img -m shell.efi             -> MBR partition table instead of GPT\n"
            "  efi2img --info shell.img         -> verify an existing image\n"
            "  efi2img --selftest               -> self-check without any input file\n"
        ),
    )
    ap.add_argument("input", nargs="?", help="input .efi file")
    ap.add_argument("-o", "--output", help="output .img (default: input basename + .img)")
    ap.add_argument("-a", "--arch", choices=sorted(ARCH_FILES),
                    help="UEFI architecture, sets the BOOT*.EFI name (default: guessed from filename)")
    ap.add_argument("-n", "--name", help="custom 8.3 EFI filename, e.g. MEMTEST.EFI")
    ap.add_argument("-m", "--mbr", action="store_true",
                    help="use MBR partition table (0xEF) instead of the default GPT")
    ap.add_argument("-e", "--extra", type=parse_size_mb, default=2, metavar="MB",
                    help="extra free space in the ESP, MiB (default: 2)")
    ap.add_argument("-l", "--label", default=VOL_LABEL_DEFAULT,
                    help="FAT volume label / GPT partition name (default: ESP)")
    ap.add_argument("-q", "--quiet", action="store_true", help="suppress the summary")
    ap.add_argument("--info", metavar="FILE", help="inspect an existing image and exit")
    ap.add_argument("--selftest", action="store_true", help="run internal round-trip checks and exit")
    ap.add_argument("--version", action="version", version="efi2img " + VERSION)
    args = ap.parse_args(argv)

    if args.selftest:
        print("efi2img selftest:")
        return selftest()

    if args.info:
        if args.input:
            fail("do not combine --info with an input file")
        i = inspect_image(args.info)
        print("Image: %s" % args.info)
        print_info(i)
        return 0

    if not args.input:
        ap.print_help()
        return 1

    src = args.input
    if not os.path.isfile(src):
        fail("input file not found: %s" % src)
    with open(src, "rb") as f:
        payload = f.read()
    if not payload:
        fail("input file is empty: %s" % src)

    if args.output:
        out = args.output
    else:
        out = os.path.splitext(src)[0] + ".img"
    out = os.path.abspath(out)
    if os.path.abspath(src) == out:
        fail("output would overwrite the input file")
    parent = os.path.dirname(out)
    if parent and not os.path.isdir(parent):
        fail("output directory does not exist: %s" % parent)

    arch = args.arch or guess_arch(src)
    name = to_83(args.name) if args.name else to_83(ARCH_FILES[arch])
    label = normalize_label(args.label)

    existed = os.path.exists(out)
    s = build_image(out, payload, name, label, "mbr" if args.mbr else "gpt", args.extra)

    if not args.quiet:
        if existed:
            print("overwriting %s" % out)
        print("created %s" % out)
        print("  input      : %s (%d bytes)" % (src, len(payload)))
        print("  arch/name  : %s -> \\EFI\\BOOT\\%s" % (arch, ARCH_FILES[arch] if not args.name else args.name))
        print("  layout     : %s, ESP at LBA %d, FAT16, label %s" %
              (s["style"], PART_LBA, s["label"]))
        print("  size       : %d bytes (partition %d bytes)" % (s["disksize"], s["partsize"]))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, IOError) as e:
        fail(str(e))
