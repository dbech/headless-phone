#!/usr/bin/env python3
"""Google Tensor Edge TPU (Abrolhos / GS101) runtime, compiler, and inference CLI.

Runs standard INT8 TensorFlow Lite models directly on the Pixel 6 / 6 Pro
Google Tensor Edge TPU (`/dev/abrolhos`) under vanilla Debian arm64 Linux —
with zero Android init, zero Binder/servicemanager, and zero proprietary binary
redistribution.

At runtime (`setup`), extracts only the 4 read-only bionic runtime files
(`linker64`, `libc.so`, `libm.so`, `libdl.so`) from the phone's own read-only
`super` partition (`system_<slot>` -> `com.android.runtime.apex`) into an
atomically published generation directory under `/run/headless-tpu/bionic`,
then immediately tears down all temporary device-mapper and loop mounts.

Subcommands:
  setup       Prepare ephemeral /run/headless-tpu/bionic runtime from super (idempotent).
  teardown    Remove /run/headless-tpu ephemeral runtime and cache.
  status      Report Edge TPU hardware/sysfs counters and runtime readiness.
  strip-ssd   Strip trailing CPU TFLite_Detection_PostProcess + DEQUANTIZE ops
              from SSD object-detection models (e.g. Frigate MobileDet COCO) so
              the full network compiles 100% natively onto the Edge TPU.
  compile     Compile an INT8 .tflite model to a cached Abrolhos .dgc binary.
  infer       Run single or benchmarked inference on a .tflite or .dgc model.
  serve       Start persistent stdin/stdout binary-frame inference worker
              (ideal for Frigate NVR custom detectors, ~3.3 ms/frame).
  detect-ssd  Run end-to-end SSD object detection + CPU box decoding & NMS on
              an image or raw RGB tensor.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import importlib.util
import json
import math
import os
import pathlib
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running unit tests
    fcntl = None  # type: ignore[assignment]

DEFAULT_RUNTIME_DIR = pathlib.Path("/run/headless-tpu")
DEFAULT_LIB_DIR = pathlib.Path("/usr/local/lib/headless-tpu")
DEFAULT_VENDOR_DIR = pathlib.Path("/vendor/lib64")
DEFAULT_SYSFS_TPU = pathlib.Path("/sys/devices/platform/1ce00000.abrolhos")
DEFAULT_DEV_TPU = pathlib.Path("/dev/abrolhos")
DEFAULT_CHIP_TYPE = 5      # Abrolhos / Google Tensor G1
DEFAULT_POWER_STATE = 6    # High DVFS state (~3.7 ms MobileDet COCO)

BIONIC_FILES: tuple[tuple[str, str, int], ...] = (
    ("bin/linker64", "linker64", 0o755),
    ("lib64/bionic/libc.so", "libc.so", 0o644),
    ("lib64/bionic/libm.so", "libm.so", 0o644),
    ("lib64/bionic/libdl.so", "libdl.so", 0o644),
)
BIONIC_FILE_NAMES: frozenset[str] = frozenset(dst_name for _, dst_name, _ in BIONIC_FILES)
RUNTIME_MARKER_FILE = ".headless-tpu-runtime"
RUNTIME_MARKER_CONTENT = "headless-tpu-runtime-v1\n"
CACHE_MARKER_FILE = ".headless-tpu-cache"
CACHE_MARKER_CONTENT = "headless-tpu-cache-v1\n"
STAGE_MARKER_FILE = ".headless-tpu-stage"
STAGE_MARKER_CONTENT = "headless-tpu-stage-v1\n"
STAGE_DM_NAME_FILE = ".dm-name"
DM_NAME_PREFIX = "headless-tpu-sys-"
_GEN_DIR_RE = re.compile(r"^\.bionic\.[0-9]+\.[0-9]+$")
_GEN_LINK_RE = re.compile(r"^\.bionic-link\.[0-9]+\.[0-9]+$")
_PROC_MOUNT_OCTAL_RE = re.compile(r"\\([0-7]{3})")

TFLITE_BUILTIN_DEQUANTIZE = 6
TFLITE_BUILTIN_CUSTOM = 32
POSTPROCESS_CUSTOM_CODE = "TFLite_Detection_PostProcess"

TFLITE_DTYPE_NAMES: dict[int, str] = {
    0: "float32",
    1: "float16",
    2: "int32",
    3: "uint8",
    4: "int64",
    5: "string",
    6: "bool",
    7: "int16",
    8: "complex64",
    9: "int8",
}

# FlexBuffers value types (flatbuffers/flexbuffers.h)
_FBT_NULL = 0
_FBT_INT = 1
_FBT_UINT = 2
_FBT_FLOAT = 3
_FBT_KEY = 4
_FBT_STRING = 5
_FBT_INDIRECT_INT = 6
_FBT_INDIRECT_UINT = 7
_FBT_INDIRECT_FLOAT = 8
_FBT_MAP = 9
_FBT_BOOL = 26


# ---------------------------------------------------------------------------
# Import verified LP metadata parser from headless-mount-vendor.py
# ---------------------------------------------------------------------------


def _load_vendor_lp_module() -> Any:
    """Load headless-mount-vendor.py without duplicating LP verification logic."""
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent / "sbin" / "headless-mount-vendor.py",
        pathlib.Path("/usr/local/sbin/headless-mount-vendor.py"),
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("headless_mount_vendor", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate headless-mount-vendor.py for LP super metadata parsing")


def _require_root(action: str) -> None:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        raise PermissionError(
            f"'{action}' requires root privileges (for unshare -m / mount / /dev/abrolhos); "
            f"re-run with sudo"
        )


@contextlib.contextmanager
def _runtime_lock(runtime_dir: pathlib.Path) -> Iterator[None]:
    """Serialize setup/teardown mutations under an exclusive advisory flock."""
    runtime_dir.mkdir(parents=True, exist_ok=True)
    lock_path = runtime_dir / ".lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Ephemeral read-only bionic runtime extraction from super -> system_<slot>
# ---------------------------------------------------------------------------


def is_runtime_ready(runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR) -> bool:
    bionic_dir = runtime_dir / "bionic"
    if not bionic_dir.is_dir():
        return False
    for _, dst_name, _ in BIONIC_FILES:
        f = bionic_dir / dst_name
        try:
            st = f.stat()
        except OSError:
            return False
        if not f.is_file() or st.st_size <= 0:
            return False
    return True


def resolve_system_extents(
    vendor_mod: Any,
    super_dev: pathlib.Path,
    preferred_suffix: str | None,
) -> tuple[str, list[tuple[int, int, int]]]:
    """Resolve validated `system_<slot>` LP extents, with cross-slot fallback."""
    primary_slot = 1 if preferred_suffix == "_b" else 0
    slot_order = [
        (primary_slot, "_b" if primary_slot == 1 else "_a"),
        (1 - primary_slot, "_b" if (1 - primary_slot) == 1 else "_a"),
    ]
    errors: list[str] = []
    for idx, (slot_idx, slot_sfx) in enumerate(slot_order):
        try:
            parts = vendor_mod.parse_lp_slot_with_backup(super_dev, slot_idx)
        except (ValueError, OSError) as exc:
            errors.append(f"slot {slot_idx}: {exc}")
            continue
        for cand in (f"system{slot_sfx}", "system"):
            if cand in parts and parts[cand]:
                if idx > 0:
                    print(
                        f"[headless-tpu] note: active slot {primary_slot} has no populated system "
                        f"partition; falling back to metadata slot {slot_idx} ({cand})",
                        file=sys.stderr,
                    )
                return cand, parts[cand]
    detail = f" ({'; '.join(errors)})" if errors else ""
    raise RuntimeError(f"no valid populated system logical partition in {super_dev}{detail}")


def _mount_readonly(src: pathlib.Path, target: pathlib.Path, *, loop: bool = False) -> None:
    """Mount an ext4/erofs image strictly read-only (with norecovery/noload fallback)."""
    base_opts = ["ro", "loop"] if loop else ["ro"]
    attempts = [
        base_opts + ["norecovery"],
        base_opts + ["noload"],
        base_opts,
    ]
    last_err = ""
    for opts in attempts:
        res = subprocess.run(
            ["mount", "-o", ",".join(opts), str(src), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return
        last_err = (res.stderr or res.stdout).strip()
    raise RuntimeError(f"failed to mount {src} read-only at {target}: {last_err}")


def _decode_proc_mount_path(raw_field: str) -> str:
    """Decode Linux /proc/mounts octal escape sequences (e.g. \\040 for space)."""
    return _PROC_MOUNT_OCTAL_RE.sub(lambda m: chr(int(m.group(1), 8)), raw_field)


def _norm_mount_path(path: str) -> str:
    norm = os.path.normpath(path)
    if norm in ("/", os.sep):
        return norm
    return norm.rstrip("/\\")


def is_mountpoint_active(
    target: pathlib.Path,
    *,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
) -> bool:
    """Return True if any active mount is at or beneath `target`. Raises OSError if unreadable."""
    mounts_text = proc_mounts.read_text(encoding="utf-8", errors="surrogateescape")
    candidates = {
        _norm_mount_path(os.path.abspath(str(target))),
        _norm_mount_path(os.path.realpath(str(target))),
    }
    sep = os.sep
    prefixes = tuple((c if c.endswith(sep) else c + sep) for c in candidates)
    for line in mounts_text.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        mnt = _norm_mount_path(_decode_proc_mount_path(fields[1]))
        if mnt in candidates or any(mnt.startswith(pfx) for pfx in prefixes):
            return True
    return False


def _umount_checked(target: pathlib.Path) -> str | None:
    """Unmount `target` and return an error message if still mounted or unverifiable."""
    if not target.exists():
        return None
    res = subprocess.run(["umount", str(target)], capture_output=True, text=True, check=False)
    try:
        still_mounted = is_mountpoint_active(target)
    except OSError as exc:
        return f"umount {target} verification failed (rc={res.returncode}): {exc}"
    if res.returncode != 0 or still_mounted:
        detail = (res.stderr or res.stdout).strip() or "mount entry still active"
        return f"umount {target} failed (rc={res.returncode}): {detail}"
    return None


def _is_valid_marker(path: pathlib.Path, expected_content: str) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return path.read_text(encoding="utf-8") == expected_content
    except (OSError, UnicodeDecodeError):
        return False


def _is_valid_dm_name(name: str) -> bool:
    if not name.startswith(DM_NAME_PREFIX):
        return False
    suffix = name[len(DM_NAME_PREFIX) :]
    return bool(suffix) and all(ch.isalnum() or ch in "-_" for ch in suffix)


def _is_owned_generation_dir(path: pathlib.Path) -> bool:
    """Return True only if `path` is a verified `.bionic.<pid>.<ns>` directory containing only BIONIC_FILES."""
    if path.is_symlink() or not path.is_dir() or not _GEN_DIR_RE.match(path.name):
        return False
    try:
        entries = list(path.iterdir())
    except OSError:
        return False
    return all(
        (not e.is_symlink()) and e.is_file() and (e.name in BIONIC_FILE_NAMES)
        for e in entries
    )


def _is_owned_bionic_link(path: pathlib.Path) -> bool:
    """Return True only if `path` is a verified `.bionic-link.<pid>.<ns>` symlink to `.bionic.<pid>.<ns>`."""
    if not path.is_symlink() or not _GEN_LINK_RE.match(path.name):
        return False
    try:
        target = os.readlink(path)
    except OSError:
        return False
    return bool(_GEN_DIR_RE.match(target))


def _is_owned_bionic_path(path: pathlib.Path) -> bool:
    """Return True only if `path` is a headless-tpu bionic symlink or legacy bionic directory."""
    if path.is_symlink():
        try:
            target = os.readlink(path)
        except OSError:
            return False
        return bool(_GEN_DIR_RE.match(target))
    if path.is_dir():
        try:
            entries = list(path.iterdir())
        except OSError:
            return False
        return bool(entries) and all(
            (not e.is_symlink()) and e.is_file() and (e.name in BIONIC_FILE_NAMES)
            for e in entries
        )
    return False


def _is_owned_stage_dir(path: pathlib.Path) -> bool:
    """Return True only if `path` is a verified `.stage-*` directory created by headless-tpu."""
    if path.is_symlink() or not path.is_dir() or not path.name.startswith(".stage-"):
        return False
    if _is_valid_marker(path / STAGE_MARKER_FILE, STAGE_MARKER_CONTENT):
        return True
    dm_meta = path / STAGE_DM_NAME_FILE
    if dm_meta.is_file() and not dm_meta.is_symlink():
        try:
            return _is_valid_dm_name(dm_meta.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError):
            return False
    return False


def _is_owned_cache_dir(path: pathlib.Path) -> bool:
    """Return True only if `path` is a non-symlink directory carrying our cache ownership marker."""
    return (not path.is_symlink()) and path.is_dir() and _is_valid_marker(path / CACHE_MARKER_FILE, CACHE_MARKER_CONTENT)


def _dm_exists(dm_name: str) -> bool:
    res = subprocess.run(["dmsetup", "info", dm_name], capture_output=True, text=True, check=False)
    return res.returncode == 0


def _cleanup_stage_dir(
    stage_dir: pathlib.Path,
    *,
    known_dm_name: str | None = None,
    assume_mounted_apex: bool = False,
    assume_mounted_sys: bool = False,
) -> list[str]:
    """Unmount verified stage mounts, remove recorded DM device, and delete `stage_dir` iff verified clean."""
    errors: list[str] = []
    if stage_dir.is_symlink() or not stage_dir.is_dir():
        return errors

    apex_mnt = stage_dir / "apex"
    sys_mnt = stage_dir / "sys"
    mount_state_verified = True

    if assume_mounted_apex:
        apex_mounted = True
    elif apex_mnt.exists():
        try:
            apex_mounted = is_mountpoint_active(apex_mnt)
        except OSError as exc:
            errors.append(f"cannot verify mount state for {apex_mnt}: {exc}")
            apex_mounted = True
            mount_state_verified = False
    else:
        apex_mounted = False

    if apex_mounted and mount_state_verified:
        err = _umount_checked(apex_mnt)
        if err:
            errors.append(err)
        else:
            apex_mounted = False

    if assume_mounted_sys:
        sys_mounted = True
    elif sys_mnt.exists():
        try:
            sys_mounted = is_mountpoint_active(sys_mnt)
        except OSError as exc:
            errors.append(f"cannot verify mount state for {sys_mnt}: {exc}")
            sys_mounted = True
            mount_state_verified = False
    else:
        sys_mounted = False

    if sys_mounted and mount_state_verified:
        err = _umount_checked(sys_mnt)
        if err:
            errors.append(err)
        else:
            sys_mounted = False

    dm_name = known_dm_name
    dm_meta = stage_dir / STAGE_DM_NAME_FILE
    if dm_name is None and dm_meta.is_file() and not dm_meta.is_symlink():
        try:
            cand = dm_meta.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            cand = ""
        if _is_valid_dm_name(cand):
            dm_name = cand

    stage_has_mounts = apex_mounted or sys_mounted or not mount_state_verified
    if not stage_has_mounts:
        try:
            if is_mountpoint_active(stage_dir):
                stage_has_mounts = True
        except OSError as exc:
            errors.append(f"cannot verify mount state under {stage_dir}: {exc}")
            stage_has_mounts = True
            mount_state_verified = False

    dm_removed = True
    if dm_name and _is_valid_dm_name(dm_name):
        if stage_has_mounts:
            errors.append(f"skipping dmsetup remove {dm_name}: {stage_dir} has active or unverifiable mounts")
            dm_removed = False
        elif known_dm_name is not None or _dm_exists(dm_name):
            rm = subprocess.run(["dmsetup", "remove", dm_name], capture_output=True, text=True, check=False)
            if rm.returncode != 0:
                errors.append(f"dmsetup remove {dm_name} failed: {rm.stderr.strip()}")
                dm_removed = False

    if not stage_has_mounts and dm_removed and mount_state_verified:
        try:
            any_mount_under_stage = is_mountpoint_active(stage_dir)
        except OSError as exc:
            errors.append(f"cannot verify mount state under {stage_dir}: {exc}")
            any_mount_under_stage = True
        if any_mount_under_stage:
            errors.append(f"preserving stage directory {stage_dir} while mount state remains active or unverifiable")
        else:
            shutil.rmtree(stage_dir, ignore_errors=True)
    elif stage_has_mounts or not mount_state_verified:
        errors.append(f"preserving stage directory {stage_dir} while mounts remain active or unverifiable")
    else:
        errors.append(f"preserving stage directory {stage_dir} until dmsetup remove succeeds")

    return errors


def _cleanup_stale_stages(runtime_dir: pathlib.Path) -> list[str]:
    """Recover and clean up any verified `.stage-*` directories left behind by an earlier failed unmount."""
    errors: list[str] = []
    for entry in sorted(runtime_dir.iterdir()):
        if _is_owned_stage_dir(entry):
            errors.extend(_cleanup_stage_dir(entry))
    return errors


def _validate_claimable_runtime_dir(runtime_dir: pathlib.Path) -> None:
    """Refuse to initialize or claim a non-empty directory containing unrelated files."""
    if not runtime_dir.exists():
        return
    if runtime_dir.is_symlink() or not runtime_dir.is_dir():
        raise RuntimeError(f"runtime directory {runtime_dir} must be a real directory")
    if _is_valid_marker(runtime_dir / RUNTIME_MARKER_FILE, RUNTIME_MARKER_CONTENT):
        return
    foreign: list[str] = []
    for entry in runtime_dir.iterdir():
        if entry.name == ".lock" and not entry.is_symlink() and entry.is_file():
            continue
        if entry.name == "bionic" and _is_owned_bionic_path(entry):
            continue
        if _is_owned_generation_dir(entry) or _is_owned_bionic_link(entry) or _is_owned_stage_dir(entry):
            continue
        if entry.name == "cache" and _is_owned_cache_dir(entry):
            continue
        foreign.append(entry.name)
    if foreign:
        sample = ", ".join(sorted(foreign)[:5])
        raise RuntimeError(
            f"refusing to claim non-empty non-runtime directory {runtime_dir} "
            f"(unexpected entries: {sample}); pass a dedicated --runtime-dir"
        )


def _publish_bionic_generation(runtime_dir: pathlib.Path, gen_dir: pathlib.Path) -> pathlib.Path:
    """Atomically publish `gen_dir` at `<runtime_dir>/bionic` via symlink replacement."""
    bionic_link = runtime_dir / "bionic"
    tmp_link = runtime_dir / f".bionic-link.{os.getpid()}.{time.time_ns()}"
    if bionic_link.is_symlink() or bionic_link.exists():
        if not _is_owned_bionic_path(bionic_link):
            raise RuntimeError(
                f"refusing to replace non-runtime path {bionic_link}; check --runtime-dir"
            )
        if not bionic_link.is_symlink():
            # Migrate legacy real-directory layout cleanly under the exclusive lock.
            shutil.rmtree(bionic_link)
    os.symlink(gen_dir.name, tmp_link)
    try:
        os.replace(tmp_link, bionic_link)
    except BaseException:
        try:
            tmp_link.unlink()
        except OSError:
            pass
        raise

    # Prune older owned generation directories now that the live symlink points to gen_dir.
    for entry in runtime_dir.iterdir():
        if entry.name != gen_dir.name and _is_owned_generation_dir(entry):
            shutil.rmtree(entry, ignore_errors=True)
    return bionic_link


def setup_runtime(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    force: bool = False,
    boot_device: str = "",
) -> pathlib.Path:
    """Extract bionic linker64 + libc/libm/libdl into an atomically published generation."""
    _require_root("setup")
    runtime_dir = pathlib.Path(os.path.abspath(str(runtime_dir)))
    _validate_claimable_runtime_dir(runtime_dir)
    with _runtime_lock(runtime_dir):
        _validate_claimable_runtime_dir(runtime_dir)
        marker = runtime_dir / RUNTIME_MARKER_FILE
        if marker.is_symlink():
            raise RuntimeError(f"refusing to use symlinked runtime marker {marker}")
        if not marker.exists():
            marker.write_text(RUNTIME_MARKER_CONTENT, encoding="utf-8")

        stale_errors = _cleanup_stale_stages(runtime_dir)
        if stale_errors:
            raise RuntimeError(
                f"stale TPU runtime stage cleanup failed: {'; '.join(stale_errors)}"
            )

        cache_dir = runtime_dir / "cache"
        if cache_dir.is_symlink():
            raise RuntimeError(f"refusing to use symlinked cache path {cache_dir}")
        if not cache_dir.exists():
            cache_dir.mkdir(mode=0o755)
            (cache_dir / CACHE_MARKER_FILE).write_text(CACHE_MARKER_CONTENT, encoding="utf-8")
        elif not cache_dir.is_dir():
            raise RuntimeError(f"cache path {cache_dir} exists and is not a directory")
        elif not _is_owned_cache_dir(cache_dir):
            if not any(cache_dir.iterdir()):
                (cache_dir / CACHE_MARKER_FILE).write_text(CACHE_MARKER_CONTENT, encoding="utf-8")
            else:
                raise RuntimeError(
                    f"refusing to claim pre-existing non-empty cache directory {cache_dir} "
                    f"without {CACHE_MARKER_FILE}"
                )

        if not force and is_runtime_ready(runtime_dir):
            return runtime_dir / "bionic"

        vendor_mod = _load_vendor_lp_module()
        super_dev = vendor_mod.find_unique_part_block_device("super", boot_device=boot_device)
        if super_dev is None:
            raise RuntimeError("could not find unique 'super' GPT block device")

        preferred_suffix = vendor_mod.read_slot_suffix()
        part_name, exts = resolve_system_extents(vendor_mod, super_dev, preferred_suffix)
        expected_table = vendor_mod.build_dm_table(super_dev, exts)

        dm_name = f"{DM_NAME_PREFIX}{os.getpid()}"
        dm_dev = pathlib.Path("/dev/mapper") / dm_name
        stage_dir = pathlib.Path(tempfile.mkdtemp(prefix=".stage-", dir=str(runtime_dir)))
        (stage_dir / STAGE_MARKER_FILE).write_text(STAGE_MARKER_CONTENT, encoding="utf-8")
        sys_mnt = stage_dir / "sys"
        apex_mnt = stage_dir / "apex"
        sys_mnt.mkdir(parents=True, exist_ok=True)
        apex_mnt.mkdir(parents=True, exist_ok=True)
        gen_dir = runtime_dir / f".bionic.{os.getpid()}.{time.time_ns()}"

        created_dm = False
        mounted_sys = False
        mounted_apex = False
        extracted = False
        primary_exc: BaseException | None = None
        cleanup_errors: list[str] = []

        try:
            dm = subprocess.run(
                ["dmsetup", "create", "--readonly", dm_name],
                input=expected_table,
                text=True,
                capture_output=True,
                check=False,
            )
            if dm.returncode != 0:
                raise RuntimeError(f"dmsetup create --readonly {dm_name} failed: {dm.stderr.strip()}")
            created_dm = True
            (stage_dir / STAGE_DM_NAME_FILE).write_text(dm_name + "\n", encoding="utf-8")

            if not vendor_mod.verify_readonly_dm(dm_name, expected_table):
                raise RuntimeError(f"verification failed for read-only DM mapping {dm_dev}")

            _mount_readonly(dm_dev, sys_mnt, loop=False)
            mounted_sys = True

            apex_candidates = [
                sys_mnt / "system" / "apex" / "com.android.runtime.apex",
                sys_mnt / "apex" / "com.android.runtime.apex",
            ]
            apex_zip = next((p for p in apex_candidates if p.is_file()), None)
            if apex_zip is None:
                raise RuntimeError(
                    f"com.android.runtime.apex not found in {part_name} (checked {apex_candidates})"
                )

            payload_img = stage_dir / "apex_payload.img"
            with zipfile.ZipFile(apex_zip, "r") as zf:
                try:
                    info = zf.getinfo("apex_payload.img")
                except KeyError as exc:
                    raise RuntimeError(f"apex_payload.img missing inside {apex_zip}") from exc
                with zf.open(info, "r") as src_f, payload_img.open("wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)

            _mount_readonly(payload_img, apex_mnt, loop=True)
            mounted_apex = True

            gen_dir.mkdir(parents=True, exist_ok=False)
            os.chmod(gen_dir, 0o755)
            for rel_src, dst_name, mode in BIONIC_FILES:
                src_file = apex_mnt / rel_src
                if not src_file.is_file():
                    raise RuntimeError(f"missing {rel_src} inside com.android.runtime.apex")
                dst_file = gen_dir / dst_name
                shutil.copyfile(src_file, dst_file)
                os.chmod(dst_file, mode)
            extracted = True
        except BaseException as exc:
            primary_exc = exc
        finally:
            cleanup_errors = _cleanup_stage_dir(
                stage_dir,
                known_dm_name=dm_name if created_dm else None,
                assume_mounted_apex=mounted_apex,
                assume_mounted_sys=mounted_sys,
            )

        if primary_exc is not None or cleanup_errors or not extracted:
            if gen_dir.exists():
                shutil.rmtree(gen_dir, ignore_errors=True)
            if primary_exc is not None:
                if cleanup_errors:
                    raise RuntimeError(
                        f"{primary_exc}; additionally cleanup failed: {'; '.join(cleanup_errors)}"
                    ) from primary_exc
                raise primary_exc
            raise RuntimeError(f"TPU runtime setup cleanup failed: {'; '.join(cleanup_errors)}")

        try:
            return _publish_bionic_generation(runtime_dir, gen_dir)
        except BaseException:
            if gen_dir.exists():
                shutil.rmtree(gen_dir, ignore_errors=True)
            raise


def _has_runtime_artifacts(runtime_dir: pathlib.Path) -> bool:
    """Return True only if `runtime_dir` contains verified headless-tpu markers or owned artifacts."""
    if _is_valid_marker(runtime_dir / RUNTIME_MARKER_FILE, RUNTIME_MARKER_CONTENT):
        return True
    if _is_owned_bionic_path(runtime_dir / "bionic"):
        return True
    if _is_owned_cache_dir(runtime_dir / "cache"):
        return True
    try:
        for entry in runtime_dir.iterdir():
            if (
                _is_owned_generation_dir(entry)
                or _is_owned_bionic_link(entry)
                or _is_owned_stage_dir(entry)
            ):
                return True
    except OSError:
        return False
    return False


def teardown_runtime(runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR) -> None:
    """Remove only verified headless-tpu runtime artifacts while preserving unrelated entries and `.lock`."""
    runtime_dir = pathlib.Path(os.path.abspath(str(runtime_dir)))
    if runtime_dir.is_symlink() or not runtime_dir.exists() or not runtime_dir.is_dir():
        return
    if not _has_runtime_artifacts(runtime_dir):
        return
    with _runtime_lock(runtime_dir):
        marker = runtime_dir / RUNTIME_MARKER_FILE
        has_marker = _is_valid_marker(marker, RUNTIME_MARKER_CONTENT)

        stage_errors = _cleanup_stale_stages(runtime_dir)

        bionic_path = runtime_dir / "bionic"
        if _is_owned_bionic_path(bionic_path):
            if bionic_path.is_symlink():
                bionic_path.unlink()
            elif bionic_path.is_dir():
                shutil.rmtree(bionic_path)

        for entry in list(runtime_dir.iterdir()):
            if _is_owned_generation_dir(entry):
                shutil.rmtree(entry)
            elif _is_owned_bionic_link(entry):
                entry.unlink()

        cache_path = runtime_dir / "cache"
        if _is_owned_cache_dir(cache_path):
            shutil.rmtree(cache_path)

        if has_marker and not stage_errors:
            marker.unlink(missing_ok=True)

        # Keep `.lock` intact so its inode stays stable for concurrent flock waiters.
        if stage_errors:
            raise RuntimeError(f"TPU runtime teardown cleanup failed: {'; '.join(stage_errors)}")


# ---------------------------------------------------------------------------
# Pure-Python FlexBuffers Map parser (for TFLite_Detection_PostProcess options)
# ---------------------------------------------------------------------------


def parse_flexbuffers_map(raw: bytes) -> dict[str, Any]:
    """Parse a FlatBuffers FlexBuffers root Map into a Python dict of scalar values."""
    n = len(raw)
    if n < 3:
        raise ValueError("FlexBuffers payload too short")

    packed_type = raw[-2]
    parent_width = raw[-1]
    if parent_width not in (1, 2, 4, 8):
        raise ValueError(f"invalid FlexBuffers root byte width {parent_width}")
    root_off = n - 2 - parent_width
    if root_off < 0:
        raise ValueError("FlexBuffers root offset out of bounds")

    def read_uint(off: int, width: int) -> int:
        if off < 0 or off + width > n:
            raise ValueError(f"FlexBuffers uint read out of bounds: {off}+{width} > {n}")
        fmt = {1: "<B", 2: "<H", 4: "<I", 8: "<Q"}[width]
        return int(struct.unpack_from(fmt, raw, off)[0])

    def read_int(off: int, width: int) -> int:
        if off < 0 or off + width > n:
            raise ValueError(f"FlexBuffers int read out of bounds: {off}+{width} > {n}")
        fmt = {1: "<b", 2: "<h", 4: "<i", 8: "<q"}[width]
        return int(struct.unpack_from(fmt, raw, off)[0])

    def read_float(off: int, width: int) -> float:
        if off < 0 or off + width > n:
            raise ValueError(f"FlexBuffers float read out of bounds: {off}+{width} > {n}")
        if width == 4:
            return float(struct.unpack_from("<f", raw, off)[0])
        if width == 8:
            return float(struct.unpack_from("<d", raw, off)[0])
        raise ValueError(f"unsupported FlexBuffers float width {width}")

    def read_indirect(off: int, width: int) -> int:
        rel = read_uint(off, width)
        target = off - rel
        if target < 0 or target >= n:
            raise ValueError(f"FlexBuffers indirect target out of bounds: {target}")
        return target

    def read_cstr(off: int) -> str:
        end = raw.find(b"\x00", off)
        if end < 0:
            raise ValueError("unterminated FlexBuffers key string")
        return raw[off:end].decode("utf-8", errors="replace")

    root_type = packed_type >> 2
    elem_width = 1 << (packed_type & 3)
    if root_type != _FBT_MAP:
        raise ValueError(f"expected FlexBuffers root Map (type {_FBT_MAP}), got {root_type}")

    map_off = read_indirect(root_off, parent_width)
    if map_off < 3 * elem_width:
        raise ValueError("FlexBuffers Map header out of bounds")
    keys_slot = map_off - 3 * elem_width
    keys_off = read_indirect(keys_slot, elem_width)
    keys_width = read_uint(map_off - 2 * elem_width, elem_width)
    count = read_uint(map_off - elem_width, elem_width)
    if keys_width not in (1, 2, 4, 8):
        raise ValueError(f"invalid FlexBuffers keys byte width {keys_width}")

    types_off = map_off + count * elem_width
    if keys_off + count * keys_width > n or types_off + count > n:
        raise ValueError("FlexBuffers Map entries exceed buffer bounds")

    result: dict[str, Any] = {}
    for i in range(count):
        key_ptr = read_indirect(keys_off + i * keys_width, keys_width)
        key = read_cstr(key_ptr)

        val_off = map_off + i * elem_width
        vp = raw[types_off + i]
        vtype = vp >> 2
        vwidth = 1 << (vp & 3)

        if vtype == _FBT_INT:
            result[key] = read_int(val_off, elem_width)
        elif vtype == _FBT_UINT:
            result[key] = read_uint(val_off, elem_width)
        elif vtype == _FBT_FLOAT:
            result[key] = read_float(val_off, elem_width)
        elif vtype == _FBT_BOOL:
            result[key] = bool(read_uint(val_off, elem_width))
        elif vtype == _FBT_INDIRECT_INT:
            result[key] = read_int(read_indirect(val_off, elem_width), vwidth)
        elif vtype == _FBT_INDIRECT_UINT:
            result[key] = read_uint(read_indirect(val_off, elem_width), vwidth)
        elif vtype == _FBT_INDIRECT_FLOAT:
            result[key] = read_float(read_indirect(val_off, elem_width), vwidth)
        elif vtype == _FBT_KEY:
            result[key] = read_cstr(read_indirect(val_off, elem_width))
        elif vtype == _FBT_STRING:
            s_off = read_indirect(val_off, elem_width)
            s_len = read_uint(s_off - vwidth, vwidth)
            if s_off + s_len > n:
                raise ValueError("FlexBuffers string exceeds buffer bounds")
            result[key] = raw[s_off : s_off + s_len].decode("utf-8", errors="replace")
        elif vtype == _FBT_NULL:
            result[key] = None
    return result


# ---------------------------------------------------------------------------
# Pure-Python TFLite FlatBuffer SSD stripper (for Frigate / Coral SSD models)
# ---------------------------------------------------------------------------


class _FlatBufReader:
    """Strictly bounds-checked reader for TFLite FlatBuffer v3 tables."""

    def __init__(self, data: bytes | bytearray) -> None:
        self.buf = data
        self.size = len(data)

    def _check_range(self, off: int, length: int) -> None:
        if off < 0 or length < 0 or off + length > self.size:
            raise ValueError(f"FlatBuffer read out of bounds: offset={off} len={length} size={self.size}")

    def u8(self, off: int) -> int:
        self._check_range(off, 1)
        return self.buf[off]

    def u16(self, off: int) -> int:
        self._check_range(off, 2)
        return int(struct.unpack_from("<H", self.buf, off)[0])

    def u32(self, off: int) -> int:
        self._check_range(off, 4)
        return int(struct.unpack_from("<I", self.buf, off)[0])

    def i32(self, off: int) -> int:
        self._check_range(off, 4)
        return int(struct.unpack_from("<i", self.buf, off)[0])

    def i64(self, off: int) -> int:
        self._check_range(off, 8)
        return int(struct.unpack_from("<q", self.buf, off)[0])

    def f32(self, off: int) -> float:
        self._check_range(off, 4)
        return float(struct.unpack_from("<f", self.buf, off)[0])

    def table_field(self, tbl: int, field_idx: int) -> int:
        if field_idx < 0:
            raise ValueError(f"negative FlatBuffer field index {field_idx}")
        self._check_range(tbl, 4)
        vtable_off = tbl - self.i32(tbl)
        self._check_range(vtable_off, 4)
        vtable_len = self.u16(vtable_off)
        if vtable_len < 4:
            raise ValueError(f"invalid FlatBuffer vtable length {vtable_len}")
        self._check_range(vtable_off, vtable_len)
        slot = 4 + field_idx * 2
        if slot + 2 > vtable_len:
            return 0
        foff = self.u16(vtable_off + slot)
        if foff == 0:
            return 0
        field_pos = tbl + foff
        self._check_range(field_pos, 1)
        return field_pos

    def _deref_offset(self, field_off: int) -> int:
        target = field_off + self.u32(field_off)
        self._check_range(target, 4)
        return target

    def read_str(self, field_off: int) -> str:
        s_off = self._deref_offset(field_off)
        n = self.u32(s_off)
        self._check_range(s_off + 4, n)
        return bytes(self.buf[s_off + 4 : s_off + 4 + n]).decode("utf-8", errors="replace")

    def read_bytes_vec(self, field_off: int) -> bytes:
        v_off = self._deref_offset(field_off)
        n = self.u32(v_off)
        self._check_range(v_off + 4, n)
        return bytes(self.buf[v_off + 4 : v_off + 4 + n])

    def read_i32_vec(self, field_off: int) -> tuple[list[int], int]:
        v_off = self._deref_offset(field_off)
        n = self.u32(v_off)
        self._check_range(v_off + 4, n * 4)
        return [self.i32(v_off + 4 + 4 * i) for i in range(n)], v_off

    def read_f32_vec(self, field_off: int) -> list[float]:
        v_off = self._deref_offset(field_off)
        n = self.u32(v_off)
        self._check_range(v_off + 4, n * 4)
        return [self.f32(v_off + 4 + 4 * i) for i in range(n)]

    def read_i64_vec(self, field_off: int) -> list[int]:
        v_off = self._deref_offset(field_off)
        n = self.u32(v_off)
        self._check_range(v_off + 4, n * 8)
        return [self.i64(v_off + 4 + 8 * i) for i in range(n)]

    def read_table_vec(self, field_off: int) -> tuple[list[int], int]:
        v_off = self._deref_offset(field_off)
        n = self.u32(v_off)
        self._check_range(v_off + 4, n * 4)
        targets: list[int] = []
        for i in range(n):
            slot = v_off + 4 + 4 * i
            tgt = slot + self.u32(slot)
            self._check_range(tgt, 4)
            targets.append(tgt)
        return targets, v_off


def _checked_index(idx: int, length: int, label: str) -> int:
    if idx < 0 or idx >= length:
        raise ValueError(f"{label} index {idx} out of bounds [0, {length})")
    return idx


def _read_tensor_info(r: _FlatBufReader, tensor_tbl: int) -> dict[str, Any]:
    sh_f = r.table_field(tensor_tbl, 0)
    shape = r.read_i32_vec(sh_f)[0] if sh_f else []
    ty_f = r.table_field(tensor_tbl, 1)
    dtype_id = r.u8(ty_f) if ty_f else 0
    buf_f = r.table_field(tensor_tbl, 2)
    buffer_idx = r.u32(buf_f) if buf_f else 0
    nm_f = r.table_field(tensor_tbl, 3)
    name = r.read_str(nm_f) if nm_f else ""
    q_f = r.table_field(tensor_tbl, 4)
    scale = 1.0
    zero_point = 0
    quant_scales: list[float] = []
    quant_zero_points: list[int] = []
    if q_f:
        q_tbl = r._deref_offset(q_f)
        sc_f = r.table_field(q_tbl, 2)
        zp_f = r.table_field(q_tbl, 3)
        if sc_f:
            quant_scales = [float(s) for s in r.read_f32_vec(sc_f)]
            if quant_scales:
                scale = quant_scales[0]
        if zp_f:
            quant_zero_points = [int(z) for z in r.read_i64_vec(zp_f)]
            if quant_zero_points:
                zero_point = quant_zero_points[0]
    return {
        "name": name,
        "shape": shape,
        "dtype_id": dtype_id,
        "dtype": TFLITE_DTYPE_NAMES.get(dtype_id, f"type_{dtype_id}"),
        "buffer": buffer_idx,
        "scale": scale,
        "zero_point": zero_point,
        "quant_scales": quant_scales,
        "quant_zero_points": quant_zero_points,
    }


def _read_opcode_info(r: _FlatBufReader, oc_tbl: int) -> tuple[int, str]:
    dep_f = r.table_field(oc_tbl, 0)
    dep_bc = r.u8(dep_f) if dep_f else 0
    cc_f = r.table_field(oc_tbl, 1)
    custom_code = r.read_str(cc_f) if cc_f else ""
    ext_f = r.table_field(oc_tbl, 3)
    ext_bc = r.i32(ext_f) if ext_f else 0
    builtin_code = ext_bc if (ext_f and ext_bc != 0) else dep_bc
    return builtin_code, custom_code


def strip_ssd_postprocess(tflite_bytes: bytes) -> tuple[bytes, dict[str, Any]]:
    """Strip trailing TFLite_Detection_PostProcess (+ preceding DEQUANTIZE) from an SSD model.

    Reads exact box scales (`y_scale`, `x_scale`, `h_scale`, `w_scale`) and
    `num_classes` from the custom operator's FlexBuffers `custom_options` rather
    than guessing them. Rejects malformed FlatBuffers or unsupported postprocess
    configurations explicitly.
    """
    if len(tflite_bytes) < 16 or tflite_bytes[4:8] != b"TFL3":
        raise ValueError("input is not a valid TFLite v3 FlatBuffer (missing 'TFL3' magic)")

    buf = bytearray(tflite_bytes)
    r = _FlatBufReader(buf)
    root = r.u32(0)
    r._check_range(root, 4)

    opcodes_f = r.table_field(root, 1)
    subgraphs_f = r.table_field(root, 2)
    buffers_f = r.table_field(root, 4)
    if not (opcodes_f and subgraphs_f and buffers_f):
        raise ValueError("TFLite model missing required operator_codes/subgraphs/buffers")

    opcodes, _ = r.read_table_vec(opcodes_f)
    subgraphs, _ = r.read_table_vec(subgraphs_f)
    buffers, _ = r.read_table_vec(buffers_f)
    if not subgraphs:
        raise ValueError("TFLite model contains no subgraphs")

    sg = subgraphs[0]
    tensors_f = r.table_field(sg, 0)
    sg_in_f = r.table_field(sg, 1)
    sg_out_f = r.table_field(sg, 2)
    ops_f = r.table_field(sg, 3)
    if not (tensors_f and sg_in_f and sg_out_f and ops_f):
        raise ValueError("TFLite subgraph missing required tensors/inputs/outputs/operators")

    tensors, _ = r.read_table_vec(tensors_f)
    sg_inputs, _ = r.read_i32_vec(sg_in_f)
    sg_outputs, out_vec_off = r.read_i32_vec(sg_out_f)
    ops, ops_vec_off = r.read_table_vec(ops_f)
    if not ops:
        raise ValueError("TFLite subgraph contains no operators")
    for idx in sg_inputs:
        _checked_index(idx, len(tensors), "subgraph input tensor")

    # Find trailing TFLite_Detection_PostProcess custom op.
    last_idx = len(ops) - 1
    last_op = ops[last_idx]
    oc_f = r.table_field(last_op, 0)
    oc_idx = _checked_index(r.u32(oc_f) if oc_f else 0, len(opcodes), "operator_code")
    bc, custom_code = _read_opcode_info(r, opcodes[oc_idx])
    if bc != TFLITE_BUILTIN_CUSTOM or custom_code != POSTPROCESS_CUSTOM_CODE:
        raise ValueError(
            f"expected trailing {POSTPROCESS_CUSTOM_CODE!r} custom op, "
            f"found builtin={bc} custom={custom_code!r}"
        )

    pp_in_f = r.table_field(last_op, 1)
    if not pp_in_f:
        raise ValueError(f"{POSTPROCESS_CUSTOM_CODE} has no inputs vector")
    pp_ins, _ = r.read_i32_vec(pp_in_f)
    if len(pp_ins) < 3:
        raise ValueError(
            f"{POSTPROCESS_CUSTOM_CODE} expected >= 3 inputs (boxes, scores, anchors), got {len(pp_ins)}"
        )

    box_t_idx = _checked_index(pp_ins[0], len(tensors), "postprocess boxes tensor")
    score_t_idx = _checked_index(pp_ins[1], len(tensors), "postprocess scores tensor")
    anchor_t_idx = _checked_index(pp_ins[2], len(tensors), "postprocess anchors tensor")

    # Parse TFLite_Detection_PostProcess FlexBuffers custom_options (Operator field 5).
    cust_opt_f = r.table_field(last_op, 5)
    if not cust_opt_f:
        raise ValueError(f"{POSTPROCESS_CUSTOM_CODE} missing required FlexBuffers custom_options")
    pp_opts = parse_flexbuffers_map(r.read_bytes_vec(cust_opt_f))

    scales: dict[str, float] = {}
    for axis, opt_key in (("y", "y_scale"), ("x", "x_scale"), ("h", "h_scale"), ("w", "w_scale")):
        raw_scale = pp_opts.get(opt_key)
        if isinstance(raw_scale, bool) or not isinstance(raw_scale, (int, float)):
            raise ValueError(f"{POSTPROCESS_CUSTOM_CODE} custom_options missing numeric {opt_key!r}")
        val = float(raw_scale)
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"{POSTPROCESS_CUSTOM_CODE} invalid {opt_key}={val!r}")
        scales[axis] = val

    raw_nc = pp_opts.get("num_classes")
    if isinstance(raw_nc, bool) or not isinstance(raw_nc, int) or raw_nc <= 0:
        raise ValueError(f"{POSTPROCESS_CUSTOM_CODE} custom_options missing positive integer 'num_classes'")
    pp_num_classes = int(raw_nc)

    # Map tensor_idx -> (op_idx, builtin_code, op_inputs) to safely bypass exclusive DEQUANTIZE ops.
    producer_by_tensor: dict[int, tuple[int, int, list[int]]] = {}
    consumer_count: dict[int, int] = {}
    for op_i, op_tbl in enumerate(ops[:-1]):
        o_oc_f = r.table_field(op_tbl, 0)
        o_oc_idx = _checked_index(r.u32(o_oc_f) if o_oc_f else 0, len(opcodes), "operator_code")
        o_bc, _ = _read_opcode_info(r, opcodes[o_oc_idx])
        o_in_f = r.table_field(op_tbl, 1)
        o_out_f = r.table_field(op_tbl, 2)
        o_ins = r.read_i32_vec(o_in_f)[0] if o_in_f else []
        o_outs = r.read_i32_vec(o_out_f)[0] if o_out_f else []
        for t_i in o_ins:
            if t_i >= 0:  # -1 is TFLite's optional-absent-tensor sentinel
                _checked_index(t_i, len(tensors), "operator input tensor")
                consumer_count[t_i] = consumer_count.get(t_i, 0) + 1
        for out_t in o_outs:
            _checked_index(out_t, len(tensors), "operator output tensor")
            producer_by_tensor[out_t] = (op_i, o_bc, o_ins)

    drop_op_indices: set[int] = {last_idx}
    for label, t_idx in (("boxes", box_t_idx), ("scores", score_t_idx)):
        prod = producer_by_tensor.get(t_idx)
        if (
            prod
            and prod[1] == TFLITE_BUILTIN_DEQUANTIZE
            and prod[2]
            and prod[2][0] >= 0
            and consumer_count.get(t_idx, 0) == 0
        ):
            src_t = _checked_index(prod[2][0], len(tensors), f"{label} pre-dequantize tensor")
            drop_op_indices.add(prod[0])
            if label == "boxes":
                box_t_idx = src_t
            else:
                score_t_idx = src_t

    if len(sg_outputs) < 2:
        raise ValueError(f"expected >= 2 subgraph outputs to patch in-place, got {len(sg_outputs)}")

    # Extract anchors as canonical float32 bytes (dequantizing uint8/int8 anchors if quantized).
    anchor_info = _read_tensor_info(r, tensors[anchor_t_idx])
    anc_buf_idx = _checked_index(int(anchor_info["buffer"]), len(buffers), "anchors buffer")
    anc_buf_tbl = buffers[anc_buf_idx]
    anc_data_f = r.table_field(anc_buf_tbl, 0)
    if not anc_data_f:
        raise ValueError("anchors tensor buffer is empty")
    raw_anc_bytes = r.read_bytes_vec(anc_data_f)
    anc_dtype = str(anchor_info.get("dtype", "float32"))
    if anc_dtype == "float32":
        if len(raw_anc_bytes) == 0 or (len(raw_anc_bytes) % 16) != 0:
            raise ValueError(f"unexpected float32 anchors byte size: {len(raw_anc_bytes)}")
        anc_bytes = raw_anc_bytes
        num_anchors = len(anc_bytes) // 16
    elif anc_dtype in ("uint8", "int8"):
        if len(raw_anc_bytes) == 0 or (len(raw_anc_bytes) % 4) != 0:
            raise ValueError(f"unexpected {anc_dtype} anchors byte size: {len(raw_anc_bytes)}")
        anc_scales = anchor_info.get("quant_scales") or []
        anc_zps = anchor_info.get("quant_zero_points") or []
        if len(anc_scales) != 1 or len(anc_zps) != 1:
            raise ValueError(
                f"quantized {anc_dtype} anchors require per-tensor quantization "
                f"(got {len(anc_scales)} scales, {len(anc_zps)} zero_points)"
            )
        anc_scale = float(anc_scales[0])
        if not math.isfinite(anc_scale) or anc_scale <= 0.0:
            raise ValueError(f"invalid quantized anchors scale: {anc_scale!r}")
        anc_zp = int(anc_zps[0])
        fmt = f"<{len(raw_anc_bytes)}B" if anc_dtype == "uint8" else f"<{len(raw_anc_bytes)}b"
        vals = struct.unpack(fmt, raw_anc_bytes)
        anc_bytes = struct.pack(f"<{len(vals)}f", *((v - anc_zp) * anc_scale for v in vals))
        num_anchors = len(vals) // 4
    else:
        raise ValueError(f"unsupported anchors tensor dtype: {anc_dtype!r}")

    input_info = _read_tensor_info(r, tensors[sg_inputs[0]]) if sg_inputs else {}
    box_info = _read_tensor_info(r, tensors[box_t_idx])
    score_info = _read_tensor_info(r, tensors[score_t_idx])

    score_shape = score_info.get("shape") or []
    if len(score_shape) < 2:
        raise ValueError(f"unexpected SSD scores tensor shape: {score_shape}")
    score_channels = int(score_shape[-1])
    if score_channels == pp_num_classes + 1:
        has_background_class = True
    elif score_channels == pp_num_classes:
        has_background_class = False
    else:
        raise ValueError(
            f"score tensor class dimension ({score_channels}) does not match "
            f"{POSTPROCESS_CUSTOM_CODE} num_classes ({pp_num_classes} or {pp_num_classes + 1})"
        )

    # Patch ops vector in-place (preserving exact relative FlatBuffer table offsets).
    kept_targets = [ops[i] for i in range(len(ops)) if i not in drop_op_indices]
    struct.pack_into("<I", buf, ops_vec_off, len(kept_targets))
    for i, target in enumerate(kept_targets):
        slot_off = ops_vec_off + 4 + 4 * i
        if target < slot_off:
            raise ValueError("unexpected backward FlatBuffer operator offset")
        struct.pack_into("<I", buf, slot_off, target - slot_off)

    # Patch subgraph outputs vector in-place to [box_t_idx, score_t_idx].
    struct.pack_into("<Iii", buf, out_vec_off, 2, box_t_idx, score_t_idx)

    # Clear root signature_defs (field 7) if present so runtime binds directly to subgraph outputs.
    vtable_off = root - r.i32(root)
    vtable_len = r.u16(vtable_off)
    if 4 + 7 * 2 + 2 <= vtable_len:
        struct.pack_into("<H", buf, vtable_off + 4 + 7 * 2, 0)

    meta: dict[str, Any] = {
        "format": "headless-tpu-ssd-v1",
        "input": input_info,
        "boxes": {**box_info, "tensor_index": box_t_idx},
        "scores": {**score_info, "tensor_index": score_t_idx},
        "num_anchors": num_anchors,
        "num_classes": score_channels,
        "postprocess_num_classes": pp_num_classes,
        "has_background_class": has_background_class,
        "scales": scales,
        "postprocess": {
            k: pp_opts[k]
            for k in (
                "max_detections",
                "max_classes_per_detection",
                "detections_per_class",
                "nms_score_threshold",
                "nms_iou_threshold",
                "use_regular_nms",
            )
            if k in pp_opts
        },
        "anchors_f32_b64": base64.b64encode(anc_bytes).decode("ascii"),
        "stripped_op_indices": sorted(drop_op_indices),
    }
    return bytes(buf), meta


# ---------------------------------------------------------------------------
# SSD box decoding + per-class greedy IoU NMS (pure Python stdlib)
# ---------------------------------------------------------------------------


def compute_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """Compute intersection-over-union for (ymin, xmin, ymax, xmax) boxes."""
    iy0 = max(a[0], b[0])
    ix0 = max(a[1], b[1])
    iy1 = min(a[2], b[2])
    ix1 = min(a[3], b[3])
    inter = max(0.0, iy1 - iy0) * max(0.0, ix1 - ix0)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = area_a + area_b - inter
    return (inter / denom) if denom > 0.0 else 0.0


def load_label_map(path: pathlib.Path | None) -> dict[int, str]:
    if path is None:
        return {}
    labels: dict[int, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            labels[int(parts[0])] = parts[1].strip()
        else:
            labels[len(labels)] = s
    return labels


def _decode_tensor_values(raw: bytes, dtype: str, scale: float, zero_point: int) -> list[float]:
    if dtype == "uint8":
        return [(b - zero_point) * scale for b in raw]
    if dtype == "int8":
        return [(v - zero_point) * scale for (v,) in struct.iter_unpack("<b", raw)]
    if dtype == "float32":
        return [v for (v,) in struct.iter_unpack("<f", raw)]
    raise ValueError(f"unsupported SSD output dtype: {dtype!r}")


def decode_ssd_detections(
    boxes_raw: bytes,
    scores_raw: bytes,
    meta: dict[str, Any],
    *,
    score_threshold: float = 0.4,
    iou_threshold: float = 0.5,
    max_detections: int = 20,
    labels: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    """Decode raw SSD boxes & class scores into NMS-filtered detection dicts."""
    num_anchors = int(meta["num_anchors"])
    num_classes = int(meta["num_classes"])
    has_bg = bool(meta.get("has_background_class", True))
    scales = meta.get("scales")
    if not isinstance(scales, dict):
        raise ValueError("SSD metadata missing 'scales' dictionary")
    y_scale = float(scales["y"])
    x_scale = float(scales["x"])
    h_scale = float(scales["h"])
    w_scale = float(scales["w"])

    anc_bytes = base64.b64decode(meta["anchors_f32_b64"])
    if len(anc_bytes) != num_anchors * 16:
        raise ValueError(f"anchors byte length mismatch: {len(anc_bytes)} != {num_anchors * 16}")
    anchors = struct.unpack(f"<{num_anchors * 4}f", anc_bytes)

    b_meta = meta["boxes"]
    s_meta = meta["scores"]
    boxes = _decode_tensor_values(
        boxes_raw, str(b_meta["dtype"]), float(b_meta.get("scale", 1.0)), int(b_meta.get("zero_point", 0))
    )
    scores = _decode_tensor_values(
        scores_raw, str(s_meta["dtype"]), float(s_meta.get("scale", 1.0)), int(s_meta.get("zero_point", 0))
    )
    if len(boxes) != num_anchors * 4:
        raise ValueError(f"boxes element count mismatch: {len(boxes)} != {num_anchors * 4}")
    if len(scores) != num_anchors * num_classes:
        raise ValueError(f"scores element count mismatch: {len(scores)} != {num_anchors * num_classes}")

    start_cls = 1 if has_bg else 0
    candidates: list[dict[str, Any]] = []
    for i in range(num_anchors):
        base = i * num_classes
        best_c = -1
        best_s = -1.0
        for c in range(start_cls, num_classes):
            sc = scores[base + c]
            if sc > best_s:
                best_s = sc
                best_c = c
        if best_s < score_threshold or best_c < 0:
            continue
        ty, tx, th, tw = boxes[4 * i : 4 * i + 4]
        ay, ax, ah, aw = anchors[4 * i : 4 * i + 4]
        yc = (ty / y_scale) * ah + ay
        xc = (tx / x_scale) * aw + ax
        h = math.exp(min(th / h_scale, 20.0)) * ah
        w = math.exp(min(tw / w_scale, 20.0)) * aw
        box = (
            max(0.0, min(1.0, yc - h * 0.5)),
            max(0.0, min(1.0, xc - w * 0.5)),
            max(0.0, min(1.0, yc + h * 0.5)),
            max(0.0, min(1.0, xc + w * 0.5)),
        )
        cls_id = best_c - 1 if has_bg else best_c
        det: dict[str, Any] = {
            "class_id": cls_id,
            "score": round(best_s, 4),
            "box": [round(v, 4) for v in box],
            "_box_tuple": box,
        }
        if labels and cls_id in labels:
            det["label"] = labels[cls_id]
        candidates.append(det)

    candidates.sort(key=lambda d: d["score"], reverse=True)
    kept: list[dict[str, Any]] = []
    for cand in candidates:
        if any(
            k["class_id"] == cand["class_id"] and compute_iou(k["_box_tuple"], cand["_box_tuple"]) > iou_threshold
            for k in kept
        ):
            continue
        kept.append(cand)
        if len(kept) >= max_detections:
            break

    for k in kept:
        k.pop("_box_tuple", None)
    return kept


# ---------------------------------------------------------------------------
# Namespaced bionic worker execution
# ---------------------------------------------------------------------------


def build_worker_command(
    worker_args: list[str],
    *,
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    lib_dir: pathlib.Path = DEFAULT_LIB_DIR,
    vendor_dir: pathlib.Path = DEFAULT_VENDOR_DIR,
) -> list[str]:
    """Build an `unshare -m` command that bind-mounts Binder-free shims and execs worker."""
    linker = runtime_dir / "bionic" / "linker64"
    bionic_lib = runtime_dir / "bionic"
    worker_bin = lib_dir / "headless-tpu-worker"
    shim_dir = lib_dir / "shim"
    client_shim = shim_dir / "libedgetpu_client.google.so"
    metrics_shim = shim_dir / "libmetrics_logger.so"

    for needed in (linker, worker_bin, client_shim, metrics_shim):
        if not needed.is_file():
            raise RuntimeError(
                f"missing TPU runtime file {needed} "
                f"(run 'sudo headless-tpu.py setup' or 'tools/tpu/build.sh' first)"
            )

    ld_path = f"{shim_dir.as_posix()}:{bionic_lib.as_posix()}:{vendor_dir.as_posix()}"
    quoted_worker = " ".join(shlex.quote(a) for a in [linker.as_posix(), worker_bin.as_posix(), *worker_args])
    script = (
        f"set -eu; "
        f"mount --bind {shlex.quote(client_shim.as_posix())} {shlex.quote((vendor_dir / 'libedgetpu_client.google.so').as_posix())}; "
        f"mount --bind {shlex.quote(metrics_shim.as_posix())} {shlex.quote((vendor_dir / 'libmetrics_logger.so').as_posix())}; "
        f"export LD_LIBRARY_PATH={shlex.quote(ld_path)}; "
        f"exec {quoted_worker}"
    )
    return ["unshare", "-m", "sh", "-c", script]


def read_tpu_status(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    lib_dir: pathlib.Path = DEFAULT_LIB_DIR,
    sysfs_dir: pathlib.Path = DEFAULT_SYSFS_TPU,
    dev_path: pathlib.Path = DEFAULT_DEV_TPU,
) -> dict[str, Any]:
    def _read_txt(name: str) -> str | None:
        p = sysfs_dir / name
        try:
            return p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None

    return {
        "device_present": dev_path.exists(),
        "device": str(dev_path),
        "runtime_ready": is_runtime_ready(runtime_dir),
        "runtime_dir": str(runtime_dir),
        "worker_present": (lib_dir / "headless-tpu-worker").is_file(),
        "lib_dir": str(lib_dir),
        "firmware_type": _read_txt("firmware_type"),
        "firmware_version": _read_txt("firmware_version"),
        "inference_count": _read_txt("inference_count"),
        "tpu_active_cycle_count": _read_txt("tpu_active_cycle_count"),
        "firmware_crash_count": _read_txt("firmware_crash_count"),
    }


def _prepare_rgb_input(
    input_path: pathlib.Path,
    expected_w: int,
    expected_h: int,
    tmp_dir: pathlib.Path,
) -> pathlib.Path:
    """Pass raw RGB bytes straight through, or resize image files via ffmpeg."""
    expected_bytes = expected_w * expected_h * 3
    if input_path.stat().st_size == expected_bytes and input_path.suffix.lower() in (".rgb", ".raw", ".bin"):
        return input_path
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError(
            f"input {input_path} is not {expected_w}x{expected_h} raw RGB ({expected_bytes} bytes) "
            f"and ffmpeg is not installed to decode/resize it"
        )
    out_rgb = tmp_dir / "input.rgb"
    res = subprocess.run(
        [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(input_path),
            "-vf",
            f"scale={expected_w}:{expected_h}",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            str(out_rgb),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not out_rgb.is_file():
        raise RuntimeError(f"ffmpeg failed to decode/resize {input_path}: {res.stderr.strip()}")
    return out_rgb


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Google Tensor Edge TPU (Abrolhos / GS101) runtime, compiler, and inference CLI."
    )
    parser.add_argument(
        "--runtime-dir",
        type=pathlib.Path,
        default=DEFAULT_RUNTIME_DIR,
        help=f"Ephemeral bionic runtime directory (default: {DEFAULT_RUNTIME_DIR}).",
    )
    parser.add_argument(
        "--lib-dir",
        type=pathlib.Path,
        default=DEFAULT_LIB_DIR,
        help=f"Installed headless-tpu worker/shims directory (default: {DEFAULT_LIB_DIR}).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose vendor TPU logs on stderr.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="Extract read-only bionic runtime files from super into /run/headless-tpu.")
    p_setup.add_argument("--force", action="store_true", help="Re-extract even if runtime files already exist.")

    sub.add_parser("teardown", help="Remove ephemeral /run/headless-tpu runtime and cache.")
    sub.add_parser("status", help="Show Edge TPU device, firmware, counters, and runtime status as JSON.")

    p_strip = sub.add_parser("strip-ssd", help="Strip TFLite_Detection_PostProcess + DEQUANTIZE from an SSD model.")
    p_strip.add_argument("input_model", type=pathlib.Path, help="Input SSD .tflite file.")
    p_strip.add_argument("output_model", type=pathlib.Path, help="Output TPU-ready .tflite file.")
    p_strip.add_argument("--meta", type=pathlib.Path, default=None, help="Output SSD metadata JSON path.")

    p_comp = sub.add_parser("compile", help="Compile an INT8 .tflite model to an Abrolhos .dgc executable.")
    p_comp.add_argument("input_model", type=pathlib.Path, help="Input .tflite file.")
    p_comp.add_argument("output_dgc", type=pathlib.Path, help="Output .dgc binary path.")
    p_comp.add_argument("--token", default="headless_model", help="Compiler cache token.")
    p_comp.add_argument("--chip-type", type=int, default=DEFAULT_CHIP_TYPE, help=f"DarwiNN chip_type (default: {DEFAULT_CHIP_TYPE}).")

    p_inf = sub.add_parser("infer", help="Run inference or benchmark on a .tflite or .dgc model.")
    p_inf.add_argument("model", type=pathlib.Path, help="Input .tflite or precompiled .dgc model.")
    p_inf.add_argument("--input", type=pathlib.Path, default=None, help="Raw input tensor bytes file.")
    p_inf.add_argument("--output-prefix", type=pathlib.Path, default=None, help="Write output tensors to <prefix>_<i>.bin.")
    p_inf.add_argument("--power-state", type=int, default=DEFAULT_POWER_STATE, help=f"TPU DVFS power state 0..7 (default: {DEFAULT_POWER_STATE}).")
    p_inf.add_argument("--iters", type=int, default=1, help="Timed inference iterations (default: 1).")
    p_inf.add_argument("--warmup", type=int, default=0, help="Untimed warmup iterations (default: 0).")
    p_inf.add_argument("--chip-type", type=int, default=DEFAULT_CHIP_TYPE, help=f"DarwiNN chip_type (default: {DEFAULT_CHIP_TYPE}).")

    p_srv = sub.add_parser("serve", help="Run persistent stdin/stdout binary-frame TPU worker (for Frigate).")
    p_srv.add_argument("model", type=pathlib.Path, help="Input .tflite or precompiled .dgc model.")
    p_srv.add_argument("--power-state", type=int, default=DEFAULT_POWER_STATE, help=f"TPU DVFS power state 0..7 (default: {DEFAULT_POWER_STATE}).")
    p_srv.add_argument("--chip-type", type=int, default=DEFAULT_CHIP_TYPE, help=f"DarwiNN chip_type (default: {DEFAULT_CHIP_TYPE}).")

    p_det = sub.add_parser("detect-ssd", help="Run end-to-end SSD object detection + CPU box decode & NMS.")
    p_det.add_argument("model", type=pathlib.Path, help="Stripped SSD .tflite or precompiled .dgc model.")
    p_det.add_argument("--meta", type=pathlib.Path, required=True, help="Metadata JSON produced by strip-ssd.")
    p_det.add_argument("--input", type=pathlib.Path, required=True, help="Image file (jpg/png) or raw RGB tensor.")
    p_det.add_argument("--labels", type=pathlib.Path, default=None, help="Optional label map file (e.g. coco_labels.txt).")
    p_det.add_argument("--threshold", type=float, default=0.4, help="Confidence threshold (default: 0.4).")
    p_det.add_argument("--iou", type=float, default=0.5, help="NMS IoU threshold (default: 0.5).")
    p_det.add_argument("--max-detections", type=int, default=20, help="Maximum detections to return (default: 20).")
    p_det.add_argument("--power-state", type=int, default=DEFAULT_POWER_STATE, help=f"TPU DVFS power state 0..7 (default: {DEFAULT_POWER_STATE}).")
    p_det.add_argument("--chip-type", type=int, default=DEFAULT_CHIP_TYPE, help=f"DarwiNN chip_type (default: {DEFAULT_CHIP_TYPE}).")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    env = os.environ.copy()
    if args.verbose:
        env["HEADLESS_TPU_VERBOSE"] = "1"

    try:
        if args.command == "status":
            print(json.dumps(read_tpu_status(args.runtime_dir, args.lib_dir), indent=2))
            return 0

        if args.command == "setup":
            bionic_dir = setup_runtime(args.runtime_dir, force=args.force)
            print(json.dumps({"status": "ok", "bionic_dir": str(bionic_dir)}))
            return 0

        if args.command == "teardown":
            teardown_runtime(args.runtime_dir)
            print(json.dumps({"status": "ok", "removed": str(args.runtime_dir)}))
            return 0

        if args.command == "strip-ssd":
            raw = args.input_model.read_bytes()
            patched, meta = strip_ssd_postprocess(raw)
            args.output_model.parent.mkdir(parents=True, exist_ok=True)
            args.output_model.write_bytes(patched)
            meta_path = args.meta or args.output_model.with_suffix(args.output_model.suffix + ".ssd.json")
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            print(
                json.dumps(
                    {
                        "status": "ok",
                        "output_model": str(args.output_model),
                        "meta": str(meta_path),
                        "num_anchors": meta["num_anchors"],
                        "num_classes": meta["num_classes"],
                        "scales": meta["scales"],
                        "has_background_class": meta["has_background_class"],
                        "boxes": meta["boxes"],
                        "scores": meta["scores"],
                    }
                )
            )
            return 0

        # Commands below execute on live TPU silicon.
        _require_root(args.command)
        setup_runtime(args.runtime_dir)
        cache_dir = args.runtime_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)

        if args.command == "compile":
            args.output_dgc.parent.mkdir(parents=True, exist_ok=True)
            w_args = [
                "compile",
                str(args.input_model),
                str(args.output_dgc),
                "--cache-dir",
                str(cache_dir),
                "--token",
                args.token,
                "--chip-type",
                str(args.chip_type),
            ]
            cmd = build_worker_command(w_args, runtime_dir=args.runtime_dir, lib_dir=args.lib_dir)
            return subprocess.run(cmd, env=env, check=False).returncode

        if args.command == "infer":
            w_args = [
                "infer",
                str(args.model),
                "--cache-dir",
                str(cache_dir),
                "--power-state",
                str(args.power_state),
                "--iters",
                str(args.iters),
                "--warmup",
                str(args.warmup),
                "--chip-type",
                str(args.chip_type),
            ]
            if args.input is not None:
                w_args.extend(["--input", str(args.input)])
            if args.output_prefix is not None:
                args.output_prefix.parent.mkdir(parents=True, exist_ok=True)
                w_args.extend(["--output-prefix", str(args.output_prefix)])
            cmd = build_worker_command(w_args, runtime_dir=args.runtime_dir, lib_dir=args.lib_dir)
            return subprocess.run(cmd, env=env, check=False).returncode

        if args.command == "serve":
            w_args = [
                "serve",
                str(args.model),
                "--cache-dir",
                str(cache_dir),
                "--power-state",
                str(args.power_state),
                "--chip-type",
                str(args.chip_type),
            ]
            cmd = build_worker_command(w_args, runtime_dir=args.runtime_dir, lib_dir=args.lib_dir)
            os.execvpe(cmd[0], cmd, env)

        if args.command == "detect-ssd":
            meta = json.loads(args.meta.read_text(encoding="utf-8"))
            in_shape = meta.get("input", {}).get("shape") or [1, 320, 320, 3]
            if len(in_shape) != 4 or in_shape[3] != 3:
                raise ValueError(f"unsupported SSD input shape in metadata: {in_shape}")
            in_h, in_w = int(in_shape[1]), int(in_shape[2])
            labels = load_label_map(args.labels)

            with tempfile.TemporaryDirectory(prefix="headless-tpu-det-") as tmp:
                tmp_dir = pathlib.Path(tmp)
                rgb_path = _prepare_rgb_input(args.input, in_w, in_h, tmp_dir)
                out_pfx = tmp_dir / "out"
                w_args = [
                    "infer",
                    str(args.model),
                    "--input",
                    str(rgb_path),
                    "--output-prefix",
                    str(out_pfx),
                    "--cache-dir",
                    str(cache_dir),
                    "--power-state",
                    str(args.power_state),
                    "--iters",
                    "1",
                    "--chip-type",
                    str(args.chip_type),
                ]
                cmd = build_worker_command(w_args, runtime_dir=args.runtime_dir, lib_dir=args.lib_dir)
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    if res.stderr:
                        sys.stderr.write(res.stderr)
                    return res.returncode
                inf_meta = json.loads(res.stdout.strip().splitlines()[-1])
                outs = inf_meta["outputs"]
                if len(outs) < 2:
                    raise RuntimeError(f"expected 2 SSD output tensors, got {len(outs)}")
                raw0 = (tmp_dir / "out_0.bin").read_bytes()
                raw1 = (tmp_dir / "out_1.bin").read_bytes()
                box_bytes = int(meta["num_anchors"]) * 4 * (4 if meta["boxes"]["dtype"] == "float32" else 1)
                if len(raw0) == box_bytes:
                    boxes_raw, scores_raw = raw0, raw1
                else:
                    boxes_raw, scores_raw = raw1, raw0
                dets = decode_ssd_detections(
                    boxes_raw,
                    scores_raw,
                    meta,
                    score_threshold=args.threshold,
                    iou_threshold=args.iou,
                    max_detections=args.max_detections,
                    labels=labels,
                )
                print(
                    json.dumps(
                        {
                            "status": "ok",
                            "tpu_work_ms": inf_meta.get("tpu_work_ms"),
                            "wall_ms": inf_meta.get("wall_ms_per_inf"),
                            "compile_ms": inf_meta.get("compile_ms"),
                            "detections": dets,
                        },
                        indent=2,
                    )
                )
            return 0
    except (OSError, RuntimeError, ValueError, PermissionError) as exc:
        print(f"[headless-tpu] ERROR: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
