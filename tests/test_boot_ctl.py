#!/usr/bin/env python3
"""Unit & fault-injection tests for boot-ctl, headless_apt_migrate, and native .deb builders."""

from __future__ import annotations

import base64
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import unittest.mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_module(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


boot_ctl = _load_module("headless_boot_ctl", REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "boot-ctl")
apt_migrate = _load_module("headless_apt_migrate", REPO_ROOT / "packages" / "migrate" / "headless_apt_migrate.py")


def _make_cpio_newc(files: dict[str, bytes]) -> bytes:
    """Build a minimal valid SVR4 newc CPIO archive (gzip-compressed)."""
    out = bytearray()

    def _entry(name: str, data: bytes, mode: int, ino: int) -> None:
        name_b = name.encode("ascii") + b"\x00"
        hdr = (
            f"070701{ino:08x}{mode:08x}{0:08x}{0:08x}{1:08x}{0:08x}"
            f"{len(data):08x}{0:08x}{0:08x}{0:08x}{0:08x}{len(name_b):08x}{0:08x}"
        ).encode("ascii")
        out.extend(hdr)
        out.extend(name_b)
        while len(out) % 4:
            out.append(0)
        out.extend(data)
        while len(out) % 4:
            out.append(0)

    for idx, (fname, fdata) in enumerate(files.items(), start=1):
        _entry(fname, fdata, 0o100755, idx)
    _entry("TRAILER!!!", b"", 0, 0)
    return gzip.compress(bytes(out))


def _make_minimal_boot_v4(
    kernel_bytes: bytes = b"KERN",
    ramdisk_bytes: bytes | None = None,
    cmdline: str = "",
    kver: str | None = "6.1.140-headless",
) -> bytes:
    """Build a minimal valid Android Boot Header v4 image with a headless-phone Stage 1 ramdisk."""
    if ramdisk_bytes is None:
        rd_files = {
            "init": b"#!/bin/sh\n# headless-phone Stage 1 initramfs\n# headless.root_part=userdata\nexec switch_root /mnt /sbin/init\n",
        }
        if kver:
            rd_files["etc/headless-kver"] = (kver + "\n").encode("ascii")
        ramdisk_bytes = _make_cpio_newc(rd_files)
    hdr_size = 1584
    hdr = bytearray(4096)
    hdr[0:8] = b"ANDROID!"
    struct.pack_into("<I", hdr, 8, len(kernel_bytes))
    struct.pack_into("<I", hdr, 12, len(ramdisk_bytes))
    struct.pack_into("<I", hdr, 16, 0)
    struct.pack_into("<I", hdr, 20, hdr_size)
    struct.pack_into("<I", hdr, 40, 4)  # header_version = 4
    cmd_b = cmdline.encode("ascii")[:1535]
    hdr[44 : 44 + len(cmd_b)] = cmd_b
    k_padded = kernel_bytes + b"\x00" * ((4096 - (len(kernel_bytes) % 4096)) % 4096)
    r_padded = ramdisk_bytes + b"\x00" * ((4096 - (len(ramdisk_bytes) % 4096)) % 4096) if ramdisk_bytes else b""
    return bytes(hdr) + k_padded + r_padded


def _make_minimal_vendor_boot_v4(cmdline: str = "console=tty0", ramdisk: bytes = b"") -> bytes:
    """Build a minimal valid Android vendor_boot Header v4 image (with valid base FDT DTB)."""
    page = 4096
    dtb = _make_minimal_fdt()
    hdr = bytearray(page)
    hdr[0:8] = b"VNDRBOOT"
    struct.pack_into("<I", hdr, 8, 4)  # header_version = 4
    struct.pack_into("<I", hdr, 12, page)
    struct.pack_into("<I", hdr, 24, len(ramdisk))
    cmd_b = cmdline.encode("ascii")[:2047]
    hdr[28 : 28 + len(cmd_b)] = cmd_b
    entry_size = 108
    table_size = entry_size if ramdisk else 0
    table_num = 1 if ramdisk else 0
    struct.pack_into("<IIQ4I", hdr, 2096, 2128, len(dtb), 0x11F00000, table_size, table_num, entry_size, 0)
    r_padded = ramdisk + b"\x00" * ((page - (len(ramdisk) % page)) % page) if ramdisk else b""
    d_padded = dtb + b"\x00" * ((page - (len(dtb) % page)) % page)
    if ramdisk:
        table = bytearray(entry_size)
        struct.pack_into("<3I", table, 0, len(ramdisk), 0, 3)
        table[12:44] = b"dlkm".ljust(32, b"\x00")
        t_padded = bytes(table) + b"\x00" * ((page - (len(table) % page)) % page)
    else:
        t_padded = b""
    return bytes(hdr) + r_padded + d_padded + t_padded


def _make_minimal_fdt() -> bytes:
    """Return a real dtc-compiled minimal valid Flattened Device Tree (FDT) blob."""
    return bytes.fromhex(
        "d00dfeed00000048000000380000004800000028000000110000001000000000"
        "0000000000000010000000000000000000000000000000000000000100000000"
        "0000000200000009"
    )


def _make_minimal_dtbo() -> bytes:
    """Build a minimal valid Android DTBO table with 1 valid FDT entry."""
    fdt = _make_minimal_fdt()
    hdr_size = 32
    entry_size = 32
    dt_offset = hdr_size + entry_size
    total_size = dt_offset + len(fdt)
    table_hdr = struct.pack(">IIIIIIII", 0xD7B7AB1E, total_size, hdr_size, entry_size, 1, hdr_size, 4096, 0)
    entry = struct.pack(">IIIIIIII", len(fdt), dt_offset, 0, 0, 0, 0, 0, 0)
    return table_hdr + entry + fdt


def _make_vbmeta(flags: int = 2) -> bytes:
    """Build a minimal valid AVB0 vbmeta header (flags=2 -> verification_disabled)."""
    buf = bytearray(256)
    buf[0:4] = b"AVB0"
    struct.pack_into(">II", buf, 4, 1, 0)
    struct.pack_into(">I", buf, 120, flags)
    return bytes(buf)


def _setup_synthetic_phone(
    base: pathlib.Path,
    *,
    device: str = "raven",
    running_kver: str = "6.1.140-headless",
    active_slot: str = "a",
    battery_cap: int = 80,
    battery_uv: int = 4_100_000,
    bootctrl_backend: str = "none",
    bootloader: str = "slider-17.0-15681480",
    allow_bootloaders: str = "slider-17.0-15681480",
) -> tuple[boot_ctl.BootContext, dict[str, pathlib.Path]]:
    root = base / "root"
    sysfs = base / "sys"
    proc = base / "proc"
    dev = base / "dev"
    state = base / "state"
    mods = root / "lib" / "modules"
    boot_store = root / "usr" / "lib" / "headless-phone" / "boot"
    for d in (
        root / "etc" / "headless-phone",
        root / "var" / "run",
        sysfs / "class" / "power_supply" / "battery",
        proc,
        dev,
        state,
        mods / running_kver,
        boot_store,
    ):
        d.mkdir(parents=True, exist_ok=True)

    (root / "etc" / "headless-phone" / "device").write_text(f"{device}\n", encoding="utf-8")
    (root / "etc" / "headless-phone" / "device.conf").write_text(
        f"DEVICE_CODENAME={device}\nDEVICE_NAME=Test {device}\nDEVICE_SOC=gs101\n"
        f"BOOT_HEADER_VERSION=4\nHAS_INIT_BOOT=0\nHAS_VENDOR_BOOT=1\nHAS_VENDOR_KERNEL_BOOT=0\n"
        f"HAS_DTBO=1\nAVB_HASH_FOOTER=0\nIS_AB_DEVICE=1\n",
        encoding="utf-8",
    )
    (root / "etc" / "headless-phone" / "bootctrl.conf").write_text(
        f"BOOTCTRL_BACKEND={bootctrl_backend}\n"
        f"BOOTCTRL_ALLOW_BOOTLOADERS={allow_bootloaders}\n"
        f"BOOTCTRL_ALLOW_SLOT_SWITCH=1\n",
        encoding="utf-8",
    )
    (proc / "cmdline").write_text(
        f"androidboot.slot_suffix=_{active_slot} androidboot.bootloader={bootloader}\n",
        encoding="utf-8",
    )
    (proc / "sys" / "kernel" / "random").mkdir(parents=True, exist_ok=True)
    (proc / "sys" / "kernel" / "random" / "boot_id").write_text(
        "11111111-1111-4111-8111-111111111111\n",
        encoding="utf-8",
    )
    (sysfs / "class" / "power_supply" / "battery" / "type").write_text("Battery\n", encoding="utf-8")
    (sysfs / "class" / "power_supply" / "battery" / "present").write_text("1\n", encoding="utf-8")
    (sysfs / "class" / "power_supply" / "battery" / "capacity").write_text(f"{battery_cap}\n", encoding="utf-8")
    (sysfs / "class" / "power_supply" / "battery" / "voltage_now").write_text(f"{battery_uv}\n", encoding="utf-8")
    (sysfs / "class" / "power_supply" / "battery" / "status").write_text("Charging\n", encoding="utf-8")
    (mods / running_kver / "modules.dep").write_text("", encoding="utf-8")

    part_dir = base / "parts"
    part_dir.mkdir(exist_ok=True)
    part_map: dict[str, pathlib.Path] = {}
    for slot in ("a", "b"):
        for pname, size in (("boot", 65536), ("vendor_boot", 65536), ("dtbo", 16384), ("vbmeta", 4096)):
            p = part_dir / f"{pname}_{slot}.bin"
            data = bytearray(size)
            if pname == "vbmeta":
                vb = _make_vbmeta(flags=2)
                data[: len(vb)] = vb
            p.write_bytes(bytes(data))
            part_map[f"{pname}_{slot}"] = p

    ctx = boot_ctl.BootContext(
        root_dir=root,
        sysfs_dir=sysfs,
        proc_dir=proc,
        dev_dir=dev,
        state_dir=state,
        modules_dir=mods,
        boot_store_dir=boot_store,
        require_root=False,
        require_blkdev=False,
        running_kver=running_kver,
        part_map=part_map,
    )
    return ctx, part_map


def _write_boot_dir(
    dest: pathlib.Path,
    *,
    device: str = "raven",
    kver: str = "6.1.145-headless",
    kernel_payload: bytes = b"NEWKERNEL-V2",
    cmdline: str = "console=tty0",
    shell_mode: int = 0,
    include_modules_tar: bool = False,
) -> pathlib.Path:
    dest.mkdir(parents=True, exist_ok=True)
    boot_bytes = _make_minimal_boot_v4(
        kernel_bytes=kernel_payload,
        cmdline="headless.root_part=userdata" + (" headless.shell=1" if shell_mode else ""),
        kver=kver,
    )
    vb_rd = (
        _make_cpio_newc(
            {
                "lib/modules/modules.boot": b"ufs-exynos-gs.ko\n",
                f"lib/modules/{kver}/modules.dep": b"ufs-exynos-gs.ko:\n",
                f"lib/modules/{kver}/ufs-exynos-gs.ko": b"SYNTHETIC-KO",
            }
        )
        if device in ("raven", "oriole", "rango")
        else b""
    )
    vb_bytes = _make_minimal_vendor_boot_v4(cmdline=cmdline, ramdisk=vb_rd)
    dtbo_bytes = _make_minimal_dtbo()

    (dest / "boot.img").write_bytes(boot_bytes)
    (dest / "vendor_boot.img").write_bytes(vb_bytes)
    (dest / "dtbo.img").write_bytes(dtbo_bytes)
    manifest = {
        "schema_version": 1,
        "device": device,
        "kernel_release": kver,
        "boot_header_version": 4,
        "ramdisk_compression": "gzip",
        "shell_mode": shell_mode,
        "images": [
            {"partition": "boot", "file": "boot.img", "size": len(boot_bytes)},
            {"partition": "vendor_boot", "file": "vendor_boot.img", "size": len(vb_bytes)},
            {"partition": "dtbo", "file": "dtbo.img", "size": len(dtbo_bytes)},
        ],
    }
    (dest / "boot-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    files_to_hash = ["boot.img", "vendor_boot.img", "dtbo.img", "boot-manifest.json"]
    if include_modules_tar:
        mod_tar = dest / f"modules-{kver}.tar.zst"
        with tempfile.TemporaryDirectory() as td:
            mroot = pathlib.Path(td) / "lib" / "modules" / kver
            mroot.mkdir(parents=True)
            (mroot / "modules.dep").write_text("# synthetic\n", encoding="utf-8")
            subprocess.run(["tar", "--zstd", "-cf", str(mod_tar), "-C", td, "lib"], check=True)
        files_to_hash.append(mod_tar.name)

    sums = [f"{hashlib.sha256((dest / fn).read_bytes()).hexdigest()}  {fn}\n" for fn in files_to_hash]
    (dest / "SHA256SUMS.txt").write_text("".join(sums), encoding="utf-8")
    return dest


class BootCtlTests(unittest.TestCase):
    def test_same_slot_flash_skip_if_matching_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, parts = _setup_synthetic_phone(base, running_kver="6.1.140-headless")
            orig_boot_a = b"ORIG-BOOT-A" + b"\x00" * (65536 - 11)
            parts["boot_a"].write_bytes(orig_boot_a)

            new_kver = "6.1.145-headless"
            (ctx.modules_dir / new_kver).mkdir(parents=True)
            (ctx.modules_dir / new_kver / "modules.dep").write_text("", encoding="utf-8")
            bdir = _write_boot_dir(ctx.boot_store_dir / new_kver, kver=new_kver)

            # 1. Flash same-slot and touch /var/run/reboot-required
            rc = boot_ctl.main(
                ["flash", "--boot-dir", str(bdir), "--touch-reboot-required", "--pkg-name", "headless-phone-kernel-raven-6.1.145-headless"],
                ctx=ctx,
            )
            self.assertEqual(rc, 0)
            self.assertTrue((ctx.root_dir / "var" / "run" / "reboot-required").is_file())
            self.assertIn(
                "headless-phone-kernel-raven-6.1.145-headless",
                (ctx.root_dir / "var" / "run" / "reboot-required.pkgs").read_text(encoding="utf-8"),
            )
            boot_img = (bdir / "boot.img").read_bytes()
            self.assertEqual(parts["boot_a"].read_bytes()[: len(boot_img)], boot_img)
            self.assertEqual(len(boot_ctl.list_backups(ctx)), 1)

            # 2. Idempotent --skip-if-matching after rebooting into new_kver when partitions match
            (ctx.root_dir / "var" / "run" / "reboot-required").unlink()
            ctx.running_kver = new_kver
            ctx.boot_id = "22222222-2222-4222-8222-222222222222"
            rc2 = boot_ctl.main(
                ["flash", "--boot-dir", str(bdir), "--skip-if-matching", "--touch-reboot-required"],
                ctx=ctx,
            )
            self.assertEqual(rc2, 0)
            self.assertFalse((ctx.root_dir / "var" / "run" / "reboot-required").exists())
            self.assertEqual(len(boot_ctl.list_backups(ctx)), 1)

            # 3. Rollback restores original boot_a byte-for-byte
            rc3 = boot_ctl.main(["rollback"], ctx=ctx)
            self.assertEqual(rc3, 0)
            self.assertEqual(parts["boot_a"].read_bytes(), orig_boot_a)

    def test_inactive_ab_flash_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, parts = _setup_synthetic_phone(
                base,
                running_kver="6.1.140-headless",
                active_slot="a",
                bootctrl_backend="devinfo",
            )
            # Populate synthetic Pixel devinfo (slot a active+successful, slot b successful)
            # plus Pixel GS101 UFS boot_lun_enabled (1 = Boot LUN A / slot a).
            devinfo_path = base / "parts" / "devinfo.bin"
            buf = bytearray(boot_ctl.bootctrl.DEVINFO_SIZE)
            struct.pack_into("<IHH", buf, 0, boot_ctl.bootctrl.DEVINFO_MAGIC, 3, 15)
            buf[48], buf[49] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_ACTIVE | boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            buf[52], buf[53] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            devinfo_path.write_bytes(bytes(buf))
            ctx.bootctrl_device_path = devinfo_path

            lun_path = ctx.sysfs_dir / "devices" / "platform" / "14700000.ufs" / "pixel" / "boot_lun_enabled"
            lun_path.parent.mkdir(parents=True, exist_ok=True)
            lun_path.write_text("1\n", encoding="utf-8")
            ctx.boot_lun_path = lun_path

            # Populate both slots with valid headless-phone boot images so slot classification
            # and module checks succeed honestly.
            orig_a_boot = _make_minimal_boot_v4(kernel_bytes=b"ACTIVE-SLOT-A-BOOT", cmdline="headless.root_part=userdata", kver="6.1.140-headless")
            orig_boot_a = orig_a_boot + b"\x00" * (65536 - len(orig_a_boot))
            parts["boot_a"].write_bytes(orig_boot_a)
            old_b_boot = _make_minimal_boot_v4(kernel_bytes=b"OLD-SLOT-B", cmdline="headless.root_part=userdata", kver="6.1.135-headless")
            old_b_vb = _make_minimal_vendor_boot_v4(cmdline="headless.root_part=userdata")
            old_b_dtbo = _make_minimal_dtbo()
            parts["boot_b"].write_bytes(old_b_boot + b"\x00" * (65536 - len(old_b_boot)))
            parts["vendor_boot_b"].write_bytes(old_b_vb + b"\x00" * (65536 - len(old_b_vb)))
            parts["dtbo_b"].write_bytes(old_b_dtbo + b"\x00" * (16384 - len(old_b_dtbo)))

            (ctx.root_dir / "etc" / "apt" / "apt.conf.d").mkdir(parents=True, exist_ok=True)
            new_kver = "6.1.145-headless"
            (ctx.modules_dir / new_kver).mkdir(parents=True)
            (ctx.modules_dir / new_kver / "modules.dep").write_text("", encoding="utf-8")
            bdir = _write_boot_dir(ctx.boot_store_dir / new_kver, kver=new_kver)

            rc = boot_ctl.main(
                ["flash", "--boot-dir", str(bdir), "--slot-policy", "inactive-ab", "--touch-reboot-required"],
                ctx=ctx,
            )
            self.assertEqual(rc, 0)
            # Active slot a untouched; inactive slot b received new boot.img and became next-boot slot + LUN 2
            self.assertEqual(parts["boot_a"].read_bytes(), orig_boot_a)
            boot_img = (bdir / "boot.img").read_bytes()
            self.assertEqual(parts["boot_b"].read_bytes()[: len(boot_img)], boot_img)
            after = boot_ctl.bootctrl.inspect(
                "devinfo", device_path=devinfo_path, boot_lun_path=lun_path, require_blkdev=False
            )
            self.assertEqual(after["active_slot"], 1)
            self.assertEqual(lun_path.read_text(encoding="utf-8").strip(), "2")
            # APT NeverAutoRemove pins both running (6.1.140) and pending target (6.1.145)
            pin_file = ctx.root_dir / "etc" / "apt" / "apt.conf.d" / "01autoremove-headless-kernels"
            pin_txt = pin_file.read_text(encoding="utf-8")
            self.assertIn(r"6\.1\.140-headless", pin_txt)
            self.assertIn(r"6\.1\.145-headless", pin_txt)

            # Rollback cancels pending switch back to a (slot 0) and UFS LUN back to 1
            rc_rb = boot_ctl.main(["rollback"], ctx=ctx)
            self.assertEqual(rc_rb, 0)
            restored = boot_ctl.bootctrl.inspect(
                "devinfo", device_path=devinfo_path, boot_lun_path=lun_path, require_blkdev=False
            )
            self.assertEqual(restored["active_slot"], 0)
            self.assertEqual(lun_path.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(parts["boot_a"].read_bytes(), orig_boot_a)
            # Repeating rollback after already rolled back must fail cleanly
            self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 1)

    def test_battery_gate_and_poweroff_sentinel_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, _parts = _setup_synthetic_phone(base, battery_cap=8)
            new_kver = "6.1.145-headless"
            (ctx.modules_dir / new_kver).mkdir(parents=True)
            (ctx.modules_dir / new_kver / "modules.dep").write_text("", encoding="utf-8")
            bdir = _write_boot_dir(ctx.boot_store_dir / new_kver, kver=new_kver)

            # Low battery blocks flash (with exact battery error, not boot-image error)
            args = boot_ctl.build_parser().parse_args(["flash", "--boot-dir", str(bdir)])
            args.json = False
            with self.assertRaises(boot_ctl.BootCtlError) as cm_bat:
                boot_ctl.cmd_flash(ctx, args)
            self.assertIn("battery", str(cm_bat.exception).lower())

            # Healthy battery + poweroff-pending sentinel blocks critical write
            (ctx.sysfs_dir / "class" / "power_supply" / "battery" / "capacity").write_text("90\n", encoding="utf-8")
            sentinel = ctx.root_dir / "run" / "headless-phone" / "poweroff-pending"
            sentinel.parent.mkdir(parents=True, exist_ok=True)
            sentinel.write_text("pending\n", encoding="utf-8")
            with self.assertRaises(boot_ctl.BootCtlError) as cm_pwr:
                boot_ctl.cmd_flash(ctx, args)
            self.assertIn("poweroff", str(cm_pwr.exception).lower())

    def test_same_slot_auto_restore_on_mid_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, parts = _setup_synthetic_phone(base)
            orig_boot_a = b"SAFE-PREVIOUS-BOOT" + b"\x00" * (65536 - 18)
            orig_vb_a = b"SAFE-PREVIOUS-VBOOT" + b"\x00" * (65536 - 19)
            parts["boot_a"].write_bytes(orig_boot_a)
            parts["vendor_boot_a"].write_bytes(orig_vb_a)

            new_kver = "6.1.145-headless"
            (ctx.modules_dir / new_kver).mkdir(parents=True)
            (ctx.modules_dir / new_kver / "modules.dep").write_text("", encoding="utf-8")
            bdir = _write_boot_dir(ctx.boot_store_dir / new_kver, kver=new_kver)

            def _corrupt_then_fail_on_vendor_boot(part_path: pathlib.Path, _off: int, _n: int) -> None:
                if part_path.name == "vendor_boot_a.bin":
                    # Simulate a partial/corrupted flash write before an I/O or read-back error.
                    with part_path.open("r+b") as fp:
                        fp.write(b"HALF-WRITTEN-CORRUPT-DATA")
                    raise boot_ctl.PartitionWriteError("simulated mid-write I/O error on vendor_boot")

            args = boot_ctl.build_parser().parse_args(
                [
                    "flash",
                    "--boot-dir",
                    str(bdir),
                    "--record-pending-on-fail",
                    "--touch-reboot-required",
                    "--skip-if-matching",
                ]
            )
            args.json = False
            with self.assertRaises(boot_ctl.BootCtlError) as cm:
                boot_ctl.cmd_flash(ctx, args, write_hook=_corrupt_then_fail_on_vendor_boot)
            self.assertIn("previous slot restored cleanly", str(cm.exception))
            # BOTH the previously written boot_a AND the mid-write corrupted vendor_boot_a MUST be restored!
            self.assertEqual(parts["boot_a"].read_bytes(), orig_boot_a)
            self.assertEqual(parts["vendor_boot_a"].read_bytes(), orig_vb_a)
            # Cleanly auto-restored backup MUST be marked aborted and excluded from default rollback!
            aborted_baks = boot_ctl.list_backups(ctx)
            self.assertEqual(len(aborted_baks), 1)
            self.assertEqual(aborted_baks[0].get("status"), "aborted")
            self.assertEqual(boot_ctl.main(["rollback", "--dry-run"], ctx=ctx), 1)

            # Even if marking backup-meta.json aborted fails (ENOSPC), the backup dir is removed so it never shadows!
            orig_atomic = boot_ctl._atomic_write_json
            def _fail_aborted_meta(path: pathlib.Path, obj: object) -> None:
                if path.name == "backup-meta.json" and isinstance(obj, dict) and obj.get("status") == "aborted":
                    raise OSError("ENOSPC simulated on aborted backup-meta")
                orig_atomic(path, obj)
            with unittest.mock.patch.object(boot_ctl, "_atomic_write_json", side_effect=_fail_aborted_meta):
                with self.assertRaises(boot_ctl.BootCtlError):
                    boot_ctl.cmd_flash(ctx, args, write_hook=_corrupt_then_fail_on_vendor_boot)
            self.assertEqual(len(boot_ctl.list_backups(ctx)), 1)  # failed 2nd backup was removed, not left non-aborted
            # --record-pending-on-fail persisted pending-flash.json so `boot-ctl flash --pending` retries with flags intact
            self.assertTrue((ctx.state_dir / "pending-flash.json").is_file())
            self.assertEqual(boot_ctl.main(["flash", "--pending"], ctx=ctx), 0)
            self.assertFalse((ctx.state_dir / "pending-flash.json").exists())
            self.assertTrue((ctx.root_dir / "var" / "run" / "reboot-required").is_file())

    def test_check_removable_guards_running_pending_backups_unknown_and_alpm_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, parts = _setup_synthetic_phone(base, running_kver="6.1.140-headless")
            # Active slot holds running kernel 6.1.140; inactive slot is empty (safe to classify)
            boot_a = _make_minimal_boot_v4(cmdline="headless.root_part=userdata", kver="6.1.140-headless")
            parts["boot_a"].write_bytes(boot_a + b"\x00" * (65536 - len(boot_a)))
            self.assertEqual(boot_ctl.main(["check-removable", "6.1.140-headless"], ctx=ctx), 1)
            self.assertEqual(boot_ctl.main(["check-removable", "6.1.130-headless"], ctx=ctx), 0)

            # Same-slot flash stages 6.1.145 onto active slot while still running 6.1.140 ->
            # BOTH 6.1.140 (running + backup) and 6.1.145 (flashed on active slot) must be protected!
            new_kver = "6.1.145-headless"
            (ctx.modules_dir / new_kver).mkdir(parents=True)
            (ctx.modules_dir / new_kver / "modules.dep").write_text("", encoding="utf-8")
            bdir = _write_boot_dir(ctx.boot_store_dir / new_kver, kver=new_kver)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir)], ctx=ctx), 0)
            self.assertEqual(boot_ctl.main(["check-removable", new_kver], ctx=ctx), 1)
            # ALPM PreTransaction hook guard blocks removing protected kernel and allows unused one
            self.assertEqual(
                boot_ctl.main(["check-removable-hook", f"usr/lib/headless-phone/boot/{new_kver}/boot-manifest.json"], ctx=ctx),
                1,
            )
            self.assertEqual(
                boot_ctl.main(["check-removable-hook", "usr/lib/headless-phone/boot/6.1.130-headless/boot-manifest.json"], ctx=ctx),
                0,
            )

            # After rebooting to 6.1.145, retained same-slot backup still pins 6.1.140 until pruned
            ctx.running_kver = new_kver
            self.assertEqual(boot_ctl.main(["check-removable", "6.1.140-headless"], ctx=ctx), 1)
            # sync-apt-pins sanitizes uppercase/underscores to Debian kver_pkg format
            (ctx.root_dir / "etc" / "apt" / "apt.conf.d").mkdir(parents=True, exist_ok=True)
            ctx.running_kver = "6.1.145_Custom"
            self.assertEqual(boot_ctl.main(["sync-apt-pins"], ctx=ctx), 0)
            pin_txt = (ctx.root_dir / "etc/apt/apt.conf.d/01autoremove-headless-kernels").read_text(encoding="utf-8")
            self.assertIn(r"6\.1\.145-custom", pin_txt)
            ctx.running_kver = new_kver

            # Corrupted/unreadable inactive slot ('unknown') MUST fail closed!
            parts["boot_b"].write_bytes(b"GARBAGE-CORRUPT-HEADER" + b"\x00" * (65536 - 22))
            self.assertEqual(boot_ctl.main(["check-removable", "6.1.130-headless"], ctx=ctx), 1)

    def test_same_slot_rejects_stacked_unrebooted_flash_and_inactive_ab_rejects_partial_target_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, parts = _setup_synthetic_phone(
                base,
                running_kver="6.1.140-headless",
                active_slot="a",
                bootctrl_backend="devinfo",
            )
            devinfo_path = base / "parts" / "devinfo.bin"
            buf = bytearray(boot_ctl.bootctrl.DEVINFO_SIZE)
            struct.pack_into("<IHH", buf, 0, boot_ctl.bootctrl.DEVINFO_MAGIC, 3, 15)
            buf[48], buf[49] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_ACTIVE | boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            buf[52], buf[53] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            devinfo_path.write_bytes(bytes(buf))
            ctx.bootctrl_device_path = devinfo_path

            # Populate slot a with running K1 and slot b with valid headless-phone K1 so slot b
            # would otherwise be an eligible rollback target!
            k1_boot = _make_minimal_boot_v4(cmdline="headless.root_part=userdata", kver="6.1.140-headless")
            parts["boot_a"].write_bytes(k1_boot + b"\x00" * (65536 - len(k1_boot)))
            parts["boot_b"].write_bytes(k1_boot + b"\x00" * (65536 - len(k1_boot)))

            k2 = "6.1.145-headless"
            k3 = "6.1.150-headless"
            for kv in (k2, k3):
                (ctx.modules_dir / kv).mkdir(parents=True)
                (ctx.modules_dir / kv / "modules.dep").write_text("", encoding="utf-8")
            bdir2 = _write_boot_dir(ctx.boot_store_dir / k2, kver=k2)
            bdir3 = _write_boot_dir(ctx.boot_store_dir / k3, kver=k3)

            # 1. First same-slot flash stages K2; next flash K3 must reject across same-slot, auto, AND inactive-ab!
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir2), "--slot-policy", "same-slot"], ctx=ctx), 0)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "same-slot", "--dry-run"], ctx=ctx), 1)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "auto", "--dry-run"], ctx=ctx), 1)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "inactive-ab", "--dry-run"], ctx=ctx), 1)

            # 2. Boot into K2 (new boot_id), run same-slot rollback to K1 WITHOUT rebooting -> flashing K3 must ALSO reject!
            ctx.running_kver = k2
            ctx.boot_id = "22222222-2222-4222-8222-222222222222"
            self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 0)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "same-slot", "--dry-run"], ctx=ctx), 1)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "auto", "--dry-run"], ctx=ctx), 1)

            # 3. Hardware/fastboot recovery back to K1 on active slot a (new boot_id) must NOT wedge future flashes!
            ctx.running_kver = "6.1.140-headless"
            ctx.boot_id = "33333333-3333-4333-8333-333333333333"
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "same-slot", "--dry-run"], ctx=ctx), 0)

            # 3b. Same-release boot-image change (same kver, changed payload) MUST also block auto/inactive-ab
            #     even if post-write last-update.json update fails (ENOSPC) after raw writes succeed!
            bdir_k1_v2 = _write_boot_dir(
                ctx.boot_store_dir / "6.1.140-headless-v2",
                kver="6.1.140-headless",
                kernel_payload=b"UPDATED-K1-INITRAMFS",
            )
            orig_atomic = boot_ctl._atomic_write_json
            def _fail_post_write_flashed(path: pathlib.Path, obj: object) -> None:
                if path.name == "last-update.json" and isinstance(obj, dict) and obj.get("status") == "flashed":
                    raise OSError("ENOSPC simulated on post-write journal")
                orig_atomic(path, obj)
            with unittest.mock.patch.object(boot_ctl, "_atomic_write_json", side_effect=_fail_post_write_flashed):
                self.assertEqual(
                    boot_ctl.main(
                        [
                            "flash",
                            "--boot-dir",
                            str(bdir_k1_v2),
                            "--slot-policy",
                            "same-slot",
                            "--allow-same-kver",
                            "--record-pending-on-fail",
                            "--touch-reboot-required",
                            "--skip-if-matching",
                        ],
                        ctx=ctx,
                    ),
                    1,
                )
            # Pre-write boot_id intent MUST remain on disk and block auto/inactive-ab!
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "auto", "--dry-run"], ctx=ctx), 1)
            # Retrying via --pending hits matching active slot, promotes status=flashed, AND creates reboot-required!
            rr_path = ctx.root_dir / "var" / "run" / "reboot-required"
            rr_path.unlink(missing_ok=True)
            self.assertEqual(boot_ctl.main(["flash", "--pending"], ctx=ctx), 0)
            self.assertTrue(rr_path.is_file())
            self.assertEqual(json.loads((ctx.state_dir / "last-update.json").read_text(encoding="utf-8"))["status"], "flashed")
            # Reboot into same-release K1-v2, then rollback with post-write ENOSPC -> pre-write rollback intent MUST still block flash!
            ctx.boot_id = "44444444-4444-4444-8444-444444444444"
            def _fail_post_write_rolled_back(path: pathlib.Path, obj: object) -> None:
                if path.name == "last-update.json" and isinstance(obj, dict) and obj.get("status") == "rolled-back":
                    raise OSError("ENOSPC simulated on post-rollback journal")
                orig_atomic(path, obj)
            with unittest.mock.patch.object(boot_ctl, "_atomic_write_json", side_effect=_fail_post_write_rolled_back):
                self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 1)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "auto", "--dry-run"], ctx=ctx), 1)
            # Reboot into restored K1 (new boot_id) re-enables flashing
            ctx.boot_id = "55555555-5555-4555-8555-555555555555"
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "auto", "--dry-run"], ctx=ctx), 0)

            # 3c. Ambiguous A/B running slot suffix MUST reject BOTH flash and inactive-ab/same-slot rollback with explicit error!
            cmdline_p = ctx.proc_dir / "cmdline"
            orig_cmdline = cmdline_p.read_text(encoding="utf-8")
            (ctx.state_dir / "last-update.json").write_text(
                json.dumps({"schema_version": 1, "policy": "inactive-ab", "from_slot": "b", "to_slot": "a", "from_kver": "6.1.140-headless", "status": "switched"}),
                encoding="utf-8",
            )
            cmdline_p.write_text("console=tty0\n", encoding="utf-8")
            fl_ambig = boot_ctl.build_parser().parse_args(["flash", "--boot-dir", str(bdir3), "--dry-run"])
            fl_ambig.json = False
            with self.assertRaises(boot_ctl.BootCtlError) as cm_fa:
                boot_ctl.cmd_flash(ctx, fl_ambig)
            self.assertIn("unambiguous running A/B slot suffix", str(cm_fa.exception))
            rb_ambig = boot_ctl.build_parser().parse_args(["rollback", "--dry-run"])
            rb_ambig.json = False
            with self.assertRaises(boot_ctl.BootCtlError) as cm_ra:
                boot_ctl.cmd_rollback(ctx, rb_ambig)
            self.assertIn("unambiguous running A/B slot suffix", str(cm_ra.exception))
            cmdline_p.write_text(orig_cmdline, encoding="utf-8")

            # 3c2. Surviving switched pending-update.json (when last-update.json failed) MUST route rollback to inactive-ab target b!
            (ctx.state_dir / "last-update.json").unlink(missing_ok=True)
            pending_ab_rec = {
                "schema_version": 1,
                "created_at": "2026-12-26T21:00:00Z",
                "policy": "inactive-ab",
                "from_slot": "b",
                "to_slot": "a",
                "from_kver": "6.1.140-headless",
                "to_kver": "6.1.145-headless",
                "status": "switched",
            }
            (ctx.state_dir / "pending-update.json").write_text(json.dumps(pending_ab_rec), encoding="utf-8")
            out_buf = io.StringIO()
            with unittest.mock.patch("sys.stdout", out_buf):
                self.assertEqual(boot_ctl.main(["rollback", "--dry-run", "--json"], ctx=ctx), 0)
            rb_plan = json.loads(out_buf.getvalue())
            self.assertEqual(rb_plan["policy"], "inactive-ab")
            self.assertEqual(rb_plan["target_slot"], "b")

            # 3c3. Explicit rollback --backup MUST retire surviving booted pending-update.json so later status/flash cannot overwrite the new same-slot guard!
            latest_bak = boot_ctl.list_backups(ctx)[-1]["backup_id"]
            self.assertEqual(boot_ctl.main(["rollback", "--backup", latest_bak], ctx=ctx), 0)
            self.assertFalse((ctx.state_dir / "pending-update.json").exists())
            self.assertEqual(boot_ctl.main(["status"], ctx=ctx), 0)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "auto", "--dry-run"], ctx=ctx), 1)
            ctx.boot_id = "66666666-6666-4666-8666-666666666666"

            # 3c4. Unconfirmed set_active_slot() failure MUST retain pending-update.json across status,
            #      block further flashes in the same boot, AND stay blocked post-reboot (for BOTH flash and
            #      explicit rollback --backup!) while UFS boot_lun disagrees!
            intent_seen_before_write = False
            def _fail_unconfirmed_switch(*_a: object, **kw: object) -> tuple[bool, str]:
                nonlocal intent_seen_before_write
                if callable(kw.get("on_before_write")):
                    kw["on_before_write"]()
                    intent_seen_before_write = (ctx.state_dir / "pending-update.json").is_file()
                if isinstance(kw.get("write_outcome"), dict):
                    kw["write_outcome"]["state"] = "unconfirmed"
                return False, "simulated unconfirmed boot_lun failure"
            with unittest.mock.patch.object(boot_ctl.bootctrl, "set_active_slot", side_effect=_fail_unconfirmed_switch):
                self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "inactive-ab"], ctx=ctx), 1)
            self.assertTrue((ctx.state_dir / "pending-update.json").is_file())
            self.assertEqual(boot_ctl.main(["status"], ctx=ctx), 0)
            self.assertTrue((ctx.state_dir / "pending-update.json").is_file())
            # Subsequent flash in the same boot MUST fail closed while unconfirmed switching journal is active!
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--dry-run"], ctx=ctx), 1)
            # Post-reboot with divergent UFS boot_lun_enabled (2=slot b while devinfo=slot a) MUST STILL retain journal
            # AND fail closed on BOTH flash AND explicit rollback --backup (even though to_slot='b' != active_slot='a')!
            ctx.boot_id = "77777777-7777-4777-8777-777777777777"
            lun_path = base / "boot_lun_enabled"
            lun_path.write_text("2\n", encoding="utf-8")
            ctx.boot_lun_path = lun_path
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3)], ctx=ctx), 1)
            self.assertEqual(boot_ctl.main(["rollback", "--backup", latest_bak, "--dry-run"], ctx=ctx), 1)
            self.assertTrue((ctx.state_dir / "pending-update.json").is_file())
            # Once UFS boot_lun agrees with devinfo (1=slot a), post-reboot flash retires stale journal cleanly!
            lun_path.write_text("1\n", encoding="utf-8")
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--dry-run"], ctx=ctx), 0)
            ctx.boot_lun_path = None
            (ctx.state_dir / "pending-update.json").unlink(missing_ok=True)

            # 3c4b. Unconfirmed cancelling_pending rollback (b -> a) MUST persist pre-write intent via on_before_write,
            #       block same-boot flash AND same-boot rollback retry (never reactivating b!), and post-reboot
            #       reconcile as status='rolled-back' (not 'switched')!
            buf_pending_cancel = bytearray(devinfo_path.read_bytes())
            buf_pending_cancel[48], buf_pending_cancel[49] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            buf_pending_cancel[52], buf_pending_cancel[53] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_ACTIVE | boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            devinfo_path.write_bytes(bytes(buf_pending_cancel))
            intent_seen_before_write = False
            with unittest.mock.patch.object(boot_ctl.bootctrl, "set_active_slot", side_effect=_fail_unconfirmed_switch):
                self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 1)
            self.assertTrue(intent_seen_before_write, "on_before_write did not persist pending-update.json before slot write")
            self.assertTrue((ctx.state_dir / "pending-update.json").is_file())
            # Simulate devinfo now reading 'a' while unconfirmed cancellation journal b->a remains from this boot
            devinfo_path.write_bytes(bytes(buf))
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--dry-run"], ctx=ctx), 1)
            self.assertEqual(boot_ctl.main(["rollback", "--dry-run"], ctx=ctx), 1)
            # After cold reboot on 'a', rollback MUST recognize completed cancellation as rolled-back (NOT reactivate 'b'!),
            # and _maybe_clear_stale_pending MUST reconcile last-update.json to status='rolled-back'!
            ctx.boot_id = "88888888-8888-4888-8888-888888888888"
            rb_done_args = boot_ctl.build_parser().parse_args(["rollback", "--dry-run"])
            rb_done_args.json = False
            with self.assertRaises(boot_ctl.BootCtlError) as cm_rb_done:
                boot_ctl.cmd_rollback(ctx, rb_done_args)
            self.assertIn("already rolled back", str(cm_rb_done.exception))
            boot_ctl._maybe_clear_stale_pending(ctx, "a", boot_ctl.inspect_bootctrl_state(ctx, boot_ctl.read_bootctrl_conf(ctx)), dry_run=False, strict=True)
            self.assertFalse((ctx.state_dir / "pending-update.json").exists())
            self.assertEqual(json.loads((ctx.state_dir / "last-update.json").read_text(encoding="utf-8"))["status"], "rolled-back")

            # 3c5. Legacy os-upgrade pending-{update,rollback,slot-switch}.json MUST block flash, rollback, AND cleanup;
            #      on an otherwise-clean baseline, EIO on journals OR backup-meta.json MUST fail closed with explicit read errors!
            for legacy_name, legacy_body in (
                ("pending-update.json", {"schema_version": 1, "slot_policy": "inactive-ab", "from_slot": "a", "to_slot": "b", "status": "switching"}),
                ("pending-rollback.json", {"schema_version": 1, "backup_id": latest_bak}),
                ("pending-slot-switch.json", {"schema_version": 1, "operation": "apply", "from_slot": "a", "to_slot": "b"}),
            ):
                lp = ctx.state_dir / legacy_name
                lp.write_text(json.dumps(legacy_body), encoding="utf-8")
                self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--dry-run"], ctx=ctx), 1)
                rb_leg = boot_ctl.build_parser().parse_args(["rollback", "--dry-run"])
                rb_leg.json = False
                with self.assertRaises(boot_ctl.BootCtlError) as cm_leg:
                    boot_ctl.cmd_rollback(ctx, rb_leg)
                self.assertIn("unresolved legacy", str(cm_leg.exception))
                self.assertEqual(boot_ctl.main(["cleanup", "--keep-backups", "0", "--dry-run"], ctx=ctx), 1)
                self.assertTrue(lp.is_file())
                lp.unlink()

            # Clean baseline succeeds before EIO injection
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--dry-run"], ctx=ctx), 0)
            self.assertEqual(boot_ctl.main(["cleanup", "--keep-backups", "0", "--dry-run"], ctx=ctx), 0)
            orig_read_text = pathlib.Path.read_text
            def _eio_on_journal(self_p: pathlib.Path, *a: object, **kw: object) -> str:
                if self_p.name == "last-update.json":
                    raise OSError("EIO simulated")
                return orig_read_text(self_p, *a, **kw)
            with unittest.mock.patch.object(pathlib.Path, "read_text", _eio_on_journal):
                fl_eio = boot_ctl.build_parser().parse_args(["flash", "--boot-dir", str(bdir3), "--dry-run"])
                fl_eio.json = False
                with self.assertRaises(boot_ctl.BootCtlError) as cm_fl_eio:
                    boot_ctl.cmd_flash(ctx, fl_eio)
                self.assertIn("failed to read journal", str(cm_fl_eio.exception))
                cl_eio = boot_ctl.build_parser().parse_args(["cleanup", "--keep-backups", "0", "--dry-run"])
                cl_eio.json = False
                with self.assertRaises(boot_ctl.BootCtlError) as cm_cl_eio:
                    boot_ctl.cmd_cleanup(ctx, cl_eio)
                self.assertIn("failed to read journal", str(cm_cl_eio.exception))
            # Unreadable backup-meta.json MUST fail closed in check-removable (never allowing removal of a rollback kernel!)
            def _eio_on_bak_meta(self_p: pathlib.Path, *a: object, **kw: object) -> str:
                if self_p.name == "backup-meta.json":
                    raise OSError("EIO simulated on backup-meta")
                return orig_read_text(self_p, *a, **kw)
            with unittest.mock.patch.object(pathlib.Path, "read_text", _eio_on_bak_meta):
                self.assertEqual(boot_ctl.main(["check-removable", "6.1.130-headless"], ctx=ctx), 1)

            # 3d. Explicit rollback --backup MUST still reject when a pending A/B switch is active or devinfo is corrupt!
            # Mark slot b active in devinfo while running slot a (pending A/B switch)
            buf_pending = bytearray(devinfo_path.read_bytes())
            buf_pending[48], buf_pending[49] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            buf_pending[52], buf_pending[53] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_ACTIVE | boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            devinfo_path.write_bytes(bytes(buf_pending))
            self.assertEqual(boot_ctl.main(["rollback", "--backup", latest_bak, "--dry-run"], ctx=ctx), 1)
            # Corrupt devinfo -> unresolved bootctrl MUST reject rollback --backup
            devinfo_path.write_bytes(b"\x00" * boot_ctl.bootctrl.DEVINFO_SIZE)
            self.assertEqual(boot_ctl.main(["rollback", "--backup", latest_bak, "--dry-run"], ctx=ctx), 1)
            devinfo_path.write_bytes(bytes(buf))

            # 4. Valid inactive-ab rollback target slot b marked status=writing (failed mid-write) MUST be rejected with exact reason!
            (ctx.state_dir / "last-update.json").write_text(
                json.dumps({"schema_version": 1, "policy": "inactive-ab", "from_slot": "b", "to_slot": "a", "from_kver": "6.1.140-headless", "status": "switched"}),
                encoding="utf-8",
            )
            (ctx.state_dir / "pending-update.json").write_text(
                json.dumps({"schema_version": 1, "policy": "inactive-ab", "from_slot": "a", "to_slot": "b", "status": "writing"}),
                encoding="utf-8",
            )
            rb_args = boot_ctl.build_parser().parse_args(["rollback"])
            rb_args.json = False
            with self.assertRaises(boot_ctl.BootCtlError) as cm_rb:
                boot_ctl.cmd_rollback(ctx, rb_args)
            self.assertIn("failed mid-write", str(cm_rb.exception))

    def test_rollback_cancellation_record_and_strict_backup_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, parts = _setup_synthetic_phone(
                base,
                running_kver="6.1.140-headless",
                active_slot="a",
                bootctrl_backend="devinfo",
            )
            devinfo_path = base / "parts" / "devinfo.bin"
            buf = bytearray(boot_ctl.bootctrl.DEVINFO_SIZE)
            struct.pack_into("<IHH", buf, 0, boot_ctl.bootctrl.DEVINFO_MAGIC, 3, 15)
            buf[48], buf[49] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_ACTIVE | boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            buf[52], buf[53] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            devinfo_path.write_bytes(bytes(buf))
            ctx.bootctrl_device_path = devinfo_path

            k1_boot = _make_minimal_boot_v4(cmdline="headless.root_part=userdata", kver="6.1.140-headless")
            parts["boot_a"].write_bytes(k1_boot + b"\x00" * (65536 - len(k1_boot)))
            parts["boot_b"].write_bytes(k1_boot + b"\x00" * (65536 - len(k1_boot)))

            k2, k3 = "6.1.145-headless", "6.1.150-headless"
            for kv in (k2, k3):
                (ctx.modules_dir / kv).mkdir(parents=True)
                (ctx.modules_dir / kv / "modules.dep").write_text("", encoding="utf-8")
            bdir2 = _write_boot_dir(ctx.boot_store_dir / k2, kver=k2)
            bdir3 = _write_boot_dir(ctx.boot_store_dir / k3, kver=k3)

            # Create two same-slot backups (seq=1 then seq=2 across a simulated reboot)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir2), "--slot-policy", "same-slot"], ctx=ctx), 0)
            ctx.running_kver = k2
            ctx.boot_id = "22222222-2222-4222-8222-222222222222"
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir3), "--slot-policy", "same-slot"], ctx=ctx), 0)
            baks = boot_ctl.list_backups(ctx)
            self.assertEqual(len(baks), 2)
            older_id, newer_id = baks[0]["backup_id"], baks[1]["backup_id"]

            # 1. EIO reading newest backup-meta.json MUST block default rollback (never silently flashing older_id!),
            #    while explicit --backup <older_id> remains usable for recovery.
            ctx.running_kver = k3
            ctx.boot_id = "33333333-3333-4333-8333-333333333333"
            orig_read_text = pathlib.Path.read_text
            def _eio_on_newer(self_p: pathlib.Path, *a: object, **kw: object) -> str:
                if self_p.name == "backup-meta.json" and self_p.parent.name == newer_id:
                    raise OSError("EIO simulated on newest backup-meta")
                return orig_read_text(self_p, *a, **kw)
            with unittest.mock.patch.object(pathlib.Path, "read_text", _eio_on_newer):
                rb_auto = boot_ctl.build_parser().parse_args(["rollback", "--dry-run"])
                rb_auto.json = False
                with self.assertRaises(boot_ctl.BootCtlError) as cm_auto:
                    boot_ctl.cmd_rollback(ctx, rb_auto)
                self.assertIn("refusing automatic backup selection", str(cm_auto.exception))
                # Explicit --backup <older_id> still works
                self.assertEqual(boot_ctl.main(["rollback", "--backup", older_id, "--dry-run"], ctx=ctx), 0)

            # 2. Stale `.staging-*` dir under backups/ MUST NOT wedge check-removable or cleanup, and is pruned by cleanup
            stale = ctx.state_dir / "backups" / ".staging-20261226T000000Z-0099-interrupted"
            stale.mkdir(parents=True)
            (stale / "boot.img").write_bytes(b"partial")
            self.assertEqual(boot_ctl.main(["check-removable", "6.1.130-headless"], ctx=ctx), 0)
            self.assertEqual(boot_ctl.main(["cleanup", "--keep-backups", "2"], ctx=ctx), 0)
            self.assertFalse(stale.exists())

            # 3. Cancelling a pending inactive-ab switch when last-update.json still holds an older same-slot record
            #    MUST write policy='inactive-ab', status='rolled-back' (NOT the same-slot record), so a follow-up
            #    `boot-ctl rollback` refuses with 'already rolled back' instead of restoring a same-slot backup!
            buf_pend = bytearray(buf)
            buf_pend[48], buf_pend[49] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            buf_pend[52], buf_pend[53] = (3, boot_ctl.bootctrl.DEVINFO_FLAG_ACTIVE | boot_ctl.bootctrl.DEVINFO_FLAG_SUCCESSFUL)
            devinfo_path.write_bytes(bytes(buf_pend))
            (ctx.state_dir / "pending-update.json").write_text(
                json.dumps({"schema_version": 1, "policy": "inactive-ab", "from_slot": "a", "to_slot": "b", "status": "switched"}),
                encoding="utf-8",
            )
            self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 0)
            self.assertFalse((ctx.state_dir / "pending-update.json").exists())
            rec = json.loads((ctx.state_dir / "last-update.json").read_text(encoding="utf-8"))
            self.assertEqual(rec["policy"], "inactive-ab")
            self.assertEqual(rec["status"], "rolled-back")
            rb_again = boot_ctl.build_parser().parse_args(["rollback", "--dry-run"])
            rb_again.json = False
            with self.assertRaises(boot_ctl.BootCtlError) as cm_again:
                boot_ctl.cmd_rollback(ctx, rb_again)
            self.assertIn("already rolled back", str(cm_again.exception))

    def test_same_slot_rollback_rejects_tampered_partname_wrong_slot_and_missing_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, parts = _setup_synthetic_phone(base, running_kver="6.1.140-headless")
            new_kver = "6.1.145-headless"
            (ctx.modules_dir / new_kver).mkdir(parents=True)
            (ctx.modules_dir / new_kver / "modules.dep").write_text("", encoding="utf-8")
            bdir = _write_boot_dir(ctx.boot_store_dir / new_kver, kver=new_kver)
            self.assertEqual(boot_ctl.main(["flash", "--boot-dir", str(bdir)], ctx=ctx), 0)

            backups = boot_ctl.list_backups(ctx)
            self.assertEqual(len(backups), 1)
            meta_path = pathlib.Path(backups[0]["path"]) / "backup-meta.json"
            orig_meta = json.loads(meta_path.read_text(encoding="utf-8"))

            # 1. Tampered partname pointing at inactive slot / protected partition must be rejected
            bad_part = json.loads(json.dumps(orig_meta))
            bad_part["partitions"]["boot"]["partname"] = "boot_b"
            meta_path.write_text(json.dumps(bad_part), encoding="utf-8")
            self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 1)

            # 2. Wrong device codename in backup metadata must be rejected
            bad_dev = json.loads(json.dumps(orig_meta))
            bad_dev["device"] = "flame"
            meta_path.write_text(json.dumps(bad_dev), encoding="utf-8")
            self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 1)

            # 3. Truncated backup image (even with matching SHA-256 and recorded size) must be rejected
            trunc_meta = json.loads(json.dumps(orig_meta))
            boot_bak = pathlib.Path(backups[0]["path"]) / "boot.img"
            orig_bak_bytes = boot_bak.read_bytes()
            trunc_bytes = orig_bak_bytes[:4096]
            boot_bak.write_bytes(trunc_bytes)
            trunc_meta["partitions"]["boot"]["size"] = len(trunc_bytes)
            trunc_meta["partitions"]["boot"]["sha256"] = hashlib.sha256(trunc_bytes).hexdigest()
            meta_path.write_text(json.dumps(trunc_meta), encoding="utf-8")
            self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 1)
            boot_bak.write_bytes(orig_bak_bytes)

            # 4. Missing modules.dep for rollback target kernel must be rejected
            meta_path.write_text(json.dumps(orig_meta), encoding="utf-8")
            (ctx.modules_dir / "6.1.140-headless" / "modules.dep").unlink()
            self.assertEqual(boot_ctl.main(["rollback"], ctx=ctx), 1)

    def test_shell_mode_refused_and_cleanup_keeps_latest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ctx, _parts = _setup_synthetic_phone(base)
            new_kver = "6.1.145-headless"
            (ctx.modules_dir / new_kver).mkdir(parents=True)
            (ctx.modules_dir / new_kver / "modules.dep").write_text("", encoding="utf-8")
            bdir = _write_boot_dir(ctx.boot_store_dir / new_kver, kver=new_kver, shell_mode=1)
            args = boot_ctl.build_parser().parse_args(["flash", "--boot-dir", str(bdir)])
            args.json = False
            with self.assertRaises(boot_ctl.BootCtlError) as cm_shell:
                boot_ctl.cmd_flash(ctx, args)
            self.assertIn("shell", str(cm_shell.exception).lower())

            # Create 4 structurally valid native backups and verify cleanup --keep-backups 2 leaves 2 newest
            broot = ctx.state_dir / "backups"
            for i in range(1, 5):
                bd = broot / f"20261226T00000{i}Z-000{i}-k{i}"
                bd.mkdir(parents=True)
                parts_meta = {}
                for part in ("boot", "vendor_boot", "dtbo"):
                    img_bytes = f"{part}-backup-{i}".encode("utf-8")
                    img_file = bd / f"{part}.img"
                    img_file.write_bytes(img_bytes)
                    parts_meta[part] = {
                        "file": img_file.name,
                        "partname": f"{part}_a",
                        "size": len(img_bytes),
                        "sha256": hashlib.sha256(img_bytes).hexdigest(),
                    }
                (bd / "backup-meta.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "backup_id": bd.name,
                            "seq": i,
                            "created_at": f"2026-12-26T00:00:0{i}Z",
                            "policy": "same-slot",
                            "device": "raven",
                            "slot": "a",
                            "from_kver": f"6.1.14{i}-headless",
                            "partitions": parts_meta,
                        }
                    ),
                    encoding="utf-8",
                )
            self.assertEqual(boot_ctl.main(["cleanup", "--keep-backups", "2"], ctx=ctx), 0)
            remaining = [b["backup_id"] for b in boot_ctl.list_backups(ctx)]
            self.assertEqual(
                remaining,
                ["20261226T000003Z-0003-k3", "20261226T000004Z-0004-k4"],
            )


class AptMigrateTests(unittest.TestCase):
    def test_v06_migration_retires_unmodified_preserves_edits_and_links_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Populate synthetic FHS targets installed by the new .debs
            for p in (
                "usr/bin/tpu-ctl",
                "usr/sbin/mount-vendor",
                "usr/sbin/boot-ctl",
                "usr/lib/headless-phone/headless_bootctrl.py",
                "usr/lib/headless-phone/tpu/headless-tpu-worker",
            ):
                fp = root / p
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(b"new-fhs")

            # Populate synthetic legacy <= v0.6.0 unmanaged files
            legacy_files = {
                "/usr/local/bin/tpu-ctl": b"old-tpu-ctl",
                "/usr/local/sbin/os-upgrade": b"old-os-upgrade",
                "/usr/local/sbin/apt-repo-sync": b"old-apt-repo-sync",
                "/usr/local/lib/headless_bootctrl.py": b"old-bootctrl",
                "/usr/local/lib/headless-tpu/headless-tpu-worker": b"old-worker",
                "/etc/systemd/system/mount-vendor.service": b"stock-unit",
                "/etc/systemd/system/charge-limit.service": b"user-edited-unit",
                "/etc/apt/sources.list.d/headless-phone.sources": b"old-sources",
                "/etc/headless-phone/journald/90-headless-phone.conf": b"[Journal]\nSystemMaxUse=256M\n",
                "/etc/tmpfiles.d/90-headless-journald.conf": b"L /run/systemd/journald.conf.d/90-headless-phone.conf\n",
                "/etc/systemd/system/systemd-journald.service.d/10-headless-config.conf": b"[Service]\nExecStartPre=\n",
                "/etc/headless-phone/logind/90-headless-phone.conf": b"[Login]\nHandleLidSwitch=suspend\n",
                "/etc/tmpfiles.d/90-headless-logind.conf": b"L+ /run/systemd/logind.conf.d/90-headless-phone.conf\n",
                "/etc/modprobe.d/90-headless-vendor-fw.conf": b"stock-modprobe",
                "/etc/headless-phone/device.conf": b"stock-device-conf",
            }
            manifest_entries = []
            for abs_p, content in legacy_files.items():
                fp = root / abs_p.lstrip("/")
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(content)
                # Pretend charge-limit.service and logind/90-headless-phone.conf were edited locally after install (hash mismatch!)
                if abs_p.endswith("charge-limit.service"):
                    rec_bytes = b"original-stock-charge-limit"
                elif abs_p.endswith("logind/90-headless-phone.conf"):
                    rec_bytes = b"[Login]\nHandleLidSwitch=ignore\n"
                else:
                    rec_bytes = content
                manifest_entries.append(
                    {"path": abs_p, "type": "file", "sha256": hashlib.sha256(rec_bytes).hexdigest()}
                )

            # Add a user-created custom script in /usr/local/bin/hw-status that is NOT in manifest
            (root / "usr/bin/hw-status").write_bytes(b"fhs-hw-status")
            (root / "usr/local/bin/hw-status").write_bytes(b"custom-user-script")

            # Add legacy apt-repo-sync.service wants link and /usr/local/bin/cloud-init link
            wants = root / "etc/systemd/system/multi-user.target.wants/apt-repo-sync.service"
            wants.parent.mkdir(parents=True, exist_ok=True)
            wants.symlink_to("/etc/systemd/system/apt-repo-sync.service")
            (root / "usr/local/bin/cloud-init").symlink_to("/usr/local/sbin/cloud-init-lite")
            # Legacy runtime drop-in symlink (must be removed when target is retired) + custom /run override (preserved)
            run_j = root / "run/systemd/journald.conf.d/90-headless-phone.conf"
            run_j.parent.mkdir(parents=True, exist_ok=True)
            run_j.symlink_to("/etc/headless-phone/journald/90-headless-phone.conf")
            run_l = root / "run/systemd/logind.conf.d/90-headless-phone.conf"
            run_l.parent.mkdir(parents=True, exist_ok=True)
            run_l.write_bytes(b"[Login]\n# operator custom\n")

            state = root / "var/lib/headless-phone"
            state.mkdir(parents=True)
            (state / "installed-system-manifest.json").write_text(
                json.dumps({"schema_version": 1, "files": manifest_entries}),
                encoding="utf-8",
            )
            (state / "apt-managed.sha256").write_text(
                f"{hashlib.sha256(b'old-sources').hexdigest()}  /etc/apt/sources.list.d/headless-phone.sources\n",
                encoding="utf-8",
            )

            # Run preinst + postinst for system and device (atomic in-place replacement keeps live configs present!)
            sys_incoming = base64.b64encode(
                json.dumps({
                    "/etc/apt/sources.list.d/headless-phone.sources": base64.b64encode(b"new-sources\n").decode("ascii"),
                }).encode("utf-8")
            ).decode("ascii")
            self.assertEqual(
                apt_migrate.main(["--root", str(root), "--phase", "preinst-system", "--incoming-b64", sys_incoming]),
                0,
            )
            self.assertEqual(
                (root / "etc/apt/sources.list.d/headless-phone.sources").read_bytes(),
                b"new-sources\n",
            )

            self.assertEqual(apt_migrate.main(["--root", str(root), "--phase", "postinst-system"]), 0)
            # Retired os-upgrade & apt-repo-sync completely
            self.assertFalse((root / "usr/local/sbin/os-upgrade").exists())
            self.assertFalse((root / "usr/local/sbin/apt-repo-sync").exists())
            self.assertFalse(wants.is_symlink())
            self.assertFalse((root / "usr/local/bin/cloud-init").is_symlink())
            # Unmodified stock /etc/systemd/system/mount-vendor.service retired; user-edited charge-limit preserved!
            self.assertFalse((root / "etc/systemd/system/mount-vendor.service").exists())
            self.assertEqual((root / "etc/systemd/system/charge-limit.service").read_bytes(), b"user-edited-unit")
            # Unmodified stock journald target + wiring retired and dangling /run symlink removed;
            # locally modified logind target + its stock tmpfiles wiring and operator /run file preserved.
            self.assertFalse((root / "etc/tmpfiles.d/90-headless-journald.conf").exists())
            self.assertFalse((root / "etc/systemd/system/systemd-journald.service.d/10-headless-config.conf").exists())
            self.assertFalse(run_j.is_symlink())
            self.assertFalse(run_j.parent.exists())
            self.assertEqual((root / "etc/headless-phone/logind/90-headless-phone.conf").read_bytes(), b"[Login]\nHandleLidSwitch=suspend\n")
            self.assertTrue((root / "etc/tmpfiles.d/90-headless-logind.conf").is_file())
            self.assertEqual(run_l.read_bytes(), b"[Login]\n# operator custom\n")
            # Compat symlinks created for FHS binaries; user regular file in /usr/local/bin/hw-status preserved!
            self.assertEqual(os.readlink(root / "usr/local/bin/tpu-ctl"), "/usr/bin/tpu-ctl")
            self.assertEqual(os.readlink(root / "usr/local/sbin/boot-ctl"), "/usr/sbin/boot-ctl")
            self.assertEqual((root / "usr/local/bin/hw-status").read_bytes(), b"custom-user-script")

            dev_incoming = base64.b64encode(
                json.dumps({
                    "/etc/headless-phone/device.conf": base64.b64encode(b"DEVICE_CODENAME=raven\nROOTFS_LABEL=headless-root\n").decode("ascii"),
                }).encode("utf-8")
            ).decode("ascii")
            self.assertEqual(
                apt_migrate.main(["--root", str(root), "--phase", "preinst-device", "--incoming-b64", dev_incoming]),
                0,
            )
            self.assertEqual(
                (root / "etc/headless-phone/device.conf").read_bytes(),
                b"DEVICE_CODENAME=raven\nROOTFS_LABEL=headless-root\n",
            )
            self.assertEqual(apt_migrate.main(["--root", str(root), "--phase", "postinst-device", "--device", "raven"]), 0)
            self.assertFalse((root / "etc/modprobe.d/90-headless-vendor-fw.conf").exists())
            self.assertEqual(os.readlink(root / "usr/local/lib/headless-tpu"), "/usr/lib/headless-phone/tpu")
            self.assertTrue((state / "installed-system-manifest.json.migrated-to-apt").is_file())
            self.assertFalse((state / "installed-system-manifest.json").exists())


@unittest.skipUnless(shutil.which("dpkg-deb") and shutil.which("zstd"), "requires dpkg-deb and zstd")
class DebBuilderTests(unittest.TestCase):
    def test_system_device_and_kernel_deb_builders(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            debs = base / "debs"
            debs.mkdir()

            # 1. System .deb
            subprocess.run(
                ["bash", str(REPO_ROOT / "packages/system/build-deb.sh"), "--version", "0.7.0~ut1", str(debs)],
                check=True,
                capture_output=True,
                text=True,
            )
            sys_deb = debs / "headless-phone-system_0.7.0~ut1_all.deb"
            sys_files = subprocess.check_output(["dpkg-deb", "-c", str(sys_deb)], text=True)
            self.assertIn("./usr/sbin/boot-ctl", sys_files)
            self.assertIn("./usr/sbin/headless-migrate-apt", sys_files)
            self.assertIn("./usr/lib/systemd/journald.conf.d/90-headless-phone.conf", sys_files)
            self.assertNotIn("systemd-journald.service.d", sys_files)
            self.assertIn("./usr/lib/systemd/logind.conf.d/90-headless-phone.conf", sys_files)
            self.assertIn("./usr/share/keyrings/headless-phone.asc", sys_files)
            self.assertNotIn("/usr/local/", sys_files)
            self.assertNotIn("os-upgrade", sys_files)
            self.assertNotIn("apt-repo-sync", sys_files)
            # Verify maintainer script scoping: exact managed symlink cleanup (no wildcard removal)
            sys_ctrl_dir = base / "sys-ctrl"
            subprocess.run(["dpkg-deb", "-e", str(sys_deb), str(sys_ctrl_dir)], check=True)
            sys_postrm = (sys_ctrl_dir / "postrm").read_text(encoding="utf-8")
            self.assertNotIn("/usr/local/bin/*", sys_postrm)
            self.assertIn("boot-ctl", sys_postrm)

            # 2. Device .deb (--skip-runtimes for fast cross-platform test)
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/device/build-deb.sh"),
                    "--device",
                    "raven",
                    "--version",
                    "0.7.0~ut1",
                    "--skip-runtimes",
                    str(debs),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            dev_deb = debs / "headless-phone-device-raven_0.7.0~ut1_arm64.deb"
            dev_files = subprocess.check_output(["dpkg-deb", "-c", str(dev_deb)], text=True)
            self.assertIn("./etc/headless-phone/device.conf", dev_files)
            self.assertIn("./usr/lib/modprobe.d/90-headless-vendor-fw.conf", dev_files)
            self.assertIn("./usr/lib/modprobe.d/10-zram-gs.conf", dev_files)
            self.assertNotIn("/usr/local/", dev_files)
            dev_ctrl_dir = base / "dev-ctrl"
            subprocess.run(["dpkg-deb", "-e", str(dev_deb), str(dev_ctrl_dir)], check=True)
            self.assertIn("installed-system-manifest.json", (dev_ctrl_dir / "preinst").read_text(encoding="utf-8"))

            # 3. Kernel versioned + metapackage .debs from synthetic boot dir
            boot_dir = _write_boot_dir(base / "boot", device="raven", kver="6.1.145-headless", include_modules_tar=True)
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/kernel/build-deb.sh"),
                    "--device",
                    "raven",
                    "--boot-dir",
                    str(boot_dir),
                    "--version",
                    "0.7.0~ut1",
                    str(debs),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            kver_deb = debs / "headless-phone-kernel-raven-6.1.145-headless_0.7.0~ut1_arm64.deb"
            kmeta_deb = debs / "headless-phone-kernel-raven_0.7.0~ut1_arm64.deb"
            kver_files = subprocess.check_output(["dpkg-deb", "-c", str(kver_deb)], text=True)
            self.assertIn("./usr/lib/modules/6.1.145-headless/modules.dep", kver_files)
            self.assertIn("./usr/lib/headless-phone/boot/6.1.145-headless/boot.img", kver_files)
            self.assertIn("./usr/lib/headless-phone/boot/6.1.145-headless/SHA256SUMS.txt", kver_files)
            self.assertIn("./usr/lib/headless-phone/boot/6.1.145-headless/modules.sha256", kver_files)
            self.assertIn("./usr/lib/headless-phone/boot/6.1.145-headless/modules-ko.sha256", kver_files)
            self.assertNotIn("./lib/modules/", kver_files)  # Debian 13 usrmerge compliance
            kver_ctrl = subprocess.check_output(["dpkg-deb", "-f", str(kver_deb)], text=True)
            self.assertIn("X-Headless-Modules-Sha256:", kver_ctrl)
            kver_ctrl_dir = base / "kver-ctrl"
            kmeta_ctrl_dir = base / "kmeta-ctrl"
            subprocess.run(["dpkg-deb", "-e", str(kver_deb), str(kver_ctrl_dir)], check=True)
            subprocess.run(["dpkg-deb", "-e", str(kmeta_deb), str(kmeta_ctrl_dir)], check=True)
            # Versioned kernel owns preinst (module identity) & prerm (check-removable); metapackage owns postinst flash!
            self.assertTrue((kver_ctrl_dir / "preinst").is_file())
            self.assertTrue((kver_ctrl_dir / "prerm").is_file())
            self.assertFalse((kver_ctrl_dir / "postinst").exists())
            self.assertIn("/usr/sbin/boot-ctl flash", (kmeta_ctrl_dir / "postinst").read_text(encoding="utf-8"))
            kmeta_postrm = (kmeta_ctrl_dir / "postrm").read_text(encoding="utf-8")
            # Execute generated postrm against a temp state dir to verify remove/purge cleanup
            # deletes an untouched activation marker while preserving one whose journal changed.
            mock_state = base / "state"
            mock_state.mkdir()
            patched_postrm = base / "postrm-test.sh"
            patched_postrm.write_text(
                kmeta_postrm.replace("/var/lib/headless-phone", str(mock_state)),
                encoding="utf-8",
            )
            patched_postrm.chmod(0o755)
            marker = mock_state / "dpkg-kernel-activation-pending.json"
            marker_payload = {
                "meta_pkg": "headless-phone-kernel-raven",
                "version": "0.7.0~ut1",
                "pre_last_update_sha256": "",
                "pre_pending_update_sha256": "",
            }
            for action in ("remove", "purge"):
                marker.write_text(json.dumps(marker_payload), encoding="utf-8")
                subprocess.run(["sh", str(patched_postrm), action], check=True)
                self.assertFalse(marker.exists(), f"postrm {action} should clear untouched marker")
            # When last-update.json changed after preinst, postrm purge must preserve the marker.
            marker.write_text(json.dumps(marker_payload), encoding="utf-8")
            (mock_state / "last-update.json").write_text('{"status":"flashed"}\n', encoding="utf-8")
            subprocess.run(["sh", str(patched_postrm), "purge"], check=True)
            self.assertTrue(marker.exists(), "postrm purge must preserve marker when journal changed")
            kmeta_ctrl = subprocess.check_output(["dpkg-deb", "-f", str(kmeta_deb)], text=True)
            self.assertIn("Depends: headless-phone-kernel-raven-6.1.145-headless (= 0.7.0~ut1)", kmeta_ctrl)

    def test_kernel_localversion_resolution_and_validation(self) -> None:
        # Extract the KERNEL_LOCALVERSION resolution & validation block from kernel/build.sh
        # and verify tag, +tag digest, dev-SHA, baseline, opt-out, and invalid-input behavior.
        build_sh = (REPO_ROOT / "kernel/build.sh").read_text(encoding="utf-8")
        start = build_sh.index('if [[ -z "${KERNEL_LOCALVERSION+x}" ]]; then')
        end = build_sh.index('KERNEL_OUT="${OUT_DIR}/kernel"', start)
        snippet = build_sh[start:end]

        def eval_lv(extra_env: dict[str, str], *, build_mode: str = "custom") -> subprocess.CompletedProcess[str]:
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "REPO_ROOT": str(REPO_ROOT),
                "BUILD_MODE": build_mode,
                **extra_env,
            }
            return subprocess.run(
                ["bash", "-euo", "pipefail", "-c", snippet + '\nprintf "%s" "${KERNEL_LOCALVERSION}"'],
                env=env,
                capture_output=True,
                text=True,
            )

        res_tag = eval_lv({"GITHUB_REF": "refs/tags/v0.8.0", "GITHUB_SHA": "abcdef1234567890"})
        self.assertEqual(res_tag.returncode, 0, res_tag.stderr)
        self.assertEqual(res_tag.stdout, "-hp0.8.0")

        # Tags with uppercase, `+`, or >15-char suffixes get distinct compact hashes without colliding.
        res_plus1 = eval_lv({"GITHUB_REF": "refs/tags/v0.8.0+1", "GITHUB_SHA": "abcdef1234567890"})
        res_plus2 = eval_lv({"GITHUB_REF": "refs/tags/v0.8.0+2", "GITHUB_SHA": "abcdef1234567890"})
        res_rc_lo = eval_lv({"GITHUB_REF": "refs/tags/v0.8.0-rc1", "GITHUB_SHA": "abcdef1234567890"})
        res_rc_hi = eval_lv({"GITHUB_REF": "refs/tags/v0.8.0-RC1", "GITHUB_SHA": "abcdef1234567890"})
        self.assertEqual(res_plus1.returncode, 0, res_plus1.stderr)
        self.assertEqual(res_plus2.returncode, 0, res_plus2.stderr)
        self.assertEqual(res_rc_lo.stdout, "-hp0.8.0-rc1")
        self.assertTrue(res_rc_hi.stdout.startswith("-hpr") and len(res_rc_hi.stdout) == 12)
        self.assertNotEqual(res_rc_lo.stdout, res_rc_hi.stdout)
        self.assertTrue(res_plus1.stdout.startswith("-hpr") and len(res_plus1.stdout) == 12)
        self.assertNotEqual(res_plus1.stdout, res_plus2.stdout)

        res_dev = eval_lv({"GITHUB_REF": "refs/heads/master", "GITHUB_SHA": "ABCDEF1234567890"})
        self.assertEqual(res_dev.returncode, 0, res_dev.stderr)
        self.assertEqual(res_dev.stdout, "-hpabcdef1")

        res_base = eval_lv({"GITHUB_REF": "refs/tags/v0.8.0"}, build_mode="baseline")
        self.assertEqual(res_base.returncode, 0, res_base.stderr)
        self.assertEqual(res_base.stdout, "")

        # Baseline + explicit non-empty KERNEL_LOCALVERSION must fail upfront before compiling.
        res_base_bad = eval_lv({"KERNEL_LOCALVERSION": "-hp0.8.0"}, build_mode="baseline")
        self.assertNotEqual(res_base_bad.returncode, 0)

        res_optout = eval_lv({"GITHUB_REF": "refs/tags/v0.8.0", "KERNEL_LOCALVERSION": ""})
        self.assertEqual(res_optout.returncode, 0, res_optout.stderr)
        self.assertEqual(res_optout.stdout, "")

        for bad in ("no-leading-dash", "-hp0.8.0_bad", "-foo..bar", "-hp1234567890123"):
            res_bad = eval_lv({"KERNEL_LOCALVERSION": bad})
            self.assertNotEqual(res_bad.returncode, 0, f"expected failure for {bad!r}")


if __name__ == "__main__":
    unittest.main()
