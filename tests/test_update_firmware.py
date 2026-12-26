#!/usr/bin/env python3
"""Unit tests for tools/update-firmware.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "tools" / "update-firmware.py"

_spec = importlib.util.spec_from_file_location("update_firmware", SCRIPT_PATH)
assert _spec and _spec.loader
ufw = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ufw
_spec.loader.exec_module(ufw)


def _build_flash_all_sh(
    *,
    product: str | None = "raven",
    bootloader_name: str | None = None,
    max_download_size: str | None = "0xf900000",
    super_count: int | None = None,
) -> str:
    lines = ["#!/bin/sh", "set -e"]
    if product is not None:
        lines.append('product=$(fastboot getvar product 2>&1 | grep "product:" | cut -d \' \' -f 2)')
        lines.append(f'if ! [ $product = "{product}" ]; then')
        lines.append("  exit 1")
        lines.append("fi")
    if bootloader_name is not None:
        lines.append(f"fastboot flash --slot=other bootloader {bootloader_name}")
        lines.append("fastboot --set-active=other")
        lines.append("fastboot reboot-bootloader")
        lines.append(f"fastboot flash --slot=other bootloader {bootloader_name}")
    if max_download_size is not None:
        lines.append(
            'maxdownloadsize=$(fastboot getvar max-download-size 2>&1 | grep "max-download-size:" | cut -d \' \' -f 2)'
        )
        lines.append(f'if ! [ $maxdownloadsize = "{max_download_size}" ]; then')
        lines.append("  exit 1")
        lines.append("fi")
    if super_count is not None:
        for i in range(1, super_count + 1):
            lines.append(f"echo Flashing super, {i}/{super_count}")
            lines.append(f"fastboot flash super super_{i}.img")
    return "\n".join(lines) + "\n"


def _build_script_txt(
    *,
    product: str | None = "raven",
    bootloader_name: str | None = None,
    max_download_size: str | None = "0xf900000",
    super_count: int | None = None,
) -> str:
    lines: list[str] = []
    if product is not None:
        lines.append(f"check-var product {product}")
    lines.append("check-var slot-count 2")
    if bootloader_name is not None:
        lines.append(f"flash bootloader {bootloader_name} other-slot")
        lines.append("toggle-active-slot")
        lines.append("reboot-bootloader")
        lines.append(f"flash bootloader {bootloader_name} other-slot")
    if max_download_size is not None:
        lines.append(f"check-var max-download-size {max_download_size}")
    if super_count is not None:
        for i in range(1, super_count + 1):
            lines.append(f"flash super super_{i}.img")
    return "\n".join(lines) + "\n"


def create_firmware_dir(
    root: pathlib.Path,
    *,
    board: str | None = "raven",
    bootloader_name: str | None = "bootloader-raven-slider-17.0-15681480.img",
    radio_name: str | None = "radio-raven-g5123b-145971-260721-b-15910359.img",
    super_chunks: int | None = 3,
    super_chunk_bytes: int | None = None,
    monolithic_super: bool = False,
    include_android_info: bool = True,
    include_flash_all: bool | None = None,
    include_script_txt: bool = False,
    manifest_product: str | None = None,
    manifest_super_count: int | None = None,
    manifest_max_download_size: str | None = "0xf900000",
    version_bootloader: str | None = "slider-17.0-15681480",
    version_baseband: str | None = "g5123b-145971-260721-B-15910359",
    extra_android_info_lines: tuple[str, ...] = (),
    include_decoys: bool = True,
) -> pathlib.Path:
    root.mkdir(parents=True, exist_ok=True)
    if bootloader_name:
        (root / bootloader_name).write_bytes(b"BOOTLOADER")
    if radio_name:
        (root / radio_name).write_bytes(b"RADIO")
    if monolithic_super:
        (root / "super.img").write_bytes(b"SUPER")
    if super_chunks is not None:
        for i in range(1, super_chunks + 1):
            payload = (b"S" * super_chunk_bytes) if super_chunk_bytes is not None else f"SUPER{i}".encode("ascii")
            (root / f"super_{i}.img").write_bytes(payload)
    if include_android_info:
        lines: list[str] = []
        if board is not None:
            lines.append(f"require board={board}")
        if version_bootloader is not None:
            lines.append(f"require version-bootloader={version_bootloader}")
        if version_baseband is not None:
            lines.append(f"require version-baseband={version_baseband}")
        lines.extend(extra_android_info_lines)
        (root / "android-info.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    write_flash_all = (super_chunks is not None) if include_flash_all is None else include_flash_all
    eff_manifest_count = super_chunks if manifest_super_count is None else manifest_super_count
    eff_manifest_product = manifest_product
    if eff_manifest_product is None and board and "|" not in board:
        eff_manifest_product = board

    if write_flash_all:
        (root / "flash-all.sh").write_text(
            _build_flash_all_sh(
                product=eff_manifest_product,
                max_download_size=manifest_max_download_size,
                super_count=eff_manifest_count,
            ),
            encoding="utf-8",
            newline="\n",
        )
    if include_script_txt:
        (root / "script.txt").write_text(
            _build_script_txt(
                product=eff_manifest_product,
                max_download_size=manifest_max_download_size,
                super_count=eff_manifest_count,
            ),
            encoding="utf-8",
            newline="\n",
        )
    if include_decoys:
        # Mirror real GrapheneOS / Google factory archives that also include boot/userdata/empty files.
        for decoy in (
            "boot.img",
            "vendor_boot.img",
            "vendor_kernel_boot.img",
            "init_boot.img",
            "dtbo.img",
            "vbmeta.img",
            "userdata.img",
            "super_empty.img",
        ):
            (root / decoy).write_bytes(b"DECOY")
    return root


class FakePixelFastboot:
    """Stateful fastboot responder modeling a dual-slot Pixel device across reboots."""

    def __init__(
        self,
        *,
        serial: str = "DEV1",
        product: str = "raven",
        slot_count: str = "2",
        unlocked: str = "yes",
        initial_slot: str = "a",
        slot_bootloaders: dict[str, str] | None = None,
        new_bootloader_version: str = "slider-17.0-15681480",
        max_download_size: str = "0xf900000",
        extra_devices: list[str] | None = None,
        offline_polls_per_reboot: int = 0,
        stuck_slot_on_pass1: bool = False,
        stuck_old_bootloader_on_pass1: bool = False,
        stuck_slot_on_pass2: bool = False,
        stuck_old_bootloader_on_pass2: bool = False,
        refuse_switch_to_slot_a: bool = False,
        never_return_after_reboot: bool = False,
        other_serial_only_after_reboot: str | None = None,
        has_slot: dict[str, str] | None = None,
        partition_types: dict[str, str] | None = None,
        partition_sizes: dict[str, str] | None = None,
    ) -> None:
        self.serial = serial
        self.product = product
        self.slot_count = slot_count
        self.unlocked = unlocked
        self.current_slot = initial_slot.lstrip("_").lower()
        self.raw_initial_slot = initial_slot
        self.slot_bootloaders = dict(
            slot_bootloaders or {"a": "slider-16.0-11111111", "b": "slider-16.0-11111111"}
        )
        self.new_bootloader_version = new_bootloader_version
        self.max_download_size = max_download_size
        self.extra_devices = list(extra_devices or [])
        self.offline_polls_per_reboot = offline_polls_per_reboot
        self.stuck_slot_on_pass1 = stuck_slot_on_pass1
        self.stuck_old_bootloader_on_pass1 = stuck_old_bootloader_on_pass1
        self.stuck_slot_on_pass2 = stuck_slot_on_pass2
        self.stuck_old_bootloader_on_pass2 = stuck_old_bootloader_on_pass2
        self.refuse_switch_to_slot_a = refuse_switch_to_slot_a
        self.never_return_after_reboot = never_return_after_reboot
        self.other_serial_only_after_reboot = other_serial_only_after_reboot
        self.has_slot = dict(has_slot or {})
        self.partition_types = dict(partition_types or {})
        self.partition_sizes = dict(partition_sizes or {})

        self.calls: list[list[str]] = []
        self.reboot_count = 0
        self.pending_offline_polls = 0
        self.slot_a_verified_before_super = False
        self.first_getvar_slot_done = False

    def _other(self) -> str:
        return "b" if self.current_slot == "a" else "a"

    def __call__(self, cmd: list[str], **kwargs):
        self.calls.append(list(cmd))
        args = cmd[1:]

        if args == ["devices"]:
            if self.reboot_count > 0 and self.never_return_after_reboot:
                out = ""
                if self.other_serial_only_after_reboot:
                    out = f"{self.other_serial_only_after_reboot}\tfastboot\n"
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            if self.pending_offline_polls > 0:
                self.pending_offline_polls -= 1
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            lines = [f"{self.serial}\tfastboot"]
            lines.extend(f"{s}\tfastboot" for s in self.extra_devices)
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(lines) + "\n", stderr="")

        # All non-`devices` commands in live mode MUST pass `-s <serial>`
        if len(args) >= 2 and args[0] == "-s":
            target_serial = args[1]
            if target_serial != self.serial:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=f"unknown serial {target_serial}")
            op_args = args[2:]
        else:
            op_args = args

        if op_args[:1] == ["getvar"] and len(op_args) == 2:
            var = op_args[1]
            if var == "product":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=f"product: {self.product}\n")
            if var == "slot-count":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=f"slot-count: {self.slot_count}\n")
            if var == "unlocked":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=f"unlocked: {self.unlocked}\n")
            if var == "current-slot":
                if not self.first_getvar_slot_done:
                    self.first_getvar_slot_done = True
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="", stderr=f"current-slot: {self.raw_initial_slot}\n"
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=f"current-slot: {self.current_slot}\n")
            if var == "version-bootloader":
                bl_ver = self.slot_bootloaders[self.current_slot]
                if self.reboot_count == 1 and self.stuck_old_bootloader_on_pass1:
                    bl_ver = "slider-16.0-11111111"
                elif self.reboot_count == 2 and self.stuck_old_bootloader_on_pass2:
                    bl_ver = "slider-16.0-11111111"
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=f"version-bootloader: {bl_ver}\n")
            if var == "max-download-size":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="", stderr=f"max-download-size: {self.max_download_size}\n"
                )
            if var.startswith("has-slot:"):
                part = var.split(":", 1)[1]
                if part in self.has_slot:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="", stderr=f"{var}: {self.has_slot[part]}\n"
                    )
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="", stderr="getvar:has-slot FAILED (remote: 'GetVar Variable Not found')\n"
                )
            if var.startswith("partition-type:"):
                part = var.split(":", 1)[1]
                if part in self.partition_types:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="", stderr=f"{var}: {self.partition_types[part]}\n"
                    )
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="", stderr="getvar:partition-type FAILED (remote: 'GetVar Variable Not found')\n"
                )
            if var.startswith("partition-size:"):
                part = var.split(":", 1)[1]
                if part in self.partition_sizes:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="", stderr=f"{var}: {self.partition_sizes[part]}\n"
                    )
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="", stderr="getvar:partition-size FAILED (remote: 'GetVar Variable Not found')\n"
                )
            raise AssertionError(f"Unhandled getvar {var!r} in cmd {cmd}")

        if op_args[:3] == ["flash", "--slot=other", "bootloader"]:
            self.slot_bootloaders[self._other()] = self.new_bootloader_version
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if op_args == ["--set-active=other"]:
            if not (
                (self.reboot_count == 0 and self.stuck_slot_on_pass1)
                or (self.reboot_count == 1 and self.stuck_slot_on_pass2)
            ):
                self.current_slot = self._other()
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if op_args == ["--set-active=a"]:
            if not self.refuse_switch_to_slot_a:
                self.current_slot = "a"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if op_args == ["--set-active=b"]:
            self.current_slot = "b"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if op_args == ["reboot-bootloader"]:
            self.reboot_count += 1
            self.pending_offline_polls = self.offline_polls_per_reboot
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if op_args[:2] == ["flash", "super"]:
            if self.current_slot == "a":
                self.slot_a_verified_before_super = True
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


class TestUpdateFirmwareValidation(unittest.TestCase):
    def test_missing_images_rejected_before_any_fastboot_call(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # Non-existent directory
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(base / "does-not-exist"), "--dry-run"])
                self.assertIn("does not exist", str(ctx.exception))
                mock_run.assert_not_called()

            # Missing bootloader-*.img
            no_bl = create_firmware_dir(base / "no-bl", bootloader_name=None, include_android_info=False)
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(no_bl), "--dry-run"])
                self.assertIn("bootloader", str(ctx.exception))
                mock_run.assert_not_called()

            # Missing radio-*.img
            no_radio = create_firmware_dir(base / "no-radio", radio_name=None, include_android_info=False)
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(no_radio), "--dry-run"])
                self.assertIn("radio", str(ctx.exception))
                mock_run.assert_not_called()

            # Missing super images (super_empty.img decoy must NOT count as a valid super image)
            no_super = create_firmware_dir(base / "no-super", super_chunks=None, include_decoys=True)
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(no_super), "--dry-run"])
                self.assertIn("super", str(ctx.exception))
                mock_run.assert_not_called()

            # Empty (0-byte) bootloader image
            zero_bl = create_firmware_dir(base / "zero-bl")
            (zero_bl / "bootloader-raven-slider-17.0-15681480.img").write_bytes(b"")
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(zero_bl), "--dry-run"])
                self.assertIn("empty", str(ctx.exception))
                mock_run.assert_not_called()

    def test_rejects_ambiguous_or_non_contiguous_images(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # Ambiguous: both super.img and super_1.img
            both_super = create_firmware_dir(base / "both-super", super_chunks=2, monolithic_super=True)
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(both_super)
            self.assertIn("ambiguous super", str(ctx.exception))

            # Non-contiguous super chunks (missing super_2.img)
            gapped = create_firmware_dir(base / "gapped", super_chunks=3)
            (gapped / "super_2.img").unlink()
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(gapped)
            self.assertIn("non-contiguous", str(ctx.exception))

            # Duplicate bootloader-*.img
            dup_bl = create_firmware_dir(base / "dup-bl")
            (dup_bl / "bootloader-raven-slider-17.1-99999999.img").write_bytes(b"EXTRA")
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(dup_bl)
            self.assertIn("multiple bootloader", str(ctx.exception))

    def test_product_and_version_mismatch_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fw = create_firmware_dir(base / "raven-fw", board="raven")

            # CLI --device mismatch caught before any fastboot command
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--device", "oriole", "--dry-run"])
                self.assertIn("product mismatch", str(ctx.exception))
                mock_run.assert_not_called()

            # Bootloader vs radio filename product disagreement
            bl_radio_mismatch = create_firmware_dir(
                base / "bl-radio-mismatch",
                include_android_info=False,
                include_flash_all=False,
                super_chunks=None,
                monolithic_super=True,
                bootloader_name="bootloader-raven-slider-17.0-15681480.img",
                radio_name="radio-oriole-g5123b-145971-260721-b-15910359.img",
            )
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(bl_radio_mismatch)
            self.assertIn("product mismatch", str(ctx.exception))

            # android-info.txt vs bootloader/radio filename product disagreement
            info_fn_mismatch = create_firmware_dir(
                base / "info-fn-mismatch",
                board="oriole",
                include_flash_all=False,
                super_chunks=None,
                monolithic_super=True,
                bootloader_name="bootloader-raven-slider-17.0-15681480.img",
                radio_name="radio-raven-g5123b-145971-260721-b-15910359.img",
            )
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(info_fn_mismatch)
            self.assertIn("product mismatch", str(ctx.exception))

            # flash-all.sh product disagrees with bootloader/radio filenames
            sh_mismatch = create_firmware_dir(
                base / "sh-mismatch",
                include_android_info=False,
                manifest_product="oriole",
                bootloader_name="bootloader-raven-slider-17.0-15681480.img",
                radio_name="radio-raven-g5123b-145971-260721-b-15910359.img",
            )
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(sh_mismatch)
            self.assertIn("product mismatch", str(ctx.exception))

            # Multi-board android-info.txt (`raven|oriole`) with oriole images accepts oriole, rejects raven
            multi = create_firmware_dir(
                base / "multi-fw",
                board="raven|oriole",
                manifest_product="oriole",
                bootloader_name="bootloader-oriole-slider-17.0-15681480.img",
                radio_name="radio-oriole-g5123b-145971-260721-b-15910359.img",
            )
            bundle = ufw.validate_firmware_dir(multi, expected_device="oriole")
            self.assertEqual(bundle.android_info.boards, ("raven", "oriole"))
            self.assertEqual(bundle.expected_products, ("oriole",))
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(multi, expected_device="raven")
            self.assertIn("product mismatch", str(ctx.exception))

            # Fail closed when NO product can be determined from bundle or CLI
            no_product = create_firmware_dir(
                base / "no-product",
                include_android_info=False,
                include_flash_all=False,
                super_chunks=None,
                monolithic_super=True,
                bootloader_name="bootloader-custom.img",
                radio_name="radio-custom.img",
            )
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(no_product)
            self.assertIn("could not determine target product", str(ctx.exception))

            # Bootloader version mismatch vs android-info.txt
            bad_bl_ver = create_firmware_dir(base / "bad-bl-ver", version_bootloader="slider-18.0-99999999")
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(bad_bl_ver)
            self.assertIn("version-bootloader", str(ctx.exception))

            # Radio version mismatch vs android-info.txt
            bad_radio_ver = create_firmware_dir(base / "bad-radio-ver", version_baseband="g5123b-999999-999999")
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(bad_radio_ver)
            self.assertIn("version-baseband", str(ctx.exception))

    def test_split_super_missing_last_chunk_and_missing_manifest_rejected_before_fastboot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # Missing last chunk (super_17.img missing when flash-all.sh expects 17)
            missing_last_sh = create_firmware_dir(
                base / "missing-17-sh",
                super_chunks=16,
                manifest_super_count=17,
                include_flash_all=True,
            )
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(missing_last_sh), "--reboot-wait", "0"])
                self.assertIn("expects 17", str(ctx.exception))
                mock_run.assert_not_called()

            # Missing last chunk when script.txt expects 17
            missing_last_script = create_firmware_dir(
                base / "missing-17-script",
                super_chunks=16,
                manifest_super_count=17,
                include_flash_all=False,
                include_script_txt=True,
            )
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(missing_last_script), "--reboot-wait", "0"])
                self.assertIn("expects 17", str(ctx.exception))
                mock_run.assert_not_called()

            # Split super with NO flash-all.sh, NO script.txt, and NO --super-count -> fail closed!
            no_manifest = create_firmware_dir(
                base / "no-manifest-split",
                super_chunks=3,
                include_flash_all=False,
                include_script_txt=False,
            )
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(no_manifest), "--dry-run"])
                msg = str(ctx.exception)
                self.assertIn("flash-all.sh", msg)
                self.assertIn("script.txt", msg)
                self.assertIn("--super-count", msg)
                mock_run.assert_not_called()

            # Same directory succeeds when explicit --super-count 3 is supplied
            bundle = ufw.validate_firmware_dir(no_manifest, super_count=3)
            self.assertTrue(bundle.super_is_split)
            self.assertEqual(len(bundle.super_imgs), 3)

            # Explicit --super-count 4 rejects 3 chunks
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(no_manifest, super_count=4)
            self.assertIn("expects 4", str(ctx.exception))

            # Monolithic super.img does NOT need flash-all.sh, script.txt, or --super-count
            mono = create_firmware_dir(
                base / "mono-no-manifest",
                super_chunks=None,
                monolithic_super=True,
                include_flash_all=False,
                include_script_txt=False,
            )
            mono_bundle = ufw.validate_firmware_dir(mono)
            self.assertFalse(mono_bundle.super_is_split)
            self.assertEqual(len(mono_bundle.super_imgs), 1)

            # Conflicting flash-all.sh vs script.txt fails closed
            conflict = create_firmware_dir(
                base / "conflict-manifests",
                super_chunks=3,
                include_flash_all=True,
                include_script_txt=True,
            )
            (conflict / "script.txt").write_text(
                _build_script_txt(product="raven", max_download_size="0xf900000", super_count=4),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(conflict)
            self.assertIn("mismatch", str(ctx.exception))

    def test_super_count_cannot_bypass_known_manifest_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # Two-chunk flash-all.sh with only super_1.img present must reject --super-count 1!
            partial_sh = create_firmware_dir(
                base / "partial-sh",
                super_chunks=1,
                manifest_super_count=2,
                include_flash_all=True,
            )
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(partial_sh), "--super-count", "1", "--reboot-wait", "0"])
                self.assertIn("mismatch", str(ctx.exception))
                self.assertIn("2", str(ctx.exception))
                mock_run.assert_not_called()

            # Two-chunk script.txt with only super_1.img present must also reject --super-count 1!
            partial_script = create_firmware_dir(
                base / "partial-script",
                super_chunks=1,
                manifest_super_count=2,
                include_flash_all=False,
                include_script_txt=True,
            )
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(partial_script), "--super-count", "1", "--reboot-wait", "0"])
                self.assertIn("mismatch", str(ctx.exception))
                mock_run.assert_not_called()

            # Passing --super-count matching the manifest count succeeds when all chunks are present
            complete_sh = create_firmware_dir(
                base / "complete-sh",
                super_chunks=2,
                manifest_super_count=2,
                include_flash_all=True,
            )
            bundle = ufw.validate_firmware_dir(complete_sh, super_count=2)
            self.assertEqual(len(bundle.super_imgs), 2)

    def test_unparseable_bootloader_filename_fails_closed_unless_expected_bootloader_provided(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # Recognizable raven radio filename + unparseable bootloader filename + no version-bootloader anywhere
            fw = create_firmware_dir(
                base / "unparseable-bl",
                board="raven",
                version_bootloader=None,
                include_flash_all=False,
                include_script_txt=False,
                super_chunks=None,
                monolithic_super=True,
                bootloader_name="bootloader-custom.img",
                radio_name="radio-raven-g5123b-145971-260721-b-15910359.img",
            )
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
                self.assertIn("version-bootloader", str(ctx.exception))
                self.assertIn("--expected-bootloader", str(ctx.exception))
                mock_run.assert_not_called()

            # Supplying --expected-bootloader succeeds and verifies getvar version-bootloader on BOTH passes!
            fake_dev = FakePixelFastboot(
                serial="DEV1",
                product="raven",
                initial_slot="a",
                new_bootloader_version="slider-17.0-15681480",
            )
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_dev),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = ufw.main(
                    [
                        "--firmware-dir",
                        str(fw),
                        "--serial",
                        "DEV1",
                        "--expected-bootloader",
                        "slider-17.0-15681480",
                        "--reboot-wait",
                        "0",
                    ]
                )
            self.assertEqual(rc, 0)
            bl_ver_queries = [c for c in fake_dev.calls if c[-2:] == ["getvar", "version-bootloader"]]
            # 1 pre-flash anti-rollback check + 2 post-reboot verification checks (pass 1 & pass 2).
            self.assertEqual(len(bl_ver_queries), 3)

            # With --expected-bootloader, stale bootloader after pass 1 still aborts BEFORE pass 2
            stale_dev = FakePixelFastboot(
                serial="DEV1",
                product="raven",
                initial_slot="a",
                stuck_old_bootloader_on_pass1=True,
            )
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=stale_dev),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(
                        [
                            "--firmware-dir",
                            str(fw),
                            "--serial",
                            "DEV1",
                            "--expected-bootloader",
                            "slider-17.0-15681480",
                            "--reboot-wait",
                            "0",
                        ]
                    )
            self.assertIn("bootloader version verification failed", str(ctx.exception))
            self.assertEqual(len([c for c in stale_dev.calls if "bootloader" in c]), 1)

            # Disagreement between --expected-bootloader and bootloader filename fails closed
            standard_fw = create_firmware_dir(
                base / "std-fw",
                super_chunks=None,
                monolithic_super=True,
                include_flash_all=False,
            )
            with mock.patch.object(ufw.subprocess, "run") as mock_run:
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(
                        [
                            "--firmware-dir",
                            str(standard_fw),
                            "--expected-bootloader",
                            "slider-18.0-99999999",
                            "--dry-run",
                        ]
                    )
                self.assertIn("version-bootloader mismatch", str(ctx.exception))
                mock_run.assert_not_called()

            # Manifest flash-all.sh bootloader filename supplies expected version and cross-checks mismatches
            manifest_bl = create_firmware_dir(
                base / "manifest-bl",
                board="raven",
                version_bootloader=None,
                include_flash_all=False,
                super_chunks=None,
                monolithic_super=True,
                bootloader_name="bootloader-custom.img",
                radio_name="radio-raven-g5123b-145971-260721-b-15910359.img",
            )
            (manifest_bl / "flash-all.sh").write_text(
                _build_flash_all_sh(
                    product="raven",
                    bootloader_name="bootloader-raven-slider-17.0-15681480.img",
                    max_download_size=None,
                    super_count=None,
                ),
                encoding="utf-8",
            )
            bundle = ufw.validate_firmware_dir(manifest_bl)
            self.assertEqual(bundle.expected_bootloader_versions, ("slider-17.0-15681480",))
            with self.assertRaises(SystemExit) as ctx:
                ufw.validate_firmware_dir(manifest_bl, expected_bootloader="slider-18.0-99999999")
            self.assertIn("version-bootloader mismatch", str(ctx.exception))

            # Defense-in-depth: build_firmware_plan refuses an empty expected_bootloader_versions directly
            empty_ver_bundle = ufw.FirmwareBundle(
                firmware_dir=fw,
                bootloader_img=fw / "bootloader-custom.img",
                radio_img=fw / "radio-raven-g5123b-145971-260721-b-15910359.img",
                super_imgs=(fw / "super.img",),
                super_is_split=False,
                expected_products=("raven",),
                expected_bootloader_versions=(),
                android_info=None,
                manifest=None,
            )
            with self.assertRaises(SystemExit) as ctx:
                ufw.build_firmware_plan(empty_ver_bundle)
            self.assertIn("version-bootloader", str(ctx.exception))

    def test_oriole_device_rejects_raven_firmware_without_android_info_or_device_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(
                pathlib.Path(td) / "raven-no-info",
                include_android_info=False,
                include_flash_all=False,
                include_script_txt=False,
                super_chunks=None,
                monolithic_super=True,
                bootloader_name="bootloader-raven-slider-17.0-15681480.img",
                radio_name="radio-raven-g5123b-145971-260721-b-15910359.img",
            )
            fake_dev = FakePixelFastboot(serial="ORIOLE1", product="oriole")

            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_dev),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])

            self.assertIn("product mismatch", str(ctx.exception))
            self.assertIn("raven", str(ctx.exception))
            self.assertIn("oriole", str(ctx.exception))
            # Only `devices` and `getvar product` ran — zero flashes!
            self.assertEqual(
                fake_dev.calls,
                [
                    ["fastboot", "devices"],
                    ["fastboot", "-s", "ORIOLE1", "getvar", "product"],
                ],
            )

    def test_live_connected_device_product_mismatch_aborts_before_flashing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(pathlib.Path(td) / "raven-fw", board="raven")
            fake_dev = FakePixelFastboot(serial="SER1", product="oriole")

            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_dev),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
            self.assertIn("product mismatch", str(ctx.exception))
            self.assertEqual(
                fake_dev.calls,
                [
                    ["fastboot", "devices"],
                    ["fastboot", "-s", "SER1", "getvar", "product"],
                ],
            )

    def test_live_non_ab_slot_count_and_locked_bootloader_abort_before_flashing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(pathlib.Path(td) / "raven-fw", board="raven")

            # slot-count != 2
            fake_non_ab = FakePixelFastboot(serial="SER1", product="raven", slot_count="1")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_non_ab),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
            self.assertIn("slot-count=2", str(ctx.exception))
            self.assertFalse(any("flash" in c for c in fake_non_ab.calls))

            # unlocked != yes
            fake_locked = FakePixelFastboot(serial="SER1", product="raven", unlocked="no")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_locked),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
            self.assertIn("unlocked", str(ctx.exception))
            self.assertFalse(any("flash" in c for c in fake_locked.calls))

    def test_ambiguous_or_missing_fastboot_devices_without_serial_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(pathlib.Path(td) / "raven-fw", board="raven")

            # 2 devices connected, no --serial -> refuse!
            two_devs = FakePixelFastboot(serial="DEV1", extra_devices=["DEV2"])
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=two_devs),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
            self.assertIn("multiple fastboot devices", str(ctx.exception))
            self.assertIn("--serial", str(ctx.exception))
            self.assertEqual(two_devs.calls, [["fastboot", "devices"]])

            # 0 devices connected, no --serial -> refuse!
            def no_devs(cmd: list[str], **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=no_devs),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
            self.assertIn("no fastboot devices", str(ctx.exception))

            # Permission error -> refuse clearly!
            def perm_err(cmd: list[str], **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="????????????\tno permissions\n", stderr="")

            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=perm_err),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
            self.assertIn("permissions", str(ctx.exception))


class TestUpdateFirmwarePlanAndExecution(unittest.TestCase):
    def test_dry_run_command_sequence_numerical_super_and_never_touches_userdata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(pathlib.Path(td) / "raven-install", super_chunks=12, include_decoys=True)
            out_buf = io.StringIO()

            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run") as mock_run,
                contextlib.redirect_stdout(out_buf),
            ):
                rc = ufw.main(
                    [
                        "--firmware-dir",
                        str(fw),
                        "--device",
                        "raven",
                        "--serial",
                        "SERIAL123",
                        "--slot",
                        "b",
                        "--dry-run",
                    ]
                )

            self.assertEqual(rc, 0)
            mock_run.assert_not_called()

            output_text = out_buf.getvalue()
            printed_cmds = [ln[2:] for ln in output_text.splitlines() if ln.startswith("+ ")]
            bl = str(fw / "bootloader-raven-slider-17.0-15681480.img")
            radio = str(fw / "radio-raven-g5123b-145971-260721-b-15910359.img")

            expected = (
                [
                    f"fastboot -s SERIAL123 flash --slot=other bootloader {bl}",
                    "fastboot -s SERIAL123 --set-active=other",
                    "fastboot -s SERIAL123 reboot-bootloader",
                    f"fastboot -s SERIAL123 flash --slot=other bootloader {bl}",
                    "fastboot -s SERIAL123 --set-active=other",
                    "fastboot -s SERIAL123 reboot-bootloader",
                    f"fastboot -s SERIAL123 flash --slot=all radio {radio}",
                    "fastboot -s SERIAL123 reboot-bootloader",
                    "fastboot -s SERIAL123 --set-active=a",
                ]
                + [f"fastboot -s SERIAL123 flash super {fw / f'super_{i}.img'}" for i in range(1, 13)]
                + [
                    "fastboot -s SERIAL123 --set-active=b",
                ]
            )
            self.assertEqual(printed_cmds, expected)

            # Explicit invariant: numerical ordering puts super_2 before super_10
            self.assertLess(
                printed_cmds.index(f"fastboot -s SERIAL123 flash super {fw / 'super_2.img'}"),
                printed_cmds.index(f"fastboot -s SERIAL123 flash super {fw / 'super_10.img'}"),
            )

            # Explicit invariant: never erase/wipe or touch userdata, metadata, boot, vendor_boot, dtbo, vbmeta, super_empty
            joined = "\n".join(printed_cmds).lower()
            for forbidden in (
                "userdata",
                "metadata",
                "vendor_boot",
                "vendor_kernel_boot",
                "init_boot",
                "dtbo",
                "vbmeta",
                "erase",
                "format",
                " -w",
                "super_empty",
                "boot.img",
            ):
                self.assertNotIn(forbidden, joined)

            # Operator slot-successful note is displayed at completion
            self.assertIn("slot-successful", output_text)
            self.assertIn("BOOTCTRL_BACKEND=devinfo", output_text)
            self.assertIn("BOOTCTRL_BACKEND=none", output_text)
            self.assertIn("slot-retry-count", output_text)

    def test_dual_slot_bootloader_ordering_invariant(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(
                pathlib.Path(td) / "fw",
                super_chunks=None,
                monolithic_super=True,
                include_flash_all=False,
            )
            bundle = ufw.validate_firmware_dir(fw)
            steps = ufw.build_firmware_plan(bundle, restore_slot="a", reboot=True)
            arg_list = [s.args for s in steps]

            bl_indices = [i for i, a in enumerate(arg_list) if len(a) >= 3 and a[0] == "flash" and "bootloader" in a]
            self.assertEqual(len(bl_indices), 2)
            first_bl, second_bl = bl_indices

            # Both bootloader flashes MUST target --slot=other
            self.assertEqual(arg_list[first_bl][:3], ("flash", "--slot=other", "bootloader"))
            self.assertEqual(arg_list[second_bl][:3], ("flash", "--slot=other", "bootloader"))

            # Between pass 1 and pass 2: flip active slot, reboot-bootloader, verify slot + version
            self.assertEqual(arg_list[first_bl + 1], ("--set-active=other",))
            self.assertEqual(arg_list[first_bl + 2], ("reboot-bootloader",))
            self.assertTrue(steps[first_bl + 2].wait_for_device_after)
            self.assertEqual(steps[first_bl + 2].verify_slot_after, "other")
            self.assertTrue(steps[first_bl + 2].verify_bootloader_version_after)
            self.assertEqual(second_bl, first_bl + 3)

            # After pass 2: flip back to original slot, reboot-bootloader, verify original slot + version
            self.assertEqual(arg_list[second_bl + 1], ("--set-active=other",))
            self.assertEqual(arg_list[second_bl + 2], ("reboot-bootloader",))
            self.assertTrue(steps[second_bl + 2].wait_for_device_after)
            self.assertEqual(steps[second_bl + 2].verify_slot_after, "initial")
            self.assertTrue(steps[second_bl + 2].verify_bootloader_version_after)

            radio_idx = next(i for i, a in enumerate(arg_list) if "radio" in a)
            super_idx = next(i for i, a in enumerate(arg_list) if "super" in a)
            self.assertGreater(radio_idx, second_bl + 2)
            self.assertGreater(super_idx, radio_idx)
            self.assertEqual(arg_list[-2], ("--set-active=a",))
            self.assertEqual(arg_list[-1], ("reboot",))

    def test_skip_super_and_only_bootloader_radio_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(
                pathlib.Path(td) / "bl-radio-only",
                super_chunks=None,
                include_android_info=False,
                include_flash_all=False,
            )
            outputs: list[list[str]] = []

            for flag in ("--skip-super", "--only-bootloader-radio"):
                buf = io.StringIO()
                with (
                    mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                    mock.patch.object(ufw.subprocess, "run") as mock_run,
                    contextlib.redirect_stdout(buf),
                ):
                    rc = ufw.main(["--firmware-dir", str(fw), flag, "--slot", "a", "--dry-run"])
                self.assertEqual(rc, 0)
                mock_run.assert_not_called()
                cmds = [ln[2:] for ln in buf.getvalue().splitlines() if ln.startswith("+ ")]
                self.assertFalse(any(" super " in c for c in cmds))
                self.assertTrue(any(" bootloader " in c for c in cmds))
                self.assertTrue(any(" radio " in c for c in cmds))
                self.assertEqual(cmds[-1], "fastboot --set-active=a")
                outputs.append(cmds)

            self.assertEqual(outputs[0], outputs[1])

    def test_starting_on_slot_b_pins_serial_switches_to_slot_a_for_split_super_and_restores_b(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(pathlib.Path(td) / "live-fw", super_chunks=2)
            fake_dev = FakePixelFastboot(serial="PINNED99", product="raven", initial_slot="_b")

            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_dev),
                mock.patch.object(ufw.time, "sleep") as mock_sleep,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                # Omit --serial to prove auto-pinning of the sole connected fastboot device!
                rc = ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "2.5"])

            self.assertEqual(rc, 0)
            self.assertEqual(fake_dev.current_slot, "b")
            self.assertTrue(fake_dev.slot_a_verified_before_super)
            self.assertEqual(fake_dev.slot_bootloaders, {"a": "slider-17.0-15681480", "b": "slider-17.0-15681480"})
            self.assertEqual(mock_sleep.call_count, 3)
            mock_sleep.assert_called_with(2.5)

            # First command discovers & pins the single fastboot serial; EVERY non-`devices` command uses `-s PINNED99`
            self.assertEqual(fake_dev.calls[0], ["fastboot", "devices"])
            for cmd in fake_dev.calls:
                ufw.assert_safe_fastboot_args(cmd[1:])
                if cmd != ["fastboot", "devices"]:
                    self.assertEqual(cmd[1:3], ["-s", "PINNED99"], f"Missing pinned serial in {cmd}")

            # Verify exact split-super prerequisites: max-download-size -> --set-active=a -> getvar current-slot -> flash super_1..2 -> --set-active=b
            set_a_idx = fake_dev.calls.index(["fastboot", "-s", "PINNED99", "--set-active=a"])
            super1_idx = fake_dev.calls.index(["fastboot", "-s", "PINNED99", "flash", "super", str(fw / "super_1.img")])
            super2_idx = fake_dev.calls.index(["fastboot", "-s", "PINNED99", "flash", "super", str(fw / "super_2.img")])
            max_dl_idx = fake_dev.calls.index(["fastboot", "-s", "PINNED99", "getvar", "max-download-size"])

            self.assertLess(max_dl_idx, set_a_idx)
            self.assertEqual(fake_dev.calls[set_a_idx + 1], ["fastboot", "-s", "PINNED99", "getvar", "current-slot"])
            self.assertEqual(super1_idx, set_a_idx + 2)
            self.assertEqual(super2_idx, set_a_idx + 3)
            self.assertEqual(fake_dev.calls[-1], ["fastboot", "-s", "PINNED99", "--set-active=b"])

    def test_max_download_size_manifest_exact_equality_and_chunk_size_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # Case 1: smaller than flash-all.sh required 0xf900000 -> rejected before super
            fw_manifest = create_firmware_dir(base / "fw-manifest", super_chunks=2, manifest_max_download_size="0xf900000")
            fake_small = FakePixelFastboot(serial="DEV1", max_download_size="0x8000000")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_small),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw_manifest), "--serial", "DEV1", "--reboot-wait", "0"])
            self.assertIn("max-download-size", str(ctx.exception))
            self.assertFalse(any("super" in c for c in fake_small.calls))
            self.assertNotIn(["fastboot", "-s", "DEV1", "--set-active=a"], fake_small.calls)

            # Case 2: LARGER than flash-all.sh required 0xf900000 -> also rejected (exact equality per GrapheneOS!)
            fake_large = FakePixelFastboot(serial="DEV1", max_download_size="0x10000000")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_large),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw_manifest), "--serial", "DEV1", "--reboot-wait", "0"])
            self.assertIn("does not match expected 0xf900000", str(ctx.exception))
            self.assertFalse(any("super" in c for c in fake_large.calls))
            self.assertNotIn(["fastboot", "-s", "DEV1", "--set-active=a"], fake_large.calls)

            # Case 3: equivalent hex/case formatting (`0x0F900000` == `0xf900000`) -> accepted!
            fake_equiv = FakePixelFastboot(serial="DEV1", max_download_size="0x0F900000")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_equiv),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = ufw.main(["--firmware-dir", str(fw_manifest), "--serial", "DEV1", "--reboot-wait", "0"])
            self.assertEqual(rc, 0)

            # Case 4: manifest equality satisfied (`0x800`), but actual super chunk is larger (4096 bytes) -> rejected!
            fw_oversized_chunk = create_firmware_dir(
                base / "fw-oversized",
                super_chunks=2,
                super_chunk_bytes=4096,
                manifest_max_download_size="0x800",
            )
            fake_exact_but_small = FakePixelFastboot(serial="DEV1", max_download_size="0x800")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_exact_but_small),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw_oversized_chunk), "--serial", "DEV1", "--reboot-wait", "0"])
            self.assertIn("smaller than largest super chunk", str(ctx.exception))
            self.assertFalse(any("super" in c for c in fake_exact_but_small.calls))

            # Case 5: no manifest (--super-count 2), smaller than actual super chunk file size (4096 bytes) -> rejected!
            fw_nomani = create_firmware_dir(
                base / "fw-nomani",
                super_chunks=2,
                super_chunk_bytes=4096,
                include_flash_all=False,
                include_script_txt=False,
            )
            fake_tiny = FakePixelFastboot(serial="DEV1", max_download_size="0x400")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_tiny),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(
                        [
                            "--firmware-dir",
                            str(fw_nomani),
                            "--serial",
                            "DEV1",
                            "--super-count",
                            "2",
                            "--reboot-wait",
                            "0",
                        ]
                    )
            self.assertIn("max-download-size", str(ctx.exception))
            self.assertIn("4096", str(ctx.exception))
            self.assertFalse(any("super" in c for c in fake_tiny.calls))

    def test_split_super_aborts_if_switch_to_slot_a_fails_verification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(pathlib.Path(td) / "fw", super_chunks=2)
            fake_dev = FakePixelFastboot(serial="DEV1", initial_slot="b", refuse_switch_to_slot_a=True)
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_dev),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--serial", "DEV1", "--reboot-wait", "0"])
            self.assertIn("expected current-slot='a'", str(ctx.exception))
            self.assertFalse(any("super" in c for c in fake_dev.calls))

    def test_pass1_and_pass2_reboot_verification_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(pathlib.Path(td) / "fw", super_chunks=2)

            # 1. Pass 1 reboot returns on wrong slot (did not flip from 'a' to 'b') -> aborts BEFORE pass 2
            wrong_slot_p1 = FakePixelFastboot(serial="DEV1", initial_slot="a", stuck_slot_on_pass1=True)
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=wrong_slot_p1),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--serial", "DEV1", "--reboot-wait", "0"])
            self.assertIn("expected current-slot='b'", str(ctx.exception))
            bl_flashes = [c for c in wrong_slot_p1.calls if "bootloader" in c]
            self.assertEqual(len(bl_flashes), 1)

            # 2. Pass 1 reboot returns with old version-bootloader -> aborts BEFORE pass 2
            old_bl_p1 = FakePixelFastboot(serial="DEV1", initial_slot="a", stuck_old_bootloader_on_pass1=True)
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=old_bl_p1),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--serial", "DEV1", "--reboot-wait", "0"])
            self.assertIn("bootloader version verification failed", str(ctx.exception))
            bl_flashes = [c for c in old_bl_p1.calls if "bootloader" in c]
            self.assertEqual(len(bl_flashes), 1)

            # 3. Pass 1 reboot pinned serial never returns (only unrelated serial visible) -> times out BEFORE pass 2
            missing_serial_p1 = FakePixelFastboot(
                serial="DEV1",
                initial_slot="a",
                never_return_after_reboot=True,
                other_serial_only_after_reboot="OTHER999",
            )
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=missing_serial_p1),
                mock.patch.object(ufw.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(
                        [
                            "--firmware-dir",
                            str(fw),
                            "--serial",
                            "DEV1",
                            "--reboot-wait",
                            "0",
                            "--reboot-timeout",
                            "0",
                        ]
                    )
            self.assertIn("timed out waiting for pinned fastboot device 'DEV1'", str(ctx.exception))
            self.assertIn("OTHER999", str(ctx.exception))
            bl_flashes = [c for c in missing_serial_p1.calls if "bootloader" in c]
            self.assertEqual(len(bl_flashes), 1)

            # 4. Pass 1 & pass 2 succeed after transient offline polls during USB re-enumeration
            slow_usb = FakePixelFastboot(serial="DEV1", initial_slot="a", offline_polls_per_reboot=2)
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=slow_usb),
                mock.patch.object(ufw.time, "sleep") as mock_sleep,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = ufw.main(
                    [
                        "--firmware-dir",
                        str(fw),
                        "--serial",
                        "DEV1",
                        "--reboot-wait",
                        "0",
                        "--reboot-timeout",
                        "10",
                    ]
                )
            self.assertEqual(rc, 0)
            # 3 reboots * 2 offline polls each = 6 poll sleeps
            self.assertEqual(mock_sleep.call_count, 6)

            # 5. Pass 2 reboot returns on wrong slot -> aborts BEFORE radio/super
            wrong_slot_p2 = FakePixelFastboot(serial="DEV1", initial_slot="b", stuck_slot_on_pass2=True)
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=wrong_slot_p2),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--serial", "DEV1", "--reboot-wait", "0"])
            self.assertIn("expected current-slot='b'", str(ctx.exception))
            self.assertFalse(any("radio" in c for c in wrong_slot_p2.calls))
            self.assertFalse(any("super" in c for c in wrong_slot_p2.calls))

    def test_live_fastboot_failure_stops_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(pathlib.Path(td) / "fail-fw", super_chunks=2)
            executed: list[list[str]] = []

            def fake_run(cmd: list[str], **kwargs):
                executed.append(cmd)
                if cmd[1:] == ["devices"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="DEV1\tfastboot\n", stderr="")
                if cmd[-2:] == ["getvar", "product"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="product: raven\n")
                if cmd[-2:] == ["getvar", "slot-count"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="slot-count: 2\n")
                if cmd[-2:] == ["getvar", "unlocked"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="unlocked: yes\n")
                if cmd[-2:] == ["getvar", "version-bootloader"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="version-bootloader: slider-16.0-11111111\n")
                if cmd[-2:] == ["getvar", "current-slot"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="current-slot: a\n")
                # Fail on first bootloader flash
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="FAILED")

            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_run),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
            self.assertIn("exit code 1", str(ctx.exception))
            # Stopped right after the 1st mutating command (devices + 5 getvars + 1 failed flash = 7)
            self.assertEqual(len(executed), 7)

    def test_slot_successful_note_in_help_text(self) -> None:
        help_text = ufw.build_arg_parser().format_help()
        self.assertIn("slot-successful", help_text)
        self.assertIn("BOOTCTRL_BACKEND=devinfo", help_text)
        self.assertIn("raven", help_text)
        self.assertIn("BOOTCTRL_BACKEND=none", help_text)
        self.assertIn("oriole", help_text)
        self.assertIn("rango", help_text)
        self.assertIn("init_boot", help_text)
        self.assertIn("vendor_kernel_boot", help_text)
        self.assertIn("slot-retry-count", help_text)

    def test_rango_install_2026120600_layout_and_partition_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bl_ver = "deepspace-17.4-16075580"
            bb_ver = "g5400i-150000-261201-B-16075580"
            fw = create_firmware_dir(
                pathlib.Path(td) / "rango-install-2026120600",
                board="rango",
                bootloader_name=f"bootloader-rango-{bl_ver}.img",
                radio_name="radio-rango-g5400i-150000-261201-b-16075580.img",
                super_chunks=18,
                include_android_info=True,
                include_flash_all=True,
                include_script_txt=True,
                manifest_product="rango",
                manifest_super_count=18,
                manifest_max_download_size="0xf900000",
                version_bootloader=bl_ver,
                version_baseband=bb_ver,
                extra_android_info_lines=(
                    "require partition-exists=vendor_kernel_boot",
                    "require partition-exists=init_boot",
                ),
                include_decoys=True,
            )

            bundle = ufw.validate_firmware_dir(fw, expected_device="rango")
            self.assertEqual(bundle.expected_products, ("rango",))
            self.assertEqual(bundle.expected_bootloader_versions, (bl_ver,))
            self.assertTrue(bundle.super_is_split)
            self.assertEqual(len(bundle.super_imgs), 18)
            self.assertEqual(bundle.super_imgs[0].name, "super_1.img")
            self.assertEqual(bundle.super_imgs[1].name, "super_2.img")
            self.assertEqual(bundle.super_imgs[9].name, "super_10.img")
            self.assertEqual(bundle.super_imgs[17].name, "super_18.img")
            self.assertIsNotNone(bundle.android_info)
            assert bundle.android_info is not None
            self.assertEqual(bundle.android_info.boards, ("rango",))
            self.assertEqual(bundle.android_info.required_partitions, ("vendor_kernel_boot", "init_boot"))

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run") as mock_run,
                contextlib.redirect_stdout(out_buf),
                contextlib.redirect_stderr(err_buf),
            ):
                rc = ufw.main(
                    [
                        "--firmware-dir",
                        str(fw),
                        "--device",
                        "rango",
                        "--serial",
                        "RANGOTEST00001",
                        "--slot",
                        "a",
                        "--dry-run",
                    ]
                )

            self.assertEqual(rc, 0)
            self.assertEqual(err_buf.getvalue(), "")
            mock_run.assert_not_called()

            out_text = out_buf.getvalue()
            self.assertIn("init_boot", out_text)
            self.assertIn("vendor_kernel_boot", out_text)

            printed_cmds = [ln[2:] for ln in out_text.splitlines() if ln.startswith("+ ")]
            self.assertLess(
                printed_cmds.index(f"fastboot -s RANGOTEST00001 flash super {fw / 'super_2.img'}"),
                printed_cmds.index(f"fastboot -s RANGOTEST00001 flash super {fw / 'super_10.img'}"),
            )
            self.assertLess(
                printed_cmds.index(f"fastboot -s RANGOTEST00001 flash super {fw / 'super_10.img'}"),
                printed_cmds.index(f"fastboot -s RANGOTEST00001 flash super {fw / 'super_18.img'}"),
            )
            joined = "\n".join(printed_cmds).lower()
            for forbidden in (
                "userdata",
                "metadata",
                "vendor_boot",
                "vendor_kernel_boot",
                "init_boot",
                "dtbo",
                "vbmeta",
                "boot.img",
            ):
                self.assertNotIn(forbidden, joined)

    def test_required_partitions_enforced_in_live_preflight_before_any_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(
                pathlib.Path(td) / "rango-live-req",
                board="rango",
                bootloader_name="bootloader-rango-deepspace-17.4-16433848.img",
                radio_name="radio-rango-g5400i-260604-260807-b-16035863.img",
                version_bootloader="deepspace-17.4-16433848",
                version_baseband="g5400i-260604-260807-B-16035863",
                super_chunks=2,
                manifest_max_download_size="0x10000000",
                extra_android_info_lines=(
                    "require partition-exists=vendor_kernel_boot",
                    "require partition-exists=init_boot",
                    "require partition-exists=super",
                ),
            )

            # 1. Missing required partition -> aborts before ANY flash or slot change!
            fake_missing = FakePixelFastboot(
                serial="RANGOTEST00001",
                product="rango",
                initial_slot="b",
                slot_bootloaders={"a": "deepspace-17.4-16119390", "b": "deepspace-17.4-16119390"},
                new_bootloader_version="deepspace-17.4-16433848",
                max_download_size="0x10000000",
                has_slot={"vendor_kernel_boot": "yes", "init_boot": "yes", "super": "no"},
                partition_types={"init_boot_b": "raw", "super": "raw"},
                partition_sizes={"vendor_kernel_boot_b": "0x0"},
            )
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_missing),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(
                        [
                            "--firmware-dir",
                            str(fw),
                            "--device",
                            "rango",
                            "--serial",
                            "RANGOTEST00001",
                            "--reboot-wait",
                            "0",
                        ]
                    )
            self.assertIn("vendor_kernel_boot", str(ctx.exception))
            self.assertIn("vendor_kernel_boot_b", str(ctx.exception))
            self.assertFalse(any("flash" in c for c in fake_missing.calls))
            self.assertFalse(any(any(arg.startswith("--set-active") for arg in c) for c in fake_missing.calls))

            # 2. All required partitions present (mix of partition-type and partition-size fallback) -> succeeds!
            fake_ok = FakePixelFastboot(
                serial="RANGOTEST00001",
                product="rango",
                initial_slot="b",
                slot_bootloaders={"a": "deepspace-17.4-16119390", "b": "deepspace-17.4-16119390"},
                new_bootloader_version="deepspace-17.4-16433848",
                max_download_size="0x10000000",
                has_slot={"vendor_kernel_boot": "yes", "init_boot": "yes", "super": "no"},
                partition_types={"vendor_kernel_boot_b": "raw", "super": "raw"},
                partition_sizes={"init_boot_b": "0x800000"},
            )
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_ok),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = ufw.main(
                    [
                        "--firmware-dir",
                        str(fw),
                        "--device",
                        "rango",
                        "--serial",
                        "RANGOTEST00001",
                        "--reboot-wait",
                        "0",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn(
                ["fastboot", "-s", "RANGOTEST00001", "getvar", "partition-type:vendor_kernel_boot_b"],
                fake_ok.calls,
            )
            self.assertIn(
                ["fastboot", "-s", "RANGOTEST00001", "getvar", "partition-size:init_boot_b"],
                fake_ok.calls,
            )


class TestSafetyGuardrail(unittest.TestCase):
    def test_guardrail_rejects_userdata_metadata_boot_and_destructive_ops(self) -> None:
        # `fastboot devices` (exact) is permitted for serial discovery & reboot polling.
        ufw.assert_safe_fastboot_args(["devices"])

        dangerous_commands = [
            ["erase", "userdata"],
            ["format", "userdata"],
            ["flash", "userdata", "rootfs.ext4"],
            ["erase", "metadata"],
            ["flash", "metadata", "metadata.img"],
            ["flash", "boot", "boot.img"],
            ["flash", "boot_a", "boot.img"],
            ["flash", "boot_b", "boot.img"],
            ["flash", "--slot=a", "boot", "boot.img"],
            ["flash", "vendor_boot", "vendor_boot.img"],
            ["flash", "vendor_boot_a", "vendor_boot.img"],
            ["flash", "vendor_boot_b", "vendor_boot.img"],
            ["flash", "vendor_kernel_boot", "vendor_kernel_boot.img"],
            ["flash", "vendor_kernel_boot_a", "vendor_kernel_boot.img"],
            ["flash", "vendor_kernel_boot_b", "vendor_kernel_boot.img"],
            ["flash", "init_boot", "init_boot.img"],
            ["flash", "init_boot_a", "init_boot.img"],
            ["flash", "init_boot_b", "init_boot.img"],
            ["flash", "dtbo", "dtbo.img"],
            ["flash", "dtbo_a", "dtbo.img"],
            ["flash", "dtbo_b", "dtbo.img"],
            ["flash", "vbmeta", "vbmeta.img"],
            ["flash", "vbmeta_b", "vbmeta.img"],
            ["flash", "devinfo", "devinfo.img"],
            ["flash", "misc", "misc.img"],
            ["flash", "ta", "ta.img"],
            ["flash", "TA", "ta.img"],
            ["flash", "ltabel", "ltabel.img"],
            ["flash", "LTALabel", "ltalabel.img"],
            ["flash", "modemst1", "modemst1.img"],
            ["flash", "modemst2", "modemst2.img"],
            ["flash", "fsg", "fsg.img"],
            ["flash", "fsc", "fsc.img"],
            ["-w", "update", "image.zip"],
            ["update", "android-info.zip"],
            ["oem", "uart", "disable"],
            # Bootloader must NEVER be flashed without --slot=other
            ["flash", "bootloader", "bootloader.img"],
            ["flash", "--slot=all", "bootloader", "bootloader.img"],
            ["flash", "--slot=a", "bootloader", "bootloader.img"],
            # super is non-slotted
            ["flash", "--slot=a", "super", "super.img"],
            # `devices` must not take extra flags or -s
            ["devices", "-l"],
            ["-s", "ABC", "devices"],
            # Empty / malformed
            [],
            ["-s", "ABC"],
        ]
        for bad_args in dangerous_commands:
            with self.subTest(bad_args=bad_args):
                with self.assertRaises(ValueError):
                    ufw.assert_safe_fastboot_args(bad_args)

        for qcom_part in ("ta", "ltabel", "ltalabel", "modemst1", "modemst2", "fsg", "fsc"):
            self.assertIn(qcom_part, ufw.FORBIDDEN_PARTITIONS)

    def test_rejects_non_pixel_mainline_device_profiles_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_dir = pathlib.Path(td) / "empty-fw"
            empty_dir.mkdir()
            for dev in ("pdx223", "XQ-CT72", "xq-ct54"):
                with self.subTest(device=dev):
                    with mock.patch.object(ufw.subprocess, "run") as mock_run:
                        with self.assertRaises(SystemExit) as ctx:
                            ufw.main(["--firmware-dir", str(empty_dir), "--device", dev, "--dry-run"])
                    msg = str(ctx.exception)
                    self.assertIn("pdx223", msg)
                    self.assertIn("Pixel/GrapheneOS", msg)
                    self.assertIn("Newflasher", msg)
                    mock_run.assert_not_called()

            # Connected Sony Xperia device without --device also fails fast before any flash
            fw = create_firmware_dir(pathlib.Path(td) / "raven-fw", board="raven")
            fake_sony = FakePixelFastboot(serial="PDX223TEST01", product="XQ-CT72")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_sony),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--reboot-wait", "0"])
            self.assertIn("Newflasher", str(ctx.exception))
            self.assertEqual(
                fake_sony.calls,
                [
                    ["fastboot", "devices"],
                    ["fastboot", "-s", "PDX223TEST01", "getvar", "product"],
                ],
            )

    def test_strict_pixel_allowlist_rejects_unknown_empty_backend_and_foreign_dry_run_bundles(self) -> None:
        self.assertIn("cust", ufw.FORBIDDEN_PARTITIONS)
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 1. Unknown --device fails closed even in --dry-run before touching fastboot
            empty_dir = base / "empty-fw"
            empty_dir.mkdir()
            for bad_dev in ("unknown-phone", "walleye", ""):
                with self.subTest(bad_device=bad_dev):
                    with mock.patch.object(ufw.subprocess, "run") as mock_run:
                        with self.assertRaises(SystemExit) as ctx:
                            ufw.main(["--firmware-dir", str(empty_dir), "--device", bad_dev, "--dry-run"])
                    self.assertIn("Pixel/GrapheneOS", str(ctx.exception))
                    mock_run.assert_not_called()

            # 2. Foreign bundle product inferred from android-info.txt / filenames fails closed during --dry-run (no --device)!
            for label, board_name, bl_name, radio_name, inc_info in (
                (
                    "unknown-info",
                    "unknown-phone",
                    "bootloader-custom.img",
                    "radio-custom.img",
                    True,
                ),
                (
                    "pdx223-bundle",
                    "pdx223",
                    "bootloader-pdx223-8450-1.0.img",
                    "radio-pdx223-64.2.img",
                    True,
                ),
                (
                    "xun-bundle",
                    "xun",
                    "bootloader-xun-sm6225-1.0.img",
                    "radio-xun-1.0.img",
                    True,
                ),
                (
                    "unknown-filenames",
                    None,
                    "bootloader-unknownphone-1.0.img",
                    "radio-unknownphone-1.0.img",
                    False,
                ),
            ):
                with self.subTest(bundle=label):
                    fw_dir = create_firmware_dir(
                        base / label,
                        board=board_name,
                        bootloader_name=bl_name,
                        radio_name=radio_name,
                        super_chunks=None,
                        monolithic_super=True,
                        include_android_info=inc_info,
                        include_flash_all=False,
                        version_bootloader="1.0" if inc_info else None,
                        version_baseband=None,
                    )
                    with mock.patch.object(ufw.subprocess, "run") as mock_run:
                        with self.assertRaises(SystemExit) as ctx:
                            ufw.main(["--firmware-dir", str(fw_dir), "--dry-run"])
                    self.assertIn("Pixel/GrapheneOS", str(ctx.exception))
                    mock_run.assert_not_called()

            # 3. Connected unknown fastboot product fails closed before flashing
            raven_fw = create_firmware_dir(base / "raven-fw", board="raven")
            fake_unknown = FakePixelFastboot(serial="UNK1", product="unknown-phone")
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=fake_unknown),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(raven_fw), "--reboot-wait", "0"])
            self.assertIn("unknown/unsupported device 'unknown-phone'", str(ctx.exception))
            self.assertEqual(
                fake_unknown.calls,
                [
                    ["fastboot", "devices"],
                    ["fastboot", "-s", "UNK1", "getvar", "product"],
                ],
            )

            # 4. In-repo profile with empty or non-grapheneos KERNEL_BACKEND fails closed!
            mock_devices = base / "mock_devices"
            for prof_name, env_body in (
                ("emptydev", 'DEVICE_CODENAME="emptydev"\nDEVICE_NAME="Empty Backend"\nKERNEL_BACKEND=""\n'),
                ("missingbackend", 'DEVICE_CODENAME="missingbackend"\nDEVICE_NAME="No Backend"\n'),
                ("customdev", 'DEVICE_CODENAME="customdev"\nDEVICE_NAME="Custom Backend"\nKERNEL_BACKEND="custom-6.6"\n'),
                ("goodpixel", 'DEVICE_CODENAME="goodpixel"\nDEVICE_NAME="Good Pixel"\nKERNEL_BACKEND="grapheneos-6.18"\n'),
            ):
                pdir = mock_devices / prof_name
                pdir.mkdir(parents=True)
                (pdir / "device.env").write_text(env_body, encoding="utf-8")

            with mock.patch.object(ufw, "DEVICES_DIR", mock_devices):
                ufw.assert_supported_firmware_device("goodpixel")
                for bad_prof in ("emptydev", "missingbackend", "customdev", "totally-unknown"):
                    with self.subTest(mock_profile=bad_prof):
                        with self.assertRaises(SystemExit) as ctx:
                            ufw.assert_supported_firmware_device(bad_prof)
                        self.assertIn("Pixel/GrapheneOS", str(ctx.exception))

    def test_bootloader_downgrade_guard_blocks_older_and_unorderable_before_any_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = create_firmware_dir(
                pathlib.Path(td) / "fw",
                board="raven",
                bootloader_name="bootloader-raven-slider-16.4-14091529.img",
                version_bootloader="slider-16.4-14091529",
            )
            # 1. Newer live bootloader -> refuse BEFORE any flash command
            newer_dev = FakePixelFastboot(
                serial="DEV1",
                product="raven",
                slot_bootloaders={"a": "slider-17.0-15681480", "b": "slider-17.0-15681480"},
                new_bootloader_version="slider-16.4-14091529",
            )
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=newer_dev),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--skip-super", "--reboot-wait", "0"])
            self.assertIn("downgrade", str(ctx.exception).lower())
            self.assertFalse(any("flash" in c for c in newer_dev.calls))

            # 2. Unorderable / different-family live bootloader -> fail closed BEFORE any flash command
            weird_dev = FakePixelFastboot(
                serial="DEV1",
                product="raven",
                slot_bootloaders={"a": "custom-unparseable", "b": "custom-unparseable"},
                new_bootloader_version="slider-16.4-14091529",
            )
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=weird_dev),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    ufw.main(["--firmware-dir", str(fw), "--skip-super", "--reboot-wait", "0"])
            self.assertIn("anti-rollback", str(ctx.exception).lower())
            self.assertFalse(any("flash" in c for c in weird_dev.calls))

            # 3. Same-version re-flash passes cleanly without override
            same_dev = FakePixelFastboot(
                serial="DEV1",
                product="raven",
                slot_bootloaders={"a": "slider-16.4-14091529", "b": "slider-16.4-14091529"},
                new_bootloader_version="slider-16.4-14091529",
            )
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=same_dev),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = ufw.main(["--firmware-dir", str(fw), "--skip-super", "--reboot-wait", "0"])
            self.assertEqual(rc, 0)

            # 4. Explicit --allow-bootloader-downgrade permits proceeding with warning
            override_dev = FakePixelFastboot(
                serial="DEV1",
                product="raven",
                slot_bootloaders={"a": "slider-17.0-15681480", "b": "slider-17.0-15681480"},
                new_bootloader_version="slider-16.4-14091529",
            )
            err_buf = io.StringIO()
            with (
                mock.patch.object(ufw, "find_fastboot", return_value="fastboot"),
                mock.patch.object(ufw.subprocess, "run", side_effect=override_dev),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(err_buf),
            ):
                rc = ufw.main(
                    ["--firmware-dir", str(fw), "--skip-super", "--allow-bootloader-downgrade", "--reboot-wait", "0"]
                )
            self.assertEqual(rc, 0)
            self.assertIn("--allow-bootloader-downgrade", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
