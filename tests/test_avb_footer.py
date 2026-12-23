#!/usr/bin/env python3
"""Unit tests for tools/avb_footer.py and FASTBOOT_PRODUCTS multi-product matching."""

from __future__ import annotations

import hashlib
import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import avb_footer  # noqa: E402
import flash  # noqa: E402
import triage  # noqa: E402


def _make_minimal_boot_v4(path: Path) -> None:
    """Create a minimal structurally valid Header v4 boot image for flasher tests."""
    page = 4096
    kernel = b"K" * 4096
    ramdisk = b"R" * 4096
    # Header v4: magic(8), ksz(I), rsz(I), os_ver(I), hdr_sz(I), reserved(16), hdr_ver(I), cmdline(1536), sig_sz(I)
    hdr = struct.pack(
        "<8sIIII16sI1536sI",
        b"ANDROID!",
        len(kernel),
        len(ramdisk),
        0,
        1584,
        b"\x00" * 16,
        4,
        b"",
        0,
    )
    hdr_padded = hdr + b"\x00" * (page - len(hdr))
    path.write_bytes(hdr_padded + kernel + ramdisk)


# Real 72-byte FDT compiled by `dtc -I dts -O dtb` from `/dts-v1/; / {};`
DTC_MINIMAL_FDT = bytes.fromhex(
    "d00dfeed00000048000000380000004800000028000000110000001000000000"
    "0000000000000010000000000000000000000000000000000000000100000000"
    "0000000200000009"
)

# Real 376-byte pdx223 base FDT compiled by `dtc -@` with /__symbols__/{firmware,arch_timer,tlmm}.
DTC_PDX223_BASE_FDT = bytes.fromhex(
    "d00dfeed00000178000000380000014c00000028000000110000001000000000"
    "0000002c00000114000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d776172650000000000000003000000040000000b"
    "00000001000000020000000174696d657200000000000003000000040000000b"
    "000000020000000200000001736f6340300000000000000170696e6374726c40"
    "663130303030300000000003000000040000000b000000030000000200000002"
    "000000015f5f73796d626f6c735f5f00000000030000000a000000132f666972"
    "6d7761726500000000000003000000070000001c2f74696d6572000000000003"
    "00000017000000272f736f6340302f70696e6374726c40663130303030300000"
    "000000020000000200000009636f6d70617469626c65007068616e646c650066"
    "69726d7761726500617263685f74696d657200746c6d6d00"
)

# Real 279-byte pdx223 overlay FDT compiled by `dtc -@` targeting &tlmm via /__fixups__.
DTC_PDX223_OVERLAY_FDT = bytes.fromhex(
    "d00dfeed0000011700000038000000ec00000028000000110000001000000000"
    "0000002b000000b4000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000300000012"
    "6f6b00000000000200000002000000015f5f6669787570735f5f000000000003"
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000"
    "000000020000000200000009636f6d70617469626c6500746172676574006865"
    "61646c6573732d70686f6e652d6474626f00746c6d6d00"
)

# Real 327-byte pdx223 base FDT with /__symbols__/firmware removed (ABL-unbootable).
DTC_PDX223_NO_FIRMWARE_FDT = bytes.fromhex(
    "d00dfeed00000147000000380000012400000028000000110000001000000000"
    "00000023000000ec000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d7761726500000000000000020000000174696d65"
    "7200000000000003000000040000000b000000010000000200000001736f6340"
    "300000000000000170696e6374726c4066313030303030000000000300000004"
    "0000000b000000020000000200000002000000015f5f73796d626f6c735f5f00"
    "0000000300000007000000132f74696d6572000000000003000000170000001e"
    "2f736f6340302f70696e6374726c406631303030303000000000000200000002"
    "00000009636f6d70617469626c65007068616e646c6500617263685f74696d65"
    "7200746c6d6d00"
)

# Real 287-byte overlay FDT referencing nonexistent symbol &missing_node.
DTC_PDX223_BAD_OVERLAY_FDT = bytes.fromhex(
    "d00dfeed0000011f00000038000000ec00000028000000110000001000000000"
    "00000033000000b4000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000400000012"
    "626164000000000200000002000000015f5f6669787570735f5f000000000003"
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000"
    "000000020000000200000009636f6d70617469626c6500746172676574006865"
    "61646c6573732d70686f6e652d6474626f006d697373696e675f6e6f646500"
)

# Real 360-byte pdx223 base FDT with phandle deleted from /soc@0/pinctrl@f100000 (fdtoverlay FDT_ERR_NOTFOUND).
DTC_PDX223_TLMM_NO_PHANDLE_FDT = bytes.fromhex(
    "d00dfeed00000168000000380000013c00000028000000110000001000000000"
    "0000002c00000104000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d776172650000000000000003000000040000000b"
    "00000001000000020000000174696d657200000000000003000000040000000b"
    "000000020000000200000001736f6340300000000000000170696e6374726c40"
    "66313030303030000000000200000002000000015f5f73796d626f6c735f5f00"
    "000000030000000a000000132f6669726d776172650000000000000300000007"
    "0000001c2f74696d657200000000000300000017000000272f736f6340302f70"
    "696e6374726c40663130303030300000000000020000000200000009636f6d70"
    "617469626c65007068616e646c65006669726d7761726500617263685f74696d"
    "657200746c6d6d00"
)

# Real 356-byte overlay FDT with /__symbols__/dangling = "/fragment@999/__overlay__/absent" (fdtoverlay FDT_ERR_BADOVERLAY).
DTC_PDX223_BAD_OVL_SYM_FDT = bytes.fromhex(
    "d00dfeed00000164000000380000013000000028000000110000001000000000"
    "00000034000000f8000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000300000012"
    "6f6b00000000000200000002000000015f5f6669787570735f5f000000000003"
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000"
    "00000002000000015f5f73796d626f6c735f5f0000000003000000210000002b"
    "2f667261676d656e74403939392f5f5f6f7665726c61795f5f2f616273656e74"
    "00000000000000020000000200000009636f6d70617469626c65007461726765"
    "7400686561646c6573732d70686f6e652d6474626f00746c6d6d0064616e676c"
    "696e6700"
)

# Real 406-byte base FDT where tlmm has phandle=<0> + linux,phandle=<5> (fdt_get_phandle returns 0 -> FDT_ERR_NOTFOUND).
DTC_PDX223_TLMM_PHANDLE_ZERO_FDT = bytes.fromhex(
    "d00dfeed00000196000000380000015c00000028000000110000001000000000"
    "0000003a00000124000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d776172650000000000000003000000040000000b"
    "00000001000000020000000174696d657200000000000003000000040000000b"
    "000000020000000200000001736f6340300000000000000170696e6374726c40"
    "663130303030300000000003000000040000000b000000000000000300000004"
    "00000013000000050000000200000002000000015f5f73796d626f6c735f5f00"
    "000000030000000a000000212f6669726d776172650000000000000300000007"
    "0000002a2f74696d657200000000000300000017000000352f736f6340302f70"
    "696e6374726c40663130303030300000000000020000000200000009636f6d70"
    "617469626c65007068616e646c65006c696e75782c7068616e646c6500666972"
    "6d7761726500617263685f74696d657200746c6d6d00"
)

# Real 349-byte overlay FDT overwriting tlmm's phandle during merge while exporting /__symbols__/s (FDT_ERR_NOTFOUND).
DTC_PDX223_OVL_OVERWRITE_PHANDLE_SYM_FDT = bytes.fromhex(
    "d00dfeed0000015d000000380000013c00000028000000110000001000000000"
    "0000002100000104000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000400000012"
    "00000002000000016368696c6400000000000002000000020000000200000001"
    "5f5f6669787570735f5f000000000003000000150000001a2f667261676d656e"
    "7440303a7461726765743a300000000000000002000000015f5f73796d626f6c"
    "735f5f00000000030000001e0000001f2f667261676d656e7440302f5f5f6f76"
    "65726c61795f5f2f6368696c64000000000000020000000200000009636f6d70"
    "617469626c6500746172676574007068616e646c6500746c6d6d007300"
)

# Real 331-byte overlay FDT with /__symbols__/phandle string property (fdtoverlay FDT_ERR_BADPHANDLE).
DTC_PDX223_OVL_SYM_NAMED_PHANDLE_FDT = bytes.fromhex(
    "d00dfeed0000014b000000380000012c00000028000000110000001000000000"
    "0000001f000000f4000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000016368696c64000000"
    "000000020000000200000002000000015f5f6669787570735f5f000000000003"
    "00000015000000122f667261676d656e7440303a7461726765743a3000000000"
    "00000002000000015f5f73796d626f6c735f5f00000000030000001e00000017"
    "2f667261676d656e7440302f5f5f6f7665726c61795f5f2f6368696c64000000"
    "000000020000000200000009636f6d70617469626c650074617267657400746c"
    "6d6d007068616e646c6500"
)

# Real 330-byte overlay FDT whose /__fixups__ mutates /__symbols__/s into invalid non-path bytes (fdtoverlay FDT_ERR_BADVALUE).
DTC_PDX223_OVL_FIXUP_CORRUPTS_SYM_FDT = bytes.fromhex(
    "d00dfeed0000014a000000380000012c00000028000000110000001000000000"
    "0000001e000000f4000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000070000000b"
    "2f736f6340300000000000015f5f6f7665726c61795f5f00000000016368696c"
    "64000000000000020000000200000002000000015f5f6669787570735f5f0000"
    "0000000300000011000000172f5f5f73796d626f6c735f5f3a733a3000000000"
    "00000002000000015f5f73796d626f6c735f5f00000000030000001e0000001c"
    "2f667261676d656e7440302f5f5f6f7665726c61795f5f2f6368696c64000000"
    "000000020000000200000009636f6d70617469626c65007461726765742d7061"
    "746800746c6d6d007300"
)

# Real 416-byte pdx223 base FDT with /device@0/oldchild for libfdt prepend-order verification.
DTC_PDX223_PREPEND_BASE_FDT = bytes.fromhex(
    "d00dfeed000001a0000000380000017400000028000000110000001000000000"
    "0000002c0000013c000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d776172650000000000000003000000040000000b"
    "00000001000000020000000174696d657200000000000003000000040000000b"
    "000000020000000200000001736f6340300000000000000170696e6374726c40"
    "663130303030300000000003000000040000000b000000030000000200000002"
    "00000001646576696365403000000000000000016f6c646368696c6400000000"
    "0000000200000002000000015f5f73796d626f6c735f5f00000000030000000a"
    "000000132f6669726d7761726500000000000003000000070000001c2f74696d"
    "657200000000000300000017000000272f736f6340302f70696e6374726c4066"
    "3130303030300000000000020000000200000009636f6d70617469626c650070"
    "68616e646c65006669726d7761726500617263685f74696d657200746c6d6d00"
)

# Real 318-byte overlay FDT: frag0 inserts device@1 { extra {}; }, frag1 targets /device/extra (fdtoverlay OK).
DTC_PDX223_PREPEND_OK_OVL_FDT = bytes.fromhex(
    "d00dfeed0000013e000000380000012000000028000000110000001000000000"
    "0000001e000000e8000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000020000000b"
    "2f000000000000015f5f6f7665726c61795f5f00000000016465766963654031"
    "0000000000000001657874726100000000000002000000020000000200000002"
    "00000001667261676d656e7440310000000000030000000e0000000b2f646576"
    "6963652f6578747261000000000000015f5f6f7665726c61795f5f0000000003"
    "00000005000000176f6b61790000000000000002000000020000000200000009"
    "636f6d70617469626c65007461726765742d706174680073746174757300"
)

# Real 306-byte overlay FDT: frag0 inserts device@1 {}, shadowing device@0/oldchild; frag1 targets /device/oldchild (FDT_ERR_NOTFOUND).
DTC_PDX223_PREPEND_SHADOW_OVL_FDT = bytes.fromhex(
    "d00dfeed00000132000000380000011400000028000000110000001000000000"
    "0000001e000000dc000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000020000000b"
    "2f000000000000015f5f6f7665726c61795f5f00000000016465766963654031"
    "0000000000000002000000020000000200000001667261676d656e7440310000"
    "00000003000000110000000b2f6465766963652f6f6c646368696c6400000000"
    "000000015f5f6f7665726c61795f5f000000000300000005000000176f6b6179"
    "0000000000000002000000020000000200000009636f6d70617469626c650074"
    "61726765742d706174680073746174757300"
)


def _make_valid_fdt() -> bytes:
    return DTC_PDX223_BASE_FDT


def _make_valid_overlay_fdt() -> bytes:
    return DTC_PDX223_OVERLAY_FDT


def _make_minimal_vendor_boot_v4(path: Path, *, dtb: bytes | None = None) -> None:
    """Create a minimal structurally valid Header v4 vendor_boot image for flasher tests."""
    page = 4096
    vramdisk = b"V" * 128
    dtb_bytes = _make_valid_fdt() if dtb is None else dtb
    table_entry = struct.pack("<III32s64s", len(vramdisk), 0, 1, b"", b"")
    buf = bytearray(page)
    struct.pack_into("<8sIIIII", buf, 0, b"VNDRBOOT", 4, page, 0x8000, 0x1000000, len(vramdisk))
    struct.pack_into(
        "<I16sIIQIIII",
        buf,
        2076,
        0x100,
        b"",
        2128,
        len(dtb_bytes),
        0x1F00000,
        len(table_entry),
        1,
        len(table_entry),
        0,
    )
    rd_block = vramdisk + b"\x00" * (page - len(vramdisk))
    dtb_block = (dtb_bytes + b"\x00" * (page - len(dtb_bytes))) if dtb_bytes else b""
    tbl_block = table_entry + b"\x00" * (page - len(table_entry))
    path.write_bytes(bytes(buf) + rd_block + dtb_block + tbl_block)


class TestAvbFooter(unittest.TestCase):
    def test_add_hash_footer_structure_and_digest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "boot.img"
            payload = b"ANDROID!" + bytes(range(256)) * 32
            img.write_bytes(payload)
            salt = bytes.fromhex("ab" * 32)
            part_size = 131072

            info = avb_footer.add_hash_footer(
                image_path=img,
                partition_name="boot",
                partition_size=part_size,
                salt=salt,
                props=[("com.android.build.boot.os_version", "17")],
            )
            data = img.read_bytes()
            self.assertEqual(len(data), part_size)
            self.assertEqual(data[: len(payload)], payload)

            # Verify footer at end of partition
            footer = data[-64:]
            magic, maj, mino, orig_sz, vb_off, vb_sz = struct.unpack_from("!4s2LQQQ", footer, 0)
            self.assertEqual(magic, b"AVBf")
            self.assertEqual((maj, mino), (1, 0))
            self.assertEqual(orig_sz, len(payload))
            self.assertEqual(vb_off, 12288)
            self.assertEqual(vb_sz, info["vbmeta_size"])

            # Verify AVB0 header at vbmeta_offset
            vb = data[vb_off : vb_off + vb_sz]
            vb_magic, v_maj, v_min, auth_sz, aux_sz, alg = struct.unpack_from("!4s2L2QL", vb, 0)
            self.assertEqual(vb_magic, b"AVB0")
            self.assertEqual((v_maj, v_min), (1, 0))
            self.assertEqual(auth_sz, 0)
            self.assertEqual(alg, 0)
            self.assertEqual(vb_sz, 256 + aux_sz)

            # Verify digest inside hash descriptor
            expected_digest = hashlib.sha256(salt + payload).digest()
            self.assertEqual(info["digest"], expected_digest.hex())
            self.assertIn(expected_digest, vb[256:])

            # Verify verify_hash_footer catches missing, undersized, wrong-partition, and tampered images
            info_v = avb_footer.verify_hash_footer(image_path=img, expected_partition="boot", expected_partition_size=part_size)
            self.assertEqual(info_v["digest"], expected_digest.hex())
            with self.assertRaisesRegex(ValueError, "does not equal target partition size"):
                avb_footer.verify_hash_footer(image_path=img, expected_partition="boot", expected_partition_size=part_size + 4096)
            with self.assertRaisesRegex(ValueError, "does not match expected partition"):
                avb_footer.verify_hash_footer(image_path=img, expected_partition="vendor_boot", expected_partition_size=part_size)
            tampered = Path(td) / "tampered.img"
            raw_t = bytearray(img.read_bytes())
            raw_t[16] ^= 0xFF
            tampered.write_bytes(bytes(raw_t))
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                avb_footer.verify_hash_footer(image_path=tampered, expected_partition="boot", expected_partition_size=part_size)

            # Double-footering must fail closed
            with self.assertRaisesRegex(ValueError, "already contains an AVBf footer"):
                avb_footer.add_hash_footer(image_path=img, partition_name="boot", partition_size=part_size)

    def test_add_hash_footer_rejects_oversized_or_unaligned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "dtbo.img"
            img.write_bytes(b"\xd7\xb7\xab\x1e" + b"\x00" * 8188)
            with self.assertRaisesRegex(ValueError, "positive multiple of 4096"):
                avb_footer.add_hash_footer(image_path=img, partition_name="dtbo", partition_size=12345)
            with self.assertRaisesRegex(ValueError, "exceeding partition_size"):
                avb_footer.add_hash_footer(image_path=img, partition_name="dtbo", partition_size=8192)

    def test_make_vbmeta_disabled_cli_and_bad_salt_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "vbmeta.img"
            rc = avb_footer.main(["make-vbmeta-disabled", "--output", str(out), "--flags", "3", "--size", "4096"])
            self.assertEqual(rc, 0)
            self.assertEqual(out.stat().st_size, 4096)
            with out.open("rb") as fp:
                parsed = triage.parse_boot_image_stream(fp, name="vbmeta.img")
            self.assertEqual(parsed["format"], "vbmeta")
            self.assertEqual(parsed["magic"], "AVB0")
            self.assertEqual(parsed["algorithm_type"], 0)
            self.assertEqual(struct.unpack_from("!L", out.read_bytes(), 120)[0], 3)

            img = Path(td) / "boot.img"
            img.write_bytes(b"ANDROID!" + b"\x00" * 4088)
            with self.assertRaises(SystemExit) as ctx:
                avb_footer.main(
                    [
                        "add-hash-footer",
                        "--image",
                        str(img),
                        "--partition-name",
                        "boot",
                        "--partition-size",
                        "131072",
                        "--salt",
                        "not-hex!",
                    ]
                )
            self.assertNotEqual(ctx.exception.code, 0)


def _make_minimal_dtbo(path: Path, *, entry_count: int = 1, payload: bytes | None = None) -> None:
    blob = _make_valid_overlay_fdt() if payload is None else payload
    entries_off = 32
    entry_sz = 32
    payload_start = entries_off + entry_count * entry_sz
    total = payload_start + entry_count * len(blob)
    hdr = struct.pack(">8I", 0xD7B7AB1E, total, 32, entry_sz, entry_count, entries_off, 4096, 0)
    entries = bytearray()
    payloads = bytearray()
    for i in range(entry_count):
        off = payload_start + i * len(blob)
        entries += struct.pack(">8I", len(blob), off, i, 0, 0, 0, 0, 0)
        payloads += blob
    path.write_bytes(hdr + bytes(entries) + bytes(payloads))


class TestFastbootProductsAllowlist(unittest.TestCase):
    def _build_bundle(
        self,
        bdir: Path,
        fastboot_products: list[str] | None = None,
        *,
        with_avb_footers: bool = True,
        with_dtbo: bool = True,
        header_version: int = 4,
        part_size: int = 131072,
    ) -> None:
        boot = bdir / "boot.img"
        vboot = bdir / "vendor_boot.img"
        if header_version == 4:
            _make_minimal_boot_v4(boot)
            _make_minimal_vendor_boot_v4(vboot)
        elif header_version == 3:
            b3 = bytearray(4096 * 3)
            b3[0:8] = b"ANDROID!"
            struct.pack_into("<IIIII", b3, 8, 4096, 4096, 0, 1580, 0)
            struct.pack_into("<I", b3, 40, 3)
            boot.write_bytes(bytes(b3))
            v3 = bytearray(4096 * 3)
            v3[0:8] = b"VNDRBOOT"
            dtb3 = _make_valid_fdt()
            struct.pack_into("<IIIII", v3, 8, 3, 4096, 0, 0, 4096)
            struct.pack_into("<IIQ", v3, 2096, 2112, len(dtb3), 0x1F00000)
            v3[8192 : 8192 + len(dtb3)] = dtb3
            vboot.write_bytes(bytes(v3))
        else:
            raise ValueError(f"unsupported header_version {header_version}")

        dtbo = bdir / "dtbo.img"
        if with_dtbo:
            _make_minimal_dtbo(dtbo)
        elif dtbo.exists():
            dtbo.unlink()

        if with_avb_footers:
            avb_footer.add_hash_footer(image_path=boot, partition_name="boot", partition_size=part_size)
            avb_footer.add_hash_footer(image_path=vboot, partition_name="vendor_boot", partition_size=part_size)
            if with_dtbo:
                avb_footer.add_hash_footer(image_path=dtbo, partition_name="dtbo", partition_size=part_size)

        images: list[dict[str, object]] = [
            {"partition": "boot", "file": "boot.img", "size": boot.stat().st_size},
            {"partition": "vendor_boot", "file": "vendor_boot.img", "size": vboot.stat().st_size},
        ]
        if with_dtbo:
            images.append({"partition": "dtbo", "file": "dtbo.img", "size": dtbo.stat().st_size})
        manifest: dict[str, object] = {
            "schema_version": 1,
            "device": "pdx223",
            "kernel_release": "7.3.8",
            "boot_header_version": header_version,
            "ramdisk_compression": "lz4",
            "shell_mode": 0,
            "images": images,
        }
        if fastboot_products is not None:
            manifest["fastboot_products"] = fastboot_products
        (bdir / "boot-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def test_resolve_boot_plan_accepts_and_validates_fastboot_products(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72", "XQ-CT54"])
            _plan, meta = flash.resolve_boot_plan(bdir)
            self.assertEqual(meta["device"], "pdx223")
            self.assertEqual(meta["fastboot_products"], ["pdx223", "XQ-CT72", "XQ-CT54"])

            # Reject malformed empty fastboot_products
            self._build_bundle(bdir, fastboot_products=[])
            with self.assertRaises(SystemExit):
                flash.resolve_boot_plan(bdir)

    def test_preflight_allows_matching_product_alias_and_rejects_other_device(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72", "XQ-CT54"])
            plan, meta = flash.resolve_boot_plan(bdir)
            targets = [(f"{p}_a", fp) for p, fp in plan]

            def fake_getvar(product: str, part_hex: str = "0x20000") -> subprocess.CompletedProcess[str]:
                out = "\n".join(
                    [
                        f"(bootloader) product:{product}",
                        "(bootloader) unlocked:yes",
                        "(bootloader) slot-count:2",
                        "(bootloader) current-slot:a",
                        "(bootloader) has-slot:boot:yes",
                        "(bootloader) has-slot:vendor_boot:yes",
                        "(bootloader) has-slot:dtbo:yes",
                        f"(bootloader) partition-size:boot_a:{part_hex}",
                        f"(bootloader) partition-size:vendor_boot_a:{part_hex}",
                        f"(bootloader) partition-size:dtbo_a:{part_hex}",
                    ]
                )
                return subprocess.CompletedProcess(["fastboot"], 0, "", out)

            with mock.patch("flash.subprocess.run", return_value=fake_getvar("XQ-CT72", "0x20000")):
                layout = flash.preflight_fastboot_device(
                    fastboot="fastboot",
                    serial="PDX223TEST01",
                    expected_device=meta["device"],
                    allowed_products=meta["fastboot_products"],
                    slot="a",
                    ram_boot=False,
                    flash_targets=targets,
                    planned_boot_parts={"boot", "vendor_boot", "dtbo"},
                    require_avb_footer=True,
                )
            self.assertEqual(layout["product"], "XQ-CT72")

            # Live partition larger than AVB-footered image must fail closed (footer wouldn't land at partition end)
            with mock.patch("flash.subprocess.run", return_value=fake_getvar("XQ-CT72", "0x6000000")):
                with self.assertRaisesRegex(SystemExit, "AVB hash footer check failed"):
                    flash.preflight_fastboot_device(
                        fastboot="fastboot",
                        serial="PDX223TEST01",
                        expected_device=meta["device"],
                        allowed_products=meta["fastboot_products"],
                        slot="a",
                        ram_boot=False,
                        flash_targets=targets,
                        planned_boot_parts={"boot", "vendor_boot", "dtbo"},
                        require_avb_footer=True,
                    )

            with mock.patch("flash.subprocess.run", return_value=fake_getvar("raven")):
                with self.assertRaises(SystemExit) as ctx:
                    flash.preflight_fastboot_device(
                        fastboot="fastboot",
                        serial="OTHER",
                        expected_device=meta["device"],
                        allowed_products=meta["fastboot_products"],
                        slot="a",
                        ram_boot=False,
                        flash_targets=targets,
                        planned_boot_parts={"boot", "vendor_boot", "dtbo"},
                    )
            self.assertIn("XQ-CT72", str(ctx.exception))

    def test_flash_main_device_override_pins_single_product_and_rejects_foreign_device(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72", "XQ-CT54"])

            # --device XQ-CT72 is accepted (alias of pdx223 bundle) in dry-run
            self.assertEqual(
                flash.main(["--boot-dir", str(bdir), "--device", "XQ-CT72", "--slot", "a", "--dry-run"]),
                0,
            )

            # pdx223 bundle missing required AVB hash footers must fail closed BEFORE any write
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=False)
            with self.assertRaisesRegex(SystemExit, "requires valid AVB v1.0 hash footers"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72", "XQ-CT54"])

            # --device raven conflicts with pdx223 bundle and fails closed
            with self.assertRaises(SystemExit):
                flash.main(["--boot-dir", str(bdir), "--device", "raven", "--slot", "a", "--dry-run"])

            # Untrusted manifest widening fastboot_products beyond trusted pdx223 profile must fail closed
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72", "raven"])
            with self.assertRaisesRegex(SystemExit, "widens trusted profile allowlist"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

            # Explicit JSON null fastboot_products must fail closed
            mpath = bdir / "boot-manifest.json"
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["fastboot_products"] = None
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "invalid fastboot_products"):
                flash.resolve_boot_plan(bdir)

            # Windows drive-qualified filename (e.g. D:boot.img) and symlinked images must fail closed
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"])
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["images"][0]["file"] = "D:boot.img"
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "unsafe image filename"):
                flash.resolve_boot_plan(bdir)

            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"])
            outside = Path(td) / "outside-boot.img"
            (bdir / "boot.img").replace(outside)
            (bdir / "boot.img").symlink_to(outside)
            with self.assertRaisesRegex(SystemExit, "refusing symlinked manifest image"):
                flash.resolve_boot_plan(bdir)

    def test_unknown_bundle_cannot_alias_trusted_profile_or_bypass_xperia_avb(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            # Untrusted bundle naming an unknown device but aliasing XQ-CT72 without AVB footers
            self._build_bundle(bdir, fastboot_products=["evil-unknown", "XQ-CT72"], with_avb_footers=False)
            mpath = bdir / "boot-manifest.json"
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["device"] = "evil-unknown"
            mpath.write_text(json.dumps(mdata), encoding="utf-8")

            with mock.patch("flash.subprocess.run") as mock_run:
                with self.assertRaisesRegex(SystemExit, "belonging to trusted profile 'pdx223'"):
                    flash.main(["--boot-dir", str(bdir), "--slot", "a"])
                mock_run.assert_not_called()

            # Direct preflight_fastboot_device call with untrusted device aliasing XQ-CT72 must fail closed
            plan, meta = flash.resolve_boot_plan(bdir)
            targets = [(f"{p}_a", fp) for p, fp in plan]
            fake_getvar = subprocess.CompletedProcess(
                ["fastboot"],
                0,
                "",
                "\n".join(
                    [
                        "(bootloader) product:XQ-CT72",
                        "(bootloader) unlocked:yes",
                        "(bootloader) slot-count:2",
                        "(bootloader) current-slot:a",
                        "(bootloader) has-slot:boot:yes",
                        "(bootloader) has-slot:vendor_boot:yes",
                        "(bootloader) has-slot:dtbo:yes",
                        "(bootloader) partition-size:boot_a:0x20000",
                        "(bootloader) partition-size:vendor_boot_a:0x20000",
                        "(bootloader) partition-size:dtbo_a:0x20000",
                    ]
                ),
            )
            with mock.patch("flash.subprocess.run", return_value=fake_getvar):
                with self.assertRaisesRegex(SystemExit, "belongs to trusted profile 'pdx223'"):
                    flash.preflight_fastboot_device(
                        fastboot="fastboot",
                        serial="PDX223TEST01",
                        expected_device=meta["device"],
                        allowed_products=meta["fastboot_products"],
                        slot="a",
                        ram_boot=False,
                        flash_targets=targets,
                        planned_boot_parts={"boot", "vendor_boot", "dtbo"},
                        require_avb_footer=False,
                    )

            # Even when caller passes require_avb_footer=False for pdx223 against live XQ-CT72,
            # preflight must still enforce pdx223's trusted AVB hash-footer requirement.
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=False)
            plan_noavb, meta_noavb = flash.resolve_boot_plan(bdir)
            targets_noavb = [(f"{p}_a", fp) for p, fp in plan_noavb]
            with mock.patch("flash.subprocess.run", return_value=fake_getvar):
                with self.assertRaisesRegex(SystemExit, "AVB hash footer check failed"):
                    flash.preflight_fastboot_device(
                        fastboot="fastboot",
                        serial="PDX223TEST01",
                        expected_device=meta_noavb["device"],
                        allowed_products=meta_noavb["fastboot_products"],
                        slot="a",
                        ram_boot=False,
                        flash_targets=targets_noavb,
                        planned_boot_parts={"boot", "vendor_boot", "dtbo"},
                        require_avb_footer=False,
                    )

    def test_trusted_profile_enforces_header_version_and_required_partitions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            # 1. pdx223 bundle with Header v3 (even with valid AVB footers!) MUST fail closed in main() and preflight.
            self._build_bundle(
                bdir,
                fastboot_products=["pdx223", "XQ-CT72"],
                with_avb_footers=True,
                header_version=3,
            )
            with self.assertRaisesRegex(SystemExit, "requires Android boot header_version=4"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

            plan_v3, meta_v3 = flash.resolve_boot_plan(bdir)
            targets_v3 = [(f"{p}_a", fp) for p, fp in plan_v3]
            fake_getvar = subprocess.CompletedProcess(
                ["fastboot"],
                0,
                "",
                "\n".join(
                    [
                        "(bootloader) product:XQ-CT72",
                        "(bootloader) unlocked:yes",
                        "(bootloader) slot-count:2",
                        "(bootloader) current-slot:a",
                        "(bootloader) has-slot:boot:yes",
                        "(bootloader) has-slot:vendor_boot:yes",
                        "(bootloader) has-slot:dtbo:yes",
                        "(bootloader) partition-size:boot_a:0x20000",
                        "(bootloader) partition-size:vendor_boot_a:0x20000",
                        "(bootloader) partition-size:dtbo_a:0x20000",
                    ]
                ),
            )
            with mock.patch("flash.subprocess.run", return_value=fake_getvar):
                with self.assertRaisesRegex(SystemExit, "requires Android boot header_version=4"):
                    flash.preflight_fastboot_device(
                        fastboot="fastboot",
                        serial="PDX223TEST01",
                        expected_device=meta_v3["device"],
                        allowed_products=meta_v3["fastboot_products"],
                        slot="a",
                        ram_boot=False,
                        flash_targets=targets_v3,
                        planned_boot_parts={"boot", "vendor_boot", "dtbo"},
                        require_avb_footer=True,
                    )

            # 2. pdx223 bundle omitting required dtbo.img MUST fail closed unless --keep-stock-partition dtbo is explicit.
            self._build_bundle(
                bdir,
                fastboot_products=["pdx223", "XQ-CT72"],
                with_avb_footers=True,
                with_dtbo=False,
            )
            with self.assertRaisesRegex(SystemExit, "requires boot partition\\(s\\) missing from bundle: dtbo"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])
            self.assertEqual(
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--keep-stock-partition", "dtbo", "--dry-run"]),
                0,
            )

            # 3. pdx223 bundle with empty base DTB (dtb_size=0) in vendor_boot.img MUST fail closed even with valid AVB footers!
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=True)
            vboot_empty_dtb = bdir / "vendor_boot.img"
            _make_minimal_vendor_boot_v4(vboot_empty_dtb, dtb=b"")
            avb_footer.add_hash_footer(image_path=vboot_empty_dtb, partition_name="vendor_boot", partition_size=131072)
            mpath = bdir / "boot-manifest.json"
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["images"][1]["size"] = vboot_empty_dtb.stat().st_size
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "missing a valid base FDT DTB"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

            # 4. pdx223 bundle with 0-entry dtbo.img MUST fail closed even with valid AVB footers!
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=True)
            dtbo_empty = bdir / "dtbo.img"
            _make_minimal_dtbo(dtbo_empty, entry_count=0)
            avb_footer.add_hash_footer(image_path=dtbo_empty, partition_name="dtbo", partition_size=131072)
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["images"][2]["size"] = dtbo_empty.stat().st_size
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "0 DTBO overlay entries"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

            # 5. pdx223 bundle with non-FDT garbage payload in dtbo.img MUST fail closed!
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=True)
            dtbo_bad = bdir / "dtbo.img"
            _make_minimal_dtbo(dtbo_bad, entry_count=1, payload=b"NOT_A_VALID_FDT!" * 4)
            avb_footer.add_hash_footer(image_path=dtbo_bad, partition_name="dtbo", partition_size=131072)
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["images"][2]["size"] = dtbo_bad.stat().st_size
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "invalid FDT overlay entry"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

            # 6. Malformed FDT with valid header magic but overlapping mem_rsvmap/struct and no root node MUST fail closed!
            malformed_fdt = struct.pack(">10I", 0xD00DFEED, 64, 40, 56, 40, 17, 16, 0, 0, 16) + b"\x00" * 24
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=True)
            _make_minimal_vendor_boot_v4(bdir / "vendor_boot.img", dtb=malformed_fdt)
            avb_footer.add_hash_footer(image_path=bdir / "vendor_boot.img", partition_name="vendor_boot", partition_size=131072)
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["images"][1]["size"] = (bdir / "vendor_boot.img").stat().st_size
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "missing a valid base FDT DTB"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=True)
            _make_minimal_dtbo(bdir / "dtbo.img", entry_count=1, payload=malformed_fdt)
            avb_footer.add_hash_footer(image_path=bdir / "dtbo.img", partition_name="dtbo", partition_size=131072)
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["images"][2]["size"] = (bdir / "dtbo.img").stat().st_size
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "invalid FDT overlay entry"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

            # 7. FDT placing a parent property AFTER a child node violates Devicetree spec and MUST fail closed!
            prop_after_child_struct = struct.pack(">10I", 1, 0, 1, 0x63000000, 2, 3, 0, 0, 2, 9)
            prop_after_child_strings = b"p\x00"
            off_struct = 56
            off_strings = off_struct + len(prop_after_child_struct)
            tot_pac = off_strings + len(prop_after_child_strings)
            prop_after_child_fdt = (
                struct.pack(
                    ">10I",
                    0xD00DFEED,
                    tot_pac,
                    off_struct,
                    off_strings,
                    40,
                    17,
                    16,
                    0,
                    len(prop_after_child_strings),
                    len(prop_after_child_struct),
                )
                + (b"\x00" * 16)
                + prop_after_child_struct
                + prop_after_child_strings
            )
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=True)
            _make_minimal_vendor_boot_v4(bdir / "vendor_boot.img", dtb=prop_after_child_fdt)
            avb_footer.add_hash_footer(image_path=bdir / "vendor_boot.img", partition_name="vendor_boot", partition_size=131072)
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["images"][1]["size"] = (bdir / "vendor_boot.img").stat().st_size
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "missing a valid base FDT DTB"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

    def test_avb_validation_rejects_sections_outside_original_image_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            self._build_bundle(bdir, fastboot_products=["pdx223", "XQ-CT72"], with_avb_footers=True)

            # Forge a boot.img whose AVB digest covers only the first 4096-byte header page while
            # declaring kernel_size=4096 + ramdisk_size=4096 outside original_image_size.
            hdr_only = bytearray(4096)
            hdr_only[0:8] = b"ANDROID!"
            struct.pack_into("<IIIII", hdr_only, 8, 4096, 4096, 0, 1584, 0)
            struct.pack_into("<I", hdr_only, 40, 4)
            forged_boot = bdir / "boot.img"
            forged_boot.write_bytes(bytes(hdr_only))
            avb_footer.add_hash_footer(
                image_path=forged_boot,
                partition_name="boot",
                partition_size=131072,
                salt=b"\x33" * 32,
            )
            # Confirm raw AVB footer alone passes, while bounded Android image parsing catches the truncation!
            avb_info = avb_footer.verify_hash_footer(
                image_path=forged_boot,
                expected_partition="boot",
                expected_partition_size=131072,
            )
            self.assertEqual(avb_info["original_image_size"], 4096)

            mpath = bdir / "boot-manifest.json"
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["images"][0]["size"] = forged_boot.stat().st_size
            mpath.write_text(json.dumps(mdata), encoding="utf-8")

            with self.assertRaisesRegex(SystemExit, "truncated ANDROID! v4 image"):
                flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

            plan, meta = flash.resolve_boot_plan(bdir)
            targets = [(f"{p}_a", fp) for p, fp in plan]
            fake_getvar = subprocess.CompletedProcess(
                ["fastboot"],
                0,
                "",
                "\n".join(
                    [
                        "(bootloader) product:XQ-CT72",
                        "(bootloader) unlocked:yes",
                        "(bootloader) slot-count:2",
                        "(bootloader) current-slot:a",
                        "(bootloader) has-slot:boot:yes",
                        "(bootloader) has-slot:vendor_boot:yes",
                        "(bootloader) has-slot:dtbo:yes",
                        "(bootloader) partition-size:boot_a:0x20000",
                        "(bootloader) partition-size:vendor_boot_a:0x20000",
                        "(bootloader) partition-size:dtbo_a:0x20000",
                    ]
                ),
            )
            with mock.patch("flash.subprocess.run", return_value=fake_getvar):
                with self.assertRaisesRegex(SystemExit, "truncated ANDROID! v4 image"):
                    flash.preflight_fastboot_device(
                        fastboot="fastboot",
                        serial="PDX223TEST01",
                        expected_device=meta["device"],
                        allowed_products=meta["fastboot_products"],
                        slot="a",
                        ram_boot=False,
                        flash_targets=targets,
                        planned_boot_parts={"boot", "vendor_boot", "dtbo"},
                        require_avb_footer=True,
                    )

    def test_concatenated_fdt_validation_avoids_quadratic_copy(self) -> None:
        import io
        import time

        sys.path.insert(0, str(REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "lib"))
        import headless_bootimg

        # 5.76 MB multi-DTB section (80,000 real 72-byte FDT blobs + trailing zero padding)
        count = 80_000
        blob = DTC_MINIMAL_FDT * count + b"\x00" * 4096
        self.assertGreater(len(blob), 5_700_000)

        for label, mod in (("headless_bootimg", headless_bootimg), ("triage", triage)):
            t0 = time.monotonic()
            ok = mod._is_valid_fdt_blob(io.BytesIO(blob), 0, len(blob), len(blob), allow_concatenated=True)
            elapsed = time.monotonic() - t0
            self.assertTrue(ok, msg=f"{label} rejected valid concatenated multi-DTB blob")
            self.assertLess(elapsed, 3.0, msg=f"{label} multi-DTB validation too slow ({elapsed:.2f}s)")

            # Non-zero byte hidden inside trailing zero padding must still fail closed.
            bad_tail = bytearray(DTC_MINIMAL_FDT * 4 + b"\x00" * 64)
            bad_tail[-1] = 0x5A
            self.assertFalse(
                mod._is_valid_fdt_blob(
                    io.BytesIO(bytes(bad_tail)),
                    0,
                    len(bad_tail),
                    len(bad_tail),
                    allow_concatenated=True,
                ),
                msg=f"{label} accepted non-zero trailing garbage after concatenated DTBs",
            )

    def test_fdt_property_name_validation_is_constant_time_per_property(self) -> None:
        import io
        import time

        sys.path.insert(0, str(REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "lib"))
        import headless_bootimg

        def _build_fdt(struct_words: list[int], strings_bytes: bytes) -> bytes:
            off_rsv = 40
            off_struct = 56
            sz_struct = len(struct_words) * 4
            off_strings = off_struct + sz_struct
            sz_strings = len(strings_bytes)
            total = off_strings + sz_strings
            hdr = struct.pack(
                ">10I",
                0xD00DFEED,
                total,
                off_struct,
                off_strings,
                off_rsv,
                17,
                16,
                0,
                sz_strings,
                sz_struct,
            )
            rsv = b"\x00" * 16
            body = struct.pack(f">{len(struct_words)}I", *struct_words)
            return hdr + rsv + body + strings_bytes

        # 560 KB fixture: 4,000 properties all referencing one 512 KB NUL-terminated name.
        prop_count = 4000
        long_name = b"a" * 512_000 + b"\x00"
        words = [1, 0] + [3, 0, 0] * prop_count + [2, 9]
        heavy_fdt = _build_fdt(words, long_name)
        self.assertGreater(len(heavy_fdt), 550_000)

        # Negative fixtures: empty name at NUL and unterminated name past last NUL.
        empty_name_fdt = _build_fdt([1, 0, 3, 0, 0, 2, 9], b"\x00a\x00")
        unterm_name_fdt = _build_fdt([1, 0, 3, 0, 2, 2, 9], b"a\x00unterm")

        for label, mod in (("headless_bootimg", headless_bootimg), ("triage", triage)):
            t0 = time.monotonic()
            ok = mod._is_valid_fdt_blob(io.BytesIO(heavy_fdt), 0, len(heavy_fdt), len(heavy_fdt))
            elapsed = time.monotonic() - t0
            self.assertTrue(ok, msg=f"{label} rejected valid shared-long-name FDT")
            self.assertLess(elapsed, 1.0, msg=f"{label} shared-long-name FDT too slow ({elapsed:.2f}s)")
            self.assertFalse(
                mod._is_valid_fdt_blob(io.BytesIO(empty_name_fdt), 0, len(empty_name_fdt), len(empty_name_fdt)),
                msg=f"{label} accepted empty property name",
            )
            self.assertFalse(
                mod._is_valid_fdt_blob(io.BytesIO(unterm_name_fdt), 0, len(unterm_name_fdt), len(unterm_name_fdt)),
                msg=f"{label} accepted unterminated property name",
            )

    def test_pdx223_required_dtb_symbols_and_overlay_merge_enforced_in_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            part_sz = 131072
            for case_name, vb_dtb, dtbo_ovl, err_pat in (
                ("missing-firmware-symbol", DTC_PDX223_NO_FIRMWARE_FDT, DTC_PDX223_OVERLAY_FDT, "missing required /__symbols__/firmware"),
                ("unmergeable-overlay-fixup", DTC_PDX223_BASE_FDT, DTC_PDX223_BAD_OVERLAY_FDT, "unresolved /__fixups__ symbol 'missing_node'"),
                ("base-tlmm-missing-phandle", DTC_PDX223_TLMM_NO_PHANDLE_FDT, DTC_PDX223_OVERLAY_FDT, "has no phandle"),
                ("dangling-overlay-symbol", DTC_PDX223_BASE_FDT, DTC_PDX223_BAD_OVL_SYM_FDT, "points to missing fragment '/fragment@999'"),
                ("base-tlmm-phandle-zero-over-linux-phandle", DTC_PDX223_TLMM_PHANDLE_ZERO_FDT, DTC_PDX223_OVERLAY_FDT, "has no phandle"),
                ("overlay-overwrites-target-phandle-with-sym", DTC_PDX223_BASE_FDT, DTC_PDX223_OVL_OVERWRITE_PHANDLE_SYM_FDT, "does not resolve in base DTB"),
                ("overlay-symbols-named-phandle", DTC_PDX223_BASE_FDT, DTC_PDX223_OVL_SYM_NAMED_PHANDLE_FDT, "invalid phandle length"),
                ("overlay-fixup-corrupts-symbols", DTC_PDX223_BASE_FDT, DTC_PDX223_OVL_FIXUP_CORRUPTS_SYM_FDT, "malformed /__symbols__ entry"),
            ):
                bdir = Path(td) / case_name
                bdir.mkdir()
                boot = bdir / "boot.img"
                vboot = bdir / "vendor_boot.img"
                dtbo = bdir / "dtbo.img"
                _make_minimal_boot_v4(boot)
                _make_minimal_vendor_boot_v4(vboot, dtb=vb_dtb)
                _make_minimal_dtbo(dtbo, entry_count=1, payload=dtbo_ovl)
                avb_footer.add_hash_footer(image_path=boot, partition_name="boot", partition_size=part_sz)
                avb_footer.add_hash_footer(image_path=vboot, partition_name="vendor_boot", partition_size=part_sz)
                avb_footer.add_hash_footer(image_path=dtbo, partition_name="dtbo", partition_size=part_sz)
                manifest = {
                    "schema_version": 1,
                    "device": "pdx223",
                    "fastboot_products": ["pdx223", "XQ-CT72"],
                    "boot_header_version": 4,
                    "avb_hash_footer": True,
                    "images": [
                        {"partition": "boot", "file": "boot.img", "size": boot.stat().st_size},
                        {"partition": "vendor_boot", "file": "vendor_boot.img", "size": vboot.stat().st_size},
                        {"partition": "dtbo", "file": "dtbo.img", "size": dtbo.stat().st_size},
                    ],
                }
                (bdir / "boot-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

                # CLI dry-run MUST reject before flashing
                with self.assertRaisesRegex(SystemExit, err_pat):
                    flash.main(["--boot-dir", str(bdir), "--slot", "a", "--dry-run"])

                # Live fastboot preflight MUST also reject before any fastboot write
                plan, meta = flash.resolve_boot_plan(bdir)
                targets = [(f"{p}_a", fp) for p, fp in plan]
                fake_getvar = subprocess.CompletedProcess(
                    ["fastboot"],
                    0,
                    "",
                    "\n".join(
                        [
                            "(bootloader) product:XQ-CT72",
                            "(bootloader) unlocked:yes",
                            "(bootloader) slot-count:2",
                            "(bootloader) current-slot:a",
                            "(bootloader) has-slot:boot:yes",
                            "(bootloader) has-slot:vendor_boot:yes",
                            "(bootloader) has-slot:dtbo:yes",
                            f"(bootloader) partition-size:boot_a:{hex(part_sz)}",
                            f"(bootloader) partition-size:vendor_boot_a:{hex(part_sz)}",
                            f"(bootloader) partition-size:dtbo_a:{hex(part_sz)}",
                        ]
                    ),
                )
                with mock.patch("flash.subprocess.run", return_value=fake_getvar):
                    with self.assertRaisesRegex(SystemExit, err_pat):
                        flash.preflight_fastboot_device(
                            fastboot="fastboot",
                            serial="PDX223TEST01",
                            expected_device=meta["device"],
                            allowed_products=meta["fastboot_products"],
                            slot="a",
                            ram_boot=False,
                            flash_targets=targets,
                            planned_boot_parts={"boot", "vendor_boot", "dtbo"},
                            require_avb_footer=True,
                        )

    def test_fdt_tree_first_occurrence_and_nop_before_root_match_libfdt(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "lib"))
        import headless_bootimg

        def _raw_fdt(struct_bytes: bytes, strings_bytes: bytes) -> bytes:
            rsv = struct.pack(">QQ", 0, 0)
            off_struct = 56
            off_strings = off_struct + len(struct_bytes)
            total = off_strings + len(strings_bytes)
            return (
                struct.pack(
                    ">10I",
                    0xD00DFEED,
                    total,
                    off_struct,
                    off_strings,
                    40,
                    17,
                    16,
                    0,
                    len(strings_bytes),
                    len(struct_bytes),
                )
                + rsv
                + struct_bytes
                + strings_bytes
            )

        def _begin(name: bytes) -> bytes:
            raw = name + b"\x00"
            raw += b"\x00" * ((4 - len(raw) % 4) % 4)
            return struct.pack(">I", 1) + raw

        def _prop(nameoff: int, val: bytes) -> bytes:
            return struct.pack(">III", 3, len(val), nameoff) + val + (b"\x00" * ((4 - len(val) % 4) % 4))

        end_node = struct.pack(">I", 2)
        fdt_nop = struct.pack(">I", 4)
        fdt_end = struct.pack(">I", 9)

        # 1. FDT_NOP before root FDT_BEGIN_NODE MUST fail closed in both Python parsers.
        nop_before_root = _raw_fdt(fdt_nop + _begin(b"") + end_node + fdt_end, b"")
        for mod in (headless_bootimg, triage):
            self.assertIsNone(mod._validate_fdt_blob_bytes(nop_before_root, 0, len(nop_before_root)))

        # 2. Duplicate target property (first bad <999>, second good <3>) MUST fail closed (first-occurrence wins).
        strings = b"target\x00target-path\x00status\x00"
        dup_target_ovl = _raw_fdt(
            _begin(b"")
            + _begin(b"fragment@0")
            + _prop(0, struct.pack(">I", 999))
            + _prop(0, struct.pack(">I", 3))
            + _begin(b"__overlay__")
            + _prop(19, b"okay\x00")
            + end_node
            + end_node
            + end_node
            + fdt_end,
            strings,
        )
        # 3. Duplicate fragment@0 sibling (first valid, second missing target) MUST fail closed.
        dup_frag_ovl = _raw_fdt(
            _begin(b"")
            + _begin(b"fragment@0")
            + _prop(7, b"/soc@0\x00")
            + _begin(b"__overlay__")
            + end_node
            + end_node
            + _begin(b"fragment@0")
            + _begin(b"__overlay__")
            + end_node
            + end_node
            + end_node
            + fdt_end,
            strings,
        )
        # 4. Node name containing '/' ("soc@0/tlmm") MUST NOT match path "/soc@0/tlmm".
        slash_base = _raw_fdt(_begin(b"") + _begin(b"soc@0/tlmm") + end_node + end_node + fdt_end, b"a\x00")
        slash_ovl = _raw_fdt(
            _begin(b"")
            + _begin(b"fragment@0")
            + _prop(7, b"/soc@0/tlmm\x00")
            + _begin(b"__overlay__")
            + end_node
            + end_node
            + end_node
            + fdt_end,
            strings,
        )

        for mod in (headless_bootimg, triage):
            base_idx = mod._index_fdt_blob(DTC_PDX223_BASE_FDT, 0, len(DTC_PDX223_BASE_FDT), index_all_props=False)
            ovl_dup_prop = mod._index_fdt_blob(dup_target_ovl, 0, len(dup_target_ovl), index_all_props=True)
            with self.assertRaisesRegex(ValueError, "does not resolve in base DTB"):
                mod._verify_overlay_merges_into_base(base_idx, ovl_dup_prop, overlay_label="dup-prop")

            ovl_dup_frag = mod._index_fdt_blob(dup_frag_ovl, 0, len(dup_frag_ovl), index_all_props=True)
            with self.assertRaisesRegex(ValueError, "missing both 'target' and 'target-path'"):
                mod._verify_overlay_merges_into_base(base_idx, ovl_dup_frag, overlay_label="dup-frag")

            slash_base_idx = mod._index_fdt_blob(slash_base, 0, len(slash_base), index_all_props=False)
            slash_ovl_idx = mod._index_fdt_blob(slash_ovl, 0, len(slash_ovl), index_all_props=True)
            with self.assertRaisesRegex(ValueError, "not found in base DTB"):
                mod._verify_overlay_merges_into_base(slash_base_idx, slash_ovl_idx, overlay_label="slash-node")

            # 5. libfdt fdt_add_subnode prepends new children: inserting device@1 makes /device resolve to device@1.
            prepend_base = mod._index_fdt_blob(
                DTC_PDX223_PREPEND_BASE_FDT, 0, len(DTC_PDX223_PREPEND_BASE_FDT), index_all_props=False
            )
            prepend_ok = mod._index_fdt_blob(
                DTC_PDX223_PREPEND_OK_OVL_FDT, 0, len(DTC_PDX223_PREPEND_OK_OVL_FDT), index_all_props=True
            )
            mod._verify_overlay_merges_into_base(prepend_base, prepend_ok, overlay_label="prepend-ok")

            prepend_shadow = mod._index_fdt_blob(
                DTC_PDX223_PREPEND_SHADOW_OVL_FDT, 0, len(DTC_PDX223_PREPEND_SHADOW_OVL_FDT), index_all_props=True
            )
            with self.assertRaisesRegex(ValueError, "not found in base DTB"):
                mod._verify_overlay_merges_into_base(prepend_base, prepend_shadow, overlay_label="prepend-shadow")


class TestHwStatusEnodataResilience(unittest.TestCase):
    def test_read_text_handles_sysfs_enodata_and_type_error(self) -> None:
        import importlib.machinery
        import importlib.util

        hw_path = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "hw-status"
        loader = importlib.machinery.SourceFileLoader("headless_hw_status_enodata", str(hw_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        with mock.patch.object(Path, "read_bytes", side_effect=TypeError("can't concat NoneType to bytes")):
            self.assertIsNone(mod._read_text(Path("/sys/class/power_supply/qcom-battmgr-bat/capacity")))
        with mock.patch.object(Path, "read_bytes", side_effect=OSError(61, "No data available")):
            self.assertIsNone(mod._read_text(Path("/sys/class/power_supply/qcom-battmgr-bat/capacity")))


class TestFlashUserdataPreflight(unittest.TestCase):
    def test_validate_userdata_rejects_compressed_empty_truncated_and_non_ext4(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zst = root / "rootfs-flame.simg.zst"
            zst.write_bytes(b"\x28\xb5\x2f\xfd" + b"\x00" * 64)
            with self.assertRaises(SystemExit) as ctx:
                flash.validate_userdata_image(zst)
            self.assertIn("Zstandard", str(ctx.exception))

            empty = root / "empty.ext4"
            empty.write_bytes(b"")
            with self.assertRaises(SystemExit):
                flash.validate_userdata_image(empty)

            not_ext4 = root / "garbage.img"
            not_ext4.write_bytes(b"\x00" * 4096)
            with self.assertRaises(SystemExit) as ctx:
                flash.validate_userdata_image(not_ext4)
            self.assertIn("ext4", str(ctx.exception).lower())

            # 4 KiB synthetic image with 0xEF53 magic claiming a 4 GiB filesystem MUST be rejected
            fake_4g = bytearray(4096)
            struct.pack_into("<I", fake_4g, 1024 + 0x04, 1024 * 1024)  # 1M * 4KiB = 4 GiB
            struct.pack_into("<I", fake_4g, 1024 + 0x18, 2)  # 4 KiB blocks
            struct.pack_into("<I", fake_4g, 1024 + 0x20, 32768)
            struct.pack_into("<I", fake_4g, 1024 + 0x28, 8192)
            struct.pack_into("<H", fake_4g, 1024 + 0x38, flash.EXT4_SUPER_MAGIC)
            fake_4g_path = root / "fake-4g.ext4"
            fake_4g_path.write_bytes(bytes(fake_4g))
            with self.assertRaises(SystemExit) as ctx:
                flash.validate_userdata_image(fake_4g_path)
            self.assertIn("truncated or inconsistent", str(ctx.exception).lower())

            # Truncated Android sparse image (claims 1 raw block, omits payload)
            trunc_simg = root / "trunc.simg"
            hdr = struct.pack("<IHHHHIIII", flash.SPARSE_HEADER_MAGIC, 1, 0, 28, 12, 4096, 1, 1, 0)
            chdr = struct.pack("<HHII", flash.SPARSE_CHUNK_RAW, 0, 1, 12 + 4096)
            trunc_simg.write_bytes(hdr + chdr + b"\x00" * 16)
            with self.assertRaises(SystemExit) as ctx:
                flash.validate_userdata_image(trunc_simg)
            self.assertIn("truncated", str(ctx.exception).lower())

            # Valid real ext4 image with /etc/headless-phone/device = flame
            tree = root / "tree"
            (tree / "etc" / "headless-phone").mkdir(parents=True)
            (tree / "etc" / "headless-phone" / "device").write_text("flame\n", encoding="utf-8")
            ext4_img = root / "rootfs-flame.ext4"
            ext4_img.write_bytes(b"\x00" * (4 * 1024 * 1024))
            mkfs = subprocess.run(
                ["mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(tree), str(ext4_img)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mkfs.returncode, 0, mkfs.stderr)
            info = flash.validate_userdata_image(ext4_img, require_raw_ext4=True)
            self.assertEqual(info["format"], "ext4")
            self.assertEqual(info["device_marker"], "flame")
            # Missing /etc/headless-phone/factory-user matches published <= v0.6.0 legacy pixel images
            self.assertEqual(info["factory_user"], "pixel")

            # Valid single-chunk sparse wrapping the same ext4 payload
            raw_bytes = ext4_img.read_bytes()
            nblks = len(raw_bytes) // 4096
            simg = root / "rootfs-flame.simg"
            s_hdr = struct.pack("<IHHHHIIII", flash.SPARSE_HEADER_MAGIC, 1, 0, 28, 12, 4096, nblks, 1, 0)
            s_chdr = struct.pack("<HHII", flash.SPARSE_CHUNK_RAW, 0, nblks, 12 + len(raw_bytes))
            simg.write_bytes(s_hdr + s_chdr + raw_bytes)
            sinfo = flash.validate_userdata_image(simg)
            self.assertEqual(sinfo["format"], "sparse")
            self.assertEqual(sinfo["payload_size"], len(raw_bytes))
            self.assertEqual(sinfo["device_marker"], "flame")
            self.assertEqual(sinfo["factory_user"], "pixel")
            with self.assertRaises(SystemExit):
                flash.validate_userdata_image(simg, require_raw_ext4=True)

            # Explicit /etc/headless-phone/factory-user = admin is read cleanly (v0.7.0+ layout)
            (tree / "etc" / "headless-phone" / "factory-user").write_text("admin\n", encoding="utf-8")
            admin_ext4 = root / "rootfs-flame-admin.ext4"
            admin_ext4.write_bytes(b"\x00" * (4 * 1024 * 1024))
            mkfs_admin = subprocess.run(
                ["mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(tree), str(admin_ext4)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mkfs_admin.returncode, 0, mkfs_admin.stderr)
            self.assertEqual(flash.validate_userdata_image(admin_ext4)["factory_user"], "admin")

            # Oversized (>64 B), invalid-value ("Bad User" / "root"), and non-regular (symlink)
            # /etc/headless-phone/factory-user markers must fail closed on BOTH raw ext4 and sparse .simg
            # rather than silently falling back to legacy "pixel".
            def _make_ext4_and_sparse(tag: str) -> tuple[Path, Path]:
                raw_p = root / f"bad-{tag}.ext4"
                raw_p.write_bytes(b"\x00" * (4 * 1024 * 1024))
                r = subprocess.run(
                    ["mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(tree), str(raw_p)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                rb = raw_p.read_bytes()
                nb = len(rb) // 4096
                sp_p = root / f"bad-{tag}.simg"
                sh = struct.pack("<IHHHHIIII", flash.SPARSE_HEADER_MAGIC, 1, 0, 28, 12, 4096, nb, 1, 0)
                sc = struct.pack("<HHII", flash.SPARSE_CHUNK_RAW, 0, nb, 12 + len(rb))
                sp_p.write_bytes(sh + sc + rb)
                return raw_p, sp_p

            marker_path = tree / "etc" / "headless-phone" / "factory-user"
            for tag, content, err_re in (
                ("oversized", "a" * 65, r"factory-user.*oversized"),
                ("badname", "Bad User\n", r"invalid /etc/headless-phone/factory-user"),
                ("root", "root\n", r"invalid /etc/headless-phone/factory-user"),
            ):
                if marker_path.is_symlink() or marker_path.exists():
                    marker_path.unlink()
                marker_path.write_text(content, encoding="utf-8")
                raw_p, sp_p = _make_ext4_and_sparse(tag)
                for candidate in (raw_p, sp_p):
                    with self.assertRaisesRegex(
                        SystemExit, err_re, msg=f"{tag} should fail closed on {candidate.name}"
                    ):
                        flash.validate_userdata_image(candidate)

            marker_path.unlink()
            marker_path.symlink_to("/etc/passwd")
            raw_sym, sp_sym = _make_ext4_and_sparse("symlink")
            for candidate in (raw_sym, sp_sym):
                with self.assertRaisesRegex(
                    SystemExit, r"factory-user.*invalid", msg=f"symlink marker should fail closed on {candidate.name}"
                ):
                    flash.validate_userdata_image(candidate)

            # Corrupt directory record (rec_len = 0) right AFTER a readable `device` entry must return
            # "unreadable" rather than falsely treating `factory-user` as absent ("pixel").
            # Append `factory-user` via debugfs onto a copy of the device-only image so `device`
            # deterministically precedes `factory-user` on every host filesystem.
            corrupt_raw_path = root / "corrupt-dir.ext4"
            corrupt_raw_path.write_bytes(ext4_img.read_bytes())
            tmp_fuser = root / "fuser.txt"
            tmp_fuser.write_text("admin\n", encoding="utf-8")
            dbg = subprocess.run(
                ["debugfs", "-w", "-R", f"write {tmp_fuser} /etc/headless-phone/factory-user", str(corrupt_raw_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dbg.returncode, 0, dbg.stderr)
            corrupt_dir_raw = bytearray(corrupt_raw_path.read_bytes())
            fuser_name_pos = corrupt_dir_raw.index(b"factory-user")
            self.assertEqual(corrupt_dir_raw[fuser_name_pos - 2], len(b"factory-user"))
            struct.pack_into("<H", corrupt_dir_raw, fuser_name_pos - 4, 0)
            corrupt_raw_path.write_bytes(bytes(corrupt_dir_raw))
            corrupt_simg_path = root / "corrupt-dir.simg"
            c_nb = len(corrupt_dir_raw) // 4096
            corrupt_simg_path.write_bytes(
                struct.pack("<IHHHHIIII", flash.SPARSE_HEADER_MAGIC, 1, 0, 28, 12, 4096, c_nb, 1, 0)
                + struct.pack("<HHII", flash.SPARSE_CHUNK_RAW, 0, c_nb, 12 + len(corrupt_dir_raw))
                + bytes(corrupt_dir_raw)
            )
            # Confirm `device` entry is still readable while `factory-user` fails closed as unreadable
            self.assertEqual(
                flash._read_ext4_small_file_from_reader(
                    lambda off, n: bytes(corrupt_dir_raw[off : off + n]),
                    len(corrupt_dir_raw),
                    "/etc/headless-phone/device",
                ),
                b"flame\n",
            )
            for candidate in (corrupt_raw_path, corrupt_simg_path):
                with self.assertRaisesRegex(SystemExit, r"factory-user.*unreadable"):
                    flash.validate_userdata_image(candidate)


if __name__ == "__main__":
    unittest.main()
