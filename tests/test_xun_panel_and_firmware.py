#!/usr/bin/env python3
"""Redmi Pad SE (xun): panel variants, kernel patch series and the xun-firmware helper."""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
XUN = REPO / "devices" / "xun"
OVERLAY = XUN / "overlay"
HELPER = OVERLAY / "usr/local/sbin/xun-firmware"
DTS_DIR = "arch/arm64/boot/dts/qcom"
HUAXING_DTB = "qcom/sm6225-xiaomi-xun.dtb"
BOE_DTB = "qcom/sm6225-xiaomi-xun-boe.dtb"


def patches() -> list[pathlib.Path]:
    return sorted((XUN / "patches").glob("*.patch"))


def device_env() -> dict[str, str]:
    text = (XUN / "device.env").read_text(encoding="utf-8")
    return dict(re.findall(r'^([A-Z][A-Z0-9_]*)="([^"]*)"', text, re.M))


def fragment(path: pathlib.Path) -> dict[str, str]:
    options = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if match := re.fullmatch(r"(CONFIG_\w+)=(.*)", line):
            options[match[1]] = match[2]
        elif match := re.fullmatch(r"# (CONFIG_\w+) is not set", line):
            options[match[1]] = "n"
    return options


def load_helper():
    loader = importlib.machinery.SourceFileLoader("xun_firmware_shared", str(HELPER))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("xun_firmware_shared", loader))
    # no __pycache__ in the overlay: it would end up in the image
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = old
    return module


class PatchSeriesTest(unittest.TestCase):
    def test_numbers_are_consecutive_and_the_abl_patch_is_last(self) -> None:
        names = [p.name for p in patches()]
        self.assertEqual([n[:4] for n in names], [f"{i:04d}" for i in range(1, len(names) + 1)])
        self.assertEqual(names[-1], "0014-arm64-dts-qcom-sm6225-xun-xiaomi-abl-compat.patch")
        for path in patches()[7:]:
            self.assertIn(f"Subject: [PATCH {int(path.name[:4])}/14] ", path.read_text(encoding="utf-8"))
        # everything before the last patch is meant for upstream
        for path in patches()[:-1]:
            self.assertNotIn("qcom,board-id", path.read_text(encoding="utf-8"), path.name)

    def test_both_panels_are_in_the_driver_and_the_device_trees(self) -> None:
        series = "".join(p.read_text(encoding="utf-8") for p in patches())
        for compatible in ("xiaomi,xun-panel", "xiaomi,xun-panel-boe"):
            self.assertIn(f'+\t{{ .compatible = "{compatible}"', series)
            self.assertRegex(series, rf'(?m)^\+\t+compatible = "{compatible}";')
        for panel in ("huaxing", "boe"):
            self.assertIn(f'firmware-name = "focaltech_ts_fw_{panel}_ft8203.bin";', series)

    def test_touch_driver_keeps_its_licence_and_origin(self) -> None:
        text = next((XUN / "patches").glob("0011-*.patch")).read_text(encoding="utf-8")
        self.assertIn("+// SPDX-License-Identifier: GPL-2.0-only\n", text)
        self.assertIn("https://github.com/xushengfeng/redmi_pad_se_xun_linux", text)
        self.assertRegex(text, r"(?m)^From: sto0ka ")

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_device_trees_apply_in_order(self) -> None:
        """The board files are new in the series, so they can be rebuilt without a kernel tree."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(pathlib.Path(tmp).parent)}
            for path in patches():
                command = ["git", "-c", "core.autocrlf=false", "apply", f"--include={DTS_DIR}/sm6225-xiaomi-xun*"]
                result = subprocess.run([*command, str(path)], cwd=tmp, env=env, capture_output=True, text=True)
                if "No valid patches" not in result.stderr:
                    self.assertEqual(result.returncode, 0, f"{path.name}: {result.stderr}")
            base = (pathlib.Path(tmp) / DTS_DIR / "sm6225-xiaomi-xun.dts").read_text(encoding="utf-8")
            boe = (pathlib.Path(tmp) / DTS_DIR / "sm6225-xiaomi-xun-boe.dts").read_text(encoding="utf-8")

        for text in (
            "panel: panel@0 {",
            "touchscreen: touchscreen@0 {",
            "panel_avdd: ",
            "panel_avee: ",
            "refgen: ",
            "&pm6125_l4 {\n\tregulator-always-on;\n};",
            'compatible = "xiaomi,xun-panel";',
            'firmware-name = "focaltech_ts_fw_huaxing_ft8203.bin";',
            "cd-gpios = <&tlmm 88 GPIO_ACTIVE_HIGH>;",
            "qcom,board-id",  # from the ABL patch, which comes last
            "firmware: firmware {",
        ):
            self.assertEqual(base.count(text), 1, text)
        self.assertTrue(boe.startswith("// SPDX-License-Identifier: GPL-2.0-only\n"))
        body = re.sub(r"/\*.*?\*/|//[^\n]*", "", boe, flags=re.S)
        self.assertEqual(
            body.split(),
            '#include "sm6225-xiaomi-xun.dts" '
            '&panel { compatible = "xiaomi,xun-panel-boe"; }; '
            '&touchscreen { firmware-name = "focaltech_ts_fw_boe_ft8203.bin"; };'.split(),
        )

    def test_makefile_builds_both(self) -> None:
        text = next((XUN / "patches").glob("0013-*.patch")).read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^\+dtb-\$\(CONFIG_ARCH_QCOM\)\t\+= sm6225-xiaomi-xun\.dtb sm6225-xiaomi-xun-boe\.dtb$")


class ProfileTest(unittest.TestCase):
    def test_device_env(self) -> None:
        env = device_env()
        self.assertEqual(env["DTB_FILES"], HUAXING_DTB)
        self.assertEqual(env["EXTRA_DTB_FILES"], BOE_DTB)
        self.assertEqual(env["PANEL_DTBS"], f"huaxing={HUAXING_DTB} boe={BOE_DTB}")
        self.assertEqual(env["SUPPORTED_DISTROS"], "debian arch")
        for key in ("DEVICE_VERIFICATION_STATUS", "ARCH_VERIFICATION_STATUS"):
            self.assertEqual(env[key], "experimental")
        self.assertEqual((env["BOOTCTRL_BACKEND"], env["BOOTCTRL_ALLOW_BOOTLOADERS"]), ("none", ""))
        self.assertIn("ssbd=force-on", env["KERNEL_CMDLINE"].split())

    def test_kernel_fragment(self) -> None:
        ours, shared = fragment(XUN / "kernel.fragment"), fragment(REPO / "kernel/headless.fragment")
        for name in ("SM_DISPCC_6225", "DRM_PANEL_XIAOMI_XUN", "TOUCHSCREEN_FT8203_SPI", "SPI_QCOM_GENI", "QCOM_FASTRPC"):
            self.assertEqual(ours[f"CONFIG_{name}"], "m")
        self.assertEqual((ours["CONFIG_RTC_HCTOSYS"], ours["CONFIG_RTC_SYSTOHC"]), ("n", "n"))
        self.assertNotIn("CONFIG_LOCALVERSION", ours)  # one kernel for every distribution
        self.assertEqual({k: (v, shared[k]) for k, v in ours.items() if shared.get(k, v) != v}, {})


class BuildScriptTest(unittest.TestCase):
    def test_python_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for path in (HELPER, pathlib.Path(__file__)):
                py_compile.compile(str(path), cfile=f"{tmp}/out.pyc", doraise=True)

    def test_overlay_files(self) -> None:
        for path in filter(pathlib.Path.is_file, OVERLAY.rglob("*")):
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            self.assertNotIn(b"\r", path.read_bytes(), path)
        if os.name == "posix":
            self.assertTrue(os.access(HELPER, os.X_OK))
        unit = (OVERLAY / "etc/systemd/system/xun-firmware.service").read_text(encoding="utf-8")
        self.assertRegex(unit, r"(?m)^After=mount-vendor\.service")
        self.assertRegex(unit, r"(?m)^Before=display-manager\.service")
        self.assertRegex((OVERLAY / "etc/modprobe.d/xun.conf").read_text(encoding="utf-8"), r"(?m)^blacklist ft8203_spi$")


@unittest.skipUnless(os.name == "posix", "runs the build scripts")
class PanelBuildTest(unittest.TestCase):
    def test_shell_syntax(self) -> None:
        for script in ("kernel/build.sh", "initramfs/build.sh"):
            result = subprocess.run(["bash", "-n", str(REPO / script)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def pack(self, panel: str | None, panel_dtbs: str) -> tuple[subprocess.CompletedProcess, pathlib.Path]:
        """Pack a small Header v2 device that has the DTBs of xun."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = pathlib.Path(tmp.name)
        (repo / "initramfs").mkdir()
        for name in ("build.sh", "init"):
            shutil.copy(REPO / "initramfs" / name, repo / "initramfs" / name)
        (repo / "kernel").symlink_to(REPO / "kernel")
        (repo / "devices/test").mkdir(parents=True)
        (repo / "devices/test/modules.boot").write_text("# none\n", encoding="utf-8")
        (repo / "devices/test/device.env").write_text(
            'DEVICE_CODENAME="test"\nKERNEL_BACKEND="mainline"\nBOOT_HEADER_VERSION="2"\nHAS_DTBO="0"\n'
            'RAMDISK_COMPRESSION="gzip"\nBOOT_PARTITION_SIZE="67108864"\nKERNEL_BASE="0"\nKERNEL_OFFSET="0"\n'
            'RAMDISK_OFFSET="0"\nTAGS_OFFSET="0"\nDTB_OFFSET="0"\nKERNEL_IMAGE="Image"\nKERNEL_CMDLINE=""\n'
            f'ROOTFS_PARTITION="userdata"\nDTB_FILES="{HUAXING_DTB}"\nPANEL_DTBS="{panel_dtbs}"\n',
            encoding="utf-8",
        )
        kernel = repo / "out/kernel"
        (kernel / "dtbs/qcom").mkdir(parents=True)
        (kernel / "kernel.release").write_text("7.2.9-test\n", encoding="utf-8")
        (kernel / "Image").write_bytes(b"KERNEL")
        for dtb in (HUAXING_DTB, BOE_DTB):
            (kernel / "dtbs" / dtb).write_text(f"<{dtb}>", encoding="utf-8")
        # keeps the DTB it is given as boot.img
        mkbootimg = repo / "mkbootimg.py"
        mkbootimg.write_text(
            "import shutil, sys\na = sys.argv\n"
            "shutil.copy(a[a.index('--dtb') + 1], a[[i for i, x in enumerate(a) if x in ('-o', '--output')][0] + 1])\n",
            encoding="utf-8",
        )
        busybox = repo / "busybox"
        busybox.write_text("#!/bin/sh\n", encoding="utf-8")
        busybox.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("PANEL", "SHELL_MODE", "E2FSCK_ARM64")}
        env.update(
            OUT_DIR=str(repo / "out"), MKBOOTIMG=str(mkbootimg), UNPACK_BOOTIMG="/nonexistent", BUSYBOX_ARM64=str(busybox)
        )
        if panel is not None:
            env["PANEL"] = panel
        command = ["bash", str(repo / "initramfs/build.sh"), "test"]
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60), repo / "out/boot"

    def test_panel_selects_the_dtb(self) -> None:
        for panel, dtb in {None: HUAXING_DTB, "": HUAXING_DTB, "huaxing": HUAXING_DTB, "boe": BOE_DTB}.items():
            with self.subTest(panel=panel):
                result, boot = self.pack(panel, device_env()["PANEL_DTBS"])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((boot / "boot.img").read_text(encoding="utf-8"), f"<{dtb}>")
                manifest = json.loads((boot / "boot-manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest.get("panel"), panel or None)
                self.assertEqual("panel" in manifest, bool(panel))
                self.assertEqual([i["partition"] for i in manifest["images"]], ["boot"])
                self.assertEqual(f"panel={panel}" in result.stdout, bool(panel))

    def test_unknown_panel_is_refused(self) -> None:
        known = device_env()["PANEL_DTBS"]
        cases = [("other", known), ("BOE", known), ("boe ", known), ("*", known), ("boe", ""), ("boe", "boe boe=")]
        for panel, panel_dtbs in cases:
            with self.subTest(panel=panel, panel_dtbs=panel_dtbs):
                result, boot = self.pack(panel, panel_dtbs)
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr, r"ERROR: .*PANEL=")
                self.assertFalse(boot.exists())


class XunFirmwareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = load_helper()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()

    def write(self, path: str, text: str = "x", mtime: int | None = None) -> pathlib.Path:
        target = self.tmp / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="ascii")
        if mtime is not None:
            os.utime(target, (mtime, mtime))
        return target

    def symlink(self, path: str, target: pathlib.Path) -> None:
        link = self.tmp / path
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as exc:
            if os.name == "posix":
                raise
            self.skipTest(f"no symlinks on this host: {exc}")

    def sensor_sources(self) -> None:
        self.write("vendor/etc/sensors/config/accel.json", "config", 1_600_000_000)
        self.write("vendor/etc/sensors/sns_reg_config", "paths", 1_600_000_001)
        self.write("persist/sensors/registry/registry/accel.cal", "calibration", 1_600_000_002)
        self.write("persist/sensors/registry/sns_reg_version", "1", 1_600_000_003)
        self.write("dsp/adsp/skel.so", "code", 1_600_000_004)

    def copy_sensors(self) -> pathlib.Path:
        out = pathlib.Path(tempfile.mkdtemp(dir=self.tmp))
        self.mod.copy_sensor_files(self.tmp / "vendor", self.tmp / "dsp", self.tmp / "persist", out)
        return out

    def test_boot_device_comes_from_bootctrl_conf(self) -> None:
        self.assertEqual(self.mod.read_boot_device(self.tmp / "missing.conf"), "4744000.mmc")
        for text, want in {
            "BOOTCTRL_BACKEND=none\nBOOT_DEVICE=4784000.mmc\n": "4784000.mmc",
            'BOOT_DEVICE="4784000.mmc"\n': "4784000.mmc",
            "#BOOT_DEVICE=1.mmc\n": "4744000.mmc",
            "BOOT_DEVICE=\n": "4744000.mmc",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(self.mod.read_boot_device(self.write("bootctrl.conf", text)), want)

    def test_touch_firmware_is_linked_and_a_second_run_works(self) -> None:
        self.symlink("probe", self.tmp)
        for name in ("focaltech_ts_fw_huaxing_ft8203.bin", "focaltech_ts_fw_boe_ft8203.bin", "unrelated.bin"):
            self.write(f"odm/firmware/{name}")
        for _ in range(2):
            self.assertEqual(self.mod.link_touch_firmware(self.tmp / "odm", self.tmp / "fw"), 2)
        link = self.tmp / "fw/focaltech_ts_fw_huaxing_ft8203.bin"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), self.tmp / "odm/firmware/focaltech_ts_fw_huaxing_ft8203.bin")
        self.assertEqual(len(list((self.tmp / "fw").iterdir())), 2)

    def test_no_touch_firmware(self) -> None:
        self.assertEqual(self.mod.link_touch_firmware(self.tmp / "odm", self.tmp / "fw"), 0)

    def test_touch_firmware_outside_odm_is_refused(self) -> None:
        self.symlink("odm/firmware/focaltech_ts_fw_boe_ft8203.bin", self.write("secret"))
        (self.tmp / "odm/firmware/focaltech_ts_fw_dir_ft8203.bin").mkdir()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.mod.link_touch_firmware(self.tmp / "odm", self.tmp / "fw"), 0)
        self.assertIn("leads out of", err.getvalue())
        self.assertFalse((self.tmp / "fw").exists())

    def test_sensor_files_keep_their_timestamps(self) -> None:
        self.sensor_sources()
        out = self.copy_sensors()
        for path, mtime in {
            "sensors/config/accel.json": 1_600_000_000,
            "sensors/sns_reg.conf": 1_600_000_001,
            "sensors/registry/accel.cal": 1_600_000_002,
            "sensors/sns_reg_version": 1_600_000_003,
            "dsp/skel.so": 1_600_000_004,
        }.items():
            self.assertEqual(int((out / path).stat().st_mtime), mtime, path)
        self.assertEqual((out / "socinfo/soc_id").read_text(encoding="ascii"), "518\n")
        self.assertEqual({p.name for p in (out / "socinfo").iterdir()}, set(self.mod.SOCINFO))

    def test_sensor_links_inside_a_partition_are_followed(self) -> None:
        self.sensor_sources()
        self.symlink("dsp/adsp/alias.so", self.tmp / "dsp/adsp/skel.so")
        self.assertEqual((self.copy_sensors() / "dsp/alias.so").read_text(encoding="ascii"), "code")

    def test_sensor_links_out_of_a_partition_are_refused(self) -> None:
        self.write("outside/secret")
        for link, target in {
            "vendor/etc/sensors/config/a.json": "outside/secret",
            "persist/sensors/registry/registry/a": "outside/secret",
            "dsp/adsp/dir": "outside",
            "dsp/adsp/loop": "dsp/adsp",
        }.items():
            with self.subTest(link=link):
                for name in ("vendor", "dsp", "persist"):
                    shutil.rmtree(self.tmp / name, ignore_errors=True)
                self.sensor_sources()
                self.symlink(link, self.tmp / target)
                with self.assertRaisesRegex(RuntimeError, "leads out of|link to a directory"):
                    self.copy_sensors()

    def mount_vendor(self, **override) -> types.SimpleNamespace:
        members = dict(
            wait_for_super_device=mock.Mock(return_value=pathlib.Path("/dev/super")),
            mount_vendor=mock.Mock(return_value=True),
            read_slot_suffix=mock.Mock(return_value="_a"),
            find_unique_part_block_device=mock.Mock(return_value=pathlib.Path("/dev/part")),
            _ensure_block_readonly=mock.Mock(return_value=True),
            get_mount_entry=mock.Mock(return_value=("/dev/part", ["ro", "nosuid", "nodev", "noexec", "relatime"])),
        )
        return types.SimpleNamespace(**{**members, **override})

    def run_main(self, mv, *, user: bool, device: bool = True, touch: int = 1, sensors: dict | None = None):
        """main() with everything that needs a tablet replaced."""
        device_node = self.write("fastrpc-adsp") if device else self.tmp / "no-device"
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        with (
            mock.patch.object(self.mod, "load_mount_vendor", return_value=mv),
            mock.patch.object(self.mod, "read_boot_device", return_value="1.mmc"),
            mock.patch.object(self.mod, "link_touch_firmware", return_value=touch),
            mock.patch.object(self.mod, "has_user", return_value=user),
            mock.patch.object(self.mod, "import_sensor_files", **(sensors or {})) as sensors,
            mock.patch.object(self.mod, "ADSP", self.tmp / "adsp"),
            mock.patch.object(self.mod, "FASTRPC_DEVICE", device_node),
            mock.patch.object(self.mod.subprocess, "run", run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return self.mod.main(), run, sensors

    def test_without_fastrpc_user_only_touch_is_set_up(self) -> None:
        mv = self.mount_vendor()
        code, run, sensors = self.run_main(mv, user=False)
        self.assertEqual(code, 0)
        run.assert_called_once_with(["modprobe", "ft8203-spi"], check=False)
        sensors.assert_not_called()
        mv.wait_for_super_device.assert_called_once_with("1.mmc", 10)
        self.assertEqual(
            mv.mount_vendor.call_args.kwargs, {"noexec": True, "allow_slot_fallback": False, "partition": "odm"}
        )

    def test_sensor_files_are_imported_when_the_adsp_can_be_used(self) -> None:
        absent = mock.Mock(return_value=None)
        for device, find, wanted in ((True, absent, True), (False, None, True), (False, absent, False)):
            with self.subTest(device=device, wanted=wanted):
                mv = self.mount_vendor(**({"find_unique_part_block_device": find} if find else {}))
                code, _, sensors = self.run_main(mv, user=True, device=device)
                self.assertEqual((code, sensors.called), (0, wanted))

    def test_sensor_files_are_checked_again_when_they_exist(self) -> None:
        (self.tmp / "adsp").mkdir()
        self.assertTrue(self.run_main(self.mount_vendor(), user=True)[2].called)
        code, _, _ = self.run_main(self.mount_vendor(), user=True, sensors={"side_effect": RuntimeError("no dsp")})
        self.assertEqual(code, 1)

    def import_sensors(self, suffix: str = "_a", *, broken: bool = False) -> tuple[bool, list[str]]:
        """import_sensor_files() with the fake partitions dsp<suffix> and persist."""
        mounted = []

        def mount(_mv, partition, mountpoint, _boot_device) -> None:
            mounted.append(partition)
            shutil.copytree(self.tmp / partition, mountpoint)

        def run(command, **_kwargs):
            if command[0] == "umount":
                shutil.rmtree(command[1])
                pathlib.Path(command[1]).mkdir()
            elif command[0] == "chown":  # needs root
                self.assertEqual(command[:3], ["chown", "-R", "fastrpc:fastrpc"])
                if broken:
                    raise subprocess.CalledProcessError(1, command)
            else:
                subprocess.run(command, check=True)

        state, run_dir = self.tmp / "state", self.tmp / "run"
        run_dir.mkdir(exist_ok=True)
        fake = types.SimpleNamespace(run=run, CalledProcessError=subprocess.CalledProcessError)
        try:
            with (
                mock.patch.object(self.mod, "VENDOR", self.tmp / "vendor"),
                mock.patch.object(self.mod, "ADSP", state / "adsp"),
                mock.patch.object(self.mod, "STAMP", state / ".stage-stamp.json"),
                mock.patch.object(self.mod, "RUN", run_dir),
                mock.patch.object(self.mod, "mount_readonly", mount),
                mock.patch.object(self.mod, "subprocess", fake),
            ):
                mv = self.mount_vendor(read_slot_suffix=mock.Mock(return_value=suffix))
                return self.mod.import_sensor_files(mv, "1.mmc"), mounted
        finally:
            self.assertEqual(list(run_dir.iterdir()), [])
            self.assertEqual([p.name for p in state.glob(".adsp-*")], [])

    def slot_sources(self) -> pathlib.Path:
        self.sensor_sources()
        (self.tmp / "dsp").rename(self.tmp / "dsp_a")
        self.write("dsp_b/adsp/skel.so", "new code", 1_600_000_005)
        self.write("dsp_b/adsp/sub/extra.so", "extra", 1_600_000_006)
        return self.tmp / "state/adsp"

    @unittest.skipUnless(os.name == "posix", "needs chmod and a POSIX file system")
    def test_first_import_writes_a_stamp(self) -> None:
        adsp = self.slot_sources()
        self.assertEqual(self.import_sensors(), (True, ["dsp_a", "persist"]))
        self.assertEqual((adsp / "dsp/skel.so").read_text(encoding="ascii"), "code")
        self.assertEqual((adsp / "sensors/registry/accel.cal").read_text(encoding="ascii"), "calibration")
        self.assertEqual((adsp.stat().st_mode & 0o777, (adsp / "dsp/skel.so").stat().st_mode & 0o777), (0o700, 0o600))
        stamp = json.loads((self.tmp / "state/.stage-stamp.json").read_text(encoding="ascii"))
        self.assertEqual(stamp["slot_suffix"], "_a")
        self.assertRegex(stamp["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertEqual({p.name for p in (self.tmp / "state").iterdir()}, {"adsp", ".stage-stamp.json"})

    @unittest.skipUnless(os.name == "posix", "needs chmod and a POSIX file system")
    def test_matching_stamp_skips_the_copy(self) -> None:
        adsp = self.slot_sources()
        self.import_sensors()
        inode = adsp.stat().st_ino
        with mock.patch.object(self.mod, "copy_sensor_files") as copy:
            self.assertFalse(self.import_sensors()[0])
        copy.assert_not_called()
        self.assertEqual(adsp.stat().st_ino, inode)

    @unittest.skipUnless(sys.platform == "linux", "needs renameat2")
    def test_slot_switch_refreshes_the_files_and_keeps_the_registry(self) -> None:
        adsp = self.slot_sources()
        self.import_sensors("_a")
        (adsp / "sensors/registry/accel.cal").write_text("calibrated by the owner", encoding="ascii")
        (adsp / "sensors/registry/new.cal").write_text("made by the ADSP", encoding="ascii")
        (adsp / "sensors/sns_reg_version").write_text("2", encoding="ascii")
        self.write("vendor/etc/sensors/config/gyro.json", "added by an update", 1_700_000_000)

        self.assertEqual(self.import_sensors("_b"), (True, ["dsp_b", "persist"]))
        for path, text in {
            "dsp/skel.so": "new code",
            "dsp/sub/extra.so": "extra",
            "sensors/config/gyro.json": "added by an update",
            "sensors/registry/accel.cal": "calibrated by the owner",
            "sensors/registry/new.cal": "made by the ADSP",
            "sensors/sns_reg_version": "2",
            "socinfo/soc_id": "518\n",
        }.items():
            self.assertEqual((adsp / path).read_text(encoding="ascii"), text, path)
        self.assertFalse(self.import_sensors("_b")[0])
        self.assertTrue(self.import_sensors("_a")[0])
        self.assertEqual((adsp / "dsp/skel.so").read_text(encoding="ascii"), "code")
        self.assertFalse((adsp / "dsp/sub").exists())

    @unittest.skipUnless(sys.platform == "linux", "needs renameat2")
    def test_changed_firmware_or_an_unusable_stamp_refreshes_the_files(self) -> None:
        adsp = self.slot_sources()
        self.import_sensors()
        stamp = self.tmp / "state/.stage-stamp.json"
        for change in (
            lambda: self.write("vendor/etc/sensors/sns_reg_config", "paths", 1_700_000_000),
            lambda: self.write("vendor/etc/sensors/config/accel.json", "longer config", 1_600_000_000),
            lambda: self.write("dsp_a/adsp/skel.so", "patched", 1_600_000_004),
            lambda: self.write("dsp_a/adsp/new.so", "new", 1_600_000_004),
            lambda: stamp.write_text("", encoding="ascii"),
            stamp.unlink,  # tablets that copied the files before there was a stamp
            lambda: shutil.rmtree(adsp / "sensors/registry"),
        ):
            change()
            if not (adsp / "sensors/registry").exists():
                stamp.unlink()
            self.assertTrue(self.import_sensors()[0])
            self.assertFalse(self.import_sensors()[0])
            self.assertEqual((adsp / "sensors/registry/accel.cal").read_text(encoding="ascii"), "calibration")

    @unittest.skipUnless(os.name == "posix", "needs chmod and a POSIX file system")
    def test_failed_refresh_keeps_the_old_files(self) -> None:
        adsp = self.slot_sources()
        self.import_sensors("_a")
        with self.assertRaises(subprocess.CalledProcessError):
            self.import_sensors("_b", broken=True)
        self.assertEqual((adsp / "dsp/skel.so").read_text(encoding="ascii"), "code")
        self.assertFalse(self.import_sensors("_a")[0])

    def test_missing_touch_firmware_is_a_failure(self) -> None:
        code, run, _ = self.run_main(self.mount_vendor(), user=False, touch=0)
        self.assertEqual(code, 1)
        run.assert_not_called()

    def test_partitions_are_mounted_read_only(self) -> None:
        with mock.patch.object(self.mod.subprocess, "run") as run:
            self.mod.mount_readonly(self.mount_vendor(), "persist", self.tmp / "ok", "1.mmc")
            self.assertEqual(run.call_args.args[0][:5], ["mount", "-t", "ext4", "-o", "ro,noload,nosuid,nodev,noexec"])

            run.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "locked read-only"):
                mv = self.mount_vendor(_ensure_block_readonly=mock.Mock(return_value=False))
                self.mod.mount_readonly(mv, "persist", self.tmp / "unlocked", "1.mmc")
            run.assert_not_called()

            with self.assertRaisesRegex(RuntimeError, "not mounted read-only"):
                mv = self.mount_vendor(get_mount_entry=mock.Mock(return_value=("/dev/part", ["rw"])))
                self.mod.mount_readonly(mv, "persist", self.tmp / "writable", "1.mmc")
            self.assertEqual(run.call_args.args[0][0], "umount")


if __name__ == "__main__":
    unittest.main()
