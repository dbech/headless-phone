#!/usr/bin/env python3
"""Tests for tools/verify_device_profiles.py (strict env parser + hardware-verification gate)."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import verify_device_profiles as vdp  # noqa: E402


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
    def test_repo_profiles_pass_gate(self) -> None:
        errors, summary = vdp.validate_repo_devices(REPO_ROOT)
        self.assertEqual(errors, [], f"Repo profiles failed gate: {errors}")
        statuses = dict(summary)
        self.assertEqual(statuses.get("raven"), "verified")
        self.assertEqual(statuses.get("rango"), "verified")
        self.assertEqual(statuses.get("pdx223"), "verified")
        self.assertEqual(statuses.get("oriole"), "experimental")

    def test_cli_main_succeeds_and_checks_ci_devices_runtime(self) -> None:
        self.assertEqual(vdp.main(["--repo-root", str(REPO_ROOT)]), 0)
        self.assertEqual(
            vdp.main(["--repo-root", str(REPO_ROOT), "--check-ci-devices", '["raven","pdx223","rango"]']),
            0,
        )
        self.assertEqual(
            vdp.main(["--repo-root", str(REPO_ROOT), "--check-ci-devices", '["raven","oriole"]']),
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
        import importlib.util
        import flash as flash_mod

        ufw_spec = importlib.util.spec_from_file_location("ufw_multiline_test", TOOLS_DIR / "update-firmware.py")
        assert ufw_spec and ufw_spec.loader
        ufw_mod = importlib.util.module_from_spec(ufw_spec)
        sys.modules[ufw_spec.name] = ufw_mod
        ufw_spec.loader.exec_module(ufw_mod)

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

            # 5. pdx223 is no longer grandfathered (both same_slot_ota_verified and webusb_install_verified required).
            self.assertNotIn("pdx223", vdp.PRE_GATE_GRANDFATHERED_CHECKS)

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


if __name__ == "__main__":
    unittest.main()
