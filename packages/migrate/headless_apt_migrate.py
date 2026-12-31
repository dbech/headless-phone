#!/usr/bin/env python3
"""Migration & compatibility-symlink helper for headless-phone APT packages.

Handles safe, idempotent transitions from legacy `<= v0.6.0` unmanaged
`/usr/local/*` + `/etc/*` overlay installations (managed by `os-upgrade`) to
FHS `/usr/*` Debian packages (`headless-phone-system` + `headless-phone-device-*`).

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import sys
from typing import Any


def _load_common():
    here = pathlib.Path(__file__).resolve().parent
    for cand in (here / "headless_migrate_common.py", pathlib.Path("/usr/lib/headless-phone/headless_migrate_common.py")):
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("_headless_migrate_common", cand)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise ImportError("could not locate headless_migrate_common.py")


_common = _load_common()

LOG_PREFIX = "[headless-apt-migrate]"
_PRE_MANIFEST = "installed-system-manifest.json.pre-apt"
_MIGRATED_MANIFEST = "installed-system-manifest.json.migrated-to-apt"
_STATE_FILE = "apt-managed.sha256"

KNOWN_STOCK_SHA256 = _common.SHARED_KNOWN_STOCK_SHA256
DEVICE_CONFFILES = _common.DEVICE_CONFFILES
MANAGED_BIN_NAMES = _common.MANAGED_BIN_NAMES
MANAGED_PY_LIBS = _common.MANAGED_PY_LIBS
RUNTIME_SUBSYSTEMS = _common.RUNTIME_SUBSYSTEMS

SYSTEM_CONFFILES: tuple[str, ...] = (
    "/etc/apt/sources.list.d/headless-phone.sources",
    "/etc/apt/preferences.d/90-headless-phone",
    "/etc/ssh/sshd_config.d/90-headless-phone.conf",
    "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg",
)

LEGACY_SYSTEM_ETC_SUPERSEDED: tuple[str, ...] = (
    *_common.SHARED_LEGACY_SYSTEM_ETC_SUPERSEDED,
    "/etc/headless-phone/apt/headless-phone.asc",
    "/etc/headless-phone/apt/headless-phone.sources",
    "/etc/headless-phone/apt/90-headless-phone",
    "/etc/apt/keyrings/headless-phone.asc",
)

MANAGED_SBIN_NAMES: tuple[str, ...] = tuple(sorted((*_common.SHARED_DAEMON_NAMES, "headless-migrate-apt")))

RETIRED_SBIN_NAMES: tuple[str, ...] = (
    "os-upgrade",
    "apt-repo-sync",
)

_sha256_file = _common.sha256_file
_resolve = _common.resolve_path
_fsync_dir = _common.fsync_dir
_write_bytes_atomic = _common.write_bytes_atomic
_write_json_atomic = _common.write_json_atomic
_copy_file_atomic = _common.copy_file_atomic
_prune_empty_parents = _common.prune_empty_parents
_is_stock_unmodified = _common.is_stock_unmodified


def _load_legacy_hashes(root: pathlib.Path) -> dict[str, set[str]]:
    return _common.load_legacy_hashes(
        root, KNOWN_STOCK_SHA256, pre_manifest_name=_PRE_MANIFEST, state_file_name=_STATE_FILE
    )


def _has_legacy_manifest(root: pathlib.Path) -> bool:
    return _common.has_legacy_manifest(root, pre_manifest_name=_PRE_MANIFEST, state_file_name=_STATE_FILE)


def _parse_stash_entry(entry: Any) -> tuple[str | None, str | None]:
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
    return {
        k: base64.b64decode(v.encode("ascii"))
        for k, v in obj.items()
        if isinstance(k, str) and isinstance(v, str)
    }


def _stash_paths(root: pathlib.Path, scope: str) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    state_dir = _resolve(root, "/var/lib/headless-phone")
    manifest_path = state_dir / f"pre-apt-conffiles-{scope}.json"
    stash_dir = state_dir / "pre-apt-conffiles" / scope
    return state_dir, manifest_path, stash_dir


def _prune_stash_dirs(state_dir: pathlib.Path, stash_dir: pathlib.Path) -> None:
    if stash_dir.is_dir():
        try:
            stash_dir.rmdir()
        except OSError:
            return
    _prune_empty_parents(stash_dir, state_dir)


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
    _prune_stash_dirs(state_dir, stash_dir)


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
    pre_apt = state_dir / _PRE_MANIFEST
    if orig_manifest.is_file() and not pre_apt.is_file():
        shutil.copy2(orig_manifest, pre_apt)

    saved: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved = loaded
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
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(
            f"{LOG_PREFIX} WARN: could not read {manifest_path} ({exc}); preserving recovery manifest and stashed conffiles",
            file=sys.stderr,
        )
        return 1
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
                should_restore = (not orig_path.exists() and not orig_path.is_symlink()) or (
                    bool(staged_sha)
                    and orig_path.is_file()
                    and not orig_path.is_symlink()
                    and _sha256_file(orig_path) == staged_sha
                )
                if should_restore:
                    _copy_file_atomic(stash_path, orig_path)
                    print(f"{LOG_PREFIX} restored pre-adopted conffile {orig_abs} after dpkg abort")
                stash_path.unlink(missing_ok=True)
                _fsync_dir(stash_dir)
    manifest_path.unlink(missing_ok=True)
    _fsync_dir(state_dir)
    _prune_stash_dirs(state_dir, stash_dir)
    return 0


def phase_postinst_system(root: pathlib.Path) -> int:
    def _after_retire(r: pathlib.Path, migrating: bool) -> None:
        if migrating:
            # Remove legacy /usr/local/bin/cloud-init symlink (now diverted at /usr/bin/cloud-init).
            ci_link = _resolve(r, "/usr/local/bin/cloud-init")
            if ci_link.is_symlink() and os.readlink(ci_link) in (
                "/usr/local/sbin/cloud-init-lite",
                "/usr/sbin/cloud-init-lite",
            ):
                ci_link.unlink()

    _common.run_postinst_system(
        root,
        log_prefix=LOG_PREFIX,
        known_stock=KNOWN_STOCK_SHA256,
        pre_manifest_name=_PRE_MANIFEST,
        state_file_name=_STATE_FILE,
        legacy_system_etc=LEGACY_SYSTEM_ETC_SUPERSEDED,
        retired_sync_services=("apt-repo-sync.service",),
        managed_daemons=MANAGED_SBIN_NAMES,
        retired_sbins=RETIRED_SBIN_NAMES,
        daemon_target_dir="/usr/sbin",
        after_retire_hook=_after_retire,
    )
    _cleanup_preinst_stash(root, "system")
    return 0


def phase_postinst_device(root: pathlib.Path) -> int:
    _common.run_postinst_device(
        root,
        log_prefix=LOG_PREFIX,
        known_stock=KNOWN_STOCK_SHA256,
        pre_manifest_name=_PRE_MANIFEST,
        migrated_manifest_name=_MIGRATED_MANIFEST,
        state_file_name=_STATE_FILE,
    )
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
    parser.add_argument("--device", default="", help=argparse.SUPPRESS)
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
        return phase_postinst_device(root)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
