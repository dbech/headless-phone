#!/usr/bin/env python3
"""Unit tests for offline early-boot provisioner (`firstboot-provision`)."""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_firstboot_provision():
    mod_path = REPO_ROOT / "rootfs/overlay/usr/local/sbin/firstboot-provision"
    loader = importlib.machinery.SourceFileLoader("headless_firstboot_provision", str(mod_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _write_pkg(stage: pathlib.Path, name: str, data: bytes, role: str) -> dict[str, object]:
    p = stage / name
    p.write_bytes(data)
    return {
        "filename": name,
        "role": role,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


class TestFirstbootProvision(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_firstboot_provision()

    def _make_root(self, tmp: pathlib.Path, distro: str = "debian") -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
        root = tmp / "root"
        (root / "etc/headless-phone").mkdir(parents=True)
        (root / "etc/headless-phone/distro").write_text(f"{distro}\n", encoding="utf-8")
        stage = root / "var/lib/headless-phone/firstboot-pkgs"
        stage.mkdir(parents=True)
        run_dir = root / "run/headless-phone"
        run_dir.mkdir(parents=True)
        return root, stage, run_dir

    def _stage_payload(
        self,
        stage: pathlib.Path,
        *,
        device: str = "rango",
        distro: str = "debian",
        kver: str = "6.18.12-headless",
        signed: bool = False,
        enable_services: list[str] | None = None,
    ) -> dict[str, object]:
        ext = "deb" if distro == "debian" else "pkg.tar.zst"
        pkgs = [
            _write_pkg(stage, f"headless-phone-device-{device}_0.9.0_arm64.{ext}", b"device-pkg-bytes", "device"),
            _write_pkg(
                stage,
                f"headless-phone-kernel-{device}-{kver}_0.9.0_arm64.{ext}",
                b"kernel-ver-bytes",
                "kernel-versioned",
            ),
            _write_pkg(stage, f"headless-phone-kernel-{device}_0.9.0_arm64.{ext}", b"kernel-meta-bytes", "kernel-meta"),
        ]
        manifest: dict[str, object] = {
            "schema_version": 1,
            "device": device,
            "distro": distro,
            "package_format": "deb" if distro == "debian" else "arch",
            "version": "0.9.0",
            "required_system_version": "0.9.0",
            "kernel_release": kver,
            "signed": signed,
            "enable_services": enable_services or [],
            "packages": pkgs,
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return manifest

    def test_noop_when_stage_absent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fbp-noop-") as td:
            root = pathlib.Path(td) / "root"
            (root / "etc/headless-phone").mkdir(parents=True)
            (root / "etc/headless-phone/distro").write_text("debian\n", encoding="utf-8")
            calls: list[list[str]] = []

            def fake_run(cmd, **_kw):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            rc = self.mod.provision(root_dir=root, running_kver="6.1.0", run_cmd=fake_run)
            self.assertEqual(rc, 0)
            self.assertEqual(calls, [])

    def test_debian_device_before_kernel_order_and_service_handoff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fbp-deb-") as td:
            root, stage, run_dir = self._make_root(pathlib.Path(td), distro="debian")
            kver = "7.3.8-headless"
            self._stage_payload(
                stage,
                device="flame",
                distro="debian",
                kver=kver,
                enable_services=["pd-mapper.service", "rmtfs.service", "tqftpserv.service"],
            )
            calls: list[tuple[list[str], dict[str, str]]] = []

            enabled_svcs: set[str] = set()

            def fake_run(cmd, **kw):
                cmd_list = [str(c) for c in cmd]
                calls.append((cmd_list, dict(kw.get("env") or {})))
                if cmd_list[0] == "systemctl":
                    if "enable" in cmd_list:
                        enabled_svcs.add(cmd_list[-1])
                        return subprocess.CompletedProcess(cmd_list, 0, "", "")
                    if "is-enabled" in cmd_list:
                        svc = cmd_list[-1]
                        if svc in enabled_svcs:
                            return subprocess.CompletedProcess(cmd_list, 0, "enabled\n", "")
                        return subprocess.CompletedProcess(cmd_list, 1, "disabled\n", "")
                if "-i" in cmd_list:
                    # Simulate device pkg installing /etc/headless-phone/device first
                    if any("headless-phone-device-flame" in c for c in cmd_list):
                        (root / "etc/headless-phone/device").write_text("flame\n", encoding="utf-8")
                    if any("headless-phone-kernel-flame-" in c for c in cmd_list):
                        # Must NEVER unpack kernel modules before device package installed /etc/headless-phone/device!
                        self.assertTrue((root / "etc/headless-phone/device").is_file())
                        mod_dir = root / "usr/lib/modules" / kver
                        mod_dir.mkdir(parents=True, exist_ok=True)
                        (mod_dir / "modules.dep").write_text("ath10k_snoc.ko:\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd_list, 0, "", "")

            # Simulate interrupted prior dpkg unpack so pre-install recovery path is exercised too
            (root / "var/lib/dpkg/updates").mkdir(parents=True)
            (root / "var/lib/dpkg/updates/0000").write_text("interrupted\n", encoding="utf-8")

            rc = self.mod.provision(root_dir=root, stage_dir=stage, run_dir=run_dir, running_kver=kver, run_cmd=fake_run)
            self.assertEqual(rc, 0)

            # Verify strict ordering: pre-recovery configure -a -> device batch -> kernel batch -> configure -a -> audit
            dpkg_calls = [c for c, _ in calls if c[0] == "dpkg"]
            self.assertEqual(len(dpkg_calls), 5)
            self.assertIn("--configure", dpkg_calls[0])
            self.assertTrue(any("headless-phone-device-flame" in a for a in dpkg_calls[1]))
            self.assertFalse(any("headless-phone-kernel-flame" in a for a in dpkg_calls[1]))
            self.assertTrue(any("headless-phone-kernel-flame-" in a for a in dpkg_calls[2]))
            self.assertIn("--configure", dpkg_calls[3])
            self.assertIn("--audit", dpkg_calls[4])

            # Every dpkg invocation must pass HEADLESS_SKIP_BOOT_FLASH=1 and private TMPDIR (not /tmp)
            for cmd_l, env in calls:
                if cmd_l[0] == "dpkg":
                    self.assertEqual(env.get("HEADLESS_SKIP_BOOT_FLASH"), "1")
                    self.assertNotEqual(env.get("TMPDIR"), "/tmp")

            # Persistent enablement was verified for all requested services
            self.assertEqual(enabled_svcs, {"pd-mapper.service", "rmtfs.service", "tqftpserv.service"})

            # Staging dir removed, done stamp written, boot-1 service handoff created
            self.assertFalse(stage.exists())
            done = json.loads((root / "var/lib/headless-phone/firstboot-provision.done").read_text(encoding="utf-8"))
            self.assertEqual(done["device"], "flame")
            self.assertEqual(done["kernel_release"], kver)
            handoff = (run_dir / "firstboot-start-units").read_text(encoding="utf-8").splitlines()
            self.assertEqual(handoff, ["pd-mapper.service", "rmtfs.service", "tqftpserv.service"])

            # Second-stage activation starts those units with --no-block and deletes handoff file
            act_calls: list[list[str]] = []

            def fake_act(cmd, **_kw):
                act_calls.append([str(c) for c in cmd])
                return subprocess.CompletedProcess(cmd, 0, "", "")

            self.assertEqual(self.mod.activate_services(run_dir=run_dir, run_cmd=fake_act), 0)
            self.assertEqual(
                act_calls,
                [["systemctl", "start", "--no-block", "pd-mapper.service", "rmtfs.service", "tqftpserv.service"]],
            )
            self.assertFalse((run_dir / "firstboot-start-units").exists())

    def test_fail_closed_on_kver_distro_and_sha_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fbp-fail-") as td:
            root, stage, _run_dir = self._make_root(pathlib.Path(td), distro="debian")
            self._stage_payload(stage, device="rango", distro="debian", kver="6.18.12-headless")

            # Wrong running kernel release fails closed
            with self.assertRaises(self.mod.ProvisionError) as cm:
                self.mod.provision(root_dir=root, stage_dir=stage, running_kver="6.1.0-wrong")
            self.assertIn("does not match running kernel", str(cm.exception))
            self.assertTrue(stage.exists())

            # Wrong rootfs distro fails closed
            (root / "etc/headless-phone/distro").write_text("arch\n", encoding="utf-8")
            with self.assertRaises(self.mod.ProvisionError) as cm2:
                self.mod.provision(root_dir=root, stage_dir=stage, running_kver="6.18.12-headless")
            self.assertIn("does not match rootfs distro", str(cm2.exception))
            (root / "etc/headless-phone/distro").write_text("debian\n", encoding="utf-8")

            # Tampered package fails SHA-256 verification
            pkg = stage / "headless-phone-device-rango_0.9.0_arm64.deb"
            pkg.write_bytes(b"corrupted-bytes!")
            with self.assertRaises(self.mod.ProvisionError) as cm3:
                self.mod.provision(root_dir=root, stage_dir=stage, running_kver="6.18.12-headless")
            self.assertIn("SHA-256 mismatch", str(cm3.exception))
            self.assertTrue(stage.exists())

    def test_arch_signed_payload_verified_with_real_gpgv_and_stale_lock_recovery(self) -> None:
        gpg = shutil.which("gpg")
        gpgv = shutil.which("gpgv")
        if not gpg or not gpgv:
            self.skipTest("gpg and gpgv required")
        with tempfile.TemporaryDirectory(prefix="fbp-arch-sig-") as td:
            tmp = pathlib.Path(td)
            root, stage, run_dir = self._make_root(tmp, distro="arch")
            kver = "7.3.8-headless"
            manifest = self._stage_payload(stage, device="flame", distro="arch", kver=kver, signed=True)

            # Generate ephemeral GPG key and sign all 3 Arch packages
            gnupg = tmp / "gnupg"
            gnupg.mkdir(mode=0o700)
            batch = (
                "%no-protection\nKey-Type: RSA\nKey-Length: 2048\nKey-Usage: sign\n"
                "Name-Real: Test Arch Key\nName-Email: test@headless.invalid\nExpire-Date: 0\n%commit\n"
            )
            subprocess.run([gpg, "--batch", "--no-tty", "--homedir", str(gnupg), "--gen-key"],
                           input=batch, text=True, check=True, capture_output=True)
            pub = subprocess.check_output([gpg, "--batch", "--no-tty", "--homedir", str(gnupg), "--armor", "--export"])
            keyring = root / "usr/share/pacman/keyrings/headless-phone.gpg"
            keyring.parent.mkdir(parents=True)
            keyring.write_bytes(pub)

            # Bake release signature-enforcement policy marker into the base image
            (root / "etc/headless-phone/require-signed-firstboot-pkgs").write_text("1\n", encoding="utf-8")

            # Sign manifest.json AND all 3 Arch packages
            sign_targets = [stage / "manifest.json", *(stage / p["filename"] for p in manifest["packages"])]
            for target_path in sign_targets:
                subprocess.run(
                    [gpg, "--batch", "--no-tty", "--homedir", str(gnupg), "--detach-sign",
                     "--output", str(stage / f"{target_path.name}.sig"), str(target_path)],
                    check=True,
                    capture_output=True,
                )

            # Plant stale pacman lock from simulated prior interrupted boot
            db_lck = root / "var/lib/pacman/db.lck"
            db_lck.parent.mkdir(parents=True)
            db_lck.write_text("", encoding="utf-8")

            pac_calls: list[list[str]] = []
            gpgv_calls: list[list[str]] = []

            def run_mixed(cmd, **kw):
                cmd_list = [str(c) for c in cmd]
                if cmd_list[0] == "gpgv":
                    gpgv_calls.append(cmd_list)
                    return subprocess.run(cmd_list, **kw)
                if cmd_list[0] == "gpg":
                    return subprocess.run(cmd_list, **kw)
                pac_calls.append(cmd_list)
                # Ensure pacman is NEVER invoked with --config overriding SigLevel=Never
                self.assertNotIn("--config", cmd_list)
                if any("headless-phone-device-flame" in a for a in cmd_list):
                    (root / "etc/headless-phone/device").write_text("flame\n", encoding="utf-8")
                if any("headless-phone-kernel-flame-" in a for a in cmd_list):
                    mod_dir = root / "usr/lib/modules" / kver
                    mod_dir.mkdir(parents=True, exist_ok=True)
                    (mod_dir / "modules.dep").write_text("ath10k_snoc.ko:\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd_list, 0, "", "")

            rc = self.mod.provision(root_dir=root, stage_dir=stage, run_dir=run_dir, running_kver=kver, run_cmd=run_mixed)
            self.assertEqual(rc, 0)
            self.assertFalse(db_lck.exists())
            self.assertEqual(len(pac_calls), 2)
            # Verified manifest.json + 3 packages with --ignore-time-conflict (for 1970 PMIC RTCs)
            self.assertEqual(len(gpgv_calls), 4)
            self.assertTrue(all("--ignore-time-conflict" in c for c in gpgv_calls))
            self.assertFalse(stage.exists())

            # Unsigned downgrade attempt (signed=false) MUST fail closed when release marker is baked
            stage_down = root / "var/lib/headless-phone/firstboot-pkgs"
            stage_down.mkdir(parents=True)
            self._stage_payload(stage_down, device="flame", distro="arch", kver=kver, signed=False)
            pac_calls.clear()
            with self.assertRaises(self.mod.ProvisionError) as cm_down:
                self.mod.provision(root_dir=root, stage_dir=stage_down, run_dir=run_dir, running_kver=kver, run_cmd=run_mixed)
            self.assertIn("missing required detached signature", str(cm_down.exception))
            self.assertEqual(pac_calls, [])
            shutil.rmtree(stage_down)

            # Bad signature MUST fail closed before pacman is ever called
            stage2 = root / "var/lib/headless-phone/firstboot-pkgs"
            stage2.mkdir(parents=True)
            manifest2 = self._stage_payload(stage2, device="flame", distro="arch", kver=kver, signed=True)
            (stage2 / "manifest.json.sig").write_bytes(b"not-a-valid-gpg-sig")
            for p in manifest2["packages"]:
                (stage2 / f"{p['filename']}.sig").write_bytes(b"not-a-valid-gpg-sig")
            pac_calls.clear()
            with self.assertRaises(self.mod.ProvisionError) as cm:
                self.mod.provision(root_dir=root, stage_dir=stage2, run_dir=run_dir, running_kver=kver, run_cmd=run_mixed)
            self.assertIn("GPG signature verification failed", str(cm.exception))
            self.assertEqual(pac_calls, [])

    def test_conflict_recovery_and_service_reconciliation_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="fbp-r2-") as td:
            tmp = pathlib.Path(td)
            pkg = tmp / "fake.pkg.tar.zst"
            pkg.write_bytes(b"pkg")

            # Ownership query DB error must NOT return an overwrite candidate
            def fake_qoq_error(cmd, **kw):
                cmd_list = [str(c) for c in cmd]
                if cmd_list[:3] == ["tar", "--zstd", "-tf"]:
                    return subprocess.CompletedProcess(cmd_list, 0, "./etc/headless-phone/device\n", "")
                if "-Qoq" in cmd_list:
                    return subprocess.CompletedProcess(cmd_list, 1, "", "error: failed to initialize alpm library\n")
                return subprocess.CompletedProcess(cmd_list, 0, "", "")

            out = self.mod._extract_unowned_authenticated_conflicts(
                [str(pkg)],
                "fake: /etc/headless-phone/device exists in filesystem",
                ["pacman", "--noconfirm"],
                {},
                fake_qoq_error,
            )
            self.assertEqual(out, [])

            # enabled-runtime must NOT be accepted as persistently enabled; systemctl enable must run,
            # and an enabled profile-disabled service must be disabled and positively re-verified.
            calls: list[list[str]] = []
            state = {"rmtfs.service": "enabled-runtime", "pd-mapper.service": "enabled"}

            def fake_sys(cmd, **kw):
                cmd_list = [str(c) for c in cmd]
                calls.append(cmd_list)
                if "is-enabled" in cmd_list:
                    svc = cmd_list[-1]
                    st = state[svc]
                    return subprocess.CompletedProcess(cmd_list, 0 if st in ("enabled", "static") else 1, f"{st}\n", "")
                if "enable" in cmd_list:
                    state[cmd_list[-1]] = "enabled"
                    return subprocess.CompletedProcess(cmd_list, 0, "", "")
                if "disable" in cmd_list:
                    state[cmd_list[-1]] = "disabled"
                    return subprocess.CompletedProcess(cmd_list, 0, "", "")
                return subprocess.CompletedProcess(cmd_list, 0, "", "")

            self.mod._reconcile_service_state(
                {"enable_services": ["rmtfs.service"], "disable_services": ["pd-mapper.service"]},
                tmp,
                fake_sys,
            )
            self.assertTrue(any("enable" in c and c[-1] == "rmtfs.service" for c in calls))
            self.assertTrue(any("disable" in c and c[-1] == "pd-mapper.service" for c in calls))


if __name__ == "__main__":
    unittest.main()
