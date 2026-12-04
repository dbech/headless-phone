#!/usr/bin/env python3
"""Pixel 6 / 6 Pro (GS101) Broadcom BCM47765 Dual-Frequency L1+L5 GNSS/GPS CLI.

Boots the Broadcom BCM47765 SPI5 GNSS hub (`bcm47765.ko`, `/dev/ttyBCM`,
`/dev/bbd_*`, `/vendor/firmware/SensorHub.patch`) directly on vanilla Debian
arm64 Linux via the device's own read-only `/vendor/bin/hw/lhd` +
`/vendor/bin/hw/gpsd` and ephemeral bionic runtime extracted from `super` —
with zero Android init, zero servicemanager, and zero proprietary binary
redistribution.

Supports GPS, GLONASS, Galileo, BeiDou, QZSS, and NavIC on dual-frequency
L1 + L5, plus hardware 1PPS (`/sys/devices/platform/bbd_pps/pps_assert`).

Subcommands:
  setup     Extract ephemeral /run/headless-bionic runtime and load bcm47765.
  teardown  Remove ephemeral /run/headless-bionic runtime.
  status    Check bcm47765 driver, /dev/ttyBCM, /dev/bbd_*, 1PPS, and chip info.
  nmea      Start BCM47765 GNSS session and stream NMEA 0183 (+ parsed JSON).
  fix       Acquire a GNSS position fix (or report live satellite/AGC telemetry).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import math
import os
import pathlib
import select
import signal
import stat
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

DEFAULT_LIB_DIR = pathlib.Path("/usr/local/lib/headless-gnss")
DEFAULT_RUNTIME_DIR = pathlib.Path("/run/headless-bionic")
DEFAULT_GNSS_RUN_DIR = pathlib.Path("/run/headless-gnss")
DEFAULT_GPS_DATA_DIR = pathlib.Path("/data/vendor/gps")
DEFAULT_STOCK_GPS_XML = pathlib.Path("/vendor/etc/gnss/gps.xml")
DEFAULT_STOCK_LHD_CONF = pathlib.Path("/vendor/etc/gnss/lhd.conf")
DEFAULT_PPS_SYSFS = pathlib.Path("/sys/devices/platform/bbd_pps/pps_assert")


def _load_bionic_helper() -> Any:
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent / "lib" / "headless_bionic.py",
        pathlib.Path("/usr/local/lib/headless_bionic.py"),
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("headless_bionic", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate headless_bionic.py")


def verify_nmea_checksum(line: str) -> bool:
    """Validate standard NMEA 0183 `$...*HH` XOR checksum."""
    s = line.strip()
    if not s.startswith("$") or "*" not in s:
        return False
    body, csum = s[1:].rsplit("*", 1)
    if len(csum) != 2:
        return False
    try:
        want = int(csum, 16)
    except ValueError:
        return False
    calc = 0
    for ch in body.encode("ascii", errors="ignore"):
        calc ^= ch
    return calc == want


def _nmea_deg(val: str, hemi: str, *, is_lat: bool) -> float | None:
    allowed = ("N", "S") if is_lat else ("E", "W")
    if not val or hemi not in allowed:
        return None
    try:
        raw = float(val)
    except ValueError:
        return None
    if not math.isfinite(raw) or raw < 0.0:
        return None
    deg = int(raw // 100)
    mins = raw - deg * 100.0
    if mins < 0.0 or mins >= 60.0:
        return None
    out = deg + mins / 60.0
    limit = 90.0 if is_lat else 180.0
    if out > limit:
        return None
    if hemi in ("S", "W"):
        out = -out
    return round(out, 7)


def _opt_float(val: str) -> float | None:
    if not val:
        return None
    try:
        v = float(val)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _opt_int(val: str) -> int | None:
    if not val:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def parse_nmea_sentence(line: str) -> dict[str, Any] | None:
    """Parse standard NMEA 0183 (GGA/RMC/GSA/GSV) and Broadcom $PGLOR sentences."""
    s = line.strip()
    if not s.startswith("$"):
        return None
    valid_csum = verify_nmea_checksum(s)
    body = s[1:].rsplit("*", 1)[0] if "*" in s else s[1:]
    fields = body.split(",")
    if not fields:
        return None
    tag = fields[0]
    sentence_type = tag[2:] if len(tag) == 5 and not tag.startswith("P") else tag

    if sentence_type == "GGA" and len(fields) >= 10:
        return {
            "sentence": tag,
            "kind": "gga",
            "checksum_ok": valid_csum,
            "utc": fields[1] or None,
            "lat": _nmea_deg(fields[2], fields[3], is_lat=True),
            "lon": _nmea_deg(fields[4], fields[5], is_lat=False),
            "fix_quality": _opt_int(fields[6]) or 0,
            "satellites": _opt_int(fields[7]) or 0,
            "hdop": _opt_float(fields[8]),
            "altitude_m": _opt_float(fields[9]),
        }

    if sentence_type == "RMC" and len(fields) >= 10:
        return {
            "sentence": tag,
            "kind": "rmc",
            "checksum_ok": valid_csum,
            "utc": fields[1] or None,
            "valid": fields[2] == "A",
            "lat": _nmea_deg(fields[3], fields[4], is_lat=True),
            "lon": _nmea_deg(fields[5], fields[6], is_lat=False),
            "speed_knots": _opt_float(fields[7]),
            "course_deg": _opt_float(fields[8]),
            "date": fields[9] or None,
        }

    if sentence_type == "GSA" and len(fields) >= 18:
        return {
            "sentence": tag,
            "kind": "gsa",
            "checksum_ok": valid_csum,
            "fix_mode": _opt_int(fields[2]) or 1,
            "pdop": _opt_float(fields[15]),
            "hdop": _opt_float(fields[16]),
            "vdop": _opt_float(fields[17]),
        }

    if tag == "PGLOR" and len(fields) >= 4:
        subkind = fields[2]
        if subkind == "AGC":
            pairs: dict[str, float | None] = {}
            for i in range(3, len(fields) - 1, 2):
                k = fields[i]
                if k:
                    pairs[k] = _opt_float(fields[i + 1])
            return {"sentence": tag, "kind": "pglor_agc", "checksum_ok": valid_csum, "agc": pairs}
        if subkind == "PWR":
            pairs_pwr: dict[str, Any] = {}
            for i in range(3, len(fields) - 1, 2):
                k = fields[i]
                if k:
                    v_f = _opt_float(fields[i + 1])
                    pairs_pwr[k] = v_f if v_f is not None else fields[i + 1]
            return {"sentence": tag, "kind": "pglor_pwr", "checksum_ok": valid_csum, "power": pairs_pwr}
        if subkind == "SIO":
            pairs_sio: dict[str, Any] = {}
            for i in range(3, len(fields) - 1, 2):
                k = fields[i]
                if k:
                    v_i = _opt_int(fields[i + 1])
                    pairs_sio[k] = v_i if v_i is not None else fields[i + 1]
            return {"sentence": tag, "kind": "pglor_sio", "checksum_ok": valid_csum, "sio": pairs_sio}

    return {"sentence": tag, "kind": "raw", "checksum_ok": valid_csum, "raw": s}


def build_standalone_gps_xml(
    stock_xml: str,
    nmea_pipe: pathlib.PurePath,
    ctrl_pipe: pathlib.PurePath,
) -> str:
    """Adapt stock /vendor/etc/gnss/gps.xml for standalone Linux periodic GNSS operation."""
    root = ET.fromstring(stock_xml)
    ns_prefix = ""
    if root.tag.startswith("{") and "}" in root.tag:
        ns_uri = root.tag[1:].split("}", 1)[0]
        ET.register_namespace("", ns_uri)
        ns_prefix = f"{{{ns_uri}}}"

    hal = root.find(f"{ns_prefix}hal")
    if hal is None:
        raise ValueError("gps.xml is missing required <hal> element")

    updates = {
        "SensorsMask": "0x0",
        "SuplEnable": "false",
        "HttpSyncLto": "false",
        "RtoEnable": "false",
        "RtiEnable": "false",
        "NmeaOutName": pathlib.PurePosixPath(nmea_pipe.as_posix()).as_posix(),
        "CtrlPipe": pathlib.PurePosixPath(ctrl_pipe.as_posix()).as_posix(),
    }
    for key, value in updates.items():
        hal.set(key, value)

    has_periodic = any(
        job.get("id") == "Periodic" for job in root.findall(f"{ns_prefix}job")
    )
    if not has_periodic:
        job_el = ET.SubElement(root, f"{ns_prefix}job", {"id": "Periodic"})
        task_el = ET.SubElement(job_el, f"{ns_prefix}task")
        ET.SubElement(task_el, f"{ns_prefix}req_pos")

    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def ensure_bcm47765_loaded() -> bool:
    if pathlib.Path("/dev/ttyBCM").exists() and pathlib.Path("/dev/bbd_control").exists():
        return True
    subprocess.run(["modprobe", "bcm47765"], capture_output=True, check=False)
    for _ in range(10):
        if pathlib.Path("/dev/ttyBCM").exists() and pathlib.Path("/dev/bbd_control").exists():
            return True
        time.sleep(0.1)
    return pathlib.Path("/dev/ttyBCM").exists()


class GNSSSession:
    """Context manager running Broadcom lhd + gpsd cleanly under exclusive hardware lock."""

    def __init__(
        self,
        *,
        runtime_dir: pathlib.Path,
        lib_dir: pathlib.Path,
        run_dir: pathlib.Path = DEFAULT_GNSS_RUN_DIR,
    ) -> None:
        self.runtime_dir = runtime_dir
        self.lib_dir = lib_dir
        self.run_dir = run_dir
        self._lhd: subprocess.Popen[bytes] | None = None
        self._gpsd: subprocess.Popen[bytes] | None = None
        self._hw_lock_fd: int | None = None
        self._hw_lock_held = False
        self._owns_session_files = False
        self._stack = contextlib.ExitStack()
        self.nmea_pipe = run_dir / "nmea_out"
        self.ctrl_pipe = run_dir / "glgpsctrl"
        self.gps_xml = run_dir / "gps.xml"

    def _cleanup(self) -> None:
        for proc in (self._gpsd, self._lhd):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        self._gpsd = None
        self._lhd = None
        # Only touch session FIFOs if this session acquired the hardware lock and took ownership
        if self._hw_lock_held and self._owns_session_files:
            for p in (self.nmea_pipe, self.ctrl_pipe):
                try:
                    if p.exists() and not p.is_symlink():
                        p.unlink(missing_ok=True)
                except OSError:
                    pass
        self._owns_session_files = False
        if self._hw_lock_fd is not None:
            if fcntl is not None and self._hw_lock_held:
                try:
                    fcntl.flock(self._hw_lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(self._hw_lock_fd)
            except OSError:
                pass
            self._hw_lock_fd = None
        self._hw_lock_held = False
        self._stack.close()

    def __enter__(self) -> "GNSSSession":
        bio = _load_bionic_helper()
        bio.require_root("gnss")
        try:
            self.run_dir = bio.verify_trusted_path(self.run_dir, expect_dir=True, allow_missing_leaf=True)
            if not self.run_dir.exists():
                self.run_dir.mkdir(mode=0o755, parents=False, exist_ok=True)
            bio.verify_trusted_path(self.run_dir, expect_dir=True, allow_missing_leaf=False)
            self.nmea_pipe = self.run_dir / "nmea_out"
            self.ctrl_pipe = self.run_dir / "glgpsctrl"
            self.gps_xml = self.run_dir / "gps.xml"

            # Serialize GNSS hardware access across concurrent invocations
            lock_path = self.run_dir / ".hw.lock"
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            self._hw_lock_fd = os.open(str(lock_path), flags, 0o600)
            st = os.fstat(self._hw_lock_fd)
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError(f"refusing non-regular GNSS lock file {lock_path}")
            if fcntl is not None:
                try:
                    fcntl.flock(self._hw_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError("another headless-gnss session already holds the BCM47765 hardware lock") from exc
            self._hw_lock_held = True

            paths = self._stack.enter_context(bio.use_runtime(self.runtime_dir, auto_setup=True))
            if not ensure_bcm47765_loaded():
                raise RuntimeError("bcm47765 kernel module failed to create /dev/ttyBCM")

            lib_dir = bio.verify_trusted_path(self.lib_dir, expect_dir=True, allow_missing_leaf=False)
            shim_dir = bio.verify_trusted_path(lib_dir / "shim", expect_dir=True, strict_ancestors=False)
            stub_so = bio.verify_trusted_path(shim_dir / "libheadless_gnss_stubs.so", expect_dir=False, strict_ancestors=False)
            bio.verify_trusted_path(
                shim_dir / "libcom.android.tethering.connectivity_native.so",
                expect_dir=False,
                strict_ancestors=False,
            )

            DEFAULT_GPS_DATA_DIR.mkdir(parents=True, mode=0o755, exist_ok=True)
            for p in (self.nmea_pipe, self.ctrl_pipe):
                if p.is_symlink():
                    raise RuntimeError(f"refusing symlinked GNSS FIFO path {p}")
                p.unlink(missing_ok=True)
            self._owns_session_files = True

            stock_xml = DEFAULT_STOCK_GPS_XML.read_text(encoding="utf-8")
            self.gps_xml.write_text(
                build_standalone_gps_xml(stock_xml, self.nmea_pipe, self.ctrl_pipe),
                encoding="utf-8",
            )

            env = dict(os.environ)
            env["LD_LIBRARY_PATH"] = bio.build_ld_library_path(
                self.runtime_dir, extra_prepend=[str(shim_dir)], paths=paths
            )
            env["LD_PRELOAD"] = str(stub_so)

            self._lhd = subprocess.Popen(
                [str(paths["linker"]), "/vendor/bin/hw/lhd", str(DEFAULT_STOCK_LHD_CONF)],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # Allow lhd ~1.5s to sync SPI5 + download SensorHub.patch (observed ~0.9s)
            time.sleep(1.5)
            if self._lhd.poll() is not None:
                raise RuntimeError(f"lhd exited prematurely with code {self._lhd.returncode}")

            self._gpsd = subprocess.Popen(
                [str(paths["linker"]), "/vendor/bin/hw/gpsd", "-c", str(self.gps_xml), "Periodic"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if self._gpsd.poll() is not None:
                    raise RuntimeError(f"gpsd exited prematurely with code {self._gpsd.returncode}")
                if self.nmea_pipe.exists():
                    st = os.lstat(self.nmea_pipe)
                    if not stat.S_ISFIFO(st.st_mode):
                        raise RuntimeError(f"expected FIFO at {self.nmea_pipe}")
                    return self
                time.sleep(0.1)
            raise TimeoutError(f"timed out waiting for {self.nmea_pipe} from gpsd")
        except BaseException:
            self._cleanup()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cleanup()

    def iter_lines(self, duration_s: float = 0.0) -> Any:
        stop = False

        def _on_sig(_signum: int, _frame: Any) -> None:
            nonlocal stop
            stop = True

        prev_int = signal.signal(signal.SIGINT, _on_sig)
        prev_term = signal.signal(signal.SIGTERM, _on_sig)
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(self.nmea_pipe), flags)
        buf = bytearray()
        deadline = time.monotonic() + duration_s if duration_s > 0 else None
        try:
            st = os.fstat(fd)
            if not stat.S_ISFIFO(st.st_mode):
                raise RuntimeError(f"refusing non-FIFO NMEA source {self.nmea_pipe}")
            while not stop:
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    wait_s = min(rem, 0.25)
                else:
                    wait_s = 0.25
                rlist, _, _ = select.select([fd], [], [], wait_s)
                if not rlist:
                    if self._gpsd is not None and self._gpsd.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(fd, 4096)
                except BlockingIOError:
                    continue
                if not chunk:
                    if self._gpsd is not None and self._gpsd.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue
                buf.extend(chunk)
                while b"\n" in buf:
                    idx = buf.index(b"\n")
                    raw_line = bytes(buf[:idx]).decode("ascii", errors="replace").strip()
                    del buf[: idx + 1]
                    if raw_line:
                        yield raw_line
        finally:
            os.close(fd)
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)


def cmd_setup(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    res = bio.setup_runtime(pathlib.Path(args.runtime_dir), force=args.force)
    res["bcm47765_loaded"] = ensure_bcm47765_loaded()
    print(json.dumps(res, indent=2))
    return 0


def cmd_teardown(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    bio.teardown_runtime(pathlib.Path(args.runtime_dir))
    print(json.dumps({"status": "ok"}))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    runtime_dir = pathlib.Path(args.runtime_dir)
    lib_dir = pathlib.Path(args.lib_dir)
    chip_info_file = DEFAULT_GPS_DATA_DIR / "chip.info"
    chip_info = chip_info_file.read_text(encoding="utf-8", errors="replace").strip() if chip_info_file.is_file() else None
    pps_val = DEFAULT_PPS_SYSFS.read_text(encoding="utf-8", errors="replace").strip() if DEFAULT_PPS_SYSFS.is_file() else None
    data = {
        "tty_bcm_present": pathlib.Path("/dev/ttyBCM").exists(),
        "bbd_control_present": pathlib.Path("/dev/bbd_control").exists(),
        "firmware_patch_present": pathlib.Path("/vendor/firmware/SensorHub.patch").is_file(),
        "lhd_present": pathlib.Path("/vendor/bin/hw/lhd").is_file(),
        "gpsd_present": pathlib.Path("/vendor/bin/hw/gpsd").is_file(),
        "shims_present": (lib_dir / "shim" / "libheadless_gnss_stubs.so").is_file(),
        "bionic_ready": bio.is_runtime_ready(runtime_dir),
        "chip_info": chip_info,
        "pps_assert": pps_val,
    }
    data["ready"] = bool(
        data["tty_bcm_present"]
        and data["bbd_control_present"]
        and data["firmware_patch_present"]
        and data["lhd_present"]
        and data["gpsd_present"]
        and data["shims_present"]
    )
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"BCM47765 Dual-Frequency L1+L5 GNSS: {'READY' if data['ready'] else 'NOT READY'}")
        print(f"  Device nodes:   /dev/ttyBCM={'ok' if data['tty_bcm_present'] else 'missing'}, /dev/bbd_control={'ok' if data['bbd_control_present'] else 'missing'}")
        print(f"  Chip info:      {chip_info or '(populated on first GNSS session)'}")
        print(f"  Hardware 1PPS:  {pps_val or 'idle'}")
        print(f"  Shims / Bionic: shims={'ok' if data['shims_present'] else 'missing'}, bionic={'ready' if data['bionic_ready'] else 'auto-stages on run'}")
    return 0 if data["ready"] else 1


def cmd_nmea(args: argparse.Namespace) -> int:
    with GNSSSession(
        runtime_dir=pathlib.Path(args.runtime_dir),
        lib_dir=pathlib.Path(args.lib_dir),
    ) as sess:
        count = 0
        for line in sess.iter_lines(duration_s=args.duration):
            count += 1
            if args.raw:
                print(line, flush=True)
            else:
                parsed = parse_nmea_sentence(line)
                if args.json:
                    if parsed is not None:
                        print(json.dumps(parsed), flush=True)
                else:
                    print(line, flush=True)
            if args.count > 0 and count >= args.count:
                break
    return 0


def cmd_fix(args: argparse.Namespace) -> int:
    state: dict[str, Any] = {
        "fix_acquired": False,
        "chip_info": None,
        "lat": None,
        "lon": None,
        "altitude_m": None,
        "satellites": 0,
        "hdop": None,
        "utc": None,
        "agc": None,
        "power": None,
        "sio": None,
        "sentences_read": 0,
    }
    with GNSSSession(
        runtime_dir=pathlib.Path(args.runtime_dir),
        lib_dir=pathlib.Path(args.lib_dir),
    ) as sess:
        for line in sess.iter_lines(duration_s=args.timeout):
            state["sentences_read"] += 1
            parsed = parse_nmea_sentence(line)
            if not parsed or not parsed.get("checksum_ok"):
                continue
            kind = parsed.get("kind")
            if kind == "gga":
                state["utc"] = parsed["utc"]
                state["satellites"] = parsed["satellites"]
                state["hdop"] = parsed["hdop"]
                if parsed["fix_quality"] > 0 and parsed["lat"] is not None and parsed["lon"] is not None:
                    state["fix_acquired"] = True
                    state["lat"] = parsed["lat"]
                    state["lon"] = parsed["lon"]
                    state["altitude_m"] = parsed["altitude_m"]
                    break
            elif kind == "pglor_agc":
                state["agc"] = parsed["agc"]
            elif kind == "pglor_pwr":
                state["power"] = parsed["power"]
            elif kind == "pglor_sio":
                state["sio"] = parsed["sio"]

    chip_info_file = DEFAULT_GPS_DATA_DIR / "chip.info"
    if chip_info_file.is_file():
        state["chip_info"] = chip_info_file.read_text(encoding="utf-8", errors="replace").strip()

    if args.json:
        print(json.dumps(state, indent=2))
    else:
        print(f"BCM47765 GNSS ({state['chip_info'] or 'BCM47765'}): {'FIX ACQUIRED' if state['fix_acquired'] else 'SEARCHING (no sky fix)'}")
        if state["fix_acquired"]:
            print(f"  Position:   {state['lat']}, {state['lon']} (alt={state['altitude_m']} m, sats={state['satellites']}, HDOP={state['hdop']})")
        else:
            print(f"  Sentences:  {state['sentences_read']} NMEA frames | sats={state['satellites']} | UTC={state['utc']}")
        if state["agc"]:
            print(f"  L1/L5 AGC:  {state['agc']}")
        if state["power"]:
            print(f"  RF Power:   {state['power'].get('GNSSmA')} mA (total {state['power'].get('mA')} mA)")
    return 0 if (state["fix_acquired"] or state["sentences_read"] > 0) else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pixel 6 / 6 Pro Broadcom BCM47765 Dual-Frequency L1+L5 GNSS CLI")
    p.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help="Bionic runtime staging dir")
    p.add_argument("--lib-dir", default=str(DEFAULT_LIB_DIR), help="GNSS shim install dir")
    p.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = p.add_subparsers(dest="command", required=True)
    p_setup = sub.add_parser("setup", help="Extract bionic runtime and load bcm47765")
    p_setup.add_argument("--force", action="store_true", help="Force re-extraction")
    p_setup.set_defaults(func=cmd_setup)

    sub.add_parser("teardown", help="Remove ephemeral bionic runtime").set_defaults(func=cmd_teardown)
    sub.add_parser("status", help="Show BCM47765 GNSS driver and hardware status").set_defaults(func=cmd_status)

    p_nmea = sub.add_parser("nmea", help="Stream live NMEA 0183 sentences from BCM47765")
    p_nmea.add_argument("--duration", type=float, default=10.0, help="Seconds to stream (0 = infinite)")
    p_nmea.add_argument("--count", type=int, default=0, help="Stop after N sentences (0 = infinite)")
    p_nmea.add_argument("--raw", action="store_true", help="Print raw NMEA sentences even if --json is set")
    p_nmea.set_defaults(func=cmd_nmea)

    p_fix = sub.add_parser("fix", help="Acquire GNSS position fix or report live RF/AGC telemetry")
    p_fix.add_argument("--timeout", type=float, default=15.0, help="Max seconds to wait for fix (default: 15)")
    p_fix.set_defaults(func=cmd_fix)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        print(f"headless-gnss: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
