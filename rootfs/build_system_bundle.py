#!/usr/bin/env python3
"""Build a headless-phone-system-<device>.tar.zst archive and Schema v1/v2 manifest.

Packages the managed overlay tree (`rootfs/overlay/`), device-generated
`/etc/headless-phone/*` and `/etc/modprobe.d/90-headless-vendor-fw.conf`,
compiled pure-bionic workers/shims, and canonical symlinks into a tiny
deterministic `.tar.zst` archive, enforcing the canonical managed-path policy.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
from typing import Any, Mapping, Sequence


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

SYSTEM_ALLOWLIST_PREFIXES: tuple[str, ...] = (
    "/usr/local/bin/",
    "/usr/local/sbin/",
    "/usr/local/lib/",
    "/etc/headless-phone/",
    "/etc/systemd/system/",
    "/etc/systemd/system.conf.d/",
    "/etc/systemd/network/",
    "/etc/udev/rules.d/",
    "/etc/sysctl.d/",
    "/etc/tmpfiles.d/",
    "/etc/modules-load.d/",
    "/etc/modprobe.d/",
    "/etc/ssh/sshd_config.d/",
    "/etc/cloud/cloud.cfg.d/",
)

SYSTEM_DENYLIST_EXACT: frozenset[str] = frozenset(
    {
        "/etc/hostname",
        "/etc/hosts",
        "/etc/machine-id",
        "/etc/resolv.conf",
        "/etc/fstab",
        "/etc/passwd",
        "/etc/shadow",
        "/etc/group",
        "/etc/gshadow",
        "/etc/sudoers",
        "/etc/headless-phone/charge-limit.conf",
        "/etc/headless-phone/brownout-guard.conf",
        "/etc/headless-phone/display.conf",
        "/etc/headless-phone/update.conf",
        "/etc/headless-phone/factory-user",
        "/etc/headless-phone/distro",
        "/etc/headless-phone/wifi-ap-wpa.conf",
        "/etc/ssh/sshd_config.d/00-headless-factory-lock-fail.conf",
        "/etc/systemd/network/05-headless-wifi-ap.network",
        "/etc/systemd/system/headless-wifi-ap.service",
    }
)

SYSTEM_DENYLIST_PREFIXES: tuple[str, ...] = (
    "/home/",
    "/root/",
    "/var/lib/docker/",
    "/var/lib/cloud/",
    "/var/lib/headless-phone/",
    "/etc/netplan/",
    "/etc/NetworkManager/system-connections/",
    "/etc/sddm.conf.d/",
    "/etc/systemd/system/kde-desktop-",
    "/etc/systemd/system/t3os-",
    "/etc/ssh/ssh_host_",
    "/etc/systemd/system/frigate-",
    "/etc/systemd/system/headless-frigate-",
    "/etc/sudoers.d/",
)

UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]*\.(service|timer|socket|path|target)$")


class UpdateError(RuntimeError):
    """Fail-closed error raised during managed-path or manifest validation."""


def validate_managed_path(path_str: str) -> tuple[bool, str]:
    """Validate an absolute POSIX target path against strict allowlist, denylist, and traversal rules."""
    if not isinstance(path_str, str) or not path_str.startswith("/"):
        return False, f"path must be an absolute POSIX path: {path_str!r}"
    if "\x00" in path_str or "\\" in path_str or "//" in path_str or path_str.endswith("/"):
        return False, f"non-canonical or unsafe path: {path_str!r}"
    parts = path_str.lstrip("/").split("/")
    if not parts or any(p in ("", ".", "..") for p in parts):
        return False, f"path traversal component in {path_str!r}"

    if path_str in SYSTEM_DENYLIST_EXACT:
        return False, f"path {path_str!r} is protected by denylist"
    for deny_pref in SYSTEM_DENYLIST_PREFIXES:
        if path_str.startswith(deny_pref) or path_str == deny_pref.rstrip("/"):
            return False, f"path {path_str!r} is protected by denylist prefix {deny_pref!r}"

    if not any(path_str.startswith(allow_pref) for allow_pref in SYSTEM_ALLOWLIST_PREFIXES):
        return False, f"path {path_str!r} is outside managed system allowlist"

    return True, "ok"


def _validate_unit_list(raw_list: Any, field_name: str) -> list[str]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        raise UpdateError(f"{field_name} in system-manifest.json must be a list")
    out: list[str] = []
    for item in raw_list:
        if not isinstance(item, str) or not UNIT_NAME_RE.fullmatch(item):
            raise UpdateError(f"invalid systemd unit name {item!r} in {field_name}")
        if item not in out:
            out.append(item)
    return out


DEFAULT_ENABLED_SERVICES: tuple[str, ...] = (
    "firstboot-setup.service",
    "mount-vendor.service",
    "mark-boot-ok.service",
    "usb-role.service",
    "charge-limit.service",
    "brownout-guard.service",
    "apt-repo-sync.service",
)

DEFAULT_LIVE_RESTART_SERVICES: tuple[str, ...] = (
    "systemd-journald.service",
    "charge-limit.service",
    "brownout-guard.service",
    "apt-repo-sync.service",
)

DEFAULT_RENAMED_SERVICES: dict[str, str] = {
    "headless-firstboot.service": "firstboot-setup.service",
    "headless-mount-vendor.service": "mount-vendor.service",
    "headless-mark-boot-ok.service": "mark-boot-ok.service",
    "headless-usb-role.service": "usb-role.service",
    "headless-charge-limit.service": "charge-limit.service",
    "headless-brownout-guard.service": "brownout-guard.service",
    "headless-bt.service": "bt-init.service",
    "headless-display-off@.service": "display-off@.service",
}

MANAGED_SYMLINKS: tuple[tuple[str, str], ...] = (
    ("/usr/local/bin/cloud-init", "/usr/local/sbin/cloud-init-lite"),
)


def _canonical_mode(abs_posix_path: str) -> int:
    if abs_posix_path.startswith("/usr/local/bin/") or abs_posix_path.startswith("/usr/local/sbin/"):
        return 0o755
    if abs_posix_path.startswith("/usr/local/lib/headless-"):
        return 0o755
    return 0o644


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _collect_staged_files(
    *,
    overlay_dir: pathlib.Path,
    conf_stage: pathlib.Path,
    distro: str = "debian",
    extra_overlay_dirs: Sequence[pathlib.Path] = (),
    tpu_stage: pathlib.Path | None = None,
    lm_stage: pathlib.Path | None = None,
    vpu_stage: pathlib.Path | None = None,
    gxp_stage: pathlib.Path | None = None,
    camera_stage: pathlib.Path | None = None,
    gpu_stage: pathlib.Path | None = None,
    sensors_stage: pathlib.Path | None = None,
    gnss_stage: pathlib.Path | None = None,
) -> dict[str, tuple[bytes, int]]:
    """Return {abs_posix_path: (content_bytes, mode)} for all regular managed files."""
    files: dict[str, tuple[bytes, int]] = {}

    if distro not in ("debian", "arch"):
        raise ValueError(f"unsupported distro: {distro!r}")
    # Apply the same precedence as image construction. Only additional overlays
    # may contain unmanaged data such as UCM, zram and NetworkManager settings.
    for index, tree in enumerate((overlay_dir, *extra_overlay_dirs)):
        if not tree.is_dir():
            raise RuntimeError(f"overlay directory missing: {tree}")
        for src in sorted(tree.rglob("*")):
            rel_parts = src.relative_to(tree).parts
            if "__pycache__" in rel_parts or src.suffix == ".pyc":
                continue
            if src.is_dir() and not src.is_symlink():
                continue
            abs_path = "/" + "/".join(rel_parts)
            ok, reason = validate_managed_path(abs_path)
            if not ok:
                if index == 0:
                    raise RuntimeError(f"overlay path violates os-upgrade policy: {abs_path} ({reason})")
                print(f"[build-system-bundle] rootfs only: {abs_path} ({reason})", file=sys.stderr)
                continue
            if src.is_symlink() or not src.is_file():
                raise RuntimeError(f"unexpected symlink or special file in overlay tree: {src}")
            if distro == "arch" and (
                abs_path.startswith("/etc/headless-phone/apt/")
                or abs_path in ("/etc/systemd/system/apt-repo-sync.service", "/usr/local/sbin/apt-repo-sync")
            ):
                continue
            files[abs_path] = (src.read_bytes(), _canonical_mode(abs_path))

    # Required device-generated config files from CONF_STAGE.
    for fname, dest in (
        ("device", "/etc/headless-phone/device"),
        ("device.conf", "/etc/headless-phone/device.conf"),
        ("bootctrl.conf", "/etc/headless-phone/bootctrl.conf"),
        ("vendor.conf", "/etc/headless-phone/vendor.conf"),
    ):
        src = conf_stage / fname
        if not src.is_file():
            raise RuntimeError(f"required staged config file missing: {src}")
        files[dest] = (src.read_bytes(), 0o644)

    modprobe_src = conf_stage / "90-headless-vendor-fw.conf"
    if modprobe_src.is_file():
        files["/etc/modprobe.d/90-headless-vendor-fw.conf"] = (modprobe_src.read_bytes(), 0o644)

    runtime_specs: list[tuple[pathlib.Path | None, list[tuple[str, str]]]] = [
        (
            tpu_stage,
            [
                ("headless-tpu-worker", "/usr/local/lib/headless-tpu/headless-tpu-worker"),
                ("shim/libedgetpu_client.google.so", "/usr/local/lib/headless-tpu/shim/libedgetpu_client.google.so"),
                ("shim/libmetrics_logger.so", "/usr/local/lib/headless-tpu/shim/libmetrics_logger.so"),
                ("shim/liblog.so", "/usr/local/lib/headless-tpu/shim/liblog.so"),
            ],
        ),
        (
            lm_stage,
            [
                ("headless-lm-worker", "/usr/local/lib/headless-lm/headless-lm-worker"),
                ("shim/libedgetpu_client.google.so", "/usr/local/lib/headless-lm/shim/libedgetpu_client.google.so"),
                ("shim/libbinder_ndk.so", "/usr/local/lib/headless-lm/shim/libbinder_ndk.so"),
                ("shim/libandroid.so", "/usr/local/lib/headless-lm/shim/libandroid.so"),
                ("shim/libnativewindow.so", "/usr/local/lib/headless-lm/shim/libnativewindow.so"),
                ("shim/libEGL.so", "/usr/local/lib/headless-lm/shim/libEGL.so"),
                ("shim/libGLESv2.so", "/usr/local/lib/headless-lm/shim/libGLESv2.so"),
                ("shim/libGLESv3.so", "/usr/local/lib/headless-lm/shim/libGLESv3.so"),
                ("shim/liblog.so", "/usr/local/lib/headless-lm/shim/liblog.so"),
                ("shim/libmetrics_logger.so", "/usr/local/lib/headless-lm/shim/libmetrics_logger.so"),
            ],
        ),
        (
            vpu_stage,
            [
                ("headless-vpu-worker", "/usr/local/lib/headless-vpu/headless-vpu-worker"),
            ],
        ),
        (
            gxp_stage,
            [
                ("headless-gxp-worker", "/usr/local/lib/headless-gxp/headless-gxp-worker"),
                ("shim/libheadless_gxp_props.so", "/usr/local/lib/headless-gxp/shim/libheadless_gxp_props.so"),
                ("shim/gxp_metrics_logger.so", "/usr/local/lib/headless-gxp/shim/gxp_metrics_logger.so"),
            ],
        ),
        (
            camera_stage,
            [
                ("headless-camera-worker", "/usr/local/lib/headless-camera/headless-camera-worker"),
                ("shim/usf_spectral_api.so", "/usr/local/lib/headless-camera/shim/usf_spectral_api.so"),
                ("shim/libheadless_catpipe_shim.so", "/usr/local/lib/headless-camera/shim/libheadless_catpipe_shim.so"),
            ],
        ),
        (
            gpu_stage,
            [
                ("headless-gpu-worker", "/usr/local/lib/headless-gpu/headless-gpu-worker"),
            ],
        ),
        (
            sensors_stage,
            [
                ("headless-sensors-worker", "/usr/local/lib/headless-sensors/headless-sensors-worker"),
                ("shim/libheadless_nobinder.so", "/usr/local/lib/headless-sensors/shim/libheadless_nobinder.so"),
            ],
        ),
        (
            gnss_stage,
            [
                ("shim/libheadless_gnss_stubs.so", "/usr/local/lib/headless-gnss/shim/libheadless_gnss_stubs.so"),
                (
                    "shim/libcom.android.tethering.connectivity_native.so",
                    "/usr/local/lib/headless-gnss/shim/libcom.android.tethering.connectivity_native.so",
                ),
                ("shim/libcustomgnss.so", "/usr/local/lib/headless-gnss/shim/libcustomgnss.so"),
                ("shim/libsitril-gps.so", "/usr/local/lib/headless-gnss/shim/libsitril-gps.so"),
            ],
        ),
    ]

    for stage_dir, entries in runtime_specs:
        if stage_dir is None:
            continue
        for rel_src, dest in entries:
            src = stage_dir / pathlib.PurePosixPath(rel_src)
            if not src.is_file():
                raise RuntimeError(f"expected built runtime artifact missing: {src}")
            files[dest] = (src.read_bytes(), 0o755)

    return files


def build_system_bundle(
    *,
    device: str,
    version: str,
    git_sha: str,
    overlay_dir: pathlib.Path,
    conf_stage: pathlib.Path,
    distro: str = "debian",
    extra_overlay_dirs: Sequence[pathlib.Path] = (),
    output_tar: pathlib.Path,
    output_manifest: pathlib.Path | None = None,
    tpu_stage: pathlib.Path | None = None,
    lm_stage: pathlib.Path | None = None,
    vpu_stage: pathlib.Path | None = None,
    gxp_stage: pathlib.Path | None = None,
    camera_stage: pathlib.Path | None = None,
    gpu_stage: pathlib.Path | None = None,
    sensors_stage: pathlib.Path | None = None,
    gnss_stage: pathlib.Path | None = None,
    default_enabled_services: Sequence[str] = DEFAULT_ENABLED_SERVICES,
    extra_enabled_services: Sequence[str] = (),
    live_restart_services: Sequence[str] = DEFAULT_LIVE_RESTART_SERVICES,
    renamed_services: Mapping[str, str] = DEFAULT_RENAMED_SERVICES,
    built_at: str | None = None,
) -> dict[str, Any]:
    """Assemble Schema v1 (Debian) / v2 (Arch) `system-manifest.json` and `.tar.zst` bundle."""
    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        raise RuntimeError("zstd binary is required to compress headless-phone-system bundle")

    zstd_level_raw = os.environ.get("HEADLESS_ZSTD_LEVEL", "19").strip() or "19"
    if not (zstd_level_raw.isascii() and zstd_level_raw.isdigit()) or not (1 <= int(zstd_level_raw) <= 19):
        raise ValueError(f"invalid HEADLESS_ZSTD_LEVEL: {zstd_level_raw!r} (expected integer 1..19)")
    zstd_level = str(int(zstd_level_raw))
    zstd_threads_raw = os.environ.get("HEADLESS_ZSTD_THREADS", "0").strip() or "0"
    if not (zstd_threads_raw.isascii() and zstd_threads_raw.isdigit()):
        raise ValueError(f"invalid HEADLESS_ZSTD_THREADS: {zstd_threads_raw!r} (expected non-negative integer)")
    zstd_threads = str(int(zstd_threads_raw))

    files_map = _collect_staged_files(
        overlay_dir=overlay_dir,
        distro=distro,
        extra_overlay_dirs=extra_overlay_dirs,
        conf_stage=conf_stage,
        tpu_stage=tpu_stage,
        lm_stage=lm_stage,
        vpu_stage=vpu_stage,
        gxp_stage=gxp_stage,
        camera_stage=camera_stage,
        gpu_stage=gpu_stage,
        sensors_stage=sensors_stage,
        gnss_stage=gnss_stage,
    )

    manifest_entries: list[dict[str, Any]] = []
    sha_lines: list[tuple[str, str]] = []

    for abs_path in sorted(files_map):
        ok, reason = validate_managed_path(abs_path)
        if not ok:
            raise RuntimeError(f"overlay path violates os-upgrade policy: {abs_path} ({reason})")
        data, mode = files_map[abs_path]
        digest = _sha256_bytes(data)
        manifest_entries.append(
            {
                "path": abs_path,
                "type": "file",
                "mode": f"{mode:04o}",
                "sha256": digest,
                "size": len(data),
                "conffile": abs_path.startswith("/etc/"),
            }
        )
        sha_lines.append((f"payload/{abs_path.lstrip('/')}", digest))

    for link_path, target in sorted(MANAGED_SYMLINKS):
        ok_l, reason_l = validate_managed_path(link_path)
        if not ok_l:
            raise RuntimeError(f"symlink path violates os-upgrade policy: {link_path} ({reason_l})")
        ok_t, reason_t = validate_managed_path(target)
        if not ok_t:
            raise RuntimeError(f"symlink target violates os-upgrade policy: {target} ({reason_t})")
        if link_path in files_map:
            raise RuntimeError(f"symlink path collides with regular file: {link_path}")
        if target not in files_map:
            raise RuntimeError(f"symlink target missing from staged bundle: {link_path} -> {target}")
        manifest_entries.append(
            {
                "path": link_path,
                "type": "symlink",
                "target": target,
            }
        )

    default_enabled_services = [
        *default_enabled_services,
        *sorted(set(extra_enabled_services) - set(default_enabled_services)),
    ]
    if distro == "arch":
        default_enabled_services = [
            "pacman-repo-sync.service" if s == "apt-repo-sync.service" else s
            for s in default_enabled_services
        ]
        live_restart_services = [
            "pacman-repo-sync.service" if s == "apt-repo-sync.service" else s
            for s in live_restart_services
        ]
    _validate_unit_list(default_enabled_services, "default_enabled_services")

    ts = built_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Arch system bundles emit schema_version=2 so legacy Debian updaters (which only
    # accept schema_version=1 and ignore the distro key) fail closed on Arch bundles.
    schema_version = 2 if distro == "arch" else 1
    manifest: dict[str, Any] = {
        "schema_version": schema_version,
        "device": device,
        "distro": distro,
        "version": version,
        "git_sha": git_sha,
        "built_at": ts,
        "payload_prefix": "payload",
        "files": manifest_entries,
        "default_enabled_services": list(default_enabled_services),
        "live_restart_services": list(live_restart_services),
        "renamed_services": dict(renamed_services),
    }

    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=False) + "\n").encode("utf-8")
    all_sums = [("system-manifest.json", _sha256_bytes(manifest_bytes)), *sha_lines]
    all_sums.sort(key=lambda pair: pair[0])
    sums_bytes = "".join(f"{digest}  {rel}\n" for rel, digest in all_sums).encode("utf-8")

    # Build deterministic uncompressed tar in memory, then compress with zstd.
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        def _add_bytes(arcname: str, payload: bytes, mode: int) -> None:
            ti = tarfile.TarInfo(name=arcname)
            ti.size = len(payload)
            ti.mode = mode
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            ti.mtime = 0
            tf.addfile(ti, io.BytesIO(payload))

        _add_bytes("SHA256SUMS.txt", sums_bytes, 0o644)
        _add_bytes("system-manifest.json", manifest_bytes, 0o644)
        for abs_path in sorted(files_map):
            data, mode = files_map[abs_path]
            _add_bytes(f"payload/{abs_path.lstrip('/')}", data, mode)

    output_tar.parent.mkdir(parents=True, exist_ok=True)
    tmp_tar = output_tar.parent / f".{output_tar.name}.tmp"
    try:
        proc = subprocess.run(
            [zstd_bin, "-q", f"-{zstd_level}", f"-T{zstd_threads}", "-f", "-o", str(tmp_tar)],
            input=tar_buf.getvalue(),
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"zstd compression failed (rc={proc.returncode}): {err}")
        tmp_tar.replace(output_tar)
    finally:
        tmp_tar.unlink(missing_ok=True)

    if output_manifest is not None:
        output_manifest.parent.mkdir(parents=True, exist_ok=True)
        installed_manifest = dict(manifest)
        installed_manifest.pop("payload_prefix", None)
        installed_manifest["pending_sysctl_reload"] = False
        output_manifest.write_text(
            json.dumps(installed_manifest, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    return manifest


def _default_git_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError:
        pass
    return "local"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Package headless-phone-system-<device>.tar.zst and Schema v1/v2 manifest."
    )
    parser.add_argument("--device", required=True)
    parser.add_argument("--distro", choices=("debian", "arch"), default="debian")
    parser.add_argument("--extra-overlay-dir", type=pathlib.Path, action="append", default=[],
                        help="Add managed files from another overlay (repeatable, last wins)")
    parser.add_argument("--enable-service", action="append", default=[], metavar="UNIT",
                        help="Also enable this unit on update, e.g. one from a device overlay (repeatable)")
    parser.add_argument("--version", default="")
    parser.add_argument("--git-sha", default="")
    parser.add_argument("--overlay-dir", type=pathlib.Path, default=REPO_ROOT / "rootfs" / "overlay")
    parser.add_argument("--conf-stage", required=True, type=pathlib.Path)
    parser.add_argument("--tpu-stage", type=pathlib.Path, default=None)
    parser.add_argument("--lm-stage", type=pathlib.Path, default=None)
    parser.add_argument("--vpu-stage", type=pathlib.Path, default=None)
    parser.add_argument("--gxp-stage", type=pathlib.Path, default=None)
    parser.add_argument("--camera-stage", type=pathlib.Path, default=None)
    parser.add_argument("--gpu-stage", type=pathlib.Path, default=None)
    parser.add_argument("--sensors-stage", type=pathlib.Path, default=None)
    parser.add_argument("--gnss-stage", type=pathlib.Path, default=None)
    parser.add_argument("--output-tar", required=True, type=pathlib.Path)
    parser.add_argument("--output-manifest", type=pathlib.Path, default=None)

    args = parser.parse_args(argv)
    git_sha = args.git_sha.strip() or _default_git_sha()
    version = args.version.strip() or (f"git-{git_sha[:12]}" if git_sha != "local" else "local")

    manifest = build_system_bundle(
        device=args.device,
        distro=args.distro,
        extra_overlay_dirs=args.extra_overlay_dir,
        extra_enabled_services=args.enable_service,
        version=version,
        git_sha=git_sha,
        overlay_dir=args.overlay_dir,
        conf_stage=args.conf_stage,
        output_tar=args.output_tar,
        output_manifest=args.output_manifest,
        tpu_stage=args.tpu_stage,
        lm_stage=args.lm_stage,
        vpu_stage=args.vpu_stage,
        gxp_stage=args.gxp_stage,
        camera_stage=args.camera_stage,
        gpu_stage=args.gpu_stage,
        sensors_stage=args.sensors_stage,
        gnss_stage=args.gnss_stage,
    )
    print(
        f"[build-system-bundle] wrote {args.output_tar} "
        f"(device={manifest['device']}, version={manifest['version']}, entries={len(manifest['files'])})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
