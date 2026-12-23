"""Exercise the CI planner and Arch artifact checks without building a kernel."""

import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import textwrap
import unittest

import yaml

from tools import verify_device_profiles as profiles


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
CI = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
WORKFLOW = yaml.safe_load(CI)
JOBS = WORKFLOW["jobs"]
PLAN = next(step["run"] for step in JOBS["checks"]["steps"] if step.get("id") == "plan")


def bash(script, *args):
    # Feed LF bytes through stdin so the same tests also work with Windows' WSL launcher.
    return subprocess.run(
        ["bash", *args, "-s"], cwd=ROOT, input=script.encode(), capture_output=True, timeout=60
    )


class ArchWorkflowTests(unittest.TestCase):
    def test_workflow_syntax_and_inputs(self):
        for path in WORKFLOWS.glob("*.yml"):
            with self.subTest(path=path):
                self.assertIn("jobs", yaml.safe_load(path.read_text(encoding="utf-8")))
        # PyYAML treats the unquoted key "on" as True.
        inputs = WORKFLOW[True]["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["distro"]["type"], "choice")
        self.assertEqual(inputs["distro"]["options"], ["debian", "arch", "all"])
        self.assertEqual(inputs["distro"]["default"], "debian")
        self.assertEqual(inputs["panel"]["type"], "string")
        self.assertEqual(inputs["panel"]["default"], "")
        self.assertEqual(JOBS["kernel"]["env"]["INPUT_PANEL"], "${{ inputs.panel }}")
        scripts = [step["run"] for job in JOBS.values() for step in job["steps"] if "run" in step]
        self.assertIn('PANEL="${INPUT_PANEL:-}"', "\n".join(scripts))
        result = bash("\n".join(scripts), "-n")
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_matrix_verification_gate(self):
        errors, statuses = profiles.validate_repo_devices(ROOT)
        self.assertEqual(errors, [])
        # Prove the actual default assignment is visible to the verifier.
        with tempfile.TemporaryDirectory() as tmp:
            ci = Path(tmp) / ".github/workflows/ci.yml"
            ci.parent.mkdir(parents=True)
            ci.write_text(CI.replace("ARCH_DEVICES_JSON='[]'", """ARCH_DEVICES_JSON='["xun"]'"""),
                          encoding="utf-8")
            errors = profiles.validate_ci_default_matrices(Path(tmp), dict(statuses), {"xun": "experimental"})
            self.assertIn("unverified device 'xun'", "\n".join(errors))

    def plan(self, device, distro, *, event="workflow_dispatch", ref="refs/heads/master", panel="", error=None,
             script=PLAN):
        env = dict(INPUT_PANEL=panel, INPUT_DEVICE=device, INPUT_DISTRO=distro, INPUT_BUILD_MODE="custom",
                   GITHUB_EVENT_NAME=event, GITHUB_REF=ref, GITHUB_EVENT_BEFORE="")
        setup = "".join(f"{key}={shlex.quote(value)}\n" for key, value in env.items())
        setup += 'set -e\nGITHUB_OUTPUT="$(mktemp)"\ntrap \'rm -f "$GITHUB_OUTPUT"\' EXIT\n'
        result = bash(setup + "(\n" + script + ') >/dev/null\ncat "$GITHUB_OUTPUT"\n')
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr.decode())
            return
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return dict(line.split("=", 1) for line in result.stdout.decode().splitlines())

    def test_automatic_builds_stay_debian_only(self):
        for event, ref in (("push", "refs/heads/master"), ("push", "refs/tags/v1"), ("pull_request", "refs/pull/1/merge")):
            with self.subTest(event=event, ref=ref):
                out = self.plan("xun", "arch", event=event, ref=ref)
                self.assertEqual(json.loads(out["devices"]), ["raven", "pdx223", "rango", "flame"])
                self.assertEqual(out["arch_devices"], "[]")
                self.assertEqual(out["run_arch_build"], "false")
                self.assertEqual(out["run_debian_build"], out["run_build"])
                if event == "push":
                    self.assertEqual(out["run_build"], "true")

    def test_manual_builds(self):
        options = WORKFLOW[True]["workflow_dispatch"]["inputs"]["device"]["options"]
        all_devices = [device for device in options if device != "all"]
        for device, distro, kernels, arch in (
            ("xun", "", ["xun"], []),
            ("xun", "debian", ["xun"], []),
            ("xun", "arch", ["xun"], ["xun"]),
            ("xun", "all", ["xun"], ["xun"]),
            ("raven", "all", ["raven"], []),
            ("all", "arch", ["xun"], ["xun"]),
            ("all", "all", all_devices, ["xun"]),
        ):
            with self.subTest(device=device, distro=distro):
                out = self.plan(device, distro)
                self.assertEqual(json.loads(out["devices"]), kernels)
                self.assertEqual(json.loads(out["arch_devices"]), arch)
                self.assertEqual(out["run_build"], "true")
                self.assertEqual(out["run_debian_build"], "false" if distro == "arch" else "true")
                self.assertEqual(out["run_arch_build"], "true" if arch else "false")
        self.plan("raven", "arch", error="SUPPORTED_DISTROS")
        self.plan("xun", "unknown", error="unknown distro")

    def test_automatic_arch_matrix_is_checked_when_it_runs(self):
        # The static check does not follow `read`; the check of the resolved list has to refuse it.
        start = 'RUN_ARCH_BUILD="false"\n'
        self.assertEqual(PLAN.count(start), 1)
        script = PLAN.replace(start, start + "read -r ARCH_DEVICES_JSON <<< '[\"xun\"]'\n")
        self.plan("xun", "", event="push", ref="refs/tags/v1", script=script, error="unverified device 'xun'")

    def test_panel_needs_one_device_that_has_it(self):
        for device, distro, panel in (("xun", "debian", "boe"), ("xun", "all", "huaxing"), ("all", "arch", "boe")):
            with self.subTest(device=device, distro=distro, panel=panel):
                self.assertEqual(json.loads(self.plan(device, distro, panel=panel)["devices"]), ["xun"])
        for device, distro, panel, error in (
            ("all", "debian", "boe", "needs a single device"),
            ("all", "all", "boe", "needs a single device"),
            ("raven", "debian", "boe", "raven has no panel 'boe'"),
            ("xun", "debian", "BOE", "xun has no panel 'BOE'"),
            ("xun", "arch", "*", "xun has no panel '*'"),
            ("xun", "debian", "boe=qcom/sm6225-xiaomi-xun-boe.dtb", "xun has no panel"),
        ):
            with self.subTest(device=device, distro=distro, panel=panel):
                self.plan(device, distro, panel=panel, error=error)
        plan_step = next(step for step in JOBS["checks"]["steps"] if step.get("id") == "plan")
        self.assertEqual(plan_step["env"]["INPUT_PANEL"], "${{ inputs.panel }}")

    def test_rootfs_jobs_and_release(self):
        arch = JOBS["rootfs-arch"]
        self.assertEqual(arch["runs-on"], "ubuntu-24.04-arm")
        self.assertEqual(arch["needs"], ["checks", "kernel"])
        self.assertEqual(arch["if"], "needs.checks.outputs.run_arch_build == 'true'")
        self.assertIn("outputs.arch_devices", arch["strategy"]["matrix"]["device"])
        self.assertEqual(JOBS["rootfs"]["if"], "needs.checks.outputs.run_debian_build == 'true'")
        self.assertEqual(JOBS["kernel"]["if"], "needs.checks.outputs.run_build == 'true'")
        self.assertEqual(arch["steps"][-1]["with"]["name"], "rootfs-arch-${{ matrix.device }}")
        self.assertNotIn("rootfs-arch", JOBS["release"]["needs"])
        self.assertIn("github.event_name == 'push'", JOBS["release"]["if"])
        self.assertIn("refs/tags/v", JOBS["release"]["if"])

    def test_arch_image_checks_and_packaging(self):
        scripts = {s["name"]: s["run"] for s in JOBS["rootfs-arch"]["steps"] if "run" in s}
        verify = scripts["Verify Arch system bundle and ext4 image"]
        package = scripts["Compress sparse Arch rootfs and stage build artifacts"]
        # Use the real overlay and a small unmounted ext4 fixture, without sudo.
        setup = textwrap.dedent(r"""
            set -euo pipefail
            repo="$PWD"
            tmp="$(mktemp -d)"
            trap 'rm -rf -- "$tmp"' EXIT
            cd "$tmp"
            export DEVICE=xun INSTALL_DOCKER=0 GITHUB_STEP_SUMMARY="$tmp/summary"
            out=out/xun/rootfs-arch
            mkdir -p "$out" root/{home/admin,etc/headless-phone,usr/local,var/lib/headless-phone}
            cp -R "$repo/rootfs/overlay/usr/local/"{bin,sbin} root/usr/local/
            chmod 755 root/usr/local/{bin,sbin}/*
            ln -s /usr/local/sbin/cloud-init-lite root/usr/local/bin/cloud-init
            echo admin > root/etc/headless-phone/factory-user
            echo xun > root/etc/headless-phone/device
            echo arch > root/etc/headless-phone/distro
            echo '{}' > root/var/lib/headless-phone/installed-system-manifest.json
            mkdir -p root/etc/systemd/system/{multi-user,sysinit}.target.wants
            for unit in NetworkManager sshd pacman-init mark-boot-ok mount-vendor firstboot-setup; do
              target=multi-user
              case "$unit" in mount-vendor|firstboot-setup) target=sysinit ;; esac
              ln -s "../$unit.service" "root/etc/systemd/system/$target.target.wants/$unit.service"
            done
            img="$out/rootfs-xun-arch.ext4"
            mkfs.ext4 -q -F -d root "$img" 16M
            for field in uid gid; do debugfs -w -R "sif /home/admin $field 1000" "$img"; done
            mkdir -p payload/usr/local/sbin
            touch SHA256SUMS.txt payload/usr/local/sbin/os-upgrade
            echo '{"distro":"arch","device":"xun"}' > system-manifest.json
            tar --zstd -cf "$out/headless-phone-system-xun-arch.tar.zst" system-manifest.json SHA256SUMS.txt payload
            echo sparse > "$out/userdata-xun-arch.simg"
            echo licenses > "$out/SOURCES-AND-LICENSES-rootfs-xun-arch.txt"
            echo packages > "$out/pacman-manifest-xun-arch.tsv"
            echo source > "$out/rootfs-arch-local-source-xun.tar.zst"
        """)
        check = textwrap.dedent(r"""
            cd out/ci/rootfs-arch-xun
            sha256sum -c SHA256SUMS.txt
            test "$(zstd -dc userdata-xun-arch.simg.zst)" = sparse
            test -s rootfs-arch-local-source-xun.tar.zst
            test -s "$GITHUB_STEP_SUMMARY"
        """)
        result = bash(setup + "(\n" + verify + ")\n(\n" + package + ")\n" + check)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        result = bash(setup + "INSTALL_DOCKER=1\n" + verify)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("/usr/bin/docker", result.stderr.decode())


if __name__ == "__main__":
    unittest.main()
