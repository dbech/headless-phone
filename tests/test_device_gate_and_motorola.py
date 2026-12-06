#!/usr/bin/env python3
"""Tests for the hardware-verification promotion gate, Motorola fastboot/unlock support,
tools/mkdtboimg.py, and the Motorola Moto G85 5G (malmo) profile/backend.
"""

from __future__ import annotations

import json
import os
import pathlib
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import flash  # noqa: E402
import mkdtboimg  # noqa: E402
import triage  # noqa: E402
import verify_device_profiles  # noqa: E402


def _make_minimal_fdt(payload_size: int = 64, *, declared_totalsize: int | None = None) -> bytes:
    """Create a minimal syntactically valid FDT header (magic 0xd00dfeed) for DTBO tests."""
    size = max(40, payload_size)
    totalsize = size if declared_totalsize is None else declared_totalsize
    hdr = struct.pack(">10I", 0xD00DFEED, totalsize, 40, 40, 40, 17, 16, 0, 0, 0)
    return hdr + b"\x00" * (size - len(hdr))


def _valid_verification_record(
    codename: str = "testdev",
    *,
    kernel_backend: str = "motorola-6.1",
    kernel_commit: str = "e84e985ceaffdd728f2c71e0b551ad3ce13a05ea",
    is_ab: bool = True,
    boot_header_version: int = 4,
    bootctrl_backend: str = "gpt-ab",
    bootloaders: list[str] | None = None,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "device": codename,
        "verified_on_real_hardware": True,
        "verified_date": "2026-12-05",
        "verified_by": "test-operator",
        "hardware_units": "Unit 1 (XT2427-2)",
        "kernel_backend": kernel_backend,
        "kernel_commit": kernel_commit,
        "is_ab_device": is_ab,
        "boot_header_version": boot_header_version,
        "bootctrl_backend": bootctrl_backend,
        "bootloader_versions": ["MBM-3.0-malmo-0001"] if bootloaders is None else bootloaders,
        "fastboot_product": codename,
        "kernel_release": "6.1.145-headless",
        "required_checks": {k: True for k in verify_device_profiles.REQUIRED_HARDWARE_CHECKS},
        "notes": "Verified live on physical hardware.",
    }


def _write_device_env(
    device_dir: pathlib.Path,
    *,
    codename: str = "testdev",
    status: str = "experimental",
    kernel_backend: str = "motorola-6.1",
    kernel_commit: str = "e84e985ceaffdd728f2c71e0b551ad3ce13a05ea",
    bootctrl: str = "none",
    allow_bl: str = "",
    usb_vid: str = "22b8",
    unlock_method: str = "motorola-portal",
    header_ver: str = "4",
    is_ab: str = "1",
    extra_lines: str = "",
) -> None:
    device_dir.mkdir(parents=True, exist_ok=True)
    (device_dir / "device.env").write_text(
        f'DEVICE_CODENAME="{codename}"\n'
        f'DEVICE_NAME="Test Device"\n'
        f'DEVICE_ARCH="arm64"\n'
        f'DEVICE_SOC="sm6375"\n'
        f'USB_VENDOR_ID="{usb_vid}"\n'
        f'DEVICE_UNLOCK_METHOD="{unlock_method}"\n'
        f'DEVICE_VERIFICATION_STATUS="{status}"\n'
        f'KERNEL_BACKEND="{kernel_backend}"\n'
        f'DEVICE_KERNEL_COMMIT="{kernel_commit}"\n'
        f'BOOT_HEADER_VERSION="{header_ver}"\n'
        f'IS_AB_DEVICE="{is_ab}"\n'
        f'BOOTCTRL_BACKEND="{bootctrl}"\n'
        f'BOOTCTRL_ALLOW_BOOTLOADERS="{allow_bl}"\n'
        f"{extra_lines}",
        encoding="utf-8",
    )


class HardwareVerificationGateTests(unittest.TestCase):
    def test_repo_profiles_satisfy_hardware_verification_invariants(self) -> None:
        errors, summary = verify_device_profiles.validate_repo_devices(REPO_ROOT)
        statuses = dict(summary)
        self.assertEqual(errors, [])
        self.assertIn("raven", statuses)
        self.assertIn("oriole", statuses)
        self.assertIn("malmo", statuses)
        self.assertEqual(statuses["raven"], "verified")
        # Promotion-friendly invariant: every verified device MUST have hardware-verification.json,
        # and no experimental device may claim verified_on_real_hardware=true.
        for codename, status in statuses.items():
            hw_path = REPO_ROOT / "devices" / codename / "hardware-verification.json"
            if status == "verified":
                self.assertTrue(hw_path.is_file(), f"verified device {codename} missing {hw_path}")
            elif hw_path.is_file():
                rec = json.loads(hw_path.read_text(encoding="utf-8"))
                self.assertIsNot(rec.get("verified_on_real_hardware"), True)

    def test_verified_profile_without_hardware_record_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dev_dir = pathlib.Path(td) / "malmo"
            _write_device_env(
                dev_dir,
                codename="malmo",
                status="verified",
                bootctrl="gpt-ab",
                allow_bl="MBM-3.0-malmo-0001",
            )
            errors = verify_device_profiles.validate_device_profile_dir(dev_dir, {})
            self.assertTrue(any("hardware-verification.json" in e for e in errors), errors)

    def test_verified_profile_with_complete_valid_record_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dev_dir = pathlib.Path(td) / "malmo"
            _write_device_env(
                dev_dir,
                codename="malmo",
                status="verified",
                bootctrl="gpt-ab",
                allow_bl="MBM-3.0-malmo-0001",
            )
            (dev_dir / "hardware-verification.json").write_text(
                json.dumps(_valid_verification_record("malmo")),
                encoding="utf-8",
            )
            errors = verify_device_profiles.validate_device_profile_dir(dev_dir, {})
            self.assertEqual(errors, [])

    def test_gate_blocks_backend_swap_untested_bootloader_and_is_ab_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Swapping bootctrl backend (bcb vs recorded gpt-ab) MUST fail
            d1 = pathlib.Path(td) / "swap" / "malmo"
            _write_device_env(
                d1,
                codename="malmo",
                status="verified",
                bootctrl="bcb",
                allow_bl="MBM-3.0-malmo-0001",
            )
            (d1 / "hardware-verification.json").write_text(
                json.dumps(_valid_verification_record("malmo", bootctrl_backend="gpt-ab")),
                encoding="utf-8",
            )
            e1 = verify_device_profiles.validate_device_profile_dir(d1, {})
            self.assertTrue(any("bootctrl_backend" in e for e in e1), e1)

            # 2. Appending an untested bootloader to BOOTCTRL_ALLOW_BOOTLOADERS MUST fail
            d2 = pathlib.Path(td) / "extra_bl" / "malmo"
            _write_device_env(
                d2,
                codename="malmo",
                status="verified",
                bootctrl="gpt-ab",
                allow_bl="MBM-3.0-malmo-0001,MBM-3.0-untested-9999",
            )
            (d2 / "hardware-verification.json").write_text(
                json.dumps(_valid_verification_record("malmo", bootloaders=["MBM-3.0-malmo-0001"])),
                encoding="utf-8",
            )
            e2 = verify_device_profiles.validate_device_profile_dir(d2, {})
            self.assertTrue(any("untested" in e for e in e2), e2)

            # 3. Switching IS_AB_DEVICE=0 to bypass A/B bootctrl check MUST fail
            d3 = pathlib.Path(td) / "ab_bypass" / "malmo"
            _write_device_env(
                d3,
                codename="malmo",
                status="verified",
                is_ab="0",
                bootctrl="none",
                allow_bl="",
            )
            (d3 / "hardware-verification.json").write_text(
                json.dumps(_valid_verification_record("malmo", is_ab=True, bootctrl_backend="gpt-ab")),
                encoding="utf-8",
            )
            e3 = verify_device_profiles.validate_device_profile_dir(d3, {})
            self.assertTrue(any("is_ab_device" in e for e in e3), e3)

            # 4. Changing pinned kernel commit without re-verifying MUST fail
            d4 = pathlib.Path(td) / "commit_drift" / "malmo"
            _write_device_env(
                d4,
                codename="malmo",
                status="verified",
                bootctrl="gpt-ab",
                allow_bl="MBM-3.0-malmo-0001",
                kernel_commit="1111111111111111111111111111111111111111",
            )
            (d4 / "hardware-verification.json").write_text(
                json.dumps(_valid_verification_record("malmo")),
                encoding="utf-8",
            )
            e4 = verify_device_profiles.validate_device_profile_dir(d4, {})
            self.assertTrue(any("kernel_commit" in e for e in e4), e4)

    def test_strict_env_parser_rejects_export_duplicates_and_whitespace_enums(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Trailing `export BOOTCTRL_BACKEND=bcb` MUST fail closed
            d1 = pathlib.Path(td) / "exp" / "malmo"
            _write_device_env(
                d1,
                codename="malmo",
                status="experimental",
                extra_lines="export BOOTCTRL_BACKEND=bcb\n",
            )
            e1 = verify_device_profiles.validate_device_profile_dir(d1, {})
            self.assertTrue(any("export" in e or "invalid variable name" in e for e in e1), e1)

            # 2. Duplicate assignment MUST fail closed
            d2 = pathlib.Path(td) / "dup" / "malmo"
            _write_device_env(
                d2,
                codename="malmo",
                status="experimental",
                extra_lines='BOOTCTRL_BACKEND="bcb"\n',
            )
            e2 = verify_device_profiles.validate_device_profile_dir(d2, {})
            self.assertTrue(any("duplicate assignment" in e for e in e2), e2)

            # 3. Trailing space in enum ("none ") MUST fail closed
            d3 = pathlib.Path(td) / "ws" / "malmo"
            _write_device_env(d3, codename="malmo", status="experimental", bootctrl="none ")
            e3 = verify_device_profiles.validate_device_profile_dir(d3, {})
            self.assertTrue(any("BOOTCTRL_BACKEND" in e for e in e3), e3)

    def test_docs_table_gate_rejects_experimental_device_claimed_verified(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "README.md").write_text(
                "| Device | Codename | SoC | Status | Notes |\n"
                "|---|---|---|---|---|\n"
                "| Moto G85 | `malmo` | sm6375 | **Verified live** | Premature |\n",
                encoding="utf-8",
            )
            errs = verify_device_profiles.validate_docs_device_tables(root, {"malmo": "experimental"})
            self.assertTrue(any("malmo" in e and "Verified live" in e for e in errs), errs)

    def test_verified_record_rejects_placeholder_untested_checks_and_non_string_device(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dev_dir = pathlib.Path(td) / "malmo"
            _write_device_env(
                dev_dir,
                codename="malmo",
                status="verified",
                bootctrl="none",
                allow_bl="",
            )
            bad = _valid_verification_record("malmo", bootloaders=["TODO-fill-after-boot"])
            bad["device"] = ["malmo"]
            bad["verified_date"] = "2026-02-30"
            bad["verified_on_real_hardware"] = False
            bad["fastboot_product"] = "wrong"
            bad["required_checks"]["docker_verified"] = False  # type: ignore[index]
            (dev_dir / "hardware-verification.json").write_text(json.dumps(bad), encoding="utf-8")

            errors = verify_device_profiles.validate_device_profile_dir(dev_dir, {})
            joined = "\n".join(errors)
            self.assertIn("device", joined)
            self.assertIn("verified_on_real_hardware", joined)
            self.assertIn("invalid verified_date", joined)
            self.assertIn("placeholder", joined)
            self.assertIn("fastboot_product", joined)
            self.assertIn("required_checks.docker_verified", joined)
            self.assertIn("BOOTCTRL_BACKEND", joined)

    def test_experimental_profile_rejects_premature_verified_record(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dev_dir = pathlib.Path(td) / "malmo"
            _write_device_env(dev_dir, codename="malmo", status="experimental")
            (dev_dir / "hardware-verification.json").write_text(
                json.dumps(_valid_verification_record("malmo")),
                encoding="utf-8",
            )
            errors = verify_device_profiles.validate_device_profile_dir(dev_dir, {})
            self.assertTrue(any("verified_on_real_hardware is true" in e for e in errors), errors)


class MotorolaFastbootAndUnlockTests(unittest.TestCase):
    def test_is_fastboot_unlocked_fail_closed_on_contradictions_and_scoping(self) -> None:
        self.assertTrue(triage.is_fastboot_unlocked({"unlocked": "yes"}, allow_motorola_securestate=False))
        self.assertFalse(triage.is_fastboot_unlocked({"unlocked": "no"}, allow_motorola_securestate=True))
        # Contradictory unlocked=yes + securestate=oem_locked MUST stay locked
        self.assertFalse(
            triage.is_fastboot_unlocked({"unlocked": "yes", "securestate": "oem_locked"}, allow_motorola_securestate=True)
        )
        # Explicit unlocked=no + securestate=flashing_unlocked MUST stay locked
        self.assertFalse(
            triage.is_fastboot_unlocked({"unlocked": "no", "securestate": "flashing_unlocked"}, allow_motorola_securestate=True)
        )
        # Motorola securestate fallback allowed ONLY when scoped to Motorola
        self.assertTrue(triage.is_fastboot_unlocked({"securestate": "flashing_unlocked"}, allow_motorola_securestate=True))
        self.assertFalse(triage.is_fastboot_unlocked({"securestate": "flashing_unlocked"}, allow_motorola_securestate=False))
        # Conflicting duplicate getvar reports MUST stay locked
        self.assertFalse(
            triage.is_fastboot_unlocked(
                {"unlocked": "yes", "getvar_conflicts": {"unlocked": ["no", "yes"]}},
                allow_motorola_securestate=True,
            )
        )

    def test_format_motorola_unlock_data_and_cli_error_handling(self) -> None:
        raw = (
            "(bootloader) Unlock data:\n"
            "(bootloader) 3A45870912345678#\n"
            "(bootloader) 5A5932324A4B4C4D4E006D6F746F2067#\n"
            "(bootloader) 11223344556677889900AABBCCDDEEFF#\n"
            "(bootloader) 99887766554433221100000000000000#\n"
            "(bootloader) 00000000000000000000000000000000\n"
            "OKAY [  0.012s]\n"
            "Finished. Total time: 0.012s\n"
        )
        formatted = triage.format_motorola_unlock_data(raw)
        self.assertEqual(
            formatted,
            "3A45870912345678#5A5932324A4B4C4D4E006D6F746F2067#"
            "11223344556677889900AABBCCDDEEFF#99887766554433221100000000000000#"
            "00000000000000000000000000000000",
        )

        # Unreadable/missing file via CLI returns clean exit code 1 without traceback
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "triage.py"), "--format-moto-unlock-data", "/nonexistent/unlock.txt"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("ERROR:", res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_flash_preflight_scopes_motorola_fallback_and_blocks_conflicts_and_fastbootd(self) -> None:
        base_malmo = (
            "(bootloader) product: malmo\n"
            "(bootloader) current-slot: a\n"
            "(bootloader) slot-count: 2\n"
            "(bootloader) has-slot:boot: yes\n"
            "(bootloader) partition-size:boot_b: 0x6000000\n"
        )
        with tempfile.TemporaryDirectory() as td:
            boot_img = pathlib.Path(td) / "boot.img"
            boot_img.write_bytes(b"\x00" * 4096)

            def run_preflight(getvar_text: str, expected_device: str = "malmo") -> dict[str, object]:
                proc = subprocess.CompletedProcess(["fastboot"], 0, stdout="", stderr=getvar_text)
                with mock.patch.object(flash.subprocess, "run", return_value=proc):
                    return flash.preflight_fastboot_device(
                        fastboot="fastboot",
                        serial="ZY22TEST",
                        expected_device=expected_device,
                        slot="b",
                        ram_boot=False,
                        flash_targets=[("boot_b", boot_img)],
                        planned_boot_parts={"boot"},
                    )

            # 1. Valid unlocked malmo (securestate=flashing_unlocked, bootloader mode)
            layout = run_preflight(base_malmo + "(bootloader) is-userspace: no\n(bootloader) securestate: flashing_unlocked\n")
            self.assertEqual(layout["product"], "malmo")

            # 2. Explicit fastbootd (is-userspace=yes) MUST be refused
            with self.assertRaises(SystemExit) as ctx_fb:
                run_preflight(base_malmo + "(bootloader) is-userspace: yes\n(bootloader) securestate: flashing_unlocked\n")
            self.assertIn("fastbootd", str(ctx_fb.exception))

            # 3. Contradictory unlocked=yes + securestate=oem_locked MUST be refused
            with self.assertRaises(SystemExit):
                run_preflight(base_malmo + "(bootloader) unlocked: yes\n(bootloader) securestate: oem_locked\n")

            # 4. Duplicate conflicting unlocked lines MUST be refused
            with self.assertRaises(SystemExit) as ctx_dup:
                run_preflight(base_malmo + "(bootloader) unlocked: no\n(bootloader) unlocked: yes\n")
            self.assertIn("conflicting", str(ctx_dup.exception))

            # 5. Non-Motorola device (raven) reporting only securestate=flashing_unlocked MUST be refused
            raven_getvar = base_malmo.replace("product: malmo", "product: raven") + "(bootloader) securestate: flashing_unlocked\n"
            with self.assertRaises(SystemExit):
                run_preflight(raven_getvar, expected_device="raven")


class MkdtboimgAndMotorolaPatchTests(unittest.TestCase):
    def test_mkdtboimg_multi_entry_alignment_metadata_and_bad_fdt_rejection(self) -> None:
        # Use two unaligned payload sizes (65 and 101 bytes) + custom metadata to verify exact offsets/entries
        fdt1 = _make_minimal_fdt(65)
        fdt2 = _make_minimal_fdt(101)
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            ovl1 = td_path / "ovl1.dtbo"
            ovl2 = td_path / "ovl2.dtbo"
            out = td_path / "dtbo.img"
            ovl1.write_bytes(fdt1)
            ovl2.write_bytes(fdt2)

            rc = mkdtboimg.main([
                "create", str(out), "--page_size=4096", "--id=0x43", "--rev=0x9000", "--custom0=0x2d",
                str(ovl1), str(ovl2),
            ])
            self.assertEqual(rc, 0)
            raw = out.read_bytes()

            parsed = triage.parse_boot_image_bytes(raw, name="dtbo.img")
            self.assertEqual(parsed["format"], "dtbo")
            self.assertEqual(parsed["page_size"], 4096)
            self.assertEqual(parsed["entry_count"], 2)

            # Verify binary entry table offsets & padding explicitly (header=32, 2*32 entries -> payload at 96)
            e0 = struct.unpack_from(">8I", raw, 32)
            e1 = struct.unpack_from(">8I", raw, 64)
            self.assertEqual(e0[0], 68)   # 65 padded to 4-byte boundary -> 68
            self.assertEqual(e0[1], 96)   # 32 + 2*32
            self.assertEqual(e0[2], 0x43)
            self.assertEqual(e0[3], 0x9000)
            self.assertEqual(e0[4], 0x2D)
            self.assertEqual(e1[0], 104)  # 101 padded to 4-byte boundary -> 104
            self.assertEqual(e1[1], 96 + 68)
            self.assertEqual(raw[e0[1] : e0[1] + len(fdt1)], fdt1)
            self.assertEqual(raw[e1[1] : e1[1] + len(fdt2)], fdt2)

            # Undersized declared FDT totalsize (<40) MUST be rejected
            bad_totalsize = td_path / "bad_size.dtbo"
            bad_totalsize.write_bytes(_make_minimal_fdt(64, declared_totalsize=12))
            self.assertNotEqual(mkdtboimg.main(["create", str(out), str(bad_totalsize)]), 0)

    def test_motorola_dts_patch_applies_and_resets_cleanly(self) -> None:
        patch_path = REPO_ROOT / "kernel" / "patches" / "motorola-6.1" / "0001-blair-dts-docker-bootargs.patch"
        self.assertTrue(patch_path.is_file())
        dtsi_content = (
            "/* fixture */\n"
            + ("\n" * 49)
            + "/* bootargs originally copied from blair.dtsi by removing <loglevel=6 log_buf_len=256K> */\n"
            "/* override bootargs in order to config loglevel and log_buf_len based on build variant */\n"
            "&chosen {\n"
            '\tbootargs = "console=ttyMSM0,115200n8 earlycon=qcom_geni,0x04C8C000 qcom_geni_serial.con_enabled=1 '
            "swiotlb=noforce kernel.panic_on_rcu_stall=1 rcupdate.rcu_expedited=1 fw_devlink.strict=1 "
            "service_locator.enable=1 rcu_nocbs=0-7 kpti=off irqaffinity=0-1 cpufreq.default_governor=performance "
            "sysctl.kernel.sched_pelt_multiplier=4 no-steal-acc cgroup.memory=nokmem,nosocket "
            "printk.console_no_auto_verbose=1 kasan=off loop.max_part=7 can.stats_timer=0  "
            'firmware_class.path=/vendor/firmware_mnt/image pcie_ports=compat disable_dma32=on";\n'
            "};\n\n"
        )
        git_env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Test",
            GIT_COMMITTER_EMAIL="test@example.com",
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            ksrc = td_path / "ksrc"
            dt = td_path / "dt"
            ksrc.mkdir()
            (dt / "qcom").mkdir(parents=True)
            (ksrc / "README").write_text("kernel\n", encoding="utf-8")
            (dt / "qcom" / "blair-moto-common-base.dtsi").write_text(dtsi_content, encoding="utf-8")
            for repo in (ksrc, dt):
                subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=git_env)
                subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True, env=git_env)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=git_env)

            manifest = td_path / "manifest.tsv"
            r_apply = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "kernel" / "apply_patches.py"),
                    "--ack-dir", str(ksrc),
                    "--src-dir", str(dt),
                    "--ack-label", "kernel_motorola-6.1_malmo",
                    "--src-label", "dt_motorola-6.1_malmo",
                    "--mode", "custom",
                    "--patches-root", str(REPO_ROOT / "kernel" / "patches"),
                    "--manifest", str(manifest),
                    "--",
                    str(patch_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_apply.returncode, 0, r_apply.stdout + r_apply.stderr)
            patched = (dt / "qcom" / "blair-moto-common-base.dtsi").read_text(encoding="utf-8")
            self.assertNotIn("cgroup.memory=nokmem", patched)
            self.assertIn("fw_devlink=permissive", patched)

            r_reset = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "kernel" / "apply_patches.py"),
                    "--ack-dir", str(ksrc),
                    "--src-dir", str(dt),
                    "--ack-label", "kernel_motorola-6.1_malmo",
                    "--src-label", "dt_motorola-6.1_malmo",
                    "--mode", "baseline",
                    "--patches-root", str(REPO_ROOT / "kernel" / "patches"),
                    "--manifest", str(manifest),
                    "--",
                    str(patch_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_reset.returncode, 0, r_reset.stdout + r_reset.stderr)
            self.assertEqual((dt / "qcom" / "blair-moto-common-base.dtsi").read_text(encoding="utf-8"), dtsi_content)

    def test_malmo_bringup_guide_present_with_key_safety_sections(self) -> None:
        guide = (REPO_ROOT / "devices" / "malmo" / "BRINGUP-GUIDE.md").read_text(encoding="utf-8")
        self.assertIn("fastboot oem get_unlock_data", guide)
        self.assertIn("fastboot oem unlock", guide)
        self.assertIn("NEVER re-lock", guide)
        self.assertIn("hardware-verification.json", guide)
        self.assertIn("verify_device_profiles.py", guide)
        self.assertIn("/etc/headless-phone/bootctrl.conf", guide)
        self.assertIn("VENDOR_RAMDISK_MODE", guide)
        self.assertIn("--vbmeta-system", guide)

    def test_malmo_modules_boot_probe_order_and_kbuild_flags(self) -> None:
        mods = [
            ln.strip()
            for ln in (REPO_ROOT / "devices" / "malmo" / "modules.boot").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        # No duplicates
        self.assertEqual(len(mods), len(set(mods)), "duplicate entries in devices/malmo/modules.boot")
        # Probe dependencies verified against compiled blair-malmo DTB + drivers:
        # qpnp-smb5-main defers on alarmtimer_get_rtcdev() until rtc-pm8xxx loads;
        # dwc3-msm references extcon = <&usbpd &smb5 &eud> in ssusb@4e00000.
        for req in (
            "rtc-pm8xxx.ko",
            "qcom-spmi-adc-tm5.ko",
            "qpnp-smb5-main.ko",
            "qpnp-pdphy.ko",
            "usbpd.ko",
            "eud.ko",
            "dwc3-msm.ko",
            "msm_gpi.ko",
            "i2c-msm-geni.ko",
        ):
            self.assertIn(req, mods)
        self.assertLess(mods.index("rtc-pm8xxx.ko"), mods.index("qpnp-smb5-main.ko"))
        self.assertLess(mods.index("qpnp-smb5-main.ko"), mods.index("dwc3-msm.ko"))
        self.assertLess(mods.index("usbpd.ko"), mods.index("dwc3-msm.ko"))
        self.assertLess(mods.index("eud.ko"), mods.index("dwc3-msm.ko"))
        self.assertLess(mods.index("msm_gpi.ko"), mods.index("i2c-msm-geni.ko"))

        # Behavioral test: verify kernel/build.sh disables CONFIG_WERROR in baseline mode
        # and passes DTC_FLAGS=-@ via environment (NOT as a Make CLI override).
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            fake_ksrc = td_path / "ksrc"
            fake_dt = td_path / "dt"
            (fake_ksrc / "scripts").mkdir(parents=True)
            (fake_ksrc / "arch/arm64/boot/dts").mkdir(parents=True)
            (fake_ksrc / "arch/arm64/configs/vendor/ext_config").mkdir(parents=True)
            (fake_ksrc / "arch/arm64/configs/vendor/blair_GKI.config").write_text("CONFIG_ARCH_BLAIR=y\n", encoding="utf-8")
            (fake_ksrc / "arch/arm64/configs/vendor/ext_config/moto-blair.config").write_text("CONFIG_MMI_DEVICE_DTBS=y\n", encoding="utf-8")
            (fake_ksrc / "arch/arm64/configs/vendor/ext_config/moto-blair-malmo.config").write_text("CONFIG_MALMO_DTB=y\n", encoding="utf-8")
            fake_dt.mkdir()

            cfg_log = td_path / "config.log"
            cfg_script = fake_ksrc / "scripts" / "config"
            cfg_script.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'echo "$*" >> "{cfg_log}"\n'
                'if [[ "$1" == "--file" ]]; then\n'
                '  sed -i "s/^CONFIG_WERROR=y$/# CONFIG_WERROR is not set/" "$2"\n'
                "fi\n",
                encoding="utf-8",
            )
            os.chmod(cfg_script, 0o755)

            make_log = td_path / "make.jsonl"
            fake_bin = td_path / "bin"
            fake_bin.mkdir()
            for tool in ("clang", "ld.lld"):
                tpath = fake_bin / tool
                tpath.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(tpath, 0o755)

            fake_make = fake_bin / "make"
            fake_make.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, struct, sys\n"
                "args = sys.argv[1:]\n"
                f"with pathlib.Path({str(make_log)!r}).open('a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'argv': args, 'dtc_flags_env': os.environ.get('DTC_FLAGS')}) + '\\n')\n"
                "o_dir = next(pathlib.Path(a[2:]) for a in args if a.startswith('O='))\n"
                "o_dir.mkdir(parents=True, exist_ok=True)\n"
                "if 'gki_defconfig' in args:\n"
                "    (o_dir / '.config').write_text('CONFIG_WERROR=y\\n', encoding='utf-8')\n"
                "elif 'kernelrelease' in args:\n"
                "    print('6.1.145-stub')\n"
                "elif 'dtbs' in args:\n"
                "    boot = o_dir / 'arch/arm64/boot'\n"
                "    dts = boot / 'dts/vendor/qcom'\n"
                "    dts.mkdir(parents=True, exist_ok=True)\n"
                "    (boot / 'Image').write_bytes(b'FAKEIMG' * 8)\n"
                "    fdt = bytearray(64)\n"
                "    struct.pack_into('>IIIIIIIIII', fdt, 0, 0xD00DFEED, 64, 40, 48, 40, 17, 16, 0, 0, 8)\n"
                "    struct.pack_into('>II', fdt, 48, 9, 0)\n"
                "    (dts / 'blair-malmo-base.dtb').write_bytes(bytes(fdt))\n"
                "    (dts / 'blair-malmo-evb-overlay.dtbo').write_bytes(bytes(fdt))\n"
                "elif 'modules_install' in args:\n"
                "    mod_path = next(pathlib.Path(a.split('=', 1)[1]) for a in args if a.startswith('INSTALL_MOD_PATH='))\n"
                "    (mod_path / 'lib/modules/6.1.145-stub').mkdir(parents=True, exist_ok=True)\n",
                encoding="utf-8",
            )
            os.chmod(fake_make, 0o755)

            out_dir = td_path / "out"
            work_dir = td_path / "work"
            res = subprocess.run(
                ["bash", str(REPO_ROOT / "kernel" / "build.sh"), "malmo"],
                env=dict(
                    os.environ,
                    PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                    BUILD_MODE="baseline",
                    KERNEL_SRC_DIR=str(fake_ksrc),
                    KERNEL_DT_SRC_DIR=str(fake_dt),
                    OUT_DIR=str(out_dir),
                    BUILD_WORKDIR=str(work_dir),
                    CHECK_CONFIG_SH="/nonexistent",
                ),
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("--disable WERROR", cfg_log.read_text(encoding="utf-8"))
            self.assertIn("# CONFIG_WERROR is not set", (out_dir / "kernel" / "kernel.config").read_text(encoding="utf-8"))
            make_calls = [json.loads(ln) for ln in make_log.read_text(encoding="utf-8").splitlines()]
            dtbs_calls = [c for c in make_calls if "dtbs" in c["argv"]]
            self.assertEqual(len(dtbs_calls), 1, make_calls)
            self.assertIn("-@", (dtbs_calls[0]["dtc_flags_env"] or "").split())
            self.assertFalse(any(a.startswith("DTC_FLAGS=") for a in dtbs_calls[0]["argv"]), dtbs_calls[0])

    def test_vendor_ramdisk_mode_validation_and_single_platform_packaging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            # 1. Invalid VENDOR_RAMDISK_MODE rejected by verify_device_profiles.py
            bad1 = td_path / "badmode" / "malmo"
            _write_device_env(bad1, codename="malmo", extra_lines='VENDOR_RAMDISK_MODE="bogus"\n')
            e1 = verify_device_profiles.validate_device_profile_dir(bad1, {})
            self.assertTrue(any("VENDOR_RAMDISK_MODE" in e for e in e1), e1)

            # 2. single-platform + HAS_VENDOR_KERNEL_BOOT=1 rejected
            bad2 = td_path / "badcombo" / "malmo"
            _write_device_env(
                bad2,
                codename="malmo",
                extra_lines='VENDOR_RAMDISK_MODE="single-platform"\nHAS_VENDOR_KERNEL_BOOT="1"\n',
            )
            e2 = verify_device_profiles.validate_device_profile_dir(bad2, {})
            self.assertTrue(any("HAS_VENDOR_KERNEL_BOOT" in e for e in e2), e2)

            # 2b. Explicit empty VENDOR_RAMDISK_MODE="" rejected by verify_device_profiles.py
            bad_empty = td_path / "badempty" / "malmo"
            _write_device_env(bad_empty, codename="malmo", extra_lines='VENDOR_RAMDISK_MODE=""\n')
            e_empty = verify_device_profiles.validate_device_profile_dir(bad_empty, {})
            self.assertTrue(any("VENDOR_RAMDISK_MODE" in e for e in e_empty), e_empty)

            # 2c. Exported VENDOR_RAMDISK_MODE in caller env must NOT contaminate bash cross-check on Pixel profiles
            versions_path = REPO_ROOT / "kernel" / "VERSIONS.env"
            versions = verify_device_profiles.parse_env_file(
                versions_path.read_text(encoding="utf-8"), source_label=str(versions_path)
            )
            with mock.patch.dict(os.environ, {"VENDOR_RAMDISK_MODE": "single-platform"}):
                for dev in ("raven", "oriole"):
                    errs = verify_device_profiles.validate_device_profile_dir(
                        REPO_ROOT / "devices" / dev,
                        versions,
                        versions_path=versions_path,
                        crosscheck_bash=True,
                    )
                    self.assertEqual(errs, [], f"{dev} cross-check contaminated by env: {errs}")

            # 3. End-to-end initramfs/build.sh single-platform test (gzip ramdisk, stub mkbootimg + unpack_bootimg)
            shadow = td_path / "repo"
            for sub in ("initramfs", "kernel", "devices/testmoto"):
                (shadow / sub).mkdir(parents=True)
            for rel in ("initramfs/build.sh", "initramfs/init", "kernel/VERSIONS.env"):
                src = REPO_ROOT / rel
                dst = shadow / rel
                dst.write_bytes(src.read_bytes())
                os.chmod(dst, src.stat().st_mode)
            (shadow / "devices/testmoto/device.env").write_text(
                'DEVICE_CODENAME="testmoto"\n'
                'DEVICE_NAME="Test Moto"\n'
                'DEVICE_ARCH="arm64"\n'
                'DEVICE_SOC="sm6375"\n'
                'KERNEL_BACKEND="motorola-6.1"\n'
                'BOOT_HEADER_VERSION="4"\n'
                'HAS_INIT_BOOT="1"\n'
                'HAS_VENDOR_BOOT="1"\n'
                'HAS_VENDOR_KERNEL_BOOT="0"\n'
                'HAS_DTBO="1"\n'
                'RAMDISK_COMPRESSION="gzip"\n'
                'VENDOR_RAMDISK_MODE="single-platform"\n'
                'BOOT_PARTITION_SIZE="100663296"\n'
                'INIT_BOOT_PARTITION_SIZE="8388608"\n'
                'VENDOR_BOOT_PARTITION_SIZE="100663296"\n'
                'DTBO_PARTITION_SIZE="8388608"\n'
                'BOOT_PAGESIZE="4096"\n'
                'VENDOR_BOOT_PAGESIZE="4096"\n'
                'KERNEL_BASE="0x00000000"\n'
                'KERNEL_OFFSET="0x00008000"\n'
                'RAMDISK_OFFSET="0x01000000"\n'
                'TAGS_OFFSET="0x00000100"\n'
                'DTB_OFFSET="0x01f00000"\n'
                'KERNEL_IMAGE="Image"\n'
                'DTB_FILES="test.dtb"\n'
                'DTBO_FILE="dtbo.img"\n'
                'ROOTFS_PARTITION="userdata"\n'
                'KERNEL_CMDLINE="console=ttyMSM0 bootconfig"\n'
                'VENDOR_BOOTCONFIG="androidboot.hardware=qcom"\n',
                encoding="utf-8",
            )
            (shadow / "devices/testmoto/modules.boot").write_text("dummy.ko\n", encoding="utf-8")

            out_dir = td_path / "out"
            kdir = out_dir / "kernel"
            mod_dir = kdir / "lib" / "modules" / "6.1.145-test"
            mod_dir.mkdir(parents=True)
            (kdir / "kernel.release").write_text("6.1.145-test\n", encoding="utf-8")
            (kdir / "Image").write_bytes(b"FAKEKERNEL" * 16)
            (kdir / "test.dtb").write_bytes(_make_minimal_fdt(64))
            (kdir / "dtbo.img").write_bytes(mkdtboimg.build_dtbo_image([_make_minimal_fdt(64)]))
            (mod_dir / "dummy.ko").write_bytes(b"\x7fELF" + b"\x00" * 60)

            fake_bb = td_path / "busybox"
            fake_bb.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_bb, 0o755)

            mkboot_log = td_path / "mkbootimg.log"
            saved_vramdisk = td_path / "saved_vramdisk.cpio.gz"
            fake_mkboot = td_path / "mkbootimg.py"
            fake_mkboot.write_text(
                "import pathlib, shutil, sys\n"
                f"log = pathlib.Path({str(mkboot_log)!r})\n"
                "args = sys.argv[1:]\n"
                "with log.open('a', encoding='utf-8') as f:\n"
                "    f.write(' | '.join(args) + '\\n')\n"
                "for flag in ('--output', '--vendor_boot'):\n"
                "    if flag in args:\n"
                "        outp = pathlib.Path(args[args.index(flag) + 1])\n"
                "        outp.write_bytes(b'IMG' * 16)\n"
                "if '--vendor_ramdisk_fragment' in args:\n"
                "    frag = pathlib.Path(args[args.index('--vendor_ramdisk_fragment') + 1])\n"
                f"    shutil.copy2(frag, pathlib.Path({str(saved_vramdisk)!r}))\n",
                encoding="utf-8",
            )
            os.chmod(fake_mkboot, 0o755)

            fake_unpack = td_path / "unpack_bootimg.py"
            fake_unpack.write_text(
                "import sys\n"
                "print('stub unpack_bootimg:', ' '.join(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            os.chmod(fake_unpack, 0o755)

            fake_bin = td_path / "fake-bin"
            fake_bin.mkdir()
            fake_depmod = fake_bin / "depmod"
            fake_depmod.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "base = pathlib.Path(args[args.index('-b') + 1])\n"
                "kver = args[-1]\n"
                "mdir = base / 'lib' / 'modules' / kver\n"
                "mdir.mkdir(parents=True, exist_ok=True)\n"
                "kos = sorted(p.relative_to(mdir).as_posix() for p in mdir.rglob('*.ko'))\n"
                "(mdir / 'modules.dep').write_text(''.join(f'{k}:\\n' for k in kos), encoding='utf-8')\n",
                encoding="utf-8",
            )
            os.chmod(fake_depmod, 0o755)

            # Even if host unpack_bootimg exists on PATH, explicit UNPACK_BOOTIMG stub isolates this test.
            res = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testmoto"],
                env=dict(
                    os.environ,
                    PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                    OUT_DIR=str(out_dir),
                    BUSYBOX_ARM64=str(fake_bb),
                    MKBOOTIMG=str(fake_mkboot),
                    UNPACK_BOOTIMG=str(fake_unpack),
                    SHELL_MODE="1",
                ),
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            log_text = mkboot_log.read_text(encoding="utf-8")
            vboot_lines = [ln for ln in log_text.splitlines() if "--vendor_boot" in ln]
            self.assertEqual(len(vboot_lines), 1, log_text)
            self.assertEqual(vboot_lines[0].count("--vendor_ramdisk_fragment"), 1, vboot_lines[0])
            self.assertIn("--ramdisk_type | platform", vboot_lines[0])
            self.assertNotIn("--ramdisk_type | dlkm", vboot_lines[0])

            # Confirm the single platform fragment actually contains first_stage_ramdisk, modules.boot, and dummy.ko
            import zlib
            raw_vramdisk = saved_vramdisk.read_bytes()
            self.assertEqual(len(raw_vramdisk) % 16, 0)
            self.assertTrue(raw_vramdisk.endswith(b"\x00\x00\x00\x00"))
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            cpio_raw = decomp.decompress(raw_vramdisk) + decomp.flush()
            self.assertIn(b"first_stage_ramdisk", cpio_raw)
            self.assertIn(b"lib/modules/modules.boot", cpio_raw)
            self.assertIn(b"dummy.ko", cpio_raw)

            # 4. Ambient VENDOR_RAMDISK_MODE=single-platform must NOT override a profile that omits it (defaults to split)
            split_env = (shadow / "devices/testmoto/device.env").read_text(encoding="utf-8").replace(
                'VENDOR_RAMDISK_MODE="single-platform"\n', ""
            )
            (shadow / "devices/testmoto/device.env").write_text(split_env, encoding="utf-8")
            mkboot_log.unlink()
            res_split = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testmoto"],
                env=dict(
                    os.environ,
                    PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                    OUT_DIR=str(out_dir),
                    BUSYBOX_ARM64=str(fake_bb),
                    MKBOOTIMG=str(fake_mkboot),
                    UNPACK_BOOTIMG=str(fake_unpack),
                    VENDOR_RAMDISK_MODE="single-platform",
                    SHELL_MODE="1",
                ),
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_split.returncode, 0, res_split.stdout + res_split.stderr)
            split_vboot = [ln for ln in mkboot_log.read_text(encoding="utf-8").splitlines() if "--vendor_boot" in ln]
            self.assertEqual(len(split_vboot), 1)
            self.assertEqual(split_vboot[0].count("--vendor_ramdisk_fragment"), 2, split_vboot[0])
            self.assertIn("--ramdisk_type | dlkm", split_vboot[0])

            # 5. Explicit VENDOR_RAMDISK_MODE="" in device.env must be rejected by initramfs/build.sh
            (shadow / "devices/testmoto/device.env").write_text(split_env + 'VENDOR_RAMDISK_MODE=""\n', encoding="utf-8")
            res_empty = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testmoto"],
                env=dict(
                    os.environ,
                    PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                    OUT_DIR=str(out_dir),
                    BUSYBOX_ARM64=str(fake_bb),
                    MKBOOTIMG=str(fake_mkboot),
                    UNPACK_BOOTIMG=str(fake_unpack),
                    SHELL_MODE="1",
                ),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_empty.returncode, 0)
            self.assertIn("VENDOR_RAMDISK_MODE", res_empty.stderr)

    def test_flash_vbmeta_system_validation_and_dry_run_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            boot_dir = td_path / "boot"
            boot_dir.mkdir()
            # Minimal valid ANDROID! v4 split boot set (boot + init_boot + vendor_boot) + manifest
            boot_hdr = bytearray(4096 * 2)
            boot_hdr[0:8] = b"ANDROID!"
            struct.pack_into("<9I", boot_hdr, 8, 64, 0, 0, 1584, 0, 0, 0, 0, 4)
            (boot_dir / "boot.img").write_bytes(bytes(boot_hdr))

            init_boot_hdr = bytearray(4096 * 2)
            init_boot_hdr[0:8] = b"ANDROID!"
            struct.pack_into("<9I", init_boot_hdr, 8, 0, 64, 0, 1584, 0, 0, 0, 0, 4)
            (boot_dir / "init_boot.img").write_bytes(bytes(init_boot_hdr))

            vboot_hdr = bytearray(4096 * 2)
            vboot_hdr[0:8] = b"VNDRBOOT"
            struct.pack_into("<2I", vboot_hdr, 8, 4, 4096)
            struct.pack_into("<IIQ", vboot_hdr, 2096, 2128, 0, 0)
            (boot_dir / "vendor_boot.img").write_bytes(bytes(vboot_hdr))

            (boot_dir / "boot-manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "device": "malmo",
                        "kernel_release": "6.1.145",
                        "boot_header_version": 4,
                        "ramdisk_compression": "lz4",
                        "shell_mode": 1,
                        "images": [
                            {"partition": "boot", "file": "boot.img", "size": len(boot_hdr)},
                            {"partition": "init_boot", "file": "init_boot.img", "size": len(init_boot_hdr)},
                            {"partition": "vendor_boot", "file": "vendor_boot.img", "size": len(vboot_hdr)},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # Minimal valid AVB0 vbmeta images (256-byte header, auth=0, aux=0)
            avb0 = bytearray(4096)
            avb0[0:4] = b"AVB0"
            struct.pack_into(">II", avb0, 4, 1, 0)
            vb = td_path / "vbmeta.img"
            vbs = td_path / "vbmeta_system.img"
            vb.write_bytes(bytes(avb0))
            vbs.write_bytes(bytes(avb0))

            bad_vbs = td_path / "bad_vbmeta_system.img"
            bad_vbs.write_bytes(b"NOT_AVB0" * 64)

            # Rejects garbage magic and non-AVB0 image (e.g. boot.img) passed to --vbmeta-system
            with mock.patch.object(flash, "find_fastboot", return_value="fastboot"):
                with self.assertRaises(SystemExit) as ctx_bad_magic:
                    flash.main(
                        [
                            "--boot-dir", str(boot_dir),
                            "--slot", "b",
                            "--vbmeta-system", str(bad_vbs),
                            "--dry-run",
                        ]
                    )
                self.assertIn("unrecognized Android image magic", str(ctx_bad_magic.exception))

                with self.assertRaises(SystemExit) as ctx_bad_type:
                    flash.main(
                        [
                            "--boot-dir", str(boot_dir),
                            "--slot", "b",
                            "--vbmeta-system", str(boot_dir / "boot.img"),
                            "--dry-run",
                        ]
                    )
                self.assertIn("not a valid AVB0", str(ctx_bad_type.exception))

                # Rejects AVB0 vbmeta_system with nonzero flags (flags=2 or flags=3 forbidden by libavb on chained VBMeta)
                for bad_flag in (2, 3):
                    bad_flag_img = td_path / f"vbmeta_system_flags_{bad_flag}.img"
                    flagged_avb = bytearray(avb0)
                    struct.pack_into(">I", flagged_avb, 120, bad_flag)
                    bad_flag_img.write_bytes(bytes(flagged_avb))
                    with self.assertRaises(SystemExit) as ctx_flag:
                        flash.main(
                            [
                                "--boot-dir", str(boot_dir),
                                "--slot", "b",
                                "--vbmeta-system", str(bad_flag_img),
                                "--dry-run",
                            ]
                        )
                    self.assertIn("nonzero AVB flags", str(ctx_flag.exception))

                # Rejects --ram-boot combined with --vbmeta-system
                with self.assertRaises(SystemExit) as ctx_ram:
                    flash.main(
                        [
                            "--boot-dir", str(boot_dir),
                            "--ram-boot",
                            "--vbmeta-system", str(vbs),
                            "--dry-run",
                        ]
                    )
                self.assertIn("--vbmeta-system", str(ctx_ram.exception))

            # Dry-run prints vbmeta_b with disable flags, and vbmeta_system_b as-is (no disable flags)
            r_dry = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "flash.py"),
                    "--boot-dir", str(boot_dir),
                    "--slot", "b",
                    "--vbmeta", str(vb),
                    "--vbmeta-system", str(vbs),
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
            )
            # In environments without fastboot binary installed, run via mock in-process
            if r_dry.returncode != 0 and "fastboot not found" in r_dry.stderr:
                import io
                from contextlib import redirect_stdout
                buf = io.StringIO()
                with mock.patch.object(flash, "find_fastboot", return_value="fastboot"), redirect_stdout(buf):
                    rc = flash.main(
                        [
                            "--boot-dir", str(boot_dir),
                            "--slot", "b",
                            "--vbmeta", str(vb),
                            "--vbmeta-system", str(vbs),
                            "--dry-run",
                        ]
                    )
                self.assertEqual(rc, 0)
                dry_out = buf.getvalue()
            else:
                self.assertEqual(r_dry.returncode, 0, r_dry.stdout + r_dry.stderr)
                dry_out = r_dry.stdout
            self.assertIn("--disable-verity --disable-verification flash vbmeta_b", dry_out)
            self.assertIn(f"flash vbmeta_system_b {vbs}", dry_out)
            self.assertNotIn("--disable-verity --disable-verification flash vbmeta_system_b", dry_out)

            # Live preflight checks via mocked fastboot (missing, oversized, and --slot none slotted/unslotted)
            base_ab_getvar = (
                "(bootloader) product: malmo\n"
                "(bootloader) is-userspace: no\n"
                "(bootloader) securestate: flashing_unlocked\n"
                "(bootloader) current-slot: a\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) has-slot:boot: yes\n"
                "(bootloader) has-slot:init_boot: yes\n"
                "(bootloader) has-slot:vendor_boot: yes\n"
                "(bootloader) has-slot:vbmeta: yes\n"
                "(bootloader) partition-size:boot_b: 0x6000000\n"
                "(bootloader) partition-size:init_boot_b: 0x800000\n"
                "(bootloader) partition-size:vendor_boot_b: 0x6000000\n"
                "(bootloader) partition-size:vbmeta_b: 0x10000\n"
            )

            def run_live_with_getvar(
                getvar_text: str, extra_args: list[str], writes_log: list[list[str]] | None = None
            ) -> list[list[str]]:
                writes: list[list[str]] = writes_log if writes_log is not None else []

                def fake_subproc(cmd: list[str], *a: object, **kw: object) -> subprocess.CompletedProcess[str]:
                    if "getvar" in cmd:
                        var_name = cmd[-1]
                        if var_name == "all":
                            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=getvar_text)
                        for line in getvar_text.splitlines():
                            if f"{var_name}:" in line:
                                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=line + "\n")
                        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=f"FAILED (remote: 'GetVar Variable Not found')\n")
                    writes.append(cmd)
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                with (
                    mock.patch.object(flash, "find_fastboot", return_value="fastboot"),
                    mock.patch.object(flash, "resolve_pinned_fastboot_serial", return_value="ZY22TEST"),
                    mock.patch.object(flash.subprocess, "run", side_effect=fake_subproc),
                ):
                    flash.main(["--boot-dir", str(boot_dir), *extra_args])
                return writes

            # 1. Missing vbmeta_system_b aborts in preflight before any flash write
            missing_writes: list[list[str]] = []
            with self.assertRaises(SystemExit) as ctx_missing:
                run_live_with_getvar(
                    base_ab_getvar,
                    ["--slot", "b", "--vbmeta", str(vb), "--vbmeta-system", str(vbs)],
                    writes_log=missing_writes,
                )
            self.assertEqual(missing_writes, [])
            self.assertIn("vbmeta_system_b", str(ctx_missing.exception))
            self.assertIn("does not exist", str(ctx_missing.exception))

            # 2. Oversized vbmeta_system_b aborts in preflight before any flash write
            oversized_writes: list[list[str]] = []
            with self.assertRaises(SystemExit) as ctx_oversized:
                run_live_with_getvar(
                    base_ab_getvar + "(bootloader) has-slot:vbmeta_system: yes\n(bootloader) partition-size:vbmeta_system_b: 0x400\n",
                    ["--slot", "b", "--vbmeta", str(vb), "--vbmeta-system", str(vbs)],
                    writes_log=oversized_writes,
                )
            self.assertEqual(oversized_writes, [])
            self.assertIn("vbmeta_system_b", str(ctx_oversized.exception))
            self.assertIn("exceeds partition", str(ctx_oversized.exception))

            # 3. Valid vbmeta_system_b succeeds and flashes as-is (without disable flags)
            ab_writes = run_live_with_getvar(
                base_ab_getvar + "(bootloader) has-slot:vbmeta_system: yes\n(bootloader) partition-size:vbmeta_system_b: 0x10000\n",
                ["--slot", "b", "--vbmeta", str(vb), "--vbmeta-system", str(vbs)],
            )
            self.assertIn(["fastboot", "-s", "ZY22TEST", "--disable-verity", "--disable-verification", "flash", "vbmeta_b", str(vb)], ab_writes)
            self.assertIn(["fastboot", "-s", "ZY22TEST", "flash", "vbmeta_system_b", str(vbs)], ab_writes)

            # 4. --slot none accepts unslotted vbmeta_system and refuses slotted vbmeta_system
            unslotted_base = (
                "(bootloader) product: malmo\n"
                "(bootloader) is-userspace: no\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) slot-count: 0\n"
                "(bootloader) has-slot:boot: no\n"
                "(bootloader) has-slot:init_boot: no\n"
                "(bootloader) has-slot:vendor_boot: no\n"
                "(bootloader) partition-size:boot: 0x6000000\n"
                "(bootloader) partition-size:init_boot: 0x800000\n"
                "(bootloader) partition-size:vendor_boot: 0x6000000\n"
                "(bootloader) partition-size:vbmeta_system: 0x10000\n"
            )
            none_writes = run_live_with_getvar(
                unslotted_base + "(bootloader) has-slot:vbmeta_system: no\n",
                ["--slot", "none", "--vbmeta-system", str(vbs)],
            )
            self.assertIn(["fastboot", "-s", "ZY22TEST", "flash", "vbmeta_system", str(vbs)], none_writes)

            slotted_writes: list[list[str]] = []
            with self.assertRaises(SystemExit) as ctx_slotted:
                run_live_with_getvar(
                    unslotted_base + "(bootloader) has-slot:vbmeta_system: yes\n",
                    ["--slot", "none", "--vbmeta-system", str(vbs)],
                    writes_log=slotted_writes,
                )
            self.assertEqual(slotted_writes, [])
            self.assertIn("--slot none", str(ctx_slotted.exception))


if __name__ == "__main__":
    unittest.main()
