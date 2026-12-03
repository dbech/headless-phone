#!/usr/bin/env python3
"""Mount Android's stock `vendor` logical partition from `super` read-only at /vendor
and optionally load the device Wi-Fi kernel module (e.g. bcmdhd4389).

Zero proprietary firmware is redistributed: all Wi-Fi/SoC firmware blobs are read
directly from the device's own factory/GrapheneOS `super` partition at runtime.

Safety & format guarantees (matching AOSP fs_mgr/liblp):
  - Validates LP geometry (primary 0x1000 + backup 0x2000) including SHA-256 checksum.
  - Selects LP metadata slot from booted androidboot.slot_suffix (with explicit
    logged cross-slot fallback when the active slot has no populated `vendor`
    extents, e.g. Linux booted on slot _b while factory Android super lives in _a).
  - Validates LP header version (10.0..10.2), bounds within `metadata_max_size`,
    table SHA-256 checksum, and header SHA-256 checksum (with backup fallback).
  - Validates extent indexes, nonzero lengths, backing block_device == `super`,
    and physical sector bounds against `super` device size.
  - Exposes the logical partition strictly via a block-level read-only dm-linear
    mapping (`/dev/mapper/headless-vendor`, verified `/sys/block/<dm>/ro == 1`
    and exact table match before reuse), preventing any filesystem journal replay
    writes into `super`.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import re
import stat
import struct
import subprocess
import sys
import time

LP_GEOMETRY_PRIMARY_OFFSET = 4096
LP_GEOMETRY_BACKUP_OFFSET = 8192
LP_GEOMETRY_BLOCK_SIZE = 4096
LP_PRIMARY_METADATA_BASE = 12288
LP_GEOMETRY_MAGIC = 0x616C4467  # "gDla"
LP_GEOMETRY_SIZE = 52
LP_HEADER_MAGIC = 0x414C5030    # "0PLA"
LP_HEADER_MIN_SIZE = 128        # v10.0
LP_HEADER_MAX_SIZE = 256        # v10.2
LP_MAX_METADATA_LIMIT = 1024 * 1024  # 1 MiB sanity cap
LP_TARGET_TYPE_LINEAR = 0
LP_TARGET_TYPE_ZERO = 1
SECTOR_SIZE = 512
DM_NAME = "headless-vendor"

SLOT_SUFFIX_RE = re.compile(r'(?:^|\s)androidboot\.slot_suffix\s*=\s*"?(_[ab])"?(?=$|\s)')


def read_slot_suffix() -> str | None:
    found: set[str] = set()
    for path_str in ("/proc/cmdline", "/proc/bootconfig"):
        p = pathlib.Path(path_str)
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for m in SLOT_SUFFIX_RE.finditer(text):
            found.add(m.group(1))
    if len(found) == 1:
        return next(iter(found))
    return None


def find_unique_part_block_device(partname: str, boot_device: str = "") -> pathlib.Path | None:
    matches: list[pathlib.Path] = []
    for uev in sorted(pathlib.Path("/sys/class/block").glob("*/uevent")):
        try:
            text = uev.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        kv = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        if kv.get("PARTNAME") != partname or "DEVNAME" not in kv:
            continue
        if boot_device:
            try:
                if boot_device not in str(uev.parent.resolve()):
                    continue
            except OSError:
                continue
        cand = pathlib.Path("/dev") / kv["DEVNAME"]
        if cand.exists():
            matches.append(cand)
    return matches[0] if len(matches) == 1 else None


def wait_for_super_device(boot_device: str, wait_seconds: int) -> pathlib.Path | None:
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        dev = find_unique_part_block_device("super", boot_device=boot_device)
        if dev is not None:
            return dev
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def get_device_size_bytes(f) -> int:
    pos = f.tell()
    f.seek(0, os.SEEK_END)
    size = f.tell()
    f.seek(pos, os.SEEK_SET)
    return size


def parse_validated_geometry(f) -> tuple[int, int, int]:
    """Return (metadata_max_size, metadata_slot_count, logical_block_size) from primary or backup geometry."""
    last_err = "no valid LP geometry found"
    for label, off in (("primary", LP_GEOMETRY_PRIMARY_OFFSET), ("backup", LP_GEOMETRY_BACKUP_OFFSET)):
        try:
            f.seek(off)
            raw = f.read(LP_GEOMETRY_SIZE)
        except OSError as exc:
            last_err = f"{label} geometry I/O error: {exc}"
            continue
        if len(raw) != LP_GEOMETRY_SIZE:
            last_err = f"{label} geometry short read"
            continue
        magic, struct_size, stored_sha, max_meta, slot_cnt, lba_sz = struct.unpack_from("<II32sIII", raw, 0)
        if magic != LP_GEOMETRY_MAGIC or struct_size != LP_GEOMETRY_SIZE:
            last_err = f"{label} geometry magic/size mismatch (0x{magic:08x}, {struct_size})"
            continue
        zeroed = bytearray(raw)
        zeroed[8:40] = b"\x00" * 32
        calc_sha = hashlib.sha256(zeroed).digest()
        if calc_sha != stored_sha:
            last_err = f"{label} geometry SHA-256 checksum mismatch"
            continue
        if not (4096 <= max_meta <= LP_MAX_METADATA_LIMIT) or (max_meta % SECTOR_SIZE) != 0:
            last_err = f"{label} geometry invalid metadata_max_size={max_meta}"
            continue
        if not (1 <= slot_cnt <= 8) or lba_sz < SECTOR_SIZE or (lba_sz % SECTOR_SIZE) != 0:
            last_err = f"{label} geometry invalid slot_cnt={slot_cnt} lba_sz={lba_sz}"
            continue
        return max_meta, slot_cnt, lba_sz
    raise ValueError(last_err)


def min_data_sector_for_geometry(max_meta: int, slot_cnt: int) -> int:
    """First 512-byte sector strictly past primary+backup geometry and all primary+backup metadata slots."""
    total_meta_bytes = LP_GEOMETRY_PRIMARY_OFFSET + (LP_GEOMETRY_BLOCK_SIZE + max_meta * slot_cnt) * 2
    return (total_meta_bytes + SECTOR_SIZE - 1) // SECTOR_SIZE


def parse_lp_slot_at_offset(
    f,
    offset: int,
    max_meta: int,
    dev_size: int,
    min_data_sector: int = 0,
) -> dict[str, list[tuple[int, int, int]]]:
    """Parse and SHA-256-verify one LP metadata slot at byte `offset`."""
    if offset < 0 or offset + max_meta > dev_size:
        raise ValueError(f"metadata slot offset {offset} out of bounds for device size {dev_size}")
    f.seek(offset)
    probe = f.read(LP_HEADER_MAX_SIZE)
    if len(probe) < LP_HEADER_MIN_SIZE:
        raise ValueError("short read of LP header")

    magic, maj, mino, hdr_sz, stored_hdr_sha, tab_sz, stored_tab_sha = struct.unpack_from("<IHHI32sI32s", probe, 0)
    if magic != LP_HEADER_MAGIC:
        raise ValueError(f"bad LP header magic: 0x{magic:08x}")
    if maj != 10 or mino > 2:
        raise ValueError(f"unsupported LP metadata version {maj}.{mino} (expected 10.0..10.2)")
    if not (LP_HEADER_MIN_SIZE <= hdr_sz <= LP_HEADER_MAX_SIZE) or hdr_sz > max_meta:
        raise ValueError(f"invalid LP header size {hdr_sz}")
    if tab_sz > (max_meta - hdr_sz):
        raise ValueError(f"LP tables_size {tab_sz} exceeds metadata_max_size {max_meta} - {hdr_sz}")

    hdr_bytes = probe[:hdr_sz]
    zeroed_hdr = bytearray(hdr_bytes)
    zeroed_hdr[12:44] = b"\x00" * 32
    if hashlib.sha256(zeroed_hdr).digest() != stored_hdr_sha:
        raise ValueError("LP header SHA-256 checksum mismatch")

    f.seek(offset + hdr_sz)
    tabs = f.read(tab_sz)
    if len(tabs) != tab_sz:
        raise ValueError("short read of LP tables")
    if hashlib.sha256(tabs).digest() != stored_tab_sha:
        raise ValueError("LP tables SHA-256 checksum mismatch")

    p_off, p_num, p_es = struct.unpack_from("<III", hdr_bytes, 80)
    e_off, e_num, e_es = struct.unpack_from("<III", hdr_bytes, 92)
    b_off, b_num, b_es = struct.unpack_from("<III", hdr_bytes, 116)
    if p_es < 52 or e_es < 24 or b_es < 64:
        raise ValueError(f"unexpected LP descriptor sizes: p={p_es}, e={e_es}, b={b_es}")
    if p_off + (p_num * p_es) > tab_sz or e_off + (e_num * e_es) > tab_sz or b_off + (b_num * b_es) > tab_sz:
        raise ValueError("LP descriptor table exceeds tables_size")

    # Parse block_devices table so every linear extent's target_source is verified against `super`.
    block_devices: list[tuple[str, int, int]] = []
    for i in range(b_num):
        bo = b_off + i * b_es
        first_logical_sec, _, _, size_bytes = struct.unpack_from("<QIIQ", tabs, bo)
        bname = tabs[bo + 24 : bo + 60].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        block_devices.append((bname, first_logical_sec, size_bytes))

    dev_sectors = dev_size // SECTOR_SIZE
    result: dict[str, list[tuple[int, int, int]]] = {}
    for i in range(p_num):
        po = p_off + i * p_es
        name = tabs[po : po + 36].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        _, first_ext, num_ext, _ = struct.unpack_from("<IIII", tabs, po + 36)
        if num_ext == 0:
            continue
        if first_ext + num_ext > e_num:
            raise ValueError(f"partition {name} extent range [{first_ext}..{first_ext + num_ext}) > {e_num}")
        exts: list[tuple[int, int, int]] = []
        for j in range(num_ext):
            eo = e_off + (first_ext + j) * e_es
            num_sec, ttype, tdata, tsrc = struct.unpack_from("<QIQI", tabs, eo)
            if num_sec == 0:
                raise ValueError(f"partition {name} has zero-length extent")
            if ttype == LP_TARGET_TYPE_LINEAR:
                if tsrc >= len(block_devices):
                    raise ValueError(f"partition {name} extent target_source {tsrc} out of range")
                bname, first_logical_sec, bsize = block_devices[tsrc]
                if bname != "super":
                    raise ValueError(f"partition {name} linear extent targets non-super device {bname!r}")
                if first_logical_sec < min_data_sector:
                    raise ValueError(
                        f"partition {name} block_device first_logical_sector {first_logical_sec} "
                        f"overlaps LP metadata region (< {min_data_sector})"
                    )
                min_allowed_sec = max(first_logical_sec, min_data_sector)
                usable_sectors = min(dev_sectors, bsize // SECTOR_SIZE) if bsize > 0 else dev_sectors
                if tdata < min_allowed_sec or (tdata + num_sec) > usable_sectors:
                    raise ValueError(
                        f"partition {name} extent [{tdata}..{tdata + num_sec}) out of super bounds "
                        f"[{min_allowed_sec}..{usable_sectors})"
                    )
            elif ttype != LP_TARGET_TYPE_ZERO:
                raise ValueError(f"partition {name} has unsupported LP extent target type {ttype}")
            exts.append((num_sec, ttype, tdata))
        result[name] = exts
    return result


def parse_lp_slot_with_backup(super_dev: pathlib.Path, slot_index: int) -> dict[str, list[tuple[int, int, int]]]:
    """Read validated LP metadata for `slot_index`, falling back from primary to backup copy."""
    with super_dev.open("rb") as f:
        dev_size = get_device_size_bytes(f)
        max_meta, slot_cnt, _ = parse_validated_geometry(f)
        if slot_index < 0 or slot_index >= slot_cnt:
            raise ValueError(f"slot_index {slot_index} out of range for slot_count={slot_cnt}")
        min_data_sec = min_data_sector_for_geometry(max_meta, slot_cnt)

        primary_off = LP_PRIMARY_METADATA_BASE + (slot_index * max_meta)
        # Per AOSP fs_mgr/liblp/utility.cpp GetBackupMetadataOffset(), backup slots
        # immediately follow the primary metadata slots:
        #   LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE*2 + max_meta*(slot_cnt + slot_index)
        backup_off = LP_PRIMARY_METADATA_BASE + ((slot_cnt + slot_index) * max_meta)

        errors: list[str] = []
        for label, off in (("primary", primary_off), ("backup", backup_off)):
            try:
                return parse_lp_slot_at_offset(f, off, max_meta, dev_size, min_data_sector=min_data_sec)
            except (ValueError, OSError) as exc:
                errors.append(f"{label}@{off}: {exc}")
        raise ValueError("; ".join(errors))


def get_mount_entry(mountpoint: pathlib.Path) -> tuple[str, list[str]] | None:
    """Return (source, options_list) for the topmost mount on `mountpoint`, or None if not mounted."""
    try:
        mounts = pathlib.Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    target = str(mountpoint)
    found: tuple[str, list[str]] | None = None
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[1] == target:
            found = (fields[0], fields[3].split(","))
    return found


def same_block_device(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        sa = os.stat(a)
        sb = os.stat(b)
    except OSError:
        return False
    return stat.S_ISBLK(sa.st_mode) and stat.S_ISBLK(sb.st_mode) and sa.st_rdev == sb.st_rdev


def remove_dm_mapping(dm_name: str) -> None:
    try:
        rm = subprocess.run(["dmsetup", "remove", dm_name], capture_output=True, text=True, check=False)
        if rm.returncode != 0:
            print(
                f"[headless-vendor] WARN: cleanup dmsetup remove {dm_name} failed: {rm.stderr.strip()}",
                file=sys.stderr,
            )
    except OSError as exc:
        print(f"[headless-vendor] WARN: cleanup dmsetup remove {dm_name} error: {exc}", file=sys.stderr)


def build_dm_table(super_dev: pathlib.Path, exts: list[tuple[int, int, int]]) -> str:
    st = os.stat(super_dev)
    if not stat.S_ISBLK(st.st_mode):
        raise ValueError(f"{super_dev} is not a block device")
    dev_maj_min = f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}"
    lines: list[str] = []
    logical_sec = 0
    for num_sec, ttype, tdata in exts:
        if ttype == LP_TARGET_TYPE_LINEAR:
            lines.append(f"{logical_sec} {num_sec} linear {dev_maj_min} {tdata}")
        elif ttype == LP_TARGET_TYPE_ZERO:
            lines.append(f"{logical_sec} {num_sec} zero")
        else:
            raise ValueError(f"unsupported extent target type {ttype}")
        logical_sec += num_sec
    return "\n".join(lines) + "\n"


def verify_readonly_dm(dm_name: str, expected_table: str) -> bool:
    """Confirm /dev/mapper/<dm_name> is block-level read-only (ro==1) and has the exact expected DM table."""
    dm_path = pathlib.Path("/dev/mapper") / dm_name
    if not dm_path.exists():
        return False
    real_name = dm_path.resolve().name
    ro_file = pathlib.Path("/sys/class/block") / real_name / "ro"
    try:
        if ro_file.read_text(encoding="utf-8").strip() != "1":
            return False
    except OSError:
        return False

    tbl = subprocess.run(["dmsetup", "table", dm_name], capture_output=True, text=True, check=False)
    if tbl.returncode != 0:
        return False
    got_lines = [ln.strip() for ln in tbl.stdout.splitlines() if ln.strip()]
    want_lines = [ln.strip() for ln in expected_table.splitlines() if ln.strip()]
    return got_lines == want_lines


def mount_vendor(super_dev: pathlib.Path, mountpoint: pathlib.Path, preferred_suffix: str | None) -> bool:
    # Always resolve and validate the expected LP vendor extents first so even an
    # already-mounted /vendor is verified against the expected read-only DM device.
    # Try booted slot's LP metadata first; if its vendor partition has no extents
    # (common when factory Android flashed super to slot _a and Linux runs on slot _b),
    # explicitly log and fall back to the opposite slot.
    primary_slot = 1 if preferred_suffix == "_b" else 0
    slot_order = [(primary_slot, "_b" if primary_slot == 1 else "_a")]
    other_slot = 1 - primary_slot
    slot_order.append((other_slot, "_b" if other_slot == 1 else "_a"))

    chosen_name: str | None = None
    chosen_exts: list[tuple[int, int, int]] = []
    chosen_slot: int | None = None

    for idx, (slot_idx, slot_sfx) in enumerate(slot_order):
        try:
            parts = parse_lp_slot_with_backup(super_dev, slot_idx)
        except (ValueError, OSError) as exc:
            print(f"[headless-vendor] WARN: LP metadata slot {slot_idx} invalid: {exc}", file=sys.stderr)
            continue

        for cand in (f"vendor{slot_sfx}", "vendor"):
            if cand in parts and parts[cand]:
                if idx > 0:
                    print(
                        f"[headless-vendor] note: active slot {primary_slot} has no populated vendor partition; "
                        f"falling back to metadata slot {slot_idx} ({cand})"
                    )
                chosen_name = cand
                chosen_exts = parts[cand]
                chosen_slot = slot_idx
                break
        if chosen_name:
            break

    if not chosen_name or chosen_slot is None:
        print(f"[headless-vendor] ERROR: no valid populated vendor logical partition in {super_dev}", file=sys.stderr)
        return False

    expected_table = build_dm_table(super_dev, chosen_exts)
    dm_dev = pathlib.Path("/dev/mapper") / DM_NAME

    existing_mount = get_mount_entry(mountpoint)
    if existing_mount is not None:
        src, opts = existing_mount
        if "ro" not in opts or not same_block_device(pathlib.Path(src), dm_dev) or not verify_readonly_dm(DM_NAME, expected_table):
            print(
                f"[headless-vendor] ERROR: existing mount on {mountpoint} ({src}, opts={','.join(opts)}) "
                f"does not match verified read-only {dm_dev}; refusing reuse",
                file=sys.stderr,
            )
            return False
        print(f"[headless-vendor] {mountpoint} is already mounted from verified read-only {dm_dev}")
        return True

    created_dm = False
    if dm_dev.exists():
        if not verify_readonly_dm(DM_NAME, expected_table):
            print(
                f"[headless-vendor] ERROR: existing {dm_dev} does not match expected read-only table; refusing reuse",
                file=sys.stderr,
            )
            return False
    else:
        dm = subprocess.run(
            ["dmsetup", "create", "--readonly", DM_NAME],
            input=expected_table,
            text=True,
            capture_output=True,
            check=False,
        )
        if dm.returncode != 0:
            print(f"[headless-vendor] ERROR: dmsetup create --readonly {DM_NAME} failed: {dm.stderr.strip()}", file=sys.stderr)
            return False
        created_dm = True

    try:
        if created_dm and not verify_readonly_dm(DM_NAME, expected_table):
            print(f"[headless-vendor] ERROR: newly created {dm_dev} failed read-only/table verification", file=sys.stderr)
            remove_dm_mapping(DM_NAME)
            return False

        mountpoint.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(["mount", "-o", "ro", str(dm_dev), str(mountpoint)], capture_output=True, text=True, check=False)
        if res.returncode != 0:
            print(f"[headless-vendor] ERROR: mount {dm_dev} -> {mountpoint} failed: {res.stderr.strip()}", file=sys.stderr)
            if created_dm:
                remove_dm_mapping(DM_NAME)
            return False
    except Exception as exc:
        print(f"[headless-vendor] ERROR: unexpected failure while mounting {dm_dev}: {exc}", file=sys.stderr)
        if created_dm:
            remove_dm_mapping(DM_NAME)
        return False

    total_mib = sum(n for n, _, _ in chosen_exts) * SECTOR_SIZE // (1024 * 1024)
    print(
        f"[headless-vendor] mounted slot {chosen_slot} {chosen_name} "
        f"({total_mib} MiB, {len(chosen_exts)} extent(s)) -> {mountpoint} (block-level ro)"
    )
    return True


def read_config() -> dict[str, str]:
    cfg: dict[str, str] = {"BOOT_DEVICE": "", "WIFI_MODULE": "", "VENDOR_MODULES": ""}
    for path_str in ("/etc/headless-phone/bootctrl.conf", "/etc/headless-phone/vendor.conf"):
        p = pathlib.Path(path_str)
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def resolve_vendor_modules(cfg: dict[str, str]) -> list[str]:
    raw = cfg.get("VENDOR_MODULES", "").strip() or cfg.get("WIFI_MODULE", "").strip()
    modules: list[str] = []
    for token in raw.replace(",", " ").split():
        mod = token.strip()
        if mod and mod not in modules:
            modules.append(mod)
    return modules


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mount stock Android vendor partition read-only for firmware.")
    parser.add_argument("--mountpoint", type=pathlib.Path, default=pathlib.Path("/vendor"))
    parser.add_argument("--wait-seconds", type=int, default=10, help="Bounded wait for PARTNAME=super block device")
    parser.add_argument("--no-modprobe", action="store_true", help="Skip loading VENDOR_MODULES after mounting /vendor")
    args = parser.parse_args(argv)

    cfg = read_config()
    vendor_mods = resolve_vendor_modules(cfg)
    super_dev = wait_for_super_device(cfg["BOOT_DEVICE"], args.wait_seconds)
    if super_dev is None:
        if vendor_mods:
            print(
                f"[headless-vendor] ERROR: super partition not found after {args.wait_seconds}s "
                f"(required for vendor modules: {', '.join(vendor_mods)})",
                file=sys.stderr,
            )
            return 1
        print(f"[headless-vendor] super partition not found after {args.wait_seconds}s; skipping vendor mount")
        return 0

    suffix = read_slot_suffix()
    if not mount_vendor(super_dev, args.mountpoint, suffix):
        return 1

    if vendor_mods and not args.no_modprobe:
        failed = 0
        for mod in vendor_mods:
            mp = subprocess.run(["/sbin/modprobe", mod], capture_output=True, text=True, check=False)
            if mp.returncode != 0:
                print(f"[headless-vendor] ERROR: modprobe {mod} failed: {mp.stderr.strip()}", file=sys.stderr)
                failed += 1
            else:
                print(f"[headless-vendor] loaded vendor firmware module {mod}")
        if failed:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
