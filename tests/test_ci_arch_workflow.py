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
        rootfs = JOBS["rootfs"]
        rootfs_verify = JOBS["rootfs-verify"]
        self.assertNotIn("rootfs-arch", JOBS)
        self.assertNotIn("rootfs-arch-verify", JOBS)
        self.assertEqual(rootfs["runs-on"], "ubuntu-24.04-arm")
        self.assertEqual(rootfs["needs"], ["checks", "kernel"])
        rootfs_if = rootfs["if"]
        self.assertIn("!cancelled()", rootfs_if)
        self.assertIn("needs.checks.result == 'success'", rootfs_if)
        self.assertIn("needs.checks.outputs.run_rootfs_build == 'true'", rootfs_if)
        self.assertIn("needs.checks.outputs.package_sources == 'true'", rootfs_if)
        self.assertIn("needs.kernel.result == 'success'", rootfs_if)
        self.assertIn("outputs.rootfs_matrix", rootfs["strategy"]["matrix"]["include"])
        self.assertEqual(rootfs["steps"][-1]["if"], "needs.checks.outputs.package_sources == 'true'")
        self.assertEqual(rootfs["steps"][-1]["with"]["name"], "${{ matrix.rootfs_subdir }}-${{ matrix.device }}")
        self.assertEqual(rootfs_verify["runs-on"], "ubuntu-24.04-arm")
        self.assertEqual(rootfs_verify["needs"], ["checks"])
        self.assertIn("!cancelled()", rootfs_verify["if"])
        self.assertIn("needs.checks.outputs.run_rootfs_build == 'true'", rootfs_verify["if"])
        self.assertIn("needs.checks.outputs.package_sources != 'true'", rootfs_verify["if"])
        self.assertIn("outputs.rootfs_matrix", rootfs_verify["strategy"]["matrix"]["include"])
        self.assertEqual(JOBS["kernel"]["if"], "needs.checks.outputs.run_build == 'true'")
        self.assertIn("rootfs", JOBS["release"]["needs"])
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
        arch_build_step = next(s["run"] for s in arch_action_steps if "Build Arch Linux ARM rootfs" in s.get("name", ""))
        self.assertIn("SKIP_SOURCE_COLLECTION=1", arch_build_step)
        self.assertIn("python3 rootfs/arch/collect_arch_sources.py", arch_build_step)
        arch_deps_step = next(s["run"] for s in arch_action_steps if "Install native ARM64 Arch" in s.get("name", ""))
        self.assertIn("mercurial==7.2.6", arch_deps_step)
        self.assertIn("--require-hashes", arch_deps_step)
        self.assertIn('PACKAGE_SOURCES:-false', arch_deps_step)
        self.assertNotIn("git mercurial python3", arch_deps_step)

        # Exercise the release staging script against realistic multi-device Debian + Arch artifacts!
        release_scripts = {s["name"]: s["run"] for s in JOBS["release"]["steps"] if "run" in s}
        stage_script = release_scripts["Verify artifact checksums and stage release assets"]
        fixture = textwrap.dedent(r"""
            set -euo pipefail
            repo="$PWD"
            export GITHUB_WORKSPACE="$repo"
            tmp="$(mktemp -d)"
            trap 'rm -rf -- "$tmp"' EXIT
            cd "$tmp"
            ln -s "$repo/tools" tools
            mkdir -p release-artifacts/{boot-bundle-flame,boot-bundle-raven,rootfs-flame,rootfs-raven,rootfs-arch-flame}
            for dev in flame raven; do
              echo "boot-$dev" > "release-artifacts/boot-bundle-$dev/headless-phone-boot-$dev.tar.zst"
              echo "ksrc-$dev" > "release-artifacts/boot-bundle-$dev/kernel-source-$dev.tar.zst"
              echo "bbsrc-$dev" > "release-artifacts/boot-bundle-$dev/busybox-source-$dev.tar.zst"
              echo "e2src-$dev" > "release-artifacts/boot-bundle-$dev/e2fsprogs-source-$dev.tar.zst"
              echo "blic-$dev" > "release-artifacts/boot-bundle-$dev/SOURCES-AND-LICENSES-boot-$dev.txt"
              (cd "release-artifacts/boot-bundle-$dev" && LC_ALL=C sha256sum * > SHA256SUMS.txt)

              echo "deb-$dev" > "release-artifacts/rootfs-$dev/userdata-$dev.simg.zst"
              mkdir -p "release-artifacts/rootfs-$dev/debs"
              echo debpkg > "release-artifacts/rootfs-$dev/debs/headless-phone-system_0.8.0_all.deb"
              (cd "release-artifacts/rootfs-$dev/debs" && LC_ALL=C sha256sum *.deb > SHA256SUMS.txt)
              echo btop > "release-artifacts/rootfs-$dev/btop-deb.sha256"
            done

            python3 - <<'PY'
import hashlib, io, pathlib, tarfile

def make_pkg(src_pkg: str, upstream: str, deb_rev: str, payload: bytes) -> dict[str, bytes]:
    orig_name = f"{src_pkg}_{upstream}.orig.tar.xz"
    deb_name = f"{src_pkg}_{upstream}-{deb_rev}.debian.tar.xz"
    dsc_name = f"{src_pkg}_{upstream}-{deb_rev}.dsc"
    deb_bytes = f"debian-{src_pkg}-{deb_rev}\n".encode()
    dsc_text = (
        f"Format: 3.0 (quilt)\n"
        f"Source: {src_pkg}\n"
        f"Version: {upstream}-{deb_rev}\n"
        f"Checksums-Sha256:\n"
        f" {hashlib.sha256(payload).hexdigest()} {len(payload)} {orig_name}\n"
        f" {hashlib.sha256(deb_bytes).hexdigest()} {len(deb_bytes)} {deb_name}\n"
    ).encode()
    return {orig_name: payload, deb_name: deb_bytes, dsc_name: dsc_text}

shared_pkg = make_pkg("bash", "5.2.37", "2", b"B" * 4096)
flame_extra = make_pkg("qrtr", "1.1", "1", b"Q" * 1024)

for dev, pkgs, specs in (
    ("raven", [shared_pkg], [("bash", "5.2.37-2")]),
    ("flame", [shared_pkg, flame_extra], [("bash", "5.2.37-2"), ("qrtr", "1.1-1")]),
):
    art = pathlib.Path("release-artifacts") / f"rootfs-{dev}"
    tar_path = art / f"rootfs-debian-source-{dev}.tar"
    with tarfile.open(tar_path, "w") as tf:
        merged = {}
        for p in pkgs:
            merged.update(p)
        for name in sorted(merged):
            data = merged[name]
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    tar_sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    (art / f"debian-source-specs-{dev}.tsv").write_text(
        "".join(f"{p}\t{v}\n" for p, v in specs), encoding="utf-8"
    )
    (art / f"SOURCES-AND-LICENSES-rootfs-{dev}.txt").write_text(
        f"headless-phone Debian Rootfs — Corresponding Source & License Notice\n"
        f"  every Built-Using static dependency is provided alongside in\n"
        f"  rootfs-debian-source-{dev}.tar.\n\n"
        f"1. Debian trixie Corresponding Source Archive (GPLv2 §3(a) / GPLv3 §6(d))\n"
        f"----------------------------------------------------------------------------------\n"
        f"Source archive   : rootfs-debian-source-{dev}.tar (uploaded alongside userdata-{dev}.simg.zst in CI artifacts and attached to GitHub Releases)\n"
        f"Archive SHA-256  : {tar_sha}\n"
        f"Source packages  : {len(specs)} unique Debian main (+ Built-Using) source packages (all .dsc and Checksums-Sha256 entries verified)\n\n"
        f"Upstream Debian deb-src repositories used to assemble rootfs-debian-source-{dev}.tar:\n"
        f"  deb-src https://deb.debian.org/debian trixie main\n\n"
        f"3. Complete Installed Package Manifest (from /var/lib/dpkg/status)\n"
        f"------------------------------------------------------------------\n"
        f"bash\tarm64\t5.2.37-2\tshells\tbash\t5.2.37-2\t\n",
        encoding="utf-8",
    )
PY
            for dev in flame raven; do
              (cd "release-artifacts/rootfs-$dev" && find . -maxdepth 1 -type f ! -name SHA256SUMS.txt -printf '%f\n' | LC_ALL=C sort | xargs sha256sum > SHA256SUMS.txt)
            done

            echo arch > release-artifacts/rootfs-arch-flame/userdata-flame-arch.simg.zst
            mkdir -p release-artifacts/rootfs-arch-flame/pkgs
            echo syspkg > release-artifacts/rootfs-arch-flame/pkgs/headless-phone-system-0.8.0-1-any.pkg.tar.zst
            (cd release-artifacts/rootfs-arch-flame/pkgs && LC_ALL=C sha256sum *.pkg.tar.zst > SHA256SUMS.txt)
            echo '{"schema_version":1}' > MANIFEST.json
            tar -cf release-artifacts/rootfs-arch-flame/rootfs-arch-source-flame.tar MANIFEST.json
            rm -f MANIFEST.json
            asrc_sha="$(sha256sum release-artifacts/rootfs-arch-flame/rootfs-arch-source-flame.tar | awk '{print $1}')"
            printf 'Arch notice\n  %s  rootfs-arch-source-flame.tar\n' "$asrc_sha" \
              > release-artifacts/rootfs-arch-flame/SOURCES-AND-LICENSES-rootfs-flame-arch.txt
            echo pacman > release-artifacts/rootfs-arch-flame/pacman-manifest-flame-arch.tsv
            @BREAK@
            (cd release-artifacts/rootfs-arch-flame && find . -maxdepth 1 -type f ! -name SHA256SUMS.txt -printf '%f\n' | LC_ALL=C sort | xargs sha256sum > SHA256SUMS.txt)
        """)
        check = textwrap.dedent(r"""
            cd release-dist
            sha256sum -c SHA256SUMS.txt
            test -f rootfs-debian-source.tar
            test ! -e rootfs-debian-source-flame.tar
            test ! -e rootfs-debian-source-raven.tar
            test ! -e debian-source-specs-flame.tsv
            test ! -e debian-source-specs-raven.tsv
            test -f SOURCES-AND-LICENSES-rootfs-flame.txt
            test -f SOURCES-AND-LICENSES-rootfs-raven.txt
            dsrc_sha="$(sha256sum rootfs-debian-source.tar | awk '{print $1}')"
            grep -Fq "  ${dsrc_sha}  rootfs-debian-source.tar" SOURCES-AND-LICENSES-rootfs-flame.txt
            grep -Fq "  ${dsrc_sha}  rootfs-debian-source.tar" SOURCES-AND-LICENSES-rootfs-raven.txt
            test -f userdata-flame-arch.simg.zst
            test ! -e headless-phone-system-flame-arch.tar.zst
            test -f rootfs-arch-source-flame.tar
            test -f SOURCES-AND-LICENSES-rootfs-flame-arch.txt
            test ! -e pacman-manifest-flame-arch.tsv
            test ! -e btop-deb.sha256
        """)
        ok = bash(fixture.replace("@BREAK@", "true") + "(\n" + stage_script + ")\n" + check)
        self.assertEqual(ok.returncode, 0, ok.stderr.decode())
        # Local-only Arch notice must fail closed in release staging.
        bad_local = bash(
            fixture.replace(
                "@BREAK@",
                "echo 'LOCAL DEVELOPMENT ONLY' >> release-artifacts/rootfs-arch-flame/SOURCES-AND-LICENSES-rootfs-flame-arch.txt",
            ) + "(\n" + stage_script + ")\n"
        )
        self.assertNotEqual(bad_local.returncode, 0)
        self.assertIn("local-only build", bad_local.stderr.decode())
        # Missing Arch source archive must fail closed in release staging.
        bad_missing = bash(
            fixture.replace("@BREAK@", "rm release-artifacts/rootfs-arch-flame/rootfs-arch-source-flame.tar")
            + "(\n" + stage_script + ")\n"
        )
        self.assertNotEqual(bad_missing.returncode, 0)
        # Corrupted Debian notice SHA-256 must fail closed in release staging.
        bad_deb_notice = bash(
            fixture.replace(
                "@BREAK@",
                "sed -i 's/Archive SHA-256  : .*/Archive SHA-256  : omitted/' release-artifacts/rootfs-raven/SOURCES-AND-LICENSES-rootfs-raven.txt && "
                "(cd release-artifacts/rootfs-raven && find . -maxdepth 1 -type f ! -name SHA256SUMS.txt -printf '%f\\n' | LC_ALL=C sort | xargs sha256sum > SHA256SUMS.txt)",
            ) + "(\n" + stage_script + ")\n"
        )
        self.assertNotEqual(bad_deb_notice.returncode, 0)
        self.assertIn("Archive SHA-256", bad_deb_notice.stderr.decode())

    def test_arch_image_checks_and_packaging(self):
        scripts = {s["name"]: s["run"] for s in ARCH_ROOTFS_ACTION["runs"]["steps"] if "run" in s}
        verify = scripts["Verify Arch packages and ext4 image"]
        package = scripts["Compress sparse Arch rootfs and stage build artifacts"]
        # Use the real overlay and a small unmounted ext4 fixture, without sudo.
        fixture = textwrap.dedent(r"""
            set -euo pipefail
            umask 022
            repo="$PWD"
            export GITHUB_WORKSPACE="$repo"
            tmp="$(mktemp -d)"
            trap 'rm -rf -- "$tmp"' EXIT
            cd "$tmp"
            export DEVICE=@DEVICE@ INSTALL_DOCKER=0 PACKAGE_SOURCES=true GITHUB_STEP_SUMMARY="$tmp/summary"
            out=out/@DEVICE@/rootfs-arch
            mkdir -p "$out/pkgs" root/{home/admin,etc/headless-phone,etc/pacman.d,usr/bin,usr/local/bin,usr/local/lib,usr/lib/headless-phone,usr/lib/systemd/journald.conf.d,usr/lib/systemd/logind.conf.d,usr/share/pacman/keyrings}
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
            echo @DEVICE@ > root/etc/headless-phone/device
            echo arch > root/etc/headless-phone/distro
            mkdir -p root/etc/systemd/system/{multi-user,sysinit}.target.wants
            for unit in NetworkManager sshd pacman-init mark-boot-ok mount-vendor firstboot-setup; do
              target=multi-user
              case "$unit" in mount-vendor|firstboot-setup) target=sysinit ;; esac
              ln -s "../$unit.service" "root/etc/systemd/system/$target.target.wants/$unit.service"
            done
            for tool in btop @TOOLS@; do install -m755 /dev/null "root/usr/bin/$tool"; done
            for unit in @UNITS@; do
              ln -s "/usr/lib/systemd/system/$unit" "root/etc/systemd/system/multi-user.target.wants/$unit"
            done
            for file in @WORKERS@; do
              install -Dm755 /dev/null "root/usr/lib/headless-phone/$file"
            done
            for subsys in @SUBSYS@; do
              ln -s "/usr/lib/headless-phone/$subsys" "root/usr/local/lib/headless-$subsys"
            done
            # Stage valid empty-payload .pkg.tar.zst archives in $out/pkgs/
            mkdir -p pkgstub/usr/bin
            touch pkgstub/usr/bin/stub
            for pname in \
              headless-phone-system-0.7.0-1-any.pkg.tar.zst \
              headless-phone-device-@DEVICE@-0.7.0-1-aarch64.pkg.tar.zst \
              headless-phone-kernel-@DEVICE@-6.1.0-0.7.0-1-aarch64.pkg.tar.zst \
              headless-phone-kernel-@DEVICE@-0.7.0-1-aarch64.pkg.tar.zst; do
              tar -C pkgstub --zstd -cf "$out/pkgs/$pname" usr/bin/stub
            done
            (cd "$out/pkgs" && LC_ALL=C sha256sum *.pkg.tar.zst > SHA256SUMS.txt)
            @BREAK@
            img="$out/rootfs-@DEVICE@-arch.ext4"
            mkfs.ext4 -q -F -d root "$img" 16M
            for field in uid gid; do debugfs -w -R "sif /home/admin $field 1000" "$img"; done
            echo sparse > "$out/userdata-@DEVICE@-arch.simg"
            python3 - "$out/rootfs-arch-source-@DEVICE@.tar" <<'PY'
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
            src_sha="$(sha256sum "$out/rootfs-arch-source-@DEVICE@.tar" | awk '{print $1}')"
            printf 'Arch notice\n  %s  rootfs-arch-source-@DEVICE@.tar\n' "$src_sha" \
              > "$out/SOURCES-AND-LICENSES-rootfs-@DEVICE@-arch.txt"
            echo packages > "$out/pacman-manifest-@DEVICE@-arch.tsv"
        """)
        check = textwrap.dedent(r"""
            cd out/ci/rootfs-arch-@DEVICE@
            sha256sum -c SHA256SUMS.txt
            (cd pkgs && sha256sum -c SHA256SUMS.txt)
            test "$(zstd -dc userdata-@DEVICE@-arch.simg.zst)" = sparse
            test -s rootfs-arch-source-@DEVICE@.tar
            test -s "$GITHUB_STEP_SUMMARY"
        """)
        workers = ["tpu/headless-tpu-worker", "camera/headless-camera-worker",
                   "gpu/headless-gpu-worker", "sensors/headless-sensors-worker",
                   "gnss/shim/libheadless_gnss_stubs.so"]
        subsystems = ["tpu", "camera", "gpu", "sensors", "gnss"]
        qcom = ["rmtfs", "tqftpserv", "pd-mapper"]

        def run(device, script, broken="true"):
            files = workers if device == "raven" else []
            subsys = subsystems if device == "raven" else []
            setup = fixture
            for name, value in {
                "DEVICE": device,
                "TOOLS": " ".join({"raven": ["iwpan"], "flame": qcom}.get(device, [])),
                "UNITS": " ".join(f"{name}.service" for name in qcom) if device == "flame" else "",
                "WORKERS": " ".join(files),
                "SUBSYS": " ".join(subsys),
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
            ("raven", "", f"chmod 644 root/usr/lib/headless-phone/{workers[-1]}", workers[-1]),
            ("flame", "", "chmod 644 root/usr/bin/pd-mapper", "/usr/bin/pd-mapper"),
            ("flame", "", "rm root/etc/systemd/system/multi-user.target.wants/pd-mapper.service", "wants/pd-mapper.service"),
            ("flame", "", "install -m755 /dev/null root/usr/bin/os-upgrade", "/usr/bin/os-upgrade"),
        ):
            with self.subTest(device=device, script=script, broken=broken):
                result = run(device, script + verify, broken)
                self.assertNotEqual(result.returncode, 0)
                # The last check that was started is the one that failed.
                checks = [line for line in result.stderr.decode().splitlines() if line.startswith("Checking ")]
                self.assertIn(error, checks[-1])
        leftover = "printf 'gcc\\t16-1\\n' >> out/xun/rootfs-arch/pacman-manifest-xun-arch.tsv\n"
        self.assertIn("build tools were left", run("xun", leftover + verify).stderr.decode())
        self.assertEqual(run("xun", "INSTALL_BTOP=0\n" + verify, "rm root/usr/bin/btop").returncode, 0)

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
