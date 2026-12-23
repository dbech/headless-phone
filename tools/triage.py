#!/usr/bin/env python3
"""Phase 0 hardware triage, non-destructive capture, and profile draft kit for headless-phone.

Auto-discovers adb and fastboot (PATH or Android SDK), inspects any connected
device(s), parses stock Android boot images (Header v0-v4, init_boot,
vendor_boot, vendor_kernel_boot, dtbo, including Google/GrapheneOS factory zips),
and optionally saves full read-only snapshots + a draft `device.env.draft`
under `build/triage/<id>/` without modifying the device.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Sequence

BOOT_MAGIC = b"ANDROID!"
VENDOR_BOOT_MAGIC = b"VNDRBOOT"
DTBO_MAGIC = 0xD7B7AB1E
AVB_MAGIC = b"AVB0"
AVB_FOOTER_MAGIC = b"AVBf"
AVB_FOOTER_SIZE = 64
BOOT_V3_PAGESIZE = 4096
VENDOR_RAMDISK_NAME_SIZE = 32
VENDOR_RAMDISK_BOARD_ID_WORDS = 16
VENDOR_RAMDISK_TYPES = {
    0: "none",
    1: "platform",
    2: "recovery",
    3: "dlkm",
}
GENERIC_HARDWARE_HINTS = frozenset({"android", "pixel", "qcom", "mtk", "exynos"})
QCOM_PARTITIONS = ("xbl", "abl", "aop")
QCOM_SOC_PREFIXES = ("sm", "sdm", "qcm", "sc", "qcs", "msm", "qcom")
QCOM_SOC_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])((?:SM|SDM|QCM|SC|QCS)[0-9]{4}|SDM[0-9]{3})(?:[^A-Za-z0-9]|$)",
    re.IGNORECASE,
)
QCOM_VARIANT_RE = re.compile(r"(?:^|[^A-Za-z0-9])(?:SM|SDM|QCM|QCS)_", re.IGNORECASE)

BOOT_IMAGE_FILENAMES = (
    "boot.img",
    "init_boot.img",
    "vendor_boot.img",
    "vendor_kernel_boot.img",
    "dtbo.img",
    "vbmeta.img",
)

TWO_PART_FASTBOOT_RE = re.compile(
    r"^(partition-size|partition-type|has-slot|slot-successful|slot-unbootable|"
    r"slot-retry-count|is-logical|logical-block-size|erase-block-size):([^:]+):(.*)$",
    re.IGNORECASE,
)

# Read-only ADB shell probes for --capture-profile (all tolerate SELinux EACCES gracefully).
ADB_CAPTURE_PROBES: tuple[tuple[str, str], ...] = (
    ("proc-cmdline.txt", "cat /proc/cmdline 2>&1 || true"),
    ("proc-bootconfig.txt", "cat /proc/bootconfig 2>&1 || true"),
    ("proc-version.txt", "cat /proc/version 2>&1 || true"),
    ("proc-modules.txt", "cat /proc/modules 2>&1 || lsmod 2>&1 || true"),
    ("proc-asound-cards.txt", "cat /proc/asound/cards 2>&1 || true"),
    (
        "block-devices.txt",
        "ls -la /dev/block/by-name /dev/block/bootdevice/by-name 2>&1 || true; "
        "echo '--- sys/class/block ---'; "
        "for u in /sys/class/block/*/uevent; do "
        "  [ -r \"$u\" ] || continue; "
        "  printf '=== %s ===\\n' \"$u\"; cat \"$u\" 2>/dev/null || true; "
        "done",
    ),
    (
        "sysfs-classes.txt",
        "for cls in udc typec power_supply drm video4linux net bluetooth; do "
        "  printf '=== /sys/class/%s ===\\n' \"$cls\"; "
        "  ls -la \"/sys/class/$cls\" 2>&1 || true; "
        "done; "
        "echo '=== power_supply knobs ==='; "
        "for p in /sys/class/power_supply/* /sys/devices/platform/google,charger; do "
        "  [ -d \"$p\" ] || continue; "
        "  printf '--- %s ---\\n' \"$p\"; "
        "  ls \"$p\" 2>/dev/null | grep -E 'charge|current|voltage|suspend|status|capacity|type' || true; "
        "done; "
        "echo '=== video4linux names ==='; "
        "for v in /sys/class/video4linux/video*/name; do "
        "  [ -r \"$v\" ] || continue; "
        "  printf '%s: %s\\n' \"$v\" \"$(cat \"$v\" 2>/dev/null || true)\"; "
        "done",
    ),
    (
        "vendor-modules.txt",
        "for d in /vendor/lib/modules /vendor_dlkm/lib/modules /system/lib/modules /system_dlkm/lib/modules; do "
        "  printf '=== %s ===\\n' \"$d\"; "
        "  ls -la \"$d\" 2>&1 || true; "
        "  for f in \"$d\"/modules.load*; do "
        "    [ -r \"$f\" ] || continue; "
        "    printf '--- %s ---\\n' \"$f\"; cat \"$f\" 2>/dev/null || true; "
        "  done; "
        "done",
    ),
)


def find_platform_tool(name: str) -> str | None:
    exe = f"{name}.exe" if platform.system() == "Windows" else name
    hit = shutil.which(exe) or shutil.which(name)
    if hit:
        return hit

    candidates: list[Path] = []
    if platform.system() == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / exe)
        candidates.append(Path("C:/platform-tools") / exe)
    else:
        home = Path.home()
        candidates.extend(
            [
                home / "Android" / "Sdk" / "platform-tools" / exe,
                Path("/usr/lib/android-sdk/platform-tools") / exe,
            ]
        )

    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def run(cmd: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _cstr(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def _read_exact(fp: BinaryIO, n: int, name: str, limit: int | None = None) -> bytes:
    if limit is not None and fp.tell() + n > limit:
        avail = max(0, limit - fp.tell())
        raise ValueError(
            f"{name or 'image'}: truncated header (wanted {n} bytes, got {avail} within {limit}-byte bound)"
        )
    buf = fp.read(n)
    if len(buf) != n:
        raise ValueError(f"{name or 'image'}: truncated header (wanted {n} bytes, got {len(buf)})")
    return buf


def _validate_page_size(page_size: int, name: str) -> int:
    if page_size < 512 or page_size > 65536 or (page_size & (page_size - 1)) != 0:
        raise ValueError(f"{name or 'image'}: invalid page_size={page_size}")
    return page_size


def _num_pages(size: int, page_size: int) -> int:
    if size <= 0 or page_size <= 0:
        return 0
    return (size + page_size - 1) // page_size


def _decode_os_version_patch_level(val: int) -> tuple[str, str]:
    os_ver = val >> 11
    patch = val & 0x7FF
    a = (os_ver >> 14) & 0x7F
    b = (os_ver >> 7) & 0x7F
    c = os_ver & 0x7F
    year = ((patch >> 4) & 0x7F) + 2000
    month = patch & 0x0F
    os_str = f"{a}.{b}.{c}" if os_ver else ""
    patch_str = f"{year:04d}-{month:02d}" if patch else ""
    return os_str, patch_str


def detect_compression(magic: bytes) -> str:
    if len(magic) < 2:
        return "none"
    if magic[:4] in (b"\x02\x21\x4c\x18", b"\x04\x22\x4d\x18"):
        return "lz4"
    if magic[:2] == b"\x1f\x8b":
        return "gzip"
    if magic[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    if magic[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if magic[:4] == b"0707":
        return "raw-cpio"
    if magic[:4] == b"\xd0\x0d\xfe\xed":
        return "dtb"
    if len(magic) >= 60 and magic[56:60] == b"ARM\x64":
        return "uncompressed"
    return "unknown"


def _peek_magic(fp: BinaryIO, offset: int, size: int, total_size: int) -> bytes:
    if size <= 0 or offset < 0 or offset >= total_size:
        return b""
    fp.seek(offset)
    return fp.read(min(64, size, total_size - offset))


MAX_FDT_VALIDATE_BYTES = 16 * 1024 * 1024


def _validate_fdt_blob_bytes(buf: bytes, start: int, end: int) -> int | None:
    """Validate one FDT blob in buf[start:end] (header, mem_rsvmap, non-overlap, structure tokens, strings).

    Returns the FDT's totalsize on success, or None if malformed.
    """
    avail = end - start
    if avail < 40 or start < 0 or end > len(buf):
        return None
    (
        magic,
        totalsize,
        off_struct,
        off_strings,
        off_rsv,
        ver,
        last_ver,
        _boot_cpuid,
        sz_strings,
        sz_struct,
    ) = struct.unpack_from(">10I", buf, start)
    if magic != 0xD00DFEED:
        return None
    if ver < 16 or last_ver > ver or last_ver > 17:
        return None
    hdr_sz = 40 if ver >= 17 else 36
    if totalsize < hdr_sz or totalsize > avail:
        return None
    if (off_rsv & 7) != 0 or off_rsv < hdr_sz or off_rsv + 16 > totalsize:
        return None
    if (off_struct & 3) != 0 or off_struct < hdr_sz or off_struct >= totalsize:
        return None
    if off_strings < hdr_sz or off_strings > totalsize or off_strings + sz_strings > totalsize:
        return None
    if ver >= 17:
        if (sz_struct & 3) != 0 or sz_struct < 4 or off_struct + sz_struct > totalsize:
            return None
        struct_end = off_struct + sz_struct
    else:
        struct_end = off_strings if off_strings > off_struct else totalsize

    # Walk mem_rsvmap until (0, 0) terminator.
    rpos = off_rsv
    rsv_end: int | None = None
    for _ in range(4096):
        if rpos + 16 > totalsize:
            return None
        addr, rsz = struct.unpack_from(">QQ", buf, start + rpos)
        rpos += 16
        if addr == 0 and rsz == 0:
            rsv_end = rpos
            break
    if rsv_end is None:
        return None

    # Ensure mem_rsvmap, structure block, and strings block do not overlap.
    ranges = [(off_rsv, rsv_end), (off_struct, struct_end)]
    if sz_strings > 0:
        ranges.append((off_strings, off_strings + sz_strings))
    ranges.sort()
    for idx in range(1, len(ranges)):
        if ranges[idx][0] < ranges[idx - 1][1]:
            return None

    # Walk structure tokens (FDT_BEGIN_NODE=1, FDT_END_NODE=2, FDT_PROP=3, FDT_NOP=4, FDT_END=9).
    pos = off_struct
    node_has_children: list[bool] = []
    saw_root = False
    saw_end = False
    str_base = start + off_strings
    str_end = str_base + sz_strings
    last_str_nul = buf.rfind(b"\x00", str_base, str_end) if sz_strings > 0 else -1
    while pos + 4 <= struct_end:
        tag = struct.unpack_from(">I", buf, start + pos)[0]
        pos += 4
        if tag == 4:  # FDT_NOP
            if not saw_root:
                return None
            continue
        if tag == 1:  # FDT_BEGIN_NODE
            if saw_root and not node_has_children:
                return None
            nul = buf.find(b"\x00", start + pos, start + struct_end)
            if nul < 0:
                return None
            if not node_has_children:
                if nul != start + pos:
                    return None
                saw_root = True
            else:
                if nul == start + pos:
                    return None
                node_has_children[-1] = True
            pos = ((nul - start + 1) + 3) & ~3
            if pos > struct_end:
                return None
            node_has_children.append(False)
        elif tag == 2:  # FDT_END_NODE
            if not node_has_children:
                return None
            node_has_children.pop()
        elif tag == 3:  # FDT_PROP
            if not node_has_children or node_has_children[-1] or pos + 8 > struct_end:
                return None
            plen, nameoff = struct.unpack_from(">II", buf, start + pos)
            pos += 8
            if (
                plen > struct_end - pos
                or nameoff >= sz_strings
                or str_base + nameoff >= last_str_nul
                or buf[str_base + nameoff] == 0
            ):
                return None
            pos = ((pos + plen) + 3) & ~3
            if pos > struct_end:
                return None
        elif tag == 9:  # FDT_END
            if node_has_children or not saw_root:
                return None
            saw_end = True
            if ver >= 17 and pos != struct_end:
                return None
            break
        else:
            return None
    if not (saw_root and saw_end and not node_has_children):
        return None
    return totalsize


def _is_valid_fdt_blob(fp: BinaryIO, offset: int, size: int, limit: int, *, allow_concatenated: bool = False) -> bool:
    """Return True iff [offset, offset+size) within limit contains valid FDT blob(s)."""
    if size < 40 or size > MAX_FDT_VALIDATE_BYTES or offset < 0 or offset + size > limit:
        return False
    fp.seek(offset)
    buf = fp.read(size)
    if len(buf) != size:
        return False
    if not allow_concatenated:
        return _validate_fdt_blob_bytes(buf, 0, size) is not None
    pos = 0
    count = 0
    while pos < size:
        if buf[pos] == 0:
            if buf.count(0, pos) == (size - pos):
                break
            return False
        tsz = _validate_fdt_blob_bytes(buf, pos, size)
        if tsz is None:
            return False
        count += 1
        pos += tsz
    return count > 0


def _parse_fdt_nul_path(raw: bytes) -> str | None:
    """Decode a single NUL-terminated absolute FDT path (must start with '/')."""
    if len(raw) < 2 or raw[-1] != 0 or b"\x00" in raw[:-1]:
        return None
    try:
        text = raw[:-1].decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text if text.startswith("/") else None


def _split_fdt_blobs(buf: bytes, *, allow_concatenated: bool) -> list[tuple[int, int]]:
    """Split a validated FDT buffer into `(start, end)` spans for each FDT blob."""
    size = len(buf)
    if size < 40:
        raise ValueError("FDT section is empty or shorter than 40-byte header")
    if not allow_concatenated:
        tsz = _validate_fdt_blob_bytes(buf, 0, size)
        if tsz is None:
            raise ValueError("invalid FDT blob")
        return [(0, tsz)]
    spans: list[tuple[int, int]] = []
    pos = 0
    while pos < size:
        if buf[pos] == 0:
            if buf.count(0, pos) == (size - pos):
                break
            raise ValueError(f"non-zero trailing garbage in FDT section at offset {pos}")
        tsz = _validate_fdt_blob_bytes(buf, pos, size)
        if tsz is None:
            raise ValueError(f"invalid FDT blob at offset {pos}")
        spans.append((pos, pos + tsz))
        pos += tsz
    if not spans:
        raise ValueError("FDT section contains no valid FDT blobs")
    return spans


def _fdt_effective_phandle(ph_prop: bytes | None, lph_prop: bytes | None) -> int:
    """Return libfdt `fdt_get_phandle` value (`phandle` first, fallback to `linux,phandle` if missing or len != 4)."""
    if ph_prop is not None and len(ph_prop) == 4:
        return struct.unpack(">I", ph_prop)[0]
    if lph_prop is not None and len(lph_prop) == 4:
        return struct.unpack(">I", lph_prop)[0]
    return 0


def _fdt_find_child(node: dict[str, Any], seg: str) -> int | None:
    """Resolve child node matching libfdt `fdt_subnode_offset_namelen` (`@` exact or first unit-address prefix)."""
    if "@" in seg:
        return node["first_child"].get(seg)
    return node["first_base_child"].get(seg)


def _fdt_resolve_path(nodes: list[dict[str, Any]], path: str) -> int | None:
    """Resolve an absolute FDT path using libfdt first-match child lookup."""
    if not path.startswith("/") or not nodes:
        return None
    if path == "/":
        return 0
    cur = 0
    for seg in path[1:].split("/"):
        if not seg:
            return None
        nxt = _fdt_find_child(nodes[cur], seg)
        if nxt is None:
            return None
        cur = nxt
    return cur


def _index_fdt_blob(buf: bytes, start: int, end: int, *, index_all_props: bool = False) -> dict[str, Any]:
    """Single-pass linear tree index of a structurally validated FDT blob `[start, end)`."""
    (
        _magic,
        totalsize,
        off_struct,
        off_strings,
        _off_rsv,
        ver,
        _last_ver,
        _boot_cpuid,
        sz_strings,
        sz_struct,
    ) = struct.unpack_from(">10I", buf, start)
    struct_end = off_struct + sz_struct if ver >= 17 else (off_strings if off_strings > off_struct else totalsize)
    str_base = start + off_strings
    str_end = str_base + sz_strings

    nodes: list[dict[str, Any]] = []
    node_stack: list[int] = []
    first_symbols_id: int | None = None
    symbols: dict[str, str] = {}
    invalid_symbols: set[str] = set()
    compatibles: set[str] = set()
    saw_root_compat = False
    name_cache: dict[int, str] = {}

    def _get_prop_name(nameoff: int) -> str:
        cached = name_cache.get(nameoff)
        if cached is not None:
            return cached
        snul = buf.find(b"\x00", str_base + nameoff, str_end)
        decoded = buf[str_base + nameoff : snul].decode("utf-8", errors="replace")
        name_cache[nameoff] = decoded
        return decoded

    pos = off_struct
    while pos + 4 <= struct_end:
        tag = struct.unpack_from(">I", buf, start + pos)[0]
        pos += 4
        if tag == 4:  # FDT_NOP
            continue
        if tag == 1:  # FDT_BEGIN_NODE
            nul = buf.find(b"\x00", start + pos, start + struct_end)
            node_name = buf[start + pos : nul].decode("utf-8", errors="replace")
            pos = ((nul - start + 1) + 3) & ~3
            cid = len(nodes)
            nodes.append(
                {
                    "name": node_name,
                    "children": [],
                    "first_child": {},
                    "first_base_child": {},
                    "props": [],
                    "first_prop_idx": {},
                    "phandle_prop": None,
                    "linux_phandle_prop": None,
                }
            )
            if node_stack:
                parent_id = node_stack[-1]
                pnode = nodes[parent_id]
                pnode["children"].append(cid)
                pnode["first_child"].setdefault(node_name, cid)
                bname = node_name.split("@", 1)[0]
                pnode["first_base_child"].setdefault(bname, cid)
                if parent_id == 0 and first_symbols_id is None and bname == "__symbols__":
                    first_symbols_id = cid
            node_stack.append(cid)
        elif tag == 2:  # FDT_END_NODE
            node_stack.pop()
        elif tag == 3:  # FDT_PROP
            plen, nameoff = struct.unpack_from(">II", buf, start + pos)
            pos += 8
            val_start = start + pos
            val_end = val_start + plen
            pos = ((pos + plen) + 3) & ~3

            cur_id = node_stack[-1]
            in_symbols = cur_id == first_symbols_id
            in_root = cur_id == 0
            need_decode = index_all_props or in_symbols
            if not need_decode:
                b0 = buf[str_base + nameoff]
                if b0 in (0x70, 0x6C) or (in_root and not saw_root_compat and b0 == 0x63):  # 'p', 'l', 'c'
                    need_decode = True
            if not need_decode:
                continue
            pname = _get_prop_name(nameoff)
            pval = buf[val_start:val_end]
            cur_node = nodes[cur_id]
            if index_all_props:
                pidx = len(cur_node["props"])
                cur_node["props"].append((pname, pval))
                cur_node["first_prop_idx"].setdefault(pname, pidx)
            if in_symbols:
                if pname not in symbols and pname not in invalid_symbols:
                    target = _parse_fdt_nul_path(pval)
                    if target is None:
                        invalid_symbols.add(pname)
                    else:
                        symbols[pname] = target
            elif in_root and pname == "compatible" and not saw_root_compat:
                saw_root_compat = True
                for part in pval.split(b"\x00"):
                    if part:
                        compatibles.add(part.decode("utf-8", errors="replace"))
            if pname == "phandle" and cur_node["phandle_prop"] is None:
                cur_node["phandle_prop"] = pval
            elif pname == "linux,phandle" and cur_node["linux_phandle_prop"] is None:
                cur_node["linux_phandle_prop"] = pval
        elif tag == 9:  # FDT_END
            break

    eff_phandles = [_fdt_effective_phandle(n["phandle_prop"], n["linux_phandle_prop"]) for n in nodes]
    max_phandle = max(eff_phandles, default=0)
    ph_to_nid: dict[int, int] = {}
    for nid, eff in enumerate(eff_phandles):
        if eff not in (0, 0xFFFFFFFF):
            ph_to_nid.setdefault(eff, nid)

    return {
        "nodes": nodes,
        "eff_phandles": eff_phandles,
        "ph_to_nid": ph_to_nid,
        "max_phandle": max_phandle,
        "symbols": symbols,
        "invalid_symbols": invalid_symbols,
        "has_symbols_node": first_symbols_id is not None,
        "compatibles": compatibles,
    }


def _verify_overlay_merges_into_base(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    overlay_label: str,
) -> None:
    """Verify libfdt-compatible FDT overlay application (phandle shift, local fixups, fixups, merge, symbols)."""
    base_nodes: list[dict[str, Any]] = [
        {
            "name": n["name"],
            "children": list(n["children"]),
            "first_child": dict(n["first_child"]),
            "first_base_child": dict(n["first_base_child"]),
        }
        for n in base["nodes"]
    ]
    base_ph_prop: list[bytes | None] = [n["phandle_prop"] for n in base["nodes"]]
    base_lph_prop: list[bytes | None] = [n["linux_phandle_prop"] for n in base["nodes"]]
    base_eff_ph: list[int] = list(base["eff_phandles"])
    ph_to_base_nid: dict[int, int] = dict(base["ph_to_nid"])
    delta = int(base["max_phandle"])

    def _set_base_phandle_prop(bnid: int, pname: str, pval: bytes) -> None:
        old_eff = base_eff_ph[bnid]
        if pname == "phandle":
            base_ph_prop[bnid] = pval
        else:
            base_lph_prop[bnid] = pval
        new_eff = _fdt_effective_phandle(base_ph_prop[bnid], base_lph_prop[bnid])
        if new_eff == old_eff:
            return
        base_eff_ph[bnid] = new_eff
        if old_eff not in (0, 0xFFFFFFFF) and ph_to_base_nid.get(old_eff) == bnid:
            replacement: int | None = None
            for i, ph in enumerate(base_eff_ph):
                if ph == old_eff:
                    replacement = i
                    break
            if replacement is None:
                ph_to_base_nid.pop(old_eff, None)
            else:
                ph_to_base_nid[old_eff] = replacement
        if new_eff not in (0, 0xFFFFFFFF):
            prev = ph_to_base_nid.get(new_eff)
            if prev is None or bnid < prev:
                ph_to_base_nid[new_eff] = bnid

    ovl_nodes: list[dict[str, Any]] = overlay["nodes"]
    patched: dict[tuple[int, int], bytearray] = {}

    def _get_mut(nid: int, pidx: int) -> bytearray:
        key = (nid, pidx)
        arr = patched.get(key)
        if arr is None:
            arr = bytearray(ovl_nodes[nid]["props"][pidx][1])
            patched[key] = arr
        return arr

    def _get_val(nid: int, pidx: int) -> bytes | bytearray:
        key = (nid, pidx)
        return patched.get(key, ovl_nodes[nid]["props"][pidx][1])

    for nid, node in enumerate(ovl_nodes):
        for pname in ("phandle", "linux,phandle"):
            pidx = node["first_prop_idx"].get(pname)
            if pidx is None:
                continue
            raw = _get_val(nid, pidx)
            if len(raw) != 4:
                raise ValueError(f"{overlay_label}: node '{node['name'] or '/'}' has invalid {pname} length {len(raw)}")
            val = struct.unpack(">I", raw)[0]
            if val == 0 or val == 0xFFFFFFFF:
                raise ValueError(f"{overlay_label}: node '{node['name'] or '/'}' has invalid {pname} 0x{val:x}")
            if val + delta > 0xFFFFFFFE:
                raise ValueError(f"{overlay_label}: overlay {pname} shift overflows 0xfffffffe")
            struct.pack_into(">I", _get_mut(nid, pidx), 0, val + delta)

    lf_root = _fdt_find_child(ovl_nodes[0], "__local_fixups__")
    if lf_root is not None:
        lf_stack: list[tuple[int, int, str]] = [(0, lf_root, "/")]
        while lf_stack:
            tree_nid, lf_nid, tpath = lf_stack.pop()
            tree_node = ovl_nodes[tree_nid]
            lf_node = ovl_nodes[lf_nid]
            for pidx, (pname, _orig) in enumerate(lf_node["props"]):
                off_bytes = _get_val(lf_nid, pidx)
                if len(off_bytes) == 0 or (len(off_bytes) % 4) != 0:
                    raise ValueError(
                        f"{overlay_label}: /__local_fixups__ property '{tpath}:{pname}' has invalid offset table size {len(off_bytes)}"
                    )
                target_pidx = tree_node["first_prop_idx"].get(pname)
                if target_pidx is None:
                    raise ValueError(
                        f"{overlay_label}: /__local_fixups__ references missing property '{tpath}:{pname}'"
                    )
                pbytes = _get_mut(tree_nid, target_pidx)
                for idx in range(0, len(off_bytes), 4):
                    off = struct.unpack_from(">I", off_bytes, idx)[0]
                    if off + 4 > len(pbytes):
                        raise ValueError(
                            f"{overlay_label}: /__local_fixups__ offset {off} out of bounds for '{tpath}:{pname}'"
                        )
                    cur_ph = struct.unpack_from(">I", pbytes, off)[0]
                    if cur_ph == 0 or cur_ph == 0xFFFFFFFF or cur_ph + delta > 0xFFFFFFFE:
                        raise ValueError(
                            f"{overlay_label}: /__local_fixups__ invalid local phandle 0x{cur_ph:x} at '{tpath}:{pname}:{off}'"
                        )
                    struct.pack_into(">I", pbytes, off, cur_ph + delta)
            for lf_child in reversed(lf_node["children"]):
                sub_name = ovl_nodes[lf_child]["name"]
                child_path = ("/" + sub_name) if tpath == "/" else (tpath + "/" + sub_name)
                tree_child = _fdt_find_child(tree_node, sub_name)
                if tree_child is None:
                    raise ValueError(
                        f"{overlay_label}: /__local_fixups__ references missing overlay node '{child_path}'"
                    )
                lf_stack.append((tree_child, lf_child, child_path))

    fixups_nid = _fdt_find_child(ovl_nodes[0], "__fixups__")
    if fixups_nid is not None and ovl_nodes[fixups_nid]["props"]:
        if not base["has_symbols_node"]:
            raise ValueError(f"{overlay_label}: overlay has /__fixups__ but base DTB has no /__symbols__ node")
        for pidx, (sym_name, _orig) in enumerate(ovl_nodes[fixups_nid]["props"]):
            target_path = base["symbols"].get(sym_name)
            if target_path is None:
                raise ValueError(f"{overlay_label}: unresolved /__fixups__ symbol '{sym_name}' (missing in base /__symbols__)")
            base_target_nid = _fdt_resolve_path(base_nodes, target_path)
            if base_target_nid is None:
                raise ValueError(
                    f"{overlay_label}: base /__symbols__/{sym_name} points to missing node '{target_path}'"
                )
            target_ph = base_eff_ph[base_target_nid]
            if target_ph == 0 or target_ph == 0xFFFFFFFF:
                raise ValueError(
                    f"{overlay_label}: base node '{target_path}' for /__fixups__/{sym_name} has no phandle"
                )

            raw_fixup = bytes(_get_val(fixups_nid, pidx))
            if len(raw_fixup) < 2 or raw_fixup[-1] != 0:
                raise ValueError(f"{overlay_label}: malformed /__fixups__ value for symbol '{sym_name}'")
            for raw_entry in raw_fixup[:-1].split(b"\x00"):
                if not raw_entry:
                    raise ValueError(f"{overlay_label}: empty /__fixups__ entry for symbol '{sym_name}'")
                try:
                    entry = raw_entry.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"{overlay_label}: invalid UTF-8 in /__fixups__ for '{sym_name}'") from exc
                parts = entry.split(":")
                if len(parts) != 3 or not parts[0].startswith("/") or not parts[1] or not (parts[2].isascii() and parts[2].isdigit()):
                    raise ValueError(f"{overlay_label}: malformed /__fixups__ entry {entry!r} for '{sym_name}'")
                npath, pname, off_str = parts
                ovl_target_nid = _fdt_resolve_path(ovl_nodes, npath)
                if ovl_target_nid is None:
                    raise ValueError(
                        f"{overlay_label}: /__fixups__ entry {entry!r} references missing overlay property"
                    )
                target_pidx = ovl_nodes[ovl_target_nid]["first_prop_idx"].get(pname)
                if target_pidx is None:
                    raise ValueError(
                        f"{overlay_label}: /__fixups__ entry {entry!r} references missing overlay property"
                    )
                off = int(off_str, 10)
                pbytes = _get_mut(ovl_target_nid, target_pidx)
                if off + 4 > len(pbytes):
                    raise ValueError(
                        f"{overlay_label}: /__fixups__ entry {entry!r} offset out of bounds (len={len(pbytes)})"
                    )
                struct.pack_into(">I", pbytes, off, target_ph)

    def _resolve_fragment_target(frag_nid: int) -> int:
        frag_node = ovl_nodes[frag_nid]
        frag_path = "/" + frag_node["name"]
        tidx = frag_node["first_prop_idx"].get("target")
        if tidx is not None:
            tbytes = _get_val(frag_nid, tidx)
            if len(tbytes) != 4:
                raise ValueError(f"{overlay_label}: fragment '{frag_path}' has invalid target length {len(tbytes)}")
            tph = struct.unpack(">I", tbytes)[0]
            target_nid = ph_to_base_nid.get(tph)
            if tph == 0 or tph == 0xFFFFFFFF or target_nid is None:
                raise ValueError(
                    f"{overlay_label}: fragment '{frag_path}' target phandle 0x{tph:x} does not resolve in base DTB"
                )
            return target_nid
        tpidx = frag_node["first_prop_idx"].get("target-path")
        if tpidx is not None:
            tpbytes = bytes(_get_val(frag_nid, tpidx))
            tpath = _parse_fdt_nul_path(tpbytes)
            target_nid = _fdt_resolve_path(base_nodes, tpath) if tpath is not None else None
            if target_nid is None:
                raise ValueError(
                    f"{overlay_label}: fragment '{frag_path}' target-path {tpath or ''!r} not found in base DTB"
                )
            return target_nid
        raise ValueError(f"{overlay_label}: fragment '{frag_path}' missing both 'target' and 'target-path'")

    for frag_nid in ovl_nodes[0]["children"]:
        ovl_sub_nid = _fdt_find_child(ovl_nodes[frag_nid], "__overlay__")
        if ovl_sub_nid is None:
            continue
        frag_name = ovl_nodes[frag_nid]["name"]
        if frag_name.split("@", 1)[0] in ("__symbols__", "__fixups__", "__local_fixups__"):
            raise ValueError(f"{overlay_label}: reserved metadata node '/{frag_name}' cannot carry __overlay__")
        target_base_nid = _resolve_fragment_target(frag_nid)
        merge_stack: list[tuple[int, int]] = [(target_base_nid, ovl_sub_nid)]
        while merge_stack:
            bnid, onid = merge_stack.pop()
            for pidx, (pname, _orig) in enumerate(ovl_nodes[onid]["props"]):
                if pname in ("phandle", "linux,phandle"):
                    _set_base_phandle_prop(bnid, pname, bytes(_get_val(onid, pidx)))
            next_pairs: list[tuple[int, int]] = []
            for ochild in ovl_nodes[onid]["children"]:
                cname = ovl_nodes[ochild]["name"]
                bchild = _fdt_find_child(base_nodes[bnid], cname)
                if bchild is None:
                    bchild = len(base_nodes)
                    base_nodes.append(
                        {
                            "name": cname,
                            "children": [],
                            "first_child": {},
                            "first_base_child": {},
                        }
                    )
                    base_nodes[bnid]["children"].insert(0, bchild)
                    base_nodes[bnid]["first_child"][cname] = bchild
                    base_nodes[bnid]["first_base_child"][cname.split("@", 1)[0]] = bchild
                    base_ph_prop.append(None)
                    base_lph_prop.append(None)
                    base_eff_ph.append(0)
                next_pairs.append((bchild, ochild))
            for pair in reversed(next_pairs):
                merge_stack.append(pair)

    ovsym_nid = _fdt_find_child(ovl_nodes[0], "__symbols__")
    if ovsym_nid is not None:
        for pidx, (sym_name, _orig) in enumerate(ovl_nodes[ovsym_nid]["props"]):
            raw_sym = bytes(_get_val(ovsym_nid, pidx))
            sym_path = _parse_fdt_nul_path(raw_sym)
            if sym_path is None:
                raise ValueError(f"{overlay_label}: malformed /__symbols__ entry '{sym_name}'")
            parts = sym_path[1:].split("/")
            frag_name = parts[0] if parts else ""
            frag_nid = _fdt_find_child(ovl_nodes[0], frag_name) if frag_name else None
            if frag_nid is None:
                raise ValueError(
                    f"{overlay_label}: /__symbols__/{sym_name} points to missing fragment '/{frag_name}'"
                )
            if len(parts) >= 2 and parts[1] == "__overlay__":
                ovl_sub_nid = _fdt_find_child(ovl_nodes[frag_nid], "__overlay__")
                if ovl_sub_nid is None:
                    raise ValueError(
                        f"{overlay_label}: /__symbols__/{sym_name} points to unresolved fragment '/{frag_name}'"
                    )
                _resolve_fragment_target(frag_nid)
                cur = ovl_sub_nid
                for seg in parts[2:]:
                    if not seg:
                        raise ValueError(
                            f"{overlay_label}: /__symbols__/{sym_name} points to missing overlay node '{sym_path}'"
                        )
                    nxt = _fdt_find_child(ovl_nodes[cur], seg)
                    if nxt is None:
                        raise ValueError(
                            f"{overlay_label}: /__symbols__/{sym_name} points to missing overlay node '{sym_path}'"
                        )
                    cur = nxt


def verify_dtb_and_overlays(
    vendor_boot_path: Path,
    dtbo_path: Path | None = None,
    *,
    vendor_boot_max_size: int | None = None,
    dtbo_max_size: int | None = None,
    required_dtb_symbols: Sequence[str] = (),
) -> None:
    """Verify base DTB `/__symbols__` requirements and DTBO overlay mergeability against `vendor_boot`."""
    req_syms = [s.strip() for s in required_dtb_symbols if s and s.strip()]
    if not req_syms and dtbo_path is None:
        return

    with vendor_boot_path.open("rb") as fp:
        vb_info = parse_boot_image_stream(fp, name=vendor_boot_path.name, max_size=vendor_boot_max_size)
        is_v2_boot = vb_info.get("format") == "boot" and int(vb_info.get("header_version") or 0) == 2
        if vb_info.get("format") != "vendor_boot" and not is_v2_boot:
            raise ValueError(f"{vendor_boot_path.name}: expected VNDRBOOT or Header v2 ANDROID! boot image")
        dtb_off = int(vb_info.get("dtb_offset") or 0)
        dtb_sz = int(vb_info.get("dtb_size") or 0)
        if dtb_sz <= 0 or not vb_info.get("dtb_valid"):
            raise ValueError(f"{vendor_boot_path.name}: missing or invalid base FDT DTB")
        fp.seek(dtb_off)
        dtb_raw = fp.read(dtb_sz)
        if len(dtb_raw) != dtb_sz:
            raise ValueError(f"{vendor_boot_path.name}: truncated base DTB section")

    base_spans = _split_fdt_blobs(dtb_raw, allow_concatenated=True)
    base_indices = [_index_fdt_blob(dtb_raw, s, e, index_all_props=False) for s, e in base_spans]

    if req_syms:
        for b_idx, base in enumerate(base_indices):
            for sym in req_syms:
                target = base["symbols"].get(sym)
                if target is None:
                    raise ValueError(
                        f"{vendor_boot_path.name}: base DTB #{b_idx} missing required /__symbols__/{sym}"
                    )
                if _fdt_resolve_path(base["nodes"], target) is None:
                    raise ValueError(
                        f"{vendor_boot_path.name}: base DTB #{b_idx} /__symbols__/{sym} points to missing node '{target}'"
                    )

    if dtbo_path is None:
        return

    with dtbo_path.open("rb") as fp:
        dtbo_info = parse_boot_image_stream(fp, name=dtbo_path.name, max_size=dtbo_max_size)
        if dtbo_info.get("format") != "dtbo":
            raise ValueError(f"{dtbo_path.name}: expected DTBO image")
        entry_count = int(dtbo_info.get("entry_count") or 0)
        if entry_count <= 0 or not dtbo_info.get("all_entries_valid_fdt"):
            raise ValueError(f"{dtbo_path.name}: missing or invalid FDT overlay entries")
        entries_off = int(dtbo_info["entries_offset"])
        entry_sz = int(dtbo_info["entry_size"])
        table_tot = int(dtbo_info["table_total_size"])
        fp.seek(0)
        dtbo_raw = fp.read(table_tot)
        if len(dtbo_raw) != table_tot:
            raise ValueError(f"{dtbo_path.name}: truncated DTBO table payload")

    for idx in range(entry_count):
        e_off = entries_off + idx * entry_sz
        dt_sz, dt_off = struct.unpack_from(">II", dtbo_raw, e_off)
        ovl_idx = _index_fdt_blob(dtbo_raw, dt_off, dt_off + dt_sz, index_all_props=True)
        ovl_label = f"{dtbo_path.name} entry #{idx}"
        if len(base_indices) == 1 or req_syms:
            for b_idx, base in enumerate(base_indices):
                try:
                    _verify_overlay_merges_into_base(base, ovl_idx, overlay_label=ovl_label)
                except ValueError as exc:
                    raise ValueError(f"{exc} (against {vendor_boot_path.name} base DTB #{b_idx})") from exc
        else:
            ovl_compat = ovl_idx["compatibles"]
            matching = [
                (b_idx, base)
                for b_idx, base in enumerate(base_indices)
                if ovl_compat and (ovl_compat & base["compatibles"])
            ]
            if matching:
                for b_idx, base in matching:
                    try:
                        _verify_overlay_merges_into_base(base, ovl_idx, overlay_label=ovl_label)
                    except ValueError as exc:
                        raise ValueError(f"{exc} (against {vendor_boot_path.name} base DTB #{b_idx})") from exc
            else:
                last_err: ValueError | None = None
                merged_any = False
                for base in base_indices:
                    try:
                        _verify_overlay_merges_into_base(base, ovl_idx, overlay_label=ovl_label)
                        merged_any = True
                        break
                    except ValueError as exc:
                        last_err = exc
                if not merged_any:
                    raise ValueError(
                        f"{ovl_label}: failed to merge onto any base DTB in {vendor_boot_path.name}: {last_err}"
                    )


def _has_avb_footer(fp: BinaryIO, total_size: int) -> bool:
    """Detect trailing 64-byte AVB footer (`AVBf` magic) at EOF."""
    if total_size < AVB_FOOTER_SIZE:
        return False
    fp.seek(total_size - AVB_FOOTER_SIZE)
    return fp.read(4) == AVB_FOOTER_MAGIC


def parse_boot_image_stream(fp: BinaryIO, name: str = "", *, max_size: int | None = None) -> dict[str, Any]:
    """Parse Android boot/init_boot (v0-v4), vendor_boot/vendor_kernel_boot (v3-v4), dtbo, or vbmeta."""
    label = name or "image"
    fp.seek(0, io.SEEK_END)
    file_size = fp.tell()
    has_avb_footer = _has_avb_footer(fp, file_size)
    if max_size is not None:
        if max_size < 0 or max_size > file_size:
            raise ValueError(f"{label}: invalid max_size={max_size} (file_size={file_size})")
        total_size = max_size
    else:
        total_size = file_size
    fp.seek(0)
    magic8 = fp.read(min(8, total_size))

    if len(magic8) < 4:
        raise ValueError(f"{label}: file too short ({total_size} bytes)")

    if magic8 == BOOT_MAGIC:
        hdr_words = struct.unpack("<9I", _read_exact(fp, 36, label, total_size))
        header_version = hdr_words[8]
        if header_version > 4:
            raise ValueError(f"{label}: unsupported ANDROID! header_version={header_version}")

        result: dict[str, Any] = {
            "format": "boot",
            "magic": "ANDROID!",
            "header_version": header_version,
            "file_size": total_size,
            "has_avb_footer": has_avb_footer,
        }
        if header_version < 3:
            (
                kernel_size,
                kernel_addr,
                ramdisk_size,
                ramdisk_addr,
                second_size,
                second_addr,
                tags_addr,
                page_size,
                _,
            ) = hdr_words
            _validate_page_size(page_size, label)
            min_hdr_size = 1632 if header_version == 0 else (1648 if header_version == 1 else 1660)
            if page_size < min_hdr_size:
                raise ValueError(
                    f"{label}: page_size={page_size} smaller than ANDROID! v{header_version} header ({min_hdr_size} bytes)"
                )
            os_val = struct.unpack("<I", _read_exact(fp, 4, label, total_size))[0]
            product_name = _cstr(_read_exact(fp, 16, label, total_size))
            cmdline = _cstr(_read_exact(fp, 512, label, total_size))
            _read_exact(fp, 32, label, total_size)  # id/sha
            extra_cmdline = _cstr(_read_exact(fp, 1024, label, total_size))
            raw_cmdline = cmdline + extra_cmdline
            full_cmdline = raw_cmdline.strip()
            rec_dtbo_size = 0
            rec_dtbo_offset = 0
            header_size = 0
            dtb_size = 0
            dtb_addr = 0
            if header_version in (1, 2):
                rec_dtbo_size, rec_dtbo_offset, header_size = struct.unpack(
                    "<IQI", _read_exact(fp, 16, label, total_size)
                )
            if header_version == 2:
                dtb_size, dtb_addr = struct.unpack("<IQ", _read_exact(fp, 12, label, total_size))
            if header_version == 1 and header_size != 1648:
                raise ValueError(f"{label}: invalid ANDROID! v1 header_size={header_size} (expected 1648)")
            if header_version == 2 and header_size != 1660:
                raise ValueError(f"{label}: invalid ANDROID! v2 header_size={header_size} (expected 1660)")

            os_ver, os_patch = _decode_os_version_patch_level(os_val)
            k_off = page_size
            k_pages = _num_pages(kernel_size, page_size)
            r_off = page_size * (1 + k_pages)
            r_pages = _num_pages(ramdisk_size, page_size)
            s_off = page_size * (1 + k_pages + r_pages)
            s_pages = _num_pages(second_size, page_size)
            expected_rdtbo_off = page_size * (1 + k_pages + r_pages + s_pages)
            rdtbo_pages = _num_pages(rec_dtbo_size, page_size)
            dtb_off = page_size * (1 + k_pages + r_pages + s_pages + rdtbo_pages)

            min_size = max(header_size, page_size)
            if kernel_size > 0:
                min_size = max(min_size, k_off + kernel_size)
            if ramdisk_size > 0:
                min_size = max(min_size, r_off + ramdisk_size)
            if second_size > 0:
                min_size = max(min_size, s_off + second_size)
            if rec_dtbo_size > 0:
                if rec_dtbo_offset != expected_rdtbo_off:
                    raise ValueError(
                        f"{label}: recovery_dtbo_offset={rec_dtbo_offset} does not match AOSP section layout (expected {expected_rdtbo_off})"
                    )
                min_size = max(min_size, rec_dtbo_offset + rec_dtbo_size)
            if dtb_size > 0:
                min_size = max(min_size, dtb_off + dtb_size)
            if total_size < min_size:
                raise ValueError(
                    f"{label}: truncated ANDROID! v{header_version} image (size={total_size}, need>={min_size})"
                )

            result.update(
                {
                    "page_size": page_size,
                    "header_size": header_size,
                    "kernel_size": kernel_size,
                    "ramdisk_size": ramdisk_size,
                    "second_size": second_size,
                    "recovery_dtbo_size": rec_dtbo_size,
                    "recovery_dtbo_offset": rec_dtbo_offset,
                    "dtb_size": dtb_size,
                    "dtb_offset": dtb_off if dtb_size > 0 else 0,
                    "dtb_valid": _is_valid_fdt_blob(fp, dtb_off, dtb_size, total_size, allow_concatenated=True)
                    if dtb_size > 0
                    else False,
                    "kernel_addr": kernel_addr,
                    "ramdisk_addr": ramdisk_addr,
                    "second_addr": second_addr,
                    "tags_addr": tags_addr,
                    "dtb_addr": dtb_addr,
                    "os_version": os_ver,
                    "os_patch_level": os_patch,
                    "product_name": product_name,
                    "cmdline": full_cmdline,
                    "raw_cmdline": raw_cmdline,
                    "kernel_compression": detect_compression(_peek_magic(fp, k_off, kernel_size, total_size)),
                    "ramdisk_compression": detect_compression(_peek_magic(fp, r_off, ramdisk_size, total_size)),
                }
            )
            return result

        # Header v3 / v4
        kernel_size = hdr_words[0]
        ramdisk_size = hdr_words[1]
        os_val = hdr_words[2]
        header_size = hdr_words[3]
        expected_hdr_size = 1580 if header_version == 3 else 1584
        if header_size != expected_hdr_size:
            raise ValueError(
                f"{label}: invalid ANDROID! v{header_version} header_size={header_size} (expected {expected_hdr_size})"
            )
        cmdline = _cstr(_read_exact(fp, 1536, label, total_size))
        sig_size = struct.unpack("<I", _read_exact(fp, 4, label, total_size))[0] if header_version >= 4 else 0
        os_ver, os_patch = _decode_os_version_patch_level(os_val)
        page_size = BOOT_V3_PAGESIZE
        k_off = page_size
        k_pages = _num_pages(kernel_size, page_size)
        r_off = page_size * (1 + k_pages)
        r_pages = _num_pages(ramdisk_size, page_size)
        sig_off = page_size * (1 + k_pages + r_pages)
        min_size = max(header_size, 1580)
        if kernel_size > 0:
            min_size = max(min_size, k_off + kernel_size)
        if ramdisk_size > 0:
            min_size = max(min_size, r_off + ramdisk_size)
        if sig_size > 0:
            min_size = max(min_size, sig_off + sig_size)
        if total_size < min_size:
            raise ValueError(
                f"{label}: truncated ANDROID! v{header_version} image (size={total_size}, need>={min_size})"
            )

        result.update(
            {
                "page_size": page_size,
                "header_size": header_size,
                "kernel_size": kernel_size,
                "ramdisk_size": ramdisk_size,
                "boot_signature_size": sig_size,
                "os_version": os_ver,
                "os_patch_level": os_patch,
                "cmdline": cmdline.strip(),
                "raw_cmdline": cmdline,
                "kernel_compression": detect_compression(_peek_magic(fp, k_off, kernel_size, total_size)),
                "ramdisk_compression": detect_compression(_peek_magic(fp, r_off, ramdisk_size, total_size)),
            }
        )
        return result

    if magic8 == VENDOR_BOOT_MAGIC:
        (
            header_version,
            page_size,
            kernel_addr,
            ramdisk_addr,
            vendor_ramdisk_size,
        ) = struct.unpack("<5I", _read_exact(fp, 20, label, total_size))
        if header_version not in (3, 4):
            raise ValueError(f"{label}: unsupported VNDRBOOT header_version={header_version}")
        _validate_page_size(page_size, label)
        cmdline = _cstr(_read_exact(fp, 2048, label, total_size))
        tags_addr = struct.unpack("<I", _read_exact(fp, 4, label, total_size))[0]
        product_name = _cstr(_read_exact(fp, 16, label, total_size))
        header_size, dtb_size, dtb_addr = struct.unpack("<IIQ", _read_exact(fp, 16, label, total_size))
        expected_vhdr_size = 2112 if header_version == 3 else 2128
        if header_size != expected_vhdr_size:
            raise ValueError(
                f"{label}: invalid VNDRBOOT v{header_version} header_size={header_size} (expected {expected_vhdr_size})"
            )

        hdr_pages = _num_pages(header_size, page_size)
        rd_pages = _num_pages(vendor_ramdisk_size, page_size)
        dtb_pages = _num_pages(dtb_size, page_size)
        rd_base = page_size * hdr_pages
        dtb_off = page_size * (hdr_pages + rd_pages)

        min_size = header_size
        if vendor_ramdisk_size > 0:
            min_size = max(min_size, rd_base + vendor_ramdisk_size)
        if dtb_size > 0:
            min_size = max(min_size, dtb_off + dtb_size)

        table_entries: list[dict[str, Any]] = []
        bootconfig_text = ""
        bootconfig_size = 0
        if header_version >= 4:
            table_size, entry_num, entry_size, bootconfig_size = struct.unpack("<4I", _read_exact(fp, 16, label, total_size))
            table_pages = _num_pages(table_size, page_size)
            table_off = page_size * (hdr_pages + rd_pages + dtb_pages)
            min_entry = 12 + VENDOR_RAMDISK_NAME_SIZE + 4 * VENDOR_RAMDISK_BOARD_ID_WORDS
            if entry_num > 256:
                raise ValueError(f"{label}: excessive vendor_ramdisk_table_entry_num={entry_num}")
            if entry_num > 0 and (entry_size < min_entry or entry_num * entry_size > table_size):
                raise ValueError(
                    f"{label}: invalid vendor ramdisk table geometry (num={entry_num}, entry_size={entry_size}, table_size={table_size})"
                )
            if table_size > 0:
                min_size = max(min_size, table_off + table_size)
            bc_off = page_size * (hdr_pages + rd_pages + dtb_pages + table_pages)
            if bootconfig_size > 1024 * 1024:
                raise ValueError(f"{label}: excessive bootconfig_size={bootconfig_size}")
            if bootconfig_size > 0:
                min_size = max(min_size, bc_off + bootconfig_size)
            if total_size < min_size:
                raise ValueError(
                    f"{label}: truncated VNDRBOOT v{header_version} image (size={total_size}, need>={min_size})"
                )

            for idx in range(entry_num):
                e_off = table_off + idx * entry_size
                fp.seek(e_off)
                r_size, r_off, r_type = struct.unpack("<3I", _read_exact(fp, 12, label, total_size))
                r_name = _cstr(_read_exact(fp, VENDOR_RAMDISK_NAME_SIZE, label, total_size))
                if r_off + r_size > vendor_ramdisk_size:
                    raise ValueError(
                        f"{label}: vendor ramdisk entry {idx} out of bounds ({r_off}+{r_size} > {vendor_ramdisk_size})"
                    )
                comp = detect_compression(_peek_magic(fp, rd_base + r_off, r_size, total_size))
                table_entries.append(
                    {
                        "index": idx,
                        "size": r_size,
                        "offset": r_off,
                        "type": r_type,
                        "type_name": VENDOR_RAMDISK_TYPES.get(r_type, f"type_{r_type}"),
                        "name": r_name,
                        "compression": comp,
                    }
                )
            if bootconfig_size > 0:
                fp.seek(bc_off)
                bootconfig_text = (
                    _read_exact(fp, bootconfig_size, label, total_size).rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                )
        else:
            if total_size < min_size:
                raise ValueError(
                    f"{label}: truncated VNDRBOOT v{header_version} image (size={total_size}, need>={min_size})"
                )

        rd_comp = (
            table_entries[0]["compression"]
            if table_entries
            else detect_compression(_peek_magic(fp, rd_base, vendor_ramdisk_size, total_size))
        )
        dtb_valid = _is_valid_fdt_blob(fp, dtb_off, dtb_size, total_size, allow_concatenated=True)
        return {
            "format": "vendor_boot",
            "magic": "VNDRBOOT",
            "header_version": header_version,
            "file_size": total_size,
            "has_avb_footer": has_avb_footer,
            "page_size": page_size,
            "header_size": header_size,
            "kernel_addr": kernel_addr,
            "ramdisk_addr": ramdisk_addr,
            "tags_addr": tags_addr,
            "dtb_addr": dtb_addr,
            "dtb_offset": dtb_off,
            "dtb_size": dtb_size,
            "dtb_valid": dtb_valid,
            "vendor_ramdisk_size": vendor_ramdisk_size,
            "ramdisk_compression": rd_comp,
            "product_name": product_name,
            "cmdline": cmdline.strip(),
            "ramdisk_table": table_entries,
            "bootconfig_size": bootconfig_size,
            "bootconfig": bootconfig_text,
        }

    if struct.unpack(">I", magic8[:4])[0] == DTBO_MAGIC:
        if total_size < 32:
            raise ValueError(f"{label}: truncated DTBO header ({total_size} bytes)")
        fp.seek(0)
        magic_be, dtbo_total, hdr_sz, entry_sz, entry_cnt, entries_off, page_sz, ver = struct.unpack(
            ">8I", _read_exact(fp, 32, label, total_size)
        )
        if hdr_sz < 32 or dtbo_total < hdr_sz or total_size < dtbo_total:
            raise ValueError(
                f"{label}: invalid/truncated DTBO image (total_size={total_size}, dtbo_total={dtbo_total}, hdr_sz={hdr_sz})"
            )
        if entry_cnt > 4096:
            raise ValueError(f"{label}: excessive DTBO entry_count={entry_cnt}")
        if entry_cnt > 0 and (entry_sz < 32 or entries_off < hdr_sz or entries_off + entry_cnt * entry_sz > dtbo_total):
            raise ValueError(
                f"{label}: invalid DTBO table bounds (entries_off={entries_off}, count={entry_cnt}, entry_sz={entry_sz}, total={dtbo_total})"
            )
        min_payload_off = entries_off + entry_cnt * entry_sz
        valid_fdt_entries = 0
        dtbo_bound = min(dtbo_total, total_size)
        for idx in range(entry_cnt):
            fp.seek(entries_off + idx * entry_sz)
            dt_size, dt_offset = struct.unpack(">2I", _read_exact(fp, 8, label, total_size))
            if dt_size == 0 or dt_offset < min_payload_off or dt_offset + dt_size > dtbo_total or dt_offset + dt_size > total_size:
                raise ValueError(
                    f"{label}: DTBO entry {idx} payload out of bounds (offset={dt_offset}, size={dt_size}, total={dtbo_total}, file={total_size})"
                )
            if _is_valid_fdt_blob(fp, dt_offset, dt_size, dtbo_bound):
                valid_fdt_entries += 1
        return {
            "format": "dtbo",
            "magic": f"0x{magic_be:08x}",
            "version": ver,
            "file_size": total_size,
            "has_avb_footer": has_avb_footer,
            "table_total_size": dtbo_total,
            "header_size": hdr_sz,
            "entry_size": entry_sz,
            "entry_count": entry_cnt,
            "valid_fdt_entries": valid_fdt_entries,
            "all_entries_valid_fdt": entry_cnt > 0 and valid_fdt_entries == entry_cnt,
            "entries_offset": entries_off,
            "page_size": page_sz,
        }

    if magic8[:4] == AVB_MAGIC:
        # Per AOSP libavb/avb_vbmeta_image.h: AvbVBMetaImageHeader is 256 bytes, big-endian.
        if total_size < 256:
            raise ValueError(f"{label}: truncated AVB0 vbmeta header ({total_size} bytes, need >=256)")
        fp.seek(0)
        avb_hdr = _read_exact(fp, 256, label, total_size)
        (
            _magic,
            req_major,
            req_minor,
            auth_sz,
            aux_sz,
            algo_type,
            hash_off,
            hash_sz,
            sig_off,
            sig_sz,
            pk_off,
            pk_sz,
            pkm_off,
            pkm_sz,
            desc_off,
            desc_sz,
        ) = struct.unpack_from(">4sIIQQIQQQQQQQQQQ", avb_hdr, 0)
        if (auth_sz % 64) != 0 or (aux_sz % 64) != 0:
            raise ValueError(f"{label}: AVB0 block sizes not 64-byte aligned (auth={auth_sz}, aux={aux_sz})")
        need_size = 256 + auth_sz + aux_sz
        if total_size < need_size:
            raise ValueError(f"{label}: truncated AVB0 vbmeta image (size={total_size}, need>={need_size})")
        if hash_off + hash_sz > auth_sz or sig_off + sig_sz > auth_sz:
            raise ValueError(f"{label}: AVB0 auth block offsets out of bounds")
        if pk_off + pk_sz > aux_sz or pkm_off + pkm_sz > aux_sz or desc_off + desc_sz > aux_sz:
            raise ValueError(f"{label}: AVB0 aux block offsets out of bounds")
        return {
            "format": "vbmeta",
            "magic": "AVB0",
            "required_libavb_version": f"{req_major}.{req_minor}",
            "algorithm_type": algo_type,
            "auth_data_block_size": auth_sz,
            "aux_data_block_size": aux_sz,
            "file_size": total_size,
            "has_avb_footer": has_avb_footer,
        }

    raise ValueError(f"{label}: unrecognized Android image magic {magic8!r}")


def parse_boot_image_bytes(data: bytes, name: str = "") -> dict[str, Any]:
    return parse_boot_image_stream(io.BytesIO(data), name=name)


def _inspect_zip_archive(
    zf: zipfile.ZipFile,
    out: dict[str, Any],
    hints: set[str],
    archive_hint: str = "",
) -> bool:
    """Inspect boot images in zf. Returns True if this archive contributed any selected image."""
    contributed = False
    names = zf.namelist()
    for member in names:
        base = Path(member).name
        if base in BOOT_IMAGE_FILENAMES and base not in out:
            contributed = True
            try:
                with zf.open(member) as src_fp, tempfile.TemporaryFile() as spool:
                    shutil.copyfileobj(src_fp, spool, length=1024 * 1024)
                    spool.seek(0)
                    out[base] = parse_boot_image_stream(spool, name=base)
            except (ValueError, struct.error, OSError, zipfile.BadZipFile) as exc:
                out[base] = {"format": "unknown", "error": str(exc)}

    if contributed and archive_hint:
        hints.add(archive_hint)

    # Spool nested Google/GrapheneOS image-<device>-*.zip to a temp file on disk (never RAM!).
    # Record the nested archive's codename hint ONLY when it actually contributes selected image(s).
    for member in names:
        base = Path(member).name
        if base.startswith("image-") and base.endswith(".zip"):
            m_img = re.match(r"^image-([a-z0-9_]+)-.+\.zip$", base, re.IGNORECASE)
            nested_hint = m_img.group(1).lower() if m_img else ""
            try:
                with zf.open(member) as src_fp, tempfile.TemporaryFile() as nested_spool:
                    shutil.copyfileobj(src_fp, nested_spool, length=1024 * 1024)
                    nested_spool.seek(0)
                    with zipfile.ZipFile(nested_spool) as nested_zf:
                        if _inspect_zip_archive(nested_zf, out, hints, archive_hint=nested_hint):
                            contributed = True
            except (zipfile.BadZipFile, OSError) as exc:
                out[base] = {"format": "unknown", "error": f"nested zip error: {exc}"}
    return contributed


def extract_image_product_hints(images: dict[str, Any], source_path: Path | None = None) -> set[str]:
    """Extract normalized product/codename hints from parsed boot images and archive/dir names."""
    hints: set[str] = set()
    meta = images.get("_meta")
    if isinstance(meta, dict):
        for h in meta.get("product_hints") or []:
            if isinstance(h, str) and h.strip():
                hints.add(h.strip().lower())

    if source_path is not None:
        stem = source_path.name.lower()
        for pat in (
            r"^image-([a-z0-9_]+)-",
            r"^([a-z0-9_]+)-(?:install|factory|ota)-",
            r"^([a-z0-9_]+)-(?:boot|init_boot|vendor_boot|vendor_kernel_boot|dtbo)\.img$",
            r"^phase\d+-([a-z0-9_]+)$",
        ):
            m = re.match(pat, stem)
            if m:
                hints.add(m.group(1))

    for key, info in images.items():
        if key.startswith("_") or not isinstance(info, dict):
            continue
        pname = str(info.get("product_name") or "").strip().lower()
        if pname and re.fullmatch(r"[a-z0-9_-]{2,32}", pname):
            hints.add(pname)
        for text_key in ("cmdline", "bootconfig"):
            txt = str(info.get(text_key) or "")
            for m in re.finditer(r'androidboot\.hardware\s*=\s*"?([a-zA-Z0-9_-]+)"?', txt):
                hw = m.group(1).lower()
                if hw not in GENERIC_HARDWARE_HINTS:
                    hints.add(hw)
    return hints


def inspect_image_source(path: Path) -> dict[str, Any]:
    """Inspect a boot image file, a directory of boot images, or a factory zip (spooled on disk)."""
    images: dict[str, Any] = {}
    hints: set[str] = set()
    if path.is_dir():
        for fname in BOOT_IMAGE_FILENAMES:
            cand = path / fname
            if cand.is_file():
                with cand.open("rb") as fp:
                    try:
                        images[fname] = parse_boot_image_stream(fp, name=fname)
                    except (ValueError, struct.error, OSError) as exc:
                        images[fname] = {"format": "unknown", "error": str(exc), "file_size": cand.stat().st_size}
    elif path.is_file() and path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            _inspect_zip_archive(zf, images, hints)
    elif path.is_file():
        with path.open("rb") as fp:
            try:
                images[path.name] = parse_boot_image_stream(fp, name=path.name)
            except (ValueError, struct.error, OSError) as exc:
                images[path.name] = {"format": "unknown", "error": str(exc), "file_size": path.stat().st_size}
    else:
        raise FileNotFoundError(f"Image source not found: {path}")

    all_hints = sorted(hints | extract_image_product_hints(images, source_path=path))
    if all_hints:
        images["_meta"] = {"source": str(path), "product_hints": all_hints}
    return images


def list_adb_devices(adb: str) -> list[tuple[str, str]]:
    res = run([adb, "devices", "-l"])
    devices: list[tuple[str, str]] = []
    for line in res.stdout.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            devices.append((parts[0], parts[1]))
    return devices


def list_fastboot_devices(fastboot: str) -> list[tuple[str, str]]:
    res = run([fastboot, "devices", "-l"])
    devices: list[tuple[str, str]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            devices.append((parts[0], parts[1]))
    return devices


def parse_fastboot_getvar(output: str) -> dict[str, str]:
    """Parse `fastboot getvar all` lines while preserving colons inside values."""
    parsed: dict[str, str] = {}
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("(bootloader)"):
            line = line[len("(bootloader)") :].strip()
        if not line or line.startswith("all:") or line.startswith("Finished"):
            continue
        m = TWO_PART_FASTBOOT_RE.match(line)
        if m:
            key = f"{m.group(1).lower()}:{m.group(2).strip()}"
            parsed[key] = m.group(3).strip()
        elif ":" in line:
            key, val = line.split(":", 1)
            parsed[key.strip()] = val.strip()
    return parsed


def _parse_int_size(raw: str | None) -> int | None:
    if not raw:
        return None
    text = raw.strip()
    try:
        return int(text, 16) if text.lower().startswith("0x") else int(text, 10)
    except ValueError:
        if re.fullmatch(r"[0-9a-fA-F]+", text):
            try:
                return int(text, 16)
            except ValueError:
                return None
        return None


def classify_fastboot_layout(kv: dict[str, str]) -> dict[str, Any]:
    """Infer boot partition layout, sizes, A/B slot scheme, and bootctrl hint from fastboot getvar all."""
    part_sizes: dict[str, int] = {}
    part_types: dict[str, str] = {}
    has_slot_map: dict[str, bool] = {}
    for k, v in kv.items():
        if k.startswith("partition-size:"):
            pname = k.split(":", 1)[1].strip()
            sz = _parse_int_size(v)
            if sz is not None:
                part_sizes[pname] = sz
        elif k.startswith("partition-type:"):
            pname = k.split(":", 1)[1].strip()
            vclean = v.strip()
            if vclean:
                part_types[pname] = vclean
        elif k.startswith("has-slot:"):
            pname = k.split(":", 1)[1].strip()
            vlow = v.strip().lower()
            if vlow in ("yes", "true", "1"):
                has_slot_map[pname] = True
            elif vlow in ("no", "false", "0"):
                has_slot_map[pname] = False

    def part_size(*candidates: str) -> int | None:
        for cand in candidates:
            sz = part_sizes.get(cand)
            if sz is not None and sz > 0:
                return sz
        return None

    def part_present(base: str) -> bool:
        candidates = (f"{base}_a", f"{base}_b", base)
        return (
            any(part_sizes.get(c, 0) > 0 for c in candidates)
            or any(c in part_types for c in candidates)
            or has_slot_map.get(base) is True
        )

    current_slot_norm = str(kv.get("current-slot") or "").strip().lstrip("_").lower()
    has_valid_current_slot = current_slot_norm in ("a", "b")
    slot_count_raw = _parse_int_size(kv.get("slot-count"))
    has_ab = bool(
        (slot_count_raw is not None and slot_count_raw >= 2)
        or has_valid_current_slot
        or any(has_slot_map.values())
        or any(p.endswith(("_a", "_b")) and sz > 0 for p, sz in part_sizes.items())
        or any(p.endswith(("_a", "_b")) for p in part_types)
    )

    boot_sz = part_size("boot_a", "boot_b", "boot")
    init_boot_sz = part_size("init_boot_a", "init_boot_b", "init_boot")
    vendor_boot_sz = part_size("vendor_boot_a", "vendor_boot_b", "vendor_boot")
    vendor_kboot_sz = part_size("vendor_kernel_boot_a", "vendor_kernel_boot_b", "vendor_kernel_boot")
    dtbo_sz = part_size("dtbo_a", "dtbo_b", "dtbo")

    has_part_table = bool(part_sizes) or bool(part_types) or bool(has_slot_map)
    boot_present = part_present("boot")
    init_boot_present = part_present("init_boot")
    vendor_boot_present = part_present("vendor_boot")
    vendor_kboot_present = part_present("vendor_kernel_boot")
    dtbo_present = part_present("dtbo")
    has_super = part_present("super")
    has_devinfo = part_present("devinfo")
    has_misc = part_present("misc")
    has_qcom_parts = any(part_present(p) for p in QCOM_PARTITIONS)

    bl_str = kv.get("version-bootloader", "")
    variant_str = kv.get("variant", "")
    detected_soc = ""
    for text in (bl_str, variant_str):
        m_soc = QCOM_SOC_RE.search(text)
        if m_soc:
            detected_soc = m_soc.group(1).lower()
            break
    is_qcom = bool(has_qcom_parts or detected_soc or QCOM_VARIANT_RE.search(variant_str))

    if vendor_kboot_present and init_boot_present:
        layout = "header-v4-5part"
        inferred_hdr = 4
    elif vendor_kboot_present:
        layout = "header-v4-vendor-kernel-boot"
        inferred_hdr = 4
    elif init_boot_present and vendor_boot_present:
        layout = "header-v4-init-boot"
        inferred_hdr = 4
    elif vendor_boot_present:
        layout = "header-v4-classic"
        inferred_hdr = 4
    elif boot_present:
        layout = "header-v2-legacy"
        inferred_hdr = 2
    else:
        layout = "unknown"
        inferred_hdr = 4

    if not has_ab:
        bootctrl_hint = "none"
    elif is_qcom:
        bootctrl_hint = "gpt-ab (verify on hardware; keep none initially)"
    elif has_devinfo:
        bootctrl_hint = "devinfo (or verify gpt-ab/bcb)"
    elif has_misc:
        bootctrl_hint = "gpt-ab or bcb"
    else:
        bootctrl_hint = "gpt-ab"

    return {
        "product": kv.get("product", ""),
        "variant": variant_str,
        "hw_revision": kv.get("hw-revision", ""),
        "bootloader": bl_str,
        "baseband": kv.get("version-baseband", ""),
        "unlocked": kv.get("unlocked", ""),
        "secure": kv.get("secure", ""),
        "current_slot": kv.get("current-slot", ""),
        "slot_count": slot_count_raw or (2 if has_ab else 0),
        "has_ab": has_ab,
        "has_super": has_super,
        "has_devinfo": has_devinfo,
        "has_misc": has_misc,
        "is_qcom": is_qcom,
        "detected_soc": detected_soc,
        "has_init_boot": init_boot_present if has_part_table else None,
        "has_vendor_boot": vendor_boot_present if has_part_table else None,
        "has_vendor_kernel_boot": vendor_kboot_present if has_part_table else None,
        "has_dtbo": dtbo_present if has_part_table else None,
        "layout": layout,
        "inferred_header_version": inferred_hdr,
        "bootctrl_hint": bootctrl_hint,
        "partition_sizes": {
            "boot": boot_sz,
            "init_boot": init_boot_sz,
            "vendor_boot": vendor_boot_sz,
            "vendor_kernel_boot": vendor_kboot_sz,
            "dtbo": dtbo_sz,
            "super": part_size("super"),
            "userdata": part_size("userdata"),
        },
        "all_partition_sizes": part_sizes,
        "all_partition_types": part_types,
        "has_slot": has_slot_map,
    }


def _extract_boot_device(cmdline: str, bootconfig: str, props: dict[str, str]) -> str:
    if props.get("ro.boot.boot_devices"):
        return props["ro.boot.boot_devices"].split(",")[0].strip()
    for text in (bootconfig, cmdline):
        m = re.search(r'androidboot\.boot_devices\s*=\s*"?([^\s"]+)"?', text)
        if m:
            return m.group(1).split(",")[0].strip()
    return ""


def _split_base_offset(addr: int | None, base: int) -> str:
    if addr is None:
        return "0x00000000"
    if addr >= base:
        return f"0x{addr - base:08x}"
    return f"0x{addr:08x}"


DEVICES_DIR = Path(__file__).resolve().parent.parent / "devices"


def _shell_quote_double(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


def _load_known_device_aliases() -> dict[str, tuple[str, list[str]]]:
    """Scan devices/*/device.env to map lowercase device/SKU aliases to (canonical_codename, known_aliases)."""
    aliases: dict[str, tuple[str, list[str]]] = {}
    if not DEVICES_DIR.is_dir():
        return aliases
    for env_path in sorted(DEVICES_DIR.glob("*/device.env")):
        fields: dict[str, str] = {}
        try:
            text = env_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r'^([A-Z0-9_]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s#]+))', line)
            if m:
                key = m.group(1)
                val = next(g for g in m.groups()[1:] if g is not None)
                fields[key] = val.strip()
        codename = (fields.get("DEVICE_CODENAME") or env_path.parent.name).strip().lower()
        if not codename:
            continue
        raw_products = [
            tok.strip()
            for tok in re.split(r"[\s,]+", fields.get("FASTBOOT_PRODUCTS", ""))
            if tok.strip()
        ]
        known_aliases = list(dict.fromkeys([codename, *raw_products]))
        for alias in known_aliases:
            aliases[alias.lower()] = (codename, known_aliases)
    return aliases


def _canonicalize_device_codename(
    name: str,
    aliases: dict[str, tuple[str, list[str]]] | None = None,
) -> str:
    norm = name.strip().lower()
    if not norm:
        return ""
    alias_map = _load_known_device_aliases() if aliases is None else aliases
    hit = alias_map.get(norm)
    return hit[0] if hit is not None else norm


def _infer_device_codename(adb_info: dict[str, Any] | None, fastboot_info: dict[str, Any] | None) -> str:
    aliases = _load_known_device_aliases()
    fb_prod = (fastboot_info or {}).get("product") or ""
    if fb_prod:
        return _canonicalize_device_codename(str(fb_prod), aliases)
    props = (adb_info or {}).get("props") or {}
    for key in ("ro.product.device", "ro.build.product"):
        if props.get(key):
            return _canonicalize_device_codename(str(props[key]), aliases)
    return ""


def generate_device_env_draft(
    *,
    adb_info: dict[str, Any] | None = None,
    fastboot_info: dict[str, Any] | None = None,
    image_info: dict[str, Any] | None = None,
) -> str:
    """Synthesize a safe, bash-sourceable draft device.env from triage/image evidence."""
    props = (adb_info or {}).get("props") or {}
    fb = fastboot_info or {}
    imgs = image_info or {}
    aliases = _load_known_device_aliases()

    codename = _infer_device_codename(adb_info, fastboot_info)
    if not codename and imgs:
        img_hints = {_canonicalize_device_codename(h, aliases) for h in extract_image_product_hints(imgs)}
        img_hints.discard("")
        if len(img_hints) == 1:
            codename = next(iter(img_hints))
    codename = codename or "unknown"
    model = (props.get("ro.product.model") or f"Unknown ({codename})").strip()

    fb_soc = str(fb.get("detected_soc") or "").strip().lower()
    if not fb_soc:
        for text in (str(fb.get("bootloader") or ""), str(fb.get("variant") or "")):
            m_soc = QCOM_SOC_RE.search(text)
            if m_soc:
                fb_soc = m_soc.group(1).lower()
                break

    def _has_qcom_hw_token(text: str) -> bool:
        return bool(re.search(r'androidboot\.hardware\s*=\s*"?qcom"?\b', text, re.IGNORECASE))

    is_qcom_from_imgs = any(
        isinstance(info, dict)
        and (
            _has_qcom_hw_token(str(info.get("cmdline") or ""))
            or _has_qcom_hw_token(str(info.get("bootconfig") or ""))
        )
        for k, info in imgs.items()
        if not k.startswith("_")
    )
    is_qcom_from_adb = _has_qcom_hw_token(str((adb_info or {}).get("cmdline") or "")) or _has_qcom_hw_token(
        str((adb_info or {}).get("bootconfig") or "")
    )
    is_qcom_from_fb = bool(
        fb.get("is_qcom")
        or fb_soc
        or QCOM_VARIANT_RE.search(str(fb.get("variant") or ""))
        or any(
            any(f"{p}{sfx}" in (fb.get("all_partition_sizes") or {}) or f"{p}{sfx}" in (fb.get("all_partition_types") or {}) for sfx in ("_a", "_b", ""))
            for p in QCOM_PARTITIONS
        )
    )
    is_qcom_hint = bool(is_qcom_from_fb or is_qcom_from_imgs or is_qcom_from_adb)

    soc = (
        props.get("ro.soc.model")
        or props.get("ro.board.platform")
        or props.get("ro.hardware")
        or fb_soc
        or ("qcom" if is_qcom_hint else "")
        or "unknown"
    ).strip().lower()
    is_qcom_soc = bool(is_qcom_hint or soc.startswith(QCOM_SOC_PREFIXES))

    boot_img: dict[str, Any] = imgs.get("boot.img") or {}
    init_boot_img: dict[str, Any] = imgs.get("init_boot.img") or {}
    vendor_boot_img: dict[str, Any] = imgs.get("vendor_boot.img") or {}
    vendor_kboot_img: dict[str, Any] = imgs.get("vendor_kernel_boot.img") or {}
    has_dtbo_img = isinstance(imgs.get("dtbo.img"), dict) and imgs["dtbo.img"].get("format") == "dtbo"

    # Support renamed standalone images (e.g. flame-boot.img) by falling back to parsed image role.
    for fname, info in imgs.items():
        if fname.startswith("_") or not isinstance(info, dict):
            continue
        fmt = info.get("format")
        if fmt == "boot":
            if info.get("kernel_size", 0) > 0 and not boot_img:
                boot_img = info
            elif (
                info.get("header_version") == 4
                and info.get("kernel_size", 0) == 0
                and info.get("ramdisk_size", 0) > 0
                and not init_boot_img
            ):
                init_boot_img = info
        elif fmt == "vendor_boot":
            if "vendor_kernel_boot" in fname.lower():
                if not vendor_kboot_img:
                    vendor_kboot_img = info
            elif not vendor_boot_img:
                vendor_boot_img = info
        elif fmt == "dtbo":
            has_dtbo_img = True

    valid_boot = boot_img if (boot_img.get("format") == "boot" and boot_img.get("kernel_size", 0) > 0) else {}
    valid_init_boot = (
        init_boot_img
        if (
            init_boot_img.get("format") == "boot"
            and init_boot_img.get("header_version") == 4
            and init_boot_img.get("kernel_size", 0) == 0
            and init_boot_img.get("ramdisk_size", 0) > 0
        )
        else {}
    )
    draft_warnings: list[str] = []
    if init_boot_img and not valid_init_boot:
        err_detail = init_boot_img.get("error") or (
            f"header_version={init_boot_img.get('header_version')}, "
            f"kernel_size={init_boot_img.get('kernel_size')}, "
            f"ramdisk_size={init_boot_img.get('ramdisk_size')}"
        )
        draft_warnings.append(
            f"ignored invalid init_boot.img ({err_detail}; requires ANDROID! v4 with kernel_size=0 and ramdisk_size>0)"
        )

    valid_vkboot = vendor_kboot_img if vendor_kboot_img.get("format") == "vendor_boot" else {}
    valid_vboot = vendor_boot_img if vendor_boot_img.get("format") == "vendor_boot" else {}
    if valid_vkboot and (
        not valid_vboot
        or valid_vkboot.get("dtb_size")
        or valid_vkboot.get("cmdline")
        or valid_vkboot.get("bootconfig")
    ):
        primary_vboot = valid_vkboot
    else:
        primary_vboot = valid_vboot

    header_ver = (
        valid_boot.get("header_version")
        if isinstance(valid_boot.get("header_version"), int)
        else fb.get("inferred_header_version", 4)
    )
    is_tensor_g5 = soc in ("lga", "laguna", "g5", "tensor g5", "google tensor g5") or codename in (
        "frankel",
        "blazer",
        "mustang",
        "rango",
    )
    if is_tensor_g5 and soc in ("unknown", "laguna", "g5", "tensor g5", "google tensor g5", codename):
        soc = "lga"

    boot_has_ramdisk = bool(valid_boot and valid_boot.get("ramdisk_size", 0) > 0)
    if boot_has_ramdisk and (bool(valid_init_boot) or fb.get("has_init_boot") is True):
        draft_warnings.append(
            f"conflict: boot.img carries a ramdisk (ramdisk_size={valid_boot['ramdisk_size']}) alongside init_boot; "
            'keeping HAS_INIT_BOOT="0" — verify partition layout before building'
        )
        has_init_boot = 0
    else:
        has_init_boot = (
            1
            if (
                header_ver >= 4
                and (
                    fb.get("has_init_boot") is True
                    or bool(valid_init_boot)
                    or (
                        is_tensor_g5
                        and fb.get("has_init_boot") is None
                        and not boot_has_ramdisk
                        and not init_boot_img
                    )
                )
            )
            else 0
        )
    has_vendor_kboot = (
        1
        if (
            header_ver >= 3
            and (
                fb.get("has_vendor_kernel_boot")
                or bool(valid_vkboot)
                or (is_tensor_g5 and header_ver >= 4 and fb.get("has_vendor_kernel_boot") is None)
            )
        )
        else 0
    )
    has_vendor_boot = (
        1
        if (
            header_ver >= 3
            and (
                fb.get("has_vendor_boot")
                or bool(valid_vboot)
                or (is_tensor_g5 and header_ver >= 4 and fb.get("has_vendor_boot") is None)
                or (not has_vendor_kboot and fb.get("has_vendor_boot") is None)
            )
        )
        else 0
    )

    if soc == "gs101":
        kernel_backend = "grapheneos-6.1"
    elif is_tensor_g5:
        kernel_backend = "grapheneos-6.18"
    elif header_ver <= 2 or is_qcom_soc:
        kernel_backend = "mainline"
    else:
        kernel_backend = "grapheneos-6.1"

    # Preserve DTBO when fastboot or dtbo.img proves a DTBO partition/image exists (e.g. Qualcomm
    # ABL Header v4 devices such as Sony Xperia 1 IV / SM8450 that require DTBO matching on mainline).
    # Keep explicit fastboot absence (`has_dtbo=False`) distinct from missing evidence (`None`).
    if has_dtbo_img or fb.get("has_dtbo") is True:
        has_dtbo = 1
    elif fb.get("has_dtbo") is False:
        has_dtbo = 0
    elif kernel_backend == "mainline":
        has_dtbo = 0
    else:
        has_dtbo = 1 if header_ver >= 4 else 0

    if codename in ("frankel", "blazer", "mustang"):
        kleaf_target = "muzel"
    elif codename in ("raven", "oriole"):
        kleaf_target = "raviole"
    else:
        kleaf_target = codename
    kleaf_build_script = (
        f"build_{kleaf_target}.sh"
        if kernel_backend.startswith("grapheneos-") and kleaf_target and kleaf_target != "unknown"
        else ""
    )

    rd_comp_candidates = (
        primary_vboot.get("ramdisk_compression"),
        valid_vboot.get("ramdisk_compression"),
        valid_vkboot.get("ramdisk_compression"),
        valid_init_boot.get("ramdisk_compression") if has_init_boot else "",
        valid_boot.get("ramdisk_compression"),
    )
    rd_comp = next((c for c in rd_comp_candidates if c in ("lz4", "gzip")), "gzip" if header_ver <= 2 else "lz4")

    k_comp = valid_boot.get("kernel_compression", "")
    if k_comp == "uncompressed":
        kernel_image = "Image"
    elif k_comp == "gzip":
        kernel_image = "Image.gz"
    elif k_comp == "lz4":
        kernel_image = "Image.lz4"
    elif is_qcom_soc and header_ver >= 3:
        kernel_image = "Image"
    elif kernel_backend == "mainline":
        kernel_image = "Image.gz"
    else:
        kernel_image = "Image.lz4"

    part_sizes = fb.get("partition_sizes") or {}
    boot_part_sz = part_sizes.get("boot") or 67108864
    init_boot_part_sz = part_sizes.get("init_boot") or 8388608
    vboot_part_sz = part_sizes.get("vendor_boot") or 67108864
    vkboot_part_sz = part_sizes.get("vendor_kernel_boot") or 67108864
    dtbo_part_sz = part_sizes.get("dtbo") or 16777216

    addr_src = primary_vboot if primary_vboot else boot_img
    boot_page_size = boot_img.get("page_size") or 4096
    vendor_page_size = (
        valid_vkboot.get("page_size")
        or valid_vboot.get("page_size")
        or (4096 if is_qcom_soc else (2048 if header_ver >= 3 else boot_page_size))
    )
    k_addr = addr_src.get("kernel_addr")
    r_addr = addr_src.get("ramdisk_addr")
    t_addr = addr_src.get("tags_addr")
    d_addr = addr_src.get("dtb_addr")
    base_val = 0x00000000 if (k_addr is not None or is_qcom_soc) else 0x10000000
    k_off = _split_base_offset(k_addr, base_val) if k_addr is not None else "0x00008000"
    r_off = _split_base_offset(r_addr, base_val) if r_addr is not None else "0x01000000"
    t_off = _split_base_offset(t_addr, base_val) if t_addr is not None else "0x00000100"
    d_off = _split_base_offset(d_addr, base_val) if d_addr is not None else "0x01f00000"

    stock_cmdline = (
        primary_vboot.get("cmdline")
        or valid_vboot.get("cmdline")
        or valid_vkboot.get("cmdline")
        or boot_img.get("cmdline")
        or (adb_info or {}).get("cmdline", "")
    ).strip()
    if stock_cmdline:
        cleaned = " ".join(tok for tok in stock_cmdline.split() if tok != "cgroup.memory=nokmem")
        for extra in ("systemd.unified_cgroup_hierarchy=1", "selinux=0"):
            if extra not in cleaned.split():
                cleaned = f"{cleaned} {extra}".strip()
        if header_ver >= 4 and "bootconfig" not in cleaned.split():
            cleaned = f"{cleaned} bootconfig".strip()
        cmdline_val = cleaned
    else:
        cmdline_val = "systemd.unified_cgroup_hierarchy=1 selinux=0" + (" bootconfig" if header_ver >= 4 else "")

    bootconfig_val = (
        primary_vboot.get("bootconfig")
        or valid_vboot.get("bootconfig")
        or valid_vkboot.get("bootconfig")
        or (adb_info or {}).get("bootconfig")
        or ""
    ).strip()
    boot_dev = _extract_boot_device(stock_cmdline, bootconfig_val, props)
    if not bootconfig_val and header_ver >= 4 and boot_dev:
        bootconfig_val = f"androidboot.boot_devices={boot_dev}"

    is_gs101 = soc == "gs101"
    rt_flag = "1" if is_gs101 else "0"
    bootloader = fb.get("bootloader") or props.get("ro.bootloader") or ""
    bootctrl_hint = fb.get("bootctrl_hint") or ("gpt-ab (verify on hardware; keep none initially)" if is_qcom_soc else "none")

    fb_product_raw = str(fb.get("product") or "").strip()
    adb_device_raw = str(props.get("ro.product.device") or "").strip()
    known_aliases = aliases[codename][1] if codename in aliases else []
    fastboot_products_list = list(
        dict.fromkeys(
            p
            for p in (
                codename if codename != "unknown" else "",
                adb_device_raw,
                fb_product_raw,
                *known_aliases,
            )
            if p
        )
    )
    emit_fastboot_products = bool(
        (fb_product_raw and (fb_product_raw != codename or len(fastboot_products_list) > 1 or is_qcom_soc))
        or len(fastboot_products_list) > 1
    )

    any_avb_footer = any(
        isinstance(info, dict) and info.get("has_avb_footer") is True
        for k, info in imgs.items()
        if not k.startswith("_")
    )
    emit_avb_hash_footer = bool(any_avb_footer or (is_qcom_soc and header_ver >= 3))

    vboot_table = primary_vboot.get("ramdisk_table") or []
    detected_single_platform = len(vboot_table) == 1 and vboot_table[0].get("type_name") == "platform"
    emit_single_platform_ramdisk = bool(
        has_vendor_boot
        and header_ver >= 4
        and (detected_single_platform or (is_qcom_soc and not has_vendor_kboot and not vboot_table))
    )

    emit_dtbo_dts_files = bool(has_dtbo and kernel_backend == "mainline")

    lines = [
        "# DRAFT device profile generated by tools/triage.py — review all TODOs before flashing!",
        f"# Target: {model} ({codename} / SoC: {soc})",
        f"# Observed bootloader: {bootloader or '<unknown>'} | Suggested bootctrl after live verification: {bootctrl_hint}",
        *[f"# WARNING: {w}" for w in draft_warnings],
        "",
        f'DEVICE_CODENAME="{_shell_quote_double(codename)}"',
        f'DEVICE_NAME="{_shell_quote_double(model)}"',
        'DEVICE_ARCH="arm64"',
        f'DEVICE_SOC="{_shell_quote_double(soc)}"',
        'DEVICE_VERIFICATION_STATUS="experimental"  # Keep "experimental" until Stage 7 passes and hardware-verification.json is recorded',
        *(
            [
                f'FASTBOOT_PRODUCTS="{_shell_quote_double(" ".join(fastboot_products_list))}"  # TODO: add codename/regional model aliases reported by fastboot getvar product'
            ]
            if emit_fastboot_products
            else []
        ),
        "",
        "# Kernel backend: grapheneos-6.1 | grapheneos-6.18 | mainline",
        f'KERNEL_BACKEND="{kernel_backend}"',
        f'KLEAF_TARGET="{_shell_quote_double(kleaf_target)}"  # TODO: verify upstream Kleaf target',
        f'KLEAF_BUILD_SCRIPT="{_shell_quote_double(kleaf_build_script)}"',
        'MAINLINE_DEFCONFIG="defconfig"  # Used only when KERNEL_BACKEND="mainline"',
        "",
        f"# Boot image geometry (detected layout: {fb.get('layout', 'image-inferred')})",
        f'BOOT_HEADER_VERSION="{header_ver}"',
        f'HAS_INIT_BOOT="{has_init_boot}"',
        f'HAS_VENDOR_BOOT="{has_vendor_boot}"',
        f'HAS_VENDOR_KERNEL_BOOT="{has_vendor_kboot}"',
        f'HAS_DTBO="{has_dtbo}"',
        f'RAMDISK_COMPRESSION="{rd_comp}"',
        f'BOOT_PARTITION_SIZE="{boot_part_sz}"',
        f'INIT_BOOT_PARTITION_SIZE="{init_boot_part_sz}"',
        f'VENDOR_BOOT_PARTITION_SIZE="{vboot_part_sz}"',
        f'VENDOR_KERNEL_BOOT_PARTITION_SIZE="{vkboot_part_sz}"',
        f'DTBO_PARTITION_SIZE="{dtbo_part_sz}"',
        f'BOOT_PAGESIZE="{boot_page_size}"',
        f'VENDOR_BOOT_PAGESIZE="{vendor_page_size}"',
        f'KERNEL_BASE="0x{base_val:08x}"',
        f'KERNEL_OFFSET="{k_off}"',
        f'RAMDISK_OFFSET="{r_off}"',
        f'TAGS_OFFSET="{t_off}"',
        f'DTB_OFFSET="{d_off}"',
        "",
        "# Kernel artifacts (TODO: fill exact DTB filenames produced by kernel/build.sh)",
        'DTB_FILES=""  # TODO: e.g. qcom/sm8450-sony-xperia-nagara-pdx223.dtb or lga-*.dtb',
        *(
            [
                'DTBO_DTS_FILES=""  # TODO: mainline DTBO overlay .dts files (e.g. devices/<device>/dtbo-noop.dts) or set PREBUILT_DTBO'
            ]
            if emit_dtbo_dts_files
            else []
        ),
        f'DTBO_FILE="{"dtbo.img" if has_dtbo else ""}"  # For mainline with DTBO, set PREBUILT_DTBO, DTBO_FILES, or DTBO_DTS_FILES',
        f'KERNEL_IMAGE="{kernel_image}"',
        *(['AVB_HASH_FOOTER="1"'] if emit_avb_hash_footer else []),
        *(['VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK="1"'] if emit_single_platform_ramdisk else []),
        "",
        "# Storage / partitions",
        'ROOTFS_PARTITION="userdata"',
        'ROOTFS_LABEL="headless-root"',
        f'BOOT_DEVICE="{_shell_quote_double(boot_dev)}"',
        "",
        "# Kernel command line (derived from captured stock header/device; verify before flashing)",
        f'KERNEL_CMDLINE="{_shell_quote_double(cmdline_val)}"',
        "",
        "# Bootconfig entries (Header v4 vendor_boot / vendor_kernel_boot)",
        f'VENDOR_BOOTCONFIG="{_shell_quote_double(bootconfig_val)}"',
        "",
        "# Hardware modules & optional GS101 Bionic HAL bridges (disabled by default on non-GS101)",
        'WIFI_MODULE=""',
        'VENDOR_MODULES=""',
        'VENDOR_BLACKLIST_MODULES=""',
        'VENDOR_MODPROBE_OPTIONS=""',
        f'BUILD_TPU_RUNTIME="${{BUILD_TPU_RUNTIME:-{rt_flag}}}"',
        f'BUILD_CAMERA_RUNTIME="${{BUILD_CAMERA_RUNTIME:-{rt_flag}}}"',
        f'BUILD_GPU_RUNTIME="${{BUILD_GPU_RUNTIME:-{rt_flag}}}"',
        f'BUILD_SENSORS_RUNTIME="${{BUILD_SENSORS_RUNTIME:-{rt_flag}}}"',
        f'BUILD_GNSS_RUNTIME="${{BUILD_GNSS_RUNTIME:-{rt_flag}}}"',
        "",
        "# Anti-rollback safety policy: ALWAYS keep none until live-verified on real hardware!",
        'BOOTCTRL_BACKEND="none"',
        'BOOTCTRL_ALLOW_BOOTLOADERS=""',
        "",
    ]
    return "\n".join(lines)


def parse_adb_getprop(output: str) -> dict[str, str]:
    """Parse `adb shell getprop` lines of the form `[key]: [value]`."""
    props: dict[str, str] = {}
    for line in output.splitlines():
        m = re.match(r"^\[([^\]]+)\]:\s*\[(.*)\]$", line.strip())
        if m:
            props[m.group(1)] = m.group(2)
    return props


def inspect_adb_device(
    adb: str,
    serial: str,
    out_dir: Path | None,
    capture_profile: bool = False,
) -> dict[str, Any]:
    print(f"\n=== ADB device: {serial} ===")
    props_list = [
        "ro.product.device",
        "ro.product.model",
        "ro.product.board",
        "ro.board.platform",
        "ro.hardware",
        "ro.soc.manufacturer",
        "ro.soc.model",
        "ro.build.display.id",
        "ro.build.fingerprint",
        "ro.build.version.release",
        "ro.build.version.security_patch",
        "ro.build.ab_update",
        "ro.boot.dynamic_partitions",
        "ro.boot.boot_devices",
        "ro.boot.slot_suffix",
        "ro.boot.verifiedbootstate",
        "ro.boot.flash.locked",
        "sys.oem_unlock_allowed",
        "ro.oem_unlock_supported",
        "ro.bootloader",
        "gsm.version.baseband",
    ]
    full = run([adb, "-s", serial, "shell", "getprop"], timeout=20)
    if full.returncode != 0:
        err = (full.stderr or full.stdout).strip() or f"exit code {full.returncode}"
        print(f"  ADB shell unavailable ({err}); skipping shell inspection.")
        return {"serial": serial, "props": {}, "kernel": "", "cmdline": "", "bootconfig": "", "error": err}

    all_props = parse_adb_getprop(full.stdout)
    collected_props: dict[str, str] = {}
    for prop in props_list:
        val = all_props.get(prop, "")
        if val:
            collected_props[prop] = val
        print(f"  {prop:32s}: {val}")

    uname_res = run([adb, "-s", serial, "shell", "uname", "-a"])
    kernel_uname = uname_res.stdout.strip() if uname_res.returncode == 0 else ""
    if kernel_uname:
        print(f"  {'kernel':32s}: {kernel_uname}")

    info: dict[str, Any] = {
        "serial": serial,
        "props": collected_props,
        "kernel": kernel_uname,
        "cmdline": "",
        "bootconfig": "",
    }

    if out_dir is not None:
        target = out_dir / serial
        target.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        p = target / f"adb-getprop-{ts}.txt"
        p.write_text(full.stdout, encoding="utf-8")
        print(f"  Saved full getprop -> {p}")

        if capture_profile:
            cap_dir = target / f"adb-capture-{ts}"
            cap_dir.mkdir(parents=True, exist_ok=True)
            for fname, shell_cmd in ADB_CAPTURE_PROBES:
                pres = run([adb, "-s", serial, "shell", shell_cmd], timeout=25)
                body = (pres.stdout or "") + (("\n[stderr]\n" + pres.stderr) if pres.stderr else "")
                (cap_dir / fname).write_text(body, encoding="utf-8")
                if fname == "proc-cmdline.txt" and pres.returncode == 0 and "Permission denied" not in body:
                    info["cmdline"] = body.strip()
                elif fname == "proc-bootconfig.txt" and pres.returncode == 0 and "Permission denied" not in body:
                    info["bootconfig"] = body.strip()
            print(f"  Saved read-only ADB probes -> {cap_dir}")

    return info


def inspect_fastboot_device(fastboot: str, serial: str, out_dir: Path | None) -> dict[str, Any] | None:
    print(f"\n=== Fastboot device: {serial} ===")
    res = run([fastboot, "-s", serial, "getvar", "all"], timeout=20)
    combined = (res.stdout + "\n" + res.stderr).strip()
    if res.returncode != 0:
        print(f"  ERROR: fastboot getvar all exited with code {res.returncode}")
        if combined:
            print(combined)
        return None
    kv = parse_fastboot_getvar(combined)
    layout = classify_fastboot_layout(kv)

    summary_keys = [
        "product",
        "variant",
        "hw-revision",
        "version-bootloader",
        "version-baseband",
        "serialno",
        "secure",
        "unlocked",
        "current-slot",
        "slot-count",
        "slot-successful:a",
        "slot-successful:b",
        "slot-unbootable:a",
        "slot-unbootable:b",
        "slot-retry-count:a",
        "slot-retry-count:b",
        "is-userspace",
        "partition-size:boot",
        "partition-size:boot_a",
        "partition-size:boot_b",
        "partition-size:init_boot_a",
        "partition-size:init_boot_b",
        "partition-size:vendor_boot_a",
        "partition-size:vendor_boot_b",
        "partition-size:vendor_kernel_boot_a",
        "partition-size:vendor_kernel_boot_b",
        "partition-size:dtbo",
        "partition-size:dtbo_a",
        "partition-size:dtbo_b",
        "partition-size:devinfo",
        "partition-size:misc",
        "partition-size:super",
        "partition-size:userdata",
        "partition-size:metadata",
    ]
    for key in summary_keys:
        if key in kv:
            print(f"  {key:32s}: {kv[key]}")
    print(f"  {'inferred-boot-layout':32s}: {layout['layout']} (header v{layout['inferred_header_version']})")
    print(f"  {'inferred-bootctrl-hint':32s}: {layout['bootctrl_hint']}")

    if out_dir is not None:
        target = out_dir / serial
        target.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        p = target / f"fastboot-getvar-all-{ts}.txt"
        p.write_text(combined + "\n", encoding="utf-8")
        print(f"  Saved full getvar all -> {p}")

    return layout


def print_image_summary(images: dict[str, Any]) -> None:
    print("\n=== Boot Image Header Summary ===")
    for name, info in images.items():
        if name.startswith("_") or not isinstance(info, dict):
            continue
        fmt = info.get("format", "unknown")
        if fmt == "boot":
            avb_tag = " avb_footer=yes" if info.get("has_avb_footer") else ""
            print(
                f"  {name:24s}: ANDROID! v{info['header_version']} "
                f"page={info['page_size']} kernel={info['kernel_size']}({info['kernel_compression']}) "
                f"ramdisk={info['ramdisk_size']}({info['ramdisk_compression']}) "
                f"os={info.get('os_version') or '-'} patch={info.get('os_patch_level') or '-'}{avb_tag}"
            )
            if info.get("dtb_size"):
                print(f"    dtb_size={info['dtb_size']} dtb_addr=0x{info['dtb_addr']:08x}")
        elif fmt == "vendor_boot":
            frags = ", ".join(
                f"{e['type_name']}:{e['name'] or 'default'}({e['size']})" for e in info.get("ramdisk_table", [])
            )
            avb_tag = " avb_footer=yes" if info.get("has_avb_footer") else ""
            print(
                f"  {name:24s}: VNDRBOOT v{info['header_version']} "
                f"page={info['page_size']} dtb={info['dtb_size']} "
                f"bootconfig={info['bootconfig_size']} frags=[{frags or 'single'}]{avb_tag}"
            )
        elif fmt == "dtbo":
            avb_tag = " avb_footer=yes" if info.get("has_avb_footer") else ""
            print(f"  {name:24s}: DTBO v{info['version']} entries={info['entry_count']} size={info['file_size']}{avb_tag}")
        else:
            err = f" ({info['error']})" if info.get("error") else ""
            print(f"  {name:24s}: {fmt} size={info.get('file_size', 0)}{err}")


def validate_image_device_match(
    *,
    device_codename: str,
    image_info: dict[str, Any],
    allow_mismatch: bool = False,
) -> tuple[bool, str]:
    """Require explicit product agreement before merging stock images with a connected device."""
    if allow_mismatch:
        return True, "image mismatch check bypassed (--allow-image-mismatch)"
    aliases = _load_known_device_aliases()
    canon_device = _canonicalize_device_codename(device_codename, aliases)
    if not canon_device:
        return False, "cannot verify image-to-device match because connected device codename is unknown"
    raw_hints = extract_image_product_hints(image_info)
    if not raw_hints:
        return (
            False,
            f"images contain no product/codename hints to verify against connected device '{canon_device}' "
            "(pass --allow-image-mismatch to combine explicitly)",
        )
    hints = {_canonicalize_device_codename(h, aliases) for h in raw_hints}
    hints.discard("")
    if len(hints) > 1:
        return (
            False,
            f"images contain conflicting product hints {sorted(hints)}; cannot verify single identity for '{canon_device}'",
        )
    if canon_device not in hints:
        return (
            False,
            f"image product hints {sorted(hints)} do not match connected device '{canon_device}'",
        )
    return True, f"verified image product match for '{canon_device}'"


def write_profile_bundle(
    dest_dir: Path,
    adb_info: dict[str, Any] | None,
    fastboot_info: dict[str, Any] | None,
    image_info: dict[str, Any] | None,
    *,
    allow_image_mismatch: bool = False,
) -> None:
    """Write triage-summary.json + device.env.draft, preserving prior ADB/fastboot/image sections."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    summary_path = dest_dir / "triage-summary.json"
    existing: dict[str, Any] = {}
    if summary_path.is_file():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}

    valid_new_adb = adb_info if (adb_info and not adb_info.get("error")) else None
    new_adb_codename = _infer_device_codename(valid_new_adb, None)
    new_fb_codename = _infer_device_codename(None, fastboot_info)
    if new_adb_codename and new_fb_codename and new_adb_codename != new_fb_codename:
        raise SystemExit(
            f"ERROR: ADB product '{new_adb_codename}' conflicts with fastboot product '{new_fb_codename}'"
        )

    prev_codename = _infer_device_codename(existing.get("adb"), existing.get("fastboot"))
    new_codename = new_fb_codename or new_adb_codename
    if prev_codename and new_codename and prev_codename != new_codename:
        raise SystemExit(
            f"ERROR: existing capture in {dest_dir} is for '{prev_codename}', "
            f"refusing to merge with '{new_codename}'"
        )

    merged_adb = valid_new_adb if valid_new_adb is not None else existing.get("adb")
    merged_fb = fastboot_info if fastboot_info is not None else existing.get("fastboot")
    merged_imgs = image_info if image_info is not None else existing.get("images")

    final_codename = _infer_device_codename(merged_adb, merged_fb)
    if merged_imgs is not None and (merged_adb is not None or merged_fb is not None):
        ok, reason = validate_image_device_match(
            device_codename=final_codename,
            image_info=merged_imgs,
            allow_mismatch=allow_image_mismatch,
        )
        if not ok:
            raise SystemExit(f"ERROR: refusing to merge images with device capture: {reason}")

    summary = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "adb": merged_adb,
        "fastboot": merged_fb,
        "images": merged_imgs,
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    draft_text = generate_device_env_draft(
        adb_info=merged_adb,
        fastboot_info=merged_fb,
        image_info=merged_imgs,
    )
    draft_path = dest_dir / "device.env.draft"
    draft_path.write_text(draft_text, encoding="utf-8", newline="\n")
    print(f"  Saved triage summary -> {summary_path}")
    print(f"  Saved draft profile  -> {draft_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect connected Android devices and/or stock boot images for headless-phone triage."
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="Save full getprop / fastboot getvar all snapshots under build/triage/<serial>/",
    )
    parser.add_argument(
        "--capture-profile",
        action="store_true",
        help="Run full read-only ADB/fastboot capture and emit triage-summary.json + device.env.draft",
    )
    parser.add_argument(
        "--inspect-images",
        type=Path,
        default=None,
        help="Inspect stock boot images from a .img file, directory, or factory .zip (works offline too)",
    )
    parser.add_argument(
        "--allow-image-mismatch",
        action="store_true",
        help="Allow merging --inspect-images even when image product hints are absent or differ",
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="Optional ADB/fastboot serial filter when multiple devices are connected",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Override output directory for --save / --capture-profile (default: build/triage)",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    save_enabled = bool(args.save or args.capture_profile or args.out is not None)
    out_dir = (args.out if args.out is not None else (repo_root / "build" / "triage")) if save_enabled else None

    image_info: dict[str, Any] | None = None
    if args.inspect_images is not None:
        image_info = inspect_image_source(args.inspect_images)
        print_image_summary(image_info)

    probe_devices = args.inspect_images is None or args.capture_profile or args.serial is not None
    adb = find_platform_tool("adb") if probe_devices else None
    fastboot = find_platform_tool("fastboot") if probe_devices else None
    if probe_devices:
        print(f"adb      : {adb or 'NOT FOUND'}")
        print(f"fastboot : {fastboot or 'NOT FOUND'}")

    adb_results: dict[str, dict[str, Any]] = {}
    fb_results: dict[str, dict[str, Any]] = {}

    found_any = False
    if adb:
        for serial, info in list_adb_devices(adb):
            if args.serial and serial != args.serial:
                continue
            found_any = True
            state = info.split()[0]
            if state == "device":
                adb_results[serial] = inspect_adb_device(
                    adb,
                    serial,
                    out_dir,
                    capture_profile=args.capture_profile,
                )
            else:
                print(f"\n=== ADB device: {serial} ({info}) ===")
                print("  Not authorized / not ready for shell inspection.")

    if fastboot:
        for serial, _info in list_fastboot_devices(fastboot):
            if args.serial and serial != args.serial:
                continue
            found_any = True
            fb = inspect_fastboot_device(fastboot, serial, out_dir)
            if fb is not None:
                fb_results[serial] = fb

    if args.capture_profile or (image_info is not None and out_dir is not None):
        assert out_dir is not None
        all_serials = sorted(set(adb_results) | set(fb_results))
        if all_serials:
            if image_info is not None and len(all_serials) > 1 and not args.serial:
                raise SystemExit(
                    f"ERROR: multiple devices connected ({', '.join(all_serials)}) with --inspect-images; "
                    "pass --serial to specify which device owns these images"
                )
            for serial in all_serials:
                write_profile_bundle(
                    out_dir / serial,
                    adb_results.get(serial),
                    fb_results.get(serial),
                    image_info,
                    allow_image_mismatch=args.allow_image_mismatch,
                )
        elif image_info is not None:
            label = re.sub(r"[^A-Za-z0-9._-]+", "_", args.inspect_images.stem) if args.inspect_images else "images"
            write_profile_bundle(
                out_dir / label,
                None,
                None,
                image_info,
                allow_image_mismatch=args.allow_image_mismatch,
            )

    if not found_any and image_info is None:
        print("\nNo devices detected in adb or fastboot mode.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
