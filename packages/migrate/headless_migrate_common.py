#!/usr/bin/env python3
"""Shared migration, atomic I/O, and kernel-activation reconciliation helpers.

Packaged into `/usr/lib/headless-phone/headless_migrate_common.py` by both
`headless-phone-system` Debian and Arch builders and shared by
`headless_apt_migrate.py`, `headless_pacman_migrate.py`, and kernel package
maintainer scripts.

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from typing import Any

# Known pre-manifest stock SHA-256 digests shared across Debian and Arch installs.
SHARED_KNOWN_STOCK_SHA256: dict[str, frozenset[str]] = {
    "/etc/sysctl.d/90-headless-phone.conf": frozenset(
        {"4665a323a549ebdf614f98f408fcaac179a6cd88dbf32bfe2649fd3010fdb3bd"}
    ),
    "/etc/udev/rules.d/90-headless-usb-role.rules": frozenset(
        {"6e2b0248ae44c313babe2992d8369fef4ffc97e147edc8b8f98382a22eedc26e"}
    ),
    "/etc/udev/rules.d/90-headless-display-off.rules": frozenset(
        {
            "04dfd9450bf4220a5ecdb123fa68411a28fc26a3823ecdc293c35820b63da68b",
            "5287f4ef5dba985005729252db3b637c66348579d2a69eefbc1745015ba467f1",
            "e278fda409f4591f244211f57dc3817d07144fcb247c0cd8fa07977353a62ee8",
            "c12f36b4f090b2db4c3ecd70eb5cc7ecee0dc4064f3fc6de37550083d6435dce",
        }
    ),
    "/etc/systemd/system/getty@tty1.service.d/10-keep-dark.conf": frozenset(
        {"98fdd2ca1d50f5817baed2f6003db85daf79ab53d4e0e6b857ca039761c750be"}
    ),
    "/etc/systemd/system/cloud-init-main.service.d/10-headless-eisdir.conf": frozenset(
        {"ed27f14ebdabc75362cd8a1e8afdc42d15e68f8ba894053973c40f7a134254b2"}
    ),
    "/etc/systemd/system/cloud-init-hotplugd.service.d/10-headless-eisdir.conf": frozenset(
        {"b1f65afb0d6e15b019eec30e5ae1202095be1e7c2e21039c8b1e2b2d49bc9345"}
    ),
}

DEVICE_CONFFILES: tuple[str, ...] = (
    "/etc/headless-phone/device",
    "/etc/headless-phone/device.conf",
    "/etc/headless-phone/bootctrl.conf",
    "/etc/headless-phone/vendor.conf",
)

SHARED_LEGACY_SYSTEM_ETC_SUPERSEDED: tuple[str, ...] = (
    "/etc/systemd/system/apt-repo-sync.service",
    "/etc/systemd/system/brownout-guard.service",
    "/etc/systemd/system/bt-init.service",
    "/etc/systemd/system/charge-limit.service",
    "/etc/systemd/system/display-off@.service",
    "/etc/systemd/system/firstboot-setup.service",
    "/etc/systemd/system/mark-boot-ok.service",
    "/etc/systemd/system/mount-vendor.service",
    "/etc/systemd/system/sony-qmi-compat.service",
    "/etc/systemd/system/usb-role.service",
    "/etc/systemd/system/cloud-init-hotplugd.service.d/10-headless-eisdir.conf",
    "/etc/systemd/system/cloud-init-main.service.d/10-headless-eisdir.conf",
    "/etc/systemd/system/getty@tty1.service.d/10-keep-dark.conf",
    "/etc/systemd/system/rmtfs.service.d/10-headless-order.conf",
    "/etc/systemd/system/ssh.service.d/10-wait-cloud-init.conf",
    "/etc/systemd/system/sshd.service.d/10-headless-firstboot.conf",
    "/etc/systemd/system/systemd-journald.service.d/10-headless-config.conf",
    "/etc/systemd/system/systemd-networkd-wait-online.service.d/10-timeout.conf",
    "/etc/systemd/system.conf.d/10-watchdog.conf",
    "/etc/systemd/network/10-qcom-wifi-wlan0.link",
    "/etc/systemd/network/20-usb-wifi-predictable.link",
    "/etc/systemd/network/90-wired-dhcp.network",
    "/etc/udev/rules.d/90-headless-display-off.rules",
    "/etc/udev/rules.d/90-headless-hw-access.rules",
    "/etc/udev/rules.d/90-headless-usb-role.rules",
    "/etc/sysctl.d/90-headless-phone.conf",
    "/etc/tmpfiles.d/90-headless-journald.conf",
    "/etc/tmpfiles.d/90-headless-logind.conf",
    "/etc/tmpfiles.d/90-headless-run.conf",
    "/etc/modules-load.d/headless-phone.conf",
    "/etc/headless-phone/journald/90-headless-phone.conf",
    "/etc/headless-phone/logind/90-headless-phone.conf",
)

LEGACY_RUN_DROPIN_LINKS: tuple[tuple[str, str], ...] = (
    ("/run/systemd/journald.conf.d/90-headless-phone.conf", "/etc/headless-phone/journald/90-headless-phone.conf"),
    ("/run/systemd/logind.conf.d/90-headless-phone.conf", "/etc/headless-phone/logind/90-headless-phone.conf"),
)

LEGACY_DROPIN_WIRING_BY_TARGET: dict[str, tuple[str, ...]] = {
    "/etc/headless-phone/journald/90-headless-phone.conf": (
        "/etc/tmpfiles.d/90-headless-journald.conf",
        "/etc/systemd/system/systemd-journald.service.d/10-headless-config.conf",
    ),
    "/etc/headless-phone/logind/90-headless-phone.conf": (
        "/etc/tmpfiles.d/90-headless-logind.conf",
    ),
}

LEGACY_DEVICE_ETC_SUPERSEDED: tuple[str, ...] = (
    "/etc/modprobe.d/90-headless-vendor-fw.conf",
    "/etc/modprobe.d/10-zram-gs.conf",
    "/etc/modprobe.d/xun.conf",
    "/etc/systemd/system/xun-firmware.service",
)

MANAGED_BIN_NAMES: tuple[str, ...] = (
    "audio-ctl",
    "bt-ctl",
    "camera-ctl",
    "display-ctl",
    "flashlight",
    "gnss-ctl",
    "gpu-ctl",
    "gxp-ctl",
    "haptics-ctl",
    "hw-buttons",
    "hw-jpeg",
    "hw-status",
    "lm-ctl",
    "mfc-decode",
    "mfc-encode",
    "nfc-ctl",
    "sensors-ctl",
    "tof-range",
    "tpu-ctl",
    "uwb-ctl",
    "wireless-power",
)

SHARED_DAEMON_NAMES: tuple[str, ...] = (
    "boot-ctl",
    "brownout-guard",
    "charge-limit",
    "cloud-init-lite",
    "display-off",
    "firstboot-setup",
    "mark-boot-ok",
    "mount-vendor",
    "power-metrics",
    "sony-qmi-compat",
    "usb-role",
)

MANAGED_PY_LIBS: tuple[str, ...] = (
    "headless_bionic.py",
    "headless_bootctrl.py",
    "headless_bootimg.py",
    "headless_sysfs.py",
    "headless_v4l2.py",
)

RUNTIME_SUBSYSTEMS: tuple[str, ...] = (
    "tpu",
    "lm",
    "vpu",
    "gxp",
    "camera",
    "gpu",
    "sensors",
    "gnss",
)

ALLOWED_BOOT_PARTITIONS: frozenset[str] = frozenset(
    {"boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"}
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_KVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_DEB_VER_RE = re.compile(r"^[0-9][A-Za-z0-9.+~:-]*$")


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_path(root: pathlib.Path, abs_posix: str) -> pathlib.Path:
    return root / abs_posix.lstrip("/")


def fsync_dir(path: pathlib.Path) -> None:
    if os.name != "posix":
        return
    try:
        dfd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def write_bytes_atomic(dst: pathlib.Path, data: bytes, mode: int = 0o644) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.chmod(tmp, mode)
            os.fsync(fh.fileno())
        os.replace(tmp, dst)
        fsync_dir(dst.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_json_atomic(path: pathlib.Path, data: dict[str, Any], mode: int = 0o644) -> None:
    raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_bytes_atomic(path, raw, mode=mode)


def copy_file_atomic(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
    try:
        shutil.copy2(src, tmp)
        with tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dst)
        fsync_dir(dst.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def prune_empty_parents(path: pathlib.Path, stop_at: pathlib.Path) -> None:
    cur = path.parent
    while cur != stop_at and cur != cur.parent:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def load_legacy_hashes(
    root: pathlib.Path,
    known_stock: dict[str, frozenset[str]],
    *,
    pre_manifest_name: str,
    state_file_name: str,
) -> dict[str, set[str]]:
    """Collect known stock SHA-256 hashes from manifest, repo-sync state, and stock defaults."""
    hashes: dict[str, set[str]] = {k: set(v) for k, v in known_stock.items()}
    state_dir = resolve_path(root, "/var/lib/headless-phone")

    for fname in ("installed-system-manifest.json", pre_manifest_name):
        mpath = state_dir / fname
        if not mpath.is_file():
            continue
        try:
            doc = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(doc, dict):
            continue
        for entry in doc.get("files") or []:
            if not isinstance(entry, dict):
                continue
            p = entry.get("path")
            s = entry.get("sha256")
            if isinstance(p, str) and isinstance(s, str) and len(s) == 64:
                hashes.setdefault(p, set()).add(s.lower())

    state_file = state_dir / state_file_name
    if state_file.is_file():
        try:
            for line in state_file.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.strip().split()
                if len(parts) == 2 and len(parts[0]) == 64:
                    hashes.setdefault(parts[1], set()).add(parts[0].lower())
        except OSError:
            pass

    return hashes


def has_legacy_manifest(root: pathlib.Path, *, pre_manifest_name: str, state_file_name: str) -> bool:
    state_dir = resolve_path(root, "/var/lib/headless-phone")
    return (
        (state_dir / "installed-system-manifest.json").is_file()
        or (state_dir / pre_manifest_name).is_file()
        or (state_dir / state_file_name).is_file()
    )


def is_stock_unmodified(abs_posix: str, path: pathlib.Path, known_hashes: dict[str, set[str]]) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    allowed = known_hashes.get(abs_posix)
    if not allowed:
        return False
    try:
        return sha256_file(path) in allowed
    except OSError:
        return False


def ensure_compat_symlink(root: pathlib.Path, link_abs: str, target_abs: str, *, log_prefix: str) -> None:
    link_path = resolve_path(root, link_abs)
    target_path = resolve_path(root, target_abs)
    if not target_path.exists():
        return
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if link_path.is_symlink():
        if os.readlink(link_path) == target_abs:
            return
        link_path.unlink()
    elif link_path.exists():
        print(
            f"{log_prefix} NOTE: preserving existing {link_abs} (not replacing with compat symlink)",
            file=sys.stderr,
        )
        return
    os.symlink(target_abs, link_path)


def file_sha256_or_empty(path: pathlib.Path) -> tuple[str | None, str]:
    """Return (sha256_hex_or_empty, '') on success/missing, or (None, error) on read failure."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return ("", "")
    except OSError as exc:
        return (None, str(exc))
    if not path.is_file() or path.is_symlink():
        return (None, f"{path} is not a regular file (mode={oct(st.st_mode)})")
    try:
        return (sha256_file(path), "")
    except OSError as exc:
        return (None, str(exc))


def _has_unresolved_legacy_ota_recovery(root: pathlib.Path) -> bool:
    for jname in ("pending-rollback.json", "pending-slot-switch.json", "pending-update.json"):
        jp = resolve_path(root, f"/var/lib/headless-phone/{jname}")
        if not jp.exists() and not jp.is_symlink():
            continue
        if jname != "pending-update.json":
            return True
        try:
            jobj = json.loads(jp.read_text(encoding="utf-8"))
            if not isinstance(jobj, dict) or "slot_policy" in jobj or jobj.get("policy") != "inactive-ab":
                return True
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return True
    return False


def run_postinst_system(
    root: pathlib.Path,
    *,
    log_prefix: str,
    known_stock: dict[str, frozenset[str]],
    pre_manifest_name: str,
    state_file_name: str,
    legacy_system_etc: tuple[str, ...],
    retired_sync_services: tuple[str, ...],
    managed_daemons: tuple[str, ...],
    retired_sbins: tuple[str, ...],
    daemon_target_dir: str,
    after_retire_hook: Callable[[pathlib.Path, bool], None] | None = None,
) -> bool:
    """Shared system-package postinst migration & compat-symlink step.

    Note: `state_file_name` (`apt-managed.sha256` / `pacman-managed.sha256`) is
    intentionally retained until `run_postinst_device` finishes so devices that
    only had that state file still execute legacy device retirement cleanly.
    Returns True if a legacy migration was active.
    """
    known = load_legacy_hashes(
        root, known_stock, pre_manifest_name=pre_manifest_name, state_file_name=state_file_name
    )
    migrating = has_legacy_manifest(root, pre_manifest_name=pre_manifest_name, state_file_name=state_file_name)

    if migrating:
        preserved_dropin_wiring: set[str] = set()
        for target_posix, wiring_paths in LEGACY_DROPIN_WIRING_BY_TARGET.items():
            tpath = resolve_path(root, target_posix)
            if (tpath.exists() or tpath.is_symlink()) and not is_stock_unmodified(target_posix, tpath, known):
                preserved_dropin_wiring.update(wiring_paths)

        for abs_posix in legacy_system_etc:
            fpath = resolve_path(root, abs_posix)
            if not fpath.exists() and not fpath.is_symlink():
                continue
            if abs_posix in preserved_dropin_wiring:
                print(
                    f"{log_prefix} NOTE: preserving {abs_posix} because its locally modified target is preserved",
                    file=sys.stderr,
                )
                continue
            if is_stock_unmodified(abs_posix, fpath, known):
                fpath.unlink()
                prune_empty_parents(fpath, resolve_path(root, "/etc"))
                print(f"{log_prefix} retired unmodified legacy file {abs_posix}")
            else:
                print(f"{log_prefix} NOTE: preserving locally modified {abs_posix}", file=sys.stderr)

        for svc in retired_sync_services:
            for wants_dir in ("multi-user.target.wants", "sysinit.target.wants"):
                wlink = resolve_path(root, f"/etc/systemd/system/{wants_dir}/{svc}")
                if wlink.is_symlink() or wlink.is_file():
                    wlink.unlink()

        has_legacy_ota_recovery = _has_unresolved_legacy_ota_recovery(root)
        legacy_local_files = (
            [f"/usr/local/bin/{n}" for n in MANAGED_BIN_NAMES]
            + [f"/usr/local/sbin/{n}" for n in (*managed_daemons, *retired_sbins)]
            + [f"/usr/local/lib/{n}" for n in MANAGED_PY_LIBS]
        )
        for abs_posix in legacy_local_files:
            if has_legacy_ota_recovery and abs_posix == "/usr/local/sbin/os-upgrade":
                print(
                    f"{log_prefix} NOTE: preserving {abs_posix} because an unresolved legacy OTA recovery journal exists",
                    file=sys.stderr,
                )
                continue
            fpath = resolve_path(root, abs_posix)
            if is_stock_unmodified(abs_posix, fpath, known):
                fpath.unlink()
                print(f"{log_prefix} retired unmodified legacy file {abs_posix}")

    for run_posix, target_posix in LEGACY_RUN_DROPIN_LINKS:
        rlink = resolve_path(root, run_posix)
        target_path = resolve_path(root, target_posix)
        if (
            rlink.is_symlink()
            and os.readlink(rlink) == target_posix
            and not target_path.exists()
            and not target_path.is_symlink()
        ):
            rlink.unlink()
            prune_empty_parents(rlink, resolve_path(root, "/run/systemd"))
            print(f"{log_prefix} removed dangling legacy runtime drop-in symlink {run_posix}")

    for name in MANAGED_BIN_NAMES:
        ensure_compat_symlink(root, f"/usr/local/bin/{name}", f"/usr/bin/{name}", log_prefix=log_prefix)
    for name in managed_daemons:
        ensure_compat_symlink(
            root, f"/usr/local/sbin/{name}", f"{daemon_target_dir}/{name}", log_prefix=log_prefix
        )
    for name in MANAGED_PY_LIBS:
        ensure_compat_symlink(
            root, f"/usr/local/lib/{name}", f"/usr/lib/headless-phone/{name}", log_prefix=log_prefix
        )

    if after_retire_hook is not None:
        after_retire_hook(root, migrating)

    return migrating


def run_postinst_device(
    root: pathlib.Path,
    *,
    log_prefix: str,
    known_stock: dict[str, frozenset[str]],
    pre_manifest_name: str,
    migrated_manifest_name: str,
    state_file_name: str,
    before_archive_hook: Callable[[pathlib.Path, bool], None] | None = None,
    after_archive_hook: Callable[[pathlib.Path, bool], None] | None = None,
) -> bool:
    """Shared device-package postinst migration & compat-symlink step."""
    known = load_legacy_hashes(
        root, known_stock, pre_manifest_name=pre_manifest_name, state_file_name=state_file_name
    )
    migrating = has_legacy_manifest(root, pre_manifest_name=pre_manifest_name, state_file_name=state_file_name)

    if migrating:
        for abs_posix in LEGACY_DEVICE_ETC_SUPERSEDED:
            fpath = resolve_path(root, abs_posix)
            if not fpath.exists() and not fpath.is_symlink():
                continue
            if is_stock_unmodified(abs_posix, fpath, known):
                fpath.unlink()
                prune_empty_parents(fpath, resolve_path(root, "/etc"))
                print(f"{log_prefix} retired unmodified legacy device config {abs_posix}")
            else:
                print(f"{log_prefix} NOTE: preserving locally modified {abs_posix}", file=sys.stderr)

        for subsys in RUNTIME_SUBSYSTEMS:
            legacy_dir = resolve_path(root, f"/usr/local/lib/headless-{subsys}")
            if not legacy_dir.is_dir() or legacy_dir.is_symlink():
                continue
            files_under = [p for p in legacy_dir.rglob("*") if p.is_file() or p.is_symlink()]
            if all(
                is_stock_unmodified("/" + fp.relative_to(root).as_posix(), fp, known)
                for fp in files_under
            ):
                shutil.rmtree(legacy_dir)
                print(f"{log_prefix} retired legacy runtime directory /usr/local/lib/headless-{subsys}")

        if before_archive_hook is not None:
            before_archive_hook(root, migrating)

    # Create runtime compat symlinks before archiving manifests so interruptions stay replayable.
    for subsys in RUNTIME_SUBSYSTEMS:
        fhs_dir = f"/usr/lib/headless-phone/{subsys}"
        if resolve_path(root, fhs_dir).is_dir():
            ensure_compat_symlink(root, f"/usr/local/lib/headless-{subsys}", fhs_dir, log_prefix=log_prefix)

    if migrating:
        state_dir = resolve_path(root, "/var/lib/headless-phone")
        for fname in ("installed-system-manifest.json", pre_manifest_name):
            src = state_dir / fname
            if src.is_file():
                os.replace(src, state_dir / migrated_manifest_name)
        state_file = state_dir / state_file_name
        if state_file.is_file():
            state_file.unlink()
        if after_archive_hook is not None:
            after_archive_hook(root, migrating)
        fsync_dir(state_dir)

    return migrating


# ---- Shared kernel-activation journal reconciliation & reboot-required engine ----

def current_boot_id(root: pathlib.Path = pathlib.Path("/")) -> str | None:
    try:
        return (root / "proc" / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def is_chroot_env() -> bool:
    sdv = shutil.which("systemd-detect-virt")
    if not sdv:
        return False
    res = subprocess.run([sdv, "--chroot"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return res.returncode == 0


def touch_reboot_required(root: pathlib.Path, pkg_name: str) -> None:
    var_run = resolve_path(root, "/var/run")
    if not var_run.is_dir():
        return
    write_bytes_atomic(var_run / "reboot-required", b"*** System restart required ***\n", mode=0o644)
    pkgs_p = var_run / "reboot-required.pkgs"
    existing: list[str] = []
    if pkgs_p.is_file() and not pkgs_p.is_symlink():
        try:
            existing = [ln for ln in pkgs_p.read_text(encoding="utf-8").splitlines() if ln]
        except (OSError, UnicodeDecodeError):
            existing = []
    if pkg_name and pkg_name not in existing:
        existing.append(pkg_name)
    write_bytes_atomic(pkgs_p, ("\n".join(existing) + "\n").encode("utf-8"), mode=0o644)


def _boot_ctl_known_parts(root: pathlib.Path, device: str) -> set[str] | None:
    """Read `_KNOWN_DEVICE_BOOT_PROFILES` from installed boot-ctl without duplicating a codename table."""
    for rel in ("/usr/bin/boot-ctl", "/usr/sbin/boot-ctl"):
        cand = resolve_path(root, rel)
        if not cand.is_file() or cand.is_symlink():
            continue
        try:
            src = cand.read_text(encoding="utf-8")
            tree = ast.parse(src)
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in tree.body:
            target_name = None
            value_node = None
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                target_name, value_node = node.target.id, node.value
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                target_name, value_node = node.targets[0].id, node.value
            if target_name == "_KNOWN_DEVICE_BOOT_PROFILES" and value_node is not None:
                try:
                    profiles = ast.literal_eval(value_node)
                except (ValueError, SyntaxError):
                    return None
                prof = profiles.get(device) if isinstance(profiles, dict) else None
                if isinstance(prof, tuple) and len(prof) >= 2 and isinstance(prof[1], (tuple, list)):
                    parts = {p for p in prof[1] if isinstance(p, str) and p in ALLOWED_BOOT_PARTITIONS}
                    return parts or None
    return None


def required_boot_partitions(root: pathlib.Path, device: str, explicit_csv: str = "") -> set[str] | None:
    if explicit_csv:
        parts = {p.strip() for p in explicit_csv.split(",") if p.strip() in ALLOWED_BOOT_PARTITIONS}
        return parts or None

    conf: dict[str, str] = {}
    conf_p = resolve_path(root, "/etc/headless-phone/device.conf")
    if conf_p.is_file() and not conf_p.is_symlink():
        try:
            for raw_ln in conf_p.read_text(encoding="utf-8").splitlines():
                ln = raw_ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = (s.strip() for s in ln.split("=", 1))
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                conf[k] = v
        except (OSError, UnicodeDecodeError):
            conf = {}

    if any(k in conf for k in ("HAS_INIT_BOOT", "HAS_VENDOR_BOOT", "HAS_VENDOR_KERNEL_BOOT", "HAS_DTBO")):
        req = {"boot"}
        hdr_raw = conf.get("BOOT_HEADER_VERSION", "").strip()
        hdr_num = int(hdr_raw) if hdr_raw.isdigit() else 4
        if conf.get("HAS_INIT_BOOT", "0").strip() == "1":
            req.add("init_boot")
        vb_raw = conf.get("HAS_VENDOR_BOOT")
        if (vb_raw.strip() == "1") if vb_raw is not None else (hdr_num >= 3):
            req.add("vendor_boot")
        if conf.get("HAS_VENDOR_KERNEL_BOOT", "0").strip() == "1":
            req.add("vendor_kernel_boot")
        dtbo_raw = conf.get("HAS_DTBO")
        if (dtbo_raw.strip() == "1") if dtbo_raw is not None else True:
            req.add("dtbo")
        return req

    return _boot_ctl_known_parts(root, device)


def load_expected_boot_hashes(
    root: pathlib.Path, boot_dir: str, required_parts: set[str] | None
) -> dict[str, str] | None:
    if not required_parts:
        return None
    bd = resolve_path(root, boot_dir)
    mp = bd / "boot-manifest.json"
    sp = bd / "SHA256SUMS.txt"
    if mp.is_symlink() or not mp.is_file() or sp.is_symlink() or not sp.is_file():
        return None
    try:
        mobj = json.loads(mp.read_text(encoding="utf-8"))
        sums_lines = sp.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(mobj, dict):
        return None
    sums: dict[str, str] = {}
    for ln in sums_lines:
        parts = ln.strip().split()
        if len(parts) == 2 and _SHA256_RE.fullmatch(parts[0]):
            sums[parts[1].lstrip("*")] = parts[0].lower()
    out: dict[str, str] = {}
    for ent in mobj.get("images") or []:
        if not isinstance(ent, dict):
            return None
        part = ent.get("partition")
        fname = ent.get("file")
        if (
            not isinstance(part, str)
            or part not in ALLOWED_BOOT_PARTITIONS
            or part in out
            or not isinstance(fname, str)
            or fname not in sums
        ):
            return None
        out[part] = sums[fname]
    return out if set(out.keys()) == required_parts else None


def compare_boot_journal_identity(
    root: pathlib.Path,
    jobj: dict[str, Any],
    kver_key: str,
    bdir_key: str,
    hashes_key: str,
    want_kver: str,
    want_bdir: str,
    exp_hashes: dict[str, str] | None,
    required_parts: set[str] | None,
) -> str:
    """Return 'match', 'mismatch', or 'indeterminate' for a boot-ctl journal entry."""
    if not required_parts:
        return "indeterminate"
    kver_present = kver_key in jobj
    bdir_present = bdir_key in jobj
    hashes_present = hashes_key in jobj

    r_kver = jobj.get(kver_key) if kver_present else None
    if kver_present and (not isinstance(r_kver, str) or not _KVER_RE.fullmatch(r_kver)):
        return "indeterminate"

    r_bdir = jobj.get(bdir_key) if bdir_present else None
    if bdir_present:
        if (
            not isinstance(r_bdir, str)
            or not r_bdir.startswith("/")
            or r_bdir.startswith("//")
            or r_bdir == "/"
            or r_bdir != r_bdir.strip()
            or any(not ch.isprintable() for ch in r_bdir)
            or os.path.normpath(r_bdir) != r_bdir
        ):
            return "indeterminate"

    norm: dict[str, str] | None = None
    if hashes_present:
        rec_hashes = jobj[hashes_key]
        if not isinstance(rec_hashes, dict) or not rec_hashes:
            return "indeterminate"
        norm = {}
        for k, v in rec_hashes.items():
            if (
                not isinstance(k, str)
                or k not in ALLOWED_BOOT_PARTITIONS
                or not isinstance(v, str)
                or not _SHA256_RE.fullmatch(v)
            ):
                return "indeterminate"
            norm[k] = v.lower()

    if norm is not None and (set(norm.keys()) != required_parts or exp_hashes is None):
        return "indeterminate"
    if kver_present and r_kver != want_kver:
        return "mismatch"
    if norm is not None and exp_hashes is not None and norm != exp_hashes:
        return "mismatch"

    bdir_same: bool | None = None
    if bdir_present:
        assert isinstance(r_bdir, str)
        if r_bdir == want_bdir:
            bdir_same = True
        else:
            try:
                res_r = resolve_path(root, r_bdir).resolve(strict=True)
                res_w = resolve_path(root, want_bdir).resolve(strict=True)
                bdir_same = (res_r == res_w) if (res_r.is_dir() and res_w.is_dir()) else None
            except (OSError, RuntimeError):
                bdir_same = None

    if not kver_present or bdir_same is not True or norm is None or exp_hashes is None:
        return "indeterminate"
    return "match"


def load_changed_journal(
    path: pathlib.Path, pre_sha: str, *, log_prefix: str, preserve_label: str = ""
) -> tuple[dict[str, Any] | None, str | None]:
    """Return `(journal_dict_or_None, error_message_or_None)` if `path` changed from `pre_sha`."""
    cur_sha, sha_err = file_sha256_or_empty(path)
    suffix = f"; preserving {preserve_label}" if preserve_label else ""
    if cur_sha is None:
        return None, f"{log_prefix} ERROR: could not inspect {path} ({sha_err}){suffix}"
    if not cur_sha or cur_sha == pre_sha:
        return None, None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{log_prefix} ERROR: unreadable {path} ({exc}){suffix}"
    if not isinstance(parsed, dict):
        return None, f"{log_prefix} ERROR: invalid JSON object in {path}{suffix}"
    return parsed, None


def journal_needs_reboot(root: pathlib.Path, jobj: dict[str, Any]) -> bool:
    cur_bid = current_boot_id(root)
    j_bid = str(jobj.get("boot_id") or "").strip() or None
    if cur_bid and j_bid:
        return cur_bid == j_bid
    return True


def inspect_kernel_activation_journals(
    root: pathlib.Path,
    *,
    target_kver: str,
    target_boot_dir: str,
    pre_last_sha: str,
    pre_pend_sha: str,
    required_parts: set[str] | None,
    log_prefix: str,
    context_pkg: str,
    marker_label: str,
) -> tuple[str, str]:
    """Inspect changed boot-ctl journals and return `(state, message)`.

    States:
      - `flash`: proceed to invoke `boot-ctl flash`
      - `rolled-back`: subsequent rollback/fallback targeted this kernel; retire marker
      - `already-activated`: target kernel was already activated in an earlier boot
      - `already-activated-reboot`: target kernel was already activated in this boot session
      - `error`: unresolved journal or indeterminate attribution; fail closed
    """
    state_dir = resolve_path(root, "/var/lib/headless-phone")
    last_p = state_dir / "last-update.json"
    pend_p = state_dir / "pending-update.json"

    last_obj, err = load_changed_journal(last_p, pre_last_sha, log_prefix=log_prefix, preserve_label=marker_label)
    if err:
        return "error", err
    pend_obj, err = load_changed_journal(pend_p, pre_pend_sha, log_prefix=log_prefix, preserve_label=marker_label)
    if err:
        return "error", err

    # Priority 1: Unresolved rollback or interrupted write/switch in either journal.
    if pend_obj is not None:
        ps = str(pend_obj.get("status") or "")
        po = str(pend_obj.get("operation") or "")
        if po == "rollback":
            return (
                "error",
                f"{log_prefix} ERROR: unresolved boot-ctl rollback journal (status={ps!r}) in {pend_p}; "
                f"preserving {marker_label} and refusing automatic activation of {context_pkg}",
            )
        if ps == "writing":
            return (
                "error",
                f"{log_prefix} ERROR: interrupted boot-ctl A/B flash (status='writing') in {pend_p}; "
                f"preserving {marker_label}. Inspect 'sudo boot-ctl status' and retry explicitly with "
                f"'sudo boot-ctl flash --slot-policy inactive-ab --boot-dir <dir>' "
                f"(pass '--allow-overwrite-android' only after 'boot-ctl status' confirms the inactive slot "
                f"is the incomplete target rather than stock Android), reboot once switched, then retry.",
            )
        if ps == "switching":
            cur_bid = current_boot_id(root)
            p_bid = str(pend_obj.get("boot_id") or "").strip() or None
            if (not cur_bid) or (not p_bid) or (p_bid == cur_bid):
                return (
                    "error",
                    f"{log_prefix} ERROR: unconfirmed boot-ctl A/B slot switch from this boot session "
                    f"(status='switching') in {pend_p}; preserving {marker_label}. Reboot first to confirm "
                    f"on-disk slot state, then inspect 'sudo boot-ctl status' (and run 'sudo boot-ctl cleanup' "
                    f"or 'sudo boot-ctl rollback' if needed) before retrying.",
                )
            return (
                "error",
                f"{log_prefix} ERROR: unresolved boot-ctl A/B slot switch from a previous boot "
                f"(status='switching') in {pend_p}; preserving {marker_label}. Inspect 'sudo boot-ctl status' "
                f"and reconcile with 'sudo boot-ctl cleanup' (or 'sudo boot-ctl rollback' if needed) before retrying.",
            )
    if last_obj is not None:
        ls = str(last_obj.get("status") or "")
        if ls in ("writing", "writing-rollback"):
            return (
                "error",
                f"{log_prefix} ERROR: unresolved boot-ctl journal (status={ls!r}) in {last_p}; "
                f"preserving {marker_label} and refusing automatic activation of {context_pkg}",
            )

    exp_hashes = load_expected_boot_hashes(root, target_boot_dir, required_parts)

    # Priority 2: Completed rollback or confirmed bootloader fallback.
    if last_obj is not None and str(last_obj.get("status") or "") == "rolled-back":
        l_pol = str(last_obj.get("policy") or "")
        if l_pol == "inactive-ab":
            rb_cmp = compare_boot_journal_identity(
                root, last_obj, "to_kver", "boot_dir", "target_hashes",
                target_kver, target_boot_dir, exp_hashes, required_parts,
            )
            if rb_cmp == "match":
                return (
                    "rolled-back",
                    f"{log_prefix} NOTE: subsequent boot-ctl rollback/fallback for {target_kver} detected in "
                    f"{last_p}; retiring {marker_label} without re-flashing {context_pkg}",
                )
            if rb_cmp == "indeterminate":
                return (
                    "error",
                    f"{log_prefix} ERROR: indeterminate inactive-ab rolled-back journal attribution in {last_p}; "
                    f"preserving {marker_label} and refusing automatic activation of {context_pkg}",
                )
        elif l_pol == "same-slot":
            rb_src: dict[str, Any] = last_obj
            rb_kkey, rb_bkey, rb_hkey = "rolled_back_kver", "rolled_back_boot_dir", "rolled_back_target_hashes"
            if not (
                isinstance(last_obj.get(rb_kkey), str)
                and last_obj.get(rb_kkey)
                and isinstance(last_obj.get(rb_bkey), str)
                and last_obj.get(rb_bkey)
            ):
                bid = last_obj.get("backup_id")
                if isinstance(bid, str) and re.fullmatch(r"[A-Za-z0-9._+-]+", bid):
                    bm_p = state_dir / "backups" / bid / "backup-meta.json"
                    if bm_p.is_file() and not bm_p.is_symlink():
                        try:
                            bm = json.loads(bm_p.read_text(encoding="utf-8"))
                            if isinstance(bm, dict):
                                rb_src = bm
                                rb_kkey, rb_bkey, rb_hkey = "to_kver", "boot_dir", "target_hashes"
                        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                            pass
            rb_cmp = compare_boot_journal_identity(
                root, rb_src, rb_kkey, rb_bkey, rb_hkey,
                target_kver, target_boot_dir, exp_hashes, required_parts,
            )
            if rb_cmp == "match":
                return (
                    "rolled-back",
                    f"{log_prefix} NOTE: subsequent same-slot boot-ctl rollback for {target_kver} detected in "
                    f"{last_p}; retiring {marker_label} without re-flashing {context_pkg}",
                )
            return (
                "error",
                f"{log_prefix} ERROR: subsequent same-slot rolled-back journal in {last_p} could not be "
                f"unambiguously attributed to {target_kver} ({target_boot_dir}) (attribution={rb_cmp}); "
                f"preserving {marker_label} and refusing automatic activation of {context_pkg}",
            )
        else:
            return (
                "error",
                f"{log_prefix} ERROR: unrecognized rolled-back journal policy {l_pol!r} in {last_p}; "
                f"preserving {marker_label} and refusing automatic activation of {context_pkg}",
            )

    # Priority 3: Target kernel was already activated with exact kver + boot_dir + payload hashes.
    for jname, jobj, ok_statuses in (
        ("last-update.json", last_obj, ("flashed", "switched")),
        ("pending-update.json", pend_obj, ("switched",)),
    ):
        if jobj is None or str(jobj.get("status") or "") not in ok_statuses:
            continue
        act_cmp = compare_boot_journal_identity(
            root, jobj, "to_kver", "boot_dir", "target_hashes",
            target_kver, target_boot_dir, exp_hashes, required_parts,
        )
        if act_cmp == "match":
            st = "already-activated-reboot" if journal_needs_reboot(root, jobj) else "already-activated"
            return (
                st,
                f"{log_prefix} NOTE: {context_pkg} ({target_kver}) was already activated in {jname} "
                f"(status={jobj.get('status')}); retiring {marker_label}",
            )
        if act_cmp == "indeterminate":
            return (
                "error",
                f"{log_prefix} ERROR: indeterminate activation journal identity in {jname} for "
                f"{target_kver} ({target_boot_dir}); preserving {marker_label} and refusing "
                f"automatic activation of {context_pkg}",
            )

    return "flash", ""


def is_kernel_already_activated(
    root: pathlib.Path, *, boot_dir: str, kver: str, required_parts: set[str] | None
) -> bool:
    """Return True if `last-update.json` or `pending-update.json` records exact activation of `kver`."""
    exp_hashes = load_expected_boot_hashes(root, boot_dir, required_parts)
    if not exp_hashes:
        return False
    state_dir = resolve_path(root, "/var/lib/headless-phone")
    for fname, statuses in (("last-update.json", ("flashed", "switched")), ("pending-update.json", ("switched",))):
        p = state_dir / fname
        if not p.is_file() or p.is_symlink():
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(doc, dict) and str(doc.get("status") or "") in statuses:
            if (
                compare_boot_journal_identity(
                    root, doc, "to_kver", "boot_dir", "target_hashes",
                    kver, boot_dir, exp_hashes, required_parts,
                )
                == "match"
            ):
                return True
    return False


def clear_dpkg_kernel_marker(
    root: pathlib.Path, meta_pkg: str, version: str, *, log_prefix: str
) -> int:
    state_dir = resolve_path(root, "/var/lib/headless-phone")
    p = state_dir / "dpkg-kernel-activation-pending.json"
    if not p.exists() and not p.is_symlink():
        return 0
    if p.is_symlink() or not p.is_file():
        print(f"{log_prefix} WARN: refusing to unlink non-regular activation marker {p}", file=sys.stderr)
        return 1
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"{log_prefix} WARN: could not read {p} while clearing marker: {exc}", file=sys.stderr)
        return 1
    if isinstance(doc, dict) and doc.get("meta_pkg") == meta_pkg and doc.get("version") == version:
        try:
            p.unlink(missing_ok=True)
            fsync_dir(state_dir)
        except OSError as exc:
            print(f"{log_prefix} WARN: failed to remove {p}: {exc}", file=sys.stderr)
            return 1
    return 0


def _cmd_check_dpkg_kernel(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    log_prefix = f"[{args.meta_pkg}]"
    req_parts = required_boot_partitions(root, args.device, args.required_parts)
    if not req_parts:
        print(f"{log_prefix} ERROR: empty trusted required_boot_partitions for {args.device!r}", file=sys.stderr)
        return 1
    marker = resolve_path(root, "/var/lib/headless-phone/dpkg-kernel-activation-pending.json")
    if marker.is_symlink() or not marker.is_file():
        print(f"{log_prefix} ERROR: non-regular activation marker at {marker}", file=sys.stderr)
        return 1
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"{log_prefix} ERROR: unreadable {marker}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(data, dict):
        print(f"{log_prefix} ERROR: invalid {marker} payload", file=sys.stderr)
        return 1
    if data.get("device") != args.device or data.get("meta_pkg") != args.meta_pkg:
        print(
            f"{log_prefix} ERROR: {marker} targets device={data.get('device')!r} "
            f"meta_pkg={data.get('meta_pkg')!r}, expected device={args.device!r} meta_pkg={args.meta_pkg!r}",
            file=sys.stderr,
        )
        return 1
    m_ver, m_kver, m_bdir = data.get("version"), data.get("kver"), data.get("boot_dir")
    if (
        not isinstance(m_ver, str)
        or not _DEB_VER_RE.fullmatch(m_ver)
        or not isinstance(m_kver, str)
        or not _KVER_RE.fullmatch(m_kver)
        or not isinstance(m_bdir, str)
        or m_bdir != f"/usr/lib/headless-phone/boot/{m_kver}"
    ):
        print(
            f"{log_prefix} ERROR: malformed activation marker fields in {marker} "
            f"(version={m_ver!r}, kver={m_kver!r}, boot_dir={m_bdir!r})",
            file=sys.stderr,
        )
        return 1
    pre_last = data.get("pre_last_update_sha256")
    pre_pend = data.get("pre_pending_update_sha256")
    for field_name, val in (("pre_last_update_sha256", pre_last), ("pre_pending_update_sha256", pre_pend)):
        if not isinstance(val, str) or (val != "" and not re.fullmatch(r"[0-9a-f]{64}", val)):
            print(f"{log_prefix} ERROR: invalid {field_name} in {marker}", file=sys.stderr)
            return 1
    if m_ver != args.version or m_kver != args.kver or m_bdir != args.boot_dir:
        print("flash")
        return 0

    state, msg = inspect_kernel_activation_journals(
        root,
        target_kver=args.kver,
        target_boot_dir=args.boot_dir,
        pre_last_sha=pre_last,
        pre_pend_sha=pre_pend,
        required_parts=req_parts,
        log_prefix=log_prefix,
        context_pkg=args.meta_pkg,
        marker_label=str(marker),
    )
    if state == "error":
        print(msg, file=sys.stderr)
        return 1
    print(state)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shared headless-phone migration & kernel-activation helper")
    parser.add_argument("--root", type=pathlib.Path, default=pathlib.Path("/"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check-dpkg-kernel")
    p_chk.add_argument("--device", required=True)
    p_chk.add_argument("--meta-pkg", required=True)
    p_chk.add_argument("--version", required=True)
    p_chk.add_argument("--kver", required=True)
    p_chk.add_argument("--boot-dir", required=True)
    p_chk.add_argument("--required-parts", default="")

    p_clr = sub.add_parser("clear-dpkg-kernel-marker")
    p_clr.add_argument("--meta-pkg", required=True)
    p_clr.add_argument("--version", required=True)

    p_rr = sub.add_parser("touch-reboot-required")
    p_rr.add_argument("--pkg-name", required=True)

    p_act = sub.add_parser("check-kernel-activated")
    p_act.add_argument("--device", default="")
    p_act.add_argument("--boot-dir", required=True)
    p_act.add_argument("--kver", required=True)
    p_act.add_argument("--required-parts", default="")

    args = parser.parse_args(argv)
    if args.cmd == "check-dpkg-kernel":
        return _cmd_check_dpkg_kernel(args)
    if args.cmd == "clear-dpkg-kernel-marker":
        return clear_dpkg_kernel_marker(args.root.resolve(), args.meta_pkg, args.version, log_prefix=f"[{args.meta_pkg}]")
    if args.cmd == "touch-reboot-required":
        touch_reboot_required(args.root.resolve(), args.pkg_name)
        return 0
    if args.cmd == "check-kernel-activated":
        root = args.root.resolve()
        req_parts = required_boot_partitions(root, args.device, args.required_parts)
        return 0 if is_kernel_already_activated(root, boot_dir=args.boot_dir, kver=args.kver, required_parts=req_parts) else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
