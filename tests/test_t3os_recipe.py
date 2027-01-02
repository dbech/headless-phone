#!/usr/bin/env python3
"""Tests for examples/t3os/ (MIT SPDX headers, package lists, setup.sh plans, MCP uninstall, update_upstream.py)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
T3OS_DIR = REPO_ROOT / "examples" / "t3os"
SETUP_SH = T3OS_DIR / "setup.sh"
PATCH_DIR = T3OS_DIR / "patches"
VERSIONS_ENV = T3OS_DIR / "VERSIONS.env"
WORKFLOW_YML = REPO_ROOT / ".github" / "workflows" / "t3os-upstream-update.yml"


def _load_updater():
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("t3os_update_upstream", T3OS_DIR / "update_upstream.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.dont_write_bytecode = prev


def _parse_pkg_file(path: pathlib.Path) -> list[str]:
    names: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        s = raw.split("#", 1)[0].strip()
        if s:
            names.append(s)
    return names


class TestT3osFiles(unittest.TestCase):
    def test_mit_license_and_spdx_headers(self) -> None:
        self.assertIn("MIT License", (T3OS_DIR / "LICENSE").read_text(encoding="utf-8"))
        for p in (SETUP_SH, T3OS_DIR / "update_upstream.py", VERSIONS_ENV, *sorted(PATCH_DIR.glob("*.patch"))):
            self.assertIn("SPDX-License-Identifier: MIT", p.read_text(encoding="utf-8"), p)

    def test_package_lists_valid_and_no_duplicates(self) -> None:
        for fname, must_have in (
            (
                "packages-debian.txt",
                ("git", "gnupg", "rsync", "nftables", "libpam-systemd", "dbus-user-session", "tigervnc-standalone-server", "openbox", "xdotool"),
            ),
            ("packages-arch.txt", ("git", "rsync", "nftables", "tigervnc", "openbox", "xdotool", "chromium")),
        ):
            with self.subTest(file=fname):
                pkgs = _parse_pkg_file(T3OS_DIR / fname)
                self.assertEqual(len(pkgs), len(set(pkgs)), f"duplicate packages in {fname}")
                for pkg in pkgs:
                    self.assertRegex(pkg, r"^[a-z0-9][a-z0-9+._-]*$")
                for req in must_have:
                    self.assertIn(req, pkgs)
                # Must not override headless-phone's custom btop
                self.assertNotIn("btop", pkgs)

    def test_versions_env_valid(self) -> None:
        mod = _load_updater()
        vals = mod.parse_versions_env(VERSIONS_ENV)
        self.assertEqual(vals["T3OS_UPSTREAM_REPO"], "pingdotgg/t3os")
        self.assertRegex(vals["T3OS_UPSTREAM_TAG"], r"^v\d+\.\d+\.\d+$")
        self.assertRegex(vals["T3OS_UPSTREAM_COMMIT"], r"^[0-9a-f]{40}$")
        self.assertRegex(vals["T3OS_UPSTREAM_TARBALL_SHA256"], r"^[0-9a-f]{64}$")
        self.assertTrue(vals["T3OS_UPSTREAM_TARBALL_URL"].startswith("https://github.com/pingdotgg/t3os/archive/refs/tags/"))

    def test_workflow_yaml_and_shell_syntax(self) -> None:
        wf = yaml.safe_load(WORKFLOW_YML.read_text(encoding="utf-8"))
        self.assertIn("schedule", wf[True])
        self.assertIn("workflow_dispatch", wf[True])
        for job_name, job in wf["jobs"].items():
            for step in job.get("steps", []):
                if "run" in step:
                    with self.subTest(job=job_name, step=step.get("name")):
                        res = subprocess.run(["bash", "-n", "-s"], input=step["run"].encode("utf-8"), capture_output=True)
                        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", errors="replace"))


@unittest.skipUnless(os.name == "posix", "setup.sh needs a POSIX host")
class TestT3osSetup(unittest.TestCase):
    def run_setup(self, *args: str, distro: str = "debian") -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "HEADLESS_T3OS_DRY_RUN_DISTRO": distro}
        return subprocess.run(
            ["bash", str(SETUP_SH), *args], env=env, capture_output=True, text=True, timeout=30, check=False
        )

    def test_bad_arguments(self) -> None:
        for args, expected in (
            (["--unknown"], "unknown argument"),
            (["--user"], "needs a name"),
            (["--user", "root"], "cannot run as root"),
            (["--user", "Bad User"], "not a valid user name"),
            (["--space-memory", "abc"], "invalid --space-memory"),
            (["--t3-channel", "bad chan"], "invalid --t3-channel"),
            (["--vnc-password", "short"], "at least 6 characters"),
        ):
            with self.subTest(args=args):
                res = self.run_setup("--dry-run", *args)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expected, res.stderr)

    def test_dry_run_debian_plan(self) -> None:
        res = self.run_setup("--dry-run", "--user", "t3tester", "--space-memory", "4G", distro="debian")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout
        self.assertIn("apt-get", out)
        self.assertIn("signed Google Chrome APT repo", out)
        self.assertIn("signed Tailscale APT repo", out)
        self.assertIn("t3os-doctor", out)
        self.assertIn("MemoryMax=4G", out)
        self.assertIn("T3OS_INSTALL_PING=0", out)
        self.assertIn('"port_repo": "dbech/headless-phone"', out)
        self.assertIn("run `t3os update` and follow its `dbech/headless-phone`", out)
        self.assertNotIn("kernel.panic_on_oops", out)
        self.assertIn("enable --now t3os-firewall.service", out)
        self.assertIn("enable --now net-watchdog.timer", out)
        self.assertIn("enable per-user services for t3tester", out)
        self.assertIn("Dry run complete: nothing was changed.", out)

    def test_dry_run_arch_plan(self) -> None:
        res = self.run_setup("--dry-run", "--user", "t3tester", "--skip-agents", "--skip-firewall", distro="arch")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout
        self.assertIn("pacman -Syu --needed --noconfirm", out)
        self.assertIn("pacman -S --needed --noconfirm tailscale", out)
        self.assertNotIn("signed Google Chrome APT repo", out)
        self.assertNotIn("enable --now t3os-firewall.service", out)
        self.assertIn("was skipped during install", out)
        self.assertIn('"agents_enabled": false', out)
        self.assertIn('"firewall_enabled": false', out)
        self.assertNotIn("install arm64 user dev tools", out)
        self.assertIn("Arch Linux ARM", out)

    def test_dry_run_uninstall_plan(self) -> None:
        res = self.run_setup("--dry-run", "--uninstall", "--user", "t3tester", distro="debian")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout
        idx_user = out.index("stop and disable recipe user units")
        idx_fw = out.index("systemctl disable --now t3os-firewall.service")
        self.assertLess(idx_user, idx_fw, "user services must stop before removing firewall")
        self.assertIn("restore backed-up shared files and remove manifest-owned files", out)
        self.assertIn("unmask only sleep targets recorded in", out)
        self.assertIn("/etc/t3os", out)
        self.assertIn("Dry run uninstall complete: nothing was changed.", out)

    def test_unregister_desktop_mcp_removes_subtables_and_preserves_custom(self) -> None:
        setup_text = SETUP_SH.read_text(encoding="utf-8")
        u_start = setup_text.index("unregister_t3os_desktop_mcp() {")
        py_start = setup_text.index("\n", setup_text.index("<<'PY'", u_start)) + 1
        py_end = setup_text.index("\nPY\n", py_start)
        py_code = setup_text[py_start:py_end]

        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            (home / ".codex").mkdir()
            (home / ".claude.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "desktop": {"command": "/usr/bin/python3", "args": ["/usr/local/lib/t3os/desktop_mcp.py"]},
                            "other": {"command": "npx", "args": ["other"]},
                        }
                    }
                ),
                encoding="utf-8",
            )
            (home / ".codex/config.toml").write_text(
                'model = "gpt-5"\n\n'
                "[mcp_servers.desktop]\n"
                'default_tools_approval_mode = "approve"\n'
                'command = "/usr/bin/python3"\n'
                'args = ["/usr/local/lib/t3os/desktop_mcp.py"]\n\n'
                "[mcp_servers.desktop.tools.screenshot]\n"
                'approval_mode = "approve"\n\n'
                "[mcp_servers.desktop_custom]\n"
                'command = "/usr/bin/keep"\n',
                encoding="utf-8",
            )
            subprocess.run(["python3", "-c", py_code], env={**os.environ, "HOME": str(home)}, check=True)
            claude_doc = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
            self.assertNotIn("desktop", claude_doc["mcpServers"])
            self.assertIn("other", claude_doc["mcpServers"])
            codex_doc = tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))
            self.assertNotIn("desktop", codex_doc["mcp_servers"])
            self.assertEqual(codex_doc["mcp_servers"]["desktop_custom"]["command"], "/usr/bin/keep")

            # Custom unrelated desktop entry must remain untouched
            (home / ".codex/config.toml").write_text(
                '[mcp_servers.desktop]\ncommand = "/usr/bin/mine"\nargs = ["--x"]\n', encoding="utf-8"
            )
            subprocess.run(["python3", "-c", py_code], env={**os.environ, "HOME": str(home)}, check=True)
            self.assertEqual(
                tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))["mcp_servers"]["desktop"]["command"],
                "/usr/bin/mine",
            )

            # Multiline string containing a table-like line must fail closed without corrupting config.toml
            tricky = (
                'developer_instructions = """\n'
                "[mcp_servers.desktop.tools.screenshot]\n"
                'keep this line\n'
                '"""\n\n'
                "[mcp_servers.desktop]\n"
                'command = "/usr/bin/python3"\n'
                'args = ["/usr/local/lib/t3os/desktop_mcp.py"]\n'
            )
            (home / ".codex/config.toml").write_text(tricky, encoding="utf-8")
            res = subprocess.run(["python3", "-c", py_code], env={**os.environ, "HOME": str(home)}, capture_output=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual((home / ".codex/config.toml").read_text(encoding="utf-8"), tricky)


class TestT3osUpdateUpstream(unittest.TestCase):
    def test_semver_and_versions_update(self) -> None:
        mod = _load_updater()
        self.assertEqual(mod.parse_semver("v0.0.8"), (0, 0, 8))
        self.assertEqual(mod.parse_semver("1.2.3"), (1, 2, 3))
        with self.assertRaises(ValueError):
            mod.parse_semver("v1.0-rc1")
        orig = VERSIONS_ENV.read_text(encoding="utf-8")
        updated = mod.update_versions_env_text(
            orig,
            version="9.9.9",
            tag="v9.9.9",
            commit="a" * 40,
            tarball_url="https://github.com/pingdotgg/t3os/archive/refs/tags/v9.9.9.tar.gz",
            tarball_sha256="b" * 64,
        )
        self.assertIn('T3OS_UPSTREAM_VERSION="9.9.9"', updated)
        self.assertIn('T3OS_UPSTREAM_TAG="v9.9.9"', updated)
        self.assertIn(f'T3OS_UPSTREAM_COMMIT="{"a" * 40}"', updated)
        self.assertIn(f'T3OS_UPSTREAM_TARBALL_SHA256="{"b" * 64}"', updated)

    def test_safe_extract_rejects_path_traversal(self) -> None:
        mod = _load_updater()
        with tempfile.TemporaryDirectory() as tmp:
            tpath = pathlib.Path(tmp) / "bad.tar.gz"
            with tarfile.open(tpath, "w:gz") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                info.size = 4
                tf.addfile(info, io.BytesIO(b"nope"))
            ok, msg = mod.verify_patches_against_tarball(tpath, PATCH_DIR)
            self.assertFalse(ok)
            self.assertIn("unsafe tarball member path", msg)

    def test_verify_tarball_pax_commit_mismatch_fails_closed(self) -> None:
        mod = _load_updater()
        with tempfile.TemporaryDirectory() as tmp:
            tpath = pathlib.Path(tmp) / "pax.tar.gz"
            with tarfile.open(tpath, "w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": "a" * 40}) as tf:
                info = tarfile.TarInfo(name="t3os-0.0.9/README.md")
                info.size = 2
                tf.addfile(info, io.BytesIO(b"hi"))
            mod._verify_tarball_pax_commit(tpath, "a" * 40)
            with self.assertRaisesRegex(RuntimeError, "PAX commit"):
                mod._verify_tarball_pax_commit(tpath, "b" * 40)


if __name__ == "__main__":
    unittest.main()
