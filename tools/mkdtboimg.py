#!/usr/bin/env python3
"""Minimal zero-dependency AOSP DTBO v0 image builder for headless-phone.

Implements the AOSP `dt_table_header` + `dt_table_entry` v0 binary format
(magic 0xd7b7ab1e, big-endian) used by Qualcomm ABL and Android Boot Header v3/v4
devices such as the Motorola Moto G85 5G (`malmo`).

Usage:
  python3 tools/mkdtboimg.py create <out.img> [--page_size=4096] [--id=0] [--rev=0] <dtbo1> [<dtbo2> ...]
"""

from __future__ import annotations

import argparse
import pathlib
import struct
import sys
from typing import Sequence

DTBO_MAGIC = 0xD7B7AB1E
FDT_MAGIC = 0xD00DFEED
DT_TABLE_HEADER_SIZE = 32
DT_TABLE_ENTRY_SIZE = 32
DT_TABLE_VERSION = 0


def _parse_u32(raw: str) -> int:
    val = int(raw.strip(), 0)
    if val < 0 or val > 0xFFFFFFFF:
        raise ValueError(f"value out of uint32 range: {raw!r}")
    return val


def _validate_page_size(page_size: int) -> int:
    if page_size < 512 or page_size > 65536 or (page_size & (page_size - 1)) != 0:
        raise ValueError(f"invalid page_size={page_size} (must be power of two in 512..65536)")
    return page_size


def build_dtbo_image(
    dtbo_blobs: Sequence[bytes],
    *,
    page_size: int = 4096,
    entry_id: int = 0,
    entry_rev: int = 0,
    custom: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> bytes:
    """Pack one or more compiled FDT overlay (.dtbo) blobs into an AOSP DTBO v0 image."""
    _validate_page_size(page_size)
    if not dtbo_blobs:
        raise ValueError("at least one .dtbo input blob is required")

    validated_blobs: list[bytes] = []
    for idx, blob in enumerate(dtbo_blobs):
        if len(blob) < 40:
            raise ValueError(f"DTBO input #{idx} is too short ({len(blob)} bytes) to be a valid FDT")
        magic, totalsize = struct.unpack_from(">2I", blob, 0)
        if magic != FDT_MAGIC:
            raise ValueError(
                f"DTBO input #{idx} has invalid FDT magic 0x{magic:08x} (expected 0x{FDT_MAGIC:08x})"
            )
        if totalsize < 40 or totalsize > len(blob):
            raise ValueError(
                f"DTBO input #{idx} has invalid FDT totalsize={totalsize} (must be 40..{len(blob)})"
            )
        # Pad each blob to 4-byte alignment per AOSP mkdtboimg conventions.
        pad = (4 - (len(blob) % 4)) % 4
        validated_blobs.append(blob + (b"\x00" * pad))

    entry_count = len(validated_blobs)
    entries_offset = DT_TABLE_HEADER_SIZE
    payload_offset = entries_offset + entry_count * DT_TABLE_ENTRY_SIZE

    entries_bytes = bytearray()
    payload_bytes = bytearray()
    cur_offset = payload_offset
    for blob in validated_blobs:
        entries_bytes.extend(
            struct.pack(
                ">8I",
                len(blob),
                cur_offset,
                entry_id,
                entry_rev,
                custom[0],
                custom[1],
                custom[2],
                custom[3],
            )
        )
        payload_bytes.extend(blob)
        cur_offset += len(blob)

    total_size = cur_offset
    header = struct.pack(
        ">8I",
        DTBO_MAGIC,
        total_size,
        DT_TABLE_HEADER_SIZE,
        DT_TABLE_ENTRY_SIZE,
        entry_count,
        entries_offset,
        page_size,
        DT_TABLE_VERSION,
    )
    return header + bytes(entries_bytes) + bytes(payload_bytes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build an AOSP DTBO v0 image from one or more compiled .dtbo overlay blobs."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    create_p = sub.add_parser("create", help="Create a DTBO v0 image")
    create_p.add_argument("output", type=pathlib.Path, help="Output dtbo.img path")
    create_p.add_argument(
        "--page_size",
        type=_parse_u32,
        default=4096,
        help="DTBO header page_size in bytes (default: 4096)",
    )
    create_p.add_argument("--version", type=_parse_u32, default=0, help="DTBO header version (only 0 supported)")
    create_p.add_argument("--id", dest="entry_id", type=_parse_u32, default=0, help="Entry id field (default: 0)")
    create_p.add_argument("--rev", dest="entry_rev", type=_parse_u32, default=0, help="Entry rev field (default: 0)")
    create_p.add_argument("--custom0", type=_parse_u32, default=0)
    create_p.add_argument("--custom1", type=_parse_u32, default=0)
    create_p.add_argument("--custom2", type=_parse_u32, default=0)
    create_p.add_argument("--custom3", type=_parse_u32, default=0)
    create_p.add_argument("inputs", nargs="+", type=pathlib.Path, help="Compiled .dtbo overlay files")

    args = parser.parse_args(argv)
    if args.version != 0:
        print(f"ERROR: unsupported DTBO version={args.version} (only version 0 is supported)", file=sys.stderr)
        return 1

    blobs: list[bytes] = []
    for p in args.inputs:
        if not p.is_file():
            print(f"ERROR: DTBO input file not found: {p}", file=sys.stderr)
            return 1
        blobs.append(p.read_bytes())

    try:
        image = build_dtbo_image(
            blobs,
            page_size=args.page_size,
            entry_id=args.entry_id,
            entry_rev=args.entry_rev,
            custom=(args.custom0, args.custom1, args.custom2, args.custom3),
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(image)
    return 0


if __name__ == "__main__":
    sys.exit(main())
