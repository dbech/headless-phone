#!/usr/bin/env python3
"""Tests for the table-driven N-distro registry across rootfs, verifier, mkconfig, and CI planner."""

from __future__ import annotations

import copy
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

from tools import ci_plan
from tools import distros as distro_registry
from tools import mkconfig
from tools import verify_device_profiles as vdp

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _make_three_distro_manifest() -> dict:
    raw = json.loads((REPO_ROOT / "rootfs" / "distros.json").read_text(encoding="utf-8"))
    raw["distros"]["alpine"] = {
        "id": "alpine",
        "label": "Alpine Linux",
        "short_label": "Alpine",
        "builder": "rootfs/alpine/build.sh",
        "rootfs_subdir": "rootfs-alpine",
        "image_suffix": "-alpine",
        "verification_env_var": "ALPINE_VERIFICATION_STATUS",
        "attestation_location": "distros",
        "ci_matrix_var": "ALPINE_DEVICES_JSON",
        "ci_action": ".github/actions/build-rootfs-alpine",
        "network_backend": "networkmanager",
        "ssh_service": "sshd.service",
        "user_groups": ["wheel", "dialout", "plugdev"],
        "optional_groups": ["wheel", "docker", "kvm"],
        "package_manager": "apk",
        "supported_workloads": [],
        "has_legacy_factory_user": False,
        "ap_band_shows_channel": False,
        "serial_wifi_hint_kind": "nmcli",
        "docs_table_label": "Alpine Linux",
    }
    return raw


def _make_distro_attestation(**overrides: object) -> dict:
    rec: dict[str, object] = {
        "verified_on_real_hardware": True,
        "verified_date": "2026-12-28",
        "verified_by": "tester",
        "hardware_units": "1x Synthetic Board",
        "kernel_backend": "mainline",
        "kernel_commit": "a" * 40,
        "is_ab_device": True,
        "boot_header_version": 4,
        "has_init_boot": False,
        "has_vendor_boot": True,
        "has_vendor_kernel_boot": False,
        "has_dtbo": True,
        "avb_hash_footer": False,
        "bootctrl_backend": "none",
        "bootctrl_allow_slot_switch": False,
        "bootloader_versions": ["bl-1.0"],
        "fastboot_product": "testdev",
        "kernel_release": "7.3.8",
        "required_checks": {
            "bootloader_unlocked": True,
            "stage1_initramfs_boot": True,
            "os_cold_boot_ssh": True,
            "networking_verified": True,
            "usb_recovery_console": True,
            "docker_verified": True,
            "ab_bootctrl_verified": False,
            "same_slot_ota_verified": True,
            "webusb_install_verified": True,
            "cross_slot_ota_verified": False,
        },
        "notes": "Verified live on synthetic hardware.",
    }
    rec.update(overrides)
    return rec


class TestMultiDistroRegistry(unittest.TestCase):
    def test_repo_manifest_loads_and_matches_builders(self) -> None:
        reg = distro_registry.load_distro_registry(REPO_ROOT)
        self.assertEqual(reg.default_distro, "debian")
        self.assertIn(reg.default_distro, reg.order)
        self.assertEqual(reg.order[0], reg.default_distro)
        self.assertEqual(reg.non_default_distros, tuple(d for d in reg.order if d != reg.default_distro))
        for d in reg.order:
            spec = reg.get(d)
            builder_path = REPO_ROOT / spec.builder
            self.assertTrue(builder_path.is_file(), f"missing builder {builder_path}")
            action_path = REPO_ROOT / spec.ci_action / "action.yml"
            self.assertTrue(action_path.is_file(), f"missing CI action {action_path}")

    def test_manifest_validation_rejects_invalid_entries(self) -> None:
        base = _make_three_distro_manifest()
        reg = distro_registry.parse_distro_registry(base)
        self.assertEqual(reg.order, (*distro_registry.DISTRO_ORDER, "alpine"))
        self.assertEqual(reg.non_default_distros, (*distro_registry.NON_DEFAULT_DISTROS, "alpine"))

        bad_suffix = copy.deepcopy(base)
        bad_suffix["distros"]["alpine"]["image_suffix"] = "-alp"
        with self.assertRaisesRegex(ValueError, "image_suffix"):
            distro_registry.parse_distro_registry(bad_suffix)

        bad_attest = copy.deepcopy(base)
        bad_attest["distros"]["alpine"]["attestation_location"] = "top_level"
        with self.assertRaisesRegex(ValueError, "attestation_location"):
            distro_registry.parse_distro_registry(bad_attest)

        bad_ver_var = copy.deepcopy(base)
        bad_ver_var["distros"]["alpine"]["verification_env_var"] = "CUSTOM_STATUS"
        with self.assertRaisesRegex(ValueError, "verification_env_var"):
            distro_registry.parse_distro_registry(bad_ver_var)

        bad_reserved = copy.deepcopy(base)
        bad_reserved["distros"]["all"] = copy.deepcopy(base["distros"]["alpine"])
        bad_reserved["distros"]["all"]["id"] = "all"
        with self.assertRaisesRegex(ValueError, "invalid or reserved distro id"):
            distro_registry.parse_distro_registry(bad_reserved)

        bad_group = copy.deepcopy(base)
        bad_group["distros"]["alpine"]["user_groups"] = ["wheel;rm -rf /"]
        with self.assertRaisesRegex(ValueError, "user_groups"):
            distro_registry.parse_distro_registry(bad_group)

        bad_net = copy.deepcopy(base)
        bad_net["distros"]["alpine"]["network_backend"] = "wicked"
        with self.assertRaisesRegex(ValueError, "network_backend"):
            distro_registry.parse_distro_registry(bad_net)

        dup_matrix = copy.deepcopy(base)
        dup_matrix["distros"]["alpine"]["ci_matrix_var"] = "ARCH_DEVICES_JSON"
        with self.assertRaisesRegex(ValueError, "duplicate ci_matrix_var"):
            distro_registry.parse_distro_registry(dup_matrix)

    def test_verify_device_profiles_supports_third_distro_end_to_end(self) -> None:
        reg = distro_registry.parse_distro_registry(_make_three_distro_manifest())
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dev_dir = root / "devices" / "testdev"
            dev_dir.mkdir(parents=True)
            env_lines = [
                'DEVICE_CODENAME="testdev"',
                'DEVICE_NAME="Synthetic Phone"',
                'KERNEL_BACKEND="mainline"',
                f'DEVICE_KERNEL_COMMIT="{"a" * 40}"',
                'SUPPORTED_DISTROS="debian arch alpine"',
                'ALPINE_VERIFICATION_STATUS="verified"',
            ]
            (dev_dir / "device.env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")

            # Missing hardware-verification.json fails closed for ALPINE_VERIFICATION_STATUS.
            errs = vdp.validate_device_profile_dir(dev_dir, {}, crosscheck_bash=False, registry=reg)
            self.assertTrue(any("ALPINE_VERIFICATION_STATUS" in e for e in errs), errs)

            # Valid distros.alpine attestation passes cleanly.
            hw_rec = {
                "schema_version": 1,
                "device": "testdev",
                "distros": {"alpine": _make_distro_attestation()},
            }
            (dev_dir / "hardware-verification.json").write_text(json.dumps(hw_rec), encoding="utf-8")
            errs_ok = vdp.validate_device_profile_dir(dev_dir, {}, crosscheck_bash=False, registry=reg)
            self.assertEqual(errs_ok, [])

            # Reserved -alpine suffix is automatically rejected.
            bad_dir = root / "devices" / "test-alpine"
            bad_dir.mkdir(parents=True)
            (bad_dir / "device.env").write_text(
                'DEVICE_CODENAME="test-alpine"\nDEVICE_NAME="Bad"\nKERNEL_BACKEND="mainline"\n',
                encoding="utf-8",
            )
            bad_errs = vdp.validate_device_profile_dir(bad_dir, {}, crosscheck_bash=False, registry=reg)
            self.assertTrue(any("must not end in '-alpine'" in e for e in bad_errs), bad_errs)

            # CI matrix gate automatically checks ALPINE_DEVICES_JSON outside workflow_dispatch.
            ci_dir = root / ".github" / "workflows"
            ci_dir.mkdir(parents=True)
            (ci_dir / "ci.yml").write_text(
                "DEVICES_JSON='[\"testdev\"]'\nALPINE_DEVICES_JSON='[\"testdev\"]'\n",
                encoding="utf-8",
            )
            self.assertEqual(
                vdp.validate_ci_default_matrices(
                    root,
                    {"testdev": "verified"},
                    distro_statuses={"arch": {}, "alpine": {"testdev": "verified"}},
                    registry=reg,
                ),
                [],
            )
            ci_fail = vdp.validate_ci_default_matrices(
                root,
                {"testdev": "verified"},
                distro_statuses={"arch": {}, "alpine": {"testdev": "experimental"}},
                registry=reg,
            )
            self.assertTrue(any("ALPINE_VERIFICATION_STATUS='experimental'" in e for e in ci_fail), ci_fail)

    def test_mkconfig_selects_network_backend_and_groups_from_registry(self) -> None:
        raw = _make_three_distro_manifest()
        raw["distros"]["ubuntu"] = {
            **raw["distros"]["debian"],
            "id": "ubuntu",
            "label": "Ubuntu 24.04",
            "short_label": "Ubuntu",
            "builder": "rootfs/ubuntu/build.sh",
            "rootfs_subdir": "rootfs-ubuntu",
            "image_suffix": "-ubuntu",
            "verification_env_var": "UBUNTU_VERIFICATION_STATUS",
            "attestation_location": "distros",
            "ci_matrix_var": "UBUNTU_DEVICES_JSON",
            "ci_action": ".github/actions/build-rootfs-ubuntu",
            "user_groups": ["sudo", "adm", "dialout"],
            "optional_groups": ["docker", "video"],
            "docs_table_label": "Ubuntu",
        }
        reg = distro_registry.parse_distro_registry(raw)

        # Alpine uses NetworkManager + sshd.service + custom groups from registry.
        alpine_seed = mkconfig.build_seed(
            {"wifi_ssid": "LabNet", "wifi_psk": "supersecret1", "static_ip": "192.0.2.50/24"},
            distro="alpine",
            registry=reg,
        )
        self.assertEqual(alpine_seed["network-config"], "config: disabled\n")
        self.assertIn("headless-wifi.nmconnection", alpine_seed["user-data"])
        self.assertIn("headless-wired.nmconnection", alpine_seed["user-data"])
        self.assertIn("groups: [wheel, dialout, plugdev]", alpine_seed["user-data"])
        self.assertIn("for g in wheel docker kvm;", alpine_seed["user-data"])
        self.assertIn("sshd.service", alpine_seed["user-data"])

        # Ubuntu uses Netplan + ssh.service + its own groups from registry.
        ubuntu_seed = mkconfig.build_seed(
            {"wifi_ssid": "LabNet", "wifi_psk": "supersecret1", "static_ip": "192.0.2.50/24"},
            distro="ubuntu",
            registry=reg,
        )
        self.assertIn("renderer: networkd", ubuntu_seed["network-config"])
        self.assertIn("LabNet", ubuntu_seed["network-config"])
        self.assertIn("groups: [sudo, adm, dialout]", ubuntu_seed["user-data"])
        self.assertIn("for g in docker video;", ubuntu_seed["user-data"])
        self.assertNotIn("nmcli", ubuntu_seed["user-data"])

    def test_rootfs_stage_device_config_gates_bootctrl_for_any_non_default_distro(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "repo"
            conf_stage = pathlib.Path(td) / "conf"
            conf_stage.mkdir()
            (root / "rootfs").mkdir(parents=True)
            (root / "tools").symlink_to(REPO_ROOT / "tools")
            (root / "rootfs" / "build.sh").symlink_to(REPO_ROOT / "rootfs" / "build.sh")
            (root / "rootfs" / "distros.json").write_text(
                json.dumps(_make_three_distro_manifest()), encoding="utf-8"
            )
            env_base = {
                **os.environ,
                "REPO_ROOT": str(root),
                "DEVICE": "test",
                "DEFAULT_USER": "admin",
                "CONF_STAGE": str(conf_stage),
                "BOOT_DEVICE": "1.ufs",
                "BOOTCTRL_BACKEND": "gpt-ab",
                "BOOTCTRL_ALLOW_BOOTLOADERS": "BL-1",
                "BOOTCTRL_ALLOW_SLOT_SWITCH": "1",
            }
            # Unregistered distro fails closed instead of guessing a verification env var.
            bad_proc = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", "source rootfs/build.sh; stage_device_config"],
                cwd=root,
                env={**env_base, "DISTRO": "unregistered"},
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(bad_proc.returncode, 0)

            # Experimental registered third distro (`alpine`) gets bootctrl disabled automatically.
            subprocess.run(
                ["bash", "-euo", "pipefail", "-c", "source rootfs/build.sh; stage_device_config"],
                cwd=root,
                env={**env_base, "DISTRO": "alpine"},
                check=True,
            )
            conf = dict(
                line.split("=", 1) for line in (conf_stage / "bootctrl.conf").read_text().splitlines()
            )
            self.assertEqual(conf["BOOTCTRL_BACKEND"], "none")
            self.assertEqual(conf["BOOTCTRL_ALLOW_BOOTLOADERS"], "")
            self.assertEqual(conf["BOOTCTRL_ALLOW_SLOT_SWITCH"], "0")

            # Once ALPINE_VERIFICATION_STATUS=verified, bootctrl passes through.
            subprocess.run(
                ["bash", "-euo", "pipefail", "-c", "source rootfs/build.sh; stage_device_config"],
                cwd=root,
                env={**env_base, "DISTRO": "alpine", "ALPINE_VERIFICATION_STATUS": "verified"},
                check=True,
            )
            conf_ok = dict(
                line.split("=", 1) for line in (conf_stage / "bootctrl.conf").read_text().splitlines()
            )
            self.assertEqual(conf_ok["BOOTCTRL_BACKEND"], "gpt-ab")
            self.assertEqual(conf_ok["BOOTCTRL_ALLOW_BOOTLOADERS"], "BL-1")

    def test_ci_plan_scopes_and_flattens_three_distros(self) -> None:
        reg = distro_registry.parse_distro_registry(_make_three_distro_manifest())
        verified = ["raven", "oriole", "pdx223", "rango", "flame"]
        verified_by_distro = {
            "debian": verified,
            "arch": ["raven", "flame"],
            "alpine": ["flame"],
        }

        # Alpine-only rootfs path triggers ONLY alpine rootfs build.
        p_alpine = ci_plan.plan_automatic_ci(
            REPO_ROOT,
            event="pull_request",
            ref="refs/pull/1/merge",
            verified_devices=verified,
            verified_distro_devices=verified_by_distro,
            changed_files=["rootfs/alpine/build.sh"],
            registry=reg,
        )
        self.assertFalse(p_alpine["run_build"])
        self.assertTrue(p_alpine["run_rootfs_build"])
        self.assertEqual(p_alpine["distro_devices"], {"debian": [], "arch": [], "alpine": ["flame"]})
        self.assertEqual(
            p_alpine["rootfs_matrix"],
            [{"distro": "alpine", "device": "flame", "rootfs_subdir": "rootfs-alpine"}],
        )

        # Device-specific alpine dir triggers ONLY alpine for that device.
        p_dev_alpine = ci_plan.plan_automatic_ci(
            REPO_ROOT,
            event="pull_request",
            ref="refs/pull/1/merge",
            verified_devices=verified,
            verified_distro_devices=verified_by_distro,
            changed_files=["devices/flame/alpine/packages.txt"],
            registry=reg,
        )
        self.assertEqual(p_dev_alpine["distro_devices"], {"debian": [], "arch": [], "alpine": ["flame"]})

        # Shared rootfs/distros.json triggers all verified distros and flattens rootfs_matrix cleanly.
        p_shared = ci_plan.plan_automatic_ci(
            REPO_ROOT,
            event="pull_request",
            ref="refs/pull/1/merge",
            verified_devices=verified,
            verified_distro_devices=verified_by_distro,
            changed_files=["rootfs/distros.json"],
            registry=reg,
        )
        self.assertEqual(p_shared["kernel_devices"], [])
        self.assertEqual(p_shared["distro_devices"], verified_by_distro)
        self.assertEqual(len(p_shared["rootfs_matrix"]), len(verified) + 2 + 1)


if __name__ == "__main__":
    unittest.main()
