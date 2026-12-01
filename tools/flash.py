#!/usr/bin/env python3
"""Host flasher for headless-phone (Windows + Linux).

Flashes a matched boot image set (boot.img, vendor_boot.img, optional init_boot.img,
dtbo.img) to a chosen A/B slot, and optionally flashes a Debian rootfs image
to userdata (with optional flash-time cloud-init NoCloud provisioning seed
injected into /var/lib/cloud/seed/nocloud/ with byte-for-byte read-back verification,
0600 permissions, and sparse conversion).
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from mkconfig import build_seed, load_yaml_config, write_seed_dir

SEED_EXT4_DIR = "/var/lib/cloud/seed/nocloud"


def find_fastboot() -> str:
    exe = "fastboot.exe" if platform.system() == "Windows" else "fastboot"
    hit = shutil.which(exe) or shutil.which("fastboot")
    if hit:
        return hit
    candidates: list[Path] = []
    if platform.system() == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / exe)
        candidates.append(Path("C:/platform-tools") / exe)
    else:
        candidates.extend(
            [
                Path.home() / "Android" / "Sdk" / "platform-tools" / exe,
                Path("/usr/lib/android-sdk/platform-tools") / exe,
            ]
        )
    for p in candidates:
        if p.is_file():
            return str(p)
    raise SystemExit("ERROR: fastboot not found on PATH or Android SDK platform-tools")


def run_cmd(cmd: list[str], dry_run: bool = False) -> None:
    print("+", " ".join(cmd))
    if dry_run:
        return
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise SystemExit(f"ERROR: command failed with exit code {res.returncode}")


def run_fb(fastboot: str, serial: str | None, args: list[str], dry_run: bool) -> None:
    cmd = [fastboot]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    run_cmd(cmd, dry_run=dry_run)


def to_wsl_path(p: Path) -> str:
    res = subprocess.run(["wsl", "wslpath", "-a", p.resolve().as_posix()], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def run_debugfs(is_win: bool, args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = (["wsl", "debugfs"] if is_win else ["debugfs"]) + args
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def inject_seed_into_ext4(raw_ext4: Path, seed_dir: Path, files: dict[str, str]) -> Path:
    """Inject cloud-init NoCloud seed files into a copy of raw_ext4 via debugfs -w,
    set root-only ownership/mode, verify byte-for-byte read-back, and convert to sparse
    when img2simg is available."""
    work_ext4 = seed_dir / "userdata-provisioned.ext4"
    shutil.copy2(raw_ext4, work_ext4)

    is_win = platform.system() == "Windows"
    if not is_win and not shutil.which("debugfs"):
        raise SystemExit("ERROR: debugfs (e2fsprogs) is required to inject pre-boot config into userdata")
    if is_win and not shutil.which("wsl"):
        raise SystemExit("ERROR: WSL with e2fsprogs (debugfs) is required on Windows to inject pre-boot config")

    img_arg = to_wsl_path(work_ext4) if is_win else str(work_ext4)

    # Ensure parent directories exist and lock seed directory to root-only (0700).
    prep_cmds = [
        'mkdir "/var/lib/cloud"',
        'mkdir "/var/lib/cloud/seed"',
        f'mkdir "{SEED_EXT4_DIR}"',
        f'sif "{SEED_EXT4_DIR}" mode 040700',
        f'sif "{SEED_EXT4_DIR}" uid 0',
        f'sif "{SEED_EXT4_DIR}" gid 0',
    ]
    prep_file = seed_dir / "debugfs-prep.cmds"
    prep_file.write_text("\n".join(prep_cmds) + "\n", encoding="utf-8", newline="\n")
    prep_arg = to_wsl_path(prep_file) if is_win else str(prep_file)
    # mkdir returns a non-fatal "Ext2 file already exists" if already present; ignore that step's text,
    # then strictly verify every write and read-back below.
    run_debugfs(is_win, ["-w", "-f", prep_arg, img_arg])

    for fname, expected_text in files.items():
        fpath = seed_dir / fname
        src_arg = to_wsl_path(fpath) if is_win else str(fpath)
        dst_path = f"{SEED_EXT4_DIR}/{fname}"
        mode_oct = "0100600" if fname in ("user-data", "network-config") else "0100644"

        # Remove any pre-existing file (non-fatal if absent), then write & lock permissions.
        run_debugfs(is_win, ["-w", "-R", f'rm "{dst_path}"', img_arg])

        wres = run_debugfs(is_win, ["-w", "-R", f'write "{src_arg}" "{dst_path}"', img_arg])
        if wres.returncode != 0 or "EXT2" in wres.stderr or "not found" in wres.stderr.lower():
            raise SystemExit(f"ERROR: debugfs write failed for {dst_path}: {wres.stderr.strip()}")

        for attr_cmd in (
            f'sif "{dst_path}" mode {mode_oct}',
            f'sif "{dst_path}" uid 0',
            f'sif "{dst_path}" gid 0',
        ):
            sres = run_debugfs(is_win, ["-w", "-R", attr_cmd, img_arg])
            if sres.returncode != 0 or "not found" in sres.stderr.lower():
                raise SystemExit(f"ERROR: debugfs '{attr_cmd}' failed: {sres.stderr.strip()}")

        # Byte-for-byte read-back verification.
        rres = run_debugfs(is_win, ["-R", f'cat "{dst_path}"', img_arg])
        if rres.returncode != 0 or rres.stdout != expected_text:
            raise SystemExit(
                f"ERROR: read-back verification failed for {dst_path} "
                f"(rc={rres.returncode}, len_got={len(rres.stdout)}, len_want={len(expected_text)})"
            )

        # Inode permission/owner verification.
        st = run_debugfs(is_win, ["-R", f'stat "{dst_path}"', img_arg])
        want_tail = "0600" if mode_oct == "0100600" else "0644"
        if f"Mode:  {mode_oct}" not in st.stdout and f"Mode: {mode_oct}" not in st.stdout and want_tail not in st.stdout:
            raise SystemExit(f"ERROR: mode verification failed for {dst_path}:\n{st.stdout}")

    print(f"Verified NoCloud seed injection ({', '.join(files)}) -> {SEED_EXT4_DIR}")

    # Convert to Android sparse image when img2simg is available to minimize USB transfer size.
    sparse_out = seed_dir / "userdata-provisioned.simg"
    if not is_win and shutil.which("img2simg"):
        run_cmd(["img2simg", str(work_ext4), str(sparse_out)])
        return sparse_out
    if is_win:
        chk = subprocess.run(["wsl", "sh", "-c", "command -v img2simg"], capture_output=True, check=False)
        if chk.returncode == 0:
            run_cmd(["wsl", "img2simg", img_arg, to_wsl_path(sparse_out)])
            return sparse_out

    return work_ext4


def main() -> int:
    parser = argparse.ArgumentParser(description="Flash headless-phone boot set and/or rootfs via fastboot.")
    parser.add_argument("--boot-dir", type=Path, required=True, help="Directory containing boot.img, vendor_boot.img, dtbo.img")
    parser.add_argument("--slot", choices=["a", "b"], required=True, help="Target A/B slot to flash and activate")
    parser.add_argument("--serial", default=None, help="Fastboot device serial (optional if only one device connected)")
    parser.add_argument("--userdata", type=Path, default=None, help="Optional Debian rootfs image (.ext4 or .simg) to flash to userdata")
    parser.add_argument(
        "--vbmeta",
        type=Path,
        default=None,
        help="Optional vbmeta.img to flash with --disable-verity --disable-verification on the target slot",
    )
    # Optional pre-first-boot provisioning flags (injected into userdata if provided)
    parser.add_argument("--config", type=Path, default=None, help="Optional YAML node config for pre-first-boot cloud-init seed")
    parser.add_argument("--hostname", default=None, help="Optional pre-first-boot hostname")
    parser.add_argument("--user", default=None, help="Optional admin username (default: pixel; non-default locks pixel)")
    parser.add_argument("--password", default=None, help="Optional admin password override")
    parser.add_argument("--ssh-key", action="append", default=[], help="Optional SSH public key or .pub file (repeatable)")
    parser.add_argument("--disable-password-auth", action="store_true", help="Opt-in: disable SSH password auth (requires --ssh-key)")
    parser.add_argument("--wifi-ssid", default=None, help="Optional Wi-Fi SSID (Phase 3+)")
    parser.add_argument("--wifi-psk", default=None, help="Optional Wi-Fi passphrase")
    parser.add_argument("--static-ip", default=None, help="Optional wired CIDR (e.g. 192.168.88.50/24)")
    parser.add_argument("--gateway", default=None, help="Optional default gateway for --static-ip")
    parser.add_argument("--dns", action="append", default=[], help="Optional DNS server IP (repeatable)")
    parser.add_argument("--reboot", action="store_true", help="Reboot device after flashing")
    parser.add_argument("--dry-run", action="store_true", help="Print fastboot commands without executing them")
    args = parser.parse_args()

    # Validate ALL inputs before executing any fastboot command.
    fastboot = find_fastboot()
    boot_dir = args.boot_dir
    slot = args.slot

    for name in ("boot.img", "vendor_boot.img", "dtbo.img"):
        if not (boot_dir / name).is_file():
            raise SystemExit(f"ERROR: missing required boot image: {boot_dir / name}")

    if args.vbmeta is not None and not args.vbmeta.is_file():
        raise SystemExit(f"ERROR: missing vbmeta image: {args.vbmeta}")

    if args.userdata is not None and not args.userdata.is_file():
        raise SystemExit(f"ERROR: missing userdata image: {args.userdata}")

    has_seed_opts = any(
        [
            args.config,
            args.hostname,
            args.user,
            args.password is not None,
            args.ssh_key,
            args.disable_password_auth,
            args.wifi_ssid,
            args.wifi_psk is not None,
            args.static_ip,
            args.gateway,
            args.dns,
        ]
    )
    if has_seed_opts and args.userdata is None:
        raise SystemExit("ERROR: pre-boot provisioning flags require --userdata <rootfs.ext4>")

    with tempfile.TemporaryDirectory(prefix="headless-flash-") as tmp:
        tmp_dir = Path(tmp)
        userdata_to_flash = args.userdata

        if has_seed_opts and args.userdata is not None:
            if args.userdata.suffix == ".simg":
                raise SystemExit("ERROR: pass the raw .ext4 rootfs image (not .simg) when injecting pre-boot config")

            cfg = load_yaml_config(args.config) if args.config else {}
            if args.hostname:
                cfg["hostname"] = args.hostname
            if args.user:
                cfg["user"] = args.user
            if args.password is not None:
                cfg["password"] = args.password
            if args.disable_password_auth:
                cfg["disable_password_auth"] = True
            if args.wifi_ssid:
                cfg["wifi_ssid"] = args.wifi_ssid
            if args.wifi_psk is not None:
                cfg["wifi_psk"] = args.wifi_psk
            if args.static_ip:
                cfg["static_ip"] = args.static_ip
            if args.gateway:
                cfg["gateway"] = args.gateway
            if args.dns:
                cfg["dns"] = list(cfg.get("dns") or []) + list(args.dns)
            keys = list(cfg.get("ssh_authorized_keys") or [])
            for item in args.ssh_key:
                p = Path(item)
                keys.append(p.read_text(encoding="utf-8").strip() if p.is_file() else item.strip())
            if keys:
                cfg["ssh_authorized_keys"] = keys

            files = build_seed(cfg)
            write_seed_dir(tmp_dir, files)

            if not args.dry_run:
                userdata_to_flash = inject_seed_into_ext4(args.userdata, tmp_dir, files)
            else:
                print(f"[dry-run] would inject NoCloud seed ({', '.join(files)}) into {args.userdata}")

        if args.vbmeta is not None:
            run_fb(
                fastboot,
                args.serial,
                ["--disable-verity", "--disable-verification", "flash", f"vbmeta_{slot}", str(args.vbmeta)],
                args.dry_run,
            )

        run_fb(fastboot, args.serial, ["flash", f"boot_{slot}", str(boot_dir / "boot.img")], args.dry_run)
        if (boot_dir / "init_boot.img").is_file():
            run_fb(fastboot, args.serial, ["flash", f"init_boot_{slot}", str(boot_dir / "init_boot.img")], args.dry_run)
        run_fb(fastboot, args.serial, ["flash", f"vendor_boot_{slot}", str(boot_dir / "vendor_boot.img")], args.dry_run)
        run_fb(fastboot, args.serial, ["flash", f"dtbo_{slot}", str(boot_dir / "dtbo.img")], args.dry_run)

        if userdata_to_flash is not None:
            run_fb(fastboot, args.serial, ["flash", "userdata", str(userdata_to_flash)], args.dry_run)

        run_fb(fastboot, args.serial, [f"--set-active={slot}"], args.dry_run)
        if args.reboot:
            run_fb(fastboot, args.serial, ["reboot"], args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
