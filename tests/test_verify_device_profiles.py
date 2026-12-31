#!/usr/bin/env python3
"""Tests for tools/verify_device_profiles.py (strict env parser + hardware-verification gate)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
for _p in (str(REPO_ROOT), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import verify_device_profiles as vdp  # noqa: E402
from tests._helpers import load_script_module  # noqa: E402

_BINARY_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".ico", ".wasm", ".bin", ".gz", ".zst", ".ttf", ".woff", ".woff2"}
)


def assert_tracked_repo_hygiene(tc: unittest.TestCase, *, repo_root: pathlib.Path = REPO_ROOT) -> None:
    """Assert all git-tracked files in the repo have zero committed ELF binaries and LF text endings."""
    tracked = subprocess.check_output(["git", "-C", str(repo_root), "ls-files"], text=True).splitlines()
    for rel in tracked:
        p = repo_root / rel
        if not p.is_file() or p.is_symlink():
            continue
        raw = p.read_bytes()
        tc.assertFalse(raw.startswith(b"\x7fELF"), f"compiled ELF committed in repo: {rel}")
        if p.suffix.lower() not in _BINARY_EXTS:
            tc.assertNotIn(b"\r\n", raw, f"CRLF detected in tracked file: {rel}")


def _make_valid_verified_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "schema_version": 1,
        "device": "testdev",
        "verified_on_real_hardware": True,
        "verified_date": "2026-12-01",
        "verified_by": "test-harness",
        "hardware_units": "Test Device (synthetic fixture)",
        "kernel_backend": "grapheneos-6.1",
        "kernel_commit": "0123456789abcdef0123456789abcdef01234567",
        "kernel_release": "6.1.99-headless-test",
        "is_ab_device": True,
        "boot_header_version": 4,
        "has_init_boot": False,
        "has_vendor_boot": True,
        "has_vendor_kernel_boot": False,
        "has_dtbo": True,
        "avb_hash_footer": False,
        "bootctrl_backend": "devinfo",
        "bootctrl_allow_slot_switch": True,
        "fastboot_product": "testdev",
        "bootloader_versions": ["test-bl-1.0"],
        "required_checks": {
            "bootloader_unlocked": True,
            "stage1_initramfs_boot": True,
            "debian_cold_boot_ssh": True,
            "networking_verified": True,
            "usb_recovery_console": True,
            "docker_verified": True,
            "ab_bootctrl_verified": True,
            "same_slot_ota_verified": True,
            "webusb_install_verified": True,
            "cross_slot_ota_verified": True,
        },
        "notes": "Synthetic unit test hardware verification record.",
    }
    record.update(overrides)
    return record


def _write_synthetic_device(
    root: pathlib.Path,
    codename: str,
    env_lines: list[str],
    record: dict[str, object] | str | None = None,
) -> pathlib.Path:
    dev_dir = root / "devices" / codename
    dev_dir.mkdir(parents=True, exist_ok=True)
    (dev_dir / "device.env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    if record is not None:
        raw = record if isinstance(record, str) else json.dumps(record, indent=2) + "\n"
        (dev_dir / "hardware-verification.json").write_text(raw, encoding="utf-8")
    return dev_dir


class TestVerifyDeviceProfiles(unittest.TestCase):
    def test_tracked_repo_files_lf_and_zero_elf_blobs(self) -> None:
        assert_tracked_repo_hygiene(self, repo_root=REPO_ROOT)

    def test_repo_profiles_pass_gate(self) -> None:
        errors, summary = vdp.validate_repo_devices(REPO_ROOT)
        self.assertEqual(errors, [], f"Repo profiles failed gate: {errors}")
        statuses = dict(summary)
        self.assertEqual(statuses.get("raven"), "verified")
        self.assertEqual(statuses.get("rango"), "verified")
        self.assertEqual(statuses.get("pdx223"), "verified")
        self.assertEqual(statuses.get("oriole"), "verified")
        self.assertEqual(statuses.get("xun"), "experimental")

    def test_cli_main_succeeds_and_checks_ci_devices_runtime(self) -> None:
        self.assertEqual(vdp.main(["--repo-root", str(REPO_ROOT)]), 0)
        self.assertEqual(
            vdp.main(["--repo-root", str(REPO_ROOT), "--check-ci-devices", '["raven","oriole","pdx223","rango"]']),
            0,
        )
        self.assertEqual(
            vdp.main(["--repo-root", str(REPO_ROOT), "--check-ci-devices", '["raven","xun"]']),
            1,
        )
        self.assertEqual(
            vdp.main(["--repo-root", str(REPO_ROOT), "--check-ci-devices", "[]"]),
            1,
        )

    def test_strict_env_parser_rejects_shell_constructs_before_bash(self) -> None:
        bad_cases = [
            'export FOO="bar"\n',
            'FOO="a"\nFOO="b"\n',
            'FOO="$(uname -a)"\n',
            'FOO="`id`"\n',
            'FOO="$HOME"\n',
            'FOO="unclosed\n',
            'FOO="ok" extra_token\n',
            'FOO="a\\"#evil"\n',
            '  FOO="indented"\n',
            "echo hello\n",
            "FOO=bar evil_cmd\n",
            "FOO= evil_cmd\n",
            "FOO= bar\n",
            'FOO= "bar"\n',
            "FOO=bar>out\n",
            "FOO=bar#notcomment\n",
            "FOO=#notcomment\n",
            "REQUIRED_DTB_SYMBOLS=firmware\u00a0\n",
            "FOO=bar\u00a0#notcomment\n",
            'FOO="bar"\u00a0\n',
            "FOO=(a b)\n",
            'AVB_HASH_FOOTER="${AVB_HASH_FOOTER:-1}"\n',
            "AVB_HASH_FOOTER=${AVB_HASH_FOOTER:-1}\n",
            'FASTBOOT_PRODUCTS="${FASTBOOT_PRODUCTS:-testdev}"\n',
            'REQUIRED_DTB_SYMBOLS="${SYMS:-firmware}"\n',
            'REQUIRED_DTB_SYMBOLS="firmware $$"\n',
            'FOO="$$"\n',
            'FOO="$?"\n',
            'FOO="${0:-label}"\n',
            "FOO=${1:-label}\n",
            'KERNEL_BACKEND="${PORT_BACKEND:-grapheneos-6.1}"\n',
            'DEVICE_CODENAME="${DEV:-raven}"\n',
        ]
        for case in bad_cases:
            with self.subTest(case=case.strip()):
                with self.assertRaises(ValueError):
                    vdp.parse_env_file(case, strict=True)

        # Unquoted whitespace/command injection (including leading space after `=`) must fail BEFORE invoking bash.
        for bad_line in ("DEVICE_CODENAME=testdev echo pwned", "DEVICE_CODENAME= id"):
            with self.subTest(bad_line=bad_line):
                with tempfile.TemporaryDirectory() as td:
                    root = pathlib.Path(td)
                    dev_dir = _write_synthetic_device(root, "testdev", [bad_line])
                    with mock.patch.object(vdp, "_crosscheck_with_bash") as bash_mock:
                        errors = vdp.validate_device_profile_dir(dev_dir, {}, crosscheck_bash=True)
                    bash_mock.assert_not_called()
                    self.assertTrue(errors, f"expected parse rejection for {bad_line!r}")

    def test_cli_profile_readers_ignore_lines_inside_multiline_values(self) -> None:
        import flash as flash_mod

        ufw_mod = load_script_module(TOOLS_DIR / "update-firmware.py", "ufw_multiline_test")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dev_dir = _write_synthetic_device(
                root,
                "multidev",
                [
                    'DEVICE_CODENAME="multidev"',
                    'DEVICE_NAME="Multiline Test Device"',
                    'KERNEL_BACKEND="mainline"',
                    'FASTBOOT_PRODUCTS="multidev MULTI-SKU"',
                    'BOOT_HEADER_VERSION="4"',
                    'HAS_INIT_BOOT="1"',
                    'HAS_VENDOR_BOOT="1"',
                    'HAS_VENDOR_KERNEL_BOOT="1"',
                    'HAS_DTBO="1"',
                    'AVB_HASH_FOOTER="1"',
                    'VENDOR_BOOTCONFIG="androidboot.boot_devices=1d84000.ufshc',
                    "AVB_HASH_FOOTER=0",
                    "HAS_VENDOR_KERNEL_BOOT=0",
                    'KERNEL_BACKEND=grapheneos-6.1"',
                ],
            )
            env_path = dev_dir / "device.env"

            # 1. flash._parse_profile_env preserves AVB_HASH_FOOTER=1 & HAS_VENDOR_KERNEL_BOOT=1
            prof = flash_mod._parse_profile_env(env_path)
            self.assertTrue(prof["avb_hash_footer"])
            self.assertIn("vendor_kernel_boot", prof["required_partitions"])
            self.assertEqual(prof["products"], ["multidev", "MULTI-SKU"])

            # 2. flash._required_partitions_for_device preserves 5-partition layout despite multiline content
            fake_flash_file = root / "tools" / "flash.py"
            fake_flash_file.parent.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(flash_mod, "__file__", str(fake_flash_file)):
                req = flash_mod._required_partitions_for_device("multidev")
            self.assertEqual(req, ("boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"))

            # 3. update-firmware._parse_device_env_fields preserves KERNEL_BACKEND="mainline"
            fields = ufw_mod._parse_device_env_fields(env_path)
            self.assertEqual(fields["KERNEL_BACKEND"], "mainline")
            self.assertEqual(fields["AVB_HASH_FOOTER"], "1")

            # 4. update-firmware rejects profiles using variable expansion in KERNEL_BACKEND
            bad_fw_dir = _write_synthetic_device(
                root,
                "badfw",
                [
                    'DEVICE_CODENAME="badfw"',
                    'DEVICE_NAME="Bad Firmware Profile"',
                    'KERNEL_BACKEND="${PORT_BACKEND:-grapheneos-6.1}"',
                ],
            )
            with mock.patch.object(ufw_mod, "DEVICES_DIR", root / "devices"):
                with self.assertRaises(SystemExit):
                    ufw_mod.assert_supported_firmware_device("badfw")

            # 5. Invalid, comma-separated, or non-ASCII-whitespace (NBSP) REQUIRED_DTB_SYMBOLS tokens fail the gate
            for bad_val in ("firmware bad/sym", "firmware,arch_timer", "firmware\u00a0arch_timer", "\u00a0firmware"):
                with self.subTest(bad_dtb_symbols=bad_val):
                    bad_sym_dir = _write_synthetic_device(
                        root,
                        "badsym",
                        [
                            'DEVICE_CODENAME="badsym"',
                            'DEVICE_NAME="Bad DTB Symbol"',
                            'KERNEL_BACKEND="mainline"',
                            'BOOT_HEADER_VERSION="4"',
                            'DEVICE_VERIFICATION_STATUS="experimental"',
                            f'REQUIRED_DTB_SYMBOLS="{bad_val}"',
                        ],
                    )
                    sym_errs = vdp.validate_device_profile_dir(bad_sym_dir, {}, crosscheck_bash=False)
                    self.assertTrue(any("invalid REQUIRED_DTB_SYMBOLS token" in e for e in sym_errs), sym_errs)

    def test_verified_without_hardware_record_is_blocked(self) -> None:
        base_versions = {"GRAPHENEOS_KERNEL_6_1_COMMIT": "0123456789abcdef0123456789abcdef01234567"}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dev_dir = _write_synthetic_device(
                root,
                "testdev",
                [
                    'DEVICE_CODENAME="testdev"',
                    'DEVICE_NAME="Test Phone"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="devinfo"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                ],
                record=None,
            )
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("missing hardware-verification.json" in e for e in errors), errors)

    def test_verified_valid_devinfo_record_passes(self) -> None:
        base_versions = {"GRAPHENEOS_KERNEL_6_1_COMMIT": "0123456789abcdef0123456789abcdef01234567"}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dev_dir = _write_synthetic_device(
                root,
                "testdev",
                [
                    'DEVICE_CODENAME="testdev"',
                    'DEVICE_NAME="Test Phone"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'HAS_INIT_BOOT="0"',
                    'HAS_VENDOR_BOOT="1"',
                    'HAS_VENDOR_KERNEL_BOOT="0"',
                    'HAS_DTBO="1"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="devinfo"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                ],
                record=_make_valid_verified_record(),
            )
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertEqual(errors, [])

    def test_stage7_ota_webusb_cross_slot_and_avb_footer_gates(self) -> None:
        base_versions = {"GRAPHENEOS_KERNEL_6_1_COMMIT": "0123456789abcdef0123456789abcdef01234567"}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # New device missing Stage 7 webusb/same-slot OTA and enabling default cross-slot without attestation.
            rec = _make_valid_verified_record(
                avb_hash_footer=True,
                bootctrl_allow_slot_switch=False,
                required_checks={
                    "bootloader_unlocked": True,
                    "stage1_initramfs_boot": True,
                    "debian_cold_boot_ssh": True,
                    "networking_verified": True,
                    "usb_recovery_console": True,
                    "docker_verified": True,
                    "ab_bootctrl_verified": True,
                    "same_slot_ota_verified": False,
                    "webusb_install_verified": False,
                    "cross_slot_ota_verified": False,
                },
            )
            dev_dir = _write_synthetic_device(
                root,
                "testdev",
                [
                    'DEVICE_CODENAME="testdev"',
                    'DEVICE_NAME="Test Phone"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'AVB_HASH_FOOTER="0"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="devinfo"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                    # Unset BOOTCTRL_ALLOW_SLOT_SWITCH defaults to enabled ("1")!
                ],
                record=rec,
            )
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("avb_hash_footer" in e for e in errors), errors)
            self.assertTrue(any("bootctrl_allow_slot_switch" in e for e in errors), errors)
            self.assertTrue(any("same_slot_ota_verified" in e for e in errors), errors)
            self.assertTrue(any("webusb_install_verified" in e for e in errors), errors)
            self.assertTrue(any("cross_slot_ota_verified" in e for e in errors), errors)

    def test_removing_rango_slot_switch_guard_fails_even_with_grandfather_list(self) -> None:
        base_versions = {"GRAPHENEOS_KERNEL_6_18_COMMIT": "c71d055c256c922b5a7996f3bc0364d29c398ad6"}
        rango_rec = json.loads((REPO_ROOT / "devices" / "rango" / "hardware-verification.json").read_text("utf-8"))
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            rango_env = [
                line
                for line in (REPO_ROOT / "devices" / "rango" / "device.env").read_text("utf-8").splitlines()
                if not line.startswith("BOOTCTRL_ALLOW_SLOT_SWITCH=")
            ]
            dev_dir = _write_synthetic_device(root, "rango", rango_env, record=rango_rec)
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("bootctrl_allow_slot_switch" in e for e in errors), errors)
            self.assertTrue(any("cross_slot_ota_verified" in e for e in errors), errors)

    def test_raven_is_not_grandfathered_and_requires_all_stage7_checks(self) -> None:
        self.assertNotIn("raven", vdp.PRE_GATE_GRANDFATHERED_CHECKS)
        base_versions = vdp.parse_env_file(
            (REPO_ROOT / "kernel" / "VERSIONS.env").read_text("utf-8"),
            strict=False,
            source_label="kernel/VERSIONS.env",
        )
        raven_env = (REPO_ROOT / "devices" / "raven" / "device.env").read_text("utf-8").splitlines()
        raven_rec = json.loads((REPO_ROOT / "devices" / "raven" / "hardware-verification.json").read_text("utf-8"))
        for check in ("same_slot_ota_verified", "webusb_install_verified", "cross_slot_ota_verified"):
            bad_rec = dict(raven_rec)
            bad_checks = dict(raven_rec["required_checks"])
            bad_checks[check] = False
            bad_rec["required_checks"] = bad_checks
            with tempfile.TemporaryDirectory() as td:
                dev_dir = _write_synthetic_device(pathlib.Path(td), "raven", raven_env, record=bad_rec)
                errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
                self.assertTrue(any(check in e for e in errors), f"expected {check} error, got: {errors}")

    def test_pdx223_enforces_stage7_checks_and_gpt_ab(self) -> None:
        self.assertNotIn("pdx223", vdp.PRE_GATE_GRANDFATHERED_CHECKS)
        base_versions = vdp.parse_env_file(
            (REPO_ROOT / "kernel" / "VERSIONS.env").read_text("utf-8"),
            strict=False,
            source_label="kernel/VERSIONS.env",
        )
        pdx_env = (REPO_ROOT / "devices" / "pdx223" / "device.env").read_text("utf-8").splitlines()
        pdx_rec = json.loads((REPO_ROOT / "devices" / "pdx223" / "hardware-verification.json").read_text("utf-8"))
        self.assertEqual(pdx_rec["bootctrl_backend"], "gpt-ab")
        self.assertFalse(pdx_rec["bootctrl_allow_slot_switch"])
        self.assertTrue(pdx_rec["required_checks"]["ab_bootctrl_verified"])
        self.assertTrue(pdx_rec["required_checks"]["same_slot_ota_verified"])
        self.assertTrue(pdx_rec["required_checks"]["webusb_install_verified"])

        # Turning same_slot_ota_verified or webusb_install_verified back to False must now fail closed on pdx223.
        for check in ("same_slot_ota_verified", "webusb_install_verified"):
            bad_rec = dict(pdx_rec)
            bad_checks = dict(pdx_rec["required_checks"])
            bad_checks[check] = False
            bad_rec["required_checks"] = bad_checks
            with tempfile.TemporaryDirectory() as td:
                dev_dir = _write_synthetic_device(pathlib.Path(td), "pdx223", pdx_env, record=bad_rec)
                errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
                self.assertTrue(any(check in e for e in errors), f"expected {check} error, got: {errors}")

    def test_verified_none_bootctrl_ab_device_like_pdx223(self) -> None:
        base_versions = {"MAINLINE_KERNEL_COMMIT": "v7.3.8"}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            rec = _make_valid_verified_record(
                kernel_backend="mainline",
                kernel_commit="v7.3.8",
                avb_hash_footer=True,
                bootctrl_backend="none",
                bootctrl_allow_slot_switch=False,
                fastboot_product="TEST-SKU",
                bootloader_versions=["TEST-BL-1"],
                required_checks={
                    "bootloader_unlocked": True,
                    "stage1_initramfs_boot": True,
                    "debian_cold_boot_ssh": True,
                    "networking_verified": True,
                    "usb_recovery_console": True,
                    "docker_verified": True,
                    "ab_bootctrl_verified": False,
                    "same_slot_ota_verified": True,
                    "webusb_install_verified": True,
                    "cross_slot_ota_verified": False,
                },
            )
            dev_dir = _write_synthetic_device(
                root,
                "testdev",
                [
                    'DEVICE_CODENAME="testdev"',
                    'DEVICE_NAME="Test Mainline Phone"',
                    'FASTBOOT_PRODUCTS="testdev TEST-SKU"',
                    'KERNEL_BACKEND="mainline"',
                    'BOOT_HEADER_VERSION="4"',
                    'HAS_INIT_BOOT="0"',
                    'HAS_VENDOR_BOOT="1"',
                    'HAS_VENDOR_KERNEL_BOOT="0"',
                    'HAS_DTBO="1"',
                    'AVB_HASH_FOOTER="1"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="none"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS=""',
                ],
                record=rec,
            )
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertEqual(errors, [])

            # Turning off AVB_HASH_FOOTER without updating hardware-verification.json must fail.
            no_avb_env = (dev_dir / "device.env").read_text("utf-8").replace('AVB_HASH_FOOTER="1"', 'AVB_HASH_FOOTER="0"')
            (dev_dir / "device.env").write_text(no_avb_env, encoding="utf-8")
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("avb_hash_footer" in e for e in errors), errors)
            (dev_dir / "device.env").write_text(
                no_avb_env.replace('AVB_HASH_FOOTER="0"', 'AVB_HASH_FOOTER="1"'), encoding="utf-8"
            )

            # Setting ab_bootctrl_verified=True while BOOTCTRL_BACKEND=none must fail.
            bad_rec = dict(rec)
            bad_checks = dict(rec["required_checks"])  # type: ignore[arg-type]
            bad_checks["ab_bootctrl_verified"] = True
            bad_rec["required_checks"] = bad_checks
            (dev_dir / "hardware-verification.json").write_text(json.dumps(bad_rec), encoding="utf-8")
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("ab_bootctrl_verified must be boolean false" in e for e in errors), errors)

    def test_verified_rejects_placeholders_mismatched_commit_and_bootloaders(self) -> None:
        base_versions = {"GRAPHENEOS_KERNEL_6_1_COMMIT": "0123456789abcdef0123456789abcdef01234567"}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            rec = _make_valid_verified_record(
                verified_by="TBD",
                kernel_commit="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
                fastboot_product="TESTDEV",  # wrong case vs allowlist
                bootloader_versions=["other-bl-2.0"],
            )
            dev_dir = _write_synthetic_device(
                root,
                "testdev",
                [
                    'DEVICE_CODENAME="testdev"',
                    'DEVICE_NAME="Test Phone"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="devinfo"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                ],
                record=rec,
            )
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("placeholder" in e for e in errors), errors)
            self.assertTrue(any("does not match pinned commit" in e for e in errors), errors)
            self.assertTrue(any("FASTBOOT_PRODUCTS allowlist" in e for e in errors), errors)
            self.assertTrue(any("BOOTCTRL_ALLOW_BOOTLOADERS must exactly match" in e for e in errors), errors)

    def test_verified_rejects_missing_pinned_kernel_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dev_dir = _write_synthetic_device(
                root,
                "testdev",
                [
                    'DEVICE_CODENAME="testdev"',
                    'DEVICE_NAME="Test Phone"',
                    'KERNEL_BACKEND="mainline"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="none"',
                ],
                record=_make_valid_verified_record(
                    kernel_backend="mainline",
                    bootctrl_backend="none",
                    bootctrl_allow_slot_switch=False,
                    required_checks={
                        "bootloader_unlocked": True,
                        "stage1_initramfs_boot": True,
                        "debian_cold_boot_ssh": True,
                        "networking_verified": True,
                        "usb_recovery_console": True,
                        "docker_verified": True,
                        "ab_bootctrl_verified": False,
                        "same_slot_ota_verified": True,
                        "webusb_install_verified": True,
                        "cross_slot_ota_verified": False,
                    },
                ),
            )
            errors = vdp.validate_device_profile_dir(dev_dir, {}, crosscheck_bash=False)
            self.assertTrue(any("pinned kernel commit missing" in e for e in errors), errors)

    def test_verified_rejects_float_schema_version(self) -> None:
        base_versions = {"GRAPHENEOS_KERNEL_6_1_COMMIT": "0123456789abcdef0123456789abcdef01234567"}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            raw = json.dumps(_make_valid_verified_record(), indent=2).replace(
                '"schema_version": 1', '"schema_version": 1.0'
            )
            dev_dir = _write_synthetic_device(
                root,
                "testdev",
                [
                    'DEVICE_CODENAME="testdev"',
                    'DEVICE_NAME="Test Phone"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="devinfo"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                ],
                record=raw,
            )
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("schema_version must be integer 1" in e for e in errors), errors)

    def test_experimental_blocks_bootctrl_writes_and_conflicting_hw_record(self) -> None:
        base_versions = {"GRAPHENEOS_KERNEL_6_1_COMMIT": "0123456789abcdef0123456789abcdef01234567"}
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dev_dir = _write_synthetic_device(
                root,
                "testdev",
                [
                    'DEVICE_CODENAME="testdev"',
                    'DEVICE_NAME="Test Experimental Phone"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="experimental"',
                    'BOOTCTRL_BACKEND="devinfo"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                ],
                record=_make_valid_verified_record(),
            )
            errors = vdp.validate_device_profile_dir(dev_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("must keep BOOTCTRL_BACKEND='none'" in e for e in errors), errors)
            self.assertTrue(any("must keep BOOTCTRL_ALLOW_BOOTLOADERS empty" in e for e in errors), errors)
            self.assertTrue(any("verified_on_real_hardware is true" in e for e in errors), errors)

    def test_bootloader_exact_case_and_abl_sha256_gates(self) -> None:
        base_versions = {"GRAPHENEOS_KERNEL_6_1_COMMIT": "0123456789abcdef0123456789abcdef01234567"}
        good_hash = "a" * 64
        other_hash = "b" * 64
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Exact-case drift between device.env BOOTCTRL_ALLOW_BOOTLOADERS and hardware-verification.json fails.
            case_dir = _write_synthetic_device(
                root,
                "casedev",
                [
                    'DEVICE_CODENAME="casedev"',
                    'DEVICE_NAME="Case Test"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="gpt-ab"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="TEST-BL-1.0"',
                ],
                record=_make_valid_verified_record(
                    device="casedev",
                    fastboot_product="casedev",
                    bootctrl_backend="gpt-ab",
                    bootloader_versions=["test-bl-1.0"],
                ),
            )
            case_errs = vdp.validate_device_profile_dir(case_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("BOOTCTRL_ALLOW_BOOTLOADERS must exactly match" in e for e in case_errs), case_errs)

            # 2. Matching paired BOOTCTRL_ALLOW_ABL_SHA256 + BOOTCTRL_ALLOW_XBL_SHA256 <-> abl_sha256 + xbl_sha256 passes.
            xbl_hash = "c" * 64
            ok_dir = _write_synthetic_device(
                root,
                "ablok",
                [
                    'DEVICE_CODENAME="ablok"',
                    'DEVICE_NAME="ABL OK"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="gpt-ab"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                    f'BOOTCTRL_ALLOW_ABL_SHA256="{good_hash}"',
                    f'BOOTCTRL_ALLOW_XBL_SHA256="{xbl_hash}"',
                ],
                record=_make_valid_verified_record(
                    device="ablok",
                    fastboot_product="ablok",
                    bootctrl_backend="gpt-ab",
                    abl_sha256=[good_hash],
                    xbl_sha256=[xbl_hash],
                ),
            )
            self.assertEqual(vdp.validate_device_profile_dir(ok_dir, base_versions, crosscheck_bash=False), [])

            # 2b. Unpaired BOOTCTRL_ALLOW_ABL_SHA256 without BOOTCTRL_ALLOW_XBL_SHA256 fails.
            unpaired_dir = _write_synthetic_device(
                root,
                "ablunpaired",
                [
                    'DEVICE_CODENAME="ablunpaired"',
                    'DEVICE_NAME="ABL Unpaired"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="gpt-ab"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                    f'BOOTCTRL_ALLOW_ABL_SHA256="{good_hash}"',
                ],
                record=_make_valid_verified_record(
                    device="ablunpaired",
                    fastboot_product="ablunpaired",
                    bootctrl_backend="gpt-ab",
                    abl_sha256=[good_hash],
                ),
            )
            unpaired_errs = vdp.validate_device_profile_dir(unpaired_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("same number of paired entries" in e for e in unpaired_errs), unpaired_errs)

            # 3. Mismatched or malformed (uppercase/short) abl_sha256 / xbl_sha256 fails.
            bad_abl_dir = _write_synthetic_device(
                root,
                "ablbad",
                [
                    'DEVICE_CODENAME="ablbad"',
                    'DEVICE_NAME="ABL Bad"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="gpt-ab"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                    f'BOOTCTRL_ALLOW_ABL_SHA256="{good_hash.upper()}"',
                    f'BOOTCTRL_ALLOW_XBL_SHA256="{xbl_hash.upper()}"',
                ],
                record=_make_valid_verified_record(
                    device="ablbad",
                    fastboot_product="ablbad",
                    bootctrl_backend="gpt-ab",
                    abl_sha256=[other_hash],
                    xbl_sha256=[other_hash],
                ),
            )
            bad_errs = vdp.validate_device_profile_dir(bad_abl_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("BOOTCTRL_ALLOW_ABL_SHA256[0] must be a 64-char lowercase hex" in e for e in bad_errs), bad_errs)
            self.assertTrue(any("BOOTCTRL_ALLOW_XBL_SHA256[0] must be a 64-char lowercase hex" in e for e in bad_errs), bad_errs)
            self.assertTrue(any("BOOTCTRL_ALLOW_ABL_SHA256 must exactly match" in e for e in bad_errs), bad_errs)
            self.assertTrue(any("BOOTCTRL_ALLOW_XBL_SHA256 must exactly match" in e for e in bad_errs), bad_errs)

            # 4. Explicit `"abl_sha256": null` / `"xbl_sha256": null` MUST be rejected (parity with web/scripts/sync-devices.mjs).
            null_abl_dir = _write_synthetic_device(
                root,
                "ablnull",
                [
                    'DEVICE_CODENAME="ablnull"',
                    'DEVICE_NAME="ABL Null"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="verified"',
                    'BOOTCTRL_BACKEND="gpt-ab"',
                    'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
                ],
                record=_make_valid_verified_record(
                    device="ablnull",
                    fastboot_product="ablnull",
                    bootctrl_backend="gpt-ab",
                    abl_sha256=None,
                    xbl_sha256=None,
                ),
            )
            null_errs = vdp.validate_device_profile_dir(null_abl_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("abl_sha256 must be a JSON array" in e for e in null_errs), null_errs)
            self.assertTrue(any("xbl_sha256 must be a JSON array" in e for e in null_errs), null_errs)

            # 5. Experimental device setting BOOTCTRL_ALLOW_ABL_SHA256 or BOOTCTRL_ALLOW_XBL_SHA256 fails.
            exp_abl_dir = _write_synthetic_device(
                root,
                "ablexp",
                [
                    'DEVICE_CODENAME="ablexp"',
                    'DEVICE_NAME="ABL Exp"',
                    'KERNEL_BACKEND="grapheneos-6.1"',
                    'BOOT_HEADER_VERSION="4"',
                    'DEVICE_VERIFICATION_STATUS="experimental"',
                    'BOOTCTRL_BACKEND="none"',
                    f'BOOTCTRL_ALLOW_ABL_SHA256="{good_hash}"',
                    f'BOOTCTRL_ALLOW_XBL_SHA256="{xbl_hash}"',
                ],
                record=None,
            )
            exp_errs = vdp.validate_device_profile_dir(exp_abl_dir, base_versions, crosscheck_bash=False)
            self.assertTrue(any("BOOTCTRL_ALLOW_ABL_SHA256 empty" in e for e in exp_errs), exp_errs)
            self.assertTrue(any("BOOTCTRL_ALLOW_XBL_SHA256 empty" in e for e in exp_errs), exp_errs)

    def test_docs_table_and_ci_matrix_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "README.md").write_text(
                "| Device | Codename | SoC | Status | Notes |\n"
                "|---|---|---|---|---|\n"
                "| Phone A | `alpha` | SoC | **Supported** | Bad experimental label |\n"
                "| Phone B | `beta` | SoC | **Unverified** | Bad verified label |\n"
                "| Phone C | `gamma` | SoC | **Profile ready** | Valid experimental |\n"
                "| Phone D | `delta` | SoC | **Verified live** | Valid verified |\n",
                encoding="utf-8",
            )
            ci_dir = root / ".github" / "workflows"
            ci_dir.mkdir(parents=True)
            (ci_dir / "ci.yml").write_text(
                'if [[ "${GITHUB_EVENT_NAME}" == "workflow_dispatch" ]]; then\n'
                '  DEVICES_JSON=\'["alpha","beta"]\'\n'
                "else\n"
                '  DEVICES_JSON=\'["alpha","beta"]\'\n'
                "fi\n",
                encoding="utf-8",
            )
            statuses = {"alpha": "experimental", "beta": "verified", "gamma": "experimental", "delta": "verified"}
            doc_errs = vdp.validate_docs_device_tables(root, statuses)
            self.assertEqual(len(doc_errs), 2, doc_errs)
            self.assertTrue(any("alpha" in e for e in doc_errs), doc_errs)
            self.assertTrue(any("beta" in e for e in doc_errs), doc_errs)

            ci_errs = vdp.validate_ci_default_matrices(root, statuses)
            self.assertEqual(len(ci_errs), 1, ci_errs)
            self.assertIn("alpha", ci_errs[0])

            # Missing or commented-out non-workflow_dispatch DEVICES_JSON assignment must fail closed.
            (ci_dir / "ci.yml").write_text("name: CI\njobs: {}\n", encoding="utf-8")
            missing_errs = vdp.validate_ci_default_matrices(root, statuses)
            self.assertTrue(any("no non-workflow_dispatch DEVICES_JSON" in e for e in missing_errs), missing_errs)

            (ci_dir / "ci.yml").write_text(
                'if [[ "${GITHUB_EVENT_NAME}" == "workflow_dispatch" ]]; then\n'
                '  DEVICES_JSON=\'["alpha","beta"]\'\n'
                "else\n"
                '  # DEVICES_JSON=\'["delta"]\'\n'
                "fi\n",
                encoding="utf-8",
            )
            commented_errs = vdp.validate_ci_default_matrices(root, statuses)
            self.assertTrue(any("no non-workflow_dispatch DEVICES_JSON" in e for e in commented_errs), commented_errs)

            # BUG224: nested if/fi inside workflow_dispatch must NOT reset dispatch tracking,
            # and negated != "workflow_dispatch" must STILL validate default DEVICES_JSON assignments.
            (ci_dir / "ci.yml").write_text(
                'DEVICES_JSON=\'["beta"]\'\n'
                'if [[ "${GITHUB_EVENT_NAME}" == "workflow_dispatch" ]]; then\n'
                '  if [[ "${INPUT_DEVICE}" == "all" ]]; then\n'
                '    DEVICES_JSON=\'["alpha","beta"]\'\n'
                "  fi\n"
                '  DEVICES_JSON=\'["alpha","gamma"]\'\n'
                "fi\n",
                encoding="utf-8",
            )
            self.assertEqual(vdp.validate_ci_default_matrices(root, statuses), [])

            (ci_dir / "ci.yml").write_text(
                'if [[ "${GITHUB_EVENT_NAME}" != "workflow_dispatch" ]]; then\n'
                '  DEVICES_JSON=\'["alpha","beta"]\'\n'
                "fi\n",
                encoding="utf-8",
            )
            neg_errs = vdp.validate_ci_default_matrices(root, statuses)
            self.assertEqual(len(neg_errs), 1, neg_errs)
            self.assertIn("alpha", neg_errs[0])

    def test_unreadable_hardware_verification_json_returns_validation_error(self) -> None:
        # BUG225: unreadable hardware-verification.json must return an error, never raise OSError.
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            for status in ("experimental", "bogus-status", "verified"):
                with self.subTest(status=status):
                    dev_dir = _write_synthetic_device(
                        root,
                        f"unreadable_{status.replace('-', '_')}",
                        [
                            f'DEVICE_CODENAME="unreadable_{status.replace("-", "_")}"',
                            'DEVICE_NAME="Unreadable Test"',
                            'KERNEL_BACKEND="mainline"',
                            f'DEVICE_VERIFICATION_STATUS="{status}"',
                        ],
                        record="{}",
                    )
                    hw_path = dev_dir / "hardware-verification.json"
                    orig_read_text = pathlib.Path.read_text

                    def _boom(self_path: pathlib.Path, *args: object, **kwargs: object) -> str:
                        if self_path == hw_path:
                            raise PermissionError("simulated unreadable file")
                        return orig_read_text(self_path, *args, **kwargs)  # type: ignore[arg-type]

                    with mock.patch.object(pathlib.Path, "read_text", _boom):
                        errors = vdp.validate_device_profile_dir(dev_dir, {}, crosscheck_bash=False)
                    self.assertTrue(any("invalid JSON" in e for e in errors), errors)


BASE_VERSIONS = {"GRAPHENEOS_KERNEL_6_1_COMMIT": "0123456789abcdef0123456789abcdef01234567"}


def _arch_attestation(checks: dict[str, object] | None = None, **overrides: object) -> dict[str, object]:
    arch: dict[str, object] = {
        "verified_on_real_hardware": True,
        "verified_date": "2026-12-20",
        "verified_by": "test-harness",
        "hardware_units": "Test Device (synthetic fixture)",
        "kernel_backend": "grapheneos-6.1",
        "kernel_commit": BASE_VERSIONS["GRAPHENEOS_KERNEL_6_1_COMMIT"],
        "kernel_release": "7.2.9-headless-test",
        "is_ab_device": True,
        "boot_header_version": 4,
        "has_init_boot": False,
        "has_vendor_boot": True,
        "has_vendor_kernel_boot": False,
        "has_dtbo": True,
        "avb_hash_footer": False,
        "bootctrl_backend": "none",
        "bootctrl_allow_slot_switch": False,
        "fastboot_product": "testdev",
        "bootloader_versions": ["test-bl-1.0"],
        "notes": "Synthetic Arch attestation.",
        "required_checks": {
            "bootloader_unlocked": True,
            "stage1_initramfs_boot": True,
            "os_cold_boot_ssh": True,
            "networking_verified": True,
            "usb_recovery_console": True,
            "docker_verified": True,
            "same_slot_ota_verified": True,
            "webusb_install_verified": True,
            "ab_bootctrl_verified": False,
            "cross_slot_ota_verified": False,
            **(checks or {}),
        },
    }
    arch.update(overrides)
    return arch


class TestPerDistroGate(unittest.TestCase):
    def validate(
        self, *extra_env: str, record: dict[str, object] | None = None, crosscheck_bash: bool = False
    ) -> list[str]:
        env = [
            'DEVICE_CODENAME="testdev"',
            'DEVICE_NAME="Test Phone"',
            'KERNEL_BACKEND="grapheneos-6.1"',
            'BOOT_HEADER_VERSION="4"',
            *extra_env,
        ]
        with tempfile.TemporaryDirectory() as td:
            dev_dir = _write_synthetic_device(pathlib.Path(td), "testdev", env, record)
            return vdp.validate_device_profile_dir(dev_dir, BASE_VERSIONS, crosscheck_bash=crosscheck_bash)

    def assert_error(self, errors: list[str], text: str) -> None:
        self.assertTrue(any(text in e for e in errors), f"no {text!r} in {errors}")

    def arch_verified(self, arch: object, *extra_env: str, **top: object) -> list[str]:
        """Arch verified while Debian is still experimental."""
        record = {"schema_version": 1, "device": "testdev", "distros": {"arch": arch}, **top}
        return self.validate(
            'SUPPORTED_DISTROS="debian arch"', 'ARCH_VERIFICATION_STATUS="verified"', *extra_env, record=record
        )

    def test_supported_distros(self) -> None:
        self.assertEqual(vdp.parse_supported_distros(None), ["debian"])
        self.assertEqual(vdp.parse_supported_distros("debian arch"), ["debian", "arch"])
        self.assertEqual(self.validate('SUPPORTED_DISTROS="debian arch"', crosscheck_bash=True), [])
        for value in ("", "  ", "arch", "arch debian", "debian fedora", "arch arch", "debian,arch", "debian\u00a0arch", "Arch"):
            with self.subTest(value=value):
                self.assert_error(self.validate(f'SUPPORTED_DISTROS="{value}"'), "SUPPORTED_DISTROS")

    def test_new_keys_are_literal_and_checked_against_bash(self) -> None:
        for key in ("SUPPORTED_DISTROS", "ARCH_VERIFICATION_STATUS", "EXTRA_DTB_FILES", "PANEL_DTBS"):
            with self.subTest(key=key):
                self.assertIn(key, vdp.BASH_CROSSCHECK_KEYS)
                with self.assertRaisesRegex(ValueError, "literal value"):
                    vdp.parse_env_file(f'{key}="${{OTHER:-arch}}"\n')

    @unittest.skipUnless(os.name == "posix", "the bash crosscheck only runs on POSIX hosts")
    def test_bash_crosscheck_reports_a_different_distro_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = pathlib.Path(td) / "device.env"
            env_path.write_text('SUPPORTED_DISTROS="debian arch"\n', encoding="utf-8")
            self.assertEqual(vdp._crosscheck_with_bash(env_path, None, {"SUPPORTED_DISTROS": "debian arch"}), [])
            errors = vdp._crosscheck_with_bash(env_path, None, {"SUPPORTED_DISTROS": "debian"})
        self.assert_error(errors, "parser/bash mismatch for SUPPORTED_DISTROS")

    def test_dtb_lists(self) -> None:
        good = ('EXTRA_DTB_FILES="qcom/a.dtb qcom/b.dtb"', 'PANEL_DTBS="huaxing=qcom/a.dtb boe=qcom/b.dtb"')
        self.assertEqual(self.validate(*good, crosscheck_bash=True), [])
        for bad in ("../a.dtb", "/etc/a.dtb", "a;b.dtb"):
            with self.subTest(bad=bad):
                self.assert_error(self.validate(f'EXTRA_DTB_FILES="{bad}"'), "invalid EXTRA_DTB_FILES token")
        self.assert_error(self.validate("PANEL_DTBS='$(id).dtb'"), "invalid PANEL_DTBS token")

    def test_panel_dtbs(self) -> None:
        dtbs = ('DTB_FILES="qcom/a.dtb"', 'EXTRA_DTB_FILES="qcom/b.dtb"')
        self.assertEqual(self.validate(*dtbs, 'PANEL_DTBS="one=qcom/a.dtb two=qcom/b.dtb"'), [])
        for value in ("qcom/a.dtb", "=qcom/a.dtb", "one=", "One=qcom/a.dtb", "-one=qcom/a.dtb", "x" * 33 + "=qcom/a.dtb",
                      "one=/qcom/a.dtb", "one=../a.dtb", "one=qcom/a.dts", "one=two=qcom/a.dtb", "one=qcom/a.dtb,two"):
            with self.subTest(value=value):
                self.assert_error(self.validate(*dtbs, f'PANEL_DTBS="{value}"'), "invalid PANEL_DTBS token")
        errors = self.validate(*dtbs, 'PANEL_DTBS="one=qcom/a.dtb one=qcom/b.dtb"')
        self.assert_error(errors, "duplicate PANEL_DTBS panel name: 'one'")
        self.assert_error(self.validate(*dtbs, 'PANEL_DTBS="one=qcom/c.dtb"'), "not declared in DTB_FILES")
        self.assert_error(self.validate('PANEL_DTBS="one=qcom/a.dtb"'), "not declared in DTB_FILES")

    def test_arch_codename_suffix_is_reserved(self) -> None:
        for codename, reserved in (("xun-arch", True), ("arch", False), ("xun-arch2", False), ("xunarch", False)):
            with self.subTest(codename=codename), tempfile.TemporaryDirectory() as td:
                env = [f'DEVICE_CODENAME="{codename}"', 'DEVICE_NAME="Test"', 'KERNEL_BACKEND="mainline"']
                dev_dir = _write_synthetic_device(pathlib.Path(td), codename, env)
                errors = vdp.validate_device_profile_dir(dev_dir, {}, crosscheck_bash=False)
                self.assertEqual(any("must not end in '-arch'" in e for e in errors), reserved, errors)

    def test_arch_status_needs_arch_support_and_a_known_value(self) -> None:
        for status in ("experimental", "verified"):
            with self.subTest(status=status):
                errors = self.validate(f'ARCH_VERIFICATION_STATUS="{status}"')
                self.assert_error(errors, "requires 'arch' in SUPPORTED_DISTROS")
        errors = self.validate('SUPPORTED_DISTROS="debian arch"', 'ARCH_VERIFICATION_STATUS="done"')
        self.assert_error(errors, "unsupported ARCH_VERIFICATION_STATUS")

    def test_arch_verified_needs_an_attestation(self) -> None:
        env = ('SUPPORTED_DISTROS="debian arch"', 'ARCH_VERIFICATION_STATUS="verified"')
        self.assert_error(self.validate(*env), "missing hardware-verification.json")
        record: dict[str, object] = {"schema_version": 1, "device": "testdev"}
        self.assert_error(self.validate(*env, record=record), "requires a distros.arch attestation")
        self.assert_error(self.arch_verified("yes"), "distros.arch must be a JSON object")
        self.assert_error(self.validate(*env, record={**record, "distros": []}), "distros must be a JSON object")
        self.assert_error(self.validate(*env, record={**record, "distros": {"fedora": {}}}), "distros.fedora")

    def test_arch_verified_passes_and_every_check_counts(self) -> None:
        self.assertEqual(self.arch_verified(_arch_attestation()), [])
        checks = _arch_attestation()["required_checks"]
        assert isinstance(checks, dict)
        for name, value in checks.items():
            for bad in (not value, None, int(value)):
                with self.subTest(check=name, bad=bad):
                    errors = self.arch_verified(_arch_attestation({name: bad}))
                    self.assert_error(errors, f"required_checks.{name} must be boolean {str(value).lower()}")

    def test_arch_attestation_fields(self) -> None:
        for field, bad in (
            ("verified_on_real_hardware", "true"),
            ("verified_on_real_hardware", 1),
            ("verified_date", "20 Dec 2026"),
            ("verified_date", "2026-02-30"),
            ("verified_by", "TBD"),
            ("hardware_units", ""),
            ("kernel_release", None),
            ("notes", "todo"),
            ("required_checks", []),
            ("kernel_backend", "mainline"),
            ("kernel_commit", "deadbeef" * 5),
            ("boot_header_version", 3),
            ("boot_header_version", "4"),
            ("bootctrl_backend", "gpt-ab"),
            ("fastboot_product", "otherdev"),
            ("bootloader_versions", []),
            ("bootloader_versions", "test-bl-1.0"),
            ("bootloader_versions", [""]),
            ("bootloader_versions", ["TBD"]),
        ):
            with self.subTest(field=field, bad=bad):
                self.assert_error(self.arch_verified(_arch_attestation(**{field: bad})), field)
        for field in (
            "is_ab_device",
            "has_init_boot",
            "has_vendor_boot",
            "has_vendor_kernel_boot",
            "has_dtbo",
            "avb_hash_footer",
            "bootctrl_allow_slot_switch",
        ):
            flipped = not _arch_attestation()[field]
            with self.subTest(field=field):
                self.assert_error(self.arch_verified(_arch_attestation(**{field: flipped})), f"distros.arch: {field}=")
        self.assert_error(self.arch_verified(_arch_attestation(), device="other"), "must match codename")
        self.assert_error(self.arch_verified(_arch_attestation(), schema_version=1.0), "schema_version")

    def test_arch_build_fields_are_required_and_follow_the_profile(self) -> None:
        for field in (
            "kernel_backend",
            "kernel_commit",
            "is_ab_device",
            "boot_header_version",
            "has_init_boot",
            "has_vendor_boot",
            "has_vendor_kernel_boot",
            "has_dtbo",
            "avb_hash_footer",
            "bootctrl_backend",
            "bootctrl_allow_slot_switch",
            "fastboot_product",
            "bootloader_versions",
        ):
            arch = _arch_attestation()
            del arch[field]
            with self.subTest(missing=field):
                # Debian's value at the top level does not stand in for a missing one
                errors = self.arch_verified(arch, **{field: _arch_attestation()[field]})
                self.assertTrue(any("distros.arch" in e and field in e for e in errors), errors)
        # A later change of the profile makes an attestation stale.
        self.assert_error(self.arch_verified(_arch_attestation(), 'HAS_INIT_BOOT="1"'), "has_init_boot")
        self.assert_error(self.arch_verified(_arch_attestation(), 'AVB_HASH_FOOTER="1"'), "avb_hash_footer")
        sku = _arch_attestation(fastboot_product="TEST-SKU")
        self.assertEqual(self.arch_verified(sku, 'FASTBOOT_PRODUCTS="testdev TEST-SKU"'), [])

    def test_arch_non_ab_device_is_cli_only(self) -> None:
        errors = self.arch_verified(_arch_attestation(), 'IS_AB_DEVICE="0"')
        self.assert_error(errors, "webusb_install_verified must be boolean false")
        cli_only = _arch_attestation({"webusb_install_verified": False}, is_ab_device=False)
        self.assertEqual(self.arch_verified(cli_only, 'IS_AB_DEVICE="0"'), [])

    def test_arch_and_debian_verified_with_bootctrl(self) -> None:
        env = (
            'DEVICE_VERIFICATION_STATUS="verified"',
            'BOOTCTRL_BACKEND="devinfo"',
            'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
            'SUPPORTED_DISTROS="debian arch"',
        )
        checks: dict[str, object] = {"ab_bootctrl_verified": True, "cross_slot_ota_verified": True}

        def both(arch: dict[str, object]) -> list[str]:
            record = _make_valid_verified_record(distros={"arch": arch})
            return self.validate(*env, 'ARCH_VERIFICATION_STATUS="verified"', record=record)

        bootctrl: dict[str, object] = {"bootctrl_backend": "devinfo", "bootctrl_allow_slot_switch": True}
        self.assertEqual(both(_arch_attestation(checks, **bootctrl)), [])
        self.assert_error(both(_arch_attestation()), "ab_bootctrl_verified must be boolean true")
        self.assert_error(
            both(_arch_attestation(checks, **bootctrl, bootloader_versions=["other-bl"])),
            "distros.arch: BOOTCTRL_ALLOW_BOOTLOADERS",
        )
        # Debian's record alone never promotes Arch, and does not have to mention it.
        self.assertEqual(self.validate(*env, record=_make_valid_verified_record()), [])

    def test_arch_boot_chain_hashes(self) -> None:
        abl1, abl2 = "a" * 64, "b" * 64
        xbl1, xbl2 = "c" * 64, "d" * 64
        env = (
            'DEVICE_VERIFICATION_STATUS="verified"',
            'BOOTCTRL_BACKEND="gpt-ab"',
            'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
            f'BOOTCTRL_ALLOW_ABL_SHA256="{abl1},{abl2}"',
            f'BOOTCTRL_ALLOW_XBL_SHA256="{xbl1},{xbl2}"',
            'SUPPORTED_DISTROS="debian arch"',
            'ARCH_VERIFICATION_STATUS="verified"',
        )
        checks: dict[str, object] = {"ab_bootctrl_verified": True, "cross_slot_ota_verified": True}
        bootctrl: dict[str, object] = {"bootctrl_backend": "gpt-ab", "bootctrl_allow_slot_switch": True}

        def check_arch(**arch_overrides: object) -> list[str]:
            record = _make_valid_verified_record(
                bootctrl_backend="gpt-ab",
                abl_sha256=[abl1, abl2],
                xbl_sha256=[xbl1, xbl2],
                distros={"arch": _arch_attestation(checks, **bootctrl, **arch_overrides)},
            )
            return self.validate(*env, record=record)

        self.assertEqual(check_arch(abl_sha256=[abl1, abl2], xbl_sha256=[xbl1, xbl2]), [])
        self.assert_error(check_arch(), "distros.arch: BOOTCTRL_ALLOW_ABL_SHA256 must exactly match")
        self.assert_error(check_arch(abl_sha256=[abl2, abl1], xbl_sha256=[xbl1, xbl2]), "distros.arch: BOOTCTRL_ALLOW_ABL_SHA256")
        self.assert_error(check_arch(abl_sha256=[abl1, abl2], xbl_sha256=[xbl2, xbl1]), "distros.arch: BOOTCTRL_ALLOW_XBL_SHA256")
        self.assert_error(check_arch(abl_sha256=[abl1], xbl_sha256=[xbl1, xbl2]), "distros.arch: abl_sha256 and xbl_sha256")
        self.assert_error(check_arch(abl_sha256=None, xbl_sha256=None), "distros.arch: abl_sha256 must be a JSON array")
        self.assert_error(check_arch(abl_sha256=[abl1.upper(), abl2], xbl_sha256=[xbl1, xbl2]), "64-char lowercase hex")
        # BOOTCTRL_BACKEND="none" must reject non-empty ABL/XBL hashes on Arch too.
        self.assert_error(
            self.arch_verified(_arch_attestation(abl_sha256=[abl1], xbl_sha256=[xbl1])),
            "distros.arch: device 'testdev' uses BOOTCTRL_BACKEND='none'",
        )

    def test_arch_alone_cannot_enable_bootctrl(self) -> None:
        arch = _arch_attestation({"ab_bootctrl_verified": True, "cross_slot_ota_verified": True})
        errors = self.arch_verified(
            arch,
            'BOOTCTRL_BACKEND="devinfo"',
            'BOOTCTRL_ALLOW_BOOTLOADERS="test-bl-1.0"',
            bootloader_versions=["test-bl-1.0"],
        )
        self.assert_error(errors, "must keep BOOTCTRL_BACKEND='none'")

    def test_undeclared_arch_attestation_is_blocked(self) -> None:
        record: dict[str, object] = {"schema_version": 1, "device": "testdev", "distros": {"arch": _arch_attestation()}}
        for env in (
            ('SUPPORTED_DISTROS="debian arch"', 'ARCH_VERIFICATION_STATUS="experimental"'),
            ('SUPPORTED_DISTROS="debian arch"',),
            (),
        ):
            with self.subTest(env=env):
                self.assert_error(self.validate(*env, record=record), "distros.arch.verified_on_real_hardware is true")
        draft = {**record, "distros": {"arch": {"verified_on_real_hardware": False}}}
        self.assertEqual(self.validate('SUPPORTED_DISTROS="debian arch"', record=draft), [])

    def ci_errors(self, script: str, arch_statuses: dict[str, str] | None = None) -> list[str]:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ci_dir = root / ".github" / "workflows"
            ci_dir.mkdir(parents=True)
            (ci_dir / "ci.yml").write_text("DEVICES_JSON='[\"alpha\"]'\n" + script, encoding="utf-8")
            _write_synthetic_device(
                root, "alpha", ['SUPPORTED_DISTROS="debian arch"', 'ARCH_VERIFICATION_STATUS="verified"']
            )
            _write_synthetic_device(root, "beta", ['SUPPORTED_DISTROS="debian arch"'])
            _write_synthetic_device(root, "gamma", ['DEVICE_VERIFICATION_STATUS="verified"'])
            return vdp.validate_ci_default_matrices(root, {"alpha": "verified"}, arch_statuses)

    def test_arch_ci_matrix(self) -> None:
        for line in (
            "",
            "ARCH_DEVICES_JSON='[]'\n",
            'ARCH_DEVICES_JSON="[]"\n',
            "ARCH_DEVICES_JSON='[\"alpha\"]'  # verified\n",
            "export ARCH_DEVICES_JSON='[\"alpha\"]'\n",
            "export ARCH_DEVICES_JSON='[]'\n",
            "# ARCH_DEVICES_JSON='[\"beta\"]'\n",
            'echo "arch_devices=${ARCH_DEVICES_JSON}"\n',
        ):
            with self.subTest(line=line):
                self.assertEqual(self.ci_errors(line), [])
        for line, text in (
            ("ARCH_DEVICES_JSON='[\"alpha\",\"beta\"]'\n", "unverified device 'beta'"),
            ("ARCH_DEVICES_JSON='[\"gamma\"]'\n", "'gamma', which has no 'arch'"),
            ("ARCH_DEVICES_JSON='[\"nosuch\"]'\n", "'nosuch', which has no 'arch'"),
            ("ARCH_DEVICES_JSON='[alpha]'\n", "invalid ARCH_DEVICES_JSON"),
            ('ARCH_DEVICES_JSON="$(list_devices)"\n', "single-quoted JSON array literal"),
            ("export ARCH_DEVICES_JSON='[\"beta\"]'\n", "unverified device 'beta'"),
            ("  export  ARCH_DEVICES_JSON='[\"gamma\"]'\n", "'gamma', which has no 'arch'"),
            ("ARCH_DEVICES_JSON+='[\"alpha\"]'\n", "single-quoted JSON array literal"),
            ("export ARCH_DEVICES_JSON+='[\"beta\"]'\n", "single-quoted JSON array literal"),
            ("declare -x ARCH_DEVICES_JSON='[\"beta\"]'\n", "single-quoted JSON array literal"),
            ("true && ARCH_DEVICES_JSON='[\"beta\"]'\n", "single-quoted JSON array literal"),
        ):
            with self.subTest(line=line):
                errors = self.ci_errors(line)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(text, errors[0])
        self.assertIn("unverified", self.ci_errors("ARCH_DEVICES_JSON='[\"alpha\"]'\n", {"alpha": "experimental"})[0])

    def test_arch_ci_matrix_is_free_only_inside_workflow_dispatch(self) -> None:
        script = (
            'if [[ "${{GITHUB_EVENT_NAME}}" {op} "workflow_dispatch" ]]; then\n'
            '  if [[ "${{INPUT_DEVICE}}" == "all" ]]; then\n'
            "    ARCH_DEVICES_JSON='[\"beta\"]'\n"
            "  else\n"
            '    ARCH_DEVICES_JSON="[\\"${{INPUT_DEVICE}}\\"]"\n'
            "  fi\n"
            "else\n"
            "  ARCH_DEVICES_JSON='{default}'\n"
            "fi\n"
        )
        self.assertEqual(self.ci_errors(script.format(op="==", default="[]")), [])
        self.assertEqual(len(self.ci_errors(script.format(op="==", default='["beta"]'))), 1)
        self.assertEqual(len(self.ci_errors(script.format(op="!=", default="[]"))), 2)

    def test_check_ci_arch_devices(self) -> None:
        for value, text in (
            ("[]", None),
            ('["alpha"]', None),
            ('["alpha","beta"]', "unverified device 'beta'"),
            ('["gamma"]', "'gamma', which has no 'arch'"),
            ('["nosuch"]', "'nosuch', which has no 'arch'"),
            ("[1]", "1, which has no 'arch'"),
            ("", "invalid ARCH_DEVICES_JSON"),
            ('"alpha"', "must be a JSON array"),
            ("{}", "must be a JSON array"),
            ("null", "must be a JSON array"),
        ):
            with self.subTest(value=value):
                errors = vdp.validate_ci_arch_devices_json(value, {"alpha": "verified", "beta": "experimental"})
                self.assertEqual(len(errors), 1 if text else 0, errors)
                if text:
                    self.assertIn(text, errors[0])
        for value, code in (
            ("[]", 0), ('["flame"]', 0), ('["raven"]', 0), ('["flame","raven"]', 0),
            ('["xun"]', 1), ('["pdx223"]', 1), ("null", 1)
        ):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()) as err:
                args = ["--repo-root", str(REPO_ROOT), "--check-ci-arch-devices", value]
                self.assertEqual(vdp.main(args), code)
                self.assertEqual("--check-ci-arch-devices: " in err.getvalue(), bool(code))

    def test_real_debian_verified_profiles_enforce_per_os_arch_gate(self) -> None:
        errors, statuses = vdp.validate_repo_devices(REPO_ROOT)
        self.assertEqual(errors, [])
        arch_statuses = vdp.collect_arch_statuses(REPO_ROOT)
        for device, backend, expected_arch in (("flame", "gpt-ab", "verified"), ("raven", "devinfo", "verified")):
            with self.subTest(device=device):
                self.assertEqual(dict(statuses)[device], "verified")
                self.assertEqual(arch_statuses[device], expected_arch)
                text = (REPO_ROOT / "devices" / device / "device.env").read_text(encoding="utf-8")
                self.assertIn(f'\nBOOTCTRL_BACKEND="{backend}"\n', text)
                # Claiming Arch without its own distros.arch attestation is refused.
                with tempfile.TemporaryDirectory() as td:
                    root = pathlib.Path(td)
                    shutil.copytree(REPO_ROOT / "devices" / device, root / "devices" / device)
                    (root / "kernel").mkdir()
                    shutil.copy(REPO_ROOT / "kernel/VERSIONS.env", root / "kernel")
                    hw_path = root / "devices" / device / "hardware-verification.json"
                    hw_data = json.loads(hw_path.read_text(encoding="utf-8"))
                    hw_data.pop("distros", None)
                    hw_path.write_text(json.dumps(hw_data, indent=2) + "\n", encoding="utf-8", newline="\n")
                    self.assert_error(vdp.validate_repo_devices(root)[0], "requires a distros.arch attestation")

    def test_docs_table_arch_verification_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            statuses = {"alpha": "verified", "beta": "verified", "gamma": "experimental"}
            arch_statuses = {"alpha": "verified", "beta": "experimental"}
            (root / "README.md").write_text(
                "| Device | Codename | SoC | Status | Notes |\n"
                "|---|---|---|---|---|\n"
                "| A | `alpha` | SoC | **Verified live** | Debian 13 & Arch Linux ARM |\n"
                "| B | `beta` | SoC | **Verified live** | Debian 13 & Arch Linux ARM |\n"
                "| OS | Devices | Build |\n"
                "|---|---|---|\n"
                "| **Arch Linux ARM** | `alpha`, `beta`, `gamma` (**verified live**) | `rootfs/build.sh --distro arch` |\n",
                encoding="utf-8",
            )
            errs = vdp.validate_docs_device_tables(root, statuses, arch_statuses=arch_statuses)
            self.assert_error(errs, "Notes mention 'Arch Linux ARM'")
            self.assert_error(errs, "claims 'beta' is verified")
            self.assert_error(errs, "lists 'gamma', which does not declare 'arch'")
            # Clean verified-only Arch row passes.
            (root / "README.md").write_text(
                "| OS | Devices | Build |\n"
                "|---|---|---|\n"
                "| **Arch Linux ARM** | `alpha` (**verified live**) | `rootfs/build.sh --distro arch` |\n",
                encoding="utf-8",
            )
            self.assertEqual(vdp.validate_docs_device_tables(root, statuses, arch_statuses=arch_statuses), [])

    def test_arch_table_checks_each_status_group(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            statuses = {"alpha": "verified", "beta": "verified", "gamma": "experimental"}
            arch = {"alpha": "verified", "beta": "experimental"}

            def errors(devices):
                (root / "README.md").write_text(f"| **Arch Linux ARM** | {devices} | Build |\n", encoding="utf-8")
                return vdp.validate_docs_device_tables(root, statuses, arch_statuses=arch)

            self.assertEqual(errors("`alpha` (**verified live**); beta (experimental)"), [])
            self.assertEqual(errors("`beta` (experimental); alpha (verified live)"), [])
            self.assert_error(errors("alpha (experimental); beta (verified live)"), "claims 'beta' is verified")
            self.assert_error(errors("alpha (experimental); `beta`"), "claims 'beta' is verified")
            self.assert_error(errors("alpha (verified); gamma (experimental)"), "lists 'gamma'")

    def test_summary_shows_the_arch_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "kernel").mkdir()
            (root / "kernel" / "VERSIONS.env").write_text("", encoding="utf-8")
            common = ['DEVICE_NAME="Test"', 'KERNEL_BACKEND="mainline"']
            _write_synthetic_device(root, "xun", ['DEVICE_CODENAME="xun"', *common, 'SUPPORTED_DISTROS="debian arch"'])
            _write_synthetic_device(root, "plain", ['DEVICE_CODENAME="plain"', *common])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(vdp.main(["--repo-root", str(root)]), 0)
        self.assertIn("device profile xun         : verification_status=experimental (arch=experimental)\n", out.getvalue())
        self.assertIn("device profile plain       : verification_status=experimental\n", out.getvalue())


if __name__ == "__main__":
    unittest.main()
