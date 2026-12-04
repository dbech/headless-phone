#!/usr/bin/env python3
"""Qorvo DW3000 8 GHz Ultra-Wideband (UWB) CLI for Pixel 6 Pro (raven).

Manages the DW3000 IEEE 802.15.4z radio (`phy0` / `wpan0`) in two modes:
  1. 8 GHz 6LoWPAN IPv6 mesh (`mesh-up` / `mesh-down`): configures IEEE 802.15.4z
     page 4 channel 5 (6489.6 MHz) or channel 9 (7987.2 MHz) and attaches `lowpan0`
     for direct phone-to-phone IPv6 networking.
  2. FiRa UWB calibration & MCPS802154 status (`status` / `calib-info`): inspects
     `dw3000`, `mcps802154`, `mcps802154_region_fira`, netlink family status, and
     parses Pixel 6 Pro antenna/TX-power calibration from `/vendor/etc/uwb/`.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys


UWB_CALIB_DIR = pathlib.Path("/vendor/etc/uwb")
UWB_CHANNELS: dict[int, float] = {
    5: 6489.6,
    9: 7987.2,
}


def parse_uwb_calibration(text: str) -> dict[str, str]:
    """Parse key=value pairs from `/vendor/etc/uwb/UWB-calibration-*.conf`."""
    entries: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        entries[k.strip()] = v.strip()
    return entries


def parse_hex_u16(raw: str, name: str) -> int:
    val = int(raw, 0)
    if not (0 <= val <= 0xFFFF):
        raise ValueError(f"{name} must be 0x0000..0xFFFF, got {raw!r}")
    return val


def resolve_genl_family_id(family_name: str) -> int | None:
    """Resolve a Linux generic netlink family ID by name (e.g. `mcps802154` or `nl802154`)."""
    if not hasattr(socket, "AF_NETLINK"):
        return None
    s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 16)  # NETLINK_GENERIC
    try:
        s.settimeout(1.0)
        s.bind((0, 0))
        payload = family_name.encode("ascii") + b"\x00"
        pad = (4 - (len(payload) % 4)) % 4
        attr = struct.pack("=HH", 4 + len(payload), 2) + payload + b"\x00" * pad  # CTRL_ATTR_FAMILY_NAME
        hdr = struct.pack("=IHHIIBBH", 20 + len(attr), 16, 1, 1, 0, 3, 1, 0)  # CTRL_CMD_GETFAMILY
        s.send(hdr + attr)
        resp = s.recv(4096)
        if len(resp) < 20:
            return None
        _mlen, mtype = struct.unpack_from("=IH", resp, 0)
        if mtype == 2:  # NLMSG_ERROR
            return None
        pos = 20
        while pos + 4 <= len(resp):
            alen, atype = struct.unpack_from("=HH", resp, pos)
            if alen < 4:
                break
            if atype == 1 and alen >= 6:  # CTRL_ATTR_FAMILY_ID
                return int(struct.unpack_from("=H", resp, pos + 4)[0])
            pos += (alen + 3) & ~3
        return None
    except OSError:
        return None
    finally:
        s.close()


def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"command {' '.join(cmd)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc


def read_uwb_status(country: str = "default") -> dict[str, object]:
    phys = sorted(os.listdir("/sys/class/ieee802154")) if os.path.isdir("/sys/class/ieee802154") else []
    net_dir = pathlib.Path("/sys/class/net")
    wpan_ifaces = sorted(p.name for p in net_dir.iterdir() if p.name.startswith(("wpan", "lowpan"))) if net_dir.is_dir() else []
    mods_loaded: list[str] = []
    proc_mods = pathlib.Path("/proc/modules")
    if proc_mods.is_file():
        for ln in proc_mods.read_text(encoding="utf-8", errors="replace").splitlines():
            mname = ln.split(" ", 1)[0]
            if any(k in mname for k in ("dw3000", "mcps802154", "802154", "6lowpan")):
                mods_loaded.append(mname)
    calib_path = UWB_CALIB_DIR / f"UWB-calibration-{country}.conf"
    calib_count = len(parse_uwb_calibration(calib_path.read_text(encoding="utf-8", errors="replace"))) if calib_path.is_file() else 0
    return {
        "phys": phys,
        "interfaces": wpan_ifaces,
        "modules_loaded": sorted(mods_loaded),
        "genl_nl802154_id": resolve_genl_family_id("nl802154"),
        "genl_mcps802154_id": resolve_genl_family_id("mcps802154"),
        "calibration_file": str(calib_path) if calib_path.is_file() else None,
        "calibration_keys": calib_count,
    }


def cmd_mesh_up(args: argparse.Namespace) -> int:
    iwpan = shutil.which("iwpan")
    ip_bin = shutil.which("ip")
    if not iwpan or not ip_bin:
        raise RuntimeError("`iwpan` (wpan-tools) and `ip` (iproute2) are required for 6LoWPAN mesh")
    pan_id = parse_hex_u16(args.pan_id, "--pan-id")
    short_addr = parse_hex_u16(args.short_addr, "--short-addr")
    if args.channel not in UWB_CHANNELS:
        raise ValueError(f"channel must be 5 or 9, got {args.channel}")

    for mod in ("ieee802154_6lowpan", "ieee802154_socket"):
        _run(["/sbin/modprobe", mod], check=False)

    wpan = args.wpan
    lowpan = args.lowpan
    _run([ip_bin, "link", "set", lowpan, "down"], check=False)
    _run([ip_bin, "link", "del", lowpan], check=False)
    _run([ip_bin, "link", "set", wpan, "down"], check=False)

    _run([iwpan, "phy", args.phy, "set", "channel", "4", str(args.channel)])
    _run([iwpan, "dev", wpan, "set", "pan_id", f"0x{pan_id:04x}"])
    _run([iwpan, "dev", wpan, "set", "short_addr", f"0x{short_addr:04x}"])
    _run([ip_bin, "link", "add", "link", wpan, "name", lowpan, "type", "lowpan"])
    _run([ip_bin, "link", "set", wpan, "up"])
    _run([ip_bin, "link", "set", lowpan, "up"])
    if args.ipv6:
        _run([ip_bin, "-6", "addr", "replace", args.ipv6, "dev", lowpan])
    print(
        f"[headless-uwb] {lowpan} UP over {wpan} ({args.phy} ch {args.channel} @ "
        f"{UWB_CHANNELS[args.channel]} MHz, pan=0x{pan_id:04x}, short=0x{short_addr:04x}"
        + (f", ipv6={args.ipv6}" if args.ipv6 else "")
        + ")"
    )
    return 0


def cmd_mesh_down(args: argparse.Namespace) -> int:
    ip_bin = shutil.which("ip")
    if not ip_bin:
        raise RuntimeError("`ip` not found")
    _run([ip_bin, "link", "set", args.lowpan, "down"], check=False)
    _run([ip_bin, "link", "del", args.lowpan], check=False)
    _run([ip_bin, "link", "set", args.wpan, "down"], check=False)
    print(f"[headless-uwb] {args.lowpan} removed and {args.wpan} down")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="headless-uwb.py",
        description="Qorvo DW3000 8 GHz UWB (6LoWPAN mesh & FiRa MCPS802154) CLI for Pixel 6 Pro.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_s = sub.add_parser("status", help="Show DW3000 PHY, modules, netlink families, and calibration")
    sp_s.add_argument("--country", default="default")
    sp_s.add_argument("--load-fira", action="store_true", help="Load mcps802154_region_fira before checking status")
    sp_s.add_argument("--json", action="store_true")

    sp_c = sub.add_parser("calib-info", help="Print parsed UWB calibration parameters for a country")
    sp_c.add_argument("--country", default="default")
    sp_c.add_argument("--json", action="store_true")

    sp_u = sub.add_parser("mesh-up", help="Bring up 8 GHz IEEE 802.15.4z 6LoWPAN IPv6 mesh (lowpan0)")
    sp_u.add_argument("--phy", default="phy0")
    sp_u.add_argument("--wpan", default="wpan0")
    sp_u.add_argument("--lowpan", default="lowpan0")
    sp_u.add_argument("--channel", type=int, default=9, choices=(5, 9), help="UWB channel 5 (6.5 GHz) or 9 (8.0 GHz)")
    sp_u.add_argument("--pan-id", default="0xBEEF")
    sp_u.add_argument("--short-addr", default="0x0001")
    sp_u.add_argument("--ipv6", default="", help="Optional IPv6 CIDR (e.g. fd00:uwb::1/64)")

    sp_d = sub.add_parser("mesh-down", help="Tear down lowpan0 and bring wpan0 down")
    sp_d.add_argument("--wpan", default="wpan0")
    sp_d.add_argument("--lowpan", default="lowpan0")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "status":
            if args.load_fira:
                _run(["/sbin/modprobe", "mcps802154_region_fira"], check=False)
            st = read_uwb_status(args.country)
            if args.json:
                print(json.dumps(st, indent=2))
            else:
                print(
                    f"[headless-uwb] phys={st['phys']} ifaces={st['interfaces']} "
                    f"nl802154={st['genl_nl802154_id']} mcps802154={st['genl_mcps802154_id']} "
                    f"calib_keys={st['calibration_keys']} mods={','.join(st['modules_loaded'])}"
                )
            return 0
        if args.cmd == "calib-info":
            if not args.country.replace("-", "").replace("_", "").isalnum():
                raise ValueError(f"invalid country code {args.country!r}")
            cpath = UWB_CALIB_DIR / f"UWB-calibration-{args.country}.conf"
            if not cpath.is_file():
                raise FileNotFoundError(f"calibration file not found: {cpath}")
            parsed = parse_uwb_calibration(cpath.read_text(encoding="utf-8", errors="replace"))
            if args.json:
                print(json.dumps(parsed, indent=2))
            else:
                print(f"[headless-uwb] {cpath} ({len(parsed)} keys):")
                for k in sorted(parsed):
                    if any(t in k for t in ("ch5", "ch9", "antenna", "port")):
                        print(f"  {k} = {parsed[k]}")
            return 0
        if args.cmd == "mesh-up":
            return cmd_mesh_up(args)
        if args.cmd == "mesh-down":
            return cmd_mesh_down(args)
    except Exception as exc:
        print(f"[headless-uwb] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
