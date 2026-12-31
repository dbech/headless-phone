"""Exercise the CI planner and Arch artifact checks without building a kernel."""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import textwrap
import unittest

import yaml

from tools import verify_device_profiles as profiles


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
ACTIONS = ROOT / ".github/actions"
CI = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
WORKFLOW = yaml.safe_load(CI)
JOBS = WORKFLOW["jobs"]
DEBIAN_ROOTFS_ACTION = yaml.safe_load((ACTIONS / "build-rootfs-debian/action.yml").read_text(encoding="utf-8"))
ARCH_ROOTFS_ACTION = yaml.safe_load((ACTIONS / "build-rootfs-arch/action.yml").read_text(encoding="utf-8"))
DISPATCH_ROOTFS_ACTION = yaml.safe_load((ACTIONS / "build-rootfs/action.yml").read_text(encoding="utf-8"))
DEVICE_PKGS_ACTION = yaml.safe_load((ACTIONS / "build-device-pkgs/action.yml").read_text(encoding="utf-8"))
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
        sha_pin_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*@[0-9a-f]{40}$")
        all_yaml_files = [*sorted(WORKFLOWS.glob("*.yml")), *sorted(ACTIONS.glob("*/action.yml"))]
        for path in all_yaml_files:
            with self.subTest(path=path):
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertTrue("jobs" in doc or "runs" in doc, f"unexpected YAML structure in {path}")
                step_lists = (
                    [job.get("steps", []) for job in doc["jobs"].values()]
                    if "jobs" in doc
                    else [doc["runs"].get("steps", [])]
                )
                for steps in step_lists:
                    for step in steps:
                        uses = step.get("uses")
                        if uses and not uses.startswith("./"):
                            self.assertRegex(uses, sha_pin_re, f"unpinned external action in {path}: {uses}")
        # PyYAML treats the unquoted key "on" as True.
        from tools import distros as distro_registry
        inputs = WORKFLOW[True]["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["distro"]["type"], "choice")
        self.assertEqual(inputs["distro"]["options"], [*distro_registry.DISTRO_ORDER, "all"])
        self.assertEqual(inputs["distro"]["default"], distro_registry.DEFAULT_DISTRO)
        self.assertEqual(inputs["panel"]["type"], "string")
        self.assertEqual(inputs["panel"]["default"], "")
        self.assertEqual(JOBS["kernel"]["env"]["INPUT_PANEL"], "${{ inputs.panel }}")
        scripts = [step["run"] for job in JOBS.values() for step in job["steps"] if "run" in step]
        for action_yml in sorted(ACTIONS.glob("*/action.yml")):
            action = yaml.safe_load(action_yml.read_text(encoding="utf-8"))
            scripts.extend(step["run"] for step in action["runs"]["steps"] if "run" in step)
        self.assertIn('PANEL="${INPUT_PANEL:-}"', "\n".join(scripts))
        result = bash("\n".join(scripts), "-n")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        for sh_path in sorted(ACTIONS.glob("*/*.sh")):
            with self.subTest(sh=sh_path):
                chk = subprocess.run(["bash", "-n", str(sh_path)], capture_output=True)
                self.assertEqual(chk.returncode, 0, chk.stderr.decode())

    def test_matrix_verification_gate(self):
        errors, statuses = profiles.validate_repo_devices(ROOT)
        self.assertEqual(errors, [])
        arch_statuses = profiles.collect_arch_statuses(ROOT)
        self.assertEqual(arch_statuses, {"flame": "verified", "raven": "verified", "xun": "experimental"})
        # Prove the actual default assignment is visible to the verifier:
        # experimental Arch profiles (xun) are refused, while Arch-verified flame and
        # raven pass the profile gate.
        for device, status in arch_statuses.items():
            with self.subTest(device=device), tempfile.TemporaryDirectory() as tmp:
                ci = Path(tmp) / ".github/workflows/ci.yml"
                ci.parent.mkdir(parents=True)
                ci.write_text(
                    CI.replace("""ARCH_DEVICES_JSON='["raven","flame"]'""", f"""ARCH_DEVICES_JSON='["{device}"]'"""),
                    encoding="utf-8",
                )
                errors = profiles.validate_ci_default_matrices(Path(tmp), dict(statuses), arch_statuses)
                if status == "verified":
                    self.assertEqual(errors, [])
                else:
                    self.assertIn(f"unverified device '{device}'", "\n".join(errors))

    def plan(self, device, distro, *, event="workflow_dispatch", ref="refs/heads/master", panel="",
             package_sources="true", error=None, script=PLAN):
        env = dict(INPUT_PANEL=panel, INPUT_DEVICE=device, INPUT_DISTRO=distro, INPUT_BUILD_MODE="custom",
                   INPUT_PACKAGE_SOURCES=package_sources,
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

    def test_automatic_builds_include_verified_arch(self):
        verified = ["raven", "oriole", "pdx223", "rango", "flame"]
        arch_verified = ["raven", "flame"]
        for event, ref in (("push", "refs/heads/master"), ("push", "refs/tags/v1"), ("pull_request", "refs/pull/1/merge")):
            with self.subTest(event=event, ref=ref):
                out = self.plan("xun", "arch", event=event, ref=ref)
                kernel_devs = json.loads(out["devices"])
                rootfs_devs = json.loads(out["rootfs_devices"])
                arch_devs = json.loads(out["arch_devices"])
                self.assertTrue(set(kernel_devs).issubset(verified))
                self.assertTrue(set(rootfs_devs).issubset(verified))
                self.assertTrue(set(arch_devs).issubset(arch_verified))
                self.assertTrue(set(kernel_devs).issubset(rootfs_devs))
                self.assertEqual(out["run_build"], "true" if kernel_devs else "false")
                self.assertEqual(out["run_debian_build"], "true" if rootfs_devs else "false")
                self.assertEqual(out["run_arch_build"], "true" if arch_devs else "false")
                self.assertEqual(out["package_sources"], "true" if ref.startswith("refs/tags/v") else "false")
                if event == "push":
                    self.assertEqual(kernel_devs, verified)
                    self.assertEqual(rootfs_devs, verified)
                    self.assertEqual(arch_devs, arch_verified)
                    self.assertEqual(out["run_build"], "true")
                    self.assertEqual(out["run_debian_build"], "true")
                    self.assertEqual(out["run_arch_build"], "true")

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
        # BUG006: workflow_dispatch verification-only Arch builds (package_sources=false) route to rootfs-arch-verify.
        for distro in ("arch", "all"):
            with self.subTest(verify_only_distro=distro):
                out = self.plan("raven", distro, package_sources="false")
                self.assertEqual(out["run_arch_build"], "true")
                self.assertEqual(out["package_sources"], "false")
                self.assertEqual(json.loads(out["arch_devices"]), ["raven"])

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
        base_deb = JOBS["base-rootfs-debian"]
        base_arch = JOBS["base-rootfs-arch"]
        dpkgs = JOBS["device-pkgs"]
        dpkgs_verify = JOBS["device-pkgs-verify"]
        sign_job = JOBS["sign-release-device-pkgs"]

        # Base rootfs jobs run once per distro immediately in parallel with kernel (no matrix!).
        self.assertEqual(base_deb["runs-on"], "ubuntu-24.04-arm")
        self.assertEqual(base_deb["needs"], ["checks"])
        self.assertNotIn("strategy", base_deb)
        self.assertIn("needs.checks.outputs.run_debian_build == 'true'", base_deb["if"])
        self.assertEqual(base_deb["steps"][-1]["if"], "needs.checks.outputs.package_sources == 'true'")
        self.assertEqual(base_deb["steps"][-1]["with"]["name"], "base-rootfs-debian")

        self.assertEqual(base_arch["runs-on"], "ubuntu-24.04-arm")
        self.assertEqual(base_arch["needs"], ["checks"])
        self.assertNotIn("strategy", base_arch)
        self.assertIn("needs.checks.outputs.run_arch_build == 'true'", base_arch["if"])
        self.assertEqual(base_arch["steps"][-1]["if"], "needs.checks.outputs.package_sources == 'true'")
        self.assertEqual(base_arch["steps"][-1]["with"]["name"], "base-rootfs-arch")

        # Per-device package bundles (release/manual vs verification-only)
        self.assertEqual(dpkgs["runs-on"], "ubuntu-24.04-arm")
        self.assertEqual(dpkgs["needs"], ["checks", "kernel"])
        self.assertIn("needs.checks.outputs.package_sources == 'true'", dpkgs["if"])
        self.assertIn("outputs.device_pkgs_devices", dpkgs["strategy"]["matrix"]["device"])
        self.assertEqual(dpkgs["steps"][-1]["with"]["name"], "device-pkgs-${{ matrix.device }}")

        self.assertEqual(dpkgs_verify["runs-on"], "ubuntu-24.04-arm")
        self.assertEqual(dpkgs_verify["needs"], ["checks"])
        self.assertIn("needs.checks.outputs.package_sources != 'true'", dpkgs_verify["if"])
        self.assertIn("outputs.device_pkgs_devices", dpkgs_verify["strategy"]["matrix"]["device"])

        # Arch GPG signing job runs in r2-publish with read-only contents before release
        self.assertEqual(sign_job["environment"], "r2-publish")
        self.assertEqual(sign_job["permissions"], {"contents": "read"})
        self.assertEqual(sign_job["needs"], ["checks", "device-pkgs"])
        self.assertIn("refs/tags/v", sign_job["if"])
        self.assertIn("needs.checks.outputs.run_arch_build == 'true'", sign_job["if"])

        self.assertEqual(JOBS["kernel"]["if"], "needs.checks.outputs.run_build == 'true'")
        for dep in ("base-rootfs-debian", "base-rootfs-arch", "device-pkgs", "sign-release-device-pkgs", "verify-device-install"):
            self.assertIn(dep, JOBS["release"]["needs"])
        self.assertIn("github.event_name == 'push'", JOBS["release"]["if"])
        self.assertIn("refs/tags/v", JOBS["release"]["if"])
        self.assertEqual(JOBS["publish-release-pacman-r2"]["needs"], ["checks", "release", "publish-release-apt-r2"])
        self.assertIn("needs.checks.outputs.run_arch_build == 'true'", JOBS["publish-release-pacman-r2"]["if"])
        # Verify dispatcher composite action wires every registered distro's ci_action from rootfs/distros.json.
        from tools import distros as distro_registry
        expected_uses = {f"./{distro_registry.get_distro(d).ci_action}" for d in distro_registry.DISTRO_ORDER}
        dispatch_uses = {s.get("uses") for s in DISPATCH_ROOTFS_ACTION["runs"]["steps"] if s.get("uses")}
        self.assertEqual(dispatch_uses, expected_uses)
        apt_repo_jobs = yaml.safe_load((ROOT / ".github/workflows/apt-repo.yml").read_text(encoding="utf-8"))["jobs"]
        for job_obj in (
            JOBS["publish-release-apt-r2"],
            JOBS["publish-release-pacman-r2"],
            apt_repo_jobs["sign-and-publish-r2"],
        ):
            self.assertEqual(job_obj["concurrency"], {"group": "r2-package-repos", "queue": "max"})
        arch_action_steps = ARCH_ROOTFS_ACTION["runs"]["steps"]
        arch_build_step = next(
            s["run"] for s in arch_action_steps if "Build generic Arch Linux ARM base rootfs" in s.get("name", "")
        )
        self.assertIn("SKIP_SOURCE_COLLECTION=1", arch_build_step)
        self.assertIn("python3 rootfs/arch/collect_arch_sources.py", arch_build_step)
        self.assertIn("--target base", arch_build_step)
        arch_deps_step = next(s["run"] for s in arch_action_steps if "Install native ARM64 Arch" in s.get("name", ""))
        self.assertIn("--require-hashes", arch_deps_step)
        self.assertIn("PACKAGE_SOURCES", arch_deps_step)

        # Exercise the decoupled release staging script against realistic base-rootfs + device-pkgs artifacts!
        release_scripts = {s["name"]: s["run"] for s in JOBS["release"]["steps"] if "run" in s}
        stage_script = release_scripts["Verify artifact checksums and stage release assets"]
        fixture = textwrap.dedent(r"""
            set -euo pipefail
            repo="$PWD"
            export GITHUB_WORKSPACE="$repo"
            tmp="$(mktemp -d)"
            trap 'rm -rf -- "$tmp"' EXIT
            cd "$tmp"
            mkdir -p release-artifacts/{boot-bundle-flame,base-rootfs-debian,base-rootfs-arch,device-pkgs-flame,signed-device-pkgs-arch}
            echo boot > release-artifacts/boot-bundle-flame/headless-phone-boot-flame.tar.zst
            echo ksrc > release-artifacts/boot-bundle-flame/kernel-source-flame.tar.zst
            echo bbsrc > release-artifacts/boot-bundle-flame/busybox-source-flame.tar.zst
            echo e2src > release-artifacts/boot-bundle-flame/e2fsprogs-source-flame.tar.zst
            echo blic > release-artifacts/boot-bundle-flame/SOURCES-AND-LICENSES-boot-flame.txt
            (cd release-artifacts/boot-bundle-flame && LC_ALL=C sha256sum * > SHA256SUMS.txt)

            echo deb > release-artifacts/base-rootfs-debian/base-rootfs-debian.simg.zst
            mkdir -p release-artifacts/base-rootfs-debian/debs
            echo debpkg > release-artifacts/base-rootfs-debian/debs/headless-phone-system_0.9.0_all.deb
            (cd release-artifacts/base-rootfs-debian/debs && LC_ALL=C sha256sum *.deb > SHA256SUMS.txt)
            echo dsrc > release-artifacts/base-rootfs-debian/rootfs-debian-source.tar
            echo dlic > release-artifacts/base-rootfs-debian/SOURCES-AND-LICENSES-rootfs-debian.txt
            echo btop > release-artifacts/base-rootfs-debian/btop-deb.sha256
            (cd release-artifacts/base-rootfs-debian && find . -maxdepth 1 -type f ! -name SHA256SUMS.txt -printf '%f\n' | LC_ALL=C sort | xargs sha256sum > SHA256SUMS.txt)

            echo arch > release-artifacts/base-rootfs-arch/base-rootfs-arch.simg.zst
            mkdir -p release-artifacts/base-rootfs-arch/pkgs
            echo syspkg > release-artifacts/base-rootfs-arch/pkgs/headless-phone-system-0.9.0-1-any.pkg.tar.zst
            (cd release-artifacts/base-rootfs-arch/pkgs && LC_ALL=C sha256sum *.pkg.tar.zst > SHA256SUMS.txt)
            echo '{"schema_version":1}' > MANIFEST.json
            tar -cf release-artifacts/base-rootfs-arch/rootfs-arch-source.tar MANIFEST.json
            rm -f MANIFEST.json
            asrc_sha="$(sha256sum release-artifacts/base-rootfs-arch/rootfs-arch-source.tar | awk '{print $1}')"
            printf 'Arch notice\n  %s  rootfs-arch-source.tar\n' "$asrc_sha" \
              > release-artifacts/base-rootfs-arch/SOURCES-AND-LICENSES-rootfs-arch.txt
            echo pacman > release-artifacts/base-rootfs-arch/pacman-manifest-arch.tsv

            echo deb_dpkgs > release-artifacts/device-pkgs-flame/headless-phone-device-pkgs-flame-debian.tar
            (cd release-artifacts/device-pkgs-flame && LC_ALL=C sha256sum headless-phone-device-pkgs-*.tar > SHA256SUMS.txt)

            # Pack signed Arch bundle identically to sign-release-device-pkgs (`tar -C stage .` -> `./manifest.json`)
            mkdir -p signed_stage
            echo pkgbytes > signed_stage/headless-phone-device-flame-0.9.0-1-aarch64.pkg.tar.zst
            echo sigbytes > signed_stage/headless-phone-device-flame-0.9.0-1-aarch64.pkg.tar.zst.sig
            pkg_sha="$(sha256sum signed_stage/headless-phone-device-flame-0.9.0-1-aarch64.pkg.tar.zst | awk '{print $1}')"
            pkg_sz="$(stat -c%s signed_stage/headless-phone-device-flame-0.9.0-1-aarch64.pkg.tar.zst)"
            printf '{"schema_version":1,"device":"flame","distro":"arch","signed":true,"packages":[{"filename":"headless-phone-device-flame-0.9.0-1-aarch64.pkg.tar.zst","role":"device","size":%s,"sha256":"%s"}]}\n' "$pkg_sz" "$pkg_sha" > signed_stage/manifest.json
            echo msig > signed_stage/manifest.json.sig
            (cd signed_stage && find . -maxdepth 1 -type f ! -name SHA256SUMS.txt -printf '%f\n' | LC_ALL=C sort | xargs sha256sum > SHA256SUMS.txt)
            tar -cf release-artifacts/signed-device-pkgs-arch/headless-phone-device-pkgs-flame-arch.tar -C signed_stage .
            @BREAK@
            (cd release-artifacts/signed-device-pkgs-arch && LC_ALL=C sha256sum headless-phone-device-pkgs-*.tar > SHA256SUMS.txt)
            (cd release-artifacts/base-rootfs-arch && find . -maxdepth 1 -type f ! -name SHA256SUMS.txt -printf '%f\n' | LC_ALL=C sort | xargs sha256sum > SHA256SUMS.txt)
        """)
        check = textwrap.dedent(r"""
            cd release-dist
            sha256sum -c SHA256SUMS.txt
            test -f base-rootfs-debian.simg.zst
            test -f base-rootfs-arch.simg.zst
            test -f headless-phone-device-pkgs-flame-debian.tar
            test -f headless-phone-device-pkgs-flame-arch.tar
            test -f rootfs-debian-source.tar
            test -f rootfs-arch-source.tar
            test -f SOURCES-AND-LICENSES-rootfs-debian.txt
            test -f SOURCES-AND-LICENSES-rootfs-arch.txt
            test ! -e pacman-manifest-arch.tsv
            test ! -e btop-deb.sha256
        """)
        ok = bash(fixture.replace("@BREAK@", "true") + "(\n" + stage_script + ")\n" + check)
        self.assertEqual(ok.returncode, 0, ok.stderr.decode())
        # Multipart Arch source archives (without rootfs-arch-source.tar) must succeed cleanly.
        multipart = bash(
            fixture.replace(
                "@BREAK@",
                textwrap.dedent(r"""
                    rm release-artifacts/base-rootfs-arch/rootfs-arch-source.tar
                    echo '{"schema_version":1}' > MANIFEST.json
                    tar -cf release-artifacts/base-rootfs-arch/rootfs-arch-source-part01.tar MANIFEST.json
                    tar -cf release-artifacts/base-rootfs-arch/rootfs-arch-source-part02.tar MANIFEST.json
                    rm -f MANIFEST.json
                    p1_sha="$(sha256sum release-artifacts/base-rootfs-arch/rootfs-arch-source-part01.tar | awk '{print $1}')"
                    p2_sha="$(sha256sum release-artifacts/base-rootfs-arch/rootfs-arch-source-part02.tar | awk '{print $1}')"
                    printf 'Arch notice\n  %s  rootfs-arch-source-part01.tar\n  %s  rootfs-arch-source-part02.tar\n' "$p1_sha" "$p2_sha" \
                      > release-artifacts/base-rootfs-arch/SOURCES-AND-LICENSES-rootfs-arch.txt
                """),
            ) + "(\n" + stage_script + ")\n" + "cd release-dist && sha256sum -c SHA256SUMS.txt && test -f rootfs-arch-source-part01.tar && test -f rootfs-arch-source-part02.tar\n"
        )
        self.assertEqual(multipart.returncode, 0, multipart.stderr.decode())
        # Local-only Arch notice must fail closed in release staging.
        bad_local = bash(
            fixture.replace(
                "@BREAK@",
                "echo 'LOCAL DEVELOPMENT ONLY' >> release-artifacts/base-rootfs-arch/SOURCES-AND-LICENSES-rootfs-arch.txt",
            ) + "(\n" + stage_script + ")\n"
        )
        self.assertNotEqual(bad_local.returncode, 0)
        self.assertIn("local-only build", bad_local.stderr.decode())
        # Unsigned Arch device-pkgs bundle must fail closed in release staging.
        bad_unsigned = bash(
            fixture.replace(
                "@BREAK@",
                "sed -i 's/\"signed\":true/\"signed\":false/' signed_stage/manifest.json && (cd signed_stage && find . -maxdepth 1 -type f ! -name SHA256SUMS.txt -printf '%f\\n' | LC_ALL=C sort | xargs sha256sum > SHA256SUMS.txt) && tar -cf release-artifacts/signed-device-pkgs-arch/headless-phone-device-pkgs-flame-arch.tar -C signed_stage .",
            ) + "(\n" + stage_script + ")\n"
        )
        self.assertNotEqual(bad_unsigned.returncode, 0)
        self.assertIn("not GPG-signed", bad_unsigned.stderr.decode())
        # Missing Arch source archive must fail closed in release staging.
        bad_missing = bash(
            fixture.replace("@BREAK@", "rm release-artifacts/base-rootfs-arch/rootfs-arch-source.tar")
            + "(\n" + stage_script + ")\n"
        )
        self.assertNotEqual(bad_missing.returncode, 0)

    def test_arch_image_checks_and_packaging(self):
        scripts = {s["name"]: s["run"] for s in ARCH_ROOTFS_ACTION["runs"]["steps"] if "run" in s}
        verify = scripts["Verify Arch base packages and ext4 image"]
        package = scripts["Compress sparse Arch base rootfs and stage build artifacts"]
        # Use the real overlay and a small unmounted generic-base ext4 fixture, without sudo.
        fixture = textwrap.dedent(r"""
            set -euo pipefail
            umask 022
            repo="$PWD"
            export GITHUB_WORKSPACE="$repo"
            tmp="$(mktemp -d)"
            trap 'rm -rf -- "$tmp"' EXIT
            cd "$tmp"
            export INSTALL_DOCKER=0 PACKAGE_SOURCES=true GITHUB_STEP_SUMMARY="$tmp/summary"
            export GITHUB_EVENT_NAME=push GITHUB_REF=refs/heads/master
            out=out/base/rootfs-arch
            mkdir -p "$out/pkgs" root/{home/admin,etc/headless-phone,etc/pacman.d,usr/bin,usr/local/bin,usr/lib/headless-phone,usr/lib/systemd/journald.conf.d,usr/lib/systemd/logind.conf.d,usr/share/pacman/keyrings,var/lib/headless-phone/firstboot-pkgs}
            chmod 0700 root/var/lib/headless-phone/firstboot-pkgs
            for f in "$repo"/rootfs/overlay/usr/local/bin/*; do
              [[ -f "$f" ]] || continue
              install -m755 "$f" "root/usr/bin/$(basename "$f")"
            done
            for f in "$repo"/rootfs/overlay/usr/local/sbin/*; do
              [[ -f "$f" ]] || continue
              b="$(basename "$f")"
              case "$b" in os-upgrade|apt-repo-sync) continue ;; esac
              install -m755 "$f" "root/usr/bin/$b"
            done
            install -m755 "$repo/packages/migrate/headless-migrate-pacman" root/usr/bin/headless-migrate-pacman
            for f in "$repo"/rootfs/overlay/usr/local/lib/headless_*.py; do
              [[ -f "$f" ]] || continue
              install -m644 "$f" "root/usr/lib/headless-phone/$(basename "$f")"
            done
            install -m644 "$repo/packages/migrate/headless_pacman_migrate.py" root/usr/lib/headless-phone/headless_pacman_migrate.py
            install -m644 "$repo/packages/migrate/headless_migrate_common.py" root/usr/lib/headless-phone/headless_migrate_common.py
            install -m644 /dev/null root/etc/pacman.d/headless-phone.conf
            install -m644 /dev/null root/usr/share/pacman/keyrings/headless-phone.gpg
            install -m644 /dev/null root/usr/share/pacman/keyrings/headless-phone-trusted
            install -m644 /dev/null root/usr/lib/systemd/journald.conf.d/90-headless-phone.conf
            install -m644 /dev/null root/usr/lib/systemd/logind.conf.d/90-headless-phone.conf
            ln -s /usr/bin/cloud-init-lite root/usr/local/bin/cloud-init
            echo admin > root/etc/headless-phone/factory-user
            echo arch > root/etc/headless-phone/distro
            echo generic-base > root/etc/headless-phone/image-kind
            echo 0.9.0-1 > root/etc/headless-phone/system-version
            mkdir -p root/etc/systemd/system/{multi-user,sysinit}.target.wants
            for unit in NetworkManager sshd pacman-init mark-boot-ok firstboot-activate-services firstboot-provision mount-vendor firstboot-setup; do
              target=multi-user
              case "$unit" in firstboot-provision|mount-vendor|firstboot-setup) target=sysinit ;; esac
              ln -s "../$unit.service" "root/etc/systemd/system/$target.target.wants/$unit.service"
            done
            for tool in btop iwpan rmtfs tqftpserv pd-mapper; do install -m755 /dev/null "root/usr/bin/$tool"; done
            # Stage valid empty-payload headless-phone-system .pkg.tar.zst in $out/pkgs/
            mkdir -p pkgstub/usr/bin
            touch pkgstub/usr/bin/stub
            tar -C pkgstub --zstd -cf "$out/pkgs/headless-phone-system-0.9.0-1-any.pkg.tar.zst" usr/bin/stub
            (cd "$out/pkgs" && LC_ALL=C sha256sum *.pkg.tar.zst > SHA256SUMS.txt)
            @BREAK@
            img="$out/base-rootfs-arch.ext4"
            mkfs.ext4 -q -F -d root "$img" 300M
            for field in uid gid; do debugfs -w -R "sif /home/admin $field 1000" "$img"; done
            echo sparse > "$out/base-rootfs-arch.simg"
            python3 - "$out/rootfs-arch-source.tar" <<'PY'
import io, sys, tarfile
with tarfile.open(sys.argv[1], "w") as tf:
    data = b'{"schema_version":1}\n'
    ti = tarfile.TarInfo("MANIFEST.json")
    ti.size = len(data)
    tf.addfile(ti, io.BytesIO(data))
    for i in range(2500):
        mt = tarfile.TarInfo(f"packages/pkg-{i:04d}-1.0-1/source-file-{i:04d}.txt")
        mt.size = 0
        tf.addfile(mt, io.BytesIO(b""))
PY
            src_sha="$(sha256sum "$out/rootfs-arch-source.tar" | awk '{print $1}')"
            printf 'Arch notice\n  %s  rootfs-arch-source.tar\n' "$src_sha" \
              > "$out/SOURCES-AND-LICENSES-rootfs-arch.txt"
            echo packages > "$out/pacman-manifest-arch.tsv"
        """)
        check = textwrap.dedent(r"""
            cd out/ci/base-rootfs-arch
            sha256sum -c SHA256SUMS.txt
            (cd pkgs && sha256sum -c SHA256SUMS.txt)
            test "$(zstd -dc base-rootfs-arch.simg.zst)" = sparse
            test -s rootfs-arch-source.tar
            test -s "$GITHUB_STEP_SUMMARY"
        """)

        def run(script, broken="true"):
            return bash(fixture.replace("@BREAK@", broken) + script)

        result = run("(\n" + verify + ")\n(\n" + package + ")\n" + check)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        for script, broken, error in (
            ("INSTALL_DOCKER=1\n", "true", "/usr/bin/docker"),
            ("", "rm root/usr/bin/btop", "/usr/bin/btop"),
            ("", "rm root/usr/bin/iwpan", "/usr/bin/iwpan"),
            ("", "chmod 644 root/usr/bin/pd-mapper", "/usr/bin/pd-mapper"),
            ("", "echo raven > root/etc/headless-phone/device", "/etc/headless-phone/device"),
            ("", "ln -s /usr/lib/systemd/system/pd-mapper.service root/etc/systemd/system/multi-user.target.wants/pd-mapper.service", "wants/pd-mapper.service"),
            ("", "install -m755 /dev/null root/usr/bin/os-upgrade", "/usr/bin/os-upgrade"),
        ):
            with self.subTest(script=script, broken=broken):
                res = run(script + verify, broken)
                self.assertNotEqual(res.returncode, 0)
                checks = [line for line in res.stderr.decode().splitlines() if line.startswith("Checking ")]
                self.assertIn(error, checks[-1])
        leftover = "printf 'gcc\\t16-1\\n' >> out/base/rootfs-arch/pacman-manifest-arch.tsv\n"
        self.assertIn("build tools were left", run(leftover + verify).stderr.decode())
        self.assertEqual(run("INSTALL_BTOP=0\n" + verify, "rm root/usr/bin/btop").returncode, 0)
        # Release tag pushes require /etc/headless-phone/require-signed-firstboot-pkgs == 1.
        tag_env = "GITHUB_EVENT_NAME=push GITHUB_REF=refs/tags/v0.9.0\n"
        self.assertNotEqual(run(tag_env + verify).returncode, 0)
        self.assertEqual(
            run(tag_env + verify, "echo 1 > root/etc/headless-phone/require-signed-firstboot-pkgs").returncode,
            0,
        )

    def test_debian_shared_verify_catches_missing_sony_qmi_compat_and_retired_os_upgrade(self):
        # BUG322: Debian verification derives daemons dynamically so sony-qmi-compat is enforced.
        script_tpl = textwrap.dedent(r"""
            set -euo pipefail
            umask 022
            repo="$PWD"
            tmp="$(mktemp -d)"
            trap 'rm -rf -- "$tmp"' EXIT
            cd "$tmp"
            mkdir -p root/{home/admin,etc/headless-phone,usr/bin,usr/sbin,usr/lib/headless-phone,usr/lib/systemd/journald.conf.d,usr/lib/systemd/logind.conf.d}
            for f in "$repo"/rootfs/overlay/usr/local/bin/*; do
              [[ -f "$f" ]] || continue
              install -m755 "$f" "root/usr/bin/$(basename "$f")"
            done
            for f in "$repo"/rootfs/overlay/usr/local/sbin/*; do
              [[ -f "$f" ]] || continue
              b="$(basename "$f")"
              case "$b" in os-upgrade|apt-repo-sync|pacman-repo-sync) continue ;; esac
              install -m755 "$f" "root/usr/sbin/$b"
            done
            install -m755 "$repo/packages/migrate/headless-migrate-apt" root/usr/sbin/headless-migrate-apt
            for f in "$repo"/rootfs/overlay/usr/local/lib/headless_*.py; do
              [[ -f "$f" ]] || continue
              install -m644 "$f" "root/usr/lib/headless-phone/$(basename "$f")"
            done
            install -m644 "$repo/packages/migrate/headless_apt_migrate.py" root/usr/lib/headless-phone/headless_apt_migrate.py
            if [[ -f "$repo/packages/migrate/headless_migrate_common.py" ]]; then
              install -m644 "$repo/packages/migrate/headless_migrate_common.py" root/usr/lib/headless-phone/headless_migrate_common.py
            fi
            install -m644 /dev/null root/usr/lib/systemd/journald.conf.d/90-headless-phone.conf
            install -m644 /dev/null root/usr/lib/systemd/logind.conf.d/90-headless-phone.conf
            echo admin > root/etc/headless-phone/factory-user
            echo debian > root/etc/headless-phone/distro
            echo raven > root/etc/headless-phone/device
            @MUTATE@
            mkfs.ext4 -q -F -d root rootfs.ext4 16M
            for field in uid gid; do debugfs -w -R "sif /home/admin $field 1000" rootfs.ext4; done
            bash "$repo/.github/actions/scripts/verify-rootfs-image.sh" \
              --distro debian --raw-img rootfs.ext4 --device raven --repo-root "$repo"
        """)
        ok = bash(script_tpl.replace("@MUTATE@", "true"))
        self.assertEqual(ok.returncode, 0, ok.stderr.decode())
        miss_qmi = bash(script_tpl.replace("@MUTATE@", "rm root/usr/sbin/sony-qmi-compat"))
        self.assertNotEqual(miss_qmi.returncode, 0)
        self.assertIn("/usr/sbin/sony-qmi-compat", miss_qmi.stderr.decode())
        retired_ota = bash(script_tpl.replace("@MUTATE@", "install -m755 /dev/null root/usr/sbin/os-upgrade"))
        self.assertNotEqual(retired_ota.returncode, 0)
        self.assertIn("/usr/sbin/os-upgrade", retired_ota.stderr.decode())


if __name__ == "__main__":
    unittest.main()
