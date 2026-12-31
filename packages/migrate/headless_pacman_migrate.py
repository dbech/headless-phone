#!/usr/bin/env python3
"""Migration & compatibility-symlink helper for headless-phone Arch Pacman packages.

Handles safe, idempotent transitions from legacy `<= v0.6.0` unmanaged
`/usr/local/*` + `/etc/*` overlay installations (managed by `os-upgrade` and
`pacman-repo-sync`) to Arch FHS `/usr/*` Pacman packages (`headless-phone-system`
+ `headless-phone-device-*`).

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys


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

LOG_PREFIX = "[headless-pacman-migrate]"
_PRE_MANIFEST = "installed-system-manifest.json.pre-pacman"
_MIGRATED_MANIFEST = "installed-system-manifest.json.migrated-to-pacman"
_STATE_FILE = "pacman-managed.sha256"

# Known stock SHA-256 digests (shared + Arch-only rootfs configs).
KNOWN_STOCK_SHA256: dict[str, frozenset[str]] = {
    **_common.SHARED_KNOWN_STOCK_SHA256,
    "/etc/NetworkManager/conf.d/10-headless-phone.conf": frozenset(
        {"1467145adc69e268c4f4490a999a353f6eccf1b69504dbc600944c36d9ea133d"}
    ),
    "/etc/systemd/zram-generator.conf": frozenset(
        {"66f900f9fe5e77a5d14d9bef5837fa22c61f7cc9822e006da912a29b64fbac9f"}
    ),
    "/etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg": frozenset(
        {"255eff0f0c0aef3e6e04a8bd0dbe6e7bdc5e29d967dde6ca97b8bf3ed47c726a"}
    ),
    "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg": frozenset(
        {"9e0486d097740a83678a180798e9905a66df4ee9eb43061e38c2fcb9aabf478f"}
    ),
    "/etc/ssh/sshd_config.d/90-headless-phone.conf": frozenset(
        {"64ef7bf6e47225ca5271ad69f74cc1c089a66aa78b8fe4ea47b3f7d412f1e7fb"}
    ),
    "/etc/systemd/system/NetworkManager-wait-online.service.d/10-headless-timeout.conf": frozenset(
        {"6d533fe463150c5e2e69aecf8519eeb9d22a4266dab4903373d1cdd6ffd81233"}
    ),
    "/etc/systemd/system/pacman-init.service": frozenset(
        {
            "10880f22e7d2eb5e643aba116c19b9cc090a2c2be498163a5ae932542eb3e29a",
            "fe680fe114df08a81d7e0cb1ac35c5830ac9cc3ff571bb27bfdae506df788302",
        }
    ),
}

SYSTEM_BACKUP_CONFFILES: tuple[str, ...] = (
    "/etc/pacman.d/headless-phone.conf",
    "/etc/NetworkManager/conf.d/10-headless-phone.conf",
    "/etc/systemd/zram-generator.conf",
    "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg",
    "/etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg",
    "/etc/ssh/sshd_config.d/90-headless-phone.conf",
)

DEVICE_BACKUP_CONFFILES = _common.DEVICE_CONFFILES

UNTRACKED_KEYRING_FILES: tuple[str, ...] = (
    "/usr/share/pacman/keyrings/headless-phone.gpg",
    "/usr/share/pacman/keyrings/headless-phone-trusted",
)

LEGACY_SYSTEM_ETC_SUPERSEDED: tuple[str, ...] = (
    *_common.SHARED_LEGACY_SYSTEM_ETC_SUPERSEDED,
    "/etc/systemd/system/pacman-repo-sync.service",
    "/etc/systemd/system/pacman-init.service",
    "/etc/systemd/system/NetworkManager-wait-online.service.d/10-headless-timeout.conf",
    "/etc/headless-phone/pacman/headless-phone.asc",
    "/etc/headless-phone/pacman/headless-phone.conf",
    "/etc/headless-phone/pacman/headless-phone-trusted",
)

MANAGED_BIN_NAMES = _common.MANAGED_BIN_NAMES
MANAGED_DAEMON_NAMES: tuple[str, ...] = tuple(sorted((*_common.SHARED_DAEMON_NAMES, "headless-migrate-pacman")))
RETIRED_SBIN_NAMES: tuple[str, ...] = (
    "os-upgrade",
    "apt-repo-sync",
    "pacman-repo-sync",
)
MANAGED_PY_LIBS = _common.MANAGED_PY_LIBS
RUNTIME_SUBSYSTEMS = _common.RUNTIME_SUBSYSTEMS

SAVED_CONFIGS_FILE = "pre-pacman-saved-configs.json"
SYSTEM_MIGRATED_MARKER = "system-migrated-to-pacman"
KERNEL_ACTIVATION_PENDING_FILE = "pacman-kernel-activation-pending.json"

_sha256_file = _common.sha256_file
_resolve = _common.resolve_path
_fsync_dir = _common.fsync_dir
_copy_file_atomic = _common.copy_file_atomic
_write_bytes_atomic = _common.write_bytes_atomic
_write_json_atomic = _common.write_json_atomic


def _load_legacy_hashes(root: pathlib.Path) -> dict[str, set[str]]:
    return _common.load_legacy_hashes(
        root, KNOWN_STOCK_SHA256, pre_manifest_name=_PRE_MANIFEST, state_file_name=_STATE_FILE
    )


def _has_legacy_manifest(root: pathlib.Path) -> bool:
    return _common.has_legacy_manifest(root, pre_manifest_name=_PRE_MANIFEST, state_file_name=_STATE_FILE)


def _load_saved_configs(state_dir: pathlib.Path) -> dict[str, str]:
    p = state_dir / SAVED_CONFIGS_FILE
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _write_saved_configs(state_dir: pathlib.Path, saved: dict[str, str]) -> None:
    p = state_dir / SAVED_CONFIGS_FILE
    if not saved:
        if p.exists():
            p.unlink()
            _fsync_dir(state_dir)
        return
    _write_json_atomic(p, saved)


def _restore_saved_configs(root: pathlib.Path, allowed_paths: tuple[str, ...]) -> None:
    """Atomically restore user-modified configs backed up in pre-migrate, placing any
    differing packaged default at .pacnew so live configs are never missing on disk."""
    state_dir = _resolve(root, "/var/lib/headless-phone")
    saved = _load_saved_configs(state_dir)
    if not saved:
        return
    changed = False
    for abs_posix in allowed_paths:
        stash_abs = saved.get(abs_posix)
        if not stash_abs:
            continue
        stash_path = _resolve(root, stash_abs)
        dst_path = _resolve(root, abs_posix)
        if stash_path.is_file() and not stash_path.is_symlink():
            if dst_path.is_file() and not dst_path.is_symlink():
                pacnew = dst_path.with_name(dst_path.name + ".pacnew")
                if _sha256_file(dst_path) != _sha256_file(stash_path):
                    _copy_file_atomic(dst_path, pacnew)
                    print(
                        f"{LOG_PREFIX} preserved user-modified {abs_posix} "
                        f"(packaged default saved as {abs_posix}.pacnew)"
                    )
            _copy_file_atomic(stash_path, dst_path)
            stash_path.unlink(missing_ok=True)
            _fsync_dir(stash_path.parent)
        saved.pop(abs_posix, None)
        changed = True
    if changed:
        _write_saved_configs(state_dir, saved)


def _is_owned_by_pacman(root: pathlib.Path, abs_posix: str) -> bool:
    if root != pathlib.Path("/") or not shutil.which("pacman"):
        return False
    proc = subprocess.run(
        ["pacman", "-Qoq", "--", abs_posix],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def _load_saved_configs_strict(state_dir: pathlib.Path) -> tuple[dict[str, str] | None, str]:
    p = state_dir / SAVED_CONFIGS_FILE
    if p.is_symlink():
        return None, f"refusing symlink {p}"
    if not p.is_file():
        return {}, ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(data, dict):
        return None, "invalid JSON object"
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}, ""


def phase_pre_migrate(root: pathlib.Path, *, overwrite_file: pathlib.Path | None = None) -> int:
    """Prepare untracked legacy files for safe Pacman adoption without ever removing live configs."""
    state_dir = _resolve(root, "/var/lib/headless-phone")
    orig_manifest = state_dir / "installed-system-manifest.json"
    pre_pac = state_dir / _PRE_MANIFEST
    if orig_manifest.is_file() and not orig_manifest.is_symlink() and not pre_pac.is_file():
        _copy_file_atomic(orig_manifest, pre_pac)

    known = _load_legacy_hashes(root)
    saved, err = _load_saved_configs_strict(state_dir)
    if saved is None:
        print(
            f"{LOG_PREFIX} ERROR: could not read {state_dir / SAVED_CONFIGS_FILE} ({err}); "
            f"preserving recovery manifest and stashed backups",
            file=sys.stderr,
        )
        return 1

    overwrites: list[str] = ["etc/pacman.d/headless-phone.conf"]
    for abs_posix in (*SYSTEM_BACKUP_CONFFILES, *DEVICE_BACKUP_CONFFILES):
        if abs_posix == "/etc/pacman.d/headless-phone.conf":
            continue
        fpath = _resolve(root, abs_posix)
        if fpath.is_symlink() or not fpath.is_file():
            continue
        if _is_owned_by_pacman(root, abs_posix):
            continue
        rel = abs_posix.lstrip("/")
        stash_abs = f"{abs_posix}.headless-pre-pacman"
        stash_path = _resolve(root, stash_abs)
        if stash_path.exists() or stash_path.is_symlink():
            print(
                f"{LOG_PREFIX} ERROR: refusing to proceed with unresolved pre-migration backup {stash_abs}; "
                f"inspect or remove it before retrying migration",
                file=sys.stderr,
            )
            return 1
        if _common.is_stock_unmodified(abs_posix, fpath, known):
            if rel not in overwrites:
                overwrites.append(rel)
            print(f"{LOG_PREFIX} queued unmodified legacy config for --overwrite: {abs_posix}")
        else:
            saved[abs_posix] = stash_abs
            _write_saved_configs(state_dir, saved)
            _copy_file_atomic(fpath, stash_path)
            if rel not in overwrites:
                overwrites.append(rel)
            print(f"{LOG_PREFIX} backed up user-modified {abs_posix} -> {stash_abs} for .pacnew preservation")

    for abs_posix in UNTRACKED_KEYRING_FILES:
        fpath = _resolve(root, abs_posix)
        if fpath.is_file() and not fpath.is_symlink() and not _is_owned_by_pacman(root, abs_posix):
            rel = abs_posix.lstrip("/")
            if rel not in overwrites:
                overwrites.append(rel)
            print(f"{LOG_PREFIX} queued untracked keyring file for --overwrite: {abs_posix}")

    _write_saved_configs(state_dir, saved)
    if overwrite_file is not None:
        _write_bytes_atomic(overwrite_file, ("\n".join(overwrites) + "\n").encode("utf-8"), mode=0o644)
    return 0


def phase_rollback_pre_migrate(root: pathlib.Path) -> int:
    """Atomically restore any user-modified configs backed up by `pre-migrate` after an aborted pacman run."""
    state_dir = _resolve(root, "/var/lib/headless-phone")
    saved, err = _load_saved_configs_strict(state_dir)
    if saved is None:
        print(
            f"{LOG_PREFIX} ERROR: could not read {state_dir / SAVED_CONFIGS_FILE} ({err}); "
            f"preserving recovery manifest and stashed backups",
            file=sys.stderr,
        )
        return 1
    if not saved:
        return 0
    remaining: dict[str, str] = {}
    for abs_posix, stash_abs in saved.items():
        stash_path = _resolve(root, stash_abs)
        dst_path = _resolve(root, abs_posix)
        if stash_path.is_file() and not stash_path.is_symlink():
            owned = _is_owned_by_pacman(root, abs_posix)
            dst_missing = (not dst_path.exists()) and (not dst_path.is_symlink())
            if dst_missing:
                _copy_file_atomic(stash_path, dst_path)
                print(f"{LOG_PREFIX} restored stashed config {abs_posix}")
            elif (
                dst_path.is_file()
                and not dst_path.is_symlink()
                and _sha256_file(dst_path) != _sha256_file(stash_path)
            ):
                if owned:
                    pacnew = dst_path.with_name(dst_path.name + ".pacnew")
                    _copy_file_atomic(dst_path, pacnew)
                    _copy_file_atomic(stash_path, dst_path)
                    print(
                        f"{LOG_PREFIX} preserved user-modified {abs_posix} "
                        f"(packaged default saved as {abs_posix}.pacnew)"
                    )
                else:
                    print(
                        f"{LOG_PREFIX} NOTE: preserving differing unowned live config {abs_posix} "
                        f"(pre-migration backup kept at {stash_abs}; inspect and remove the backup before retrying)",
                        file=sys.stderr,
                    )
            if (
                dst_path.is_file()
                and not dst_path.is_symlink()
                and _sha256_file(dst_path) == _sha256_file(stash_path)
            ):
                stash_path.unlink(missing_ok=True)
                _fsync_dir(stash_path.parent)
            else:
                remaining[abs_posix] = stash_abs
    _write_saved_configs(state_dir, remaining)
    return 0


def phase_postinst_system(root: pathlib.Path) -> int:
    _restore_saved_configs(root, SYSTEM_BACKUP_CONFFILES)

    def _after_retire(r: pathlib.Path, migrating: bool) -> None:
        _common.ensure_compat_symlink(
            r, "/usr/local/bin/cloud-init", "/usr/bin/cloud-init-lite", log_prefix=LOG_PREFIX
        )
        if migrating:
            marker = _resolve(r, f"/var/lib/headless-phone/{SYSTEM_MIGRATED_MARKER}")
            _write_bytes_atomic(marker, b"1\n", mode=0o644)

    _common.run_postinst_system(
        root,
        log_prefix=LOG_PREFIX,
        known_stock=KNOWN_STOCK_SHA256,
        pre_manifest_name=_PRE_MANIFEST,
        state_file_name=_STATE_FILE,
        legacy_system_etc=LEGACY_SYSTEM_ETC_SUPERSEDED,
        retired_sync_services=("pacman-repo-sync.service", "apt-repo-sync.service"),
        managed_daemons=MANAGED_DAEMON_NAMES,
        retired_sbins=RETIRED_SBIN_NAMES,
        daemon_target_dir="/usr/bin",
        after_retire_hook=_after_retire,
    )
    return 0


def phase_postinst_device(root: pathlib.Path) -> int:
    _restore_saved_configs(root, DEVICE_BACKUP_CONFFILES)

    def _before_archive(r: pathlib.Path, _migrating: bool) -> None:
        # Ensure legacy system migration completed before archiving the shared manifest
        # (e.g., if a prior run was interrupted after headless-phone-system committed to
        # the Pacman DB and retry skipped it via --needed).
        sys_marker = _resolve(r, f"/var/lib/headless-phone/{SYSTEM_MIGRATED_MARKER}")
        if not sys_marker.is_file():
            phase_postinst_system(r)

    def _after_archive(r: pathlib.Path, _migrating: bool) -> None:
        _resolve(r, f"/var/lib/headless-phone/{SYSTEM_MIGRATED_MARKER}").unlink(missing_ok=True)

    _common.run_postinst_device(
        root,
        log_prefix=LOG_PREFIX,
        known_stock=KNOWN_STOCK_SHA256,
        pre_manifest_name=_PRE_MANIFEST,
        migrated_manifest_name=_MIGRATED_MANIFEST,
        state_file_name=_STATE_FILE,
        before_archive_hook=_before_archive,
        after_archive_hook=_after_archive,
    )
    return 0


def _clear_kernel_activation_marker(state_dir: pathlib.Path) -> None:
    marker = state_dir / KERNEL_ACTIVATION_PENDING_FILE
    if marker.exists() or marker.is_symlink():
        marker.unlink(missing_ok=True)
        _fsync_dir(state_dir)


def _query_pacman_pkg_version(pkg_name: str, env: dict[str, str]) -> tuple[str, str]:
    """Return ('installed', '<pkg> <ver>'), ('absent', ''), or ('error', detail)."""
    res = subprocess.run(["pacman", "-Q", pkg_name], capture_output=True, text=True, env=env, check=False)
    if res.returncode == 0:
        out = res.stdout.strip()
        if re.fullmatch(rf"{re.escape(pkg_name)} [^\s]+", out):
            return ("installed", out)
        return ("error", f"unexpected pacman -Q output for {pkg_name}: {out!r}")
    if (
        res.returncode == 1
        and (res.stdout or "") == ""
        and (res.stderr or "").strip() == f"error: package '{pkg_name}' was not found"
    ):
        return ("absent", "")
    detail = (res.stderr or res.stdout or "").strip() or f"exit {res.returncode}"
    return ("error", detail)


def phase_reconcile_kernel_activation(root: pathlib.Path, device: str) -> int:
    """Reconcile an interrupted kernel metapackage activation whose post_install hook never ran."""
    state_dir = _resolve(root, "/var/lib/headless-phone")
    marker = state_dir / KERNEL_ACTIVATION_PENDING_FILE
    if marker.is_symlink():
        print(f"{LOG_PREFIX} ERROR: refusing symlink activation marker at {marker}", file=sys.stderr)
        return 1
    if not marker.is_file():
        return 0
    if not device:
        print(f"{LOG_PREFIX} ERROR: --device is required for reconcile-kernel-activation", file=sys.stderr)
        return 1
    if root != pathlib.Path("/"):
        print(
            f"{LOG_PREFIX} ERROR: refusing raw boot partition activation for alternate root {root}; "
            f"preserving {KERNEL_ACTIVATION_PENDING_FILE} (activation deferred to live boot)",
            file=sys.stderr,
        )
        return 1
    if os.environ.get("HEADLESS_SKIP_BOOT_FLASH") == "1" or _common.is_chroot_env():
        print(
            f"{LOG_PREFIX} NOTE: deferring raw boot partition activation inside chroot/image build; "
            f"preserving {KERNEL_ACTIVATION_PENDING_FILE}",
            file=sys.stderr,
        )
        return 0
    if not (root / "proc" / "cmdline").exists() or not (root / "sys" / "class" / "block").is_dir():
        print(
            f"{LOG_PREFIX} NOTE: deferring raw boot partition activation (no live /proc or /sys); "
            f"preserving {KERNEL_ACTIVATION_PENDING_FILE}",
            file=sys.stderr,
        )
        return 0

    meta_pkg = f"headless-phone-kernel-{device}"
    try:
        marker_data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(
            f"{LOG_PREFIX} ERROR: could not parse {KERNEL_ACTIVATION_PENDING_FILE} ({exc}); "
            f"refusing automatic activation",
            file=sys.stderr,
        )
        return 1
    if not isinstance(marker_data, dict):
        print(
            f"{LOG_PREFIX} ERROR: invalid {KERNEL_ACTIVATION_PENDING_FILE} payload; refusing automatic activation",
            file=sys.stderr,
        )
        return 1
    if marker_data.get("device") != device or marker_data.get("meta_pkg") != meta_pkg:
        print(
            f"{LOG_PREFIX} ERROR: {KERNEL_ACTIVATION_PENDING_FILE} targets device={marker_data.get('device')!r} "
            f"meta_pkg={marker_data.get('meta_pkg')!r}, expected device={device!r} meta_pkg={meta_pkg!r}; "
            f"refusing automatic activation",
            file=sys.stderr,
        )
        return 1
    raw_pre_ver = marker_data.get("pre_version")
    if not isinstance(raw_pre_ver, str) or (
        raw_pre_ver != "" and not re.fullmatch(rf"{re.escape(meta_pkg)} [^\s]+", raw_pre_ver)
    ):
        print(
            f"{LOG_PREFIX} ERROR: {KERNEL_ACTIVATION_PENDING_FILE} has malformed pre_version {raw_pre_ver!r}; "
            f"refusing automatic activation",
            file=sys.stderr,
        )
        return 1
    pre_ver = raw_pre_ver

    raw_pre_last_sha = marker_data.get("pre_last_update_sha256")
    raw_pre_pend_sha = marker_data.get("pre_pending_update_sha256")
    for field_name, raw_sha in (
        ("pre_last_update_sha256", raw_pre_last_sha),
        ("pre_pending_update_sha256", raw_pre_pend_sha),
    ):
        if not isinstance(raw_sha, str) or (raw_sha != "" and not re.fullmatch(r"[0-9a-f]{64}", raw_sha)):
            print(
                f"{LOG_PREFIX} ERROR: {KERNEL_ACTIVATION_PENDING_FILE} has invalid {field_name} {raw_sha!r}; "
                f"refusing automatic activation",
                file=sys.stderr,
            )
            return 1

    ver_prefix = f"{meta_pkg}-"
    c_env = {**os.environ, "LC_ALL": "C", "LANG": "C", "LANGUAGE": "C"}

    q_status, cur_ver = _query_pacman_pkg_version(meta_pkg, c_env)
    if q_status == "error":
        print(
            f"{LOG_PREFIX} ERROR: could not query installed version of {meta_pkg} ({cur_ver}); "
            f"preserving {KERNEL_ACTIVATION_PENDING_FILE}",
            file=sys.stderr,
        )
        return 1
    if q_status == "absent":
        if not pre_ver:
            _clear_kernel_activation_marker(state_dir)
            print(
                f"{LOG_PREFIX} NOTE: {meta_pkg} is confirmed not installed; retired stale pre-transaction guard "
                f"{KERNEL_ACTIVATION_PENDING_FILE}",
                file=sys.stderr,
            )
            return 0
        print(
            f"{LOG_PREFIX} ERROR: {KERNEL_ACTIVATION_PENDING_FILE} is present (pre_version={pre_ver!r}) "
            f"but {meta_pkg} is not installed",
            file=sys.stderr,
        )
        return 1
    if pre_ver and cur_ver == pre_ver:
        _clear_kernel_activation_marker(state_dir)
        print(
            f"{LOG_PREFIX} NOTE: {meta_pkg} remained at pre-transaction version ({cur_ver}); "
            f"retired stale guard without re-flashing",
            file=sys.stderr,
        )
        return 0

    qi = subprocess.run(["pacman", "-Qi", meta_pkg], capture_output=True, text=True, env=c_env, check=False)
    if qi.returncode != 0:
        print(
            f"{LOG_PREFIX} ERROR: {KERNEL_ACTIVATION_PENDING_FILE} is present but {meta_pkg} metadata could not be queried",
            file=sys.stderr,
        )
        return 1

    dep_tokens: list[str] = []
    in_depends = False
    for raw_ln in qi.stdout.splitlines():
        if raw_ln.startswith("Depends On"):
            in_depends = True
            dep_tokens.extend((raw_ln.split(":", 1)[1] if ":" in raw_ln else "").split())
        elif in_depends and raw_ln.startswith(" "):
            dep_tokens.extend(raw_ln.split())
        else:
            in_depends = False

    ver_pkgs: list[str] = []
    for tok in dep_tokens:
        pkg_name = re.split(r"[<>=]", tok, maxsplit=1)[0].strip()
        if pkg_name.startswith(ver_prefix) and pkg_name not in ver_pkgs:
            ver_pkgs.append(pkg_name)
    if len(ver_pkgs) != 1:
        print(
            f"{LOG_PREFIX} ERROR: could not resolve unique versioned kernel dependency for {meta_pkg} (got {ver_pkgs!r})",
            file=sys.stderr,
        )
        return 1
    ver_pkg = ver_pkgs[0]

    ql = subprocess.run(["pacman", "-Qlq", ver_pkg], capture_output=True, text=True, env=c_env, check=False)
    if ql.returncode != 0:
        print(f"{LOG_PREFIX} ERROR: failed to list files for installed kernel package {ver_pkg}", file=sys.stderr)
        return 1

    boot_dirs: list[str] = []
    for raw_path in ql.stdout.splitlines():
        p_norm = raw_path.strip()
        if re.fullmatch(r"/usr/lib/headless-phone/boot/[^/]+/boot-manifest\.json", p_norm):
            bdir = str(pathlib.PurePosixPath(p_norm).parent)
            if bdir not in boot_dirs:
                boot_dirs.append(bdir)
    if len(boot_dirs) != 1:
        print(
            f"{LOG_PREFIX} ERROR: expected 1 boot-manifest.json in {ver_pkg} (got {boot_dirs!r})",
            file=sys.stderr,
        )
        return 1
    target_boot_dir = boot_dirs[0]
    target_kver = pathlib.PurePosixPath(target_boot_dir).name

    req_parts = _common.required_boot_partitions(root, device)
    act_state, act_msg = _common.inspect_kernel_activation_journals(
        root,
        target_kver=target_kver,
        target_boot_dir=target_boot_dir,
        pre_last_sha=raw_pre_last_sha,
        pre_pend_sha=raw_pre_pend_sha,
        required_parts=req_parts,
        log_prefix=LOG_PREFIX,
        context_pkg=ver_pkg,
        marker_label=KERNEL_ACTIVATION_PENDING_FILE,
    )
    if act_state == "error":
        print(act_msg, file=sys.stderr)
        return 1
    if act_state in ("rolled-back", "already-activated", "already-activated-reboot"):
        if act_state == "already-activated-reboot":
            _common.touch_reboot_required(root, ver_pkg)
        _clear_kernel_activation_marker(state_dir)
        print(act_msg, file=sys.stderr)
        return 0

    print(f"{LOG_PREFIX} Reconciling interrupted kernel activation for {ver_pkg} ({target_boot_dir})...")
    res = subprocess.run(
        [
            "/usr/bin/boot-ctl",
            "flash",
            "--boot-dir",
            target_boot_dir,
            "--skip-if-matching",
            "--record-pending-on-fail",
            "--touch-reboot-required",
            "--pkg-name",
            ver_pkg,
        ],
        check=False,
    )
    if res.returncode == 0:
        _clear_kernel_activation_marker(state_dir)
        return 0

    pf_path = state_dir / "pending-flash.json"
    recorded_pending = False
    if pf_path.is_file():
        try:
            pf_obj = json.loads(pf_path.read_text(encoding="utf-8"))
            recorded_pending = isinstance(pf_obj, dict) and pf_obj.get("boot_dir") == target_boot_dir
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            recorded_pending = False
    if recorded_pending:
        _clear_kernel_activation_marker(state_dir)
        print(
            f"{LOG_PREFIX} ERROR: kernel activation failed (rc={res.returncode}); pending-flash.json recorded. "
            f"Resolve the issue and run: sudo boot-ctl flash --pending",
            file=sys.stderr,
        )
    else:
        print(
            f"{LOG_PREFIX} ERROR: kernel activation failed (rc={res.returncode}) and pending-flash.json could not "
            f"be recorded; retry after resolving the issue with: sudo boot-ctl flash --boot-dir {target_boot_dir!r}",
            file=sys.stderr,
        )
    return res.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="headless-phone Arch Pacman migration & compat symlink helper")
    parser.add_argument("--root", type=pathlib.Path, default=pathlib.Path("/"), help="Target root directory (default: /)")
    parser.add_argument(
        "--phase",
        required=True,
        choices=(
            "pre-migrate",
            "rollback-pre-migrate",
            "postinst-system",
            "postinst-device",
            "reconcile-kernel-activation",
        ),
    )
    parser.add_argument("--device", default="", help="Device codename (required for reconcile-kernel-activation)")
    parser.add_argument(
        "--overwrite-file",
        type=pathlib.Path,
        default=None,
        help="File to write --overwrite paths during pre-migrate",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if args.phase == "pre-migrate":
        return phase_pre_migrate(root, overwrite_file=args.overwrite_file)
    if args.phase == "rollback-pre-migrate":
        return phase_rollback_pre_migrate(root)
    if args.phase == "postinst-system":
        return phase_postinst_system(root)
    if args.phase == "postinst-device":
        return phase_postinst_device(root)
    if args.phase == "reconcile-kernel-activation":
        return phase_reconcile_kernel_activation(root, args.device)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
