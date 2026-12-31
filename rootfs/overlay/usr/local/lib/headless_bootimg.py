#!/usr/bin/env python3
"""Shared pure-Python Android boot image inspector and A/B slot classifier.

Parses and validates:
  - Android boot / init_boot images (`ANDROID!` Header v0..v4, especially v2/v3/v4)
  - Android vendor_boot / vendor_kernel_boot images (`VNDRBOOT` Header v3/v4)
  - Android DTBO table images (`0xd7b7ab1e`)
  - AVB vbmeta headers (`AVB0`, including `flags` at offset 120)
  - AVB partition footers (`AVBf`, 64-byte footer at partition/image tail)
  - Bounded Linux initramfs decompression (legacy LZ4 `0x184c2102`, gzip, raw CPIO
    `070701`/`070702`) with `/init` inspection and fail-closed slot classification
    (`headless-phone` | `android` | `empty` | `unknown`).

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import hashlib
import hmac
import io
import os
import pathlib
import posixpath
import re
import struct
import zlib
from typing import Any, BinaryIO, Mapping, Sequence

BOOT_MAGIC = b"ANDROID!"
VENDOR_BOOT_MAGIC = b"VNDRBOOT"
DTBO_MAGIC = 0xD7B7AB1E
AVB_MAGIC = b"AVB0"
AVB_FOOTER_MAGIC = b"AVBf"
AVB_HEADER_SIZE = 256
AVB_FOOTER_SIZE = 64
AVB_VBMETA_FLAGS_OFFSET = 120
AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED = 1 << 0
AVB_VBMETA_IMAGE_FLAGS_VERIFICATION_DISABLED = 1 << 1

BOOT_V3_PAGESIZE = 4096
VENDOR_RAMDISK_NAME_SIZE = 32
VENDOR_RAMDISK_BOARD_ID_WORDS = 16
VENDOR_RAMDISK_TYPES = {
    0: "none",
    1: "platform",
    2: "recovery",
    3: "dlkm",
}

MAX_INITRAMFS_DECOMPRESSED = 64 * 1024 * 1024
MAX_RAMDISK_READ_BYTES = 64 * 1024 * 1024
MAX_HEADLESS_INIT_BYTES = 256 * 1024
LZ4_LEGACY_MAGIC = 0x184C2102
LZ4_LEGACY_BLOCK_MAX = 8 * 1024 * 1024
LZ4_LEGACY_COMPRESS_BOUND = LZ4_LEGACY_BLOCK_MAX + (LZ4_LEGACY_BLOCK_MAX // 255) + 16
EMPTY_CHUNK_BYTES = 1024 * 1024
BOOT_SHIM_DESC_OFFSET = 0x2000
BOOT_SHIM_DESC_MAGIC = 0x4D494853  # "SHIM"
BOOT_SHIM_DTB_ALIGN = 8  # arm64 Linux boot protocol: 8-byte aligned DTB
BOOT_SHIM_DTB_MAX = 2 * 1024 * 1024  # arm64 Linux boot protocol: 2 MiB max DTB size
BOOT_SHIM_INITRD_DEST = 0x90000000  # INITRD_DEST in devices/xun/shim/start.S
BOOT_SHIM_RD_ALIGN = 16  # 16-byte ldp/stp copy loop in start.S & pack-shim.py
BOOT_SHIM_RD_MAX = 0x4000000  # 64 MiB (matches devices/xun/shim/pack-shim.py RD_MAX)
ARM64_IMAGE_MAGIC = b"ARM\x64"
ARM64_IMAGE_MAGIC_OFFSET = 0x38
ARM64_IMAGE_HEADER_SIZE = 64
_KVER_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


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
    try:
        _split_fdt_blobs(buf, allow_concatenated=allow_concatenated)
    except ValueError:
        return False
    return True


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
                # Fast prefix check for phandle / linux,phandle / root compatible without decoding long names.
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

    # Phase 1: overlay_adjust_local_phandles across ALL overlay nodes (including metadata nodes).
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

    # Phase 2: validate /__local_fixups__ (overlay_update_local_references).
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

    # Phase 3: resolve /__fixups__ against base /__symbols__ (overlay_fixup_phandles).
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

    # Phase 4: validate and apply every fragment node with an __overlay__ subnode (overlay_merge).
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
                    # libfdt's fdt_add_subnode_namelen inserts newly added children at the
                    # front of the parent's child list, making them the first match.
                    base_nodes[bnid]["children"].insert(0, bchild)
                    base_nodes[bnid]["first_child"][cname] = bchild
                    base_nodes[bnid]["first_base_child"][cname.split("@", 1)[0]] = bchild
                    base_ph_prop.append(None)
                    base_lph_prop.append(None)
                    base_eff_ph.append(0)
                next_pairs.append((bchild, ochild))
            for pair in reversed(next_pairs):
                merge_stack.append(pair)

    # Phase 5: validate overlay /__symbols__ paths against resolved fragments & post-merge base (overlay_symbol_update).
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
    vendor_boot_path: pathlib.Path,
    dtbo_path: pathlib.Path | None = None,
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


def parse_boot_image_stream(fp: BinaryIO, name: str = "", *, max_size: int | None = None) -> dict[str, Any]:
    """Parse Android boot/init_boot (v0-v4), vendor_boot/vendor_kernel_boot (v3-v4), dtbo, or vbmeta."""
    label = name or "image"
    fp.seek(0, io.SEEK_END)
    file_size = fp.tell()
    avb_footer_found = False
    if file_size >= AVB_FOOTER_SIZE:
        fp.seek(file_size - AVB_FOOTER_SIZE)
        avb_footer_found = fp.read(4) == AVB_FOOTER_MAGIC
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
            "has_avb_footer": avb_footer_found,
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
            dtb_pages = _num_pages(dtb_size, page_size)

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

            image_end = page_size * (1 + k_pages + r_pages + s_pages + rdtbo_pages + dtb_pages)
            result.update(
                {
                    "page_size": page_size,
                    "header_size": header_size,
                    "kernel_size": kernel_size,
                    "kernel_offset": k_off,
                    "ramdisk_size": ramdisk_size,
                    "ramdisk_offset": r_off,
                    "second_size": second_size,
                    "recovery_dtbo_size": rec_dtbo_size,
                    "recovery_dtbo_offset": rec_dtbo_offset,
                    "dtb_size": dtb_size,
                    "dtb_offset": dtb_off,
                    "dtb_valid": _is_valid_fdt_blob(fp, dtb_off, dtb_size, total_size, allow_concatenated=True)
                    if dtb_size > 0
                    else False,
                    "image_end_offset": min(image_end, total_size),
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
        sig_pages = _num_pages(sig_size, page_size)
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

        image_end = page_size * (1 + k_pages + r_pages + sig_pages)
        result.update(
            {
                "page_size": page_size,
                "header_size": header_size,
                "kernel_size": kernel_size,
                "kernel_offset": k_off,
                "ramdisk_size": ramdisk_size,
                "ramdisk_offset": r_off,
                "boot_signature_size": sig_size,
                "image_end_offset": min(image_end, total_size),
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
        total_pages = hdr_pages + rd_pages + dtb_pages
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
            bc_pages = _num_pages(bootconfig_size, page_size)
            total_pages += table_pages + bc_pages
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
            "has_avb_footer": avb_footer_found,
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
            "vendor_ramdisk_offset": rd_base,
            "image_end_offset": min(page_size * total_pages, total_size),
            "ramdisk_compression": rd_comp,
            "product_name": product_name,
            "cmdline": cmdline.strip(),
            "raw_cmdline": cmdline,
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
            "has_avb_footer": avb_footer_found,
            "table_total_size": dtbo_total,
            "image_end_offset": dtbo_total,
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
        # `flags` (uint32_t) is at byte offset 120:
        #   bit 0 (0x1): AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED
        #   bit 1 (0x2): AVB_VBMETA_IMAGE_FLAGS_VERIFICATION_DISABLED
        if total_size < AVB_HEADER_SIZE:
            raise ValueError(f"{label}: truncated AVB0 vbmeta header ({total_size} bytes, need >={AVB_HEADER_SIZE})")
        fp.seek(0)
        avb_hdr = _read_exact(fp, AVB_HEADER_SIZE, label, total_size)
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
            rollback_index,
            avb_flags,
            rollback_index_location,
        ) = struct.unpack_from(">4sIIQQIQQQQQQQQQQQII", avb_hdr, 0)
        if (auth_sz % 64) != 0 or (aux_sz % 64) != 0:
            raise ValueError(f"{label}: AVB0 block sizes not 64-byte aligned (auth={auth_sz}, aux={aux_sz})")
        need_size = AVB_HEADER_SIZE + auth_sz + aux_sz
        if total_size < need_size:
            raise ValueError(f"{label}: truncated AVB0 vbmeta image (size={total_size}, need>={need_size})")
        if hash_off + hash_sz > auth_sz or sig_off + sig_sz > auth_sz:
            raise ValueError(f"{label}: AVB0 auth block offsets out of bounds")
        if pk_off + pk_sz > aux_sz or pkm_off + pkm_sz > aux_sz or desc_off + desc_sz > aux_sz:
            raise ValueError(f"{label}: AVB0 aux block offsets out of bounds")
        release_string = _cstr(avb_hdr[128:176])
        return {
            "format": "vbmeta",
            "magic": "AVB0",
            "required_libavb_version": f"{req_major}.{req_minor}",
            "algorithm_type": algo_type,
            "auth_data_block_size": auth_sz,
            "aux_data_block_size": aux_sz,
            "rollback_index": rollback_index,
            "flags": avb_flags,
            "hashtree_disabled": bool(avb_flags & AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED),
            "verification_disabled": bool(avb_flags & AVB_VBMETA_IMAGE_FLAGS_VERIFICATION_DISABLED),
            "rollback_index_location": rollback_index_location,
            "release_string": release_string,
            "file_size": total_size,
            "has_avb_footer": avb_footer_found,
            "image_end_offset": need_size,
        }

    raise ValueError(f"{label}: unrecognized Android image magic {magic8!r}")


def parse_boot_image_bytes(data: bytes, name: str = "", *, max_size: int | None = None) -> dict[str, Any]:
    return parse_boot_image_stream(io.BytesIO(data), name=name, max_size=max_size)


def parse_boot_image_file(path: pathlib.Path, *, max_size: int | None = None) -> dict[str, Any]:
    with path.open("rb") as fp:
        return parse_boot_image_stream(fp, name=path.name, max_size=max_size)


def parse_avb_footer_bytes(raw: bytes) -> dict[str, Any] | None:
    """Parse a 64-byte AOSP AvbFooter (`AVBf`), returning None if magic does not match."""
    if len(raw) < AVB_FOOTER_SIZE:
        return None
    tail = raw[-AVB_FOOTER_SIZE:]
    if tail[:4] != AVB_FOOTER_MAGIC:
        return None
    _magic, ver_major, ver_minor, orig_img_size, vbmeta_off, vbmeta_sz = struct.unpack_from(">4sIIQQQ", tail, 0)
    return {
        "magic": "AVBf",
        "version_major": ver_major,
        "version_minor": ver_minor,
        "original_image_size": orig_img_size,
        "vbmeta_offset": vbmeta_off,
        "vbmeta_size": vbmeta_sz,
    }


def parse_avb_footer_stream(fp: BinaryIO) -> dict[str, Any] | None:
    fp.seek(0, io.SEEK_END)
    total_size = fp.tell()
    if total_size < AVB_FOOTER_SIZE:
        return None
    fp.seek(total_size - AVB_FOOTER_SIZE)
    raw = fp.read(AVB_FOOTER_SIZE)
    return parse_avb_footer_bytes(raw)


def has_avb_footer(path_or_fp: pathlib.Path | BinaryIO) -> bool:
    if isinstance(path_or_fp, pathlib.Path):
        try:
            with path_or_fp.open("rb") as fp:
                return parse_avb_footer_stream(fp) is not None
        except OSError:
            return False
    return parse_avb_footer_stream(path_or_fp) is not None


AVB_DESC_TAG_HASH = 2


def verify_avb_hash_footer(
    image_path: pathlib.Path,
    *,
    expected_partition: str,
    expected_partition_size: int | None = None,
) -> dict[str, Any]:
    """Strictly verify a trailing AVB v1.0 AVBf hash footer, partition name, digest, and live size."""
    total_size = image_path.stat().st_size
    if expected_partition_size is not None and total_size != expected_partition_size:
        raise ValueError(
            f"{image_path.name}: AVB hash-footered image size ({total_size} bytes) does not equal "
            f"target partition size ({expected_partition_size} bytes); footer would not land in final 64 bytes"
        )
    if total_size < AVB_HEADER_SIZE + AVB_FOOTER_SIZE:
        raise ValueError(f"{image_path.name}: file too small ({total_size} bytes) to contain an AVBf hash footer")

    with image_path.open("rb") as fp:
        footer = parse_avb_footer_stream(fp)
        if footer is None:
            raise ValueError(f"{image_path.name}: missing required AVB v1.0 AVBf hash footer")
        if (footer["version_major"], footer["version_minor"]) != (1, 0):
            raise ValueError(
                f"{image_path.name}: unsupported AVB footer version {footer['version_major']}.{footer['version_minor']}"
            )
        orig_sz = int(footer["original_image_size"])
        vb_off = int(footer["vbmeta_offset"])
        vb_sz = int(footer["vbmeta_size"])
        if orig_sz <= 0 or vb_off < orig_sz or vb_sz < AVB_HEADER_SIZE or (vb_off + vb_sz) > (total_size - AVB_FOOTER_SIZE):
            raise ValueError(
                f"{image_path.name}: AVBf offsets out of bounds "
                f"(orig={orig_sz}, vbmeta={vb_off}+{vb_sz}, total={total_size})"
            )

        fp.seek(vb_off)
        vb_bytes = fp.read(vb_sz)
        if len(vb_bytes) != vb_sz or vb_bytes[:4] != AVB_MAGIC:
            raise ValueError(f"{image_path.name}: invalid AVB0 header at offset {vb_off}")
        (
            _magic,
            req_maj,
            req_min,
            auth_sz,
            aux_sz,
            _alg,
            _h_off,
            _h_sz,
            _s_off,
            _s_sz,
            _pk_off,
            _pk_sz,
            _pkm_off,
            _pkm_sz,
            desc_off,
            desc_sz,
            _rb_idx,
            _flags,
            _rb_loc,
        ) = struct.unpack_from(">4sIIQQIQQQQQQQQQQQII", vb_bytes, 0)
        if req_maj != 1 or req_min > 3:
            raise ValueError(f"{image_path.name}: unsupported AVB0 version {req_maj}.{req_min}")
        if (auth_sz % 64) != 0 or (aux_sz % 64) != 0 or (AVB_HEADER_SIZE + auth_sz + aux_sz) > vb_sz:
            raise ValueError(f"{image_path.name}: AVB0 block sizes invalid or truncated")
        if (desc_off + desc_sz) > aux_sz:
            raise ValueError(f"{image_path.name}: AVB0 descriptor range out of bounds")

        aux_start = AVB_HEADER_SIZE + auth_sz
        desc_blob = vb_bytes[aux_start + desc_off : aux_start + desc_off + desc_sz]
        pos = 0
        matched_hash: dict[str, Any] | None = None
        while pos + 16 <= len(desc_blob):
            tag, num_following = struct.unpack_from(">QQ", desc_blob, pos)
            pos += 16
            if (num_following % 8) != 0 or pos + num_following > len(desc_blob):
                raise ValueError(f"{image_path.name}: truncated or unaligned AVB descriptor at +{pos}")
            body = desc_blob[pos : pos + num_following]
            pos += num_following
            if tag != AVB_DESC_TAG_HASH:
                continue
            if len(body) < 116:
                raise ValueError(f"{image_path.name}: truncated AVB hash descriptor")
            img_sz, alg_raw, pname_len, salt_len, dig_len, _dflags = struct.unpack_from(">Q32sIIII", body, 0)
            var_off = 116
            if var_off + pname_len + salt_len + dig_len > len(body):
                raise ValueError(f"{image_path.name}: AVB hash descriptor fields exceed descriptor body")
            alg = alg_raw.split(b"\x00", 1)[0].decode("ascii", errors="strict").lower()
            pname = body[var_off : var_off + pname_len].decode("utf-8", errors="strict")
            salt = body[var_off + pname_len : var_off + pname_len + salt_len]
            digest = body[var_off + pname_len + salt_len : var_off + pname_len + salt_len + dig_len]
            matched_hash = {
                "image_size": img_sz,
                "hash_algorithm": alg,
                "partition_name": pname,
                "salt": salt,
                "digest": digest,
            }
            break

        if matched_hash is None:
            raise ValueError(f"{image_path.name}: AVB0 vbmeta contains no hash descriptor")
        if matched_hash["partition_name"] != expected_partition:
            raise ValueError(
                f"{image_path.name}: AVB hash descriptor partition {matched_hash['partition_name']!r} "
                f"does not match expected partition {expected_partition!r}"
            )
        if matched_hash["image_size"] != orig_sz:
            raise ValueError(
                f"{image_path.name}: AVB hash descriptor image_size ({matched_hash['image_size']}) "
                f"!= footer original_image_size ({orig_sz})"
            )
        alg = str(matched_hash["hash_algorithm"])
        if alg not in ("sha256", "sha512"):
            raise ValueError(f"{image_path.name}: unsupported AVB hash algorithm {alg!r}")

        h = hashlib.new(alg)
        h.update(matched_hash["salt"])
        fp.seek(0)
        remaining = orig_sz
        while remaining > 0:
            chunk = fp.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError(f"{image_path.name}: unexpected EOF while hashing AVB payload")
            h.update(chunk)
            remaining -= len(chunk)
        computed = h.digest()
        if not hmac.compare_digest(computed, matched_hash["digest"]):
            raise ValueError(
                f"{image_path.name}: AVB {alg} digest mismatch "
                f"(got {computed.hex()[:16]}..., want {matched_hash['digest'].hex()[:16]}...)"
            )

    return {
        "partition_name": expected_partition,
        "original_image_size": orig_sz,
        "partition_size": total_size,
        "vbmeta_offset": vb_off,
        "vbmeta_size": vb_sz,
        "hash_algorithm": alg,
        "digest": computed.hex(),
    }


def inspect_vbmeta(path: pathlib.Path) -> dict[str, Any]:
    """Fail-closed inspection of a vbmeta partition or image file."""
    try:
        info = parse_boot_image_file(path)
    except (ValueError, struct.error, OSError) as exc:
        return {
            "valid": False,
            "path": str(path),
            "flags": None,
            "hashtree_disabled": False,
            "verification_disabled": False,
            "error": str(exc),
        }
    if info.get("format") != "vbmeta":
        return {
            "valid": False,
            "path": str(path),
            "flags": None,
            "hashtree_disabled": False,
            "verification_disabled": False,
            "error": f"expected AVB0 vbmeta image, got {info.get('format')}",
        }
    return {
        "valid": True,
        "path": str(path),
        "flags": info["flags"],
        "hashtree_disabled": info["hashtree_disabled"],
        "verification_disabled": info["verification_disabled"],
        "required_libavb_version": info["required_libavb_version"],
        "rollback_index": info["rollback_index"],
        "release_string": info["release_string"],
        "error": None,
    }


def parse_boot_shim_payload(
    boot_path: pathlib.Path,
    boot_info: dict[str, Any] | None = None,
    *,
    require_payload: bool = True,
) -> dict[str, Any] | None:
    """Parse and validate a `BOOT_SHIM` (`SHIM` descriptor at +0x2000) boot.img payload.

    Returns `None` if `boot_path` does not carry a `SHIM` descriptor at kernel offset +0x2000.
    Raises `ValueError` if a `SHIM` descriptor is present but any embedded span (DTB, uncompressed
    arm64 Linux kernel Image, or initrd) is missing/zeroed (when `require_payload=True`), out of
    bounds, overlapping, or malformed.
    """
    info = boot_info
    if info is None:
        info = parse_boot_image_file(boot_path)
    if info.get("format") != "boot":
        return None
    k_off = int(info.get("kernel_offset") or 0)
    k_size = int(info.get("kernel_size") or 0)
    desc_end = BOOT_SHIM_DESC_OFFSET + 64
    if k_off < 0 or k_size < desc_end:
        return None

    with boot_path.open("rb") as fp:
        fp.seek(k_off + BOOT_SHIM_DESC_OFFSET)
        desc = fp.read(64)
        if len(desc) != 64:
            return None
        desc_magic, sk_off, sk_len, sk_mem, dtb_off, dtb_len, rd_off, rd_len = struct.unpack("<8Q", desc)
        if desc_magic != BOOT_SHIM_DESC_MAGIC:
            return None

        # 0. Validate outer shim arm64 Linux Image header (pack-shim.py sets image_size = len(out)).
        if require_payload:
            fp.seek(k_off)
            outer_hdr = fp.read(ARM64_IMAGE_HEADER_SIZE)
            if len(outer_hdr) != ARM64_IMAGE_HEADER_SIZE:
                raise ValueError(f"{boot_path.name}: truncated BOOT_SHIM outer Image header")
            if outer_hdr[ARM64_IMAGE_MAGIC_OFFSET : ARM64_IMAGE_MAGIC_OFFSET + 4] != ARM64_IMAGE_MAGIC:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM outer header missing Linux arm64 Image magic "
                    f"(expected {ARM64_IMAGE_MAGIC!r} at +0x{ARM64_IMAGE_MAGIC_OFFSET:x})"
                )
            outer_img_size = struct.unpack_from("<Q", outer_hdr, 16)[0]
            if outer_img_size != k_size:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM outer Image image_size ({outer_img_size}) "
                    f"does not match boot kernel_size ({k_size})"
                )

        # 1. Validate all span bounds and reject overlaps before inspecting embedded payloads.
        dtb_max = min(BOOT_SHIM_DTB_MAX, MAX_FDT_VALIDATE_BYTES)
        if dtb_off < desc_end or dtb_len < 40 or dtb_len > dtb_max or dtb_off + dtb_len > k_size:
            raise ValueError(
                f"{boot_path.name}: BOOT_SHIM embedded DTB span out of bounds "
                f"(off=0x{dtb_off:x}, size={dtb_len}, max={dtb_max}, kernel_size={k_size})"
            )
        if dtb_off % BOOT_SHIM_DTB_ALIGN != 0:
            raise ValueError(
                f"{boot_path.name}: BOOT_SHIM embedded DTB offset (0x{dtb_off:x}) is not "
                f"{BOOT_SHIM_DTB_ALIGN}-byte aligned"
            )
        spans: list[tuple[int, int, str]] = [(dtb_off, dtb_off + dtb_len, "dtb")]

        has_kernel = not (sk_off == 0 and sk_len == 0 and sk_mem == 0)
        if require_payload or has_kernel:
            if sk_off < desc_end or sk_len < ARM64_IMAGE_HEADER_SIZE or sk_off + sk_len > k_size:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded kernel span invalid or out of bounds "
                    f"(off=0x{sk_off:x}, size={sk_len}, kernel_size={k_size})"
                )
            if sk_off % BOOT_SHIM_RD_ALIGN != 0:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded kernel offset (0x{sk_off:x}) is not "
                    f"{BOOT_SHIM_RD_ALIGN}-byte aligned"
                )
            if sk_mem < sk_len:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded kernel_mem ({sk_mem}) < kernel_size ({sk_len})"
                )
            spans.append((sk_off, sk_off + sk_len, "kernel"))

        has_initrd = not (rd_off == 0 and rd_len == 0)
        if require_payload or has_initrd:
            rd_limit = min(BOOT_SHIM_RD_MAX, MAX_RAMDISK_READ_BYTES)
            if rd_off < desc_end or rd_len <= 0 or rd_len > rd_limit or rd_off + rd_len > k_size:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded initrd span invalid or out of bounds "
                    f"(off=0x{rd_off:x}, size={rd_len}, kernel_size={k_size})"
                )
            if rd_off % BOOT_SHIM_RD_ALIGN != 0:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded initrd offset (0x{rd_off:x}) is not "
                    f"{BOOT_SHIM_RD_ALIGN}-byte aligned"
                )
            if rd_len % BOOT_SHIM_RD_ALIGN != 0:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded initrd size ({rd_len}) is not "
                    f"{BOOT_SHIM_RD_ALIGN}-byte aligned"
                )
            spans.append((rd_off, rd_off + rd_len, "initrd"))

        spans.sort()
        for i in range(1, len(spans)):
            prev_s, prev_e, prev_name = spans[i - 1]
            cur_s, cur_e, cur_name = spans[i]
            if cur_s < prev_e:
                raise ValueError(
                    f"{boot_path.name}: overlapping BOOT_SHIM spans: "
                    f"{prev_name} [0x{prev_s:x}..0x{prev_e:x}) and {cur_name} [0x{cur_s:x}..0x{cur_e:x})"
                )

        # 2. Validate embedded FDT DTB and extract /chosen/bootargs and initrd bounds.
        fp.seek(k_off + dtb_off)
        dtb_bytes = fp.read(dtb_len)
        if len(dtb_bytes) != dtb_len:
            raise ValueError(f"{boot_path.name}: truncated BOOT_SHIM embedded DTB")
        tsz = _validate_fdt_blob_bytes(dtb_bytes, 0, len(dtb_bytes))
        if tsz is None:
            raise ValueError(f"{boot_path.name}: invalid BOOT_SHIM embedded FDT DTB")
        if dtb_bytes[tsz:].strip(b"\x00"):
            raise ValueError(f"{boot_path.name}: non-zero trailing garbage after BOOT_SHIM embedded DTB")
        idx = _index_fdt_blob(dtb_bytes, 0, tsz, index_all_props=True)
        cmdline: str | None = None
        chosen_id = _fdt_resolve_path(idx["nodes"], "/chosen")
        chosen_node = idx["nodes"][chosen_id] if chosen_id is not None else None
        if chosen_node is not None:
            pidx = chosen_node["first_prop_idx"].get("bootargs")
            if pidx is not None:
                raw_val = chosen_node["props"][pidx][1]
                cmdline = raw_val.split(b"\x00", 1)[0].decode("utf-8", errors="replace")

        if require_payload or has_initrd:
            def _read_chosen_u64(prop_name: str, *, require_8_bytes: bool = False) -> int:
                if chosen_node is None:
                    raise ValueError(f"{boot_path.name}: BOOT_SHIM embedded DTB missing /chosen node")
                idx_p = chosen_node["first_prop_idx"].get(prop_name)
                if idx_p is None:
                    raise ValueError(f"{boot_path.name}: BOOT_SHIM embedded DTB missing /chosen/{prop_name}")
                raw_p = chosen_node["props"][idx_p][1]
                if len(raw_p) == 8:
                    return int(struct.unpack(">Q", raw_p)[0])
                if not require_8_bytes and len(raw_p) == 4:
                    return int(struct.unpack(">I", raw_p)[0])
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded DTB /chosen/{prop_name} has invalid length "
                    f"{len(raw_p)} (expected {'8' if require_8_bytes else '4 or 8'})"
                )

            dtb_rd_start = _read_chosen_u64("linux,initrd-start")
            # handoff.c:copy_bootconfig() requires an 8-byte /chosen/linux,initrd-end property.
            dtb_rd_end = _read_chosen_u64("linux,initrd-end", require_8_bytes=True)
            expected_rd_end = BOOT_SHIM_INITRD_DEST + rd_len
            if dtb_rd_start != BOOT_SHIM_INITRD_DEST or dtb_rd_end != expected_rd_end:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded DTB initrd range "
                    f"[0x{dtb_rd_start:x}..0x{dtb_rd_end:x}) does not match expected "
                    f"[0x{BOOT_SHIM_INITRD_DEST:x}..0x{expected_rd_end:x})"
                )

        # 3. Validate embedded uncompressed arm64 Linux kernel Image header (matches pack-shim.py / start.S).
        if require_payload or has_kernel:
            fp.seek(k_off + sk_off)
            kern_hdr = fp.read(ARM64_IMAGE_HEADER_SIZE)
            if len(kern_hdr) != ARM64_IMAGE_HEADER_SIZE:
                raise ValueError(f"{boot_path.name}: truncated BOOT_SHIM embedded kernel header")
            if kern_hdr[ARM64_IMAGE_MAGIC_OFFSET : ARM64_IMAGE_MAGIC_OFFSET + 4] != ARM64_IMAGE_MAGIC:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded kernel missing Linux arm64 Image magic "
                    f"(expected {ARM64_IMAGE_MAGIC!r} at +0x{ARM64_IMAGE_MAGIC_OFFSET:x})"
                )
            hdr_img_size = struct.unpack_from("<Q", kern_hdr, 16)[0]
            if hdr_img_size > 0 and sk_mem < hdr_img_size:
                raise ValueError(
                    f"{boot_path.name}: BOOT_SHIM embedded kernel_mem ({sk_mem}) "
                    f"< arm64 header image_size ({hdr_img_size})"
                )

        # 4. Read and validate non-zero embedded initrd payload.
        initrd_bytes: bytes | None = None
        initrd_sha256: str | None = None
        if require_payload or has_initrd:
            fp.seek(k_off + rd_off)
            initrd_bytes = fp.read(rd_len)
            if len(initrd_bytes) != rd_len:
                raise ValueError(f"{boot_path.name}: truncated BOOT_SHIM embedded initrd")
            if not initrd_bytes.strip(b"\x00"):
                raise ValueError(f"{boot_path.name}: BOOT_SHIM embedded initrd payload is empty/zeroed")
            initrd_sha256 = hashlib.sha256(initrd_bytes).hexdigest()

    return {
        "cmdline": cmdline,
        "dtb_offset": dtb_off,
        "dtb_size": dtb_len,
        "dtb_bytes": dtb_bytes,
        "kernel_offset": sk_off,
        "kernel_size": sk_len,
        "kernel_mem": sk_mem,
        "initrd_offset": rd_off,
        "initrd_size": rd_len,
        "initrd_bytes": initrd_bytes,
        "initrd_sha256": initrd_sha256,
    }


def extract_boot_shim_cmdline(
    boot_path: pathlib.Path,
    boot_info: dict[str, Any] | None = None,
) -> str | None:
    """Extract `/chosen/bootargs` from a `BOOT_SHIM` (`SHIM` descriptor at +0x2000) boot.img payload, if present."""
    try:
        parsed = parse_boot_shim_payload(boot_path, boot_info, require_payload=False)
    except (ValueError, struct.error, OSError):
        return None
    if parsed is None:
        return None
    return parsed["cmdline"]


def select_dtb_holder(
    parts: Mapping[str, Any] | set[str],
    *,
    boot_header_version: int,
) -> str | None:
    """Return the partition name holding the base DTB for a boot image set, or None."""
    if "vendor_kernel_boot" in parts:
        return "vendor_kernel_boot"
    if "vendor_boot" in parts:
        return "vendor_boot"
    if boot_header_version == 2 and "boot" in parts:
        return "boot"
    return None


def verify_avb_bounded_image(
    image_path: pathlib.Path,
    *,
    expected_partition: str,
    expected_partition_size: int | None = None,
    require_dtb: bool = False,
) -> dict[str, Any]:
    """Verify AVB v1.0 hash footer AND ensure all declared Android image sections lie within original_image_size."""
    avb_info = verify_avb_hash_footer(
        image_path,
        expected_partition=expected_partition,
        expected_partition_size=expected_partition_size,
    )
    orig_sz = int(avb_info["original_image_size"])
    bounded = parse_boot_image_file(image_path, max_size=orig_sz)
    if expected_partition in ("vendor_boot", "vendor_kernel_boot") and require_dtb:
        if int(bounded.get("dtb_size") or 0) <= 0 or not bounded.get("dtb_valid"):
            raise ValueError(
                f"{image_path.name}: {expected_partition} has missing or invalid base FDT DTB within original_image_size"
            )
    elif expected_partition == "boot" and bounded.get("header_version") == 2:
        if int(bounded.get("dtb_size") or 0) <= 0 or not bounded.get("dtb_valid"):
            raise ValueError(
                f"{image_path.name}: boot Header v2 image has missing or invalid base FDT DTB within original_image_size"
            )
    elif expected_partition == "dtbo":
        if int(bounded.get("entry_count") or 0) <= 0 or not bounded.get("all_entries_valid_fdt"):
            raise ValueError(
                f"{image_path.name}: dtbo has 0 entries or invalid FDT overlay payload within original_image_size"
            )
    return avb_info


def validate_boot_image_set(
    plan: Sequence[tuple[str, pathlib.Path]],
    *,
    expected_hdr_ver: int | None = None,
    keeps_stock_vendor_boot: bool = False,
    require_boot_shim: bool = False,
) -> dict[str, dict[str, Any]]:
    """Validate binary headers and cross-partition completeness of an Android boot image set."""
    by_part = dict(plan)
    if "boot" not in by_part:
        raise ValueError("boot set must include a 'boot' partition image")

    parsed: dict[str, dict[str, Any]] = {}
    for part, fpath in plan:
        try:
            info = parse_boot_image_file(fpath)
        except (ValueError, struct.error, OSError) as exc:
            raise ValueError(f"invalid boot image {fpath.name} ({part}): {exc}") from exc
        if part == "boot":
            if info.get("format") != "boot":
                raise ValueError(f"{fpath.name} is not an ANDROID! boot image")
            if int(info.get("kernel_size") or 0) <= 0:
                raise ValueError(f"{fpath.name} has kernel_size=0")
        elif part == "init_boot":
            if info.get("format") != "boot" or info.get("header_version") != 4:
                raise ValueError(f"{fpath.name} must be an ANDROID! header_version=4 init_boot image")
            if int(info.get("kernel_size") or 0) != 0 or int(info.get("ramdisk_size") or 0) <= 0:
                raise ValueError(f"{fpath.name} must be ramdisk-only (kernel_size=0, ramdisk_size>0)")
        elif part in ("vendor_boot", "vendor_kernel_boot"):
            if info.get("format") != "vendor_boot":
                raise ValueError(f"{fpath.name} is not a valid VNDRBOOT image")
        elif part == "dtbo":
            if info.get("format") != "dtbo":
                raise ValueError(f"{fpath.name} is not a valid DTBO image")
            if int(info.get("entry_count") or 0) <= 0:
                raise ValueError(f"{fpath.name} contains 0 DTBO overlay entries")
            if not info.get("all_entries_valid_fdt"):
                raise ValueError(f"{fpath.name} contains an invalid FDT overlay entry (expected 0xd00dfeed)")
        parsed[part] = info

    boot_hdr = int(parsed["boot"]["header_version"])
    if expected_hdr_ver is not None and boot_hdr != expected_hdr_ver:
        raise ValueError(
            f"boot-manifest.json declares boot_header_version={expected_hdr_ver}, "
            f"but {by_part['boot'].name} is actually header_version={boot_hdr}"
        )
    if "init_boot" in parsed and boot_hdr != 4:
        raise ValueError(f"init_boot requires boot header_version=4 (got {boot_hdr})")
    if "vendor_kernel_boot" in parsed and boot_hdr != 4:
        raise ValueError(f"vendor_kernel_boot requires boot header_version=4 (got {boot_hdr})")
    for vpart in ("vendor_boot", "vendor_kernel_boot"):
        if vpart in parsed and int(parsed[vpart]["header_version"]) != boot_hdr:
            raise ValueError(
                f"{vpart} header_version={parsed[vpart]['header_version']} "
                f"does not match boot header_version={boot_hdr}"
            )

    boot_rd_size = int(parsed["boot"].get("ramdisk_size") or 0)
    if boot_hdr < 3:
        if boot_rd_size <= 0:
            raise ValueError(f"Header v{boot_hdr} boot image {by_part['boot'].name} has ramdisk_size=0")
        if boot_hdr == 2 and int(parsed["boot"].get("dtb_size") or 0) <= 0:
            raise ValueError(f"Header v2 boot image {by_part['boot'].name} has dtb_size=0")
        forbidden = [p for p in ("init_boot", "vendor_boot", "vendor_kernel_boot") if p in parsed]
        if forbidden:
            raise ValueError(f"Header v{boot_hdr} boot set cannot include split partitions {forbidden}")
    else:
        has_vendor = "vendor_boot" in parsed or "vendor_kernel_boot" in parsed
        if not has_vendor and not (keeps_stock_vendor_boot and "init_boot" in parsed):
            raise ValueError(
                f"Header v{boot_hdr} boot set is incomplete (missing vendor_boot or vendor_kernel_boot)"
            )
        if has_vendor:
            dtb_part = "vendor_kernel_boot" if "vendor_kernel_boot" in parsed else "vendor_boot"
            if int(parsed[dtb_part].get("dtb_size") or 0) <= 0 or not parsed[dtb_part].get("dtb_valid"):
                raise ValueError(
                    f"{by_part[dtb_part].name} is missing a valid base FDT DTB "
                    f"(dtb_size={parsed[dtb_part].get('dtb_size', 0)})"
                )
        if boot_rd_size == 0 and "init_boot" not in parsed:
            raise ValueError(f"kernel-only Header v{boot_hdr} boot.img (ramdisk_size=0) requires init_boot.img")
        if boot_rd_size > 0 and "init_boot" in parsed:
            raise ValueError(
                f"boot.img already carries a ramdisk (ramdisk_size={boot_rd_size}) alongside init_boot.img"
            )

    needs_boot_shim = require_boot_shim or (
        boot_hdr >= 3
        and keeps_stock_vendor_boot
        and "vendor_boot" not in parsed
        and "vendor_kernel_boot" not in parsed
    )
    shim_info = parse_boot_shim_payload(by_part["boot"], parsed["boot"], require_payload=True)
    if needs_boot_shim and shim_info is None:
        raise ValueError(
            f"{by_part['boot'].name} is missing required BOOT_SHIM descriptor at +0x{BOOT_SHIM_DESC_OFFSET:x}"
        )
    if shim_info is not None:
        parsed["boot"]["boot_shim"] = True
        if "init_boot" in by_part:
            ib_info = parsed["init_boot"]
            ib_rd_sz = int(ib_info.get("ramdisk_size") or 0)
            ib_rd = _read_slice(by_part["init_boot"], int(ib_info.get("ramdisk_offset") or 0), ib_rd_sz)
            if ib_rd is None:
                raise ValueError(f"{by_part['init_boot'].name}: failed to read init_boot ramdisk ({ib_rd_sz} bytes)")
            shim_rd = shim_info.get("initrd_bytes") or b""
            if len(shim_rd) >= len(ib_rd):
                rd_equiv = shim_rd.startswith(ib_rd) and not shim_rd[len(ib_rd) :].strip(b"\x00")
            else:
                rd_equiv = ib_rd.startswith(shim_rd) and not ib_rd[len(shim_rd) :].strip(b"\x00")
            if not rd_equiv:
                raise ValueError(
                    f"{by_part['boot'].name}: BOOT_SHIM embedded initrd does not match "
                    f"{by_part['init_boot'].name} generic ramdisk"
                )
    return parsed


# ---------------------------------------------------------------------------
# Linux kernel cmdline parsing
# ---------------------------------------------------------------------------


def parse_linux_cmdline(cmdline: str) -> tuple[list[tuple[str, str | None, str]], bool]:
    """Parse a Linux kernel command line following lib/cmdline.c next_arg().

    Returns (args, has_unclosed_quote) where each entry is (param, val, raw_token).
    """
    out: list[tuple[str, str | None, str]] = []
    n = len(cmdline)
    pos = 0
    unclosed = False

    while pos < n:
        while pos < n and cmdline[pos] in " \t\n\r\v\f":
            pos += 1
        if pos >= n:
            break

        raw_start = pos
        quoted = False
        in_quote = False
        if cmdline[pos] == '"':
            pos += 1
            quoted = True
            in_quote = True

        arg_start = pos
        equals = -1
        while pos < n:
            ch = cmdline[pos]
            if ch in " \t\n\r\v\f" and not in_quote:
                break
            if equals < 0 and ch == "=":
                equals = pos - arg_start
            if ch == '"':
                in_quote = not in_quote
            pos += 1

        if in_quote:
            unclosed = True

        raw_token = cmdline[raw_start:pos]
        arg = cmdline[arg_start:pos]
        if equals < 0:
            if quoted and arg.endswith('"'):
                arg = arg[:-1]
            out.append((arg, None, raw_token))
        else:
            param = arg[:equals]
            val = arg[equals + 1 :]
            if val.startswith('"'):
                val = val[1:]
                if val.endswith('"'):
                    val = val[:-1]
            elif quoted and val.endswith('"'):
                val = val[:-1]
            out.append((param, val, raw_token))

    return out, unclosed


def has_shell_mode_flag(cmdline: str) -> bool:
    """Return True if cmdline sets headless.shell=1 under either Linux kernel
    quote-aware parsing or BusyBox Stage 1 POSIX whitespace splitting."""
    if not cmdline:
        return False
    if any(tok == "headless.shell=1" for tok in cmdline.split()):
        return True
    args, _ = parse_linux_cmdline(cmdline)
    for param, val, raw_token in args:
        if raw_token == "headless.shell=1" or (param == "headless.shell" and val == "1"):
            return True
    return False


# ---------------------------------------------------------------------------
# Bounded LZ4 legacy / gzip / raw CPIO initramfs inspection
# ---------------------------------------------------------------------------


def lz4_decompress_block(src: bytes, max_output: int) -> bytes | None:
    """Pure-Python LZ4_decompress_safe enforcing max_output DURING decompression
    and Linux lib/lz4/lz4_decompress.c block-end constraints (LASTLITERALS=5, MFLIMIT=12)."""
    out = bytearray()
    i = 0
    n = len(src)
    if n == 0:
        return None
    has_match = False
    while i < n:
        token = src[i]
        i += 1

        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if i >= n:
                    return None
                b = src[i]
                i += 1
                lit_len += b
                if len(out) + lit_len > max_output:
                    return None
                if b != 255:
                    break
        if i + lit_len > n or len(out) + lit_len > max_output:
            return None
        out.extend(src[i : i + lit_len])
        i += lit_len

        if i == n:
            if (token & 0x0F) != 0:
                return None
            if has_match and lit_len < 5:
                return None
            return bytes(out)

        if (n - i) < 8 or len(out) > LZ4_LEGACY_BLOCK_MAX - 12:
            return None

        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            return None

        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if i >= n:
                    return None
                b = src[i]
                i += 1
                match_len += b
                if len(out) + match_len > max_output:
                    return None
                if b != 255:
                    break
        if (n - i) < 6 or len(out) + match_len > min(max_output, LZ4_LEGACY_BLOCK_MAX - 5):
            return None

        start = len(out) - offset
        if offset >= match_len:
            out.extend(out[start : start + match_len])
        else:
            pattern = bytes(out[start:])
            reps, rem = divmod(match_len, offset)
            out.extend(pattern * reps)
            if rem:
                out.extend(pattern[:rem])
        has_match = True
    return None


def decompress_lz4_legacy_stream(
    raw_rd: bytes,
    start_pos: int,
    max_output: int,
) -> tuple[bytes, int] | None:
    """Decompress a Linux legacy LZ4 (0x184c2102) initramfs member matching lib/decompress_unlz4.c."""
    total = len(raw_rd)
    if start_pos + 4 > total or struct.unpack_from("<I", raw_rd, start_pos)[0] != LZ4_LEGACY_MAGIC:
        return None
    p = start_pos + 4
    chunks: list[bytes] = []
    out_len = 0
    decoded_blocks = 0

    while p < total:
        if total - p < 4:
            break
        chunksize = struct.unpack_from("<I", raw_rd, p)[0]
        if chunksize == LZ4_LEGACY_MAGIC:
            p += 4
            continue
        p += 4
        if chunksize == 0:
            break
        if chunksize > LZ4_LEGACY_COMPRESS_BOUND or p + chunksize > total:
            return None
        rem_budget = max_output - out_len
        if rem_budget <= 0:
            return None
        blk_cap = min(LZ4_LEGACY_BLOCK_MAX, rem_budget)
        dec = lz4_decompress_block(raw_rd[p : p + chunksize], blk_cap)
        if dec is None:
            return None
        out_len += len(dec)
        chunks.append(dec)
        decoded_blocks += 1
        p += chunksize

    if decoded_blocks == 0:
        return None
    return b"".join(chunks), p


def decompress_gzip_member_bounded(
    raw_rd: bytes,
    start_pos: int,
    max_output: int,
) -> tuple[bytes, int] | None:
    """Decompress one gzip member with strict streaming output cap enforcement."""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks: list[bytes] = []
    out_len = 0
    cur = start_pos
    total = len(raw_rd)

    try:
        while not decomp.eof:
            if decomp.unconsumed_tail:
                src = decomp.unconsumed_tail
            else:
                if cur >= total:
                    return None
                src = raw_rd[cur : cur + 65536]
                cur += len(src)
            budget = max_output - out_len
            if budget < 0:
                return None
            piece = decomp.decompress(src, budget + 1)
            out_len += len(piece)
            if out_len > max_output:
                return None
            if piece:
                chunks.append(piece)
            if decomp.unconsumed_tail and not decomp.eof:
                return None
    except zlib.error:
        return None

    end_pos = cur - len(decomp.unused_data)
    if end_pos <= start_pos:
        return None
    return b"".join(chunks), end_pos


def _normalize_mod_stem(raw_name: str) -> str:
    """Normalize a Linux kernel module name/path to its modprobe stem (stripping .ko* and '-' -> '_')."""
    s = raw_name.strip()
    if not s or ("/" in s and s.endswith("/")):
        return ""
    base = posixpath.basename(s)
    for suf in (".ko.zst", ".ko.xz", ".ko.gz", ".ko"):
        if base.endswith(suf):
            base = base[: -len(suf)]
            break
    if not base or base in (".", ".."):
        return ""
    return base.replace("-", "_")


def _parse_cpio_stream(cpio_bytes: bytes, start_pos: int, state: dict[str, Any]) -> int | None:
    """Parse one complete SVR4 newc (`070701`) / crc (`070702`) CPIO archive through TRAILER!!!."""
    pos = start_pos
    total = len(cpio_bytes)
    while pos + 110 <= total:
        magic = cpio_bytes[pos : pos + 6]
        if magic not in (b"070701", b"070702"):
            return None
        try:
            mode = int(cpio_bytes[pos + 14 : pos + 22], 16)
            nlink = int(cpio_bytes[pos + 38 : pos + 46], 16)
            filesize = int(cpio_bytes[pos + 54 : pos + 62], 16)
            namesize = int(cpio_bytes[pos + 94 : pos + 102], 16)
            c_check = int(cpio_bytes[pos + 102 : pos + 110], 16)
        except ValueError:
            return None
        if namesize <= 0 or pos + 110 + namesize > total:
            return None
        if cpio_bytes[pos + 110 + namesize - 1] != 0:
            return None
        raw_name = cpio_bytes[pos + 110 : pos + 110 + namesize - 1]
        if b"\x00" in raw_name:
            return None
        name = raw_name.decode("utf-8", errors="surrogateescape")
        data_start = pos + ((110 + namesize + 3) & ~3)
        data_end = data_start + filesize
        if data_end > total:
            return None
        next_pos = data_start + ((filesize + 3) & ~3)
        if next_pos > total:
            return None

        if magic == b"070702" and (mode & 0o170000) == 0o100000:
            if (sum(cpio_bytes[data_start:data_end]) & 0xFFFFFFFF) != c_check:
                return None

        if name == "TRAILER!!!":
            if filesize != 0:
                return None
            return next_pos

        if name == ".":
            if (mode & 0o170000) != 0o040000:
                state["strict_ok"] = False
            pos = next_pos
            continue

        clean = name[2:] if name.startswith("./") else name
        if not clean or clean.startswith("/") or clean.endswith("/") or "//" in clean:
            state["strict_ok"] = False
            clean = clean.strip("/")
        parts = [p for p in clean.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts):
            state["strict_ok"] = False
            pos = next_pos
            continue

        symlinks: set[str] = state["symlinks"]
        non_dir_paths: set[str] = state["non_dir_paths"]
        for depth in range(1, len(parts)):
            anc = "/".join(parts[:depth])
            if anc in symlinks or anc in non_dir_paths:
                state["strict_ok"] = False
                break

        entry_path = "/".join(parts)
        ftype = mode & 0o170000
        is_dir = ftype == 0o040000
        is_regular = ftype == 0o100000
        is_symlink = ftype == 0o120000
        is_exec = (mode & 0o111) != 0

        if is_regular and nlink != 1:
            # SVR4 newc/crc CPIO stores payload data only on the final hard-link entry
            # sharing (ino, devmajor, devminor); never accept hard-linked regular files
            # in strict Stage 1 ramdisk inspection.
            state["strict_ok"] = False

        if is_symlink:
            symlinks.add(entry_path)
        if not is_dir:
            non_dir_paths.add(entry_path)

        # Record final extracted Stage 1 module & root-label state (last-writer-wins across concatenated CPIOs).
        if entry_path in ("lib", "lib/modules") and not is_dir:
            state["stage1_invalidated_roots"].add(entry_path)
            state["stage1_invalidated_roots"].add("lib/modules")
            state["modules_boot_seen"] = True
            state["modules_boot_raw"] = b""
            for k in list(state["modules_dep_raw_by_kver"].keys()):
                state["modules_dep_raw_by_kver"][k] = b""
            for k, fmap in state["module_files_by_kver"].items():
                for rk in list(fmap.keys()):
                    fmap[rk] = (False, False, 0)
        elif entry_path == "etc" and not is_dir:
            state["stage1_invalidated_roots"].add("etc")
            state["root_label_seen"] = True
            state["root_label_valid"] = False
            state["root_label_raw"] = None
        elif entry_path == "etc/headless-root-label":
            state["root_label_seen"] = True
            if is_regular and nlink == 1 and filesize <= 4096:
                state["root_label_valid"] = True
                state["root_label_raw"] = cpio_bytes[data_start:data_end]
            else:
                state["root_label_valid"] = False
                state["root_label_raw"] = None
        elif entry_path == "lib/modules/modules.boot":
            state["modules_boot_seen"] = True
            if is_regular and nlink == 1 and 0 < filesize <= 262144:
                state["modules_boot_raw"] = cpio_bytes[data_start:data_end]
            else:
                state["modules_boot_raw"] = b""
        elif len(parts) >= 3 and parts[0] == "lib" and parts[1] == "modules" and parts[2] != "modules.boot":
            kver_tok = parts[2]
            state["module_kvers"].add(kver_tok)
            fmap = state["module_files_by_kver"].setdefault(kver_tok, {})
            if len(parts) == 3:
                if not is_dir:
                    state["stage1_invalidated_roots"].add(f"lib/modules/{kver_tok}")
                    state["modules_dep_raw_by_kver"][kver_tok] = b""
                    for rk in list(fmap.keys()):
                        fmap[rk] = (False, False, 0)
            else:
                rel = "/".join(parts[3:])
                if rel == "modules.dep":
                    if is_regular and nlink == 1 and 0 < filesize <= 4 * 1024 * 1024:
                        state["modules_dep_raw_by_kver"][kver_tok] = cpio_bytes[data_start:data_end]
                    else:
                        state["modules_dep_raw_by_kver"][kver_tok] = b""
                if not is_dir:
                    # Replacing a parent directory with a non-directory invalidates any earlier children.
                    prefix = rel + "/"
                    for rk in list(fmap.keys()):
                        if rk.startswith(prefix):
                            fmap[rk] = (False, False, 0)
                reg_single = bool(is_regular and nlink == 1)
                fmap[rel] = (reg_single, is_dir, filesize if reg_single else 0)
        # Also record explicit kver stamp (`etc/headless-kver`) for zero-module boot images.
        elif entry_path == "etc/headless-kver" and is_regular and nlink == 1 and 0 < filesize <= 256:
            raw_kver = cpio_bytes[data_start:data_end]
            if b"\x00" not in raw_kver:
                try:
                    kver_tok = raw_kver.decode("utf-8").strip()
                except UnicodeDecodeError:
                    kver_tok = ""
                if kver_tok and ".." not in kver_tok and _KVER_TOKEN_RE.fullmatch(kver_tok):
                    state["module_kvers"].add(kver_tok)

        # Record stock Android indicators.
        if entry_path == "init.rc":
            state["android_markers"].add("init_rc")
        elif entry_path == "sepolicy":
            state["android_markers"].add("sepolicy")
        elif entry_path == "prop.default" or entry_path == "default.prop":
            state["android_markers"].add("prop_default")
        elif entry_path == "system/bin/init":
            if is_regular and cpio_bytes[data_start : data_start + 4] == b"\x7fELF":
                state["android_markers"].add("system_bin_init")
        elif parts[0] == "first_stage_ramdisk" and len(parts) >= 2:
            if parts[1].startswith("fstab."):
                state["android_markers"].add("fstab")

        if parts[0] == "init":
            if len(parts) > 1:
                state["strict_ok"] = False
            else:
                state["init_count"] += 1
                if state["init_count"] > 1:
                    state["strict_ok"] = False
                state["init_mode"] = mode
                state["init_is_regular"] = is_regular
                state["init_is_exec"] = is_exec
                state["init_is_symlink"] = is_symlink
                state["init_nlink"] = nlink
                if is_regular:
                    payload = cpio_bytes[data_start:data_end]
                    state["init_bytes"] = payload
                    if payload.startswith(b"\x7fELF"):
                        state["is_elf_init"] = True
                        state["android_markers"].add("elf_init")
                elif is_symlink:
                    tgt = cpio_bytes[data_start:data_end].decode("utf-8", errors="replace").strip()
                    state["init_bytes"] = None
                    state["init_symlink_target"] = tgt
                    if tgt.endswith("system/bin/init"):
                        state["android_markers"].add("init_symlink_system_bin_init")
                else:
                    state["init_bytes"] = None

        pos = next_pos
    return None


def _consume_cpio_buffer(buf: bytes, state: dict[str, Any]) -> bool:
    pos = 0
    total = len(buf)
    if total < 6 or buf[:6] not in (b"070701", b"070702"):
        return False
    found_any = False
    while pos < total:
        if found_any:
            while pos < total and buf[pos] == 0:
                pos += 1
            if pos >= total:
                break
            if (pos & 3) != 0:
                return False
        if buf[pos : pos + 6] not in (b"070701", b"070702"):
            return False
        nxt = _parse_cpio_stream(buf, pos, state)
        if nxt is None or nxt <= pos:
            return False
        found_any = True
        pos = nxt
    return found_any


def _is_headless_init_payload(payload: bytes) -> bool:
    """Return True iff payload is a valid headless-phone shell `/init` script."""
    if not payload or len(payload) > MAX_HEADLESS_INIT_BYTES:
        return False
    if not payload.startswith(b"#!"):
        return False
    if b"\x00" in payload:
        return False
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return False
    has_root_part = "headless.root_part=" in text
    has_marker = ("headless-init" in text) or ("headless-phone" in text) or ("headless.shell=" in text)
    has_switch_root = "switch_root" in text
    return has_root_part and has_marker and has_switch_root


def inspect_initramfs(
    raw_rd: bytes,
    *,
    max_decompressed: int = MAX_INITRAMFS_DECOMPRESSED,
) -> dict[str, Any]:
    """Decode and inspect a Linux initramfs buffer (raw CPIO, gzip, legacy LZ4) with strict memory caps."""
    state: dict[str, Any] = {
        "strict_ok": True,
        "init_bytes": None,
        "init_mode": 0,
        "init_is_regular": False,
        "init_is_exec": False,
        "init_is_symlink": False,
        "init_symlink_target": None,
        "init_nlink": 0,
        "init_count": 0,
        "is_elf_init": False,
        "symlinks": set(),
        "non_dir_paths": set(),
        "android_markers": set(),
        "module_kvers": set(),
        "modules_boot_seen": False,
        "modules_boot_raw": b"",
        "modules_dep_raw_by_kver": {},
        "module_files_by_kver": {},
        "stage1_invalidated_roots": set(),
        "root_label_seen": False,
        "root_label_valid": True,
        "root_label_raw": None,
    }

    pos = 0
    total = len(raw_rd)
    parsed_any = False
    total_decompressed = 0
    error: str | None = None

    while pos < total:
        while pos < total and raw_rd[pos] == 0:
            pos += 1
        if pos >= total:
            break

        if raw_rd[pos : pos + 6] in (b"070701", b"070702"):
            if (pos & 3) != 0:
                error = "misaligned raw CPIO archive header"
                parsed_any = False
                break
            nxt = _parse_cpio_stream(raw_rd, pos, state)
            if nxt is None or nxt <= pos:
                error = "malformed raw CPIO archive"
                parsed_any = False
                break
            parsed_any = True
            pos = nxt
            continue

        if raw_rd[pos : pos + 2] == b"\x1f\x8b":
            rem_cap = max_decompressed - total_decompressed
            res = decompress_gzip_member_bounded(raw_rd, pos, rem_cap)
            if res is None:
                error = "gzip initramfs decompression failed or exceeded bound"
                parsed_any = False
                break
            payload, end_pos = res
            total_decompressed += len(payload)
            if not _consume_cpio_buffer(payload, state):
                error = "malformed CPIO inside gzip initramfs"
                parsed_any = False
                break
            parsed_any = True
            pos = end_pos
            continue

        if raw_rd[pos : pos + 4] == b"\x02\x21\x4c\x18":
            rem_cap = max_decompressed - total_decompressed
            res = decompress_lz4_legacy_stream(raw_rd, pos, rem_cap)
            if res is None:
                error = "legacy LZ4 initramfs decompression failed or exceeded bound"
                parsed_any = False
                break
            payload, end_pos = res
            total_decompressed += len(payload)
            if not _consume_cpio_buffer(payload, state):
                error = "malformed CPIO inside legacy LZ4 initramfs"
                parsed_any = False
                break
            parsed_any = True
            pos = end_pos
            continue

        error = f"unsupported or corrupt initramfs member magic {raw_rd[pos : pos + 4]!r}"
        parsed_any = False
        break

    valid_strict = bool(parsed_any and error is None and state["strict_ok"])
    init_bytes = state["init_bytes"]
    init_valid = bool(
        valid_strict
        and state["init_count"] == 1
        and state["init_is_regular"]
        and state["init_is_exec"]
        and state["init_nlink"] == 1
        and isinstance(init_bytes, bytes)
    )
    is_headless = bool(
        init_valid
        and _is_headless_init_payload(init_bytes)
        and not state["android_markers"]
    )

    if not parsed_any:
        init_kind: str | None = "unreadable"
    elif is_headless:
        init_kind = "headless-script"
    elif state["is_elf_init"]:
        init_kind = "elf"
    elif state["init_is_symlink"]:
        init_kind = "symlink"
    elif isinstance(init_bytes, bytes) and init_bytes.startswith(b"#!"):
        init_kind = "script"
    elif state["init_count"] == 0:
        init_kind = "missing"
    else:
        init_kind = "other"

    ok = parsed_any and error is None
    modules_boot_entries: set[str] = set()
    if ok and state["modules_boot_seen"] and state["modules_boot_raw"] and b"\x00" not in state["modules_boot_raw"]:
        try:
            mb_text = state["modules_boot_raw"].decode("utf-8")
        except UnicodeDecodeError:
            mb_text = ""
        for ln in mb_text.split("\n"):
            if not ln or ln.startswith("#") or any(ch.isspace() for ch in ln):
                continue
            modules_boot_entries.add(_normalize_mod_stem(ln))

    ko_modules_by_kver: dict[str, set[str]] = {}
    if ok:
        for kver_tok, fmap in state["module_files_by_kver"].items():
            for rel, (is_reg, _is_d, sz) in fmap.items():
                if is_reg and sz > 0 and rel.endswith((".ko", ".ko.gz", ".ko.xz", ".ko.zst")):
                    stem = _normalize_mod_stem(rel)
                    if stem:
                        ko_modules_by_kver.setdefault(kver_tok, set()).add(stem)

    modules_dep_kvers = (
        sorted(k for k, raw in state["modules_dep_raw_by_kver"].items() if raw)
        if ok
        else []
    )

    return {
        "parsed": ok,
        "valid_strict": valid_strict,
        "error": error,
        "init_bytes": init_bytes if ok else None,
        "init_valid": init_valid,
        "init_kind": init_kind,
        "init_count": state["init_count"],
        "is_elf_init": bool(ok and state["is_elf_init"]),
        "is_headless_init": is_headless,
        "android_markers": sorted(state["android_markers"]) if ok else [],
        "module_kvers": sorted(state["module_kvers"]) if ok else [],
        "ko_module_kvers": sorted(ko_modules_by_kver.keys()) if ok else [],
        "ko_modules_by_kver": (
            {k: sorted(v) for k, v in sorted(ko_modules_by_kver.items())}
            if ok
            else {}
        ),
        "modules_boot_entries": sorted(modules_boot_entries) if ok else [],
        "modules_dep_kvers": modules_dep_kvers,
        "has_modules_boot": bool(ok and modules_boot_entries),
        "stage1_state": (
            {
                "modules_boot_seen": bool(state["modules_boot_seen"]),
                "modules_boot_raw": state["modules_boot_raw"],
                "modules_dep_raw_by_kver": dict(state["modules_dep_raw_by_kver"]),
                "module_files_by_kver": {k: dict(v) for k, v in state["module_files_by_kver"].items()},
                "invalidated_roots": sorted(state["stage1_invalidated_roots"]),
                "root_label_seen": bool(state["root_label_seen"]),
                "root_label_valid": bool(state["root_label_valid"]),
                "root_label_raw": state["root_label_raw"],
            }
            if ok
            else {
                "modules_boot_seen": False,
                "modules_boot_raw": b"",
                "modules_dep_raw_by_kver": {},
                "module_files_by_kver": {},
                "invalidated_roots": [],
                "root_label_seen": False,
                "root_label_valid": True,
                "root_label_raw": None,
            }
        ),
    }


def _is_region_empty(path: pathlib.Path, chunk_size: int = EMPTY_CHUNK_BYTES) -> bool:
    """Return True iff file/partition is 0-length or EVERY byte across the entire partition is 0x00 or 0xFF."""
    if chunk_size <= 0:
        chunk_size = EMPTY_CHUNK_BYTES
    try:
        with path.open("rb") as fp:
            first_chunk = fp.read(chunk_size)
            if not first_chunk:
                return True
            fill = first_chunk[0]
            if fill not in (0x00, 0xFF):
                return False
            fill_byte = bytes([fill])
            if first_chunk.strip(fill_byte):
                return False
            while True:
                buf = fp.read(chunk_size)
                if not buf:
                    break
                if buf.strip(fill_byte):
                    return False
            return True
    except OSError:
        return False


def _read_slice(path: pathlib.Path, offset: int, size: int) -> bytes | None:
    if size <= 0 or size > MAX_RAMDISK_READ_BYTES:
        return None
    try:
        with path.open("rb") as fp:
            fp.seek(offset)
            data = fp.read(size)
    except OSError:
        return None
    if len(data) != size:
        return None
    return data


def extract_ramdisk_kvers(
    *,
    vendor_boot_path: pathlib.Path | None = None,
    vendor_kernel_boot_path: pathlib.Path | None = None,
) -> set[str]:
    """Extract kernel release names from `lib/modules/<kver>/` and `etc/headless-kver` inside vendor ramdisk(s)."""
    kvers: set[str] = set()
    for vpath in (vendor_kernel_boot_path, vendor_boot_path):
        if vpath is None or not vpath.exists() or _is_region_empty(vpath):
            continue
        try:
            vinfo = parse_boot_image_file(vpath)
        except (ValueError, struct.error, OSError):
            continue
        if vinfo.get("format") != "vendor_boot":
            continue
        rd_base = int(vinfo.get("vendor_ramdisk_offset") or 0)
        rd_total = int(vinfo.get("vendor_ramdisk_size") or 0)
        table = vinfo.get("ramdisk_table") or []
        if table:
            for entry in table:
                esize = int(entry.get("size") or 0)
                eoff = int(entry.get("offset") or 0)
                raw = _read_slice(vpath, rd_base + eoff, esize)
                if raw:
                    rd = inspect_initramfs(raw)
                    kvers.update(rd["module_kvers"])
        elif rd_total > 0:
            raw = _read_slice(vpath, rd_base, rd_total)
            if raw:
                rd = inspect_initramfs(raw)
                kvers.update(rd["module_kvers"])
    return kvers


def classify_slot(
    *,
    boot_path: pathlib.Path | None = None,
    init_boot_path: pathlib.Path | None = None,
    vendor_boot_path: pathlib.Path | None = None,
    vendor_kernel_boot_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Classify an Android A/B slot as `headless-phone` | `android` | `empty` | `unknown` (fail-closed)."""
    result: dict[str, Any] = {
        "classification": "unknown",
        "reason": "",
        "boot": None,
        "init_boot": None,
        "vendor_boot": None,
        "vendor_kernel_boot": None,
        "init_kind": None,
        "has_avb_footer": False,
        "shell_mode": False,
        "cmdline": "",
        "module_kvers": [],
    }

    if boot_path is None or not boot_path.exists():
        result["reason"] = "boot partition path missing or unreadable"
        return result

    companions = [
        ("init_boot", init_boot_path),
        ("vendor_boot", vendor_boot_path),
        ("vendor_kernel_boot", vendor_kernel_boot_path),
    ]

    if _is_region_empty(boot_path):
        non_empty_companions = [
            name for name, p in companions if p is not None and p.exists() and not _is_region_empty(p)
        ]
        if not non_empty_companions:
            result["classification"] = "empty"
            result["reason"] = "boot partition is completely erased/zeroed"
            return result
        result["reason"] = f"boot partition is empty but companion partition(s) {non_empty_companions} are non-empty"
        return result

    try:
        boot_info = parse_boot_image_file(boot_path)
    except (ValueError, struct.error, OSError) as exc:
        result["reason"] = f"boot partition failed header validation: {exc}"
        return result
    if boot_info.get("format") != "boot":
        result["reason"] = f"boot partition is not an ANDROID! image (got {boot_info.get('format')})"
        return result
    result["boot"] = boot_info

    avb_footer_present = has_avb_footer(boot_path)

    if init_boot_path is not None and init_boot_path.exists() and not _is_region_empty(init_boot_path):
        try:
            ib_info = parse_boot_image_file(init_boot_path)
        except (ValueError, struct.error, OSError) as exc:
            result["reason"] = f"init_boot partition failed header validation: {exc}"
            return result
        if ib_info.get("format") != "boot" or ib_info.get("header_version") != 4:
            result["reason"] = "init_boot partition is not a valid ANDROID! v4 image"
            return result
        result["init_boot"] = ib_info
        if has_avb_footer(init_boot_path):
            avb_footer_present = True

    for key, vpath in (("vendor_boot", vendor_boot_path), ("vendor_kernel_boot", vendor_kernel_boot_path)):
        if vpath is not None and vpath.exists() and not _is_region_empty(vpath):
            try:
                vinfo = parse_boot_image_file(vpath)
            except (ValueError, struct.error, OSError) as exc:
                result["reason"] = f"{key} partition failed header validation: {exc}"
                return result
            if vinfo.get("format") != "vendor_boot":
                result["reason"] = f"{key} partition is not a valid VNDRBOOT image"
                return result
            result[key] = vinfo

    result["has_avb_footer"] = avb_footer_present

    cmd_parts = [
        str(boot_info.get("cmdline") or ""),
        str((result["vendor_boot"] or {}).get("cmdline") or ""),
        str((result["vendor_kernel_boot"] or {}).get("cmdline") or ""),
    ]
    shim_cmd = extract_boot_shim_cmdline(boot_path, boot_info)
    if shim_cmd:
        cmd_parts.append(shim_cmd)
    combined_cmdline = " ".join(part for part in cmd_parts if part).strip()
    result["cmdline"] = combined_cmdline
    result["shell_mode"] = has_shell_mode_flag(combined_cmdline)

    # Inspect ALL present non-empty generic ramdisks (`boot` AND `init_boot`) so mixed boot+init_boot cannot spoof.
    ramdisk_sources: list[tuple[str, pathlib.Path, int, int]] = []
    if int(boot_info.get("ramdisk_size") or 0) > 0:
        ramdisk_sources.append(
            ("boot", boot_path, int(boot_info["ramdisk_offset"]), int(boot_info["ramdisk_size"]))
        )
    if result["init_boot"] is not None:
        assert init_boot_path is not None
        ib_rd_size = int(result["init_boot"].get("ramdisk_size") or 0)
        if ib_rd_size <= 0:
            result["classification"] = "unknown"
            result["reason"] = "non-empty init_boot partition has ramdisk_size=0"
            return result
        ramdisk_sources.append(
            ("init_boot", init_boot_path, int(result["init_boot"]["ramdisk_offset"]), ib_rd_size)
        )

    if not ramdisk_sources:
        if avb_footer_present:
            result["classification"] = "android"
            result["reason"] = "valid ANDROID! kernel-only boot image with AVBf footer (no headless ramdisk)"
            return result
        result["reason"] = "valid ANDROID! boot image has no inspectable generic ramdisk"
        return result

    inspected: list[tuple[str, dict[str, Any] | None, str | None]] = []
    kvers: set[str] = set()
    for src_name, rd_path, rd_offset, rd_size in ramdisk_sources:
        raw_rd = _read_slice(rd_path, rd_offset, rd_size)
        if raw_rd is None:
            inspected.append((src_name, None, f"unable to read {src_name} generic ramdisk ({rd_size} bytes) within safety bound"))
            continue
        rd_info = inspect_initramfs(raw_rd)
        inspected.append((src_name, rd_info, rd_info.get("error")))
        kvers.update(rd_info["module_kvers"])

    if len(inspected) == 1:
        _, only_info, only_err = inspected[0]
        result["init_kind"] = only_info["init_kind"] if (only_info is not None and not only_err) else "unreadable"
    else:
        if any(info is None or not info["parsed"] or bool(err) for _, info, err in inspected):
            result["init_kind"] = "unreadable"
        elif all(info is not None and info["is_headless_init"] for _, info, _ in inspected):
            result["init_kind"] = "headless-script"
        elif any(info is not None and info["is_elf_init"] for _, info, _ in inspected):
            result["init_kind"] = "elf"
        else:
            result["init_kind"] = "mixed"

    # Collect kernel release directories from vendor_boot/vendor_kernel_boot ramdisks as well.
    if result["vendor_boot"] is not None or result["vendor_kernel_boot"] is not None:
        kvers.update(
            extract_ramdisk_kvers(
                vendor_boot_path=vendor_boot_path if result["vendor_boot"] is not None else None,
                vendor_kernel_boot_path=vendor_kernel_boot_path if result["vendor_kernel_boot"] is not None else None,
            )
        )
    result["module_kvers"] = sorted(kvers)

    any_unreadable = any(info is None or not info["parsed"] or bool(err) for _, info, err in inspected)
    any_headless = any(info is not None and info["is_headless_init"] for _, info, _ in inspected)
    all_headless = all(info is not None and info["is_headless_init"] for _, info, _ in inspected)
    elf_sources = [src for src, info, _ in inspected if info is not None and info["is_elf_init"]]
    android_markers = sorted(
        {m for _, info, _ in inspected if info is not None for m in info["android_markers"]}
    )

    # Fail closed if ANY present non-empty generic ramdisk failed read/decompression/CPIO parsing!
    # NEVER classify a partially unreadable slot as 'android' (which would allow cleanup to prune modules).
    if any_unreadable:
        result["classification"] = "unknown"
        errs = [
            f"{src}: {err or 'unreadable'}"
            for src, info, err in inspected
            if info is None or not info["parsed"] or bool(err)
        ]
        result["reason"] = f"initramfs inspection failed ({'; '.join(errs)})"
        return result

    # Conflicting / mixed signals or Android markers in ANY generic ramdisk NEVER classify as headless-phone!
    if elf_sources or android_markers:
        if any_headless:
            result["classification"] = "unknown"
            markers_str = ", ".join(android_markers) if android_markers else "elf_init"
            result["reason"] = (
                f"conflicting generic ramdisks across {[s for s, _, _ in inspected]}: "
                f"headless-phone /init alongside Android markers ({markers_str})"
            )
            return result
        result["classification"] = "android"
        if elf_sources:
            result["reason"] = f"generic ramdisk ({', '.join(elf_sources)}) /init is an ELF binary (stock Android/GrapheneOS)"
        else:
            result["reason"] = f"generic ramdisk contains Android markers: {', '.join(android_markers)}"
        return result

    # Strict positive match for headless-phone: if ANY generic ramdisk contains headless-phone /init,
    # never fall through to 'android' even when an AVBf footer is present (e.g. kernel-less or mixed slots).
    if any_headless:
        if not all_headless:
            result["classification"] = "unknown"
            kinds = [f"{src}={info['init_kind'] if info else 'unreadable'}" for src, info, _ in inspected]
            result["reason"] = (
                f"mixed generic ramdisks ({', '.join(kinds)}): headless-phone /init alongside non-headless ramdisk"
            )
            return result
        if int(boot_info.get("kernel_size") or 0) <= 0:
            result["classification"] = "unknown"
            result["reason"] = "ramdisk contains headless-phone /init, but boot image has kernel_size=0"
            return result
        if "headless.root_part=" not in combined_cmdline:
            result["classification"] = "unknown"
            result["reason"] = (
                "ramdisk contains headless-phone /init, but slot cmdline lacks headless.root_part= "
                "(possible mixed/partial flash)"
            )
            return result
        result["classification"] = "headless-phone"
        result["reason"] = "verified ANDROID! boot image with headless-phone /init script"
        return result

    if avb_footer_present:
        result["classification"] = "android"
        result["reason"] = "valid ANDROID! image carries AVBf signature footer and non-headless ramdisk"
        return result

    result["classification"] = "unknown"
    kinds = [f"{src}={info['init_kind'] if info else 'unreadable'}" for src, info, _ in inspected]
    result["reason"] = f"unrecognized non-headless /init ({', '.join(kinds)})"
    return result
