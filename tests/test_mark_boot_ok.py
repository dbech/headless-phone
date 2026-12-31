#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/mark-boot-ok."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
import zlib
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._helpers import (  # noqa: E402
    assemble_gpt_disk,
    load_script_module,
    make_devinfo_bytes,
)

SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "mark-boot-ok"
hmb = load_script_module(SCRIPT_PATH, "headless_mark_boot_ok") if os.name == "posix" else None


def make_fake_abl_elf(payload: bytes, *, elf64: bool = False, pad_to: int = 16384) -> tuple[bytes, str]:
    """Build a minimal signed-style little-endian ELF32/ELF64 image and return (padded_part, exact_elf_sha256)."""
    if not elf64:
        phoff, phentsize, phnum, seg1_off = 52, 32, 2, 0x1000
        elf_end = seg1_off + len(payload)
        raw = bytearray(elf_end)
        raw[0:4] = b"\x7fELF"
        raw[4], raw[5], raw[6] = 1, 1, 1
        struct.pack_into("<I", raw, 28, phoff)
        struct.pack_into("<HH", raw, 42, phentsize, phnum)
        struct.pack_into("<IIIII", raw, phoff, 0, 0, 0, 0, phoff + phentsize * phnum)
        struct.pack_into("<IIIII", raw, phoff + phentsize, 1, seg1_off, 0, 0, len(payload))
        raw[seg1_off:elf_end] = payload
    else:
        phoff, phentsize, phnum, seg1_off = 64, 56, 2, 0x1000
        elf_end = seg1_off + len(payload)
        raw = bytearray(elf_end)
        raw[0:4] = b"\x7fELF"
        raw[4], raw[5], raw[6] = 2, 1, 1
        struct.pack_into("<Q", raw, 32, phoff)
        struct.pack_into("<HH", raw, 54, phentsize, phnum)
        struct.pack_into("<IIQQQQ", raw, phoff, 0, 0, 0, 0, 0, phoff + phentsize * phnum)
        struct.pack_into("<IIQQQQ", raw, phoff + phentsize, 1, 5, seg1_off, 0, 0, len(payload))
        raw[seg1_off:elf_end] = payload
    exact_sha = hashlib.sha256(bytes(raw)).hexdigest()
    padded = bytes(raw) + (b"\x00" * max(0, pad_to - len(raw)))
    return padded, exact_sha


def make_fake_xbl_mbn_v7(
    version_bytes: bytes,
    *,
    corrupt_segment: bool = False,
    signature_flip: bool = False,
    append_corrupt_chained_elf: bool = False,
    slack_only: bool = False,
    pad_to: int = 32768,
) -> tuple[bytes, str]:
    """Build a realistic Qualcomm ELF64 + MBN v7 SHA-384 hash-table XBL image."""
    phoff, phentsize, phnum = 64, 56, 3
    seg1_off, seg2_off = 0x1000, 0x2000
    seg1_payload = bytearray(0x1000)
    if not slack_only:
        seg1_payload[0x100 : 0x100 + len(version_bytes)] = version_bytes

    htbl_off = 512
    htbl_sz = phnum * 48
    sig_cert_sz = 256
    hseg_sz = htbl_off + htbl_sz + sig_cert_sz
    elf_end = seg2_off + hseg_sz
    raw = bytearray(elf_end)
    raw[0:4] = b"\x7fELF"
    raw[4], raw[5], raw[6] = 2, 1, 1
    struct.pack_into("<Q", raw, 32, phoff)
    struct.pack_into("<HH", raw, 54, phentsize, phnum)
    ph0_sz = phoff + phentsize * phnum
    struct.pack_into("<IIQQQQQQ", raw, phoff + 0 * phentsize, 0, 0x07000000, 0, 0, 0, ph0_sz, ph0_sz, 0)
    struct.pack_into(
        "<IIQQQQQQ", raw, phoff + 1 * phentsize, 1, 5, seg1_off, 0, 0, len(seg1_payload), len(seg1_payload), 0x1000
    )
    struct.pack_into("<IIQQQQQQ", raw, phoff + 2 * phentsize, 0, 0x02000000, seg2_off, 0, 0, hseg_sz, hseg_sz, 0x1000)
    raw[seg1_off : seg1_off + len(seg1_payload)] = seg1_payload

    hseg = bytearray(hseg_sz)
    struct.pack_into("<10I", hseg, 0, 0, 7, 24, 224, 224, htbl_sz, 0, 0, 128, 128)
    hseg[htbl_off + 0 * 48 : htbl_off + 1 * 48] = hashlib.sha384(bytes(raw[0:ph0_sz])).digest()
    hseg[htbl_off + 1 * 48 : htbl_off + 2 * 48] = hashlib.sha384(bytes(seg1_payload)).digest()
    hseg[htbl_off + htbl_sz : hseg_sz] = b"\xaa" * sig_cert_sz
    if signature_flip:
        hseg[htbl_off + htbl_sz + 17] ^= 0x01
    raw[seg2_off : seg2_off + hseg_sz] = hseg

    if corrupt_segment:
        raw[seg1_off + 4] ^= 0xFF

    exact_sha = hashlib.sha256(bytes(raw)).hexdigest()
    tail = bytearray(max(0, pad_to - len(raw)))
    if append_corrupt_chained_elf and len(tail) >= 128:
        tail[0:4] = b"\x00ELF"
        tail[4:8] = b"\x02\x01\x01\x00"
    elif slack_only and len(tail) >= len(version_bytes) + 16:
        tail[8 : 8 + len(version_bytes)] = version_bytes
    return bytes(raw) + bytes(tail), exact_sha


def make_fake_xbl_gpt_disk(
    *,
    sector_size: int = 4096,
    total_sectors: int = 64,
    slot_idx: int = 0,
    xbl_bytes: bytes = b"",
    xbl_guid: bytes | None = None,
    extra_xbl_entry: bool = False,
) -> bytes:
    """Build a valid Primary + Backup Boot LUN GPT disk image containing `xbl_a` or `xbl_b`."""
    assert hmb is not None
    bc_mod = hmb._bc
    num_entries, entry_size = 4, 128
    arr_sectors = (num_entries * entry_size + sector_size - 1) // sector_size
    first_usable = 2 + arr_sectors
    xbl_name = f"xbl_{'a' if slot_idx == 0 else 'b'}"
    eff_guid = xbl_guid if xbl_guid is not None else bc_mod.GPT_QCOM_XBL_TYPE_GUID
    xbl_start, xbl_end = first_usable, first_usable + 15

    entries = bytearray(num_entries * entry_size)
    rows = [(eff_guid, 100, xbl_start, xbl_end, xbl_name)]
    if extra_xbl_entry:
        rows.append((bc_mod.GPT_QCOM_XBL_TYPE_GUID, 101, first_usable + 16, first_usable + 19, "xbl_rogue"))
    for idx, (tg, seed, fl, ll, nm) in enumerate(rows):
        ent = bytearray(entry_size)
        ent[0:16] = tg
        ent[16:32] = uuid.UUID(int=seed).bytes_le
        struct.pack_into("<QQ", ent, 32, fl, ll)
        enc = nm.encode("utf-16-le")
        ent[56 : 56 + len(enc)] = enc
        entries[idx * entry_size : (idx + 1) * entry_size] = ent

    disk, _ = assemble_gpt_disk(
        sector_size=sector_size,
        total_sectors=total_sectors,
        entries=bytes(entries),
        num_entries=num_entries,
        entry_size=entry_size,
        disk_guid=uuid.UUID("22222222-3333-4444-5555-666666666666").bytes_le,
        payloads=[(xbl_start, xbl_bytes)] if xbl_bytes else (),
    )
    return bytes(disk)


def make_fake_qcom_gpt_disk(
    *,
    sector_size: int = 4096,
    total_sectors: int = 128,
    active_slot: int = 0,
    abl_a_guid: bytes | None = None,
    abl_b_guid: bytes | None = None,
    abl_a_bytes: bytes = b"",
    abl_b_bytes: bytes = b"",
    extra_active_abl: bool = False,
    boot_a_unbootable: bool = False,
    boot_a_successful: bool = True,
) -> bytes:
    """Build a valid Primary + Backup GPT disk with Qualcomm `abl_a`/`abl_b` and `boot_a`/`boot_b`."""
    assert hmb is not None
    bc_mod = hmb._bc
    num_entries, entry_size = 16, 128
    arr_sectors = (num_entries * entry_size + sector_size - 1) // sector_size
    first_usable = 2 + arr_sectors

    active_guid = bc_mod.GPT_QCOM_ABL_ACTIVE_TYPE_GUID
    inactive_guid = bc_mod.GPT_QCOM_INACTIVE_TYPE_GUID
    boot_active_guid = uuid.UUID("20117f86-e985-4357-b9ee-374bc1d8487d").bytes_le
    if abl_a_guid is None:
        abl_a_guid = active_guid if active_slot == 0 else inactive_guid
    if abl_b_guid is None:
        abl_b_guid = active_guid if active_slot == 1 else inactive_guid

    flag_a = (
        (3 | (1 << 2) | (4 << 3) | ((1 << 6) if boot_a_successful else 0))
        if active_slot == 0
        else (2 | (7 << 3) | (1 << 6))
    )
    if boot_a_unbootable:
        flag_a |= 1 << 7
    flag_b = (3 | (1 << 2) | (4 << 3) | (1 << 6)) if active_slot == 1 else (2 | (7 << 3) | (1 << 6))

    abl_a_start, abl_a_end = first_usable, first_usable + 19
    abl_b_start, abl_b_end = first_usable + 20, first_usable + 39

    entries = bytearray(num_entries * entry_size)
    rows = [
        (abl_a_guid, 10, abl_a_start, abl_a_end, 0xFF, "abl_a"),
        (abl_b_guid, 11, abl_b_start, abl_b_end, 0x7B, "abl_b"),
        (boot_active_guid if active_slot == 0 else inactive_guid, 12, first_usable + 40, first_usable + 43, flag_a, "boot_a"),
        (boot_active_guid if active_slot == 1 else inactive_guid, 13, first_usable + 44, first_usable + 47, flag_b, "boot_b"),
    ]
    if extra_active_abl:
        rows.append((active_guid, 14, first_usable + 48, first_usable + 51, 0x00, "abl_rogue"))
    for idx, (tg, us, fl, ll, fb, nm) in enumerate(rows):
        ent = bytearray(entry_size)
        ent[0:16] = tg
        ent[16:32] = uuid.UUID(int=us).bytes_le
        struct.pack_into("<QQ", ent, 32, fl, ll)
        ent[54] = fb
        enc = nm.encode("utf-16-le")
        ent[56 : 56 + len(enc)] = enc
        entries[idx * entry_size : (idx + 1) * entry_size] = ent

    disk, _ = assemble_gpt_disk(
        sector_size=sector_size,
        total_sectors=total_sectors,
        entries=bytes(entries),
        num_entries=num_entries,
        entry_size=entry_size,
        disk_guid=uuid.UUID("11111111-2222-3333-4444-555555555555").bytes_le,
        payloads=[(abl_a_start, abl_a_bytes), (abl_b_start, abl_b_bytes)],
    )
    return bytes(disk)


def make_devinfo(
    magic: int = 0x49564544,
    major: int = 3,
    minor: int = 15,
    slot0: tuple[int, int] = (3, 0),
    slot1: tuple[int, int] = (2, 1 << 2),
) -> bytes:
    return make_devinfo_bytes(magic=magic, major=major, minor=minor, slot0=slot0, slot1=slot1)


# Realistic Debian 13 iproute2 `ip -j` fixtures (including trailing empty {} entry in addr_info).
ADDR_DOCKER_AND_TENTATIVE = [
    {
        "ifindex": 49,
        "ifname": "docker0",
        "flags": ["NO-CARRIER", "BROADCAST", "MULTICAST", "UP"],
        "operstate": "DOWN",
        "addr_info": [{"family": "inet", "local": "172.17.0.1", "prefixlen": 16, "scope": "global"}],
    },
    {
        "ifindex": 50,
        "ifname": "wg0",
        "flags": ["POINTOPOINT", "NOARP", "UP", "LOWER_UP"],
        "operstate": "UNKNOWN",
        "addr_info": [{"family": "inet", "local": "10.99.0.2", "prefixlen": 32, "scope": "global"}],
    },
    {
        "ifindex": 46,
        "ifname": "wlan0",
        "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
        "operstate": "UP",
        "addr_info": [
            {"family": "inet6", "local": "2001:db8::1", "prefixlen": 64, "scope": "global", "tentative": True},
            {"family": "inet6", "local": "2001:db8::2", "prefixlen": 64, "scope": "global", "dadfailed": True},
            {},
        ],
    },
]

ADDR_WLAN0_READY = [
    ADDR_DOCKER_AND_TENTATIVE[0],
    {
        "ifindex": 46,
        "ifname": "wlan0",
        "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
        "operstate": "UP",
        "addr_info": [
            {"family": "inet", "local": "192.0.2.74", "prefixlen": 24, "scope": "global", "dynamic": True},
            {"family": "inet6", "local": "2001:db8:1234:5678::42", "prefixlen": 64, "scope": "global"},
            {},
        ],
    },
]

ADDR_USER_BRIDGE_READY = [
    {
        "ifindex": 12,
        "ifname": "br-lan",
        "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
        "operstate": "UP",
        "addr_info": [{"family": "inet", "local": "192.168.10.5", "prefixlen": 24, "scope": "global"}],
    },
]


@unittest.skipIf(os.name != "posix", "mark-boot-ok requires POSIX fcntl")
class TestHeadlessMarkBootOk(unittest.TestCase):
    def test_slot_suffix_requires_exact_match_and_agreement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cmd = pathlib.Path(td) / "cmdline"
            bc = pathlib.Path(td) / "bootconfig"

            cmd.write_text("console=tty0 androidboot.slot_suffix=_b quiet\n", encoding="utf-8")
            bc.write_text('androidboot.slot_suffix = "_b"\n', encoding="utf-8")
            self.assertEqual(hmb._bc.read_slot_suffix((str(cmd), str(bc))), "_b")

            # Reject malformed value like _bad
            cmd.write_text("androidboot.slot_suffix=_bad\n", encoding="utf-8")
            bc.write_text("", encoding="utf-8")
            self.assertIsNone(hmb._bc.read_slot_suffix((str(cmd), str(bc))))

            # Reject disagreement between cmdline and bootconfig
            cmd.write_text("androidboot.slot_suffix=_a\n", encoding="utf-8")
            bc.write_text('androidboot.slot_suffix = "_b"\n', encoding="utf-8")
            self.assertIsNone(hmb._bc.read_slot_suffix((str(cmd), str(bc))))

    def test_bootloader_version_and_allowlist_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cmd = pathlib.Path(td) / "cmdline"
            bc = pathlib.Path(td) / "bootconfig"
            cmd.write_text("quiet\n", encoding="utf-8")
            bc.write_text('androidboot.bootloader = "slider-17.0-15681480"\n', encoding="utf-8")
            self.assertEqual(hmb._bc.read_bootloader_version_detailed((str(cmd), str(bc))), ("slider-17.0-15681480", "ok"))

            # Conflict between cmdline and bootconfig returns (None, "conflict")
            cmd.write_text("androidboot.bootloader=slider-1.2-9883526\n", encoding="utf-8")
            self.assertEqual(hmb._bc.read_bootloader_version_detailed((str(cmd), str(bc))), (None, "conflict"))

        ok, _ = hmb._bc.check_bootloader_allowlist("slider-17.0-15681480", "slider-17.0-15681480")
        self.assertTrue(ok)
        ok, _ = hmb._bc.check_bootloader_allowlist("slider-17.0-15681480", "slider-18.0-99999999")
        self.assertFalse(ok)
        ok, _ = hmb._bc.check_bootloader_allowlist("", "slider-17.0-15681480")
        self.assertFalse(ok)
        ok, _ = hmb._bc.check_bootloader_allowlist("slider-17.0-15681480", None)
        self.assertFalse(ok)
        ok, _ = hmb._bc.check_bootloader_allowlist("", None, allow_unverified=True)
        self.assertTrue(ok)

    def test_bootloader_detailed_and_abl_elf_sha256_verification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cmd = root / "cmdline"
            bc = root / "bootconfig"

            # Absent androidboot.bootloader (e.g. Sony SM8450 pdx223) returns (None, "absent").
            cmd.write_text("console=ttyMSM0,115200n8 androidboot.bootloader.extra=ignored bootconfig\n", encoding="utf-8")
            bc.write_text('androidboot.hardware = "qcom"\nandroidboot.slot_suffix = "_a"\n', encoding="utf-8")
            self.assertEqual(hmb._bc.read_bootloader_version_detailed((str(cmd), str(bc))), (None, "absent"))

            # Unrelated quoted value containing `androidboot.bootloader=...` MUST be ignored (NEVER returns "ok").
            cmd.write_text(
                'quiet foo="bar androidboot.bootloader=8450-0001_X_Boot_SM8450_LA2.0_U_205" bootconfig\n',
                encoding="utf-8",
            )
            bc.write_text(
                'other.prop = "androidboot.bootloader = \\"8450-0001_X_Boot_SM8450_LA2.0_U_205\\""\n'
                'androidboot.slot_suffix = "_a"\n',
                encoding="utf-8",
            )
            self.assertEqual(hmb._bc.read_bootloader_version_detailed((str(cmd), str(bc))), (None, "absent"))

            # Valid primary returns (val, "ok") (including after Linux \v / \f separators) and exact-case check rejects wrong case.
            cmd.write_text("quiet androidboot.bootloader=c2f2-0.5-8906123\n", encoding="utf-8")
            self.assertEqual(
                hmb._bc.read_bootloader_version_detailed((str(cmd), str(bc))),
                ("c2f2-0.5-8906123", "ok"),
            )
            for sep in ("\v", "\f"):
                cmd.write_text(f"quiet{sep}androidboot.bootloader=unqualified-evil\n", encoding="utf-8")
                self.assertEqual(
                    hmb._bc.read_bootloader_version_detailed((str(cmd), str(bc))),
                    ("unqualified-evil", "ok"),
                    f"expected separator {sep!r} to split androidboot.bootloader cleanly",
                )
            cmd.write_text("quiet androidboot.bootloader=c2f2-0.5-8906123\n", encoding="utf-8")
            ok_exact, _ = hmb._bc.check_bootloader_allowlist("c2f2-0.5-8906123", "c2f2-0.5-8906123")
            self.assertTrue(ok_exact)
            ok_case, _ = hmb._bc.check_bootloader_allowlist("c2f2-0.5-8906123", "C2F2-0.5-8906123")
            self.assertFalse(ok_case)

            # Conflict between cmdline and bootconfig returns (None, "conflict").
            bc.write_text('androidboot.bootloader = "c2f2-0.5-other"\n', encoding="utf-8")
            self.assertEqual(hmb._bc.read_bootloader_version_detailed((str(cmd), str(bc))), (None, "conflict"))

            # Malformed / empty / quoted-whole-arg androidboot.bootloader MUST return (None, "malformed"), NEVER "absent".
            for bad_cmd, bad_bc in (
                ('quiet androidboot.bootloader=""\n', ""),
                ("quiet androidboot.bootloader= quiet\n", ""),
                ("quiet androidboot.bootloader=\n", ""),
                ("quiet androidboot.bootloader quiet\n", ""),
                ('quiet "androidboot.bootloader=8450-0001_X_Boot_SM8450_LA2.0_U_205"\n', ""),
                ('quiet "androidboot.bootloader"="8450-0001_X_Boot_SM8450_LA2.0_U_205"\n', ""),
                ('quiet "androidboot.bootloader"\n', ""),
                ('quiet androidboot."bootloader"=8450-0001_X_Boot_SM8450_LA2.0_U_205\n', ""),
                ('quiet foo="unclosed androidboot.bootloader=8450-0001_X_Boot_SM8450_LA2.0_U_205\n', ""),
                ('quiet androidboot.bootloader="foo bar"\n', ""),
                ("quiet androidboot.bootloader=foo,bar\n", ""),
                ('quiet androidboot.bootloader="unterminated\n', ""),
                ("quiet\n", 'androidboot.bootloader = ""\n'),
                ("quiet\n", "androidboot.bootloader = \n"),
                ("quiet\n", 'androidboot.bootloader = "a" "b"\n'),
                ("quiet\n", 'androidboot.bootloader = "a", "b"\n'),
                ("quiet\n", '"androidboot.bootloader" = "8450-0001_X_Boot_SM8450_LA2.0_U_205"\n'),
                ("quiet\n", "androidboot.bootloader\n"),
                ("quiet androidboot.bootloader=ok-1 androidboot.bootloader=\n", ""),
            ):
                cmd.write_text(bad_cmd, encoding="utf-8")
                bc.write_text(bad_bc, encoding="utf-8")
                self.assertEqual(
                    hmb._bc.read_bootloader_version_detailed((str(cmd), str(bc))),
                    (None, "malformed"),
                    f"expected malformed for cmd={bad_cmd!r} bc={bad_bc!r}",
                )

            # Signed abl_<slot> ELF32 & ELF64 extent SHA-256 + 4-layer Qualcomm boot-chain binding verification.
            # Note: abl_<slot> is hashed DIRECTLY from the validated whole-disk GPT LBA range (no separate partition open).
            abl_a_small, sha_a = make_fake_abl_elf(b"SONY-ABL-U205-PAYLOAD", elf64=False, pad_to=8192)
            abl_a_large, sha_a_large = make_fake_abl_elf(b"SONY-ABL-U205-PAYLOAD", elf64=False, pad_to=65536)
            self.assertEqual(sha_a, sha_a_large)
            abl_b_bytes, sha_b = make_fake_abl_elf(b"SONY-ABL-U206-STOCK", elf64=False, pad_to=16384)
            self.assertNotEqual(sha_a, sha_b)
            abl_64_bytes, sha_64 = make_fake_abl_elf(b"ELF64-ABL-PAYLOAD", elf64=True, pad_to=16384)

            gpt_ok = root / "gpt_disk.img"
            gpt_ok.write_bytes(make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=abl_a_small, abl_b_bytes=abl_b_bytes))
            gpt_ok_large = root / "gpt_disk_large.img"
            gpt_ok_large.write_bytes(make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=abl_a_large, abl_b_bytes=abl_b_bytes))
            gpt_64 = root / "gpt_disk_64.img"
            gpt_64.write_bytes(make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=abl_64_bytes, abl_b_bytes=abl_b_bytes))

            lun_ok = root / "boot_lun_enabled"
            lun_ok.write_text("0x00000001\n", encoding="utf-8")
            lun_id_ok = root / "boot_lun_id"
            lun_id_ok.write_text("0x01\n", encoding="utf-8")
            smem_ok = root / "smem_boot_name"
            smem_ok.write_text("00:BOOT.MXF.2.0-01078-WAIPIO-1.90341.3\n", encoding="utf-8")
            xbl_a_bytes, xbl_sha_a = make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3")
            xbl_b_bytes, xbl_sha_b = make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01090-WAIPIO-1.110390.2")
            self.assertNotEqual(xbl_sha_a, xbl_sha_b)
            xbl_a = root / "xbl_a.img"
            xbl_a.write_bytes(xbl_a_bytes)
            xbl_gpt_ok = root / "xbl_gpt_disk.img"
            xbl_gpt_ok.write_bytes(make_fake_xbl_gpt_disk(slot_idx=0, xbl_bytes=xbl_a_bytes))

            common_bc_kwargs = dict(
                disk_path=gpt_ok,
                boot_lun_path=lun_ok,
                smem_boot_path=smem_ok,
                xbl_device_path=xbl_a,
                require_blkdev=False,
            )

            got_a1, got_x1, _ = hmb._bc.read_active_bootchain_digests(0, **common_bc_kwargs)
            got_a2, got_x2, _ = hmb._bc.read_active_bootchain_digests(0, **{**common_bc_kwargs, "disk_path": gpt_ok_large})
            got_64, got_x64, _ = hmb._bc.read_active_bootchain_digests(0, **{**common_bc_kwargs, "disk_path": gpt_64})
            self.assertEqual((got_a1, got_x1), (sha_a, xbl_sha_a))
            self.assertEqual((got_a2, got_x2), (sha_a, xbl_sha_a))
            self.assertEqual((got_64, got_x64), (sha_64, xbl_sha_a))

            # Boot LUN whole-disk GPT + unit_descriptor/boot_lun_id verification path matches identically.
            got_gpt_a, got_gpt_x, _ = hmb._bc.read_active_bootchain_digests(
                0,
                disk_path=gpt_ok,
                boot_lun_path=lun_ok,
                smem_boot_path=smem_ok,
                xbl_disk_path=xbl_gpt_ok,
                xbl_boot_lun_id_path=lun_id_ok,
                require_blkdev=False,
            )
            self.assertEqual((got_gpt_a, got_gpt_x), (sha_a, xbl_sha_a))

            # Wrong Boot LUN unit_descriptor/boot_lun_id (0x02 for slot a) or duplicate XBL Type GUID -> fails closed.
            lun_id_wrong = root / "boot_lun_id_wrong"
            lun_id_wrong.write_text("0x02\n", encoding="utf-8")
            got_wlun, _, err_wlun = hmb._bc.read_active_bootchain_digests(
                0,
                disk_path=gpt_ok,
                boot_lun_path=lun_ok,
                smem_boot_path=smem_ok,
                xbl_disk_path=xbl_gpt_ok,
                xbl_boot_lun_id_path=lun_id_wrong,
                require_blkdev=False,
            )
            self.assertIsNone(got_wlun)
            self.assertIn("boot_lun_id=2 disagrees", err_wlun)

            xbl_gpt_dup = root / "xbl_gpt_dup.img"
            xbl_gpt_dup.write_bytes(make_fake_xbl_gpt_disk(slot_idx=0, xbl_bytes=xbl_a_bytes, extra_xbl_entry=True))
            got_xdup, _, err_xdup = hmb._bc.read_active_bootchain_digests(
                0,
                disk_path=gpt_ok,
                boot_lun_path=lun_ok,
                smem_boot_path=smem_ok,
                xbl_disk_path=xbl_gpt_dup,
                xbl_boot_lun_id_path=lun_id_ok,
                require_blkdev=False,
            )
            self.assertIsNone(got_xdup)
            self.assertIn("Qualcomm XBL Type GUID holders", err_xdup)

            # Boot-chain binding negative tests:
            # 1) Wrong UFS bBootLunEn (2 while booted on slot a) -> fails closed.
            lun_wrong = root / "boot_lun_wrong"
            lun_wrong.write_text("0x00000002\n", encoding="utf-8")
            got_lun, _, err_lun = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "boot_lun_path": lun_wrong}
            )
            self.assertIsNone(got_lun)
            self.assertIn("bBootLunEn=2 disagrees", err_lun)

            # 2) GPT active ABL Type GUID mismatch (abl_a inactive, abl_b active) -> fails closed.
            gpt_swapped = root / "gpt_swapped.img"
            gpt_swapped.write_bytes(
                make_fake_qcom_gpt_disk(
                    active_slot=0,
                    abl_a_guid=hmb._bc.GPT_QCOM_INACTIVE_TYPE_GUID,
                    abl_b_guid=hmb._bc.GPT_QCOM_ABL_ACTIVE_TYPE_GUID,
                    abl_a_bytes=abl_a_small,
                    abl_b_bytes=abl_b_bytes,
                )
            )
            got_gpt, _, err_gpt = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "disk_path": gpt_swapped}
            )
            self.assertIsNone(got_gpt)
            self.assertIn("active Qualcomm ABL Type GUID", err_gpt)

            # 3) Duplicate active Qualcomm ABL Type GUID on another partition -> fails closed.
            gpt_dup = root / "gpt_dup.img"
            gpt_dup.write_bytes(make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=abl_a_small, extra_active_abl=True))
            got_dup, _, err_dup = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "disk_path": gpt_dup}
            )
            self.assertIsNone(got_dup)
            self.assertIn("active Qualcomm ABL Type GUID holders", err_dup)

            # 4) Silent PBL Boot LUN fallback: runtime SMEM XBL reports xbl_b's version (not in xbl_a) -> fails closed.
            smem_b = root / "smem_xbl_b"
            smem_b.write_text("00:BOOT.MXF.2.0-01090-WAIPIO-1.110390.2\n", encoding="utf-8")
            got_smem, _, err_smem = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "smem_boot_path": smem_b}
            )
            self.assertIsNone(got_smem)
            self.assertIn("possible PBL Boot LUN fallback", err_smem)

            # 5) Corrupted xbl_a (even with intact leftover version string!) fails MBN v7 SHA-384 segment check!
            xbl_corrupt = root / "xbl_a_corrupt.img"
            xbl_corrupt.write_bytes(
                make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3", corrupt_segment=True)[0]
            )
            got_corrupt, _, err_corrupt = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "xbl_device_path": xbl_corrupt}
            )
            self.assertIsNone(got_corrupt)
            self.assertIn("failed MBN v7 integrity check", err_corrupt)

            # 5b) Flipping 1 bit inside XBL MBN v7 signature/certificate bytes (segments & hash table untouched!)
            #     changes xbl_sha256 so the paired allowlist gate FAILS CLOSED!
            xbl_sig_flip_bytes, xbl_sig_flip_sha = make_fake_xbl_mbn_v7(
                b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3", signature_flip=True
            )
            self.assertNotEqual(xbl_sig_flip_sha, xbl_sha_a)
            xbl_sig_flip = root / "xbl_a_sig_flip.img"
            xbl_sig_flip.write_bytes(xbl_sig_flip_bytes)
            got_sf_a, got_sf_x, _ = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "xbl_device_path": xbl_sig_flip}
            )
            self.assertEqual((got_sf_a, got_sf_x), (sha_a, xbl_sig_flip_sha))
            ok_sf, _ = hmb._bc.check_bootloader_allowlist(
                "8450-0001_X_Boot_SM8450_LA2.0_U_205",
                None,
                allow_abl_sha256_csv=sha_a,
                allow_xbl_sha256_csv=xbl_sha_a,
                abl_sha256=got_sf_a,
                xbl_sha256=got_sf_x,
                bootloader_status="absent",
            )
            self.assertFalse(ok_sf)

            # 5c) Corrupted ELF magic on a later chained image after a valid matching ELF[0] MUST FAIL CLOSED!
            xbl_bad_chain = root / "xbl_a_bad_chain.img"
            xbl_bad_chain.write_bytes(
                make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3", append_corrupt_chained_elf=True)[0]
            )
            got_bc_a, got_bc_x, err_bc = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "xbl_device_path": xbl_bad_chain}
            )
            self.assertIsNone(got_bc_a)
            self.assertIsNone(got_bc_x)
            self.assertIn("unexpected non-zero byte", err_bc)

            # 5d) Non-zero trailing garbage byte after abl_a ELF extent MUST FAIL CLOSED!
            abl_dirty_tail = bytearray(abl_a_small)
            abl_dirty_tail[-1] = 0x5A
            gpt_dirty_tail = root / "gpt_dirty_tail.img"
            gpt_dirty_tail.write_bytes(
                make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=bytes(abl_dirty_tail), abl_b_bytes=abl_b_bytes)
            )
            got_dt, _, err_dt = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "disk_path": gpt_dirty_tail}
            )
            self.assertIsNone(got_dt)
            self.assertIn("unexpected non-zero byte", err_dt)

            # 6) Leftover version string only in xbl_a trailing slack (not in MBN-verified PT_LOAD) fails closed!
            xbl_slack = root / "xbl_a_slack.img"
            xbl_slack.write_bytes(
                make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3", slack_only=True)[0]
            )
            self.assertIsNone(
                hmb._bc.read_active_bootchain_digests(0, **{**common_bc_kwargs, "xbl_device_path": xbl_slack})[0]
            )

            # 7) Prefix-only version string (BOOT.MXF...39 vs SMEM BOOT.MXF...3) fails closed on token boundary!
            xbl_prefix = root / "xbl_a_prefix.img"
            xbl_prefix.write_bytes(make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.39")[0])
            self.assertIsNone(
                hmb._bc.read_active_bootchain_digests(0, **{**common_bc_kwargs, "xbl_device_path": xbl_prefix})[0]
            )

            # 8) require_blkdev=True rejects regular files.
            got_reg, _, err_reg = hmb._bc.read_active_bootchain_digests(
                0, **{**common_bc_kwargs, "require_blkdev": True}
            )
            self.assertIsNone(got_reg)
            self.assertIn("not a block device", err_reg)

            # 9) Symlinks rejected via O_NOFOLLOW across GPT disk, XBL, boot_lun_enabled, and SMEM; FIFOs non-blocking.
            for field_name, target in (
                ("disk_path", gpt_ok),
                ("xbl_device_path", xbl_a),
                ("boot_lun_path", lun_ok),
                ("smem_boot_path", smem_ok),
            ):
                sym = root / f"sym_{field_name}"
                sym.symlink_to(target)
                kw = {**common_bc_kwargs, field_name: sym}
                self.assertIsNone(hmb._bc.read_active_bootchain_digests(0, **kw)[0], f"symlink allowed for {field_name}")

            fifo = root / "disk_fifo"
            os.mkfifo(fifo)
            got_fifo, _, err_fifo = hmb._bc.read_active_bootchain_digests(0, **{**common_bc_kwargs, "disk_path": fifo})
            self.assertIsNone(got_fifo)
            self.assertIn("not a regular file or block device", err_fifo)

            # 10) Invalid ELF magic, endianness, or out-of-bounds segment inside GPT abl_a slice fail closed.
            bad_magic_disk = root / "bad_magic_disk.img"
            bad_magic_disk.write_bytes(make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=b"NOT_ELF" + b"\x00" * 4096))
            self.assertIsNone(hmb._bc.read_active_bootchain_digests(0, **{**common_bc_kwargs, "disk_path": bad_magic_disk})[0])

            bad_be = bytearray(abl_a_small)
            bad_be[5] = 2  # big-endian
            p_be = root / "bad_be_disk.img"
            p_be.write_bytes(make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=bytes(bad_be)))
            self.assertIsNone(hmb._bc.read_active_bootchain_digests(0, **{**common_bc_kwargs, "disk_path": p_be})[0])

            bad_oob = bytearray(abl_a_small)
            struct.pack_into("<I", bad_oob, 52 + 32 + 16, 0x200000)  # p_filesz > abl_a slice size
            p_oob = root / "bad_oob_disk.img"
            p_oob.write_bytes(make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=bytes(bad_oob)))
            self.assertIsNone(hmb._bc.read_active_bootchain_digests(0, **{**common_bc_kwargs, "disk_path": p_oob})[0])

            # Allowlist gate: requires EXPLICIT bootloader_status="absent" AND positional (abl_sha256, xbl_sha256) pair match!
            ok_abl, _ = hmb._bc.check_bootloader_allowlist(
                "8450-0001_X_Boot_SM8450_LA2.0_U_205",
                None,
                allow_abl_sha256_csv=f"{sha_a},{sha_b}",
                allow_xbl_sha256_csv=f"{xbl_sha_a},{xbl_sha_b}",
                abl_sha256=sha_a,
                xbl_sha256=xbl_sha_a,
                bootloader_status="absent",
            )
            self.assertTrue(ok_abl)

            for label, bl_val, bl_stat, abl_val, xbl_val, a_csv, x_csv in (
                ("empty_status_not_explicit_absent", None, "", sha_a, xbl_sha_a, sha_a, xbl_sha_a),
                ("malformed_primary", None, "malformed", sha_a, xbl_sha_a, sha_a, xbl_sha_a),
                ("conflict_primary", None, "conflict", sha_a, xbl_sha_a, sha_a, xbl_sha_a),
                ("mismatched_primary", "8450-0001_X_Boot_SM8450_LA2.0_U_206", "ok", sha_a, xbl_sha_a, sha_a, xbl_sha_a),
                ("wrong_slot_abl_u206", None, "absent", sha_b, xbl_sha_a, sha_a, xbl_sha_a),
                ("wrong_slot_xbl_u206", None, "absent", sha_a, xbl_sha_b, sha_a, xbl_sha_a),
                ("cross_paired_indices_rejected", None, "absent", sha_a, xbl_sha_b, f"{sha_a},{sha_b}", f"{xbl_sha_a},{xbl_sha_b}"),
                ("missing_abl_hash", None, "absent", None, xbl_sha_a, sha_a, xbl_sha_a),
                ("missing_xbl_hash", None, "absent", sha_a, None, sha_a, xbl_sha_a),
                ("abl_allowlist_without_xbl", None, "absent", sha_a, xbl_sha_a, sha_a, ""),
                ("xbl_allowlist_without_abl", None, "absent", sha_a, xbl_sha_a, "", xbl_sha_a),
                ("mismatched_allowlist_lengths", None, "absent", sha_a, xbl_sha_a, f"{sha_a},{sha_b}", xbl_sha_a),
                ("uppercase_abl_allowlist", None, "absent", sha_a, xbl_sha_a, sha_a.upper(), xbl_sha_a),
                ("uppercase_xbl_allowlist", None, "absent", sha_a, xbl_sha_a, sha_a, xbl_sha_a.upper()),
            ):
                ok_bad, _ = hmb._bc.check_bootloader_allowlist(
                    "8450-0001_X_Boot_SM8450_LA2.0_U_205",
                    bl_val,
                    allow_abl_sha256_csv=a_csv,
                    allow_xbl_sha256_csv=x_csv,
                    abl_sha256=abl_val,
                    xbl_sha256=xbl_val,
                    bootloader_status=bl_stat,
                )
                self.assertFalse(ok_bad, f"expected fail-closed for {label}")

            # End-to-end write gate through mark-boot-ok.main() using real parser on cmdline/bootconfig files:
            pdx_cfg = {
                "BOOTCTRL_BACKEND": "gpt-ab",
                "BOOT_DEVICE": "1d84000.ufshc",
                "BOOTCTRL_ALLOW_BOOTLOADERS": "8450-0001_X_Boot_SM8450_LA2.0_U_205",
                "BOOTCTRL_ALLOW_ABL_SHA256": sha_a,
                "BOOTCTRL_ALLOW_XBL_SHA256": xbl_sha_a,
                "BOOTCTRL_ALLOW_SLOT_SWITCH": "0",
            }
            # 1. Absent primary + matching paired (abl_a, xbl_a) SHA-256 -> succeeds and invokes mark_gpt_ab.
            with (
                mock.patch.object(hmb._bc, "read_config", return_value=pdx_cfg),
                mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_a"),
                mock.patch.object(hmb._bc, "read_bootloader_version_detailed", return_value=(None, "absent")),
                mock.patch.object(hmb._bc, "read_active_bootchain_digests", return_value=(sha_a, xbl_sha_a, "bootchain")),
                mock.patch.object(hmb._bc, "mark_gpt_ab", return_value=0) as mock_mark,
                mock.patch.object(hmb, "_sync_apt_pins_best_effort"),
            ):
                self.assertEqual(hmb.main(["--force-offline"]), 0)
                mock_mark.assert_called_once_with(
                    0, boot_device="1d84000.ufshc", inspect_only=False, log_prefix=hmb.LOG_PREFIX
                )

            # 2. Unrelated quoted value `foo="bar androidboot.bootloader=U_205"` MUST NOT skip ABL/XBL digest check!
            cmd.write_text('quiet foo="bar androidboot.bootloader=8450-0001_X_Boot_SM8450_LA2.0_U_205"\n', encoding="utf-8")
            bc.write_text('androidboot.slot_suffix = "_a"\n', encoding="utf-8")
            orig_read_bl = hmb._bc.read_bootloader_version_detailed
            with (
                mock.patch.object(hmb._bc, "read_config", return_value=pdx_cfg),
                mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_a"),
                mock.patch.object(
                    hmb._bc,
                    "read_bootloader_version_detailed",
                    side_effect=lambda **_kw: orig_read_bl((str(cmd), str(bc))),
                ),
                mock.patch.object(hmb._bc, "read_active_bootchain_digests", return_value=(sha_b, xbl_sha_b, "bootchain")) as mock_bc,
                mock.patch.object(hmb._bc, "mark_gpt_ab", return_value=0) as mock_mark,
            ):
                self.assertEqual(hmb.main(["--force-offline"]), 1)
                mock_bc.assert_called_once()
                mock_mark.assert_not_called()

            # 3. Quoted whole arg `"androidboot.bootloader=evil"` MUST NOT fall back to ABL/XBL digest check!
            cmd.write_text('quiet "androidboot.bootloader=evil"\n', encoding="utf-8")
            with (
                mock.patch.object(hmb._bc, "read_config", return_value=pdx_cfg),
                mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_a"),
                mock.patch.object(
                    hmb._bc,
                    "read_bootloader_version_detailed",
                    side_effect=lambda **_kw: orig_read_bl((str(cmd), str(bc))),
                ),
                mock.patch.object(hmb._bc, "read_active_bootchain_digests", return_value=(sha_a, xbl_sha_a, "bootchain")) as mock_bc,
                mock.patch.object(hmb._bc, "mark_gpt_ab", return_value=0) as mock_mark,
            ):
                self.assertEqual(hmb.main(["--force-offline"]), 1)
                mock_bc.assert_not_called()
                mock_mark.assert_not_called()

            # 4. Symlinked/unreadable or mismatched abl_a/xbl_a digest refuses write cleanly.
            for bad_ret in (
                (None, None, "symlink rejected"),
                (sha_b, xbl_sha_a, "abl mismatch"),
                (sha_a, xbl_sha_b, "xbl mismatch"),
            ):
                with (
                    mock.patch.object(hmb._bc, "read_config", return_value=pdx_cfg),
                    mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_a"),
                    mock.patch.object(hmb._bc, "read_bootloader_version_detailed", return_value=(None, "absent")),
                    mock.patch.object(hmb._bc, "read_active_bootchain_digests", return_value=bad_ret),
                    mock.patch.object(hmb._bc, "mark_gpt_ab", return_value=0) as mock_mark,
                ):
                    self.assertEqual(hmb.main(["--force-offline"]), 1)
                    mock_mark.assert_not_called()

            # Confirm devices/pdx223/device.env enables active-slot gpt-ab with paired ABL+XBL SHA-256 and gates slot switching.
            pdx_env = (REPO_ROOT / "devices" / "pdx223" / "device.env").read_text(encoding="utf-8")
            self.assertIn('BOOTCTRL_BACKEND="gpt-ab"', pdx_env)
            self.assertIn('BOOTCTRL_ALLOW_BOOTLOADERS="8450-0001_X_Boot_SM8450_LA2.0_U_205"', pdx_env)
            self.assertIn('BOOTCTRL_ALLOW_ABL_SHA256="ac5c53a10f8e9acc5961ea405cfb7681e3446f90f2bb027aed47f8ec5f2f9808"', pdx_env)
            self.assertIn('BOOTCTRL_ALLOW_XBL_SHA256="809508ba6f31ce718ea29b41e16465eb441ef16201ab100b7ec9552c7df5c1b9"', pdx_env)
            self.assertIn('BOOTCTRL_ALLOW_SLOT_SWITCH="0"', pdx_env)

    def test_pdx223_interrupted_gpt_write_recovery_through_bootchain_gate(self) -> None:
        """Power cuts at any of mark-boot-ok's 4 GPT write steps must pass the pdx223 digest gate and recover cleanly."""
        ssz = 4096
        total_sectors = 128
        last_lba = total_sectors - 1
        arr_size = 16 * 128  # 2048 bytes (1 sector)
        pri_arr_off = 2 * ssz
        bak_arr_off = (last_lba - 1) * ssz
        pri_hdr_off = 1 * ssz
        bak_hdr_off = last_lba * ssz

        abl_a_bytes, sha_a = make_fake_abl_elf(b"SONY-ABL-U205-RECOVERY", elf64=False, pad_to=8192)
        abl_b_bytes, _ = make_fake_abl_elf(b"SONY-ABL-U206-STOCK", elf64=False, pad_to=8192)
        xbl_a_bytes, xbl_sha_a = make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3")

        pre_disk = make_fake_qcom_gpt_disk(
            sector_size=ssz,
            total_sectors=total_sectors,
            active_slot=0,
            abl_a_bytes=abl_a_bytes,
            abl_b_bytes=abl_b_bytes,
            boot_a_successful=False,
        )
        post_disk = make_fake_qcom_gpt_disk(
            sector_size=ssz,
            total_sectors=total_sectors,
            active_slot=0,
            abl_a_bytes=abl_a_bytes,
            abl_b_bytes=abl_b_bytes,
            boot_a_successful=True,
        )

        # Build the exact 5 crash boundaries of mark_gpt_ab_fd():
        # 1. Power cut after Write 1 (backup entry array = post, backup header still pre CRC32)
        cut_after_w1 = bytearray(pre_disk)
        cut_after_w1[bak_arr_off : bak_arr_off + arr_size] = post_disk[bak_arr_off : bak_arr_off + arr_size]

        # 2. Power cut during Write 2 (backup entry array = post, backup header torn/zeroed)
        cut_during_w2 = bytearray(cut_after_w1)
        cut_during_w2[bak_hdr_off : bak_hdr_off + ssz] = b"\x00" * ssz

        # 3. Power cut after Write 2 (backup committed post, primary still pre)
        cut_after_w2 = bytearray(pre_disk)
        cut_after_w2[bak_arr_off : bak_arr_off + arr_size] = post_disk[bak_arr_off : bak_arr_off + arr_size]
        cut_after_w2[bak_hdr_off : bak_hdr_off + ssz] = post_disk[bak_hdr_off : bak_hdr_off + ssz]

        # 4. Power cut after Write 3 (backup committed post, primary entry array = post, primary header still pre CRC32)
        cut_after_w3 = bytearray(cut_after_w2)
        cut_after_w3[pri_arr_off : pri_arr_off + arr_size] = post_disk[pri_arr_off : pri_arr_off + arr_size]

        # 5. Power cut during Write 4 (backup committed post, primary entry array = post, primary header torn/zeroed)
        cut_during_w4 = bytearray(cut_after_w3)
        cut_during_w4[pri_hdr_off : pri_hdr_off + ssz] = b"\x00" * ssz

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lun_ok = root / "boot_lun_enabled"
            lun_ok.write_text("0x00000001\n", encoding="utf-8")
            smem_ok = root / "smem_boot_name"
            smem_ok.write_text("00:BOOT.MXF.2.0-01078-WAIPIO-1.90341.3\n", encoding="utf-8")
            xbl_a = root / "xbl_a.img"
            xbl_a.write_bytes(xbl_a_bytes)

            pdx_cfg = {
                "BOOTCTRL_BACKEND": "gpt-ab",
                "BOOT_DEVICE": "1d84000.ufshc",
                "BOOTCTRL_ALLOW_BOOTLOADERS": "8450-0001_X_Boot_SM8450_LA2.0_U_205",
                "BOOTCTRL_ALLOW_ABL_SHA256": sha_a,
                "BOOTCTRL_ALLOW_XBL_SHA256": xbl_sha_a,
                "BOOTCTRL_ALLOW_SLOT_SWITCH": "0",
            }

            for name, raw_img in (
                ("cut_after_w1_bak_arr", bytes(cut_after_w1)),
                ("cut_during_w2_bak_hdr_torn", bytes(cut_during_w2)),
                ("cut_after_w2_bak_committed", bytes(cut_after_w2)),
                ("cut_after_w3_pri_arr", bytes(cut_after_w3)),
                ("cut_during_w4_pri_hdr_torn", bytes(cut_during_w4)),
            ):
                disk = root / f"{name}.img"
                disk.write_bytes(raw_img)

                def _real_mark(
                    slot: int,
                    boot_device: str = "",
                    inspect_only: bool = False,
                    log_prefix: str = hmb.LOG_PREFIX,
                    _disk: pathlib.Path = disk,
                ) -> int:
                    fd = os.open(str(_disk), os.O_RDWR)
                    try:
                        return hmb._bc.mark_gpt_ab_fd(
                            fd, slot=slot, inspect_only=inspect_only, sector_size=ssz, label=str(_disk), log_prefix=log_prefix
                        )
                    finally:
                        os.close(fd)

                orig_bc_digests = hmb._bc.read_active_bootchain_digests
                with (
                    mock.patch.object(hmb._bc, "read_config", return_value=pdx_cfg),
                    mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_a"),
                    mock.patch.object(hmb._bc, "read_bootloader_version_detailed", return_value=(None, "absent")),
                    mock.patch.object(
                        hmb._bc,
                        "read_active_bootchain_digests",
                        side_effect=lambda s, boot_device="", log_prefix=hmb.LOG_PREFIX, _disk=disk: orig_bc_digests(
                            s,
                            boot_device=boot_device,
                            disk_path=_disk,
                            boot_lun_path=lun_ok,
                            smem_boot_path=smem_ok,
                            xbl_device_path=xbl_a,
                            require_blkdev=False,
                            log_prefix=log_prefix,
                        ),
                    ),
                    mock.patch.object(hmb._bc, "mark_gpt_ab", side_effect=_real_mark),
                    mock.patch.object(hmb, "_sync_apt_pins_best_effort"),
                ):
                    rc = hmb.main(["--force-offline"])
                    self.assertEqual(rc, 0, f"expected recovery to succeed for {name}")

                # Confirm disk is now 100% healthy with Primary == Backup and boot_a successful=1!
                fd_chk = os.open(str(disk), os.O_RDONLY)
                try:
                    pri_post, pri_err = hmb._bc._validate_gpt_copy(fd_chk, is_primary=True, sector_size=ssz, total_sectors=total_sectors)
                    bak_post, bak_err = hmb._bc._validate_gpt_copy(fd_chk, is_primary=False, sector_size=ssz, total_sectors=total_sectors)
                    self.assertIsNotNone(pri_post, f"{name} primary post-check failed: {pri_err}")
                    self.assertIsNotNone(bak_post, f"{name} backup post-check failed: {bak_err}")
                    assert pri_post is not None and bak_post is not None
                    self.assertEqual(pri_post["entries"], bak_post["entries"])
                    slots_post, active_post = hmb._bc._extract_gpt_slots(pri_post)
                    self.assertEqual(active_post, [0])
                    self.assertTrue(slots_post["a"]["successful"])
                finally:
                    os.close(fd_chk)

            # Negative tests: unrelated GPT corruption, interrupted backup slot-switch, and array-after-header inversions MUST fail closed!
            # 1) Backup entry array modified inside abl_a (outside boot_a byte 54)
            bad_abl_bak = bytearray(cut_after_w1)
            bad_abl_bak[bak_arr_off + 32] ^= 0x01
            # 2) Corrupt backup header while primary ALREADY has successful=1
            bad_post_bak = bytearray(post_disk)
            bad_post_bak[bak_hdr_off : bak_hdr_off + ssz] = b"\x00" * ssz
            # 3) Corrupt backup header with unmodified pre-update backup entry array (successful=0)
            bad_torn_unmod = bytearray(pre_disk)
            bad_torn_unmod[bak_hdr_off : bak_hdr_off + ssz] = b"\x00" * ssz
            # 4) Corrupt primary header while backup is still pre-update (successful=0)
            bad_pri_pre = bytearray(pre_disk)
            bad_pri_pre[pri_hdr_off : pri_hdr_off + ssz] = b"\x00" * ssz
            # 5) Interrupted set_active_slot on backup (preserves boot_a tries via _expected_gpt_inactive_flag so
            #    _detect_gpt_boundary_a classifies it as "set_active_slot", while mark_gpt_ab_fd & our gate reject it)
            bad_bak_slot_switch = bytearray(post_disk)
            bad_bak_slot_switch[bak_arr_off + 2 * 128 + 54] = hmb._bc._expected_gpt_inactive_flag(
                post_disk[pri_arr_off + 2 * 128 + 54]
            )  # boot_a inactive, prio=2, tries=4 preserved, successful=1
            bad_bak_slot_switch[bak_arr_off + 3 * 128 + 54] = 3 | (1 << 2) | (3 << 3)  # boot_b active, tries=3
            bad_bak_slot_switch_pre = bytearray(pre_disk)
            bad_bak_slot_switch_pre[bak_arr_off + 2 * 128 + 54] = hmb._bc._expected_gpt_inactive_flag(
                pre_disk[pri_arr_off + 2 * 128 + 54]
            )  # boot_a inactive, prio=2, tries=4 preserved, successful=0
            bad_bak_slot_switch_pre[bak_arr_off + 3 * 128 + 54] = 3 | (1 << 2) | (3 << 3)  # boot_b active, tries=3
            # Confirm both fixtures genuinely represent Boundary A set_active_slot transitions before asserting rejection.
            for fixture_name, fixture_bytes in (
                ("interrupted_bak_slot_switch", bytes(bad_bak_slot_switch)),
                ("interrupted_bak_slot_switch_pre", bytes(bad_bak_slot_switch_pre)),
            ):
                fix_path = root / f"_check_{fixture_name}.img"
                fix_path.write_bytes(fixture_bytes)
                fd_fix = os.open(str(fix_path), os.O_RDONLY)
                try:
                    pri_fix, _ = hmb._bc._validate_gpt_copy(fd_fix, is_primary=True, sector_size=ssz, total_sectors=total_sectors)
                    assert pri_fix is not None
                    _, kind_fix, _ = hmb._bc._detect_gpt_boundary_a(fd_fix, pri=pri_fix, sector_size=ssz, last_disk_lba=last_lba)
                    self.assertEqual(kind_fix, "set_active_slot", f"fixture {fixture_name} must trigger Boundary A set_active_slot")
                finally:
                    os.close(fd_fix)
            # 6) Post-update backup header paired with pre-update backup entry array (violates array-before-header order)
            bad_bak_hdr_ahead = bytearray(pre_disk)
            bad_bak_hdr_ahead[bak_hdr_off : bak_hdr_off + ssz] = post_disk[bak_hdr_off : bak_hdr_off + ssz]
            # 7) Post-update primary header paired with pre-update primary entry array (violates array-before-header order)
            bad_pri_hdr_ahead = bytearray(cut_after_w2)
            bad_pri_hdr_ahead[pri_hdr_off : pri_hdr_off + ssz] = post_disk[pri_hdr_off : pri_hdr_off + ssz]

            for bad_name, bad_img in (
                ("tampered_abl_in_bak", bytes(bad_abl_bak)),
                ("corrupt_bak_when_already_successful", bytes(bad_post_bak)),
                ("torn_bak_hdr_without_post_entries", bytes(bad_torn_unmod)),
                ("corrupt_pri_hdr_with_uncommitted_bak", bytes(bad_pri_pre)),
                ("interrupted_bak_slot_switch", bytes(bad_bak_slot_switch)),
                ("interrupted_bak_slot_switch_pre", bytes(bad_bak_slot_switch_pre)),
                ("post_bak_hdr_with_pre_bak_entries", bytes(bad_bak_hdr_ahead)),
                ("post_pri_hdr_with_pre_pri_entries", bytes(bad_pri_hdr_ahead)),
            ):
                bad_disk = root / f"{bad_name}.img"
                bad_disk.write_bytes(bad_img)
                got_a, got_x, err = hmb._bc.read_active_bootchain_digests(
                    0,
                    disk_path=bad_disk,
                    boot_lun_path=lun_ok,
                    smem_boot_path=smem_ok,
                    xbl_device_path=xbl_a,
                    require_blkdev=False,
                )
                self.assertIsNone(got_a, f"expected fail-closed for {bad_name}")
                self.assertIsNone(got_x, f"expected fail-closed for {bad_name}")
                self.assertIn("ABL GPT binding failed", err)

    def test_validate_devinfo_bytes_guards(self) -> None:
        ok, detail = hmb._bc.validate_devinfo_bytes(make_devinfo(), slot=1)
        self.assertTrue(ok)
        self.assertEqual(detail, "v3.15")

        ok, _ = hmb._bc.validate_devinfo_bytes(make_devinfo(), slot=0)
        self.assertFalse(ok)
        ok, _ = hmb._bc.validate_devinfo_bytes(make_devinfo(slot0=(3, 1 << 2), slot1=(2, 1 << 2)), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb._bc.validate_devinfo_bytes(make_devinfo(slot1=(2, (1 << 2) | (1 << 0))), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb._bc.validate_devinfo_bytes(make_devinfo(major=4, minor=0), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb._bc.validate_devinfo_bytes(make_devinfo(major=3, minor=2), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb._bc.validate_devinfo_bytes(make_devinfo(magic=0x12345678), slot=1)
        self.assertFalse(ok)

        # Pixel 10 Pro Fold (rango / Tensor G5) 8 KiB devinfo v3.19 with trailing DIFR/DIUS TLV records.
        # Matches live hardware header layout: slot 0 = (3, 0x00), slot 1 = (2, 0x0c = active|fastboot_ok).
        rango_hdr = make_devinfo(major=3, minor=19, slot0=(3, 0x00), slot1=(2, 0x0C))
        rango_tail = b"DIFR" + b"\xAB" * (8192 - 128 - 4)
        ok, detail = hmb._bc.validate_devinfo_bytes(rango_hdr + rango_tail, slot=1)
        self.assertTrue(ok)
        self.assertEqual(detail, "v3.19")
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "devinfo.img"
            p.write_bytes(rango_hdr + rango_tail)
            fd = os.open(str(p), os.O_RDWR)
            try:
                self.assertEqual(hmb._bc.mark_devinfo_fd(fd, slot=1, inspect_only=False, label=str(p)), 0)
                # Idempotent re-run must leave buffer byte-identical and return 0.
                self.assertEqual(hmb._bc.mark_devinfo_fd(fd, slot=1, inspect_only=False, label=str(p)), 0)
                inspected = hmb._bc.inspect_devinfo_fd(fd, label=str(p))
            finally:
                os.close(fd)
            after = p.read_bytes()
            self.assertEqual(len(after), 8192)
            # Only byte 0x35 (slot 1 flags) mutates from 0x0c -> 0x0e (DEVINFO_FLAG_SUCCESSFUL).
            self.assertEqual(after[:53], rango_hdr[:53])
            self.assertEqual(after[53], 0x0E)
            self.assertEqual(after[54:128], rango_hdr[54:128])
            self.assertEqual(after[128:], rango_tail)
            self.assertTrue(inspected["valid"])
            self.assertEqual(inspected["active_slot"], 1)
            self.assertTrue(inspected["slots"]["b"]["successful"])
            self.assertTrue(inspected["slots"]["b"]["fastboot_ok"])
            self.assertFalse(inspected["slots"]["a"]["successful"])

        # Bootloader allowlist check for Tensor G5 rango bootloader version string.
        ok, _ = hmb._bc.check_bootloader_allowlist("deepspace-17.4-16433848", "deepspace-17.4-16433848")
        self.assertTrue(ok)
        ok, _ = hmb._bc.check_bootloader_allowlist("deepspace-17.4-16433848", "deepspace-18.0-99999999")
        self.assertFalse(ok)

        # BOOTCTRL_ALLOW_SLOT_SWITCH=0 keeps cross-slot OTA switching disabled while allowing mark-boot-ok.
        self.assertTrue(hmb._bc.slot_switch_allowed("1"))
        self.assertTrue(hmb._bc.slot_switch_allowed(""))
        self.assertFalse(hmb._bc.slot_switch_allowed("0"))
        self.assertFalse(hmb._bc.slot_switch_allowed("bogus"))
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "devinfo.img"
            p.write_bytes(rango_hdr + rango_tail)
            ok_sw, msg_sw = hmb._bc.set_active_slot(
                0,
                backend="devinfo",
                allow_bootloaders="deepspace-17.4-16433848",
                allow_slot_switch="0",
                bootloader="deepspace-17.4-16433848",
                current_slot=1,
                device_path=p,
                require_blkdev=False,
            )
            self.assertFalse(ok_sw)
            self.assertIn("BOOTCTRL_ALLOW_SLOT_SWITCH", msg_sw)
            # devinfo bytes must remain completely untouched
            self.assertEqual(p.read_bytes(), rango_hdr + rango_tail)

        # Confirm rango device.env gates OTA slot switching while enabling devinfo mark-boot-ok
        rango_env = (REPO_ROOT / "devices" / "rango" / "device.env").read_text(encoding="utf-8")
        self.assertIn('BOOTCTRL_BACKEND="devinfo"', rango_env)
        self.assertIn('BOOTCTRL_ALLOW_SLOT_SWITCH="0"', rango_env)

    def test_check_network_ready_default_route_and_virtual_filtering(self) -> None:
        def make_runner(ssh_rc: int, r4: list, r6: list, addr_list: list, addr_rc: int = 0):
            def fake_run(cmd, **kwargs):
                if cmd[0] == "systemctl":
                    return subprocess.CompletedProcess(cmd, ssh_rc)
                if cmd[:3] == ["ip", "-4", "-j"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(r4), stderr="")
                if cmd[:3] == ["ip", "-6", "-j"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(r6), stderr="")
                return subprocess.CompletedProcess(cmd, addr_rc, stdout=json.dumps(addr_list), stderr="")
            return fake_run

        # ssh.service inactive -> not ready
        with mock.patch.object(hmb.subprocess, "run", side_effect=make_runner(3, [{"dev": "wlan0"}], [], ADDR_WLAN0_READY)):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertFalse(ready)
            self.assertIn("ssh.service", reason)

        # Arch ships sshd.service. Keep the same IP and carrier requirements.
        def arch_run(cmd, **kwargs):
            if cmd[0] == "systemctl":
                return subprocess.CompletedProcess(cmd, 0 if cmd[-1] == "sshd.service" else 3)
            return make_runner(0, [{"dev": "wlan0"}], [], ADDR_WLAN0_READY)(cmd, **kwargs)

        with mock.patch.object(hmb.subprocess, "run", side_effect=arch_run):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertTrue(ready)
            self.assertIn("wlan0", reason)

        # ip addr non-zero -> not ready
        with mock.patch.object(hmb.subprocess, "run", side_effect=make_runner(0, [], [], [], addr_rc=1)):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertFalse(ready)
            self.assertIn("ip addr probe failed", reason)

        # docker0 (NO-CARRIER), wg0 (virtual, no default route), tentative/dadfailed IPv6 -> not ready
        with mock.patch.object(hmb.subprocess, "run", side_effect=make_runner(0, [], [], ADDR_DOCKER_AND_TENTATIVE)):
            ready, _ = hmb.check_network_and_ssh_ready()
            self.assertFalse(ready)

        # wlan0 owning default route with LOWER_UP + usable global IP -> ready
        with mock.patch.object(
            hmb.subprocess,
            "run",
            side_effect=make_runner(0, [{"dst": "default", "dev": "wlan0"}], [], ADDR_WLAN0_READY),
        ):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertTrue(ready)
            self.assertIn("wlan0", reason)

        # User bridge `br-lan` (not 12-hex Docker bridge) accepted both with default route and in routerless fallback
        with mock.patch.object(hmb.subprocess, "run", side_effect=make_runner(0, [], [], ADDR_USER_BRIDGE_READY)):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertTrue(ready)
            self.assertIn("br-lan", reason)

    def test_wait_for_network_ready_retries_and_deadline_expiry(self) -> None:
        attempts = [(False, "no IP yet"), (False, "still waiting"), (True, "1 global address(es) active")]
        with (
            mock.patch.object(hmb, "check_network_and_ssh_ready", side_effect=attempts),
            mock.patch.object(hmb.time, "sleep") as mock_sleep,
        ):
            ready, _ = hmb.wait_for_network_and_ssh_ready(10)
            self.assertTrue(ready)
            self.assertEqual(mock_sleep.call_count, 2)

        # Non-zero wait_seconds expires past deadline cleanly
        clock = iter([100.0, 101.0, 102.0, 106.0])
        with (
            mock.patch.object(hmb.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(hmb, "check_network_and_ssh_ready", return_value=(False, "offline")),
            mock.patch.object(hmb.time, "sleep") as mock_sleep,
        ):
            ready, reason = hmb.wait_for_network_and_ssh_ready(5)
            self.assertFalse(ready)
            self.assertEqual(reason, "offline")
            self.assertEqual(mock_sleep.call_count, 2)

    def test_main_exit_codes_and_wait_skip_modes(self) -> None:
        base_cfg = {
            "BOOTCTRL_BACKEND": "devinfo",
            "BOOT_DEVICE": "14700000.ufs",
            "BOOTCTRL_ALLOW_BOOTLOADERS": "slider-17.0-15681480",
        }
        # Deferred offline returns EXIT_DEFERRED (75)
        with (
            mock.patch.object(hmb._bc, "read_config", return_value=base_cfg),
            mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_b"),
            mock.patch.object(hmb._bc, "read_bootloader_version_detailed", return_value=("slider-17.0-15681480", "ok")),
            mock.patch.object(hmb, "wait_for_network_and_ssh_ready", return_value=(False, "offline")),
        ):
            self.assertEqual(hmb.main(["--wait-seconds", "1"]), hmb.EXIT_DEFERRED)

        # Unverified bootloader returns permanent error (1) without waiting for network
        with (
            mock.patch.object(hmb._bc, "read_config", return_value=base_cfg),
            mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_b"),
            mock.patch.object(hmb._bc, "read_bootloader_version_detailed", return_value=("slider-99.0-unverified", "ok")),
            mock.patch.object(hmb, "wait_for_network_and_ssh_ready") as mock_wait,
        ):
            self.assertEqual(hmb.main([]), 1)
            mock_wait.assert_not_called()

        # --inspect, --force-offline, and backend=none all skip wait_for_network_and_ssh_ready
        for argv, backend in (
            (["--inspect"], "devinfo"),
            (["--force-offline"], "devinfo"),
            ([], "none"),
        ):
            cfg = dict(base_cfg, BOOTCTRL_BACKEND=backend)
            with (
                mock.patch.object(hmb._bc, "read_config", return_value=cfg),
                mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_b"),
                mock.patch.object(hmb._bc, "read_bootloader_version_detailed", return_value=("slider-17.0-15681480", "ok")),
                mock.patch.object(hmb, "wait_for_network_and_ssh_ready") as mock_wait,
                mock.patch.object(hmb._bc, "mark_devinfo", return_value=0),
                mock.patch.object(hmb, "_sync_apt_pins_best_effort"),
            ):
                self.assertEqual(hmb.main(argv), 0)
                mock_wait.assert_not_called()

    def test_boundary_c_preserve_target_successful_recovery_bugs_181_182(self) -> None:
        """BUG181 & BUG182: Boundary C crash after set_active_slot(..., preserve_target_successful=True) recovers cleanly."""
        ssz = 4096
        total_sectors = 128
        last_lba = total_sectors - 1
        arr_size = 16 * 128
        pri_arr_off = 2 * ssz
        bak_arr_off = (last_lba - 1) * ssz
        pri_hdr_off = 1 * ssz
        bak_hdr_off = last_lba * ssz

        abl_a_bytes, sha_a = make_fake_abl_elf(b"SONY-ABL-U205-ROLLBACK", elf64=False, pad_to=8192)
        abl_b_bytes, _ = make_fake_abl_elf(b"SONY-ABL-U206-STOCK", elf64=False, pad_to=8192)
        xbl_a_bytes, xbl_sha_a = make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3")

        # Pre-rollback state: booted on slot b (active_slot=1); slot a was already successful=1.
        pre_disk = make_fake_qcom_gpt_disk(
            sector_size=ssz,
            total_sectors=total_sectors,
            active_slot=1,
            abl_a_bytes=abl_a_bytes,
            abl_b_bytes=abl_b_bytes,
            boot_a_successful=True,
        )
        # Perform a real set_active_slot(0, preserve_target_successful=True) on a copy to get exact post_disk.
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            post_path = root / "post.img"
            post_path.write_bytes(pre_disk)
            ok_sw, msg_sw = hmb._bc.set_active_slot(
                0,
                backend="gpt-ab",
                allow_bootloaders="u205",
                bootloader="u205",
                current_slot=1,
                device_path=post_path,
                require_blkdev=False,
                preserve_target_successful=True,
            )
            self.assertTrue(ok_sw, msg_sw)
            post_disk = post_path.read_bytes()

            # Build Boundary C crash snapshots where backup holds post_disk (boot_a active + successful=1!)
            # and primary is still pre_disk (or torn mid-write):
            cut_after_w2 = bytearray(pre_disk)
            cut_after_w2[bak_arr_off : bak_arr_off + arr_size] = post_disk[bak_arr_off : bak_arr_off + arr_size]
            cut_after_w2[bak_hdr_off : bak_hdr_off + ssz] = post_disk[bak_hdr_off : bak_hdr_off + ssz]

            cut_after_w3 = bytearray(cut_after_w2)
            cut_after_w3[pri_arr_off : pri_arr_off + arr_size] = post_disk[pri_arr_off : pri_arr_off + arr_size]

            cut_during_w4 = bytearray(cut_after_w3)
            cut_during_w4[pri_hdr_off : pri_hdr_off + ssz] = b"\x00" * ssz

            # Update abl_a/abl_b GUIDs to slot a active on a second fixture for BUG181 bootchain digest gate:
            lun_ok = root / "boot_lun_enabled"
            lun_ok.write_text("0x00000001\n", encoding="utf-8")
            smem_ok = root / "smem_boot_name"
            smem_ok.write_text("00:BOOT.MXF.2.0-01078-WAIPIO-1.90341.3\n", encoding="utf-8")
            xbl_a = root / "xbl_a.img"
            xbl_a.write_bytes(xbl_a_bytes)

            for name, raw_img in (
                ("boundary_c_after_w2", bytes(cut_after_w2)),
                ("boundary_c_after_w3", bytes(cut_after_w3)),
                ("boundary_c_during_w4", bytes(cut_during_w4)),
            ):
                disk = root / f"{name}.img"
                disk.write_bytes(raw_img)

                # BUG181: both primary+backup divergence (cut_after_w2) and single-copy partner verification
                # (cut_after_w3 / cut_during_w4) must accept Boundary C with target successful=1!
                fd_ro = os.open(str(disk), os.O_RDONLY)
                try:
                    pri_v, _ = hmb._bc._validate_gpt_copy(fd_ro, is_primary=True, sector_size=ssz, total_sectors=total_sectors)
                    bak_v, _ = hmb._bc._validate_gpt_copy(fd_ro, is_primary=False, sector_size=ssz, total_sectors=total_sectors)
                    self.assertIsNotNone(bak_v)
                    assert bak_v is not None
                    if pri_v is not None:
                        div_kind, div_err = hmb._bc._classify_gpt_ab_divergence(pri_v, bak_v)
                        self.assertEqual(div_kind, "set_active_slot", f"BUG181 divergence failed for {name}: {div_err}")
                    else:
                        ok_bc, err_bc = hmb._bc._verify_interrupted_gpt_ab_partner(
                            fd_ro,
                            valid_copy=bak_v,
                            valid_is_primary=False,
                            slot_idx=0,
                            sector_size=ssz,
                            total_sectors=total_sectors,
                            disk_path=disk,
                        )
                        self.assertTrue(ok_bc, f"BUG181 failed for {name}: {err_bc}")
                finally:
                    os.close(fd_ro)

                # BUG182: mark_gpt_ab_fd must repair primary GPT cleanly even when target already has successful=1
                fd_rw = os.open(str(disk), os.O_RDWR)
                try:
                    rc = hmb._bc.mark_gpt_ab_fd(fd_rw, slot=0, inspect_only=False, sector_size=ssz, label=str(disk))
                    self.assertEqual(rc, 0, f"BUG182 mark_gpt_ab_fd failed for {name}")
                    pri_post, pri_err = hmb._bc._validate_gpt_copy(fd_rw, is_primary=True, sector_size=ssz, total_sectors=total_sectors)
                    bak_post, bak_err = hmb._bc._validate_gpt_copy(fd_rw, is_primary=False, sector_size=ssz, total_sectors=total_sectors)
                    self.assertIsNotNone(pri_post, pri_err)
                    self.assertIsNotNone(bak_post, bak_err)
                    assert pri_post is not None and bak_post is not None
                    self.assertEqual(pri_post["entries"], bak_post["entries"])
                    slots_post, active_post = hmb._bc._extract_gpt_slots(pri_post)
                    self.assertEqual(active_post, [0])
                    self.assertTrue(slots_post["a"]["successful"])
                finally:
                    os.close(fd_rw)

    def test_mark_bcb_fd_validates_active_bootable_slot_bug184(self) -> None:
        """BUG184: mark_bcb_fd must reject inactive, priority=0, or unbootable slots before mutating BCB."""
        def _build_bcb(slot0: tuple[int, int, int], slot1: tuple[int, int, int], suffix: str = "_a") -> bytes:
            disk = bytearray(4096)
            raw = bytearray(hmb._bc.BCB_SIZE)
            raw[0:4] = suffix.encode("ascii").ljust(4, b"\x00")
            struct.pack_into("<I", raw, 4, hmb._bc.BOOT_CTRL_MAGIC)
            raw[8] = hmb._bc.BOOT_CTRL_VERSION
            raw[9] = 2
            for idx, (prio, tries, ok_flag) in enumerate((slot0, slot1)):
                raw[12 + idx * 2] = (prio & 0x0F) | ((tries & 0x07) << 4) | (0x80 if ok_flag else 0)
            struct.pack_into("<I", raw, 28, zlib.crc32(raw[:28]) & 0xFFFFFFFF)
            disk[hmb._bc.BCB_OFFSET : hmb._bc.BCB_OFFSET + hmb._bc.BCB_SIZE] = raw
            return bytes(disk)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # 1. Active slot mismatch (slot b active, caller tries to mark slot 0)
            for label, raw_disk, slot in (
                ("inactive_slot", _build_bcb((14, 3, 0), (15, 3, 0), suffix="_b"), 0),
                ("zero_priority", _build_bcb((0, 3, 0), (0, 0, 0), suffix="_a"), 0),
                ("unbootable_no_tries_not_ok", _build_bcb((15, 0, 0), (14, 3, 1), suffix="_a"), 0),
            ):
                p = root / f"{label}.img"
                p.write_bytes(raw_disk)
                fd = os.open(str(p), os.O_RDWR)
                try:
                    rc = hmb._bc.mark_bcb_fd(fd, slot=slot, inspect_only=False, label=str(p))
                    self.assertEqual(rc, 1, f"expected mark_bcb_fd rejection for {label}")
                finally:
                    os.close(fd)
                self.assertEqual(p.read_bytes(), raw_disk, f"BCB disk mutated on rejected {label}")

            # 2. Valid active bootable slot (prio=15, tries=3, ok=0) -> marks successful=1 cleanly
            ok_path = root / "valid_bcb.img"
            ok_path.write_bytes(_build_bcb((15, 3, 0), (14, 3, 1), suffix="_a"))
            fd = os.open(str(ok_path), os.O_RDWR)
            try:
                self.assertEqual(hmb._bc.mark_bcb_fd(fd, slot=0, inspect_only=False, label=str(ok_path)), 0)
                insp = hmb._bc.inspect_bcb_fd(fd, label=str(ok_path))
                self.assertTrue(insp["valid"])
                self.assertEqual(insp["active_slot"], 0)
                self.assertTrue(insp["slots"]["a"]["successful"])
            finally:
                os.close(fd)

    def test_set_active_slot_resolves_bootchain_when_current_slot_omitted_bug185(self) -> None:
        """BUG185: set_active_slot(current_slot=None) with absent bootloader still runs bootchain digest gate."""
        abl_a, sha_a = make_fake_abl_elf(b"SONY-ABL-BUG185-A", elf64=False, pad_to=8192)
        abl_b, _ = make_fake_abl_elf(b"SONY-ABL-BUG185-B", elf64=False, pad_to=8192)
        _, xbl_sha_a = make_fake_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3")

        with tempfile.TemporaryDirectory() as td:
            disk = pathlib.Path(td) / "gpt.img"
            disk.write_bytes(make_fake_qcom_gpt_disk(active_slot=0, abl_a_bytes=abl_a, abl_b_bytes=abl_b))
            with (
                mock.patch.object(hmb._bc, "read_bootloader_version_detailed", return_value=(None, "absent")),
                mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_a"),
                mock.patch.object(
                    hmb._bc, "read_active_bootchain_digests", return_value=(sha_a, xbl_sha_a, "verified")
                ) as mock_bc,
            ):
                ok, msg = hmb._bc.set_active_slot(
                    1,
                    backend="gpt-ab",
                    allow_bootloaders="u205",
                    allow_abl_sha256=sha_a,
                    allow_xbl_sha256=xbl_sha_a,
                    current_slot=None,
                    device_path=disk,
                    require_blkdev=False,
                )
            self.assertTrue(ok, msg)
            mock_bc.assert_called_once()
            self.assertEqual(mock_bc.call_args.args[0], 0)

    def test_mark_boot_ok_delegates_reconcile_pending_and_warns_on_error(self) -> None:
        """F0702 / BUG263 / F0408: mark-boot-ok delegates pending-update reconciliation to boot-ctl and logs WARN on failure."""
        base_cfg = {
            "BOOTCTRL_BACKEND": "devinfo",
            "BOOT_DEVICE": "14700000.ufs",
            "BOOTCTRL_ALLOW_BOOTLOADERS": "slider-17.0-15681480",
        }
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            (state_dir / "pending-update.json").write_text('{"policy":"inactive-ab"}\n', encoding="utf-8")
            stderr_buf = mock.MagicMock()
            with (
                mock.patch.object(hmb, "STATE_DIR", state_dir),
                mock.patch.object(hmb._bc, "read_config", return_value=base_cfg),
                mock.patch.object(hmb._bc, "read_slot_suffix", return_value="_b"),
                mock.patch.object(hmb._bc, "read_bootloader_version_detailed", return_value=("slider-17.0-15681480", "ok")),
                mock.patch.object(hmb._bc, "mark_devinfo", return_value=0),
                mock.patch.object(hmb, "_sync_apt_pins_best_effort"),
                mock.patch.object(hmb, "_find_boot_ctl", return_value="/usr/sbin/boot-ctl"),
                mock.patch.object(hmb.subprocess, "run", side_effect=OSError("EIO simulated")) as mock_run,
                mock.patch("sys.stderr", stderr_buf),
            ):
                rc = hmb.main(["--force-offline"])
            self.assertEqual(rc, 0)
            mock_run.assert_called_once()
            self.assertEqual(
                mock_run.call_args.args[0],
                ["/usr/sbin/boot-ctl", "reconcile-pending", "--slot", "b"],
            )
            printed = "".join(call.args[0] for call in stderr_buf.write.call_args_list)
            self.assertIn("WARN: boot-ctl reconcile-pending skipped", printed)


if __name__ == "__main__":
    unittest.main()
