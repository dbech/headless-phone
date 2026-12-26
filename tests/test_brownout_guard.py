#!/usr/bin/env python3
"""Unit tests for brownout-guard and brownout-guard.service."""

from __future__ import annotations

import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import json
import logging
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "brownout-guard"
SERVICE_PATH = REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system" / "brownout-guard.service"
TEST_PATH = pathlib.Path(__file__).resolve()

_loader = importlib.machinery.SourceFileLoader("headless_brownout_guard", str(SCRIPT_PATH))
_spec = importlib.util.spec_from_file_location("headless_brownout_guard", SCRIPT_PATH, loader=_loader)
assert _spec and _spec.loader
hbg = importlib.util.module_from_spec(_spec)
sys.modules["headless_brownout_guard"] = hbg
_spec.loader.exec_module(hbg)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeController:
    """In-memory fake UnitController for cross-platform tests."""

    def __init__(
        self,
        *,
        active: set[str] | None = None,
        enabled_states: dict[str, str] | None = None,
        fail_stop: set[str] | None = None,
        fail_start: set[str] | None = None,
        fail_poweroff: bool = False,
    ) -> None:
        self.active: set[str] = set(active or ())
        self.enabled_states: dict[str, str] = dict(enabled_states or {})
        self.fail_stop: set[str] = set(fail_stop or ())
        self.fail_start: set[str] = set(fail_start or ())
        self.fail_poweroff: bool = fail_poweroff
        self.stop_calls: list[str] = []
        self.start_calls: list[str] = []
        self.poweroff_calls: int = 0

    def is_active(self, unit: str) -> bool:
        return unit in self.active

    def is_enabled_state(self, unit: str) -> str:
        return self.enabled_states.get(unit, "enabled")

    def stop(self, unit: str) -> tuple[bool, str]:
        self.stop_calls.append(unit)
        if unit in self.fail_stop:
            return False, "simulated stop failure"
        self.active.discard(unit)
        return True, ""

    def start(self, unit: str) -> tuple[bool, str]:
        self.start_calls.append(unit)
        if unit in self.fail_start:
            return False, "simulated start failure"
        self.active.add(unit)
        return True, ""

    def poweroff(self) -> tuple[bool, str]:
        self.poweroff_calls += 1
        if self.fail_poweroff:
            return False, "simulated poweroff failure"
        return True, ""


def _make_logger() -> tuple[logging.Logger, list[logging.LogRecord]]:
    records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger(f"test_brownout_guard_{id(records)}")
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(_ListHandler())
    return logger, records


def _write_sysfs(
    root: pathlib.Path,
    *,
    battery: dict[str, str | None] | None = None,
    battery_name: str = "battery",
    usb: dict[str, str | None] | None = None,
    extra_ps: dict[str, dict[str, str | None]] | None = None,
    typec_partner_pd: str | None = None,
) -> pathlib.Path:
    ps = root / "class" / "power_supply"
    ps.mkdir(parents=True, exist_ok=True)
    if battery is not None:
        bdir = ps / battery_name
        bdir.mkdir(parents=True, exist_ok=True)
        for k, v in battery.items():
            target = bdir / k
            if v is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(f"{v}\n", encoding="utf-8")
    if usb is not None:
        udir = ps / "usb"
        udir.mkdir(parents=True, exist_ok=True)
        for k, v in usb.items():
            target = udir / k
            if v is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(f"{v}\n", encoding="utf-8")
    if extra_ps:
        for ps_name, attrs in extra_ps.items():
            edir = ps / ps_name
            edir.mkdir(parents=True, exist_ok=True)
            for k, v in attrs.items():
                target = edir / k
                if v is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_text(f"{v}\n", encoding="utf-8")
    if typec_partner_pd is not None:
        pdir = root / "class" / "typec" / "port0-partner"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "supports_usb_power_delivery").write_text(f"{typec_partner_pd}\n", encoding="utf-8")
    return root


class TestFilesAndSystemdUnit(unittest.TestCase):
    def test_unix_lf_line_endings_on_owned_files(self) -> None:
        for path in (SCRIPT_PATH, SERVICE_PATH, TEST_PATH):
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CRLF detected in {path}")

    def test_script_shebang(self) -> None:
        first_line = SCRIPT_PATH.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first_line, "#!/usr/bin/env python3")

    def test_systemd_unit_contract(self) -> None:
        text = SERVICE_PATH.read_text(encoding="utf-8")
        self.assertIn("[Unit]", text)
        self.assertIn("[Service]", text)
        self.assertIn("[Install]", text)
        self.assertIn("Type=simple", text)
        self.assertIn("ExecStart=/usr/local/sbin/brownout-guard", text)
        self.assertIn("Restart=on-failure", text)
        self.assertIn("RestartSec=10", text)
        self.assertIn("WantedBy=multi-user.target", text)
        # Avoid ordering cycle with WantedBy=multi-user.target
        self.assertNotIn("After=multi-user.target", text)
        self.assertIn("After=charge-limit.service", text)
        self.assertIn("Conflicts=headless-brownout-guard.service", text)
        # Documentation comments for disabling and configuring
        self.assertIn("systemctl disable --now brownout-guard.service", text)
        self.assertIn("/etc/headless-phone/brownout-guard.conf", text)


class TestConfigurationAndValidation(unittest.TestCase):
    def test_defaults_when_config_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = pathlib.Path(td) / "missing.conf"
            cfg = hbg.load_config(missing, env={})
            self.assertFalse(cfg.config_loaded)
            self.assertEqual(cfg.shed_soc, 15)
            self.assertEqual(cfg.recover_soc, 25)
            self.assertEqual(cfg.critical_voltage_mv, 3450)
            self.assertEqual(cfg.recover_voltage_mv, 3650)
            self.assertEqual(cfg.sustained_seconds, 60)
            self.assertEqual(cfg.voltage_sustained_seconds, 15)
            self.assertEqual(cfg.recover_seconds, 30)
            self.assertEqual(cfg.poll_interval_seconds, 15)
            self.assertEqual(cfg.shed_units, ("frigate-camera.service", "headless-frigate-camera.service"))
            self.assertTrue(cfg.resume_on_recover)
            self.assertTrue(cfg.warn_weak_charger)
            self.assertEqual(cfg.discharge_current_ua, 50000)
            self.assertTrue(cfg.poweroff_enabled)
            self.assertEqual(cfg.poweroff_soc, 5)
            self.assertEqual(cfg.poweroff_voltage_mv, 3250)
            self.assertEqual(cfg.poweroff_sustained_seconds, 60)
            self.assertEqual(cfg.poweroff_voltage_sustained_seconds, 30)

    def test_explicit_missing_config_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = pathlib.Path(td) / "does-not-exist.conf"
            with self.assertRaises(hbg.ConfigError):
                hbg.load_config(missing, require_config_file=True, env={})

    def test_config_file_env_cli_precedence_and_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conf = pathlib.Path(td) / "brownout-guard.conf"
            conf.write_text(
                "# Comment line\n"
                "\n"
                "  SHED_SOC = 20  # inline comment\n"
                "RECOVER_SOC='35'\n"
                'CRITICAL_VOLTAGE_MV="3500" # mV\n'
                "RECOVER_VOLTAGE_MV=3700\n"
                "SUSTAINED_SECONDS=45\n"
                "VOLTAGE_SUSTAINED_SECONDS=10\n"
                "RECOVER_SECONDS=20\n"
                "POLL_INTERVAL_SECONDS=5\n"
                'SHED_UNITS="frigate-camera.service, docker.service frigate-camera.service"\n'
                "RESUME_ON_RECOVER=0\n"
                "WARN_WEAK_CHARGER=0\n"
                "DISCHARGE_CURRENT_UA=75000\n"
                "POWEROFF_ENABLED=1\n"
                "POWEROFF_SOC=7\n"
                "POWEROFF_VOLTAGE_MV=3300\n"
                "POWEROFF_SUSTAINED_SECONDS=90\n"
                "POWEROFF_VOLTAGE_SUSTAINED_SECONDS=45\n",
                encoding="utf-8",
            )
            cfg = hbg.load_config(
                conf,
                require_config_file=True,
                env={"RECOVER_SOC": "40", "RESUME_ON_RECOVER": "1", "POWEROFF_SOC": "6"},
                cli_overrides={"SHED_SOC": 30, "POLL_INTERVAL_SECONDS": 12, "POWEROFF_VOLTAGE_MV": 3280},
            )
            self.assertTrue(cfg.config_loaded)
            self.assertEqual(cfg.shed_soc, 30)  # CLI overrides file
            self.assertEqual(cfg.recover_soc, 40)  # env overrides file
            self.assertEqual(cfg.critical_voltage_mv, 3500)  # from file
            self.assertEqual(cfg.recover_voltage_mv, 3700)
            self.assertEqual(cfg.sustained_seconds, 45)
            self.assertEqual(cfg.voltage_sustained_seconds, 10)
            self.assertEqual(cfg.recover_seconds, 20)
            self.assertEqual(cfg.poll_interval_seconds, 12)  # CLI overrides file
            self.assertEqual(cfg.shed_units, ("frigate-camera.service", "docker.service"))
            self.assertTrue(cfg.resume_on_recover)  # env overrides file
            self.assertFalse(cfg.warn_weak_charger)  # from file
            self.assertEqual(cfg.discharge_current_ua, 75000)
            self.assertTrue(cfg.poweroff_enabled)
            self.assertEqual(cfg.poweroff_soc, 6)  # env overrides file
            self.assertEqual(cfg.poweroff_voltage_mv, 3280)  # CLI overrides file
            self.assertEqual(cfg.poweroff_sustained_seconds, 90)
            self.assertEqual(cfg.poweroff_voltage_sustained_seconds, 45)

    def test_reject_invalid_config_syntax_and_values(self) -> None:
        bad_configs = [
            "NOT_A_KEY_VALUE_LINE\n",
            "UNKNOWN_KEY=1\n",
            "export SHED_SOC=15\n",
            'SHED_UNITS="unterminated.service\n',
            'SHED_UNITS="a.service" trailing_junk\n',
            "SHED_SOC=$(echo 15)\n",
            "SHED_SOC=4\n",
            "SHED_SOC=96\n",
            "SHED_SOC=25\nRECOVER_SOC=25\n",
            "SHED_SOC=30\nRECOVER_SOC=20\n",
            "RECOVER_SOC=101\n",
            "CRITICAL_VOLTAGE_MV=2999\n",
            "CRITICAL_VOLTAGE_MV=4201\n",
            "CRITICAL_VOLTAGE_MV=3700\nRECOVER_VOLTAGE_MV=3700\n",
            "POLL_INTERVAL_SECONDS=0\n",
            "DISCHARGE_CURRENT_UA=0\n",
            "RESUME_ON_RECOVER=yes\n",
            "WARN_WEAK_CHARGER=2\n",
            'SHED_UNITS=""\n',
            'SHED_UNITS="   ,  "\n',
            "POWEROFF_ENABLED=yes\n",
            "POWEROFF_ENABLED=2\n",
            "POWEROFF_SOC=0\n",
            "POWEROFF_SOC=51\n",
            "SHED_SOC=15\nPOWEROFF_SOC=16\n",
            "POWEROFF_VOLTAGE_MV=2799\n",
            "POWEROFF_VOLTAGE_MV=3801\n",
            "CRITICAL_VOLTAGE_MV=3450\nPOWEROFF_VOLTAGE_MV=3451\n",
            "POWEROFF_SUSTAINED_SECONDS=-1\n",
            "POWEROFF_VOLTAGE_SUSTAINED_SECONDS=-1\n",
        ]
        with tempfile.TemporaryDirectory() as td:
            for idx, content in enumerate(bad_configs):
                conf = pathlib.Path(td) / f"bad_{idx}.conf"
                conf.write_text(content, encoding="utf-8")
                with self.subTest(content=content.strip()):
                    with self.assertRaises(hbg.ConfigError):
                        hbg.load_config(conf, require_config_file=True, env={})

            # When POWEROFF_ENABLED=0, lower SHED_SOC/CRITICAL_VOLTAGE_MV remain valid
            # without forcing edits to disabled POWEROFF_* defaults.
            disabled_conf = pathlib.Path(td) / "disabled_poweroff.conf"
            disabled_conf.write_text(
                "POWEROFF_ENABLED=0\nSHED_SOC=5\nCRITICAL_VOLTAGE_MV=3100\n",
                encoding="utf-8",
            )
            disabled_cfg = hbg.load_config(disabled_conf, require_config_file=True, env={})
            self.assertFalse(disabled_cfg.poweroff_enabled)
            self.assertEqual(disabled_cfg.critical_voltage_mv, 3100)

    def test_unit_name_validation(self) -> None:
        valid_units = [
            "frigate-camera.service",
            "docker.service",
            "display-off@card0.service",
            "my_worker:1.timer",
            "containerd.socket",
            "foo.target",
        ]
        for unit in valid_units:
            self.assertEqual(hbg.validate_unit_name(unit), unit)

        invalid_units = [
            "",
            "   ",
            "../etc/passwd",
            "foo..bar.service",
            "/etc/systemd/system/foo.service",
            "a\\b.service",
            "--all.service",
            "-foo.service",
            ".hidden.service",
            "foo.service;rm -rf /",
            "$(id).service",
            "foo",
            "foo.unknown",
            "display-off@.service",
            "a" * 250 + ".service",
        ]
        for bad in invalid_units:
            with self.subTest(unit=bad):
                with self.assertRaises(hbg.ConfigError):
                    hbg.validate_unit_name(bad)


class TestTelemetryAndClassification(unittest.TestCase):
    def test_raven_unit2_exact_sdp_not_charging_negative_current(self) -> None:
        """Reproduce exact raven-unit2 hardware failure telemetry."""
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery={
                    "present": "1",
                    "capacity": "14",
                    "status": "Not charging",
                    "current_now": "-1131250",
                    "voltage_now": "3420000",
                    "temp": "335",
                },
                usb={
                    "online": "1",
                    "usb_type": "Unknown [SDP] DCP CDP C PD PD_DRP PD_PPS BrickID",
                    "input_current_limit": "500000",
                },
                typec_partner_pd="no",
            )
            tel = hbg.read_power_telemetry(sysfs)
            self.assertTrue(tel.battery_present)
            self.assertEqual(tel.capacity, 14)
            self.assertEqual(tel.status, "Not charging")
            self.assertEqual(tel.current_ua, -1131250)
            self.assertEqual(tel.voltage_mv, 3420)
            self.assertAlmostEqual(tel.temp_c, 33.5)
            self.assertTrue(tel.usb_online)
            self.assertEqual(tel.usb_type, "SDP")
            self.assertEqual(tel.input_current_limit_ua, 500000)
            self.assertEqual(tel.pd_partner, "no")
            self.assertEqual(tel.errors, [])

            cfg = hbg.GuardConfig()
            assess = hbg.assess_power(tel, cfg)
            self.assertTrue(assess.is_draining)
            self.assertFalse(assess.is_charging_or_stable)
            self.assertTrue(assess.is_weak_charger)
            self.assertEqual(len(assess.weak_charger_reasons), 3)
            self.assertTrue(assess.low_soc_condition)
            self.assertTrue(assess.critical_voltage_condition)
            self.assertFalse(assess.recovery_condition)

    def test_xun_bq27421_battery_and_bq25890_charger_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery_name="bq27421-0",
                battery={
                    "type": "Battery",
                    "capacity": "62",
                    "status": "Charging",
                    "voltage_now": "3950000",
                    "current_now": "150000",
                    "temp": "300",
                },
                extra_ps={
                    "bq25890-charger-0": {
                        "type": "USB",
                        "status": "Charging",
                        "voltage_now": "3944000",
                        "online": "1",
                    },
                },
            )
            tel = hbg.read_power_telemetry(sysfs)
            self.assertTrue(tel.battery_present)
            self.assertEqual(tel.battery_supply, "bq27421-0")
            self.assertEqual(tel.capacity, 62)
            self.assertEqual(tel.voltage_uv, 3950000)
            self.assertEqual(tel.current_ua, 150000)
            self.assertTrue(hbg.assess_power(tel, hbg.GuardConfig()).is_charging_or_stable)
            self.assertEqual(tel.status, "Charging")
            self.assertTrue(tel.usb_online)
            self.assertEqual(tel.usb_supply, "bq25890-charger-0")
            self.assertEqual(tel.errors, [])

    def test_sign_conventions_and_stability_matrix(self) -> None:
        cfg = hbg.GuardConfig()

        # 1. Charging status but net negative current (heavy load on weak charger)
        t_chg_drain = hbg.PowerTelemetry(
            battery_present=True,
            capacity=12,
            status="Charging",
            current_ua=-300000,
            voltage_uv=3600000,
            usb_online=True,
            external_power_online=True,
            usb_type="SDP",
        )
        a1 = hbg.assess_power(t_chg_drain, cfg)
        self.assertTrue(a1.is_draining)
        self.assertFalse(a1.is_charging_or_stable)
        self.assertTrue(a1.is_weak_charger)

        # 2. Pixel charge-limit steady state (70%, Not charging, current_now=0, USB-PD)
        t_charge_limited = hbg.PowerTelemetry(
            battery_present=True,
            capacity=70,
            status="Not charging",
            current_ua=0,
            voltage_uv=4050000,
            usb_online=True,
            external_power_online=True,
            usb_type="PD_PPS",
            input_current_limit_ua=3000000,
            pd_partner="yes",
        )
        a2 = hbg.assess_power(t_charge_limited, cfg)
        self.assertFalse(a2.is_draining)
        self.assertTrue(a2.is_charging_or_stable)
        self.assertFalse(a2.is_weak_charger)
        self.assertTrue(a2.recovery_condition)

        # 3. Not charging with small negative drift (-10mA) -> not draining, NOT stable for recovery
        t_small_neg = hbg.PowerTelemetry(
            battery_present=True,
            capacity=30,
            status="Not charging",
            current_ua=-10000,
            voltage_uv=3800000,
            usb_online=True,
            external_power_online=True,
        )
        a3 = hbg.assess_power(t_small_neg, cfg)
        self.assertFalse(a3.is_draining)
        self.assertFalse(a3.is_charging_or_stable)
        self.assertFalse(a3.recovery_condition)

        # 4. Unsigned Linux fuel gauge reporting positive current_now while unplugged Discharging
        t_unsigned_dischg = hbg.PowerTelemetry(
            battery_present=True,
            capacity=10,
            status="Discharging",
            current_ua=750000,
            voltage_uv=3550000,
            usb_online=False,
            external_power_online=False,
        )
        a4 = hbg.assess_power(t_unsigned_dischg, cfg)
        self.assertTrue(a4.is_draining)
        self.assertFalse(a4.is_charging_or_stable)
        self.assertFalse(a4.is_weak_charger)  # unplugged is not a weak charger
        self.assertTrue(a4.low_soc_condition)

        # 5. Unsigned-magnitude gauge discharging with positive current_now while external power is online:
        # status=="Discharging" must NEVER be overridden to stable/recovering by positive current_now.
        t_pos_dischg_online = hbg.PowerTelemetry(
            battery_present=True,
            capacity=10,
            status="Discharging",
            current_ua=800000,
            voltage_uv=3550000,
            usb_online=True,
            external_power_online=True,
            usb_type="SDP",
            input_current_limit_ua=500000,
            pd_partner="no",
        )
        a5 = hbg.assess_power(t_pos_dischg_online, cfg)
        self.assertTrue(a5.is_draining)
        self.assertFalse(a5.is_charging_or_stable)
        self.assertTrue(a5.is_weak_charger)
        self.assertTrue(a5.low_soc_condition)
        self.assertFalse(a5.recovery_condition)

        # 5b. Even at high SOC/voltage on a PD port, status=="Discharging" + positive current_now
        # must remain draining and NEVER falsely trigger recovery.
        t_pos_dischg_high_soc = hbg.PowerTelemetry(
            battery_present=True,
            capacity=30,
            status="Discharging",
            current_ua=1500000,
            voltage_uv=3850000,
            usb_online=True,
            external_power_online=True,
            usb_type="PD",
            input_current_limit_ua=3000000,
            pd_partner="yes",
        )
        a5b = hbg.assess_power(t_pos_dischg_high_soc, cfg)
        self.assertTrue(a5b.is_draining)
        self.assertFalse(a5b.is_charging_or_stable)
        self.assertFalse(a5b.is_weak_charger)
        self.assertFalse(a5b.recovery_condition)

        # 5c. Unknown status with positive current and USB online must NOT be treated as stable.
        t_unknown_status = hbg.PowerTelemetry(
            battery_present=True,
            capacity=40,
            status="Unknown",
            current_ua=500000,
            voltage_uv=3900000,
            usb_online=True,
            external_power_online=True,
        )
        a5c = hbg.assess_power(t_unknown_status, cfg)
        self.assertFalse(a5c.is_draining)
        self.assertFalse(a5c.is_charging_or_stable)
        self.assertFalse(a5c.recovery_condition)

        # 6. Strong PD charger draining briefly under peak load -> draining, NOT weak charger
        t_strong_pd_spike = hbg.PowerTelemetry(
            battery_present=True,
            capacity=50,
            status="Charging",
            current_ua=-200000,
            voltage_uv=3900000,
            usb_online=True,
            external_power_online=True,
            usb_type="PD_PPS",
            input_current_limit_ua=3000000,
            pd_partner="yes",
        )
        a6 = hbg.assess_power(t_strong_pd_spike, cfg)
        self.assertTrue(a6.is_draining)
        self.assertFalse(a6.is_weak_charger)

    def test_individual_weak_charger_signals_and_generic_bat0(self) -> None:
        cfg = hbg.GuardConfig()

        # usb/pd_partner fallback + BAT0 generic battery supply + current_max fallback
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery_name="BAT0",
                battery={
                    "type": "Battery",
                    "present": "1",
                    "capacity": "40",
                    "status": "Not charging",
                    "current_now": "-250000",
                    "voltage_now": "3750000",
                },
                usb={
                    "online": "1",
                    "current_max": "500000",
                    "pd_partner": "no",
                },
            )
            tel = hbg.read_power_telemetry(sysfs)
            self.assertTrue(tel.battery_present)
            self.assertEqual(tel.battery_supply, "BAT0")
            self.assertEqual(tel.input_current_limit_ua, 500000)
            self.assertEqual(tel.pd_partner, "no")
            assess = hbg.assess_power(tel, cfg)
            self.assertTrue(assess.is_weak_charger)

    def test_qcom_battmgr_usb_pd_drp_pps_wls_and_enodata_typeerror(self) -> None:
        cfg = hbg.GuardConfig()

        # 1. SM8450 qcom-battmgr-bat + qcom-battmgr-usb (USB_PD_DRP / USB_PD_PPS)
        for usb_supply_type in ("USB_PD_DRP", "USB_PD_PPS"):
            with tempfile.TemporaryDirectory() as td:
                sysfs = _write_sysfs(
                    pathlib.Path(td),
                    battery_name="qcom-battmgr-bat",
                    battery={
                        "type": "Battery",
                        "present": "1",
                        "capacity": "65",
                        "status": "Charging",
                        "current_now": "1200000",
                        "voltage_now": "4100000",
                        "temp": "300",
                    },
                    extra_ps={
                        "qcom-battmgr-usb": {
                            "type": usb_supply_type,
                            "online": "1",
                            "usb_type": "C [PD_PPS] PD_DRP",
                            "input_current_limit": "3000000",
                        },
                        "qcom-battmgr-wls": {
                            "type": "Wireless",
                            "online": "0",
                        },
                    },
                )
                tel = hbg.read_power_telemetry(sysfs)
                self.assertTrue(tel.battery_present)
                self.assertEqual(tel.battery_supply, "qcom-battmgr-bat")
                self.assertTrue(tel.usb_online)
                self.assertTrue(tel.external_power_online)
                self.assertEqual(tel.usb_supply, "qcom-battmgr-usb")
                self.assertEqual(tel.usb_type, "PD_PPS")
                self.assertEqual(tel.input_current_limit_ua, 3000000)
                assess = hbg.assess_power(tel, cfg)
                self.assertFalse(assess.is_draining)
                self.assertTrue(assess.is_charging_or_stable)
                self.assertFalse(assess.is_weak_charger)

        # 2. Name-suffix fallback when charger `type` is missing/unreadable (-usb and -wls)
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery_name="qcom-battmgr-bat",
                battery={
                    "type": "Battery",
                    "present": "1",
                    "capacity": "75",
                    "status": "Not charging",
                    "current_now": "0",
                    "voltage_now": "4050000",
                },
                extra_ps={
                    "qcom-battmgr-usb": {
                        "online": "0",
                    },
                    "qcom-battmgr-wls": {
                        "online": "1",
                    },
                },
            )
            tel = hbg.read_power_telemetry(sysfs)
            self.assertFalse(tel.usb_online)
            self.assertTrue(tel.external_power_online)
            self.assertEqual(tel.usb_supply, "qcom-battmgr-usb")
            assess = hbg.assess_power(tel, cfg)
            self.assertTrue(assess.is_charging_or_stable)

        # 3. Python 3.13 -ENODATA TypeError during sysfs read is caught cleanly without crashing
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery_name="qcom-battmgr-bat",
                battery={
                    "type": "Battery",
                    "present": "1",
                    "capacity": "50",
                    "status": "Discharging",
                    "current_now": "-200000",
                    "voltage_now": "3850000",
                    "temp": "310",
                },
                extra_ps={
                    "qcom-battmgr-usb": {
                        "type": "USB_PD_DRP",
                        "online": "0",
                    },
                },
            )
            bad_temp = sysfs / "class" / "power_supply" / "qcom-battmgr-bat" / "temp"
            orig_read_bytes = pathlib.Path.read_bytes

            def flaky_read_bytes(self_path: pathlib.Path) -> bytes:
                if self_path == bad_temp:
                    raise TypeError("simulated Python 3.13 -ENODATA")
                return orig_read_bytes(self_path)

            with mock.patch.object(pathlib.Path, "read_bytes", flaky_read_bytes):
                tel = hbg.read_power_telemetry(sysfs)
            self.assertTrue(tel.battery_present)
            self.assertEqual(tel.capacity, 50)
            self.assertEqual(tel.voltage_mv, 3850)
            self.assertIsNone(tel.temp_decidegc)
            self.assertTrue(any("qcom-battmgr-bat/temp" in err for err in tel.errors))

    def test_sysfs_enodata_and_typeerror_never_crash_watchdog(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = _write_sysfs(
                root / "sys",
                battery={
                    "present": "1",
                    "capacity": "12",
                    "status": "Discharging",
                    "current_now": "-800000",
                    "voltage_now": "3600000",
                    "temp": "320",
                },
                usb={
                    "online": "1",
                    "type": "USB_PD_PPS",
                    "usb_type": "Unknown [PD_PPS]",
                    "input_current_limit": "3000000",
                },
            )
            state_file = root / "state.json"
            logger, records = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            guard = hbg.BrownoutGuard(
                hbg.GuardConfig(sustained_seconds=60),
                sysfs_root=sysfs,
                state_file=state_file,
                controller=ctrl,
                logger=logger,
            )

            orig_read_text = pathlib.Path.read_text

            def flaky_partial(self_path: pathlib.Path, *args, **kwargs) -> str:
                if self_path.name in ("temp", "usb_type"):
                    raise OSError(errno.ENODATA, "No data available")
                if self_path.name in ("current_now", "input_current_limit"):
                    raise TypeError("simulated Python 3.13 sysfs TypeError")
                return orig_read_text(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "read_text", flaky_partial):
                tel, assess = guard.step()

            self.assertTrue(tel.battery_present)
            self.assertEqual(tel.capacity, 12)
            self.assertEqual(tel.voltage_mv, 3600)
            self.assertIsNone(tel.current_ua)
            self.assertIsNone(tel.temp_c)
            self.assertTrue(tel.usb_online)
            assert assess is not None
            self.assertTrue(assess.is_draining)
            self.assertTrue(assess.low_soc_condition)
            self.assertEqual(ctrl.stop_calls, [])

            # When both capacity and voltage_now raise ENODATA / TypeError, step skips safely.
            def flaky_unusable(self_path: pathlib.Path, *args, **kwargs) -> str:
                if self_path.name == "capacity":
                    raise OSError(errno.ENODATA, "No data available")
                if self_path.name == "voltage_now":
                    raise TypeError("simulated Python 3.13 sysfs TypeError")
                return orig_read_text(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "read_text", flaky_unusable):
                tel2, assess2 = guard.step()
            self.assertTrue(tel2.battery_present)
            self.assertIsNone(assess2)
            self.assertEqual(ctrl.stop_calls, [])

            # Python 3.13 sysfs read_bytes() returning None must never crash _read_sysfs_text.
            orig_read_bytes = pathlib.Path.read_bytes

            def flaky_none(self_path: pathlib.Path) -> bytes | None:
                if self_path.name == "temp":
                    return None
                return orig_read_bytes(self_path)

            with mock.patch.object(pathlib.Path, "read_bytes", flaky_none):
                tel3, _assess3 = guard.step()
            self.assertTrue(tel3.battery_present)
            self.assertIsNone(tel3.temp_c)
            warns = [r.getMessage() for r in records if r.levelno == logging.WARNING]
            self.assertTrue(any("telemetry unusable" in m for m in warns))

    def test_rango_and_portable_external_supply_classification(self) -> None:
        cfg = hbg.GuardConfig()

        # 1. Pixel 10 (`rango` / max77779) USB_PD_PPS via `max77779-usb`, `max77779-wls`,
        #    `main-charger` fallback for ICL, and secondary dual-battery cells ignored as external.
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery={
                    "type": "Battery",
                    "present": "1",
                    "capacity": "70",
                    "status": "Not charging",
                    "current_now": "0",
                    "voltage_now": "4050000",
                },
                extra_ps={
                    "maxfg_base": {"type": "Battery", "online": "1", "present": "1"},
                    "maxfg_flip": {"type": "Battery", "online": "1", "present": "1"},
                    "max77779-usb": {
                        "type": "USB_PD_PPS",
                        "online": "1",
                        "usb_type": "Unknown SDP [PD_PPS]",
                    },
                    "max77779-wls": {"type": "Wireless", "online": "0"},
                    "main-charger": {"type": "Unknown", "online": "1", "input_current_limit": "3000000"},
                },
                typec_partner_pd="yes",
            )
            tel = hbg.read_power_telemetry(sysfs)
            self.assertTrue(tel.usb_online)
            self.assertTrue(tel.external_power_online)
            self.assertEqual(tel.usb_supply, "max77779-usb")
            self.assertEqual(tel.usb_type, "PD_PPS")
            self.assertEqual(tel.input_current_limit_ua, 3000000)
            assess = hbg.assess_power(tel, cfg)
            self.assertTrue(assess.is_charging_or_stable)
            self.assertFalse(assess.is_weak_charger)

        # 2. `*-usb` with Unknown type + `USB_PD_DRP` supply type + weak SDP detection
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery={
                    "type": "Battery",
                    "present": "1",
                    "capacity": "14",
                    "status": "Not charging",
                    "current_now": "-600000",
                    "voltage_now": "3600000",
                },
                extra_ps={
                    "da9188-usb": {
                        "type": "Unknown",
                        "online": "1",
                        "usb_type": "Unknown [SDP] DCP",
                    },
                    "pd-source": {
                        "type": "USB_PD_DRP",
                        "online": "0",
                    },
                    "main-charger": {"type": "Unknown", "online": "1", "input_current_limit": "500000"},
                },
            )
            tel = hbg.read_power_telemetry(sysfs)
            self.assertTrue(tel.usb_online)
            self.assertEqual(tel.usb_supply, "da9188-usb")
            self.assertEqual(tel.usb_type, "SDP")
            self.assertEqual(tel.input_current_limit_ua, 500000)
            assess = hbg.assess_power(tel, cfg)
            self.assertTrue(assess.is_weak_charger)

        # 3. Wireless charging via `max77779-wls` (even if type is Unknown): external_power_online=True, usb_online=False
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery={
                    "type": "Battery",
                    "present": "1",
                    "capacity": "70",
                    "status": "Not charging",
                    "current_now": "0",
                    "voltage_now": "4050000",
                },
                extra_ps={
                    "max77779-usb": {"type": "USB", "online": "0"},
                    "max77779-wls": {"type": "Unknown", "online": "1"},
                },
            )
            tel = hbg.read_power_telemetry(sysfs)
            self.assertFalse(tel.usb_online)
            self.assertTrue(tel.external_power_online)
            assess = hbg.assess_power(tel, cfg)
            self.assertTrue(assess.is_charging_or_stable)
            self.assertFalse(assess.is_weak_charger)

        # 4. Unplugged with secondary batteries reporting online=1 must stay external_power_online=False
        with tempfile.TemporaryDirectory() as td:
            sysfs = _write_sysfs(
                pathlib.Path(td),
                battery={
                    "type": "Battery",
                    "present": "1",
                    "capacity": "50",
                    "status": "Discharging",
                    "current_now": "-400000",
                    "voltage_now": "3800000",
                },
                extra_ps={
                    "maxfg_base": {"type": "Battery", "online": "1"},
                    "maxfg_flip": {"type": "Battery", "online": "1"},
                    "max77779-usb": {"type": "USB", "online": "0"},
                    "max77779-wls": {"type": "Wireless", "online": "0"},
                    "main-charger": {"type": "Mains", "online": "0"},
                },
            )
            tel = hbg.read_power_telemetry(sysfs)
            self.assertFalse(tel.usb_online)
            self.assertFalse(tel.external_power_online)


class TestGuardStateMachine(unittest.TestCase):
    def test_sustained_low_soc_shed_only_active_units_and_hysteresis_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "brownout-guard-state.json"
            clock = FakeClock(1000.0)
            logger, records = _make_logger()
            ctrl = FakeController(
                active={"frigate-camera.service"},
                # docker.service is inactive (stopped by user) -> MUST NOT be stopped or later started!
                enabled_states={
                    "frigate-camera.service": "enabled",
                    "docker.service": "enabled",
                },
            )
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=60,
                voltage_sustained_seconds=15,
                recover_seconds=30,
                shed_units=("frigate-camera.service", "docker.service"),
            )

            # Plugged into weak 5V/500mA USB-SDP at 14% SOC, healthy voltage (3550 mV)
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "14",
                    "status": "Not charging",
                    "current_now": "-1131250",
                    "voltage_now": "3550000",
                },
                usb={
                    "online": "1",
                    "usb_type": "Unknown [SDP] DCP CDP C PD",
                    "input_current_limit": "500000",
                },
                typec_partner_pd="no",
            )

            guard = hbg.BrownoutGuard(
                cfg,
                sysfs_root=sysfs,
                state_file=state_file,
                controller=ctrl,
                clock=clock,
                logger=logger,
            )

            # t=1000 (elapsed 0s): weak charger warned, NOT yet shed
            guard.step()
            self.assertEqual(ctrl.stop_calls, [])
            self.assertFalse(guard.state.shed_active)

            # t=1059 (elapsed 59s): still below sustained_seconds=60 -> NOT yet shed
            clock.advance(59.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, [])
            self.assertFalse(guard.state.shed_active)

            # t=1060 (elapsed 60s): sheds ONLY active unit (frigate-camera.service)
            clock.advance(1.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])
            self.assertEqual(guard.state.shed_reason, "low_soc_drain")

            # Verify atomic state file written cleanly with no lingering temp files
            self.assertTrue(state_file.is_file())
            self.assertEqual(list(state_file.parent.glob("*.tmp")), [])
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertTrue(saved["shed_active"])
            self.assertEqual(saved["shed_units"], ["frigate-camera.service"])

            # Simulate daemon restart: new BrownoutGuard reloads state from disk
            guard2 = hbg.BrownoutGuard(
                cfg,
                sysfs_root=sysfs,
                state_file=state_file,
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertTrue(guard2.state.shed_active)
            self.assertEqual(guard2.state.shed_units, ["frigate-camera.service"])

            # Plug in USB-PD charger, SOC=20% (<25%), V=3750mV -> hysteresis keeps shed
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "20",
                    "status": "Charging",
                    "current_now": "2000000",
                    "voltage_now": "3750000",
                },
                usb={
                    "online": "1",
                    "usb_type": "Unknown SDP [PD_PPS]",
                    "input_current_limit": "3000000",
                },
                typec_partner_pd="yes",
            )
            clock.advance(45.0)
            guard2.step()
            self.assertEqual(ctrl.start_calls, [])
            self.assertTrue(guard2.state.shed_active)

            # SOC reaches 25% but voltage still 3600mV (<3650mV) -> stays shed
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "25",
                    "status": "Charging",
                    "current_now": "1800000",
                    "voltage_now": "3600000",
                },
            )
            clock.advance(45.0)
            guard2.step()
            self.assertEqual(ctrl.start_calls, [])
            self.assertTrue(guard2.state.shed_active)

            # SOC=25% and voltage=3650mV -> starts recovery timer
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "25",
                    "status": "Charging",
                    "current_now": "1800000",
                    "voltage_now": "3650000",
                },
            )
            clock.advance(15.0)
            guard2.step()
            self.assertEqual(ctrl.start_calls, [])

            # After 29s (<30s) -> still waiting
            clock.advance(29.0)
            guard2.step()
            self.assertEqual(ctrl.start_calls, [])

            # At 30s -> resumes ONLY previously active frigate-camera.service (NEVER docker.service!)
            clock.advance(1.0)
            guard2.step()
            self.assertEqual(ctrl.start_calls, ["frigate-camera.service"])
            self.assertFalse(guard2.state.shed_active)
            self.assertEqual(guard2.state.shed_units, [])
            saved_after = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertFalse(saved_after["shed_active"])
            self.assertEqual(saved_after["shed_units"], [])
            self.assertIsNotNone(saved_after["resumed_at"])

            # Verify weak-charger warning was logged
            warnings = [r.getMessage() for r in records if r.levelno == logging.WARNING]
            self.assertTrue(any("weak charger detected" in m for m in warnings))

    def test_transient_dip_does_not_shed_and_critical_voltage_sheds_fast_when_soc_lags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "state.json"
            clock = FakeClock(2000.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            cfg = hbg.GuardConfig(sustained_seconds=60, voltage_sustained_seconds=15)

            # 1) Transient low-SOC drain for 45s (<60s), then recovers -> timer resets
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "12",
                    "status": "Discharging",
                    "current_now": "-900000",
                    "voltage_now": "3600000",
                },
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            clock.advance(45.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, [])

            # Brief charge -> resets timer
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "16",
                    "status": "Charging",
                    "current_now": "1000000",
                    "voltage_now": "3700000",
                },
            )
            clock.advance(5.0)
            guard.step()
            self.assertIsNone(guard.state.low_soc_since_mono)

            # 2) Fuel gauge lags at 45% SOC, but voltage sags to 3400 mV (<=3450 mV)
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "45",
                    "status": "Not charging",
                    "current_now": "-1131250",
                    "voltage_now": "3400000",
                },
            )
            clock.advance(5.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, [])

            # Transient dip for 10s (<15s) then rebound -> no shed
            clock.advance(10.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, [])
            _write_sysfs(sysfs, battery={"voltage_now": "3550000"})
            clock.advance(2.0)
            guard.step()
            self.assertIsNone(guard.state.voltage_since_mono)
            self.assertEqual(ctrl.stop_calls, [])

            # Sustained voltage sag for 15s -> sheds fast even at 45% SOC!
            _write_sysfs(sysfs, battery={"voltage_now": "3400000"})
            clock.advance(2.0)
            guard.step()
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertEqual(guard.state.shed_reason, "critical_voltage")

    def test_skip_disabled_masked_and_not_found_units_on_resume_but_resume_static(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "state.json"
            clock = FakeClock(3000.0)
            logger, records = _make_logger()
            units = ("u-enabled.service", "u-static.service", "u-disabled.service", "u-masked.service", "u-gone.service")
            ctrl = FakeController(
                active=set(units),
                enabled_states={u: "enabled" for u in units},
            )
            cfg = hbg.GuardConfig(
                sustained_seconds=0,
                recover_seconds=0,
                shed_units=units,
            )
            _write_sysfs(
                sysfs,
                battery={"present": "1", "capacity": "10", "status": "Not charging", "current_now": "-800000", "voltage_now": "3500000"},
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            self.assertEqual(set(guard.state.shed_units), set(units))

            # Admin modifies unit enablement while shed
            ctrl.enabled_states["u-static.service"] = "static"
            ctrl.enabled_states["u-disabled.service"] = "disabled"
            ctrl.enabled_states["u-masked.service"] = "masked"
            ctrl.enabled_states["u-gone.service"] = "not-found"

            # Power recovers
            _write_sysfs(
                sysfs,
                battery={"present": "1", "capacity": "40", "status": "Charging", "current_now": "1500000", "voltage_now": "3900000"},
            )
            clock.advance(15.0)
            guard.step()

            self.assertEqual(ctrl.start_calls, ["u-enabled.service", "u-static.service"])
            self.assertFalse(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, [])
            infos = [r.getMessage() for r in records if r.levelno == logging.INFO]
            self.assertTrue(any("u-disabled.service" in m and "disabled" in m for m in infos))
            self.assertTrue(any("u-masked.service" in m and "masked" in m for m in infos))

    def test_resume_on_recover_zero_waits_for_manual_resume_and_handles_start_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "state.json"
            clock = FakeClock(4000.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active={"a.service", "b.service"})
            cfg = hbg.GuardConfig(
                sustained_seconds=0,
                recover_seconds=0,
                resume_on_recover=False,
                shed_units=("a.service", "b.service"),
            )
            _write_sysfs(
                sysfs,
                battery={"present": "1", "capacity": "10", "status": "Not charging", "current_now": "-900000", "voltage_now": "3500000"},
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            self.assertEqual(ctrl.stop_calls, ["a.service", "b.service"])

            # Power fully recovers, but RESUME_ON_RECOVER=0 -> must NOT auto-start;
            # exits active shedding and keeps shed_units awaiting manual --resume.
            _write_sysfs(
                sysfs,
                battery={"present": "1", "capacity": "50", "status": "Charging", "current_now": "2000000", "voltage_now": "4000000"},
            )
            clock.advance(60.0)
            guard.step()
            self.assertEqual(ctrl.start_calls, [])
            self.assertFalse(guard.state.shed_active)
            self.assertTrue(guard.state.awaiting_manual_resume)
            self.assertEqual(guard.state.shed_units, ["a.service", "b.service"])

            # Manual --resume where b.service fails transiently -> a.service resumed, b.service retained, rc=1
            ctrl.fail_start.add("b.service")
            rc_fail = hbg.main(
                ["--resume", "--sysfs-root", str(sysfs), "--state-file", str(state_file), "--shed-units", "a.service,b.service"],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc_fail, 1)
            self.assertEqual(ctrl.start_calls, ["a.service", "b.service"])
            saved_partial = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertFalse(saved_partial["shed_active"])
            self.assertTrue(saved_partial["awaiting_manual_resume"])
            self.assertEqual(saved_partial["shed_units"], ["b.service"])

            # Fix b.service and retry --resume -> succeeds and clears state
            ctrl.fail_start.discard("b.service")
            rc_ok = hbg.main(
                ["--resume", "--sysfs-root", str(sysfs), "--state-file", str(state_file), "--shed-units", "a.service,b.service"],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(ctrl.start_calls, ["a.service", "b.service", "b.service"])
            saved_final = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertFalse(saved_final["shed_active"])
            self.assertFalse(saved_final["awaiting_manual_resume"])
            self.assertEqual(saved_final["shed_units"], [])

    def test_shed_stop_failure_retries_on_next_poll(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "state.json"
            clock = FakeClock(5000.0)
            logger, _ = _make_logger()
            ctrl = FakeController(
                active={"frigate-camera.service"},
                fail_stop={"frigate-camera.service"},
            )
            cfg = hbg.GuardConfig(sustained_seconds=0)
            _write_sysfs(
                sysfs,
                battery={"present": "1", "capacity": "10", "status": "Not charging", "current_now": "-900000", "voltage_now": "3500000"},
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            self.assertFalse(guard.state.shed_active)
            self.assertEqual(len(ctrl.stop_calls), 1)

            # Next poll stop succeeds
            ctrl.fail_stop.clear()
            clock.advance(15.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])
            self.assertEqual(len(ctrl.stop_calls), 2)

    def test_empty_shed_pass_continues_enforcing_newly_active_units_until_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(5100.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active=set())
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=0,
                voltage_sustained_seconds=0,
                recover_seconds=0,
                shed_units=("worker.service", "camera.service"),
            )
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3400000",
                },
                usb={"online": "1", "usb_type": "Unknown [SDP]", "input_current_limit": "500000"},
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)

            # Poll 1: empty pass (0 active units) engages brownout protection
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, [])
            self.assertEqual(ctrl.stop_calls, [])
            saved1 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertTrue(saved1["shed_active"])
            self.assertEqual(saved1["shed_units"], [])

            # Poll 2: worker.service starts while battery is still 10% SOC / 3.4V -> MUST stop immediately
            ctrl.active.add("worker.service")
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, ["worker.service"])
            self.assertNotIn("worker.service", ctrl.active)
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["worker.service"])
            saved2 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved2["shed_units"], ["worker.service"])

            # Poll 3: worker.service restarts externally + camera.service becomes active while still below recovery
            # thresholds (hysteresis band: 18% SOC, 3550mV) -> stops both and merges deduplicated in order
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "18",
                    "status": "Charging",
                    "current_now": "500000",
                    "voltage_now": "3550000",
                },
            )
            ctrl.active.update({"worker.service", "camera.service"})
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, ["worker.service", "worker.service", "camera.service"])
            self.assertEqual(ctrl.active, set())
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["worker.service", "camera.service"])
            saved3 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved3["shed_units"], ["worker.service", "camera.service"])

            # Poll 4: battery recovers -> resumes both units in order and clears shed state
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "30",
                    "status": "Charging",
                    "current_now": "1500000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.start_calls, ["worker.service", "camera.service"])
            self.assertFalse(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, [])

    def test_partial_shed_pass_records_stopped_unit_retries_failed_unit_and_resumes_both(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(5200.0)
            logger, _ = _make_logger()
            ctrl = FakeController(
                active={"unit-a.service", "unit-b.service"},
                fail_stop={"unit-b.service"},
            )
            cfg = hbg.GuardConfig(
                sustained_seconds=0,
                recover_seconds=0,
                shed_units=("unit-a.service", "unit-b.service"),
            )
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3500000",
                },
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)

            # Poll 1: unit-a stops, unit-b fails -> shed_active=True, unit-a recorded atomically
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["unit-a.service"])
            self.assertEqual(ctrl.stop_calls, ["unit-a.service", "unit-b.service"])
            self.assertEqual(ctrl.active, {"unit-b.service"})
            saved1 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertTrue(saved1["shed_active"])
            self.assertEqual(saved1["shed_units"], ["unit-a.service"])

            # Poll 2: unit-b still fails to stop -> retries unit-b only, preserves unit-a in state
            clock.advance(15.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["unit-a.service"])
            self.assertEqual(ctrl.stop_calls, ["unit-a.service", "unit-b.service", "unit-b.service"])
            self.assertEqual(ctrl.active, {"unit-b.service"})

            # Poll 3: unit-b stop now succeeds -> merges unit-b into shed_units and persists atomically
            ctrl.fail_stop.clear()
            clock.advance(15.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["unit-a.service", "unit-b.service"])
            self.assertEqual(ctrl.active, set())
            saved3 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved3["shed_units"], ["unit-a.service", "unit-b.service"])

            # Poll 4: battery recovers -> resumes BOTH unit-a and unit-b
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "35",
                    "status": "Charging",
                    "current_now": "1800000",
                    "voltage_now": "3900000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.start_calls, ["unit-a.service", "unit-b.service"])
            self.assertFalse(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, [])
            saved4 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertFalse(saved4["shed_active"])
            self.assertEqual(saved4["shed_units"], [])

    def test_unsigned_positive_current_gauge_discharging_on_weak_charger_sheds_and_blocks_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(5300.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=60,
                recover_seconds=30,
                shed_units=("frigate-camera.service",),
            )
            # Unsigned-magnitude gauge: Discharging with positive +800mA while USB is online
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Discharging",
                    "current_now": "800000",
                    "voltage_now": "3550000",
                },
                usb={
                    "online": "1",
                    "usb_type": "Unknown [SDP] DCP",
                    "input_current_limit": "500000",
                },
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)

            # t=0: classified as draining, NOT stable, not yet shed
            _tel, assess = guard.step()
            assert assess is not None
            self.assertTrue(assess.is_draining)
            self.assertFalse(assess.is_charging_or_stable)
            self.assertTrue(assess.low_soc_condition)
            self.assertFalse(assess.recovery_condition)
            self.assertEqual(ctrl.stop_calls, [])

            # t=59: still below sustained_seconds=60
            clock.advance(59.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, [])

            # t=60: sheds active unit
            clock.advance(1.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_reason, "low_soc_drain")

            # Still Discharging with positive current_now + USB online even at high SOC/voltage -> MUST NOT recover
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "35",
                    "status": "Discharging",
                    "current_now": "800000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(60.0)
            _tel2, assess2 = guard.step()
            assert assess2 is not None
            self.assertTrue(assess2.is_draining)
            self.assertFalse(assess2.is_charging_or_stable)
            self.assertFalse(assess2.recovery_condition)
            self.assertEqual(ctrl.start_calls, [])
            self.assertTrue(guard.state.shed_active)

            # Switches to Charging on healthy power -> recovers after recover_seconds=30
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "35",
                    "status": "Charging",
                    "current_now": "1500000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.start_calls, [])
            clock.advance(30.0)
            guard.step()
            self.assertEqual(ctrl.start_calls, ["frigate-camera.service"])
            self.assertFalse(guard.state.shed_active)

    def test_dry_run_during_active_shed_and_recovery_never_mutates_state_or_calls_systemctl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            state_file.parent.mkdir(parents=True, exist_ok=True)
            initial_state_text = json.dumps(
                {
                    "version": 1,
                    "shed_active": True,
                    "shed_units": ["unit-a.service"],
                    "shed_reason": "low_soc_drain",
                    "shed_at": "2026-01-01T00:00:00+00:00",
                    "resumed_at": None,
                    "low_soc_since_mono": None,
                    "voltage_since_mono": None,
                    "recover_since_mono": None,
                    "last_weak_charger_warn_mono": None,
                    "updated_mono": 5400.0,
                    "updated_at": "2026-01-01T00:00:00+00:00",
                },
                indent=2,
                sort_keys=True,
            ) + "\n"
            state_file.write_text(initial_state_text, encoding="utf-8")

            clock = FakeClock(5415.0)
            logger, records = _make_logger()
            ctrl = FakeController(active={"unit-b.service"})
            cfg = hbg.GuardConfig(
                sustained_seconds=0,
                recover_seconds=0,
                shed_units=("unit-a.service", "unit-b.service"),
            )
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Discharging",
                    "current_now": "800000",
                    "voltage_now": "3400000",
                },
                usb={"online": "1"},
            )
            guard = hbg.BrownoutGuard(
                cfg,
                sysfs_root=sysfs,
                state_file=state_file,
                controller=ctrl,
                clock=clock,
                dry_run=True,
                logger=logger,
            )

            # Dry-run re-enforcement logs intent but never stops units or mutates state
            guard.step()
            self.assertEqual(ctrl.stop_calls, [])
            self.assertEqual(ctrl.start_calls, [])
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["unit-a.service"])
            self.assertEqual(state_file.read_text(encoding="utf-8"), initial_state_text)
            warns = [r.getMessage() for r in records if r.levelno == logging.WARNING]
            self.assertTrue(any("[dry-run]" in m and "unit-b.service" in m for m in warns))

            # Dry-run recovery logs intent but never starts units or mutates state
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "40",
                    "status": "Charging",
                    "current_now": "1500000",
                    "voltage_now": "3900000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, [])
            self.assertEqual(ctrl.start_calls, [])
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["unit-a.service"])
            self.assertEqual(state_file.read_text(encoding="utf-8"), initial_state_text)

    def test_weak_charger_warning_rate_limited_and_toggleable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "state.json"
            clock = FakeClock(6000.0)
            logger, records = _make_logger()
            ctrl = FakeController()
            cfg = hbg.GuardConfig(warn_weak_charger=True)

            _write_sysfs(
                sysfs,
                battery={"present": "1", "capacity": "55", "status": "Not charging", "current_now": "-900000", "voltage_now": "3850000"},
                usb={"online": "1", "usb_type": "Unknown [SDP] DCP", "input_current_limit": "500000"},
                typec_partner_pd="no",
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)

            def _weak_warns() -> list[str]:
                return [r.getMessage() for r in records if r.levelno == logging.WARNING and "weak charger detected" in r.getMessage()]

            guard.step()
            self.assertEqual(len(_weak_warns()), 1)

            clock.advance(600.0)  # 10 min < 15 min -> suppressed
            guard.step()
            self.assertEqual(len(_weak_warns()), 1)

            clock.advance(299.0)  # 899s < 900s -> still suppressed
            guard.step()
            self.assertEqual(len(_weak_warns()), 1)

            clock.advance(1.0)  # 900s -> warns again
            guard.step()
            self.assertEqual(len(_weak_warns()), 2)

            # Swap to healthy PD charger -> clears rate-limit so next weak event warns immediately
            _write_sysfs(
                sysfs,
                battery={"status": "Charging", "current_now": "1500000"},
                usb={"usb_type": "Unknown [PD_PPS]", "input_current_limit": "3000000"},
                typec_partner_pd="yes",
            )
            clock.advance(15.0)
            guard.step()

            _write_sysfs(
                sysfs,
                battery={"status": "Not charging", "current_now": "-900000"},
                usb={"usb_type": "Unknown [SDP]", "input_current_limit": "500000"},
                typec_partner_pd="no",
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(len(_weak_warns()), 3)

            # Disabled WARN_WEAK_CHARGER=0 produces no warnings
            logger2, records2 = _make_logger()
            guard_quiet = hbg.BrownoutGuard(
                hbg.GuardConfig(warn_weak_charger=False),
                sysfs_root=sysfs,
                state_file=root / "state2.json",
                controller=ctrl,
                clock=clock,
                logger=logger2,
            )
            guard_quiet.step()
            self.assertEqual([r for r in records2 if "weak charger detected" in r.getMessage()], [])

    def test_resume_on_recover_zero_manual_resume_not_undone_by_healthy_discharge(self) -> None:
        """Test A: RESUME_ON_RECOVER=0 -> shed -> sustained recovery -> CLI --resume -> healthy discharge."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(9000.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=60,
                voltage_sustained_seconds=15,
                recover_seconds=30,
                resume_on_recover=False,
                shed_units=("frigate-camera.service", "worker.service"),
            )

            # 1) Sustained low-SOC drain triggers shed
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "12",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3550000",
                },
                usb={"online": "1", "usb_type": "Unknown [SDP]", "input_current_limit": "500000"},
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            clock.advance(60.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertFalse(guard.state.awaiting_manual_resume)
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])

            # 2) Battery recovers and holds for full 30s with RESUME_ON_RECOVER=0
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "50",
                    "status": "Charging",
                    "current_now": "1800000",
                    "voltage_now": "3850000",
                },
                usb={"online": "1", "usb_type": "Unknown [PD_PPS]", "input_current_limit": "3000000"},
                typec_partner_pd="yes",
            )
            clock.advance(15.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)  # still in 30s recovery hold

            clock.advance(30.0)
            guard.step()
            # Recovery completed: no longer actively shedding, but shed_units preserved for manual --resume
            self.assertFalse(guard.state.shed_active)
            self.assertTrue(guard.state.awaiting_manual_resume)
            self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])
            self.assertEqual(ctrl.start_calls, [])
            saved_recovered = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertFalse(saved_recovered["shed_active"])
            self.assertTrue(saved_recovered["awaiting_manual_resume"])
            self.assertEqual(saved_recovered["shed_units"], ["frigate-camera.service"])

            # Verify status output reflects awaiting manual resume cleanly
            report = hbg.build_status_report(cfg, sysfs_root=sysfs, state_file=state_file, clock=clock, logger=logger)
            self.assertFalse(report["state"]["shed_active"])
            self.assertTrue(report["state"]["awaiting_manual_resume"])
            self.assertIn("awaiting manual --resume", hbg.format_status_human(report))

            # 3) External CLI --resume clears state file and restarts the shed unit
            rc = hbg.main(
                [
                    "--resume",
                    "--sysfs-root",
                    str(sysfs),
                    "--state-file",
                    str(state_file),
                    "--shed-units",
                    "frigate-camera.service,worker.service",
                ],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(ctrl.start_calls, ["frigate-camera.service"])
            self.assertIn("frigate-camera.service", ctrl.active)
            saved_resumed = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertFalse(saved_resumed["shed_active"])
            self.assertFalse(saved_resumed["awaiting_manual_resume"])
            self.assertEqual(saved_resumed["shed_units"], [])

            # 4) Daemon's next step() sees healthy battery + one brief discharge reading (50% SOC, 3.85V, -200mA):
            # MUST NOT undo manual resume or stop the service!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "50",
                    "status": "Discharging",
                    "current_now": "-200000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertFalse(guard.state.shed_active)
            self.assertFalse(guard.state.awaiting_manual_resume)
            self.assertEqual(guard.state.shed_units, [])
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertIn("frigate-camera.service", ctrl.active)

            # 5) Also verify: while awaiting_manual_resume=True (before --resume), a healthy discharge does NOT
            # re-shed newly started units, AND a subsequent sustained brownout merges remaining shed_units.
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "12",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3550000",
                },
            )
            clock.advance(15.0)
            guard.step()
            clock.advance(60.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])

            # Complete recovery again with RESUME_ON_RECOVER=0 -> awaiting_manual_resume=True
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "50",
                    "status": "Charging",
                    "current_now": "1800000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            guard.step()
            clock.advance(30.0)
            guard.step()
            self.assertFalse(guard.state.shed_active)
            self.assertTrue(guard.state.awaiting_manual_resume)

            # worker.service becomes active; single healthy discharge reading MUST NOT stop it
            ctrl.active.add("worker.service")
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "50",
                    "status": "Discharging",
                    "current_now": "-200000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertIn("worker.service", ctrl.active)
            self.assertFalse(guard.state.shed_active)
            self.assertTrue(guard.state.awaiting_manual_resume)
            self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])

            # Fresh sustained low-SOC drain stops worker.service and merges with preserved shed_units
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "12",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3550000",
                },
            )
            clock.advance(15.0)
            guard.step()
            clock.advance(60.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertFalse(guard.state.awaiting_manual_resume)
            self.assertNotIn("worker.service", ctrl.active)
            self.assertEqual(guard.state.shed_units, ["frigate-camera.service", "worker.service"])

    def test_external_manual_resume_or_state_delete_during_active_shed_syncs_daemon(self) -> None:
        """Test B: Daemon sheds -> external CLI --resume (or state deletion) without recovery -> daemon syncs."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(9500.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=60,
                voltage_sustained_seconds=15,
                recover_seconds=30,
                resume_on_recover=True,
                shed_units=("frigate-camera.service",),
            )

            # 1) Daemon sheds (active shed, recovery has NOT completed)
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3550000",
                },
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            clock.advance(60.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertNotIn("frigate-camera.service", ctrl.active)

            # 2) External CLI --resume runs while daemon still has cached shed_active=True
            rc = hbg.main(
                ["--resume", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc, 0)
            self.assertIn("frigate-camera.service", ctrl.active)
            self.assertTrue(guard.state.shed_active)  # daemon cache not yet polled

            # 3) Daemon's next step() sees healthy SOC/voltage + single discharge reading:
            # MUST sync from disk and MUST NOT stop the resumed service!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "50",
                    "status": "Discharging",
                    "current_now": "-200000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertFalse(guard.state.shed_active)
            self.assertFalse(guard.state.awaiting_manual_resume)
            self.assertEqual(guard.state.shed_units, [])
            self.assertIsNone(guard.state.recover_since_mono)
            self.assertIsNone(guard.state.low_soc_since_mono)
            self.assertIsNone(guard.state.voltage_since_mono)
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertIn("frigate-camera.service", ctrl.active)

            # 4) Also verify deleting state_file externally while daemon has cached shed_active=True
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3550000",
                },
            )
            clock.advance(15.0)
            guard.step()
            clock.advance(60.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(len(ctrl.stop_calls), 2)

            state_file.unlink()
            ctrl.active.add("frigate-camera.service")
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "50",
                    "status": "Discharging",
                    "current_now": "-200000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertFalse(guard.state.shed_active)
            self.assertFalse(guard.state.awaiting_manual_resume)
            self.assertEqual(guard.state.shed_units, [])
            self.assertEqual(len(ctrl.stop_calls), 2)
            self.assertIn("frigate-camera.service", ctrl.active)

    def test_shed_enforced_continuously_through_recovery_hold(self) -> None:
        """Test C: Unit started during 30s recovery hold is stopped/recorded immediately, resumed after full 30s."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(10000.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active={"unit-a.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=0,
                voltage_sustained_seconds=0,
                recover_seconds=30,
                resume_on_recover=True,
                shed_units=("unit-a.service", "unit-b.service"),
            )

            # 1) Trigger initial shed (stops unit-a.service)
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3500000",
                },
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(ctrl.stop_calls, ["unit-a.service"])
            self.assertEqual(guard.state.shed_units, ["unit-a.service"])

            # 2) t0: Battery enters recovery condition -> recover_since starts, 30s hold begins
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "35",
                    "status": "Charging",
                    "current_now": "1800000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            recover_t0 = clock()
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(guard.state.recover_since_mono, recover_t0)
            self.assertEqual(ctrl.start_calls, [])

            # 3) t0 + 10s (recovery hold still in progress): unit-b.service becomes active!
            # Daemon MUST immediately stop and record unit-b.service on that poll while preserving recover_since.
            ctrl.active.add("unit-b.service")
            clock.advance(10.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(ctrl.stop_calls, ["unit-a.service", "unit-b.service"])
            self.assertEqual(ctrl.active, set())
            self.assertEqual(guard.state.shed_units, ["unit-a.service", "unit-b.service"])
            self.assertEqual(guard.state.recover_since_mono, recover_t0)
            self.assertEqual(ctrl.start_calls, [])
            saved_hold = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertTrue(saved_hold["shed_active"])
            self.assertEqual(saved_hold["shed_units"], ["unit-a.service", "unit-b.service"])
            self.assertEqual(saved_hold["recover_since_mono"], recover_t0)

            # 4) t0 + 29s: still < 30s -> must NOT resume yet
            clock.advance(19.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(ctrl.start_calls, [])

            # 5) t0 + 30s: full 30s recovery hold completes -> resumes ALL shed units in order
            clock.advance(1.0)
            guard.step()
            self.assertFalse(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, [])
            self.assertEqual(ctrl.start_calls, ["unit-a.service", "unit-b.service"])
            self.assertEqual(ctrl.active, {"unit-a.service", "unit-b.service"})

    @unittest.skipIf(os.name != "posix", "POSIX flock test requires Linux/POSIX")
    def test_posix_state_file_lock_serializes_step_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = _write_sysfs(
                root / "sys",
                battery={"present": "1", "capacity": "70", "status": "Not charging", "current_now": "0", "voltage_now": "4050000"},
            )
            state_file = root / "run" / "state.json"
            logger, _ = _make_logger()
            guard = hbg.BrownoutGuard(
                hbg.GuardConfig(),
                sysfs_root=sysfs,
                state_file=state_file,
                controller=FakeController(),
                logger=logger,
            )
            cli_guard = hbg.BrownoutGuard(
                hbg.GuardConfig(),
                sysfs_root=sysfs,
                state_file=state_file,
                controller=FakeController(),
                logger=logger,
            )

            step_done = threading.Event()
            resume_done = threading.Event()

            with hbg.state_file_lock(state_file, logger=logger):
                t_step = threading.Thread(target=lambda: (guard.step(), step_done.set()))
                t_resume = threading.Thread(target=lambda: (cli_guard.resume_shed_units(manual=True), resume_done.set()))
                t_step.start()
                t_resume.start()
                self.assertFalse(step_done.wait(timeout=0.15))
                self.assertFalse(resume_done.wait(timeout=0.05))

            self.assertTrue(step_done.wait(timeout=5.0))
            self.assertTrue(resume_done.wait(timeout=5.0))
            t_step.join(timeout=5.0)
            t_resume.join(timeout=5.0)

    def test_failed_state_save_enospc_retains_shed_units_and_retries_save(self) -> None:
        """ENOSPC during state save retains in-memory shed_units, retries persistence, and still syncs external changes."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(11000.0)
            logger, records = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=60,
                voltage_sustained_seconds=15,
                recover_seconds=30,
                resume_on_recover=True,
                shed_units=("frigate-camera.service",),
            )

            # Part A: state_file already exists on disk with pre-shed stale state (low_soc timer only)
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "12",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3550000",
                },
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)

            # Poll 1 (t=0): starts low_soc timer and writes initial non-shed state to disk
            guard.step()
            self.assertFalse(guard.state.shed_active)
            self.assertEqual(guard.state.shed_units, [])
            self.assertTrue(state_file.is_file())
            stale_disk_bytes = state_file.read_bytes()
            stale_disk_json = json.loads(stale_disk_bytes.decode("utf-8"))
            self.assertFalse(stale_disk_json["shed_active"])
            self.assertEqual(stale_disk_json["shed_units"], [])

            # Poll 2 (t=60): unit stops cleanly, then save_state fails with ENOSPC
            clock.advance(60.0)
            enospc_active = True
            save_attempts = 0
            real_save_state = hbg.save_state

            def _flaky_save_state(path: pathlib.Path, state: hbg.GuardState, now_mono: float) -> None:
                nonlocal save_attempts
                save_attempts += 1
                if enospc_active:
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_save_state(path, state, now_mono)

            with mock.patch.object(hbg, "save_state", side_effect=_flaky_save_state):
                guard.step()
                self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
                self.assertNotIn("frigate-camera.service", ctrl.active)
                self.assertTrue(guard.state.shed_active)
                self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])
                self.assertTrue(guard._state_dirty)
                self.assertEqual(save_attempts, 1)
                self.assertEqual(state_file.read_bytes(), stale_disk_bytes)

                # Poll 3 (t=75): ENOSPC still active -> must NOT clobber in-memory state with stale disk file,
                # and must retry save_state even though no new state fields changed on this poll
                clock.advance(15.0)
                guard.step()
                self.assertTrue(guard.state.shed_active)
                self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])
                self.assertTrue(guard._state_dirty)
                self.assertEqual(save_attempts, 2)
                self.assertEqual(state_file.read_bytes(), stale_disk_bytes)

                # Poll 4 (t=90): ENOSPC clears -> retains in-memory state and retries save_state successfully
                enospc_active = False
                clock.advance(15.0)
                guard.step()
                self.assertTrue(guard.state.shed_active)
                self.assertEqual(guard.state.shed_units, ["frigate-camera.service"])
                self.assertFalse(guard._state_dirty)
                self.assertEqual(save_attempts, 3)

            persisted = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertTrue(persisted["shed_active"])
            self.assertEqual(persisted["shed_units"], ["frigate-camera.service"])
            warns = [r.getMessage() for r in records if r.levelno == logging.WARNING]
            self.assertTrue(any("retry on next poll" in m for m in warns))

            # External CLI --resume now finds the persisted shed unit and restarts it
            rc = hbg.main(
                ["--resume", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(ctrl.start_calls, ["frigate-camera.service"])
            self.assertIn("frigate-camera.service", ctrl.active)
            resumed_disk = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertFalse(resumed_disk["shed_active"])
            self.assertEqual(resumed_disk["shed_units"], [])

            # Poll 5 (t=105): genuine external CLI --resume (changed disk bytes) synchronizes immediately into daemon
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "50",
                    "status": "Discharging",
                    "current_now": "-200000",
                    "voltage_now": "3850000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertFalse(guard.state.shed_active)
            self.assertFalse(guard.state.awaiting_manual_resume)
            self.assertEqual(guard.state.shed_units, [])
            self.assertFalse(guard._state_dirty)
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertIn("frigate-camera.service", ctrl.active)

            # Part B: state_file initially absent when ENOSPC hits after stop; daemon retains shed unit
            # across polls and still resumes it on power recovery, then flushes cleared state once space returns
            state_file2 = root / "run" / "state_absent.json"
            ctrl2 = FakeController(active={"worker.service"})
            cfg2 = hbg.GuardConfig(
                sustained_seconds=0,
                voltage_sustained_seconds=0,
                recover_seconds=0,
                resume_on_recover=True,
                shed_units=("worker.service",),
            )
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3500000",
                },
            )
            guard2 = hbg.BrownoutGuard(cfg2, sysfs_root=sysfs, state_file=state_file2, controller=ctrl2, clock=clock, logger=logger)
            enospc2 = True

            def _flaky_save_state2(path: pathlib.Path, state: hbg.GuardState, now_mono: float) -> None:
                if enospc2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_save_state(path, state, now_mono)

            with mock.patch.object(hbg, "save_state", side_effect=_flaky_save_state2):
                # Shed stops worker.service, state_file2 still absent due to ENOSPC
                guard2.step()
                self.assertEqual(ctrl2.stop_calls, ["worker.service"])
                self.assertFalse(state_file2.exists())
                self.assertTrue(guard2.state.shed_active)
                self.assertEqual(guard2.state.shed_units, ["worker.service"])
                self.assertTrue(guard2._state_dirty)

                # Next poll while still absent on disk: must NOT reset guard2.state to empty
                clock.advance(15.0)
                guard2.step()
                self.assertTrue(guard2.state.shed_active)
                self.assertEqual(guard2.state.shed_units, ["worker.service"])
                self.assertTrue(guard2._state_dirty)

                # Power recovers while ENOSPC is still active: daemon still restarts worker.service from memory
                _write_sysfs(
                    sysfs,
                    battery={
                        "present": "1",
                        "capacity": "40",
                        "status": "Charging",
                        "current_now": "1800000",
                        "voltage_now": "3900000",
                    },
                )
                clock.advance(15.0)
                guard2.step()
                self.assertEqual(ctrl2.start_calls, ["worker.service"])
                self.assertIn("worker.service", ctrl2.active)
                self.assertFalse(guard2.state.shed_active)
                self.assertEqual(guard2.state.shed_units, [])
                self.assertTrue(guard2._state_dirty)

                # Once ENOSPC clears, next poll flushes cleared state cleanly
                enospc2 = False
                clock.advance(15.0)
                guard2.step()
                self.assertFalse(guard2._state_dirty)
                self.assertTrue(state_file2.is_file())
                final2 = json.loads(state_file2.read_text(encoding="utf-8"))
                self.assertFalse(final2["shed_active"])
                self.assertEqual(final2["shed_units"], [])


class TestEdgeCasesAndCLI(unittest.TestCase):
    def test_batteryless_and_present_zero_stay_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            empty_sysfs = root / "sys_empty"
            empty_sysfs.mkdir()
            state_file = root / "state.json"
            logger, records = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})

            # Missing /sys/class/power_supply/battery -> --once exits 0, no units touched
            rc = hbg.main(
                ["--once", "--sysfs-root", str(empty_sysfs), "--state-file", str(state_file)],
                env={},
                controller=ctrl,
                logger=logger,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(ctrl.stop_calls, [])

            # Battery present=0 -> logs once in daemon loop, stays healthy
            sysfs_p0 = _write_sysfs(root / "sys_p0", battery={"present": "0", "capacity": "0"})
            logger2, records2 = _make_logger()
            guard = hbg.BrownoutGuard(
                hbg.GuardConfig(poll_interval_seconds=1),
                sysfs_root=sysfs_p0,
                state_file=state_file,
                controller=ctrl,
                logger=logger2,
            )
            guard.step()
            guard.step()
            idle_msgs = [r.getMessage() for r in records2 if "no battery present" in r.getMessage()]
            self.assertEqual(len(idle_msgs), 1)

    def test_corrupt_telemetry_and_corrupt_state_file_never_crash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = _write_sysfs(
                root / "sys",
                battery={
                    "present": "1",
                    "capacity": "CORRUPT",
                    "status": "Not charging",
                    "voltage_now": "BAD_VOLT",
                    "current_now": "NaN",
                },
            )
            state_file = root / "state.json"
            state_file.write_text("{corrupt json", encoding="utf-8")
            logger, records = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})

            guard = hbg.BrownoutGuard(
                hbg.GuardConfig(sustained_seconds=0, voltage_sustained_seconds=0),
                sysfs_root=sysfs,
                state_file=state_file,
                controller=ctrl,
                logger=logger,
            )
            tel, assess = guard.step()
            self.assertTrue(tel.battery_present)
            self.assertIsNone(assess)
            self.assertEqual(ctrl.stop_calls, [])
            warns = [r.getMessage() for r in records if r.levelno == logging.WARNING]
            self.assertTrue(any("corrupt state file" in m for m in warns))
            self.assertTrue(any("telemetry warning" in m for m in warns))

            # Tampered state file with invalid unit name is sanitized on load
            state_file.write_text(
                json.dumps({"shed_active": True, "shed_units": ["../evil.service", "good.service"]}),
                encoding="utf-8",
            )
            loaded = hbg.load_state(state_file, logger=logger)
            self.assertEqual(loaded.shed_units, ["good.service"])

            # Corrupt voltage_now while charging at 30% blocks premature recovery
            _write_sysfs(
                root / "sys",
                battery={
                    "present": "1",
                    "capacity": "30",
                    "status": "Charging",
                    "voltage_now": "BAD_VOLT",
                    "current_now": "1500000",
                },
            )
            tel2 = hbg.read_power_telemetry(root / "sys")
            assess2 = hbg.assess_power(tel2, hbg.GuardConfig())
            self.assertFalse(assess2.recovery_condition)

    def test_cli_status_json_human_and_dry_run_side_effect_free(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = _write_sysfs(
                root / "sys",
                battery={
                    "present": "1",
                    "capacity": "12",
                    "status": "Not charging",
                    "current_now": "-1131250",
                    "voltage_now": "3400000",
                },
                usb={
                    "online": "1",
                    "usb_type": "Unknown [SDP] DCP",
                    "input_current_limit": "500000",
                },
                typec_partner_pd="no",
            )
            state_file = root / "state.json"
            ctrl = FakeController(active={"frigate-camera.service"})
            logger, _ = _make_logger()
            clock = FakeClock(7000.0)

            # --dry-run --once with 0s thresholds must NOT stop units and must NOT create state file
            rc = hbg.main(
                [
                    "--once",
                    "--dry-run",
                    "--sustained-seconds",
                    "0",
                    "--voltage-sustained-seconds",
                    "0",
                    "--sysfs-root",
                    str(sysfs),
                    "--state-file",
                    str(state_file),
                ],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(ctrl.stop_calls, [])
            self.assertFalse(state_file.exists())

            # --status --json produces pure valid JSON on stdout
            out_json = io.StringIO()
            with contextlib.redirect_stdout(out_json):
                rc_json = hbg.main(
                    ["--status", "--json", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                    env={},
                    clock=clock,
                    logger=logger,
                )
            self.assertEqual(rc_json, 0)
            payload = json.loads(out_json.getvalue())
            self.assertTrue(payload["battery_present"])
            self.assertEqual(payload["telemetry"]["capacity_percent"], 12)
            self.assertEqual(payload["telemetry"]["voltage_mv"], 3400)
            self.assertTrue(payload["assessment"]["is_draining"])
            self.assertTrue(payload["assessment"]["is_weak_charger"])
            self.assertEqual(payload["config"]["shed_soc"], 15)

            # --status (human readable)
            out_txt = io.StringIO()
            with contextlib.redirect_stdout(out_txt):
                rc_txt = hbg.main(
                    ["--status", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                    env={},
                    clock=clock,
                    logger=logger,
                )
            self.assertEqual(rc_txt, 0)
            self.assertIn("Headless-Phone Brownout Guard Status", out_txt.getvalue())
            self.assertIn("weak_charger=YES", out_txt.getvalue())

            # --json without --status is rejected by argparse
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    hbg.main(["--once", "--json"])
                self.assertEqual(cm.exception.code, 2)

    def test_once_mode_tracks_sustained_duration_via_state_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = _write_sysfs(
                root / "sys",
                battery={"present": "1", "capacity": "13", "status": "Not charging", "current_now": "-900000", "voltage_now": "3600000"},
            )
            state_file = root / "state.json"
            ctrl = FakeController(active={"frigate-camera.service"})
            logger, _ = _make_logger()
            clock = FakeClock(8000.0)

            rc1 = hbg.main(
                ["--once", "--sustained-seconds", "60", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(ctrl.stop_calls, [])

            clock.advance(60.0)
            rc2 = hbg.main(
                ["--once", "--sustained-seconds", "60", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])

    def test_daemon_clean_stop_via_event(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = _write_sysfs(
                root / "sys",
                battery={"present": "1", "capacity": "70", "status": "Not charging", "current_now": "0", "voltage_now": "4050000"},
            )
            logger, _ = _make_logger()
            guard = hbg.BrownoutGuard(
                hbg.GuardConfig(poll_interval_seconds=60),
                sysfs_root=sysfs,
                state_file=root / "state.json",
                controller=FakeController(),
                logger=logger,
            )
            stop_event = threading.Event()
            # Trigger stop shortly after daemon enters wait()
            timer = threading.Timer(0.05, stop_event.set)
            timer.start()
            try:
                rc = hbg.run_daemon(guard, stop_event=stop_event, install_signals=False)
            finally:
                timer.cancel()
            self.assertEqual(rc, 0)

    @unittest.skipIf(os.name != "posix", "POSIX SIGTERM subprocess test requires Linux/POSIX")
    def test_daemon_sigterm_clean_exit_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = _write_sysfs(
                root / "sys",
                battery={"present": "1", "capacity": "70", "status": "Not charging", "current_now": "0", "voltage_now": "4050000"},
            )
            state_file = root / "state.json"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--poll-interval-seconds",
                    "60",
                    "--sysfs-root",
                    str(sysfs),
                    "--state-file",
                    str(state_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stderr is not None
                startup_line = proc.stderr.readline()
                self.assertIn("starting brownout guard daemon", startup_line)
                proc.send_signal(signal.SIGTERM)
                _stdout, rest_stderr = proc.communicate(timeout=5.0)
                stderr = startup_line + rest_stderr
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
            self.assertEqual(proc.returncode, 0, f"stderr={stderr!r}")
            self.assertIn("shutting down cleanly", stderr)

    def test_systemd_controller_subprocess_invocation_and_safety(self) -> None:
        ctrl = hbg.SystemdController(systemctl_bin="systemctl")

        def _fake_run(cmd, **kwargs):
            self.assertFalse(kwargs.get("shell", False))
            if cmd[1] == "is-active":
                self.assertEqual(cmd, ["systemctl", "is-active", "--quiet", "--", "frigate-camera.service"])
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1] == "is-enabled":
                self.assertEqual(cmd, ["systemctl", "is-enabled", "--", "frigate-camera.service"])
                return subprocess.CompletedProcess(cmd, 1, "masked\n", "")
            if cmd[1] == "stop":
                self.assertEqual(cmd, ["systemctl", "stop", "--", "frigate-camera.service"])
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1] == "start":
                self.assertEqual(cmd, ["systemctl", "start", "--", "frigate-camera.service"])
                return subprocess.CompletedProcess(cmd, 1, "", "Unit failed")
            if cmd[1] == "poweroff":
                self.assertEqual(cmd, ["systemctl", "poweroff", "--no-block"])
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch.object(hbg.subprocess, "run", side_effect=_fake_run):
            self.assertTrue(ctrl.is_active("frigate-camera.service"))
            self.assertEqual(ctrl.is_enabled_state("frigate-camera.service"), "masked")
            self.assertEqual(ctrl.stop("frigate-camera.service"), (True, ""))
            ok, err = ctrl.start("frigate-camera.service")
            self.assertFalse(ok)
            self.assertIn("Unit failed", err)
            self.assertEqual(ctrl.poweroff(), (True, ""))

        with mock.patch.object(
            hbg.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["systemctl", "poweroff", "--no-block"], 1, "", "Access denied"),
        ):
            ok_po, err_po = ctrl.poweroff()
            self.assertFalse(ok_po)
            self.assertIn("Access denied", err_po)

        # Reject unsafe unit names before calling subprocess
        with self.assertRaises(hbg.ConfigError):
            ctrl.stop("--all")
        with self.assertRaises(hbg.ConfigError):
            ctrl.start("../bad.service")

    def test_external_manual_resume_reconciles_unsaved_units_stopped_during_enospc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(7100.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active={"unit-a.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=15,
                voltage_sustained_seconds=15,
                recover_seconds=30,
                shed_units=("unit-a.service", "unit-b.service"),
            )
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3400000",
                },
                usb={"online": "1", "usb_type": "[SDP]", "input_current_limit": "500000"},
            )
            daemon = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)

            # 1. Shed and persist unit-a.service to disk.
            daemon.step()
            clock.advance(15.0)
            daemon.step()
            self.assertEqual(daemon.state.shed_units, ["unit-a.service"])
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["shed_units"], ["unit-a.service"])

            # 2. unit-b.service starts while ENOSPC prevents saving state; daemon stops unit-b in memory!
            ctrl.active.add("unit-b.service")
            real_save = hbg.save_state

            def fail_enospc(*_args, **_kwargs):
                raise OSError(errno.ENOSPC, "No space left on device")

            with mock.patch.object(hbg, "save_state", side_effect=fail_enospc):
                clock.advance(15.0)
                daemon.step()
            self.assertNotIn("unit-b.service", ctrl.active)
            self.assertEqual(daemon.state.shed_units, ["unit-a.service", "unit-b.service"])
            # Disk still has stale ["unit-a.service"] because save failed.
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["shed_units"], ["unit-a.service"])

            # 3. Space returns, battery is now healthy, and external CLI --resume runs.
            # CLI sees only unit-a.service on disk, starts unit-a.service, and clears state_file.
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "60",
                    "status": "Charging",
                    "current_now": "1500000",
                    "voltage_now": "3900000",
                },
                usb={"online": "1", "usb_type": "[PD]", "input_current_limit": "2200000"},
            )
            cli_guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            ok_cli, resumed_cli, _sk, _fl = cli_guard.resume_shed_units(manual=True)
            self.assertTrue(ok_cli)
            self.assertEqual(resumed_cli, ["unit-a.service"])
            self.assertIn("unit-a.service", ctrl.active)
            self.assertNotIn("unit-b.service", ctrl.active)

            # 4. Daemon's next poll detects external resume AND reconciles unsaved unit-b.service!
            clock.advance(15.0)
            daemon.step()
            self.assertIn("unit-b.service", ctrl.active)
            self.assertEqual(daemon.state.shed_units, [])
            self.assertFalse(daemon.state.shed_active)
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["shed_units"], [])
            _ = real_save

    def test_automatic_recovery_retains_and_retries_unit_that_failed_to_start(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(7200.0)
            logger, _ = _make_logger()
            ctrl = FakeController(
                active={"unit-a.service", "unit-b.service"},
                fail_start={"unit-b.service"},
            )
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=15,
                voltage_sustained_seconds=15,
                recover_seconds=30,
                resume_on_recover=True,
                shed_units=("unit-a.service", "unit-b.service"),
            )
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3400000",
                },
                usb={"online": "1", "usb_type": "[SDP]", "input_current_limit": "500000"},
            )
            daemon = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)

            # Shed both units
            daemon.step()
            clock.advance(15.0)
            daemon.step()
            self.assertEqual(daemon.state.shed_units, ["unit-a.service", "unit-b.service"])

            # Recover power for 30s: unit-a starts, unit-b transiently fails to start!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "40",
                    "status": "Charging",
                    "current_now": "1500000",
                    "voltage_now": "3850000",
                },
                usb={"online": "1", "usb_type": "[PD]", "input_current_limit": "2200000"},
            )
            clock.advance(15.0)
            daemon.step()
            clock.advance(30.0)
            daemon.step()

            # unit-a is up; unit-b MUST still be retained in shed_units (both in memory and on disk)!
            self.assertIn("unit-a.service", ctrl.active)
            self.assertNotIn("unit-b.service", ctrl.active)
            self.assertFalse(daemon.state.shed_active)
            self.assertEqual(daemon.state.shed_units, ["unit-b.service"])
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["shed_units"], ["unit-b.service"])

            # Manual --resume also sees unit-b if transient error clears (test auto-retry on next healthy poll first)
            ctrl.fail_start.clear()
            clock.advance(15.0)
            daemon.step()
            self.assertIn("unit-b.service", ctrl.active)
            self.assertEqual(daemon.state.shed_units, [])
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["shed_units"], [])

    def test_manual_resume_reaches_daemon_when_first_shed_state_write_failed_enospc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(7300.0)
            logger, _ = _make_logger()
            ctrl = FakeController(active={"worker.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=15,
                voltage_sustained_seconds=15,
                recover_seconds=30,
                resume_on_recover=False,
                shed_units=("worker.service",),
            )
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3400000",
                },
                usb={"online": "1", "usb_type": "[SDP]", "input_current_limit": "500000"},
            )
            daemon = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)

            def fail_enospc(*_args, **_kwargs):
                raise OSError(errno.ENOSPC, "No space left on device")

            # 1. First shed + recovery both happen while ENOSPC prevents ANY state_file write!
            with mock.patch.object(hbg, "save_state", side_effect=fail_enospc):
                daemon.step()
                clock.advance(15.0)
                daemon.step()
                self.assertNotIn("worker.service", ctrl.active)
                self.assertEqual(daemon.state.shed_units, ["worker.service"])
                self.assertFalse(state_file.exists())

                # Power recovers under RESUME_ON_RECOVER=0 while ENOSPC continues.
                _write_sysfs(
                    sysfs,
                    battery={
                        "present": "1",
                        "capacity": "60",
                        "status": "Charging",
                        "current_now": "1500000",
                        "voltage_now": "3900000",
                    },
                    usb={"online": "1", "usb_type": "[PD]", "input_current_limit": "2200000"},
                )
                clock.advance(15.0)
                daemon.step()
                clock.advance(30.0)
                daemon.step()
                self.assertTrue(daemon.state.awaiting_manual_resume)
                self.assertFalse(state_file.exists())

                # While ENOSPC is still active, CLI --resume MUST report failure (cannot signal daemon).
                cli_enospc = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
                ok_fail, _r, _s, _f = cli_enospc.resume_shed_units(manual=True)
                self.assertFalse(ok_fail)

            # 2. Space returns. External CLI --resume sees no persisted shed_units, MUST persist
            #    an explicit manual resume request so the daemon detects it!
            cli_guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            ok_cli, _r2, _s2, _f2 = cli_guard.resume_shed_units(manual=True)
            self.assertTrue(ok_cli)
            self.assertTrue(state_file.is_file())
            disk_after_cli = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIsNotNone(disk_after_cli.get("manual_resume_id"))

            # 3. Daemon's next poll observes the explicit manual resume request and restarts worker.service!
            clock.advance(15.0)
            daemon.step()
            self.assertIn("worker.service", ctrl.active)
            self.assertEqual(daemon.state.shed_units, [])
            self.assertFalse(daemon.state.shed_active)
            self.assertFalse(daemon.state.awaiting_manual_resume)

    def test_dual_battery_fallback_when_primary_lacks_readings_or_not_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # Case 1: primary `battery` exists with present=1 but missing/ENODATA capacity & voltage_now;
            # secondary `dualbatt` has valid critical readings -> fallback preserves brownout protection!
            sysfs_enodata = root / "sys_enodata"
            _write_sysfs(
                sysfs_enodata,
                battery={"type": "Battery", "present": "1", "status": "Discharging"},
                extra_ps={
                    "dualbatt": {
                        "type": "Battery",
                        "present": "1",
                        "capacity": "11",
                        "voltage_now": "3400000",
                        "current_now": "-850000",
                        "temp": "305",
                    }
                },
            )
            tel1 = hbg.read_power_telemetry(sysfs_enodata)
            self.assertTrue(tel1.battery_present)
            self.assertEqual(tel1.capacity, 11)
            self.assertEqual(tel1.voltage_uv, 3400000)
            self.assertEqual(tel1.current_ua, -850000)
            self.assertEqual(tel1.temp_decidegc, 305)

            # Case 2: primary `battery` reports present=0 while `dualbatt` reports present=1
            sysfs_alt = root / "sys_alt"
            _write_sysfs(
                sysfs_alt,
                battery={"type": "Battery", "present": "0"},
                extra_ps={
                    "dualbatt": {
                        "type": "Battery",
                        "present": "1",
                        "capacity": "12",
                        "status": "Discharging",
                        "voltage_now": "3420000",
                        "current_now": "-700000",
                    }
                },
            )
            tel2 = hbg.read_power_telemetry(sysfs_alt)
            self.assertTrue(tel2.battery_present)
            self.assertEqual(tel2.battery_supply, "dualbatt")
            self.assertEqual(tel2.capacity, 12)
            self.assertEqual(tel2.voltage_uv, 3420000)

    def test_critical_low_soc_poweroff_sustained_cooldown_and_retry(self) -> None:
        """Sustained drain <= POWEROFF_SOC triggers graceful poweroff even after units are already shed."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(9000.0)
            logger, records = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                recover_soc=25,
                critical_voltage_mv=3450,
                recover_voltage_mv=3650,
                sustained_seconds=30,
                voltage_sustained_seconds=15,
                poweroff_enabled=True,
                poweroff_soc=5,
                poweroff_voltage_mv=3250,
                poweroff_sustained_seconds=60,
                poweroff_voltage_sustained_seconds=30,
            )
            # 1. Drain to 10% -> shed frigate-camera.service, no poweroff countdown yet
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Discharging",
                    "current_now": "-600000",
                    "voltage_now": "3550000",
                },
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            clock.advance(30.0)
            guard.step()
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertEqual(ctrl.poweroff_calls, 0)
            self.assertIsNone(guard.state.poweroff_soc_since_mono)

            # 2. Battery keeps draining down to 5% while already shed -> countdown starts
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "5",
                    "status": "Discharging",
                    "current_now": "-300000",
                    "voltage_now": "3420000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 0)
            self.assertEqual(guard.state.poweroff_soc_since_mono, clock.now)

            # Still below 60s -> no poweroff yet (polling every 15s keeps sample gap bounded)
            for _ in range(3):
                clock.advance(15.0)
                guard.step()
                self.assertEqual(ctrl.poweroff_calls, 0)

            # 3. At 60s sustained -> first attempt fails transiently, must retry on next poll
            ctrl.fail_poweroff = True
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 1)
            self.assertIsNone(guard.state.poweroff_triggered_mono)

            # 4. Next poll succeeds -> records state and enters cooldown
            ctrl.fail_poweroff = False
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 2)
            self.assertEqual(guard.state.poweroff_reason, "critical_low_soc_drain")
            self.assertIsNotNone(guard.state.poweroff_at)
            self.assertEqual(guard.state.poweroff_triggered_mono, clock.now)
            disk = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(disk["poweroff_reason"], "critical_low_soc_drain")

            # 5. Within 120s cooldown -> must NOT spam repeated systemctl poweroff calls
            for _ in range(7):
                clock.advance(15.0)
                guard.step()
                self.assertEqual(ctrl.poweroff_calls, 2)

            # 6. After 120s cooldown expires if shutdown somehow did not occur -> retries safely
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 3)
            self.assertTrue(any("initiating graceful systemctl poweroff" in r.getMessage() for r in records))

    def test_critical_voltage_poweroff_vs_momentary_dip_and_charger_recovery(self) -> None:
        """Momentary heavy-load voltage dip sheds first without poweroff; sustained low voltage triggers poweroff."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(9500.0)
            logger, records = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            cfg = hbg.GuardConfig(
                voltage_sustained_seconds=15,
                poweroff_enabled=True,
                poweroff_soc=5,
                poweroff_voltage_mv=3250,
                poweroff_sustained_seconds=60,
                poweroff_voltage_sustained_seconds=30,
            )
            # 1. Momentary voltage dip to 3220 mV on weak SDP charger with net drain
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "20",
                    "status": "Not charging",
                    "current_now": "-900000",
                    "voltage_now": "3220000",
                },
                usb={"online": "1", "usb_type": "[SDP]", "input_current_limit": "500000"},
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            clock.advance(15.0)
            guard.step()
            # Shed engaged at 15s, poweroff did NOT fire (< 30s)
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertEqual(ctrl.poweroff_calls, 0)

            # 2. Shedding relieved load -> voltage rebounds to 3520 mV before 30s -> poweroff timer cancels!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "20",
                    "status": "Not charging",
                    "current_now": "-100000",
                    "voltage_now": "3520000",
                },
                usb={"online": "1", "usb_type": "[SDP]", "input_current_limit": "500000"},
            )
            clock.advance(10.0)
            guard.step()
            self.assertIsNone(guard.state.poweroff_voltage_since_mono)
            self.assertEqual(ctrl.poweroff_calls, 0)
            self.assertTrue(any("poweroff countdown cancelled" in r.getMessage() for r in records))

            # 3. Real flat battery: voltage drops to 3200 mV while draining for full 30s -> poweroff fires!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "8",
                    "status": "Discharging",
                    "current_now": "-400000",
                    "voltage_now": "3200000",
                },
                usb={"online": "0"},
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 0)
            clock.advance(30.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 1)
            self.assertEqual(guard.state.poweroff_reason, "critical_poweroff_voltage")

    def test_poweroff_never_triggers_when_charging_stable_or_disabled_or_dry_run(self) -> None:
        """Dead phone charging back up, stable weak charger, POWEROFF_ENABLED=0, and --dry-run never power off."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(10000.0)
            logger, records = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})

            # Case 1: Dead phone plugged into charger at 2% / 3200 mV -> status=Charging, positive current
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "2",
                    "status": "Charging",
                    "current_now": "1200000",
                    "voltage_now": "3200000",
                },
                usb={"online": "1", "usb_type": "[PD]", "input_current_limit": "2000000"},
            )
            cfg = hbg.GuardConfig(poweroff_sustained_seconds=0, poweroff_voltage_sustained_seconds=0)
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            _tel, assess = guard.step()
            assert assess is not None
            self.assertFalse(assess.poweroff_soc_condition)
            self.assertFalse(assess.poweroff_voltage_condition)
            self.assertEqual(ctrl.poweroff_calls, 0)

            # Case 2: Weak charger holding steady (Not charging, current_now=0, not draining) at 4%
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "4",
                    "status": "Not charging",
                    "current_now": "0",
                    "voltage_now": "3240000",
                },
                usb={"online": "1", "usb_type": "[SDP]", "input_current_limit": "500000"},
            )
            clock.advance(15.0)
            _tel2, assess2 = guard.step()
            assert assess2 is not None
            self.assertFalse(assess2.is_draining)
            self.assertFalse(assess2.poweroff_soc_condition)
            self.assertFalse(assess2.poweroff_voltage_condition)
            self.assertEqual(ctrl.poweroff_calls, 0)

            # Case 3: Actively draining at 1% / 3100 mV with POWEROFF_ENABLED=0 -> sheds, NEVER powers off
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "1",
                    "status": "Discharging",
                    "current_now": "-500000",
                    "voltage_now": "3100000",
                },
                usb={"online": "0"},
            )
            cfg_off = hbg.GuardConfig(
                sustained_seconds=0,
                voltage_sustained_seconds=0,
                poweroff_enabled=False,
                poweroff_sustained_seconds=0,
                poweroff_voltage_sustained_seconds=0,
            )
            guard_off = hbg.BrownoutGuard(
                cfg_off,
                sysfs_root=sysfs,
                state_file=root / "run" / "state_off.json",
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            _tel3, assess3 = guard_off.step()
            assert assess3 is not None
            self.assertFalse(assess3.poweroff_soc_condition)
            self.assertFalse(assess3.poweroff_voltage_condition)
            self.assertEqual(ctrl.poweroff_calls, 0)
            self.assertTrue(guard_off.state.shed_active)

            # Case 4: --dry-run with critical draining battery logs would-poweroff without calling poweroff or writing state
            # Use an idle controller (no active shed units) so poweroff evaluates immediately on this poll.
            ctrl_idle = FakeController()
            dry_state = root / "run" / "state_dry.json"
            rc_dry = hbg.main(
                [
                    "--once",
                    "--dry-run",
                    "--poweroff-sustained-seconds",
                    "0",
                    "--poweroff-voltage-sustained-seconds",
                    "0",
                    "--sysfs-root",
                    str(sysfs),
                    "--state-file",
                    str(dry_state),
                ],
                env={},
                controller=ctrl_idle,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc_dry, 0)
            self.assertEqual(ctrl_idle.poweroff_calls, 0)
            self.assertFalse(dry_state.exists())
            self.assertTrue(any("[dry-run] critical low battery" in r.getMessage() for r in records))

    def test_poweroff_once_mode_status_and_charger_cancel(self) -> None:
        """--once persists countdown across polls, --status reports it, and plugging in cancels it."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(11000.0)
            logger, _ = _make_logger()
            ctrl = FakeController()

            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "4",
                    "status": "Discharging",
                    "current_now": "-450000",
                    "voltage_now": "3350000",
                },
                usb={"online": "0"},
            )
            # First --once starts countdown
            rc1 = hbg.main(
                [
                    "--once",
                    "--poweroff-soc",
                    "5",
                    "--poweroff-sustained-seconds",
                    "60",
                    "--sysfs-root",
                    str(sysfs),
                    "--state-file",
                    str(state_file),
                ],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(ctrl.poweroff_calls, 0)

            # Status at +25s shows elapsed countdown in JSON and Poweroff line in human output
            clock.advance(25.0)
            out_json = io.StringIO()
            with contextlib.redirect_stdout(out_json):
                rc_st = hbg.main(
                    ["--status", "--json", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                    env={},
                    clock=clock,
                    logger=logger,
                )
            self.assertEqual(rc_st, 0)
            payload = json.loads(out_json.getvalue())
            self.assertTrue(payload["config"]["poweroff_enabled"])
            self.assertEqual(payload["config"]["poweroff_soc"], 5)
            self.assertEqual(payload["config"]["poweroff_voltage_mv"], 3250)
            self.assertTrue(payload["assessment"]["poweroff_soc_condition"])
            self.assertFalse(payload["assessment"]["poweroff_voltage_condition"])
            self.assertEqual(payload["state"]["poweroff_soc_elapsed_seconds"], 25.0)

            out_human = io.StringIO()
            with contextlib.redirect_stdout(out_human):
                hbg.main(
                    ["--status", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                    env={},
                    clock=clock,
                    logger=logger,
                )
            self.assertIn("Poweroff     : enabled | soc<=5% (60s) | voltage<=3250mV (30s)", out_human.getvalue())
            self.assertIn("Countdowns   :", out_human.getvalue())
            self.assertIn("poweroff_soc=25.0s/60s", out_human.getvalue())

            # Plug in charger at +30s -> countdown cancels cleanly
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "4",
                    "status": "Charging",
                    "current_now": "900000",
                    "voltage_now": "3500000",
                },
                usb={"online": "1", "usb_type": "[PD]", "input_current_limit": "2000000"},
            )
            clock.advance(5.0)
            rc2 = hbg.main(
                ["--once", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                env={},
                controller=ctrl,
                clock=clock,
                logger=logger,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(ctrl.poweroff_calls, 0)
            disk = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIsNone(disk["poweroff_soc_since_mono"])

            # Unplug again and sustain full 60s across regular 15s --once polls -> triggers poweroff
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "3",
                    "status": "Discharging",
                    "current_now": "-450000",
                    "voltage_now": "3200000",
                },
                usb={"online": "0"},
            )
            clock.advance(10.0)
            hbg.main(["--once", "--sysfs-root", str(sysfs), "--state-file", str(state_file)], env={}, controller=ctrl, clock=clock, logger=logger)
            self.assertEqual(ctrl.poweroff_calls, 0)
            # Voltage triggers at 30s (two 15s polls); advance 15s twice -> triggers critical_poweroff_voltage
            clock.advance(15.0)
            hbg.main(["--once", "--sysfs-root", str(sysfs), "--state-file", str(state_file)], env={}, controller=ctrl, clock=clock, logger=logger)
            self.assertEqual(ctrl.poweroff_calls, 0)
            clock.advance(15.0)
            hbg.main(["--once", "--sysfs-root", str(sysfs), "--state-file", str(state_file)], env={}, controller=ctrl, clock=clock, logger=logger)
            self.assertEqual(ctrl.poweroff_calls, 1)
            disk2 = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(disk2["poweroff_reason"], "critical_poweroff_voltage")

            out_after = io.StringIO()
            with contextlib.redirect_stdout(out_after):
                hbg.main(
                    ["--status", "--sysfs-root", str(sysfs), "--state-file", str(state_file)],
                    env={},
                    clock=clock,
                    logger=logger,
                )
            self.assertIn("Last Poweroff Request:", out_after.getvalue())

    def test_ota_upgrade_legacy_config_derives_omitted_poweroff_thresholds(self) -> None:
        """Legacy brownout-guard.conf (e.g. CRITICAL_VOLTAGE_MV=3200) stays valid across os-upgrade."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            legacy_conf = root / "brownout-guard.conf"
            legacy_conf.write_text(
                "SHED_SOC=5\n"
                "RECOVER_SOC=15\n"
                "CRITICAL_VOLTAGE_MV=3200\n"
                "RECOVER_VOLTAGE_MV=3400\n"
                "SUSTAINED_SECONDS=60\n",
                encoding="utf-8",
            )
            cfg = hbg.load_config(legacy_conf, require_config_file=True, env={})
            self.assertTrue(cfg.poweroff_enabled)
            self.assertEqual(cfg.critical_voltage_mv, 3200)
            self.assertEqual(cfg.poweroff_voltage_mv, 3200)
            self.assertEqual(cfg.shed_soc, 5)
            self.assertEqual(cfg.poweroff_soc, 5)

            # Explicit conflicting POWEROFF_VOLTAGE_MV > CRITICAL_VOLTAGE_MV MUST still be rejected!
            with self.assertRaises(hbg.ConfigError):
                hbg.load_config(
                    legacy_conf,
                    require_config_file=True,
                    env={"POWEROFF_VOLTAGE_MV": "3250"},
                )

    def test_missing_telemetry_and_sample_gap_reset_countdown_while_short_restart_preserves(self) -> None:
        """Unusable telemetry and long gaps reset poweroff timers; short daemon restart preserves them."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(12000.0)
            logger, records = _make_logger()
            ctrl = FakeController()
            cfg = hbg.GuardConfig(
                poll_interval_seconds=15,
                poweroff_enabled=True,
                poweroff_soc=5,
                poweroff_voltage_mv=3250,
                poweroff_sustained_seconds=60,
                poweroff_voltage_sustained_seconds=30,
            )

            # 1. One low-voltage sample at t=0 -> starts countdown
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Discharging",
                    "current_now": "-400000",
                    "voltage_now": "3200000",
                },
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            self.assertEqual(guard.state.poweroff_voltage_since_mono, 12000.0)
            self.assertEqual(ctrl.poweroff_calls, 0)

            # 2. Two unusable samples at t=15 and t=30 -> MUST clear countdown!
            bat_dir = sysfs / "class" / "power_supply" / "battery"
            (bat_dir / "capacity").write_text("\n", encoding="utf-8")
            (bat_dir / "voltage_now").write_text("\n", encoding="utf-8")
            clock.advance(15.0)
            guard.step()
            self.assertIsNone(guard.state.poweroff_voltage_since_mono)

            (bat_dir / "present").write_text("0\n", encoding="utf-8")
            clock.advance(15.0)
            guard.step()
            self.assertIsNone(guard.state.poweroff_voltage_since_mono)

            # 3. Low-voltage sample at t=45 -> MUST start a fresh countdown, NOT trigger poweroff!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Discharging",
                    "current_now": "-400000",
                    "voltage_now": "3200000",
                },
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 0)
            self.assertEqual(guard.state.poweroff_voltage_since_mono, 12045.0)

            # 4. Long unmeasured gap (45s > max_gap=30s) without polling -> clears countdown, starts fresh!
            clock.advance(45.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 0)
            self.assertEqual(guard.state.poweroff_voltage_since_mono, 12090.0)
            self.assertTrue(any("telemetry gap" in r.getMessage() for r in records))

            # 5. Short daemon restart (20s <= max_gap=30s) -> preserves countdown and fires at 30s!
            clock.advance(20.0)
            guard_restarted = hbg.BrownoutGuard(
                cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger
            )
            guard_restarted.step()
            self.assertEqual(guard_restarted.state.poweroff_voltage_since_mono, 12090.0)
            self.assertEqual(ctrl.poweroff_calls, 0)

            clock.advance(10.0)
            guard_restarted.step()
            self.assertEqual(ctrl.poweroff_calls, 1)
            self.assertEqual(guard_restarted.state.poweroff_reason, "critical_poweroff_voltage")

    def test_simultaneous_shed_and_poweroff_deadline_defers_poweroff_for_load_relief(self) -> None:
        """At cold boot 5% SOC with active SHED_UNITS, shedding wins at 60s and defers poweroff by one poll."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            clock = FakeClock(13000.0)
            logger, records = _make_logger()
            ctrl = FakeController(active={"frigate-camera.service"})
            cfg = hbg.GuardConfig(
                shed_soc=15,
                critical_voltage_mv=3450,
                sustained_seconds=60,
                poll_interval_seconds=15,
                poweroff_enabled=True,
                poweroff_soc=5,
                poweroff_sustained_seconds=60,
            )

            # Cold boot at 5% SOC, voltage 3550 mV (above voltage-shed), draining on weak charger
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "5",
                    "status": "Not charging",
                    "current_now": "-400000",
                    "voltage_now": "3550000",
                },
                usb={"online": "1", "usb_type": "[SDP]", "input_current_limit": "500000"},
            )
            guard = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_file, controller=ctrl, clock=clock, logger=logger)
            guard.step()
            for _ in range(3):
                clock.advance(15.0)
                guard.step()
                self.assertEqual(ctrl.stop_calls, [])
                self.assertEqual(ctrl.poweroff_calls, 0)

            # At t=60s: BOTH shed and poweroff deadlines expire; shedding runs FIRST and defers poweroff!
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.stop_calls, ["frigate-camera.service"])
            self.assertTrue(guard.state.shed_active)
            self.assertEqual(ctrl.poweroff_calls, 0)
            self.assertTrue(any("deferring critical poweroff" in r.getMessage() for r in records))

            # Subcase A: Load relief stopped net drain on the next poll -> poweroff cancels!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "5",
                    "status": "Charging",
                    "current_now": "150000",
                    "voltage_now": "3600000",
                },
                usb={"online": "1", "usb_type": "[SDP]", "input_current_limit": "500000"},
            )
            clock.advance(15.0)
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 0)
            self.assertIsNone(guard.state.poweroff_soc_since_mono)

            # Subcase B: If drain STILL continues after shedding, poweroff fires on the next poll (t=75s)
            state_b = root / "run" / "state_b.json"
            ctrl_b = FakeController(active={"frigate-camera.service"})
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "5",
                    "status": "Discharging",
                    "current_now": "-350000",
                    "voltage_now": "3550000",
                },
                usb={"online": "0"},
            )
            guard_b = hbg.BrownoutGuard(cfg, sysfs_root=sysfs, state_file=state_b, controller=ctrl_b, clock=clock, logger=logger)
            guard_b.step()
            for _ in range(4):
                clock.advance(15.0)
                guard_b.step()
            # At 60s: shed stopped frigate-camera.service, poweroff deferred
            self.assertEqual(ctrl_b.stop_calls, ["frigate-camera.service"])
            self.assertEqual(ctrl_b.poweroff_calls, 0)
            # At 75s: still draining at 5% after shedding -> poweroff fires!
            clock.advance(15.0)
            guard_b.step()
            self.assertEqual(ctrl_b.poweroff_calls, 1)
            self.assertEqual(guard_b.state.poweroff_reason, "critical_low_soc_drain")

    @unittest.skipUnless(os.name == "posix", "POSIX flock OTA coordination test")
    def test_poweroff_defers_during_os_upgrade_critical_write_and_rollback(self) -> None:
        """brownout-guard defers poweroff while os-upgrade holds critical-write.lock, then fires cleanly."""
        import fcntl as _fcntl

        os_upgrade_path = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "os-upgrade"
        loader = importlib.machinery.SourceFileLoader("headless_os_upgrade_coord_test", str(os_upgrade_path))
        spec = importlib.util.spec_from_file_location("headless_os_upgrade_coord_test", os_upgrade_path, loader=loader)
        assert spec and spec.loader
        osu = importlib.util.module_from_spec(spec)
        sys.modules["headless_os_upgrade_coord_test"] = osu
        spec.loader.exec_module(osu)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            state_file = root / "run" / "state.json"
            ota_state_dir = root / "var" / "lib" / "headless-phone"
            ota_lock_path = ota_state_dir / "critical-write.lock"
            clock = FakeClock(14000.0)
            logger, records = _make_logger()
            ctrl = FakeController()
            cfg = hbg.GuardConfig(
                poll_interval_seconds=15,
                poweroff_enabled=True,
                poweroff_soc=5,
                poweroff_sustained_seconds=0,
                poweroff_voltage_sustained_seconds=0,
            )

            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "3",
                    "status": "Discharging",
                    "current_now": "-400000",
                    "voltage_now": "3200000",
                },
                usb={"online": "0"},
            )
            guard = hbg.BrownoutGuard(
                cfg,
                sysfs_root=sysfs,
                state_file=state_file,
                ota_lock_path=ota_lock_path,
                controller=ctrl,
                clock=clock,
                logger=logger,
            )

            # 1. Exercise os-upgrade's real _critical_write_lock (acquired around same-slot flash & rollback)
            sentinel_path = state_file.parent / "poweroff-pending"
            fake_ctx = types.SimpleNamespace(state_dir=ota_state_dir, poweroff_sentinel_path=sentinel_path)
            with osu._critical_write_lock(fake_ctx, dry_run=False):
                # Mid-flash / mid-rollback: brownout-guard MUST defer poweroff!
                guard.step()
                self.assertEqual(ctrl.poweroff_calls, 0)
                self.assertIsNotNone(guard.state.poweroff_ota_defer_since_mono)
                self.assertFalse(sentinel_path.exists())

                clock.advance(15.0)
                guard.step()
                self.assertEqual(ctrl.poweroff_calls, 0)
                rep = hbg.build_status_report(cfg, sysfs_root=sysfs, state_file=state_file, clock=clock, logger=logger)
                self.assertTrue(rep["state"]["poweroff_ota_defer_active"])
                self.assertEqual(rep["state"]["poweroff_ota_defer_elapsed_seconds"], 15.0)
                self.assertIn("ota_defer=15.0s/", hbg.format_status_human(rep))

            # 2. Immediately after os-upgrade commits or finishes rollback (releases lock), poweroff fires,
            #    holds critical-write.lock across controller.poweroff(), and publishes poweroff-pending!
            ota_blocked_during_poweroff = False
            orig_poweroff = ctrl.poweroff

            def poweroff_checking_lock() -> tuple[bool, str]:
                nonlocal ota_blocked_during_poweroff
                self.assertTrue(sentinel_path.exists())
                with self.assertRaises(osu.UpdateError):
                    with osu._critical_write_lock(fake_ctx, dry_run=False):
                        pass
                ota_blocked_during_poweroff = True
                return orig_poweroff()

            ctrl.poweroff = poweroff_checking_lock  # type: ignore[method-assign]
            clock.advance(15.0)
            guard.step()
            self.assertTrue(ota_blocked_during_poweroff)
            self.assertEqual(ctrl.poweroff_calls, 1)
            self.assertIsNone(guard.state.poweroff_ota_defer_since_mono)
            self.assertTrue(sentinel_path.exists())

            # Even AFTER systemd stops brownout-guard (guard.close() releasing flock), tmpfs
            # poweroff-pending MUST keep blocking new os-upgrade writes during shutdown!
            guard.close()
            with self.assertRaises(osu.UpdateError):
                with osu._critical_write_lock(fake_ctx, dry_run=False):
                    pass

            # Charger recovery OR missing telemetry AFTER systemd accepted poweroff MUST NOT
            # remove poweroff-pending (systemd still has poweroff.target queued until reboot)!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "10",
                    "status": "Charging",
                    "current_now": "1000000",
                    "voltage_now": "3700000",
                },
                usb={"online": "1", "usb_type": "[PD]", "input_current_limit": "2000000"},
            )
            clock.advance(15.0)
            guard.step()
            self.assertTrue(sentinel_path.exists())
            (sysfs / "class" / "power_supply" / "battery" / "present").write_text("0\n", encoding="utf-8")
            clock.advance(15.0)
            guard.step()
            self.assertTrue(sentinel_path.exists())
            with self.assertRaises(osu.UpdateError):
                with osu._critical_write_lock(fake_ctx, dry_run=False):
                    pass

            # Injected EIO on sentinel stat() MUST also propagate cleanly as UpdateError (not raw OSError)
            with mock.patch.object(pathlib.Path, "exists", side_effect=OSError(errno.EIO, "sentinel EIO")):
                with self.assertRaises(osu.UpdateError):
                    with osu._critical_write_lock(fake_ctx, dry_run=False):
                        pass

            # Injected lock-open EIO in os-upgrade MUST fail closed (both with and without sentinel)
            with mock.patch.object(osu.os, "open", side_effect=OSError(errno.EIO, "simulated EIO")):
                with self.assertRaises(osu.UpdateError):
                    with osu._critical_write_lock(fake_ctx, dry_run=False):
                        pass
            sentinel_path.unlink()
            with mock.patch.object(osu.os, "open", side_effect=OSError(errno.EIO, "simulated EIO")):
                with self.assertRaises(osu.UpdateError) as eio_cm:
                    with osu._critical_write_lock(fake_ctx, dry_run=False):
                        pass
            self.assertIn("unable to acquire", str(eio_cm.exception))

            # Sentinel publication failure MUST NOT silently proceed with unprotected poweroff!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "3",
                    "status": "Discharging",
                    "current_now": "-400000",
                    "voltage_now": "3200000",
                },
                usb={"online": "0"},
            )
            ctrl_unw = FakeController()
            guard_unw = hbg.BrownoutGuard(
                cfg,
                sysfs_root=sysfs,
                state_file=root / "run_unw" / "state.json",
                ota_lock_path=ota_lock_path,
                poweroff_sentinel_path=root / "run_unw" / "poweroff-pending",
                controller=ctrl_unw,
                clock=clock,
                logger=logger,
            )
            with mock.patch.object(hbg, "_write_poweroff_sentinel", return_value=False):
                clock.advance(15.0)
                guard_unw.step()
            self.assertEqual(ctrl_unw.poweroff_calls, 0)
            self.assertTrue(any("refusing to queue unprotected systemctl poweroff" in r.getMessage() for r in records))
            # Lock was released on sentinel publish failure so os-upgrade is not stuck
            with osu._critical_write_lock(types.SimpleNamespace(state_dir=ota_state_dir, poweroff_sentinel_path=root / "run_unw" / "poweroff-pending"), dry_run=False):
                pass
            guard_unw.close()

            # 3. Bounded deferral cap: a wedged lock past POWEROFF_OTA_DEFER_MAX_SECONDS must NOT hang
            #    forever AND publishes poweroff-pending so a new updater cannot sneak in after the
            #    original writer exits!
            _write_sysfs(
                sysfs,
                battery={
                    "present": "1",
                    "capacity": "3",
                    "status": "Discharging",
                    "current_now": "-400000",
                    "voltage_now": "3200000",
                },
                usb={"online": "0"},
            )
            state_cap = root / "run_cap" / "state_cap.json"
            sentinel_cap = state_cap.parent / "poweroff-pending"
            fake_ctx_cap = types.SimpleNamespace(state_dir=ota_state_dir, poweroff_sentinel_path=sentinel_cap)
            ctrl_cap = FakeController()
            guard_cap = hbg.BrownoutGuard(
                cfg,
                sysfs_root=sysfs,
                state_file=state_cap,
                ota_lock_path=ota_lock_path,
                controller=ctrl_cap,
                clock=clock,
                logger=logger,
            )
            fd = os.open(str(ota_lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            try:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
                guard_cap.step()
                self.assertEqual(ctrl_cap.poweroff_calls, 0)
                self.assertFalse(sentinel_cap.exists())
                # Poll every 15s up to 75s -> still deferred
                for _ in range(5):
                    clock.advance(15.0)
                    guard_cap.step()
                    self.assertEqual(ctrl_cap.poweroff_calls, 0)
                    self.assertFalse(sentinel_cap.exists())
                # At 90s cap -> emergency poweroff proceeds and writes poweroff-pending!
                clock.advance(15.0)
                guard_cap.step()
                self.assertEqual(ctrl_cap.poweroff_calls, 1)
                self.assertTrue(sentinel_cap.exists())
                self.assertTrue(any("critical-write lock still held" in r.getMessage() for r in records))
            finally:
                guard_cap.close()
                _fcntl.flock(fd, _fcntl.LOCK_UN)
                os.close(fd)

            # Original stuck writer just exited & released flock, but poweroff is still queued ->
            # a NEW os-upgrade attempt MUST still be rejected by poweroff-pending, even if a later
            # post-cooldown poweroff retry fails transiently!
            ctrl_cap.fail_poweroff = True
            for _ in range(8):
                clock.advance(15.0)
                guard_cap.step()
            self.assertTrue(sentinel_cap.exists(), "failed retry after cap-accepted poweroff must not clear sentinel")
            with self.assertRaises(osu.UpdateError):
                with osu._critical_write_lock(fake_ctx_cap, dry_run=False):
                    pass
            guard_cap.close()


if __name__ == "__main__":
    unittest.main()
