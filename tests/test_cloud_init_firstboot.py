#!/usr/bin/env python3
"""Unit tests for the upgrade-safe cloud-init sysfs EISDIR wrapper."""

from __future__ import annotations

import errno
import importlib.machinery
import importlib.util
import io
import os
import pathlib
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CLOUD_INIT_SHIM_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "cloud-init-lite"
ROOTFS_BUILD_PATH = REPO_ROOT / "rootfs" / "build.sh"


def _load_module(name: str, path: pathlib.Path) -> types.ModuleType:
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hci = _load_module("headless_cloud_init", CLOUD_INIT_SHIM_PATH)


def _make_fake_cloudinit_net(sys_class_net: pathlib.Path) -> types.ModuleType:
    """Build a minimal replica of cloud-init 25.1.4's cloudinit.net module."""
    mod = types.ModuleType("cloudinit.net")

    def read_sys_net(
        devname,
        path,
        translate=None,
        on_enoent=None,
        on_keyerror=None,
        on_einval=None,
    ):
        dev_path = sys_class_net / devname / path
        try:
            if os.name != "posix" and dev_path.is_dir():
                # Windows open() raises EACCES on directories; Linux raises EISDIR.
                raise IsADirectoryError(errno.EISDIR, "Is a directory", str(dev_path))
            contents = dev_path.read_text(encoding="utf-8")
        except OSError as exc:
            e_errno = getattr(exc, "errno", None)
            if e_errno in (errno.ENOENT, errno.ENOTDIR):
                if on_enoent is not None:
                    return on_enoent(exc)
            if e_errno in (errno.EINVAL,):
                if on_einval is not None:
                    return on_einval(exc)
            raise
        contents = contents.strip()
        if translate is None:
            return contents
        try:
            return translate[contents]
        except KeyError as exc:
            if on_keyerror is not None:
                return on_keyerror(exc)
            raise

    def read_sys_net_safe(iface, field, translate=None):
        def on_excp_false(_e):
            return False

        return mod.read_sys_net(
            iface,
            field,
            on_keyerror=on_excp_false,
            on_enoent=on_excp_false,
            on_einval=on_excp_false,
            translate=translate,
        )

    def device_devid(devname):
        dev_id = mod.read_sys_net_safe(devname, "device/device")
        if dev_id is False:
            return None
        return dev_id

    mod.read_sys_net = read_sys_net
    mod.read_sys_net_safe = read_sys_net_safe
    mod.device_devid = device_devid
    return mod


class TestCloudInitEisdirShim(unittest.TestCase):
    def test_wpan0_directory_at_device_device_recovers_after_patch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sys_net = pathlib.Path(td)
            # Stacked non-PCI netdev (like wpan0 -> phy0 -> spi10.0): device/device is a directory.
            (sys_net / "wpan0" / "device" / "device").mkdir(parents=True)
            # PCI-style netdev: device/device is a regular text file containing the hex device ID.
            (sys_net / "eth0" / "device").mkdir(parents=True)
            (sys_net / "eth0" / "device" / "device").write_text("0x1234\n", encoding="utf-8")

            fake_net = _make_fake_cloudinit_net(sys_net)
            with self.assertRaises(IsADirectoryError):
                fake_net.device_devid("wpan0")

            self.assertTrue(hci.install_eisdir_patch(net_module=fake_net))
            self.assertIsNone(fake_net.device_devid("wpan0"))
            self.assertEqual(fake_net.device_devid("eth0"), "0x1234")
            self.assertIsNone(fake_net.device_devid("missing0"))

    def test_on_enoent_keyword_positional_default_and_varargs(self) -> None:
        def raises_eisdir(devname, path, translate=None, on_enoent=None, on_keyerror=None, on_einval=None):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", f"/sys/class/net/{devname}/{path}")

        wrapped = hci.wrap_read_sys_net(raises_eisdir)
        self.assertEqual(wrapped("wpan0", "device/device", on_enoent=lambda e: ("kw", e.errno)), ("kw", errno.EISDIR))
        self.assertEqual(wrapped("wpan0", "device/device", None, lambda e: ("pos", e.errno)), ("pos", errno.EISDIR))
        with self.assertRaises(IsADirectoryError):
            wrapped("wpan0", "device/device")

        def kwonly_default(devname, path, *, on_enoent=lambda _e: "default-sentinel"):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", f"{devname}/{path}")

        wrapped_kwonly = hci.wrap_read_sys_net(kwonly_default)
        self.assertEqual(wrapped_kwonly("wpan0", "device/device"), "default-sentinel")
        with self.assertRaises(IsADirectoryError):
            wrapped_kwonly("wpan0", "device/device", on_enoent=None)

        def varargs_fn(*args, **kwargs):
            raise IsADirectoryError(errno.EISDIR, "Is a directory")

        wrapped_var = hci.wrap_read_sys_net(varargs_fn)
        self.assertEqual(wrapped_var("wpan0", "device/device", None, lambda _e: "var-pos"), "var-pos")
        self.assertEqual(wrapped_var("wpan0", "device/device", on_enoent=lambda _e: "var-kw"), "var-kw")

    def test_isadirectoryerror_without_errno_and_oserror_eisdir(self) -> None:
        def raises_custom_isadir(dev, path, translate=None, on_enoent=None):
            raise IsADirectoryError("custom without errno")

        def raises_oserror_eisdir(dev, path, translate=None, on_enoent=None):
            raise OSError(errno.EISDIR, "Is a directory")

        self.assertEqual(hci.wrap_read_sys_net(raises_custom_isadir)("wpan0", "device/device", on_enoent=lambda _e: "ok1"), "ok1")
        self.assertEqual(hci.wrap_read_sys_net(raises_oserror_eisdir)("wpan0", "device/device", on_enoent=lambda _e: "ok2"), "ok2")

    def test_eisdir_raised_inside_any_callback_is_never_routed_to_on_enoent(self) -> None:
        enoent_calls = 0

        def fail_eisdir(tag: str):
            def _cb(_exc):
                raise IsADirectoryError(errno.EISDIR, f"{tag} callback failed")

            return _cb

        def record_enoent(_exc):
            nonlocal enoent_calls
            enoent_calls += 1
            return "must-not-return"

        # 1. on_enoent itself raising EISDIR (keyword & positional)
        def orig_enoent(devname, path, translate=None, on_enoent=None, on_keyerror=None, on_einval=None):
            err = FileNotFoundError(errno.ENOENT, "No such file", f"{devname}/{path}")
            if on_enoent is not None:
                return on_enoent(err)
            raise err

        wrapped_enoent = hci.wrap_read_sys_net(orig_enoent)
        calls = 0

        def flaky_enoent(_exc):
            nonlocal calls
            calls += 1
            raise IsADirectoryError(errno.EISDIR, "on_enoent callback failed")

        with self.assertRaisesRegex(IsADirectoryError, "on_enoent callback failed"):
            wrapped_enoent("wpan0", "device/device", on_enoent=flaky_enoent)
        self.assertEqual(calls, 1)

        calls = 0
        with self.assertRaisesRegex(IsADirectoryError, "on_enoent callback failed"):
            wrapped_enoent("wpan0", "device/device", None, flaky_enoent)
        self.assertEqual(calls, 1)

        # 2. on_einval raising EISDIR (keyword & positional) must NOT invoke on_enoent
        def orig_einval(devname, path, translate=None, on_enoent=None, on_keyerror=None, on_einval=None):
            err = OSError(errno.EINVAL, "Invalid argument")
            if on_einval is not None:
                return on_einval(err)
            raise err

        wrapped_einval = hci.wrap_read_sys_net(orig_einval)
        with self.assertRaisesRegex(IsADirectoryError, "on_einval callback failed"):
            wrapped_einval("wpan0", "carrier", on_enoent=record_enoent, on_einval=fail_eisdir("on_einval"))
        self.assertEqual(enoent_calls, 0)

        with self.assertRaisesRegex(IsADirectoryError, "on_einval callback failed"):
            wrapped_einval("wpan0", "carrier", None, record_enoent, None, fail_eisdir("on_einval"))
        self.assertEqual(enoent_calls, 0)

        # 3. on_keyerror raising EISDIR (keyword & positional) must NOT invoke on_enoent
        def orig_keyerror(devname, path, translate=None, on_enoent=None, on_keyerror=None, on_einval=None):
            err = KeyError("unknown")
            if on_keyerror is not None:
                return on_keyerror(err)
            raise err

        wrapped_keyerr = hci.wrap_read_sys_net(orig_keyerror)
        with self.assertRaisesRegex(IsADirectoryError, "on_keyerror callback failed"):
            wrapped_keyerr("wpan0", "operstate", {"up": True}, record_enoent, fail_eisdir("on_keyerror"))
        self.assertEqual(enoent_calls, 0)

        with self.assertRaisesRegex(IsADirectoryError, "on_keyerror callback failed"):
            wrapped_keyerr(
                "wpan0",
                "operstate",
                translate={"up": True},
                on_enoent=record_enoent,
                on_keyerror=fail_eisdir("on_keyerror"),
            )
        self.assertEqual(enoent_calls, 0)

        # 4. Omitted positional-only callback defaults raising EISDIR must NOT invoke on_enoent
        def orig_posonly_keyerr(
            devname,
            path,
            translate=None,
            on_enoent=None,
            on_keyerror=fail_eisdir("posonly_default_keyerror"),
            on_einval=fail_eisdir("posonly_default_einval"),
            /,
        ):
            if path == "operstate":
                return on_keyerror(KeyError("unknown"))
            return on_einval(OSError(errno.EINVAL, "Invalid argument"))

        wrapped_posonly = hci.wrap_read_sys_net(orig_posonly_keyerr)
        with self.assertRaisesRegex(IsADirectoryError, "posonly_default_keyerror callback failed"):
            wrapped_posonly("wpan0", "operstate", None, record_enoent)
        self.assertEqual(enoent_calls, 0)

        with self.assertRaisesRegex(IsADirectoryError, "posonly_default_einval callback failed"):
            wrapped_posonly("wpan0", "carrier", None, record_enoent)
        self.assertEqual(enoent_calls, 0)

    def test_non_eisdir_errors_are_not_swallowed(self) -> None:
        for exc_factory in (
            lambda: PermissionError(errno.EACCES, "Permission denied"),
            lambda: OSError(errno.EIO, "Input/output error"),
            lambda: ValueError("unexpected"),
        ):
            def failing(dev, path, translate=None, on_enoent=None, _f=exc_factory):
                raise _f()

            wrapped = hci.wrap_read_sys_net(failing)
            with self.assertRaises(type(exc_factory())):
                wrapped("wpan0", "device/device", on_enoent=lambda _e: "must-not-run")

    def test_future_cloud_init_already_handling_eisdir_works_transparently(self) -> None:
        calls = 0

        def already_fixed(dev, path, translate=None, on_enoent=None):
            if on_enoent is not None:
                return on_enoent(IsADirectoryError(errno.EISDIR, "Is a directory"))
            raise IsADirectoryError(errno.EISDIR, "Is a directory")

        def cb(_e):
            nonlocal calls
            calls += 1
            return "upstream-handled"

        wrapped = hci.wrap_read_sys_net(already_fixed)
        self.assertEqual(wrapped("wpan0", "device/device", on_enoent=cb), "upstream-handled")
        self.assertEqual(calls, 1)

    def test_idempotent_patch_and_submodule_alias_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_net = _make_fake_cloudinit_net(pathlib.Path(td))
            orig_fn = fake_net.read_sys_net

            fake_sub = types.ModuleType("cloudinit.fake_submod")
            fake_sub.read_sys_net = orig_fn
            other_mod = types.ModuleType("unrelated_mod")
            other_mod.read_sys_net = orig_fn

            with mock.patch.dict(sys.modules, {"cloudinit.fake_submod": fake_sub, "unrelated_mod": other_mod}):
                self.assertTrue(hci.install_eisdir_patch(net_module=fake_net))
                first_wrapped = fake_net.read_sys_net
                self.assertIsNot(first_wrapped, orig_fn)
                self.assertIs(fake_sub.read_sys_net, first_wrapped)
                self.assertIs(other_mod.read_sys_net, orig_fn)

                self.assertTrue(hci.install_eisdir_patch(net_module=fake_net))
                self.assertIs(fake_net.read_sys_net, first_wrapped)

    def test_missing_cloudinit_or_read_sys_net_warns_and_returns_false(self) -> None:
        empty_mod = types.ModuleType("cloudinit.net")
        buf = io.StringIO()
        with redirect_stderr(buf):
            self.assertFalse(hci.install_eisdir_patch(net_module=empty_mod))
        self.assertIn("read_sys_net not found", buf.getvalue())

        buf = io.StringIO()
        with (
            redirect_stderr(buf),
            mock.patch.object(hci.importlib, "import_module", side_effect=ImportError("no cloudinit")),
        ):
            self.assertFalse(hci.install_eisdir_patch())
        self.assertIn("could not import cloudinit.net", buf.getvalue())

    def test_run_cloud_init_patches_before_exec_sets_vendor_sys_path_and_propagates_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sys_net = root / "sys_net"
            (sys_net / "wpan0" / "device" / "device").mkdir(parents=True)
            fake_net = _make_fake_cloudinit_net(sys_net)

            vendor_bin = root / "vendor_bin"
            vendor_bin.mkdir()
            (vendor_bin / "vendor_sibling_helper.py").write_text("TOKEN = 'sibling-ok'\n", encoding="utf-8")

            script = vendor_bin / "fake-cloud-init"
            script.write_text(
                "import os, sys\n"
                "import cloudinit.net as cn\n"
                "import vendor_sibling_helper\n"
                "assert vendor_sibling_helper.TOKEN == 'sibling-ok'\n"
                "assert os.path.realpath(sys.path[0]) == os.path.realpath(os.path.dirname(__file__)), sys.path[0]\n"
                "assert cn.device_devid('wpan0') is None, 'EISDIR patch not active'\n"
                "assert sys.argv[0] == __file__, f'unexpected argv[0]: {sys.argv[0]}'\n"
                "mode = sys.argv[1]\n"
                "if mode == 'ok': sys.exit(0)\n"
                "if mode == 'none': sys.exit(None)\n"
                "if mode == 'fail': sys.exit(2)\n"
                "if mode == 'msg': sys.exit('boom-msg')\n"
                "if mode == 'fallthrough': pass\n",
                encoding="utf-8",
            )

            saved_argv = list(sys.argv)
            saved_sys_path = list(sys.path)
            wrapper_dir = os.path.dirname(os.path.realpath(str(CLOUD_INIT_SHIM_PATH)))
            fake_pkg = types.ModuleType("cloudinit")
            fake_pkg.net = fake_net
            try:
                sys.path.insert(0, wrapper_dir)
                expected_restored_path = list(sys.path)
                with mock.patch.dict(sys.modules, {"cloudinit": fake_pkg, "cloudinit.net": fake_net}):
                    self.assertEqual(hci.run_cloud_init(argv=["ok"], cloud_init_bin=str(script)), 0)
                    self.assertEqual(hci.run_cloud_init(argv=["none"], cloud_init_bin=str(script)), 0)
                    self.assertEqual(hci.run_cloud_init(argv=["fail"], cloud_init_bin=str(script)), 2)
                    self.assertEqual(hci.run_cloud_init(argv=["fallthrough"], cloud_init_bin=str(script)), 0)

                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = hci.run_cloud_init(argv=["msg"], cloud_init_bin=str(script))
                    self.assertEqual(rc, 1)
                    self.assertIn("boom-msg", err.getvalue())

                self.assertEqual(sys.argv, saved_argv)
                self.assertEqual(sys.path, expected_restored_path)
            finally:
                sys.path[:] = saved_sys_path
                sys.modules.pop("vendor_sibling_helper", None)

    def test_run_cloud_init_patches_sibling_cloudinit_package_on_vendor_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor_bin = root / "vendor_bin"
            sibling_pkg = vendor_bin / "cloudinit"
            sibling_net_pkg = sibling_pkg / "net"
            sibling_net_pkg.mkdir(parents=True)
            (sibling_pkg / "__init__.py").write_text("", encoding="utf-8")
            (sibling_net_pkg / "__init__.py").write_text(
                "import errno\n"
                "def read_sys_net(devname, path, translate=None, on_enoent=None, on_keyerror=None, on_einval=None):\n"
                "    raise IsADirectoryError(errno.EISDIR, 'Is a directory', f'/sys/class/net/{devname}/{path}')\n"
                "def read_sys_net_safe(iface, field, translate=None):\n"
                "    return read_sys_net(iface, field, translate=translate, on_enoent=lambda _e: False)\n"
                "def device_devid(devname):\n"
                "    val = read_sys_net_safe(devname, 'device/device')\n"
                "    return None if val is False else val\n",
                encoding="utf-8",
            )
            script = vendor_bin / "cloud-init"
            script.write_text(
                "import os, sys\n"
                "import cloudinit.net as cn\n"
                "assert os.path.realpath(cn.__file__).startswith(os.path.realpath(os.path.dirname(__file__))), cn.__file__\n"
                "assert cn.device_devid('wpan0') is None, 'sibling cloudinit.net was not patched'\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )

            saved_mods = {
                k: sys.modules.pop(k)
                for k in list(sys.modules)
                if k == "cloudinit" or k.startswith("cloudinit.")
            }
            saved_sys_path = list(sys.path)
            try:
                rc = hci.run_cloud_init(argv=["--version"], cloud_init_bin=str(script))
                self.assertEqual(rc, 0)
                self.assertEqual(sys.path, saved_sys_path)
            finally:
                for k in list(sys.modules):
                    if k == "cloudinit" or k.startswith("cloudinit."):
                        sys.modules.pop(k, None)
                sys.modules.update(saved_mods)
                sys.path[:] = saved_sys_path

    def test_run_cloud_init_refuses_recursion_and_execs_elf_binary(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "recursive"):
            hci.run_cloud_init(argv=["--version"], cloud_init_bin=str(CLOUD_INIT_SHIM_PATH))

        with tempfile.TemporaryDirectory() as td:
            elf = pathlib.Path(td) / "cloud-init-elf"
            elf.write_bytes(b"\x7fELF\x02\x01\x01\x00")
            with mock.patch.object(hci.os, "execv", side_effect=SystemExit(0)) as mock_execv:
                with self.assertRaises(SystemExit):
                    hci.run_cloud_init(argv=["--all-stages"], cloud_init_bin=str(elf))
                mock_execv.assert_called_once_with(str(elf), [str(elf), "--all-stages"])

            # Verify Debian dpkg-divert fallback (/usr/bin/cloud-init -> cloud-init-lite + /usr/bin/cloud-init.distrib)
            divert_link = pathlib.Path(td) / "cloud-init"
            divert_link.symlink_to(CLOUD_INIT_SHIM_PATH)
            distrib = pathlib.Path(td) / "cloud-init.distrib"
            distrib.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
            with (
                mock.patch.object(hci, "CLOUD_INIT_BIN", str(divert_link)),
                mock.patch.object(hci, "CLOUD_INIT_DISTRIB_BIN", str(distrib)),
            ):
                self.assertEqual(hci.run_cloud_init(argv=["--version"], cloud_init_bin=str(divert_link)), 0)


class TestCloudInitFirstBootPackaging(unittest.TestCase):
    def test_systemd_dropins_and_script_are_lf_and_properly_wired(self) -> None:
        main_dropin = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system" / "cloud-init-main.service.d" / "10-headless-eisdir.conf"
        )
        hotplug_dropin = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system" / "cloud-init-hotplugd.service.d" / "10-headless-eisdir.conf"
        )

        for path in (CLOUD_INIT_SHIM_PATH, main_dropin, hotplug_dropin):
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"{path} must use Unix LF line endings")

        self.assertTrue(CLOUD_INIT_SHIM_PATH.read_text(encoding="utf-8").startswith("#!/usr/bin/python3\n"))

        main_txt = main_dropin.read_text(encoding="utf-8")
        self.assertIn("ExecStart=\n", main_txt)
        self.assertIn("ExecStart=/usr/bin/python3 /usr/local/sbin/cloud-init-lite --all-stages", main_txt)

        hotplug_txt = hotplug_dropin.read_text(encoding="utf-8")
        self.assertIn("ExecStart=\n", hotplug_txt)
        self.assertIn("read args <&3", hotplug_txt)
        self.assertIn("/usr/local/sbin/cloud-init-lite devel hotplug-hook $args", hotplug_txt)

        sys_deb_txt = (REPO_ROOT / "packages" / "system" / "build-deb.sh").read_text(encoding="utf-8")
        self.assertIn("dpkg-divert", sys_deb_txt)
        self.assertIn("ln -sf /usr/sbin/cloud-init-lite /usr/bin/cloud-init", sys_deb_txt)

        arch_build_txt = (REPO_ROOT / "rootfs" / "arch" / "build.sh").read_text(encoding="utf-8")
        self.assertIn("/usr/bin/cloud-init-lite", arch_build_txt)
        arch_mig_txt = (REPO_ROOT / "packages" / "migrate" / "headless_pacman_migrate.py").read_text(encoding="utf-8")
        self.assertIn('"/usr/local/bin/cloud-init", "/usr/bin/cloud-init-lite"', arch_mig_txt)

        nocloud_cfg = REPO_ROOT / "rootfs" / "overlay" / "etc" / "cloud" / "cloud.cfg.d" / "90-headless-nocloud.cfg"
        self.assertNotIn(b"\r", nocloud_cfg.read_bytes())
        nocloud_txt = nocloud_cfg.read_text(encoding="utf-8")
        self.assertIn("datasource_list: [ NoCloud, None ]", nocloud_txt)
        self.assertIn("resize_rootfs: false", nocloud_txt)

        usb_role_unit = REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system" / "usb-role.service"
        self.assertNotIn(b"\r", usb_role_unit.read_bytes())
        usb_role_txt = usb_role_unit.read_text(encoding="utf-8")
        self.assertIn("After=sys-kernel-config.mount mount-vendor.service firstboot-setup.service", usb_role_txt)

    def test_gitattributes_pins_lf_for_extensionless_overlay_scripts(self) -> None:
        gitattr = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("rootfs/overlay/usr/local/bin/* text eol=lf", gitattr)
        self.assertIn("rootfs/overlay/usr/local/sbin/* text eol=lf", gitattr)
        for sub in ("bin", "sbin"):
            d = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / sub
            scripts = sorted(p for p in d.iterdir() if p.is_file())
            self.assertGreater(len(scripts), 0)
            for script in scripts:
                self.assertNotIn(b"\r", script.read_bytes(), f"{script} must use Unix LF line endings")


if __name__ == "__main__":
    unittest.main()
