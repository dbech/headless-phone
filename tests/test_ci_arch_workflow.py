"""Exercise the CI planner and Arch artifact checks without building a kernel."""

import json
import os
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
    # Strip GITHUB_STEP_SUMMARY so simulated planner runs never append to real Actions job summaries.
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
    return subprocess.run(
        ["bash", *args, "-s"], cwd=ROOT, env=env, input=script.encode(), capture_output=True, timeout=60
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
        arch_statuses = profiles.collect_arch_statuses(ROOT)
        self.assertEqual(arch_statuses, {"flame": "verified", "raven": "verified", "xun": "experimental"})
        # Prove the actual default assignment is visible to the verifier:
        # experimental Arch profiles (xun) are refused, while Arch-verified flame and
        # raven pass the profile gate (ci.yml still keeps [] until complete GPL
        # corresponding source publication is wired for public releases).
        for device, status in arch_statuses.items():
            with self.subTest(device=device), tempfile.TemporaryDirectory() as tmp:
                ci = Path(tmp) / ".github/workflows/ci.yml"
                ci.parent.mkdir(parents=True)
                ci.write_text(CI.replace("ARCH_DEVICES_JSON='[]'", f"""ARCH_DEVICES_JSON='["{device}"]'"""),
                              encoding="utf-8")
                errors = profiles.validate_ci_default_matrices(Path(tmp), dict(statuses), arch_statuses)
                if status == "verified":
                    self.assertEqual(errors, [])
                else:
                    self.assertIn(f"unverified device '{device}'", "\n".join(errors))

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
        verified = ["raven", "pdx223", "rango", "flame"]
        for event, ref in (("push", "refs/heads/master"), ("push", "refs/tags/v1"), ("pull_request", "refs/pull/1/merge")):
            with self.subTest(event=event, ref=ref):
                out = self.plan("xun", "arch", event=event, ref=ref)
                kernel_devs = json.loads(out["devices"])
                rootfs_devs = json.loads(out["rootfs_devices"])
                self.assertTrue(set(kernel_devs).issubset(verified))
                self.assertTrue(set(rootfs_devs).issubset(verified))
                self.assertTrue(set(kernel_devs).issubset(rootfs_devs))
                self.assertEqual(out["arch_devices"], "[]")
                self.assertEqual(out["run_arch_build"], "false")
                self.assertEqual(out["run_build"], "true" if kernel_devs else "false")
                self.assertEqual(out["run_debian_build"], "true" if rootfs_devs else "false")
                self.assertEqual(out["package_sources"], "true" if ref.startswith("refs/tags/v") else "false")
                if event == "push":
                    self.assertEqual(kernel_devs, verified)
                    self.assertEqual(rootfs_devs, verified)
                    self.assertEqual(out["run_build"], "true")
                    self.assertEqual(out["run_debian_build"], "true")

    def test_manual_builds(self):
        options = WORKFLOW[True]["workflow_dispatch"]["inputs"]["device"]["options"]
        all_devices = [device for device in options if device != "all"]
        for device, distro, kernels, arch in (
            ("xun", "", ["xun"], []),
            ("xun", "debian", ["xun"], []),
            ("xun", "arch", ["xun"], ["xun"]),
            ("xun", "all", ["xun"], ["xun"]),
            ("raven", "all", ["raven"], ["raven"]),
            ("raven", "arch", ["raven"], ["raven"]),
            ("flame", "arch", ["flame"], ["flame"]),
            ("pdx223", "all", ["pdx223"], []),
            ("all", "arch", ["raven", "flame", "xun"], ["raven", "flame", "xun"]),
            ("all", "all", all_devices, ["raven", "flame", "xun"]),
        ):
            with self.subTest(device=device, distro=distro):
                out = self.plan(device, distro)
                self.assertEqual(json.loads(out["devices"]), kernels)
                self.assertEqual(json.loads(out["arch_devices"]), arch)
                self.assertEqual(out["run_build"], "true")
                self.assertEqual(out["run_debian_build"], "false" if distro == "arch" else "true")
                self.assertEqual(out["run_arch_build"], "true" if arch else "false")
        self.plan("pdx223", "arch", error="SUPPORTED_DISTROS")
        self.plan("xun", "unknown", error="unknown distro")

    def test_automatic_arch_matrix_is_checked_when_it_runs(self):
        # The static check does not follow `read`; the check of the resolved list has to refuse it.
        start = 'RUN_ARCH_BUILD="false"\n'
        self.assertEqual(PLAN.count(start), 1)
        script = PLAN.replace(start, start + "read -r ARCH_DEVICES_JSON <<< '[\"xun\"]'\n")
        self.plan("xun", "", event="push", ref="refs/tags/v1", script=script, error="unverified device 'xun'")

    def test_panel_needs_one_device_that_has_it(self):
        for device, distro, panel in (("xun", "debian", "boe"), ("xun", "all", "huaxing"), ("xun", "arch", "boe")):
            with self.subTest(device=device, distro=distro, panel=panel):
                self.assertEqual(json.loads(self.plan(device, distro, panel=panel)["devices"]), ["xun"])
        for device, distro, panel, error in (
            ("all", "debian", "boe", "needs a single device"),
            ("all", "all", "boe", "needs a single device"),
            ("all", "arch", "boe", "needs a single device"),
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
        rootfs_if = JOBS["rootfs"]["if"]
        self.assertIn("!cancelled()", rootfs_if)
        self.assertIn("needs.checks.result == 'success'", rootfs_if)
        self.assertIn("needs.checks.outputs.run_debian_build == 'true'", rootfs_if)
        self.assertIn("needs.kernel.result == 'skipped'", rootfs_if)
        self.assertIn("needs.checks.outputs.run_build == 'false'", rootfs_if)
        self.assertIn("outputs.rootfs_devices", JOBS["rootfs"]["strategy"]["matrix"]["device"])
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
        fixture = textwrap.dedent(r"""
            set -euo pipefail
            umask 022
            repo="$PWD"
            tmp="$(mktemp -d)"
            trap 'rm -rf -- "$tmp"' EXIT
            cd "$tmp"
            export DEVICE=@DEVICE@ INSTALL_DOCKER=0 GITHUB_STEP_SUMMARY="$tmp/summary"
            out=out/@DEVICE@/rootfs-arch
            mkdir -p "$out" root/{home/admin,etc/headless-phone,etc/pacman.d,usr/bin,usr/local,usr/share/pacman/keyrings,var/lib/headless-phone}
            cp -R "$repo/rootfs/overlay/usr/local/"{bin,sbin} root/usr/local/
            cp "$repo/rootfs/arch/overlay/usr/local/sbin/pacman-repo-sync" root/usr/local/sbin/
            chmod 755 root/usr/local/{bin,sbin}/*
            install -m644 /dev/null root/etc/pacman.d/headless-phone.conf
            install -m644 /dev/null root/usr/share/pacman/keyrings/headless-phone.gpg
            install -m644 /dev/null root/usr/share/pacman/keyrings/headless-phone-trusted
            ln -s /usr/local/sbin/cloud-init-lite root/usr/local/bin/cloud-init
            echo admin > root/etc/headless-phone/factory-user
            echo @DEVICE@ > root/etc/headless-phone/device
            echo arch > root/etc/headless-phone/distro
            echo '{}' > root/var/lib/headless-phone/installed-system-manifest.json
            mkdir -p root/etc/systemd/system/{multi-user,sysinit}.target.wants
            for unit in NetworkManager sshd pacman-init pacman-repo-sync mark-boot-ok mount-vendor firstboot-setup; do
              target=multi-user
              case "$unit" in mount-vendor|firstboot-setup) target=sysinit ;; esac
              ln -s "../$unit.service" "root/etc/systemd/system/$target.target.wants/$unit.service"
            done
            for tool in btop @TOOLS@; do install -m755 /dev/null "root/usr/bin/$tool"; done
            for unit in @UNITS@; do
              ln -s "/usr/lib/systemd/system/$unit" "root/etc/systemd/system/multi-user.target.wants/$unit"
            done
            mkdir -p payload/usr/local/sbin payload/etc/systemd/system
            for file in @WORKERS@; do
              install -Dm755 /dev/null "root/usr/local/lib/$file"
              install -Dm755 /dev/null "payload/usr/local/lib/$file"
            done
            @BREAK@
            img="$out/rootfs-@DEVICE@-arch.ext4"
            mkfs.ext4 -q -F -d root "$img" 16M
            for field in uid gid; do debugfs -w -R "sif /home/admin $field 1000" "$img"; done
            touch SHA256SUMS.txt payload/usr/local/sbin/os-upgrade payload/usr/local/sbin/pacman-repo-sync payload/etc/systemd/system/pacman-repo-sync.service
            echo '@MANIFEST@' > system-manifest.json
            tar --zstd -cf "$out/headless-phone-system-@DEVICE@-arch.tar.zst" system-manifest.json SHA256SUMS.txt payload
            echo sparse > "$out/userdata-@DEVICE@-arch.simg"
            echo licenses > "$out/SOURCES-AND-LICENSES-rootfs-@DEVICE@-arch.txt"
            echo packages > "$out/pacman-manifest-@DEVICE@-arch.tsv"
            echo source > "$out/rootfs-arch-local-source-@DEVICE@.tar.zst"
        """)
        check = textwrap.dedent(r"""
            cd out/ci/rootfs-arch-@DEVICE@
            sha256sum -c SHA256SUMS.txt
            test "$(zstd -dc userdata-@DEVICE@-arch.simg.zst)" = sparse
            test -s rootfs-arch-local-source-@DEVICE@.tar.zst
            test -s "$GITHUB_STEP_SUMMARY"
        """)
        workers = ["headless-tpu/headless-tpu-worker", "headless-camera/headless-camera-worker",
                   "headless-gpu/headless-gpu-worker", "headless-sensors/headless-sensors-worker",
                   "headless-gnss/shim/libheadless_gnss_stubs.so"]
        qcom = ["rmtfs", "tqftpserv", "pd-mapper"]

        def run(device, script, broken="true", worker_mode="0755"):
            files = workers if device == "raven" else []
            manifest = {"distro": "arch", "device": device, "files": [
                {"path": "/usr/local/bin/cloud-init", "type": "symlink", "target": "/usr/local/sbin/cloud-init-lite"},
                *({"path": f"/usr/local/lib/{file}", "type": "file", "mode": worker_mode} for file in files),
            ]}
            setup = fixture
            for name, value in {
                "DEVICE": device,
                "TOOLS": " ".join({"raven": ["iwpan"], "flame": qcom}.get(device, [])),
                "UNITS": " ".join(f"{name}.service" for name in qcom) if device == "flame" else "",
                "WORKERS": " ".join(files),
                "MANIFEST": json.dumps(manifest),
                "BREAK": broken,
            }.items():
                setup = setup.replace(f"@{name}@", value)
            return bash(setup + script.replace("@DEVICE@", device))

        for device in ("xun", "flame", "raven"):
            with self.subTest(device=device):
                result = run(device, "(\n" + verify + ")\n(\n" + package + ")\n" + check)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
        for device, script, broken, error in (
            ("xun", "INSTALL_DOCKER=1\n", "true", "/usr/bin/docker"),
            ("xun", "", "rm root/usr/bin/btop", "/usr/bin/btop"),
            ("raven", "", "rm root/usr/bin/iwpan", "/usr/bin/iwpan"),
            ("raven", "", f"chmod 644 root/usr/local/lib/{workers[-1]}", workers[-1]),
            ("raven", "", f"rm payload/usr/local/lib/{workers[0]}", workers[0]),
            ("flame", "", "chmod 644 root/usr/bin/pd-mapper", "/usr/bin/pd-mapper"),
            ("flame", "", "rm root/etc/systemd/system/multi-user.target.wants/pd-mapper.service", "wants/pd-mapper.service"),
        ):
            with self.subTest(device=device, script=script, broken=broken):
                result = run(device, script + verify, broken)
                self.assertNotEqual(result.returncode, 0)
                # The last check that was started is the one that failed.
                checks = [line for line in result.stderr.decode().splitlines() if line.startswith("Checking ")]
                self.assertIn(error, checks[-1])
        self.assertNotEqual(run("raven", verify, worker_mode="0644").returncode, 0)
        leftover = "printf 'gcc\\t16-1\\n' >> out/xun/rootfs-arch/pacman-manifest-xun-arch.tsv\n"
        self.assertIn("build tools were left", run("xun", leftover + verify).stderr.decode())
        self.assertEqual(run("xun", "INSTALL_BTOP=0\n" + verify, "rm root/usr/bin/btop").returncode, 0)


if __name__ == "__main__":
    unittest.main()
