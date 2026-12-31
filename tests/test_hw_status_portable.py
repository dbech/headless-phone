#!/usr/bin/env python3
"""Unit tests for portable hw-status probes (Sony Xperia 1 IV pdx223 / SM8450 & GS101)."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._helpers import load_script_module, write_xun_power_supply_sysfs

hw_status = load_script_module(
    REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "hw-status",
    "headless_hw_status_portable",
)


class TestHwStatusPortable(unittest.TestCase):
    def test_pdx223_full_sm8450_portable_subsystems(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "pdx223"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                'DEVICE_CODENAME="pdx223"\n'
                'DEVICE_NAME="Sony Xperia 1 IV"\n'
                'DEVICE_SOC="sm8450"\n'
                'KERNEL_BACKEND="mainline"\n',
                encoding="utf-8",
            )

            # Base devices
            (root / "dev" / "dri").mkdir(parents=True)
            (root / "dev" / "kvm").write_text("")
            (root / "dev" / "hwrng").write_text("")
            (root / "dev" / "dri" / "renderD128").write_text("")
            (root / "dev" / "fastrpc-adsp").write_text("")
            (root / "dev" / "fastrpc-cdsp").write_text("")

            (root / "sys" / "class" / "net" / "wlan0").mkdir(parents=True)
            (root / "sys" / "class" / "bluetooth" / "hci0").mkdir(parents=True)
            (root / "sys" / "class" / "udc" / "a600000.usb").mkdir(parents=True)
            (root / "sys" / "class" / "typec" / "port0").mkdir(parents=True)

            v0 = root / "sys" / "class" / "video4linux" / "video32"
            v0.mkdir(parents=True)
            (v0 / "name").write_text("qcom-iris-decoder\n")

            (root / "proc" / "asound").mkdir(parents=True)
            (root / "proc" / "asound" / "cards").write_text(
                " 0 [SonyXperia1IV  ]: sm8450 - Sony-Xperia-1-IV\n",
                encoding="utf-8",
            )

            # Battery + Wireless power_supply
            bat = root / "sys" / "class" / "power_supply" / "qcom-battmgr-bat"
            bat.mkdir(parents=True)
            (bat / "type").write_text("Battery\n")
            (bat / "capacity").write_text("74\n")
            (bat / "status").write_text("Discharging\n")

            wls = root / "sys" / "class" / "power_supply" / "qcom-battmgr-wls"
            wls.mkdir(parents=True)
            (wls / "type").write_text("Wireless\n")
            (wls / "online").write_text("0\n")

            # Multiple physical button input devices (event0, event1, event2)
            for ev_name, label in (
                ("event0", "pmic_pwrkey"),
                ("event1", "pmic_resin"),
                ("event2", "gpio-keys"),
                ("event3", "sec_touchscreen"),
            ):
                d = root / "sys" / "class" / "input" / ev_name / "device"
                d.mkdir(parents=True)
                (d / "name").write_text(f"{label}\n")

            # NFC (nxp-nci_i2c at /sys/class/nfc/nfc0)
            nfc_i2c = root / "sys" / "devices" / "4-0028"
            nfc_drv = root / "sys" / "bus" / "i2c" / "drivers" / "nxp-nci_i2c"
            nfc_i2c.mkdir(parents=True)
            nfc_drv.mkdir(parents=True)
            (nfc_i2c / "driver").symlink_to(nfc_drv)
            nfc0 = root / "sys" / "class" / "nfc" / "nfc0"
            nfc0.mkdir(parents=True)
            (nfc0 / "device").symlink_to(nfc_i2c)

            # Flash torch + multicolor RGB status LEDs
            wf = root / "sys" / "class" / "leds" / "white:flash"
            wf.mkdir(parents=True)
            (wf / "brightness").write_text("0\n")
            rgb = root / "sys" / "class" / "leds" / "rgb:status"
            rgb.mkdir(parents=True)
            (rgb / "brightness").write_text("0\n")
            (rgb / "multi_intensity").write_text("0 0 0\n")

            # microSD SDHCI host
            mmc0 = root / "sys" / "class" / "mmc_host" / "mmc0"
            mmc0.mkdir(parents=True)

            # Remoteproc DSPs (adsp/cdsp/slpi running, modem/mpss offline with staged fw + IPA bound)
            for idx, (rname, rstate) in enumerate(
                [("adsp", "running"), ("cdsp", "running"), ("slpi", "running"), ("mpss", "offline")]
            ):
                rp = root / "sys" / "class" / "remoteproc" / f"remoteproc{idx}"
                rp.mkdir(parents=True)
                (rp / "name").write_text(f"{rname}\n")
                (rp / "state").write_text(f"{rstate}\n")
                if rname == "mpss":
                    (rp / "firmware").write_text("qcom/sm8450/Sony/nagara/modem.mbn\n")
            modem_fw = root / "lib" / "firmware" / "updates" / "qcom" / "sm8450" / "Sony" / "nagara" / "modem.mbn"
            modem_fw.parent.mkdir(parents=True)
            modem_fw.write_bytes(b"\x7fELF")
            (root / "sys" / "bus" / "platform" / "drivers" / "ipa" / "3f40000.ipa").mkdir(parents=True)

            rep = hw_status.collect_hardware_status(root)
            self.assertEqual(rep["device"]["codename"], "pdx223")
            self.assertEqual(rep["device"]["soc"], "sm8450")
            self.assertEqual(rep["total_count"], 18)

            subs = rep["subsystems"]
            self.assertTrue(subs["nfc"]["ready"])
            self.assertIn("nfc0", subs["nfc"]["detail"])
            self.assertIn("nxp-nci_i2c", subs["nfc"]["detail"])

            self.assertTrue(subs["torch_leds"]["ready"])
            self.assertIn("white:flash", subs["torch_leds"]["detail"])
            self.assertIn("rgb:status", subs["torch_leds"]["detail"])

            self.assertTrue(subs["microsd"]["ready"])
            self.assertIn("mmc0", subs["microsd"]["detail"])

            self.assertTrue(subs["remoteproc_dsp"]["ready"])
            self.assertIn("adsp=running", subs["remoteproc_dsp"]["detail"])
            self.assertIn("cdsp=running", subs["remoteproc_dsp"]["detail"])
            self.assertIn("mpss=offline", subs["remoteproc_dsp"]["detail"])
            self.assertIn("2 fastrpc", subs["remoteproc_dsp"]["detail"])

            self.assertTrue(subs["gnss"]["ready"])
            self.assertIn("QMI LOC", subs["gnss"]["detail"])
            self.assertIn("ipa bound", subs["gnss"]["detail"])

            # Without IPA bound, offline MPSS reports gnss ready=False honestly
            (root / "sys" / "bus" / "platform" / "drivers" / "ipa" / "3f40000.ipa").rmdir()
            rep_no_ipa = hw_status.collect_hardware_status(root)
            self.assertFalse(rep_no_ipa["subsystems"]["gnss"]["ready"])
            self.assertIn("ipa driver unbound", rep_no_ipa["subsystems"]["gnss"]["detail"])

            self.assertTrue(subs["wireless_power"]["ready"])
            self.assertIn("qcom-battmgr-wls", subs["wireless_power"]["detail"])
            self.assertIn("idle", subs["wireless_power"]["detail"])

            self.assertTrue(subs["buttons"]["ready"])
            self.assertIn("pmic_pwrkey (/dev/input/event0)", subs["buttons"]["detail"])
            self.assertIn("pmic_resin (/dev/input/event1)", subs["buttons"]["detail"])
            self.assertIn("gpio-keys (/dev/input/event2)", subs["buttons"]["detail"])
            self.assertNotIn("sec_touchscreen", subs["buttons"]["detail"])

            # Card inserted under mmc0 and wireless online=1 update details cleanly
            (mmc0 / "mmc0:aaaa").mkdir()
            (wls / "online").write_text("1\n")
            rep2 = hw_status.collect_hardware_status(root)
            self.assertIn("card present", rep2["subsystems"]["microsd"]["detail"])
            self.assertIn("online", rep2["subsystems"]["wireless_power"]["detail"])

    def test_remoteproc_offline_without_fastrpc_marks_not_ready_and_gs101_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # All remoteproc offline + no fastrpc -> remoteproc_dsp present with ready=False
            root = pathlib.Path(td) / "offline_dsp"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=pdx223\nDEVICE_SOC=sm8450\n",
                encoding="utf-8",
            )
            rp0 = root / "sys" / "class" / "remoteproc" / "remoteproc0"
            rp0.mkdir(parents=True)
            (rp0 / "name").write_text("adsp\n")
            (rp0 / "state").write_text("offline\n")

            rep = hw_status.collect_hardware_status(root)
            self.assertIn("remoteproc_dsp", rep["subsystems"])
            self.assertFalse(rep["subsystems"]["remoteproc_dsp"]["ready"])
            self.assertEqual(rep["subsystems"]["remoteproc_dsp"]["detail"], "adsp=offline")

            # GS101 matrix remains exact 22 subsystems without 'device' key
            gs_root = pathlib.Path(td) / "gs101"
            (gs_root / "dev").mkdir(parents=True)
            gs_rep = hw_status.collect_hardware_status(gs_root)
            self.assertEqual(set(gs_rep.keys()), {"ready_count", "total_count", "subsystems"})
            self.assertEqual(gs_rep["total_count"], 22)

    def test_microsd_excludes_non_removable_emmc_and_sdio_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "mixed_mmc"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=pdx223\nDEVICE_SOC=sm8450\n",
                encoding="utf-8",
            )
            mmc_base = root / "sys" / "class" / "mmc_host"

            # mmc0: non-removable eMMC via DT of_node/non-removable
            (mmc_base / "mmc0" / "device" / "of_node").mkdir(parents=True)
            (mmc_base / "mmc0" / "device" / "of_node" / "non-removable").write_bytes(b"")

            # mmc1: SDIO Wi-Fi card
            (mmc_base / "mmc1" / "mmc1:0001").mkdir(parents=True)
            (mmc_base / "mmc1" / "mmc1:0001" / "type").write_text("SDIO\n", encoding="utf-8")

            # mmc2: eMMC identified by card type == MMC
            (mmc_base / "mmc2" / "mmc2:0001").mkdir(parents=True)
            (mmc_base / "mmc2" / "mmc2:0001" / "type").write_text("MMC\n", encoding="utf-8")

            # With only non-removable / SDIO / eMMC hosts, microsd must NOT appear
            rep_no_sd = hw_status.collect_hardware_status(root)
            self.assertNotIn("microsd", rep_no_sd["subsystems"])

            # Add removable microSD SDHCI host (e.g. pdx223 8804000.mmc)
            (mmc_base / "mmc3" / "device" / "of_node").mkdir(parents=True)
            rep_empty_sd = hw_status.collect_hardware_status(root)
            self.assertIn("microsd", rep_empty_sd["subsystems"])
            self.assertEqual(rep_empty_sd["subsystems"]["microsd"]["detail"], "mmc3 (SDHCI)")

            # Insert an SD card into mmc3
            (mmc_base / "mmc3" / "mmc3:aaaa").mkdir(parents=True)
            (mmc_base / "mmc3" / "mmc3:aaaa" / "type").write_text("SD\n", encoding="utf-8")
            rep_sd_card = hw_status.collect_hardware_status(root)
            self.assertEqual(rep_sd_card["subsystems"]["microsd"]["detail"], "mmc3 (card present)")

    def test_remoteproc_compatible_read_bytes_none_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "qcom_none_compat"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=pdx223\nDEVICE_SOC=sm8450\n",
                encoding="utf-8",
            )
            rp0 = root / "sys" / "class" / "remoteproc" / "remoteproc0"
            (rp0 / "device" / "of_node").mkdir(parents=True)
            (rp0 / "name").write_text("4080000.remoteproc\n", encoding="utf-8")
            (rp0 / "state").write_text("offline\n", encoding="utf-8")
            (rp0 / "firmware").write_text("qcom/sm8450/sony/pdx223/modem.mbn\n", encoding="utf-8")
            compat_file = rp0 / "device" / "of_node" / "compatible"
            compat_file.write_bytes(b"qcom,sm8450-mpss-pas\x00")

            orig_read_bytes = pathlib.Path.read_bytes

            def _none_for_compat(self_path: pathlib.Path) -> bytes:
                if self_path == compat_file:
                    return None  # type: ignore[return-value]
                return orig_read_bytes(self_path)

            with mock.patch.object(pathlib.Path, "read_bytes", _none_for_compat):
                rep = hw_status.collect_hardware_status(root)
            self.assertIn("remoteproc_dsp", rep["subsystems"])
            self.assertIn("gnss", rep["subsystems"])
            self.assertIn("Qualcomm MPSS QMI LOC", rep["subsystems"]["gnss"]["detail"])

    def test_flame_sm8150_st54j_nfc_and_portable_subsystems(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "flame"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                'DEVICE_CODENAME="flame"\n'
                'DEVICE_NAME="Google Pixel 4"\n'
                'DEVICE_SOC="sm8150"\n'
                'KERNEL_BACKEND="mainline"\n',
                encoding="utf-8",
            )
            (root / "proc" / "device-tree").mkdir(parents=True)
            (root / "proc" / "device-tree" / "compatible").write_bytes(b"google,flame\x00qcom,sm8150\x00")
            (root / "dev").mkdir(parents=True)
            (root / "dev" / "i2c-1").write_text("")
            (root / "dev" / "gpiochip3").write_text("")

            i2c_real = root / "sys" / "devices" / "platform" / "soc@0" / "a84000.i2c" / "i2c-1"
            i2c_real.mkdir(parents=True)
            (root / "sys" / "bus" / "i2c" / "devices").mkdir(parents=True)
            (root / "sys" / "bus" / "i2c" / "devices" / "i2c-1").symlink_to(i2c_real)
            gpio_real = root / "sys" / "devices" / "platform" / "soc@0" / "3100000.pinctrl" / "gpiochip3"
            gpio_real.mkdir(parents=True)
            (root / "sys" / "bus" / "gpio" / "devices").mkdir(parents=True)
            (root / "sys" / "bus" / "gpio" / "devices" / "gpiochip3").symlink_to(gpio_real)

            rep = hw_status.collect_hardware_status(root)
            self.assertEqual(rep["device"]["codename"], "flame")
            self.assertIn("nfc", rep["subsystems"])
            self.assertTrue(rep["subsystems"]["nfc"]["ready"])
            self.assertIn("ST54J NCI 2.0", rep["subsystems"]["nfc"]["detail"])
            self.assertIn("/dev/i2c-1@0x08", rep["subsystems"]["nfc"]["detail"])

            # /dev/hwrng without an active driver (rng_current == "none") must report ready=False
            (root / "dev" / "hwrng").write_text("")
            rng_dir = root / "sys" / "class" / "misc" / "hw_random"
            rng_dir.mkdir(parents=True)
            (rng_dir / "rng_current").write_text("none\n", encoding="utf-8")
            rep_no_rng = hw_status.collect_hardware_status(root)
            self.assertFalse(rep_no_rng["subsystems"]["hwrng"]["ready"])
            self.assertIn("no hardware RNG driver", rep_no_rng["subsystems"]["hwrng"]["detail"])

            (rng_dir / "rng_current").write_text("qcom-rng\n", encoding="utf-8")
            rep_rng = hw_status.collect_hardware_status(root)
            self.assertTrue(rep_rng["subsystems"]["hwrng"]["ready"])
            self.assertIn("qcom-rng", rep_rng["subsystems"]["hwrng"]["detail"])


    def test_xun_bq27421_battery_and_bq25890_charger_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "xun"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                'DEVICE_CODENAME="xun"\n'
                'DEVICE_NAME="Xiaomi Redmi Pad SE"\n'
                'DEVICE_SOC="sm6225"\n'
                'KERNEL_BACKEND="mainline"\n',
                encoding="utf-8",
            )
            write_xun_power_supply_sysfs(root / "sys")

            rep = hw_status.collect_hardware_status(root)
            self.assertEqual(rep["device"]["codename"], "xun")
            self.assertEqual(rep["device"]["soc"], "sm6225")
            battery = rep["subsystems"]["battery"]
            self.assertTrue(battery["ready"])
            self.assertEqual(battery["detail"], "bq27421-0 (62%, Charging)")
            self.assertNotIn("bq25890", battery["detail"])

    def test_bug274_bug275_lga_hwrng_rng_current_and_bt_uart_dev_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "rango"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                'DEVICE_CODENAME="rango"\nDEVICE_SOC="lga"\nKERNEL_BACKEND="grapheneos-6.18"\n',
                encoding="utf-8",
            )
            (root / "dev").mkdir(parents=True)
            (root / "dev" / "hwrng").write_text("", encoding="utf-8")
            rng_dir = root / "sys" / "class" / "misc" / "hw_random"
            rng_dir.mkdir(parents=True)
            (rng_dir / "rng_current").write_text("none\n", encoding="utf-8")

            # BUG275: /dev/ttyS0 exists (serial8250), but ttyS2 lacks /dev/ttyS2 -> must NOT report ttyS2
            (root / "dev" / "ttyS0").write_text("", encoding="utf-8")
            bt_tty = root / "sys" / "class" / "tty" / "ttyS2"
            (bt_tty / "device").mkdir(parents=True)
            (bt_tty / "type").write_text("4\n", encoding="utf-8")
            (bt_tty / "device" / "uevent").write_text("DRIVER=goog-dw-apb-uart\n", encoding="utf-8")
            (root / "vendor" / "firmware" / "brcm").mkdir(parents=True)
            (root / "vendor" / "firmware" / "brcm" / "BTFW_B.hcd").write_bytes(b"\x01")

            rep = hw_status.collect_hardware_status(root)
            self.assertFalse(rep["subsystems"]["hwrng"]["ready"])
            self.assertFalse(rep["subsystems"]["bluetooth"]["ready"])

            # Adding /dev/ttyS2 + active rng_current makes both ready
            (root / "dev" / "ttyS2").write_text("", encoding="utf-8")
            (rng_dir / "rng_current").write_text("google-trng\n", encoding="utf-8")
            rep2 = hw_status.collect_hardware_status(root)
            self.assertTrue(rep2["subsystems"]["hwrng"]["ready"])
            self.assertIn("google-trng", rep2["subsystems"]["hwrng"]["detail"])
            self.assertTrue(rep2["subsystems"]["bluetooth"]["ready"])
            self.assertIn("/dev/ttyS2", rep2["subsystems"]["bluetooth"]["detail"])

if __name__ == "__main__":
    unittest.main()
