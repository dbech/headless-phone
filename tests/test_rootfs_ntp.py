#!/usr/bin/env python3
"""Unit and ext4/debugfs verification tests for rootfs systemd-timesyncd NTP wiring."""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

try:
    import yaml
except ImportError:  # pragma: no cover - optional on bare Windows Python
    yaml = None  # type: ignore[assignment]

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
ROOTFS_BUILD_PATH = REPO_ROOT / "rootfs" / "debian" / "build.sh"
ROOTFS_DISPATCH_PATH = REPO_ROOT / "rootfs" / "build.sh"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DEBIAN_ROOTFS_ACTION_PATH = REPO_ROOT / ".github" / "actions" / "build-rootfs-debian" / "action.yml"
ARCHITECTURE_DOC_PATH = REPO_ROOT / "docs" / "architecture.md"
README_PATH = REPO_ROOT / "README.md"
TEST_PATH = pathlib.Path(__file__).resolve()

CONFLICTING_TIME_DAEMONS = frozenset({"chrony", "ntp", "ntpsec", "openntpd", "ntpdate"})
TIMESYNCD_CI_HEADER = 'echo "--- Checking systemd-timesyncd binary, unit, config, and non-blocking enablement ---"'


def _find_linux_tool(name: str) -> str | None:
    search_path = os.environ.get("PATH", "")
    extra = "/usr/sbin:/sbin"
    full_path = f"{search_path}:{extra}" if search_path else extra
    return shutil.which(name, path=full_path)


def _extract_rootfs_packages(build_text: str) -> list[str]:
    m = re.search(r"^PACKAGES=\(\n(.*?)\n\)", build_text, re.MULTILINE | re.DOTALL)
    if not m:
        raise AssertionError("PACKAGES=(...) array not found in rootfs/build.sh")
    pkgs: list[str] = []
    for raw_line in m.group(1).splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line:
            pkgs.extend(line.split())
    return pkgs


def _extract_enable_services(build_text: str) -> list[str]:
    m = re.search(r'^ENABLE_SERVICES="([^"]+)"', build_text, re.MULTILINE)
    if not m:
        raise AssertionError('ENABLE_SERVICES="..." assignment not found in rootfs/build.sh')
    return m.group(1).split()


def _extract_ci_verify_step_run() -> str:
    raw = DEBIAN_ROOTFS_ACTION_PATH.read_text(encoding="utf-8")
    if yaml is not None:
        action = yaml.safe_load(raw)
        steps = action["runs"]["steps"]
        for step in steps:
            if step.get("name") == "Verify ext4 image with e2fsck and debugfs spot-checks":
                run_script = step.get("run")
                if not isinstance(run_script, str):
                    raise AssertionError("rootfs verify step is missing a string 'run' script")
                return run_script
        raise AssertionError("Verify ext4 step not found in .github/actions/build-rootfs-debian/action.yml")

    # Fallback when PyYAML is not installed (e.g. minimal Windows Python): slice the step block.
    marker = "- name: Verify ext4 image with e2fsck and debugfs spot-checks"
    start = raw.index(marker)
    end = raw.index("- name: Compress sparse rootfs", start)
    return textwrap.dedent(raw[start:end])


def _extract_ci_timesyncd_snippet(verify_script: str) -> str:
    start = verify_script.index(TIMESYNCD_CI_HEADER)
    end = verify_script.index('if [[ "${INSTALL_DOCKER}" == "1" ]]; then', start)
    return textwrap.dedent(verify_script[start:end]).strip() + "\n"


def _extract_customize_hooks(build_text: str) -> list[str]:
    return [
        line.strip()
        for line in build_text.splitlines()
        if line.lstrip().startswith("--customize-hook=")
    ]


def _build_synthetic_ext4(
    tmp_dir: pathlib.Path,
    *,
    mkfs_bin: str,
    bin_mode: int = 0o755,
    include_conf: bool = True,
    include_wants_symlink: bool = True,
    wants_symlink_target: str = "/usr/lib/systemd/system/systemd-timesyncd.service",
    include_alias_symlink: bool = True,
    alias_symlink_target: str = "/usr/lib/systemd/system/systemd-timesyncd.service",
    enable_wait_sync: bool = False,
) -> pathlib.Path:
    tree = tmp_dir / "tree"
    (tree / "usr" / "lib" / "systemd" / "system").mkdir(parents=True)
    (tree / "etc" / "systemd" / "system" / "sysinit.target.wants").mkdir(parents=True)

    binary = tree / "usr" / "lib" / "systemd" / "systemd-timesyncd"
    binary.write_bytes(b"\x7fELF")
    binary.chmod(bin_mode)

    unit = tree / "usr" / "lib" / "systemd" / "system" / "systemd-timesyncd.service"
    unit.write_text("[Unit]\nDescription=Network Time Synchronization\n", encoding="utf-8")
    unit.chmod(0o644)

    if include_conf:
        conf = tree / "etc" / "systemd" / "timesyncd.conf"
        conf.write_text("[Time]\n", encoding="utf-8")
        conf.chmod(0o644)

    if include_wants_symlink:
        (tree / "etc" / "systemd" / "system" / "sysinit.target.wants" / "systemd-timesyncd.service").symlink_to(
            wants_symlink_target
        )
    if include_alias_symlink:
        (tree / "etc" / "systemd" / "system" / "dbus-org.freedesktop.timesync1.service").symlink_to(
            alias_symlink_target
        )
    if enable_wait_sync:
        (tree / "etc" / "systemd" / "system" / "sysinit.target.wants" / "systemd-time-wait-sync.service").symlink_to(
            "/usr/lib/systemd/system/systemd-time-wait-sync.service"
        )

    img = tmp_dir / "rootfs.ext4"
    with img.open("wb") as fh:
        fh.truncate(16 * 1024 * 1024)
    proc = subprocess.run(
        [mkfs_bin, "-q", "-F", "-d", str(tree), str(img)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"mkfs.ext4 failed (rc={proc.returncode}): {proc.stderr}")
    return img


class TestRootfsTimesyncdWiring(unittest.TestCase):
    def test_unix_lf_line_endings(self) -> None:
        for path in (
            ROOTFS_DISPATCH_PATH,
            ROOTFS_BUILD_PATH,
            CI_WORKFLOW_PATH,
            DEBIAN_ROOTFS_ACTION_PATH,
            ARCHITECTURE_DOC_PATH,
            README_PATH,
            TEST_PATH,
        ):
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"CRLF detected in {path}")

    def test_rootfs_build_includes_and_enables_nonblocking_timesyncd(self) -> None:
        build_txt = ROOTFS_BUILD_PATH.read_text(encoding="utf-8")

        packages = _extract_rootfs_packages(build_txt)
        self.assertIn("systemd-timesyncd", packages)
        self.assertEqual(
            set(packages) & CONFLICTING_TIME_DAEMONS,
            set(),
            "conflicting time-daemon packages must not be installed alongside systemd-timesyncd",
        )

        services = _extract_enable_services(build_txt)
        self.assertIn("systemd-timesyncd.service", services)
        self.assertNotIn(
            "systemd-time-wait-sync.service",
            services,
            "systemd-time-wait-sync.service blocks offline boot and must stay disabled",
        )

        # Build-time mmdebstrap customize-hook fail-fast checks (not merely comments).
        hooks_text = "\n".join(_extract_customize_hooks(build_txt))
        self.assertIn("/usr/lib/systemd/systemd-timesyncd", hooks_text)
        self.assertIn("/usr/lib/systemd/system/systemd-timesyncd.service", hooks_text)
        self.assertIn("/etc/systemd/timesyncd.conf", hooks_text)
        self.assertIn("/etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service", hooks_text)
        self.assertIn("/etc/systemd/system/dbus-org.freedesktop.timesync1.service", hooks_text)
        self.assertIn("/etc/systemd/system/sysinit.target.wants/systemd-time-wait-sync.service", hooks_text)

    def test_ci_workflow_verifies_timesyncd_in_rootfs_debugfs_step(self) -> None:
        verify_run = _extract_ci_verify_step_run()
        snippet = _extract_ci_timesyncd_snippet(verify_run)

        self.assertIn("stat /usr/lib/systemd/systemd-timesyncd", snippet)
        self.assertIn("/usr/lib/systemd/system/systemd-timesyncd.service", snippet)
        self.assertIn("/etc/systemd/timesyncd.conf", snippet)
        self.assertIn("/etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service", snippet)
        self.assertIn("/etc/systemd/system/dbus-org.freedesktop.timesync1.service", snippet)
        self.assertIn("stat /etc/systemd/system/sysinit.target.wants/systemd-time-wait-sync.service", snippet)
        self.assertIn("File not found", snippet)

    @unittest.skipUnless(os.name == "posix", "POSIX-only ext4/debugfs verification test")
    def test_ci_debugfs_snippet_against_synthetic_ext4_images(self) -> None:
        mkfs_bin = _find_linux_tool("mkfs.ext4")
        debugfs_bin = _find_linux_tool("debugfs")
        bash_bin = shutil.which("bash")
        if not (mkfs_bin and debugfs_bin and bash_bin):
            self.skipTest("mkfs.ext4, debugfs, and bash are required for ext4 debugfs verification")

        verify_run = _extract_ci_verify_step_run()
        snippet = _extract_ci_timesyncd_snippet(verify_run)
        env = dict(os.environ)
        env["PATH"] = f"{os.path.dirname(debugfs_bin)}:{env.get('PATH', '')}"

        def run_snippet(img: pathlib.Path) -> subprocess.CompletedProcess[str]:
            script = f'set -euo pipefail\nRAW_IMG="$1"\n{snippet}'
            return subprocess.run(
                [bash_bin, "-c", script, "_", str(img)],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Valid rootfs layout passes cleanly.
            good_dir = root / "good"
            good_dir.mkdir()
            good_img = _build_synthetic_ext4(good_dir, mkfs_bin=mkfs_bin)
            good_res = run_snippet(good_img)
            self.assertEqual(good_res.returncode, 0, f"stdout={good_res.stdout}\nstderr={good_res.stderr}")

            # 2. Enabling blocking systemd-time-wait-sync.service fails the check.
            wait_dir = root / "wait_sync"
            wait_dir.mkdir()
            wait_img = _build_synthetic_ext4(wait_dir, mkfs_bin=mkfs_bin, enable_wait_sync=True)
            wait_res = run_snippet(wait_img)
            self.assertNotEqual(wait_res.returncode, 0, "CI check must fail when systemd-time-wait-sync.service is enabled")
            self.assertIn("systemd-time-wait-sync.service", wait_res.stderr)

            # 3. Missing sysinit.target.wants/systemd-timesyncd.service symlink fails the check.
            missing_dir = root / "missing_link"
            missing_dir.mkdir()
            missing_img = _build_synthetic_ext4(missing_dir, mkfs_bin=mkfs_bin, include_wants_symlink=False)
            missing_res = run_snippet(missing_img)
            self.assertNotEqual(missing_res.returncode, 0, "CI check must fail when timesyncd symlink is missing")

            # 4. Wrong symlink target fails the check.
            bad_target_dir = root / "bad_target"
            bad_target_dir.mkdir()
            bad_target_img = _build_synthetic_ext4(
                bad_target_dir,
                mkfs_bin=mkfs_bin,
                wants_symlink_target="/dev/null",
            )
            bad_target_res = run_snippet(bad_target_img)
            self.assertNotEqual(bad_target_res.returncode, 0, "CI check must fail when timesyncd is masked to /dev/null")

            # 5. Non-executable systemd-timesyncd binary fails mode check.
            bad_mode_dir = root / "bad_mode"
            bad_mode_dir.mkdir()
            bad_mode_img = _build_synthetic_ext4(bad_mode_dir, mkfs_bin=mkfs_bin, bin_mode=0o644)
            bad_mode_res = run_snippet(bad_mode_img)
            self.assertNotEqual(bad_mode_res.returncode, 0, "CI check must fail when systemd-timesyncd is not 0755")

            # 6. Missing or mismatched D-Bus alias symlink fails the check.
            missing_alias_dir = root / "missing_alias"
            missing_alias_dir.mkdir()
            missing_alias_img = _build_synthetic_ext4(
                missing_alias_dir,
                mkfs_bin=mkfs_bin,
                include_alias_symlink=False,
            )
            self.assertNotEqual(
                run_snippet(missing_alias_img).returncode,
                0,
                "CI check must fail when dbus-org.freedesktop.timesync1.service alias is missing",
            )

            bad_alias_dir = root / "bad_alias"
            bad_alias_dir.mkdir()
            bad_alias_img = _build_synthetic_ext4(
                bad_alias_dir,
                mkfs_bin=mkfs_bin,
                alias_symlink_target="/dev/null",
            )
            self.assertNotEqual(
                run_snippet(bad_alias_img).returncode,
                0,
                "CI check must fail when dbus-org.freedesktop.timesync1.service points to wrong target",
            )

            # 7. Missing /etc/systemd/timesyncd.conf fails the check.
            missing_conf_dir = root / "missing_conf"
            missing_conf_dir.mkdir()
            missing_conf_img = _build_synthetic_ext4(missing_conf_dir, mkfs_bin=mkfs_bin, include_conf=False)
            self.assertNotEqual(
                run_snippet(missing_conf_img).returncode,
                0,
                "CI check must fail when /etc/systemd/timesyncd.conf is missing",
            )

            # 8. Corrupt / non-ext4 image fails debugfs open rather than slipping through.
            corrupt_img = root / "not-ext4.img"
            corrupt_img.write_bytes(b"\x00" * 4096)
            self.assertNotEqual(
                run_snippet(corrupt_img).returncode,
                0,
                "CI check must fail on corrupt/unreadable ext4 image",
            )


if __name__ == "__main__":
    unittest.main()
