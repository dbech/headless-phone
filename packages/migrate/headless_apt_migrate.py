#!/usr/bin/env python3
"""Migration & compatibility-symlink helper for headless-phone APT packages.

Handles safe, idempotent transitions from legacy `<= v0.6.0` unmanaged
`/usr/local/*` + `/etc/*` overlay installations (managed by `os-upgrade`) to
FHS `/usr/*` Debian packages (`headless-phone-system` + `headless-phone-device-*`):

  - Never deletes user-modified `/etc/` overrides (verifies SHA-256 against
    `/var/lib/headless-phone/installed-system-manifest.json`, `apt-managed.sha256`,
    and known pre-manifest stock digests).
  - Never clobbers user-created regular files in `/usr/local/{bin,sbin,lib}`.
  - Maintains `/usr/local/{bin,sbin,lib/headless-*}` compatibility symlinks
    pointing to `/usr/{bin,sbin,lib/headless-phone/*}` so existing scripts and
    example units continue working across the FHS transition.

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pathlib
import shutil
import sys
from typing import Any

LOG_PREFIX = "[headless-apt-migrate]"

# Known pre-manifest stock SHA-256 digests from <= v0.2.0 / pre-rename installs.
KNOWN_STOCK_SHA256: dict[str, frozenset[str]] = {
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

SYSTEM_CONFFILES: tuple[str, ...] = (
    "/etc/apt/sources.list.d/headless-phone.sources",
    "/etc/apt/preferences.d/90-headless-phone",
    "/etc/ssh/sshd_config.d/90-headless-phone.conf",
    "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg",
)

DEVICE_CONFFILES: tuple[str, ...] = (
    "/etc/headless-phone/device",
    "/etc/headless-phone/device.conf",
    "/etc/headless-phone/bootctrl.conf",
    "/etc/headless-phone/vendor.conf",
)

LEGACY_SYSTEM_ETC_SUPERSEDED: tuple[str, ...] = (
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
    "/etc/headless-phone/apt/headless-phone.asc",
    "/etc/headless-phone/apt/headless-phone.sources",
    "/etc/headless-phone/apt/90-headless-phone",
    "/etc/apt/keyrings/headless-phone.asc",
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

LEGACY_FRIGATE_UNITS: tuple[str, ...] = (
    "/etc/systemd/system/headless-frigate-tpu.service",
    "/etc/systemd/system/headless-frigate-camera.service",
)

LEGACY_FRIGATE_PRESERVED: frozenset[str] = frozenset(
    {
        "/usr/local/bin/headless-tpu.py",
        "/usr/local/bin/headless-camera.py",
        "/usr/local/bin/headless-mfc-encode.py",
        "/usr/local/sbin/headless-mount-vendor.py",
    }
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

MANAGED_SBIN_NAMES: tuple[str, ...] = (
    "boot-ctl",
    "brownout-guard",
    "charge-limit",
    "cloud-init-lite",
    "display-off",
    "firstboot-setup",
    "headless-migrate-apt",
    "mark-boot-ok",
    "mount-vendor",
    "power-metrics",
    "sony-qmi-compat",
    "usb-role",
)

RETIRED_SBIN_NAMES: tuple[str, ...] = (
    "os-upgrade",
    "apt-repo-sync",
)

MANAGED_PY_LIBS: tuple[str, ...] = (
    "headless_bionic.py",
    "headless_bootctrl.py",
    "headless_bootimg.py",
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


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve(root: pathlib.Path, abs_posix: str) -> pathlib.Path:
    return root / abs_posix.lstrip("/")


def _load_legacy_hashes(root: pathlib.Path) -> dict[str, set[str]]:
    """Collect known stock SHA-256 hashes from installed-system-manifest.json and apt-managed.sha256."""
    hashes: dict[str, set[str]] = {k: set(v) for k, v in KNOWN_STOCK_SHA256.items()}
    state_dir = _resolve(root, "/var/lib/headless-phone")

    for fname in ("installed-system-manifest.json", "installed-system-manifest.json.pre-apt"):
        mpath = state_dir / fname
        if not mpath.is_file():
            continue
        try:
            doc = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for entry in doc.get("files") or []:
            if not isinstance(entry, dict):
                continue
            p = entry.get("path")
            s = entry.get("sha256")
            if isinstance(p, str) and isinstance(s, str) and len(s) == 64:
                hashes.setdefault(p, set()).add(s.lower())

    apt_state = state_dir / "apt-managed.sha256"
    if apt_state.is_file():
        try:
            for line in apt_state.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.strip().split()
                if len(parts) == 2 and len(parts[0]) == 64:
                    hashes.setdefault(parts[1], set()).add(parts[0].lower())
        except OSError:
            pass

    return hashes


def _has_legacy_manifest(root: pathlib.Path) -> bool:
    state_dir = _resolve(root, "/var/lib/headless-phone")
    return (
        (state_dir / "installed-system-manifest.json").is_file()
        or (state_dir / "installed-system-manifest.json.pre-apt").is_file()
        or (state_dir / "apt-managed.sha256").is_file()
    )


def _prune_empty_parents(path: pathlib.Path, stop_at: pathlib.Path) -> None:
    cur = path.parent
    while cur != stop_at and cur != cur.parent:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _is_stock_unmodified(abs_posix: str, path: pathlib.Path, known_hashes: dict[str, set[str]]) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    allowed = known_hashes.get(abs_posix)
    if not allowed:
        return False
    try:
        return _sha256_file(path) in allowed
    except OSError:
        return False


def _ensure_compat_symlink(root: pathlib.Path, link_abs: str, target_abs: str) -> None:
    link_path = _resolve(root, link_abs)
    target_path = _resolve(root, target_abs)
    if not target_path.exists():
        return
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if link_path.is_symlink():
        if os.readlink(link_path) == target_abs:
            return
        link_path.unlink()
    elif link_path.exists():
        # Never clobber an existing user-created regular file or directory.
        print(f"{LOG_PREFIX} NOTE: preserving existing {link_abs} (not replacing with compat symlink)", file=sys.stderr)
        return
    os.symlink(target_abs, link_path)


def _fsync_dir(path: pathlib.Path) -> None:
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


def _write_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with tmp.open("wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _copy_file_atomic(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
    try:
        shutil.copy2(src, tmp)
        with tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dst)
        _fsync_dir(dst.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _write_bytes_atomic(dst: pathlib.Path, data: bytes, mode: int) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.chmod(tmp, mode)
            os.fsync(fh.fileno())
        os.replace(tmp, dst)
        _fsync_dir(dst.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _parse_stash_entry(entry: Any) -> tuple[str | None, str | None]:
    if isinstance(entry, str):
        return entry, None
    if isinstance(entry, dict):
        sname = entry.get("stash")
        staged = entry.get("staged_sha256")
        return (
            sname if isinstance(sname, str) else None,
            staged.lower() if isinstance(staged, str) else None,
        )
    return None, None


def _decode_incoming_b64(raw_b64: str) -> dict[str, bytes]:
    if not raw_b64:
        return {}
    obj = json.loads(base64.b64decode(raw_b64.encode("ascii")).decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("incoming conffiles payload must be a JSON object")
    out: dict[str, bytes] = {}
    for k, v in obj.items():
        if isinstance(k, str) and isinstance(v, str):
            out[k] = base64.b64decode(v.encode("ascii"))
    return out


def _stash_paths(root: pathlib.Path, scope: str) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    state_dir = _resolve(root, "/var/lib/headless-phone")
    manifest_path = state_dir / f"pre-apt-conffiles-{scope}.json"
    stash_dir = state_dir / "pre-apt-conffiles" / scope
    return state_dir, manifest_path, stash_dir


def _cleanup_preinst_stash(root: pathlib.Path, scope: str) -> None:
    state_dir, manifest_path, stash_dir = _stash_paths(root, scope)
    if manifest_path.is_file():
        try:
            saved = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            saved = {}
        if isinstance(saved, dict):
            for entry in saved.values():
                stash_name, _ = _parse_stash_entry(entry)
                if stash_name and "/" not in stash_name and stash_name not in ("", ".", ".."):
                    (stash_dir / stash_name).unlink(missing_ok=True)
        manifest_path.unlink(missing_ok=True)
        _fsync_dir(state_dir)
    if stash_dir.is_dir():
        try:
            stash_dir.rmdir()
        except OSError:
            pass
    parent_stash = state_dir / "pre-apt-conffiles"
    if parent_stash.is_dir():
        try:
            parent_stash.rmdir()
        except OSError:
            pass


def _bootctrl_backend_from_bytes(raw: bytes) -> str:
    backend = ""
    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.split("#", 1)[0].strip()
        if "=" in s:
            k, v = s.split("=", 1)
            if k.strip() == "BOOTCTRL_BACKEND":
                backend = v.strip().strip("\"'").lower()
    return backend


def phase_preinst(
    root: pathlib.Path,
    conffiles: tuple[str, ...],
    scope: str,
    incoming_contents: dict[str, bytes] | None = None,
) -> int:
    """Stash & atomically replace unmodified legacy conffiles with their incoming
    packaged bytes so dpkg silently adopts them with zero prompt while live device
    and system configs remain valid on disk even across sudden power loss."""
    if not _has_legacy_manifest(root):
        return 0
    known = _load_legacy_hashes(root)
    state_dir, manifest_path, stash_dir = _stash_paths(root, scope)
    orig_manifest = state_dir / "installed-system-manifest.json"
    pre_apt = state_dir / "installed-system-manifest.json.pre-apt"
    if orig_manifest.is_file() and not pre_apt.is_file():
        shutil.copy2(orig_manifest, pre_apt)

    saved: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved = dict(loaded)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            saved = {}

    incoming = incoming_contents or {}
    for abs_posix in conffiles:
        fpath = _resolve(root, abs_posix)
        if not _is_stock_unmodified(abs_posix, fpath, known):
            continue
        if abs_posix not in incoming:
            print(
                f"{LOG_PREFIX} NOTE: no incoming replacement bytes for {abs_posix}; preserving live file",
                file=sys.stderr,
            )
            continue
        new_bytes = incoming[abs_posix]
        cur_bytes = fpath.read_bytes()
        if cur_bytes == new_bytes:
            # Already byte-identical to the incoming packaged conffile; dpkg adopts silently.
            continue
        if (
            abs_posix == "/etc/headless-phone/bootctrl.conf"
            and _bootctrl_backend_from_bytes(cur_bytes) == "none"
            and _bootctrl_backend_from_bytes(new_bytes) == "devinfo"
        ):
            print(
                f"{LOG_PREFIX} NOTE: skipping legacy pre-adoption of {abs_posix} "
                "(preserving BOOTCTRL_BACKEND=none across devinfo upgrade)",
                file=sys.stderr,
            )
            continue
        orig_mode = fpath.stat().st_mode & 0o777
        stash_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(stash_dir, 0o700)
        stash_name = abs_posix.lstrip("/").replace("/", "__")
        stash_path = stash_dir / stash_name
        _copy_file_atomic(fpath, stash_path)
        saved[abs_posix] = {
            "stash": stash_name,
            "staged_sha256": hashlib.sha256(new_bytes).hexdigest(),
        }
        _write_json_atomic(manifest_path, saved)
        _write_bytes_atomic(fpath, new_bytes, orig_mode)
        print(f"{LOG_PREFIX} pre-adopted unmodified legacy conffile {abs_posix}")
    return 0


def phase_abort_preinst(root: pathlib.Path, conffiles: tuple[str, ...], scope: str) -> int:
    """Restore stashed pre-adopted conffiles if dpkg aborts before configuring."""
    state_dir, manifest_path, stash_dir = _stash_paths(root, scope)
    if not manifest_path.is_file():
        return 0
    try:
        saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        saved = {}
    allowed = set(conffiles)
    if isinstance(saved, dict):
        for orig_abs, entry in list(saved.items()):
            if orig_abs not in allowed:
                continue
            stash_name, staged_sha = _parse_stash_entry(entry)
            if not stash_name or "/" in stash_name or stash_name in ("", ".", ".."):
                continue
            stash_path = stash_dir / stash_name
            orig_path = _resolve(root, orig_abs)
            if stash_path.is_file() and not stash_path.is_symlink():
                should_restore = False
                if not orig_path.exists() and not orig_path.is_symlink():
                    should_restore = True
                elif (
                    staged_sha
                    and orig_path.is_file()
                    and not orig_path.is_symlink()
                    and _sha256_file(orig_path) == staged_sha
                ):
                    should_restore = True
                if should_restore:
                    _copy_file_atomic(stash_path, orig_path)
                    print(f"{LOG_PREFIX} restored pre-adopted conffile {orig_abs} after dpkg abort")
                stash_path.unlink(missing_ok=True)
                _fsync_dir(stash_dir)
    manifest_path.unlink(missing_ok=True)
    _fsync_dir(state_dir)
    if stash_dir.is_dir():
        try:
            stash_dir.rmdir()
        except OSError:
            pass
    parent_stash = state_dir / "pre-apt-conffiles"
    if parent_stash.is_dir():
        try:
            parent_stash.rmdir()
        except OSError:
            pass
    return 0


def phase_postinst_system(root: pathlib.Path) -> int:
    known = _load_legacy_hashes(root)
    migrating = _has_legacy_manifest(root)
    has_legacy_frigate = any(_resolve(root, u).exists() for u in LEGACY_FRIGATE_UNITS)

    if migrating:
        # Preserve legacy runtime wiring (tmpfiles.d / service drop-in) whenever its
        # /etc/headless-phone/{journald,logind}/ target is locally modified so operator
        # overrides continue taking effect after reboot.
        preserved_dropin_wiring: set[str] = set()
        for target_posix, wiring_paths in LEGACY_DROPIN_WIRING_BY_TARGET.items():
            tpath = _resolve(root, target_posix)
            if (tpath.exists() or tpath.is_symlink()) and not _is_stock_unmodified(target_posix, tpath, known):
                preserved_dropin_wiring.update(wiring_paths)

        # 1. Retire unmodified legacy /etc/ overrides so /usr/lib/* packaged units & rules take effect.
        for abs_posix in LEGACY_SYSTEM_ETC_SUPERSEDED:
            fpath = _resolve(root, abs_posix)
            if not fpath.exists() and not fpath.is_symlink():
                continue
            if abs_posix in preserved_dropin_wiring:
                print(
                    f"{LOG_PREFIX} NOTE: preserving {abs_posix} because its locally modified target is preserved",
                    file=sys.stderr,
                )
                continue
            if _is_stock_unmodified(abs_posix, fpath, known):
                fpath.unlink()
                _prune_empty_parents(fpath, _resolve(root, "/etc"))
                print(f"{LOG_PREFIX} retired unmodified legacy file {abs_posix}")
            else:
                print(f"{LOG_PREFIX} NOTE: preserving locally modified {abs_posix}", file=sys.stderr)

        # Remove legacy apt-repo-sync.service enablement symlink if present.
        for wants_dir in ("multi-user.target.wants", "sysinit.target.wants"):
            wlink = _resolve(root, f"/etc/systemd/system/{wants_dir}/apt-repo-sync.service")
            if wlink.is_symlink() or wlink.is_file():
                wlink.unlink()

        # Preserve legacy os-upgrade if any unresolved legacy OTA recovery journal exists.
        has_legacy_ota_recovery = False
        for jname in ("pending-rollback.json", "pending-slot-switch.json", "pending-update.json"):
            jp = _resolve(root, f"/var/lib/headless-phone/{jname}")
            if not jp.exists() and not jp.is_symlink():
                continue
            if jname != "pending-update.json":
                has_legacy_ota_recovery = True
                break
            try:
                jobj = json.loads(jp.read_text(encoding="utf-8"))
                if not isinstance(jobj, dict) or "slot_policy" in jobj or jobj.get("policy") != "inactive-ab":
                    has_legacy_ota_recovery = True
                    break
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                has_legacy_ota_recovery = True
                break

        # 2. Retire unmodified legacy unmanaged /usr/local/{bin,sbin,lib} files.
        legacy_local_files = (
            [f"/usr/local/bin/{n}" for n in MANAGED_BIN_NAMES]
            + [f"/usr/local/sbin/{n}" for n in (*MANAGED_SBIN_NAMES, *RETIRED_SBIN_NAMES)]
            + [f"/usr/local/lib/{n}" for n in MANAGED_PY_LIBS]
        )
        for abs_posix in legacy_local_files:
            if has_legacy_frigate and abs_posix in LEGACY_FRIGATE_PRESERVED:
                continue
            if has_legacy_ota_recovery and abs_posix == "/usr/local/sbin/os-upgrade":
                print(
                    f"{LOG_PREFIX} NOTE: preserving {abs_posix} because an unresolved legacy OTA recovery journal exists",
                    file=sys.stderr,
                )
                continue
            fpath = _resolve(root, abs_posix)
            if _is_stock_unmodified(abs_posix, fpath, known):
                fpath.unlink()
                print(f"{LOG_PREFIX} retired unmodified legacy file {abs_posix}")

        # Remove legacy /usr/local/bin/cloud-init symlink (now diverted at /usr/bin/cloud-init).
        ci_link = _resolve(root, "/usr/local/bin/cloud-init")
        if ci_link.is_symlink() and os.readlink(ci_link) in ("/usr/local/sbin/cloud-init-lite", "/usr/sbin/cloud-init-lite"):
            ci_link.unlink()

        # Clean up legacy apt-managed.sha256 state file.
        apt_state = _resolve(root, "/var/lib/headless-phone/apt-managed.sha256")
        if apt_state.is_file():
            apt_state.unlink()

    # Remove dangling runtime symlinks left behind after retiring legacy /etc/headless-phone/
    # journald/logind drop-ins so they never shadow packaged /usr/lib/systemd/*.conf.d/ files
    # before reboot; preserve operator-created files, custom link targets, and live /etc targets.
    for run_posix, target_posix in LEGACY_RUN_DROPIN_LINKS:
        rlink = _resolve(root, run_posix)
        target_path = _resolve(root, target_posix)
        if (
            rlink.is_symlink()
            and os.readlink(rlink) == target_posix
            and not target_path.exists()
            and not target_path.is_symlink()
        ):
            rlink.unlink()
            _prune_empty_parents(rlink, _resolve(root, "/run/systemd"))
            print(f"{LOG_PREFIX} removed dangling legacy runtime drop-in symlink {run_posix}")

    # 3. Ensure /usr/local/{bin,sbin} compatibility symlinks point to FHS /usr/{bin,sbin}.
    for name in MANAGED_BIN_NAMES:
        _ensure_compat_symlink(root, f"/usr/local/bin/{name}", f"/usr/bin/{name}")
    for name in MANAGED_SBIN_NAMES:
        _ensure_compat_symlink(root, f"/usr/local/sbin/{name}", f"/usr/sbin/{name}")
    for name in MANAGED_PY_LIBS:
        _ensure_compat_symlink(root, f"/usr/local/lib/{name}", f"/usr/lib/headless-phone/{name}")

    _cleanup_preinst_stash(root, "system")
    return 0


def phase_postinst_device(root: pathlib.Path, device: str) -> int:
    known = _load_legacy_hashes(root)
    migrating = _has_legacy_manifest(root)

    if migrating:
        for abs_posix in LEGACY_DEVICE_ETC_SUPERSEDED:
            fpath = _resolve(root, abs_posix)
            if not fpath.exists() and not fpath.is_symlink():
                continue
            if _is_stock_unmodified(abs_posix, fpath, known):
                fpath.unlink()
                _prune_empty_parents(fpath, _resolve(root, "/etc"))
                print(f"{LOG_PREFIX} retired unmodified legacy device config {abs_posix}")
            else:
                print(f"{LOG_PREFIX} NOTE: preserving locally modified {abs_posix}", file=sys.stderr)

        # Retire unmodified legacy /usr/local/lib/headless-<subsys>/* workers/shims.
        for subsys in RUNTIME_SUBSYSTEMS:
            legacy_dir = _resolve(root, f"/usr/local/lib/headless-{subsys}")
            if not legacy_dir.is_dir() or legacy_dir.is_symlink():
                continue
            all_unmodified = True
            files_under = [p for p in legacy_dir.rglob("*") if p.is_file() or p.is_symlink()]
            for fp in files_under:
                abs_p = "/" + fp.relative_to(root).as_posix()
                if not _is_stock_unmodified(abs_p, fp, known):
                    all_unmodified = False
                    break
            if all_unmodified:
                shutil.rmtree(legacy_dir)
                print(f"{LOG_PREFIX} retired legacy runtime directory /usr/local/lib/headless-{subsys}")

        # Archive legacy installed-system-manifest.json so migration completes cleanly.
        state_dir = _resolve(root, "/var/lib/headless-phone")
        for fname in ("installed-system-manifest.json", "installed-system-manifest.json.pre-apt"):
            src = state_dir / fname
            if src.is_file():
                dst = state_dir / "installed-system-manifest.json.migrated-to-apt"
                os.replace(src, dst)

    # Maintain /usr/local/lib/headless-<subsys> -> /usr/lib/headless-phone/<subsys> compat symlinks.
    for subsys in RUNTIME_SUBSYSTEMS:
        fhs_dir = f"/usr/lib/headless-phone/{subsys}"
        if _resolve(root, fhs_dir).is_dir():
            _ensure_compat_symlink(root, f"/usr/local/lib/headless-{subsys}", fhs_dir)

    _cleanup_preinst_stash(root, "device")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="headless-phone APT migration & compat symlink helper")
    parser.add_argument("--root", type=pathlib.Path, default=pathlib.Path("/"), help="Target root directory (default: /)")
    parser.add_argument(
        "--phase",
        required=True,
        choices=(
            "preinst-system",
            "preinst-device",
            "postinst-system",
            "postinst-device",
            "abort-system",
            "abort-device",
        ),
    )
    parser.add_argument("--device", default="", help="Device codename (for device phases)")
    parser.add_argument(
        "--incoming-b64",
        default="",
        help="Base64-encoded JSON object mapping conffile paths to base64 packaged bytes (for preinst phases)",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    incoming = _decode_incoming_b64(args.incoming_b64) if args.incoming_b64 else None
    if args.phase == "preinst-system":
        return phase_preinst(root, SYSTEM_CONFFILES, "system", incoming_contents=incoming)
    if args.phase == "preinst-device":
        return phase_preinst(root, DEVICE_CONFFILES, "device", incoming_contents=incoming)
    if args.phase == "abort-system":
        return phase_abort_preinst(root, SYSTEM_CONFFILES, "system")
    if args.phase == "abort-device":
        return phase_abort_preinst(root, DEVICE_CONFFILES, "device")
    if args.phase == "postinst-system":
        return phase_postinst_system(root)
    if args.phase == "postinst-device":
        return phase_postinst_device(root, args.device)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
