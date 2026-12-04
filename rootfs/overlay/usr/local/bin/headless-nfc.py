#!/usr/bin/env python3
"""Bare-metal NCI 2.0 NFC reader CLI for Pixel 6 / 6 Pro STMicroelectronics ST21NFC (/dev/st21nfc).

Talks directly to `/dev/st21nfc` using standard NFC Forum NCI 2.0 packets — zero
Android HAL or proprietary libraries required.

Subcommands:
  - info: hardware-reset ST21NFC, initialize NCI 2.0, and print controller/FW details
  - poll: activate RF polling (NFC-A / NFC-B / NFC-F / NFC-V) and report detected
          tags (technology, protocol, UID/NFCID, ATQA, SAK)
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import select
import signal
import sys
import time


try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


DEFAULT_DEVICE = "/dev/st21nfc"

# drivers/nfc/st21nfc.h: _IOR(0xEA, nr, unsigned int)
ST21NFC_GET_WAKEUP = 0x8004EA01
ST21NFC_PULSE_RESET = 0x8004EA02
ST21NFC_SET_POLARITY_RISING = 0x8004EA03

RF_TECH_NAMES: dict[int, str] = {
    0x00: "NFC-A (ISO 14443-A)",
    0x01: "NFC-B (ISO 14443-B)",
    0x02: "NFC-F (FeliCa)",
    0x06: "NFC-V (ISO 15693)",
}

RF_PROTO_NAMES: dict[int, str] = {
    0x01: "T1T",
    0x02: "T2T (MIFARE/NTAG)",
    0x03: "T3T (FeliCa)",
    0x04: "ISO-DEP (ISO 14443-4)",
    0x05: "NFC-DEP",
    0x06: "T5T (ISO 15693)",
}

MFR_NAMES: dict[int, str] = {
    0x02: "STMicroelectronics",
    0x04: "NXP Semiconductors",
    0x06: "Samsung",
}


def parse_core_reset_ntf(pkt: bytes) -> dict[str, object]:
    """Decode NCI 2.0 CORE_RESET_NTF (60 00 len reason config nci_ver mfr_id mfr_info...)."""
    if len(pkt) < 8 or pkt[0] != 0x60 or pkt[1] != 0x00:
        raise ValueError(f"not a CORE_RESET_NTF packet: {pkt.hex()}")
    plen = pkt[2]
    body = pkt[3 : 3 + plen]
    if len(body) < 5:
        raise ValueError(f"truncated CORE_RESET_NTF body: {body.hex()}")
    reason, config_status, nci_ver, mfr_id, mfr_len = body[0], body[1], body[2], body[3], body[4]
    mfr_info = body[5 : 5 + mfr_len]
    return {
        "reset_reason": reason,
        "config_status": "kept" if config_status == 0 else "reset",
        "nci_version": f"{(nci_ver >> 4) & 0xF}.{nci_ver & 0xF}",
        "manufacturer_id": f"0x{mfr_id:02X}",
        "manufacturer": MFR_NAMES.get(mfr_id, f"0x{mfr_id:02X}"),
        "mfr_info_hex": mfr_info.hex(),
    }


def parse_core_init_rsp(pkt: bytes) -> dict[str, object]:
    """Decode NCI 2.0 CORE_INIT_RSP (40 01 len status features[4] max_conns max_routing[2] max_ctrl max_data_hi max_data_lo num_ifaces ...)."""
    if len(pkt) < 15 or pkt[0] != 0x40 or pkt[1] != 0x01:
        raise ValueError(f"not a CORE_INIT_RSP packet: {pkt.hex()}")
    body = pkt[3 : 3 + pkt[2]]
    status = body[0]
    if status != 0:
        raise RuntimeError(f"NCI CORE_INIT failed with status 0x{status:02X}")
    features = body[1:5].hex()
    max_conns = body[5]
    max_ctrl_payload = body[8]
    num_ifaces = body[13] if len(body) > 13 else 0
    return {
        "status": "ok",
        "features_hex": features,
        "max_logical_connections": max_conns,
        "max_ctrl_packet_size": max_ctrl_payload,
        "num_rf_interfaces": num_ifaces,
    }


def parse_rf_intf_activated_ntf(pkt: bytes) -> dict[str, object]:
    """Decode NCI RF_INTF_ACTIVATED_NTF (61 05 ...) for NFC-A/B/F/V tags."""
    if len(pkt) < 10 or pkt[0] != 0x61 or pkt[1] != 0x05:
        raise ValueError(f"not an RF_INTF_ACTIVATED_NTF packet: {pkt.hex()}")
    body = pkt[3 : 3 + pkt[2]]
    if len(body) < 7:
        raise ValueError(f"truncated RF_INTF_ACTIVATED_NTF: {body.hex()}")
    disc_id = body[0]
    rf_iface = body[1]
    rf_proto = body[2]
    rf_tech = body[3]
    tech_len = body[6]
    tech_params = body[7 : 7 + tech_len]

    tag: dict[str, object] = {
        "discovery_id": disc_id,
        "rf_interface": rf_iface,
        "protocol_id": rf_proto,
        "protocol": RF_PROTO_NAMES.get(rf_proto, f"0x{rf_proto:02X}"),
        "technology_id": rf_tech,
        "technology": RF_TECH_NAMES.get(rf_tech, f"0x{rf_tech:02X}"),
        "tech_params_hex": tech_params.hex(),
    }
    if rf_tech == 0x00 and len(tech_params) >= 4:
        # NFC-A Poll: SENS_RES[2] (ATQA), NFCID1_LEN[1], NFCID1[N], SEL_RES_LEN[1], SEL_RES[0..1] (SAK)
        atqa = tech_params[0:2]
        uid_len = tech_params[2]
        uid = tech_params[3 : 3 + uid_len]
        tag["atqa"] = atqa.hex().upper()
        tag["uid"] = ":".join(f"{b:02X}" for b in uid)
        sel_off = 3 + uid_len
        if sel_off + 1 < len(tech_params) and tech_params[sel_off] >= 1:
            tag["sak"] = f"0x{tech_params[sel_off + 1]:02X}"
    elif rf_tech == 0x01 and len(tech_params) >= 5:
        # NFC-B Poll: SENSB_RES_LEN[1], SENSB_RES[N] (PUPI = bytes 1..4)
        sensb_len = tech_params[0]
        sensb = tech_params[1 : 1 + sensb_len]
        if len(sensb) >= 5:
            tag["uid"] = ":".join(f"{b:02X}" for b in sensb[1:5])
    elif rf_tech == 0x02 and len(tech_params) >= 11:
        # NFC-F Poll: BitRate[1], SENSF_RES_LEN[1], SENSF_RES[N] (NFCID2 = bytes 2..9)
        sensf_len = tech_params[1]
        sensf = tech_params[2 : 2 + sensf_len]
        if len(sensf) >= 10:
            tag["uid"] = ":".join(f"{b:02X}" for b in sensf[2:10])
    elif rf_tech == 0x06 and len(tech_params) >= 10:
        # NFC-V Poll: RES_FLAG[1], DSFID[1], UID[8] (LSB first per ISO 15693)
        tag["dsfid"] = f"0x{tech_params[1]:02X}"
        tag["uid"] = ":".join(f"{b:02X}" for b in reversed(tech_params[2:10]))
    return tag


class St21NfcClient:
    def __init__(self, device: str = DEFAULT_DEVICE) -> None:
        if fcntl is None:
            raise RuntimeError("ST21NFC hardware access requires Linux")
        self.device = device
        self.fd = -1

    def __enter__(self) -> "St21NfcClient":
        self.fd = os.open(self.device, os.O_RDWR | os.O_NONBLOCK)
        try:
            arg = ctypes.c_uint32(0)
            fcntl.ioctl(self.fd, ST21NFC_SET_POLARITY_RISING, arg)
            fcntl.ioctl(self.fd, ST21NFC_PULSE_RESET, arg)
            time.sleep(0.15)
            while self.read_packet(0.1):
                pass
        except BaseException:
            os.close(self.fd)
            self.fd = -1
            raise
        return self

    def __exit__(self, *_exc) -> None:
        if self.fd >= 0:
            try:
                self.send_cmd(0x21, 0x06, b"\x00", timeout=0.3)  # RF_DEACTIVATE IDLE
            except Exception:
                pass
            os.close(self.fd)
            self.fd = -1

    def read_packet(self, timeout: float = 0.5) -> bytes:
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return b""
        hdr = os.read(self.fd, 3)
        if len(hdr) < 3:
            return hdr
        plen = hdr[2]
        body = bytearray()
        deadline = time.monotonic() + max(0.2, timeout)
        while len(body) < plen:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            r2, _, _ = select.select([self.fd], [], [], rem)
            if not r2:
                break
            chunk = os.read(self.fd, plen - len(body))
            if not chunk:
                break
            body.extend(chunk)
        return hdr + bytes(body)

    def send_cmd(self, mt_gid: int, oid: int, payload: bytes = b"", timeout: float = 1.0) -> tuple[bytes, list[bytes]]:
        """Send an NCI command and wait for its matching response, collecting any notifications."""
        pkt = bytes((mt_gid, oid, len(payload))) + payload
        os.write(self.fd, pkt)
        expected_rsp_hdr = bytes(((mt_gid & 0x0F) | 0x40, oid))
        ntfs: list[bytes] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rx = self.read_packet(max(0.05, deadline - time.monotonic()))
            if not rx:
                break
            if rx[:2] == expected_rsp_hdr:
                return rx, ntfs
            ntfs.append(rx)
        raise TimeoutError(f"timeout waiting for NCI response to {mt_gid:02X} {oid:02X}")

    def initialize(self) -> dict[str, object]:
        rsp_rst, ntfs = self.send_cmd(0x20, 0x00, b"\x00")
        if len(rsp_rst) < 4 or rsp_rst[3] != 0:
            raise RuntimeError(f"NCI CORE_RESET failed: {rsp_rst.hex()}")
        reset_ntf = next((p for p in ntfs if p[:2] == b"\x60\x00"), None)
        if reset_ntf is None:
            for _ in range(3):
                p = self.read_packet(0.4)
                if p[:2] == b"\x60\x00":
                    reset_ntf = p
                    break
        rsp_init, _ = self.send_cmd(0x20, 0x01, b"\x00\x00")
        info = parse_core_init_rsp(rsp_init)
        if reset_ntf is not None:
            info.update(parse_core_reset_ntf(reset_ntf))
        return info

    def start_discovery(self) -> None:
        # Map T1T/T2T/T3T/ISO-DEP/T5T -> Frame / ISO-DEP interfaces
        rsp_map, _ = self.send_cmd(
            0x21,
            0x00,
            b"\x05\x01\x01\x01\x02\x01\x01\x03\x01\x01\x04\x01\x02\x06\x01\x01",
        )
        if len(rsp_map) < 4 or rsp_map[3] != 0:
            raise RuntimeError(f"RF_DISCOVER_MAP failed: {rsp_map.hex()}")
        # Poll NFC-A, NFC-B, NFC-F, NFC-V
        rsp_disc, _ = self.send_cmd(0x21, 0x03, b"\x04\x00\x01\x01\x01\x02\x01\x06\x01")
        if len(rsp_disc) < 4 or rsp_disc[3] != 0:
            raise RuntimeError(f"RF_DISCOVER failed: {rsp_disc.hex()}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="headless-nfc.py",
        description="Bare-metal NCI 2.0 NFC reader for Pixel 6 / 6 Pro ST21NFC (/dev/st21nfc).",
    )
    p.add_argument("--device", default=DEFAULT_DEVICE)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_i = sub.add_parser("info", help="Reset ST21NFC, initialize NCI 2.0, and print controller info")
    sp_i.add_argument("--json", action="store_true")

    sp_p = sub.add_parser("poll", help="Poll for NFC-A/B/F/V tags and print UIDs")
    sp_p.add_argument("--timeout", type=float, default=15.0, help="Polling timeout in seconds (0 = forever)")
    sp_p.add_argument("--once", action="store_true", help="Exit after detecting the first tag")
    sp_p.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    stop = False

    def _sig(_s, _f) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    try:
        with St21NfcClient(args.device) as nfc:
            info = nfc.initialize()
            if args.cmd == "info":
                if args.json:
                    print(json.dumps(info, indent=2))
                else:
                    print(
                        f"[headless-nfc] {info.get('manufacturer', '?')} NCI {info.get('nci_version', '?')} "
                        f"interfaces={info.get('num_rf_interfaces')} max_ctrl={info.get('max_ctrl_packet_size')} "
                        f"mfr={info.get('mfr_info_hex', '')}"
                    )
                return 0

            if args.cmd == "poll":
                nfc.start_discovery()
                if not args.json:
                    print(f"[headless-nfc] polling NFC-A/B/F/V on {args.device} (timeout={args.timeout}s)...", flush=True)
                deadline = (time.monotonic() + args.timeout) if args.timeout > 0 else float("inf")
                found: list[dict[str, object]] = []
                while not stop and time.monotonic() < deadline:
                    wait = min(0.25, max(0.05, deadline - time.monotonic()))
                    pkt = nfc.read_packet(wait)
                    if not pkt:
                        continue
                    if pkt[:2] == b"\x61\x05":
                        tag = parse_rf_intf_activated_ntf(pkt)
                        found.append(tag)
                        if args.json:
                            print(json.dumps(tag), flush=True)
                        else:
                            print(
                                f"  TAG: {tag['technology']} proto={tag['protocol']} "
                                f"uid={tag.get('uid', '?')} atqa={tag.get('atqa', '-')} sak={tag.get('sak', '-')}",
                                flush=True,
                            )
                        if args.once:
                            break
                        # Deactivate to discovery (0x03) so we can detect the next tag
                        nfc.send_cmd(0x21, 0x06, b"\x03", timeout=0.5)
                if not found and not args.json:
                    print("[headless-nfc] no tag detected before timeout")
                return 0
    except Exception as exc:
        print(f"[headless-nfc] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
