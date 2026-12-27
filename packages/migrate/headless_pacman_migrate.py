#!/usr/bin/env python3
"""Migration & compatibility-symlink helper for headless-phone Arch Pacman packages.

Handles safe, idempotent transitions from legacy `<= v0.6.0` unmanaged
`/usr/local/*` + `/etc/*` overlay installations (managed by `os-upgrade` and
`pacman-repo-sync`) to Arch FHS `/usr/*` Pacman packages (`headless-phone-system`
+ `headless-phone-device-*`):

  - Never clobbers user-modified `/etc/` overrides: verifies SHA-256 against
    `/var/lib/headless-phone/installed-system-manifest.json`, `pacman-managed.sha256`,
    and known stock rootfs digests. Modified files stay live on disk throughout
    adoption (never moved away), are durably backed up alongside in `pre-migrate`,
    and are atomically restored in `postinst-*` with the packaged default saved
    at `<path>.pacnew`.
  - Never clobbers user-created regular files in `/usr/local/{bin,sbin,lib}`.
  - Maintains `/usr/local/{bin,sbin}` -> `/usr/bin/*` and
    `/usr/local/lib/headless-*` -> `/usr/lib/headless-phone/*` compatibility
    symlinks (plus `/usr/local/bin/cloud-init -> /usr/bin/cloud-init-lite`).

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

LOG_PREFIX = "[headless-pacman-migrate]"

# Known stock SHA-256 digests (including rootfs-only Arch config files that were
# not recorded inside installed-system-manifest.json).
KNOWN_STOCK_SHA256: dict[str, frozenset[str]] = {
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

SYSTEM_BACKUP_CONFFILES: tuple[str, ...] = (
    "/etc/pacman.d/headless-phone.conf",
    "/etc/NetworkManager/conf.d/10-headless-phone.conf",
    "/etc/systemd/zram-generator.conf",
    "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg",
    "/etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg",
    "/etc/ssh/sshd_config.d/90-headless-phone.conf",
)

DEVICE_BACKUP_CONFFILES: tuple[str, ...] = (
    "/etc/headless-phone/device",
    "/etc/headless-phone/device.conf",
    "/etc/headless-phone/bootctrl.conf",
    "/etc/headless-phone/vendor.conf",
)

UNTRACKED_KEYRING_FILES: tuple[str, ...] = (
    "/usr/share/pacman/keyrings/headless-phone.gpg",
    "/usr/share/pacman/keyrings/headless-phone-trusted",
)

LEGACY_SYSTEM_ETC_SUPERSEDED: tuple[str, ...] = (
    "/etc/systemd/system/apt-repo-sync.service",
    "/etc/systemd/system/pacman-repo-sync.service",
    "/etc/systemd/system/pacman-init.service",
    "/etc/systemd/system/brownout-guard.service",
    "/etc/systemd/system/bt-init.service",
    "/etc/systemd/system/charge-limit.service",
    "/etc/systemd/system/display-off@.service",
    "/etc/systemd/system/firstboot-setup.service",
    "/etc/systemd/system/mark-boot-ok.service",
    "/etc/systemd/system/mount-vendor.service",
    "/etc/systemd/system/sony-qmi-compat.service",
    "/etc/systemd/system/usb-role.service",
    "/etc/systemd/system/NetworkManager-wait-online.service.d/10-headless-timeout.conf",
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
    "/etc/headless-phone/pacman/headless-phone.asc",
    "/etc/headless-phone/pacman/headless-phone.conf",
    "/etc/headless-phone/pacman/headless-phone-trusted",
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

# On Arch Linux ARM, all daemons live in /usr/bin/ (never /usr/sbin/),
# while /usr/local/sbin/<name> compat symlinks point to /usr/bin/<name>.
MANAGED_DAEMON_NAMES: tuple[str, ...] = (
    "boot-ctl",
    "brownout-guard",
    "charge-limit",
    "cloud-init-lite",
    "display-off",
    "firstboot-setup",
    "headless-migrate-pacman",
    "mark-boot-ok",
    "mount-vendor",
    "power-metrics",
    "sony-qmi-compat",
    "usb-role",
)

RETIRED_SBIN_NAMES: tuple[str, ...] = (
    "os-upgrade",
    "apt-repo-sync",
    "pacman-repo-sync",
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

SAVED_CONFIGS_FILE = "pre-pacman-saved-configs.json"
SYSTEM_MIGRATED_MARKER = "system-migrated-to-pacman"
KERNEL_ACTIVATION_PENDING_FILE = "pacman-kernel-activation-pending.json"


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve(root: pathlib.Path, abs_posix: str) -> pathlib.Path:
    return root / abs_posix.lstrip("/")


def _load_legacy_hashes(root: pathlib.Path) -> dict[str, set[str]]:
    """Collect known stock SHA-256 hashes from manifest, pacman-managed.sha256, and defaults."""
    hashes: dict[str, set[str]] = {k: set(v) for k, v in KNOWN_STOCK_SHA256.items()}
    state_dir = _resolve(root, "/var/lib/headless-phone")

    for fname in ("installed-system-manifest.json", "installed-system-manifest.json.pre-pacman"):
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

    pac_state = state_dir / "pacman-managed.sha256"
    if pac_state.is_file():
        try:
            for line in pac_state.read_text(encoding="utf-8", errors="replace").splitlines():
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
        or (state_dir / "installed-system-manifest.json.pre-pacman").is_file()
        or (state_dir / "pacman-managed.sha256").is_file()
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
        print(f"{LOG_PREFIX} NOTE: preserving existing {link_abs} (not replacing with compat symlink)", file=sys.stderr)
        return
    os.symlink(target_abs, link_path)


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


def _load_saved_configs(state_dir: pathlib.Path) -> dict[str, str]:
    p = state_dir / SAVED_CONFIGS_FILE
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _fsync_dir(dir_path: pathlib.Path) -> None:
    if os.name != "posix":
        return
    dfd = os.open(str(dir_path), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _write_saved_configs(state_dir: pathlib.Path, saved: dict[str, str]) -> None:
    p = state_dir / SAVED_CONFIGS_FILE
    if not saved:
        if p.exists():
            p.unlink()
            _fsync_dir(state_dir)
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = state_dir / f".{SAVED_CONFIGS_FILE}.{os.getpid()}.tmp"
    payload = (json.dumps(saved, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with tmp.open("wb") as fp:
        fp.write(payload)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp, p)
    _fsync_dir(state_dir)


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
                    print(f"{LOG_PREFIX} preserved user-modified {abs_posix} (packaged default saved as {abs_posix}.pacnew)")
            _copy_file_atomic(stash_path, dst_path)
            stash_path.unlink(missing_ok=True)
            _fsync_dir(stash_path.parent)
        saved.pop(abs_posix, None)
        changed = True
    if changed:
        _write_saved_configs(state_dir, saved)


def phase_pre_migrate(root: pathlib.Path, *, overwrite_file: pathlib.Path | None = None) -> int:
    """Prepare untracked legacy files for safe Pacman adoption without ever removing live configs.

    - Already pacman-owned files are skipped (safe on reruns).
    - Unmodified stock configs & untracked keyrings remain untouched on disk and are
      emitted as `--overwrite` relative paths (so aborting pacman leaves the device intact).
    - Locally modified /etc/ files remain live on disk (never moved away, so sudden power
      loss cannot strand Wi-Fi/SSH or device discovery), are durably copied alongside as
      `*.headless-pre-pacman`, are emitted as `--overwrite` paths, and are atomically
      restored either on abort (`rollback-pre-migrate`) or during `postinst-*` with `.pacnew`.
    """
    state_dir = _resolve(root, "/var/lib/headless-phone")
    orig_manifest = state_dir / "installed-system-manifest.json"
    pre_pac = state_dir / "installed-system-manifest.json.pre-pacman"
    if orig_manifest.is_file() and not pre_pac.is_file():
        shutil.copy2(orig_manifest, pre_pac)

    known = _load_legacy_hashes(root)
    saved = _load_saved_configs(state_dir)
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
            raise RuntimeError(
                f"refusing to proceed with unresolved pre-migration backup {stash_abs}; "
                f"inspect or remove it before retrying migration"
            )
        if _is_stock_unmodified(abs_posix, fpath, known):
            if rel not in overwrites:
                overwrites.append(rel)
            print(f"{LOG_PREFIX} queued unmodified legacy config for --overwrite: {abs_posix}")
        else:
            # Record the recovery mapping atomically BEFORE creating the backup file so
            # power loss between the two never leaves an untracked stash blocking retry,
            # while leaving the live config completely intact on disk throughout adoption.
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
        overwrite_file.parent.mkdir(parents=True, exist_ok=True)
        overwrite_file.write_text("\n".join(overwrites) + "\n", encoding="utf-8")
    return 0


def phase_rollback_pre_migrate(root: pathlib.Path) -> int:
    """Atomically restore any user-modified configs backed up by `pre-migrate` after an aborted pacman run."""
    state_dir = _resolve(root, "/var/lib/headless-phone")
    saved = _load_saved_configs(state_dir)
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

        # Remove legacy sync service enablement symlinks if present.
        for svc in ("pacman-repo-sync.service", "apt-repo-sync.service"):
            for wants_dir in ("multi-user.target.wants", "sysinit.target.wants"):
                wlink = _resolve(root, f"/etc/systemd/system/{wants_dir}/{svc}")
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
            + [f"/usr/local/sbin/{n}" for n in (*MANAGED_DAEMON_NAMES, *RETIRED_SBIN_NAMES)]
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

        # Clean up legacy pacman-managed.sha256 state file.
        pac_state = _resolve(root, "/var/lib/headless-phone/pacman-managed.sha256")
        if pac_state.is_file():
            pac_state.unlink()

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

    # 3. Ensure /usr/local/{bin,sbin,lib} compatibility symlinks point to Arch FHS /usr/{bin,lib/headless-phone}.
    for name in MANAGED_BIN_NAMES:
        _ensure_compat_symlink(root, f"/usr/local/bin/{name}", f"/usr/bin/{name}")
    for name in MANAGED_DAEMON_NAMES:
        _ensure_compat_symlink(root, f"/usr/local/sbin/{name}", f"/usr/bin/{name}")
    for name in MANAGED_PY_LIBS:
        _ensure_compat_symlink(root, f"/usr/local/lib/{name}", f"/usr/lib/headless-phone/{name}")
    _ensure_compat_symlink(root, "/usr/local/bin/cloud-init", "/usr/bin/cloud-init-lite")

    if migrating:
        state_dir = _resolve(root, "/var/lib/headless-phone")
        state_dir.mkdir(parents=True, exist_ok=True)
        marker = state_dir / SYSTEM_MIGRATED_MARKER
        tmp = state_dir / f".{SYSTEM_MIGRATED_MARKER}.{os.getpid()}.tmp"
        try:
            with tmp.open("wb") as fp:
                fp.write(b"1\n")
                fp.flush()
                os.chmod(tmp, 0o644)
                os.fsync(fp.fileno())
            os.replace(tmp, marker)
            _fsync_dir(state_dir)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    return 0


def phase_postinst_device(root: pathlib.Path, device: str) -> int:
    _ = device
    _restore_saved_configs(root, DEVICE_BACKUP_CONFFILES)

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

        # Ensure legacy system migration completed before archiving the shared manifest
        # (e.g., if a prior run was interrupted after headless-phone-system committed to
        # the Pacman DB and retry skipped it via --needed).
        state_dir = _resolve(root, "/var/lib/headless-phone")
        sys_marker = state_dir / SYSTEM_MIGRATED_MARKER
        if not sys_marker.is_file():
            phase_postinst_system(root)

    # Maintain /usr/local/lib/headless-<subsys> -> /usr/lib/headless-phone/<subsys> compat symlinks
    # BEFORE archiving recovery manifests so an interruption (e.g. ENOSPC) remains replayable.
    for subsys in RUNTIME_SUBSYSTEMS:
        fhs_dir = f"/usr/lib/headless-phone/{subsys}"
        if _resolve(root, fhs_dir).is_dir():
            _ensure_compat_symlink(root, f"/usr/local/lib/headless-{subsys}", fhs_dir)

    if migrating:
        # Archive legacy installed-system-manifest.json only after all cleanup & compat links succeed.
        state_dir = _resolve(root, "/var/lib/headless-phone")
        sys_marker = state_dir / SYSTEM_MIGRATED_MARKER
        for fname in ("installed-system-manifest.json", "installed-system-manifest.json.pre-pacman"):
            src = state_dir / fname
            if src.is_file():
                dst = state_dir / "installed-system-manifest.json.migrated-to-pacman"
                os.replace(src, dst)
        sys_marker.unlink(missing_ok=True)
        _fsync_dir(state_dir)

    return 0


def _clear_kernel_activation_marker(state_dir: pathlib.Path) -> None:
    marker = state_dir / KERNEL_ACTIVATION_PENDING_FILE
    if marker.exists() or marker.is_symlink():
        marker.unlink(missing_ok=True)
        _fsync_dir(state_dir)


def _is_chroot_env() -> bool:
    sdv = shutil.which("systemd-detect-virt")
    if not sdv:
        return False
    res = subprocess.run([sdv, "--chroot"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return res.returncode == 0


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


def _file_sha256_or_empty(path: pathlib.Path) -> tuple[str | None, str]:
    """Return (sha256_hex_or_empty, '') on success/missing, or (None, error) on read failure."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return ("", "")
    except OSError as exc:
        return (None, str(exc))
    if not os.path.isfile(path) or path.is_symlink():
        return (None, f"{path} is not a regular file (mode={oct(st.st_mode)})")
    try:
        return (_sha256_file(path), "")
    except OSError as exc:
        return (None, str(exc))


def phase_reconcile_kernel_activation(root: pathlib.Path, device: str) -> int:
    """Reconcile an interrupted kernel metapackage activation whose post_install hook never ran."""
    state_dir = _resolve(root, "/var/lib/headless-phone")
    marker = state_dir / KERNEL_ACTIVATION_PENDING_FILE
    if marker.is_symlink():
        print(
            f"{LOG_PREFIX} ERROR: refusing symlink activation marker at {marker}",
            file=sys.stderr,
        )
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
    if os.environ.get("HEADLESS_SKIP_BOOT_FLASH") == "1" or _is_chroot_env():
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
            rhs = raw_ln.split(":", 1)[1] if ":" in raw_ln else ""
            dep_tokens.extend(rhs.split())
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

    # Check whether a boot-ctl flash, rollback, or confirmed bootloader fallback ALREADY
    # mutated last-update.json or pending-update.json after this marker was created
    # (e.g., power died after boot-ctl flash succeeded and before the hook cleared the
    # marker, and the operator later ran boot-ctl rollback). Never replay activation over
    # a subsequent rollback or already-completed flash of this target kernel.
    last_upd_path = state_dir / "last-update.json"
    pend_upd_path = state_dir / "pending-update.json"
    cur_last_sha, last_sha_err = _file_sha256_or_empty(last_upd_path)
    cur_pend_sha, pend_sha_err = _file_sha256_or_empty(pend_upd_path)
    if cur_last_sha is None or cur_pend_sha is None:
        print(
            f"{LOG_PREFIX} ERROR: could not inspect boot-ctl journals ({last_sha_err or pend_sha_err}); "
            f"preserving {KERNEL_ACTIVATION_PENDING_FILE}",
            file=sys.stderr,
        )
        return 1

    last_obj: dict[str, object] | None = None
    pend_obj: dict[str, object] | None = None
    if cur_last_sha and cur_last_sha != raw_pre_last_sha:
        try:
            parsed_last = json.loads(last_upd_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(
                f"{LOG_PREFIX} ERROR: could not parse {last_upd_path} ({exc}); "
                f"preserving {KERNEL_ACTIVATION_PENDING_FILE}",
                file=sys.stderr,
            )
            return 1
        if not isinstance(parsed_last, dict):
            print(
                f"{LOG_PREFIX} ERROR: invalid JSON object in {last_upd_path}; "
                f"preserving {KERNEL_ACTIVATION_PENDING_FILE}",
                file=sys.stderr,
            )
            return 1
        last_obj = parsed_last

    if cur_pend_sha and cur_pend_sha != raw_pre_pend_sha:
        try:
            parsed_pend = json.loads(pend_upd_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(
                f"{LOG_PREFIX} ERROR: could not parse {pend_upd_path} ({exc}); "
                f"preserving {KERNEL_ACTIVATION_PENDING_FILE}",
                file=sys.stderr,
            )
            return 1
        if not isinstance(parsed_pend, dict):
            print(
                f"{LOG_PREFIX} ERROR: invalid JSON object in {pend_upd_path}; "
                f"preserving {KERNEL_ACTIVATION_PENDING_FILE}",
                file=sys.stderr,
            )
            return 1
        pend_obj = parsed_pend

    # Priority 1: Unresolved rollback or interrupted write/switch in EITHER journal takes
    # precedence over completed activation with state-specific recovery guidance.
    def _cur_boot_id() -> str | None:
        try:
            return (root / "proc" / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    allowed_parts = {"boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"}
    known_device_parts: dict[str, set[str]] = {
        "raven": {"boot", "vendor_boot", "dtbo"},
        "oriole": {"boot", "vendor_boot", "dtbo"},
        "pdx223": {"boot", "vendor_boot", "dtbo"},
        "rango": {"boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"},
        "flame": {"boot", "dtbo"},
        "xun": {"boot", "init_boot"},
    }

    def _trusted_required_parts() -> set[str] | None:
        conf: dict[str, str] = {}
        conf_p = _resolve(root, "/etc/headless-phone/device.conf")
        if conf_p.is_file() and not conf_p.is_symlink():
            try:
                for raw_ln in conf_p.read_text(encoding="utf-8").splitlines():
                    ln = raw_ln.strip()
                    if not ln or ln.startswith("#") or "=" not in ln:
                        continue
                    k, v = ln.split("=", 1)
                    k = k.strip()
                    v = v.strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                        v = v[1:-1]
                    conf[k] = v
            except (OSError, UnicodeDecodeError):
                conf = {}
        has_layout = any(
            k in conf for k in ("HAS_INIT_BOOT", "HAS_VENDOR_BOOT", "HAS_VENDOR_KERNEL_BOOT", "HAS_DTBO")
        )
        if has_layout:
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
        if device in known_device_parts:
            return set(known_device_parts[device])
        return None

    required_parts = _trusted_required_parts()

    def _load_expected_hashes(bdir_str: str) -> dict[str, str] | None:
        if not required_parts:
            return None
        bd = _resolve(root, bdir_str)
        mp = bd / "boot-manifest.json"
        sp = bd / "SHA256SUMS.txt"
        if mp.is_symlink() or not mp.is_file() or sp.is_symlink() or not sp.is_file():
            return None
        try:
            mobj = json.loads(mp.read_text(encoding="utf-8"))
            sums: dict[str, str] = {}
            for ln in sp.read_text(encoding="utf-8").splitlines():
                parts = ln.strip().split()
                if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                    sums[parts[1].lstrip("*")] = parts[0].lower()
            out: dict[str, str] = {}
            for ent in mobj.get("images") or []:
                if not isinstance(ent, dict):
                    return None
                part = ent.get("partition")
                fname = ent.get("file")
                if (
                    not isinstance(part, str)
                    or part not in allowed_parts
                    or part in out
                    or not isinstance(fname, str)
                    or fname not in sums
                ):
                    return None
                out[part] = sums[fname]
            return out if set(out.keys()) == required_parts else None
        except Exception:
            return None

    def _compare_identity(
        jobj: dict[str, object],
        kver_key: str,
        bdir_key: str,
        hashes_key: str,
        want_kver: str,
        want_bdir: str,
        exp_hashes: dict[str, str] | None,
    ) -> str:
        """Return 'match', 'mismatch', or 'indeterminate' without conflating malformed/unavailable evidence with mismatch."""
        if not required_parts:
            return "indeterminate"
        kver_present = kver_key in jobj
        bdir_present = bdir_key in jobj
        hashes_present = hashes_key in jobj

        r_kver = jobj.get(kver_key) if kver_present else None
        if kver_present:
            if not isinstance(r_kver, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", r_kver):
                return "indeterminate"

        r_bdir = jobj.get(bdir_key) if bdir_present else None
        if bdir_present:
            if (
                not isinstance(r_bdir, str)
                or not r_bdir.startswith("/")
                or r_bdir.startswith("//")
                or r_bdir == "/"
                or r_bdir != r_bdir.strip()
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F or not ch.isprintable() for ch in r_bdir)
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
                    or k not in allowed_parts
                    or not isinstance(v, str)
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", v)
                ):
                    return "indeterminate"
                norm[k] = v.lower()

        if norm is not None:
            if (
                set(norm.keys()) != required_parts
                or exp_hashes is None
                or set(exp_hashes.keys()) != required_parts
            ):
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
                    res_r = _resolve(root, r_bdir).resolve(strict=True)
                    res_w = _resolve(root, want_bdir).resolve(strict=True)
                    bdir_same = (res_r == res_w) if (res_r.is_dir() and res_w.is_dir()) else None
                except (OSError, RuntimeError):
                    bdir_same = None
        if (
            not kver_present
            or bdir_same is not True
            or norm is None
            or exp_hashes is None
            or set(exp_hashes.keys()) != required_parts
        ):
            return "indeterminate"
        return "match"

    if pend_obj is not None:
        p_status = str(pend_obj.get("status") or "")
        p_op = str(pend_obj.get("operation") or "")
        if p_op == "rollback":
            print(
                f"{LOG_PREFIX} ERROR: subsequent boot-ctl rollback journal (status={p_status!r}) "
                f"detected in pending-update.json; preserving {KERNEL_ACTIVATION_PENDING_FILE} and refusing "
                f"automatic activation of {ver_pkg}",
                file=sys.stderr,
            )
            return 1
        if p_status == "writing":
            print(
                f"{LOG_PREFIX} ERROR: interrupted boot-ctl A/B flash (status='writing') detected in "
                f"pending-update.json; preserving {KERNEL_ACTIVATION_PENDING_FILE}. Inspect 'sudo boot-ctl status' "
                f"and retry explicitly with 'sudo boot-ctl flash --slot-policy inactive-ab --boot-dir <dir>' "
                f"(pass '--allow-overwrite-android' only after 'boot-ctl status' confirms the inactive slot "
                f"is the incomplete target rather than stock Android), reboot once switched, then retry.",
                file=sys.stderr,
            )
            return 1
        if p_status == "switching":
            cur_bid = _cur_boot_id()
            p_bid = str(pend_obj.get("boot_id") or "").strip() or None
            if (not cur_bid) or (not p_bid) or (p_bid == cur_bid):
                print(
                    f"{LOG_PREFIX} ERROR: unconfirmed boot-ctl A/B slot switch from this boot session "
                    f"(status='switching') detected in pending-update.json; preserving "
                    f"{KERNEL_ACTIVATION_PENDING_FILE}. Reboot first to confirm on-disk slot state, then inspect "
                    f"'sudo boot-ctl status' (and run 'sudo boot-ctl cleanup' or 'sudo boot-ctl rollback' if needed).",
                    file=sys.stderr,
                )
            else:
                print(
                    f"{LOG_PREFIX} ERROR: unresolved boot-ctl A/B slot switch from a previous boot "
                    f"(status='switching') detected in pending-update.json; preserving "
                    f"{KERNEL_ACTIVATION_PENDING_FILE}. Inspect 'sudo boot-ctl status' and reconcile with "
                    f"'sudo boot-ctl cleanup' (or 'sudo boot-ctl rollback' if needed) before retrying.",
                    file=sys.stderr,
                )
            return 1
    if last_obj is not None:
        l_status = str(last_obj.get("status") or "")
        if l_status in ("writing", "writing-rollback"):
            print(
                f"{LOG_PREFIX} ERROR: subsequent unresolved boot-ctl journal (status={l_status!r}) "
                f"detected in last-update.json; preserving {KERNEL_ACTIVATION_PENDING_FILE} and refusing "
                f"automatic activation of {ver_pkg}",
                file=sys.stderr,
            )
            return 1

    exp_hashes = _load_expected_hashes(target_boot_dir)

    # Priority 2: Completed rollback / confirmed bootloader fallback, strictly distinguishing
    # matching, demonstrably different, and indeterminate identity.
    if last_obj is not None and str(last_obj.get("status") or "") == "rolled-back":
        l_pol = str(last_obj.get("policy") or "")
        if l_pol == "inactive-ab":
            rb_cmp = _compare_identity(
                last_obj, "to_kver", "boot_dir", "target_hashes", target_kver, target_boot_dir, exp_hashes
            )
            if rb_cmp == "match":
                _clear_kernel_activation_marker(state_dir)
                print(
                    f"{LOG_PREFIX} NOTE: subsequent boot-ctl rollback/fallback for {target_kver} detected in "
                    f"last-update.json; retiring {KERNEL_ACTIVATION_PENDING_FILE} without re-flashing {ver_pkg}",
                    file=sys.stderr,
                )
                return 0
            if rb_cmp == "indeterminate":
                print(
                    f"{LOG_PREFIX} ERROR: indeterminate inactive-ab rolled-back journal attribution in "
                    f"last-update.json; preserving {KERNEL_ACTIVATION_PENDING_FILE} and refusing "
                    f"automatic activation of {ver_pkg}",
                    file=sys.stderr,
                )
                return 1
            # rb_cmp == "mismatch": demonstrably different earlier kernel/payload fallback — proceed to activate target_kver.
        elif l_pol == "same-slot":
            rb_src: dict[str, object] = last_obj
            rb_kkey, rb_bkey, rb_hkey = "rolled_back_kver", "rolled_back_boot_dir", "rolled_back_target_hashes"
            if not (isinstance(last_obj.get(rb_kkey), str) and last_obj.get(rb_kkey) and isinstance(last_obj.get(rb_bkey), str) and last_obj.get(rb_bkey)):
                bid = last_obj.get("backup_id")
                if isinstance(bid, str) and re.fullmatch(r"[A-Za-z0-9._+-]+", bid):
                    bm_p = state_dir / "backups" / bid / "backup-meta.json"
                    if bm_p.is_file() and not bm_p.is_symlink():
                        try:
                            bm = json.loads(bm_p.read_text(encoding="utf-8"))
                            if isinstance(bm, dict):
                                rb_src = bm
                                rb_kkey, rb_bkey, rb_hkey = "to_kver", "boot_dir", "target_hashes"
                        except Exception:
                            pass
            rb_cmp = _compare_identity(
                rb_src, rb_kkey, rb_bkey, rb_hkey, target_kver, target_boot_dir, exp_hashes
            )
            if rb_cmp == "match":
                _clear_kernel_activation_marker(state_dir)
                print(
                    f"{LOG_PREFIX} NOTE: subsequent same-slot boot-ctl rollback for {target_kver} detected in "
                    f"last-update.json; retiring {KERNEL_ACTIVATION_PENDING_FILE} without re-flashing {ver_pkg}",
                    file=sys.stderr,
                )
                return 0
            print(
                f"{LOG_PREFIX} ERROR: subsequent same-slot rolled-back journal in last-update.json could not be "
                f"unambiguously attributed to {target_kver} ({target_boot_dir}) (attribution={rb_cmp}); preserving "
                f"{KERNEL_ACTIVATION_PENDING_FILE} and refusing automatic activation of {ver_pkg}",
                file=sys.stderr,
            )
            return 1
        else:
            print(
                f"{LOG_PREFIX} ERROR: unrecognized rolled-back journal policy {l_pol!r} in last-update.json; "
                f"preserving {KERNEL_ACTIVATION_PENDING_FILE} and refusing automatic activation of {ver_pkg}",
                file=sys.stderr,
            )
            return 1

    # Priority 3: Target kernel was already activated with exact kver + boot_dir + payload hashes;
    # fail closed on indeterminate identity rather than claiming activation or blindly re-flashing.
    if last_obj is not None and str(last_obj.get("status") or "") in ("flashed", "switched"):
        act_cmp = _compare_identity(
            last_obj, "to_kver", "boot_dir", "target_hashes", target_kver, target_boot_dir, exp_hashes
        )
        if act_cmp == "match":
            _clear_kernel_activation_marker(state_dir)
            print(
                f"{LOG_PREFIX} NOTE: {ver_pkg} ({target_kver}) was already activated in last-update.json "
                f"(status={last_obj.get('status')}); retiring {KERNEL_ACTIVATION_PENDING_FILE}",
                file=sys.stderr,
            )
            return 0
        if act_cmp == "indeterminate":
            print(
                f"{LOG_PREFIX} ERROR: indeterminate activation journal identity in last-update.json for "
                f"{target_kver} ({target_boot_dir}); preserving {KERNEL_ACTIVATION_PENDING_FILE} and refusing "
                f"automatic activation of {ver_pkg}",
                file=sys.stderr,
            )
            return 1
    if pend_obj is not None and str(pend_obj.get("status") or "") == "switched":
        act_cmp = _compare_identity(
            pend_obj, "to_kver", "boot_dir", "target_hashes", target_kver, target_boot_dir, exp_hashes
        )
        if act_cmp == "match":
            _clear_kernel_activation_marker(state_dir)
            print(
                f"{LOG_PREFIX} NOTE: {ver_pkg} ({target_kver}) already completed slot switch in pending-update.json; "
                f"retiring {KERNEL_ACTIVATION_PENDING_FILE}",
                file=sys.stderr,
            )
            return 0
        if act_cmp == "indeterminate":
            print(
                f"{LOG_PREFIX} ERROR: indeterminate pending switch journal identity in pending-update.json for "
                f"{target_kver} ({target_boot_dir}); preserving {KERNEL_ACTIVATION_PENDING_FILE} and refusing "
                f"automatic activation of {ver_pkg}",
                file=sys.stderr,
            )
            return 1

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
    parser.add_argument("--device", default="", help="Device codename (for device phases)")
    parser.add_argument("--overwrite-file", type=pathlib.Path, default=None, help="File to write --overwrite paths during pre-migrate")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if args.phase == "pre-migrate":
        return phase_pre_migrate(root, overwrite_file=args.overwrite_file)
    if args.phase == "rollback-pre-migrate":
        return phase_rollback_pre_migrate(root)
    if args.phase == "postinst-system":
        return phase_postinst_system(root)
    if args.phase == "postinst-device":
        return phase_postinst_device(root, args.device)
    if args.phase == "reconcile-kernel-activation":
        return phase_reconcile_kernel_activation(root, args.device)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
