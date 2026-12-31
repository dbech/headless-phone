#!/usr/bin/env python3
"""Deduplicate per-device Debian corresponding-source archives for GitHub Releases.

Each verified device's `rootfs-<device>` CI artifact packages a self-contained
`rootfs-debian-source-<device>.tar` (~590 MiB) so manual `workflow_dispatch`
artifacts remain standalone and GPLv2/v3 compliant. Across a multi-device release,
~98% of those Debian `main` + `Built-Using` source packages are identical.

During the GitHub Release staging job, this tool:
  1. Verifies every per-device `rootfs-debian-source-<device>.tar`, every `.dsc`
     and its `Checksums-Sha256` referenced files, optional
     `debian-source-specs-<device>.tsv` coverage, and the matching SHA-256 in
     `SOURCES-AND-LICENSES-rootfs-<device>.txt`.
  2. Enforces byte-for-byte size and SHA-256 identity for every source file
     shared across devices (failing closed on any divergence).
  3. Streams deduplicated source files directly from input tarballs into a
     deterministic shared `rootfs-debian-source.tar` (automatically splitting
     into `rootfs-debian-source-partNN.tar` below GitHub's 2 GiB asset limit if
     needed) with an embedded `MANIFEST.json`.
  4. Writes updated `SOURCES-AND-LICENSES-rootfs-<device>.txt` files into the
     release output directory referencing the exact shared archive filename(s)
     and SHA-256(s) while preserving each device's complete `dpkg` manifest.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile
from typing import Any

# GitHub Releases enforces a hard 2 GiB (2,000,000,000-byte) per-asset limit.
GITHUB_HARD_ASSET_LIMIT = 2_000_000_000
DEFAULT_MAX_ARCHIVE_BYTES = 1_850_000_000

COPY_CHUNK_BYTES = 1024 * 1024
MAX_DSC_BYTES = 4 * 1024 * 1024

MANIFEST_MEMBER_NAME = "MANIFEST.json"
SHARED_ARCHIVE_NAME_RE = re.compile(r"^rootfs-debian-source(?:-part\d+)?\.tar$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_DEVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
DSC_CHECKSUMS_RE = re.compile(
    r"^Checksums-Sha256:\s*\r?\n((?:[ \t]+[^\r\n]+(?:\r?\n|\Z))+)",
    re.MULTILINE,
)
DSC_SOURCE_RE = re.compile(r"^Source:[ \t]*(\S+)[ \t]*\r?$", re.MULTILINE)
DSC_VERSION_RE = re.compile(r"^Version:[ \t]*(\S+)[ \t]*\r?$", re.MULTILINE)


class DebianSourceDedupeError(RuntimeError):
    """Raised when Debian source verification, deduplication, or notice rewriting fails."""


@dataclass(frozen=True)
class SourceMemberRef:
    name: str
    size: int
    sha256: str
    source_tar: Path
    tarinfo: tarfile.TarInfo


@dataclass(frozen=True)
class DscInfo:
    filename: str
    source_pkg: str
    source_ver: str
    referenced_files: tuple[tuple[str, int, str], ...]  # (sha256, size, fname)


@dataclass
class DeviceDebianInput:
    device: str
    artifact_dir: Path
    tar_path: Path
    tar_sha256: str
    tar_size: int
    notice_path: Path
    notice_text: str
    specs_path: Path | None
    expected_specs: list[tuple[str, str]]
    files: dict[str, tuple[str, int]] = field(default_factory=dict)  # fname -> (sha256, size)
    dscs: dict[str, DscInfo] = field(default_factory=dict)  # dsc_fname -> DscInfo


@dataclass(frozen=True)
class EmittedArchive:
    path: Path
    name: str
    sha256: str
    size: int
    member_count: int


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(COPY_CHUNK_BYTES), b""):
            h.update(chunk)
    return h.hexdigest()


def _validate_flat_member_name(raw_name: str, *, context: str) -> str:
    name = raw_name[2:] if raw_name.startswith("./") else raw_name
    if (
        not name
        or name in (".", "..")
        or name.startswith("/")
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise DebianSourceDedupeError(f"{context}: unsafe or non-flat archive member name {raw_name!r}")
    if name == MANIFEST_MEMBER_NAME:
        raise DebianSourceDedupeError(f"{context}: reserved member name {MANIFEST_MEMBER_NAME!r} in input tar")
    return name


def _parse_dsc(filename: str, dsc_text: str, *, context: str) -> DscInfo:
    m_src = DSC_SOURCE_RE.search(dsc_text)
    m_ver = DSC_VERSION_RE.search(dsc_text)
    if not m_src or not m_ver:
        raise DebianSourceDedupeError(f"{context}: {filename} is missing Source or Version header")
    src_pkg = m_src.group(1).strip()
    src_ver = m_ver.group(1).strip()

    m_chk = DSC_CHECKSUMS_RE.search(dsc_text)
    if not m_chk:
        raise DebianSourceDedupeError(f"{context}: {filename} has no Checksums-Sha256 section")

    entries: list[tuple[str, int, str]] = []
    for raw_line in m_chk.group(1).splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) != 3:
            raise DebianSourceDedupeError(
                f"{context}: malformed Checksums-Sha256 entry in {filename}: {raw_line!r}"
            )
        want_sha, want_sz_raw, ref_name = parts
        want_sha = want_sha.lower()
        if not SHA256_HEX_RE.match(want_sha):
            raise DebianSourceDedupeError(
                f"{context}: invalid SHA-256 {want_sha!r} in {filename} for {ref_name!r}"
            )
        try:
            want_sz = int(want_sz_raw)
        except ValueError as exc:
            raise DebianSourceDedupeError(
                f"{context}: invalid size {want_sz_raw!r} in {filename} for {ref_name!r}"
            ) from exc
        if want_sz < 0:
            raise DebianSourceDedupeError(
                f"{context}: negative size {want_sz} in {filename} for {ref_name!r}"
            )
        clean_ref = _validate_flat_member_name(ref_name, context=f"{context}:{filename}")
        if clean_ref != ref_name:
            raise DebianSourceDedupeError(
                f"{context}: non-canonical filename {ref_name!r} in {filename}"
            )
        entries.append((want_sha, want_sz, clean_ref))

    if not entries:
        raise DebianSourceDedupeError(f"{context}: empty Checksums-Sha256 section in {filename}")

    return DscInfo(
        filename=filename,
        source_pkg=src_pkg,
        source_ver=src_ver,
        referenced_files=tuple(entries),
    )


def _parse_specs_tsv(specs_path: Path) -> list[tuple[str, str]]:
    specs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    text = specs_path.read_text(encoding="utf-8")
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        parts = raw.split("\t")
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            raise DebianSourceDedupeError(
                f"{specs_path}: malformed row at line {lineno}: {raw!r}"
            )
        pair = (parts[0].strip(), parts[1].strip())
        if pair not in seen:
            seen.add(pair)
            specs.append(pair)
    if not specs:
        raise DebianSourceDedupeError(f"{specs_path}: empty Debian source specs file")
    return specs


def _non_default_rootfs_prefixes() -> tuple[str, ...]:
    try:
        from tools import distros as distro_registry
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import distros as distro_registry  # type: ignore[no-redef]
    return tuple(f"{distro_registry.get_distro(d).rootfs_subdir}-" for d in distro_registry.NON_DEFAULT_DISTROS)


def _discover_debian_artifact_dirs(artifacts_dir: Path) -> list[tuple[str, Path]]:
    if not artifacts_dir.is_dir():
        raise DebianSourceDedupeError(f"artifacts directory does not exist: {artifacts_dir}")
    non_default_prefixes = _non_default_rootfs_prefixes()
    found: list[tuple[str, Path]] = []
    for entry in sorted(artifacts_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        if not entry.name.startswith("rootfs-") or entry.name.startswith(non_default_prefixes):
            continue
        device = entry.name[len("rootfs-") :]
        if not SAFE_DEVICE_RE.match(device):
            raise DebianSourceDedupeError(f"invalid Debian rootfs artifact directory name: {entry.name!r}")
        found.append((device, entry))
    if not found:
        raise DebianSourceDedupeError(f"no Debian rootfs-* artifact directories found under {artifacts_dir}")
    return found


def _verify_input_notice(device: str, notice_path: Path, notice_text: str, tar_name: str, tar_sha256: str) -> None:
    if f"Source archive   : {tar_name}" not in notice_text:
        raise DebianSourceDedupeError(
            f"{notice_path}: missing expected 'Source archive   : {tar_name}' reference"
        )
    if f"Archive SHA-256  : {tar_sha256}" not in notice_text:
        raise DebianSourceDedupeError(
            f"{notice_path}: missing or mismatched 'Archive SHA-256  : {tar_sha256}' "
            f"(is this a verification-only or tampered artifact?)"
        )
    if f"Upstream Debian deb-src repositories used to assemble {tar_name}:" not in notice_text:
        raise DebianSourceDedupeError(
            f"{notice_path}: missing expected deb-src repository heading for {tar_name}"
        )


def _scan_device_artifact(
    device: str,
    artifact_dir: Path,
    unique_members: dict[str, SourceMemberRef],
    file_to_devices: dict[str, set[str]],
    *,
    require_specs: bool = True,
) -> DeviceDebianInput:
    tar_name = f"rootfs-debian-source-{device}.tar"
    tar_path = artifact_dir / tar_name
    notice_path = artifact_dir / f"SOURCES-AND-LICENSES-rootfs-{device}.txt"
    specs_path = artifact_dir / f"debian-source-specs-{device}.tsv"

    if not tar_path.is_file() or tar_path.stat().st_size == 0:
        raise DebianSourceDedupeError(f"missing or empty Debian source archive: {tar_path}")
    if not notice_path.is_file() or notice_path.stat().st_size == 0:
        raise DebianSourceDedupeError(f"missing or empty Debian license notice: {notice_path}")

    tar_size = tar_path.stat().st_size
    tar_sha256 = sha256_file(tar_path)
    notice_text = notice_path.read_text(encoding="utf-8")
    _verify_input_notice(device, notice_path, notice_text, tar_name, tar_sha256)

    expected_specs: list[tuple[str, str]] = []
    if specs_path.is_file():
        expected_specs = _parse_specs_tsv(specs_path)
    elif require_specs:
        raise DebianSourceDedupeError(f"missing required Debian source specs manifest: {specs_path}")
    else:
        specs_path = None

    dev_input = DeviceDebianInput(
        device=device,
        artifact_dir=artifact_dir,
        tar_path=tar_path,
        tar_sha256=tar_sha256,
        tar_size=tar_size,
        notice_path=notice_path,
        notice_text=notice_text,
        specs_path=specs_path,
        expected_specs=expected_specs,
    )

    try:
        with tarfile.open(tar_path, mode="r:") as tf:
            for ti in tf:
                if not ti.isfile():
                    raise DebianSourceDedupeError(
                        f"{tar_path}: unexpected non-regular tar member {ti.name!r} (type={ti.type!r})"
                    )
                fname = _validate_flat_member_name(ti.name, context=str(tar_path))
                if fname in dev_input.files:
                    raise DebianSourceDedupeError(f"{tar_path}: duplicate member {fname!r} inside archive")

                extracted = tf.extractfile(ti)
                if extracted is None:
                    raise DebianSourceDedupeError(f"{tar_path}: failed to read member {ti.name!r}")

                h = hashlib.sha256()
                actual_size = 0
                dsc_chunks: list[bytes] | None = [] if fname.endswith(".dsc") else None
                while True:
                    chunk = extracted.read(COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    h.update(chunk)
                    actual_size += len(chunk)
                    if dsc_chunks is not None:
                        if actual_size > MAX_DSC_BYTES:
                            raise DebianSourceDedupeError(
                                f"{tar_path}: .dsc file {fname!r} exceeds {MAX_DSC_BYTES}-byte limit"
                            )
                        dsc_chunks.append(chunk)

                if actual_size != ti.size:
                    raise DebianSourceDedupeError(
                        f"{tar_path}: size mismatch reading {fname!r} (got {actual_size}, header {ti.size})"
                    )
                digest = h.hexdigest()

                if dsc_chunks is not None:
                    dsc_text = b"".join(dsc_chunks).decode("utf-8", errors="replace")
                    dev_input.dscs[fname] = _parse_dsc(fname, dsc_text, context=str(tar_path))

                existing = unique_members.get(fname)
                if existing is not None:
                    if existing.size != actual_size or existing.sha256 != digest:
                        raise DebianSourceDedupeError(
                            f"non-identical duplicate Debian source file {fname!r} across devices: "
                            f"{existing.source_tar.name} ({existing.sha256}, {existing.size} B) != "
                            f"{tar_path.name} ({digest}, {actual_size} B)"
                        )
                else:
                    unique_members[fname] = SourceMemberRef(
                        name=fname,
                        size=actual_size,
                        sha256=digest,
                        source_tar=tar_path,
                        tarinfo=ti,
                    )

                dev_input.files[fname] = (digest, actual_size)
                file_to_devices.setdefault(fname, set()).add(device)
    except tarfile.TarError as exc:
        raise DebianSourceDedupeError(f"{tar_path}: invalid tar archive: {exc}") from exc

    if not dev_input.files:
        raise DebianSourceDedupeError(f"{tar_path}: Debian source archive contains no files")
    if not dev_input.dscs:
        raise DebianSourceDedupeError(f"{tar_path}: Debian source archive contains no .dsc descriptors")

    # Verify every .dsc's Checksums-Sha256 entries against the files inside this device's tar.
    for dsc_name, dsc_info in sorted(dev_input.dscs.items()):
        for want_sha, want_sz, ref_fname in dsc_info.referenced_files:
            got = dev_input.files.get(ref_fname)
            if got is None:
                raise DebianSourceDedupeError(
                    f"{tar_path}: missing file {ref_fname!r} referenced by {dsc_name}"
                )
            got_sha, got_sz = got
            if got_sz != want_sz:
                raise DebianSourceDedupeError(
                    f"{tar_path}: size mismatch for {ref_fname!r} (referenced by {dsc_name}): "
                    f"got {got_sz}, want {want_sz}"
                )
            if got_sha != want_sha:
                raise DebianSourceDedupeError(
                    f"{tar_path}: SHA-256 mismatch for {ref_fname!r} (referenced by {dsc_name}): "
                    f"got {got_sha}, want {want_sha}"
                )

    # Verify exact Source + Version identity against debian-source-specs-<device>.tsv.
    if dev_input.expected_specs:
        for src_pkg, src_ver in dev_input.expected_specs:
            no_epoch = src_ver.split(":", 1)[-1]
            expected_dsc = f"{src_pkg}_{no_epoch}.dsc"
            dsc_info = dev_input.dscs.get(expected_dsc)
            if dsc_info is None:
                raise DebianSourceDedupeError(
                    f"{tar_path}: missing .dsc {expected_dsc!r} required by "
                    f"{dev_input.specs_path} ({src_pkg}={src_ver})"
                )
            if dsc_info.source_pkg != src_pkg or dsc_info.source_ver != src_ver:
                raise DebianSourceDedupeError(
                    f"{tar_path}: .dsc {expected_dsc!r} declares {dsc_info.source_pkg}={dsc_info.source_ver}, "
                    f"expected {src_pkg}={src_ver} from {dev_input.specs_path}"
                )

    return dev_input


def _tar_entry_overhead_bytes(name: str, payload_size: int) -> int:
    # 512-byte ustar header + 512-byte aligned payload + PAX header margin for long/non-ASCII names.
    needs_pax = len(name.encode("utf-8")) > 100 or not name.isascii()
    header_bytes = 512 + (1024 if needs_pax else 0)
    aligned_payload = ((payload_size + 511) // 512) * 512
    return header_bytes + aligned_payload


def _build_package_groups(
    all_dscs: dict[str, DscInfo],
    unique_members: dict[str, SourceMemberRef],
) -> list[list[str]]:
    """Group files into source-package units (.dsc + its unallocated files) in sorted order."""
    assigned: set[str] = set()
    groups: list[list[str]] = []

    for dsc_name in sorted(all_dscs):
        grp: list[str] = []
        if dsc_name not in assigned and dsc_name in unique_members:
            grp.append(dsc_name)
            assigned.add(dsc_name)
        for _sha, _sz, ref_name in all_dscs[dsc_name].referenced_files:
            if ref_name not in assigned and ref_name in unique_members:
                grp.append(ref_name)
                assigned.add(ref_name)
        if grp:
            groups.append(sorted(grp))

    # Any extra files not directly listed in Checksums-Sha256 (e.g. detached .asc signatures).
    leftovers = sorted(fname for fname in unique_members if fname not in assigned)
    for fname in leftovers:
        groups.append([fname])
    return groups


def _tar_final_size(content_bytes: int) -> int:
    """Exact on-disk size written by tarfile.TarFile.close() for `content_bytes` of member data."""
    after_eof = content_bytes + 2 * tarfile.BLOCKSIZE
    rem = after_eof % tarfile.RECORDSIZE
    return after_eof + ((tarfile.RECORDSIZE - rem) if rem else 0)


def _partition_into_parts(
    groups: list[list[str]],
    unique_members: dict[str, SourceMemberRef],
    *,
    max_archive_bytes: int,
    manifest_budget: int,
) -> list[list[str]]:
    min_part1_bytes = _tar_final_size(manifest_budget)
    if max_archive_bytes < min_part1_bytes:
        raise DebianSourceDedupeError(
            f"max_archive_bytes ({max_archive_bytes}) is too small for archive overhead "
            f"({min_part1_bytes} bytes)"
        )
    if max_archive_bytes >= GITHUB_HARD_ASSET_LIMIT:
        raise DebianSourceDedupeError(
            f"max_archive_bytes ({max_archive_bytes}) must be strictly below GitHub's "
            f"{GITHUB_HARD_ASSET_LIMIT}-byte asset limit"
        )

    parts: list[list[str]] = []
    cur_part: list[str] = []
    cur_content_bytes = manifest_budget  # part 1 carries MANIFEST.json

    def _start_new_part() -> None:
        nonlocal cur_part, cur_content_bytes
        if cur_part:
            parts.append(sorted(cur_part))
            cur_part = []
            cur_content_bytes = 0

    for grp in groups:
        grp_bytes = sum(_tar_entry_overhead_bytes(f, unique_members[f].size) for f in grp)
        # If a single group fits within an empty part, keep the package's files together.
        if _tar_final_size(grp_bytes) <= max_archive_bytes:
            if cur_part and _tar_final_size(cur_content_bytes + grp_bytes) > max_archive_bytes:
                _start_new_part()
            if not cur_part and _tar_final_size(cur_content_bytes + grp_bytes) > max_archive_bytes:
                # Part 1's manifest_budget made the very first group spill -> split this group's files.
                pass
            else:
                cur_part.extend(grp)
                cur_content_bytes += grp_bytes
                continue

        # Fallback: split individual files across parts when a single package exceeds max_archive_bytes.
        for fname in grp:
            fbytes = _tar_entry_overhead_bytes(fname, unique_members[fname].size)
            if _tar_final_size(fbytes) > max_archive_bytes:
                raise DebianSourceDedupeError(
                    f"single Debian source file {fname!r} ({unique_members[fname].size} bytes) "
                    f"exceeds max_archive_bytes ({max_archive_bytes} bytes)"
                )
            if cur_part and _tar_final_size(cur_content_bytes + fbytes) > max_archive_bytes:
                _start_new_part()
            if not cur_part and _tar_final_size(cur_content_bytes + fbytes) > max_archive_bytes:
                # Part 1 with MANIFEST.json only, then put large file in part 2.
                if not parts:
                    parts.append([])
                    cur_content_bytes = 0
            cur_part.append(fname)
            cur_content_bytes += fbytes

    if cur_part or not parts:
        parts.append(sorted(cur_part))

    return parts


class _HashingFileWriter:
    """Wrap a binary file handle so we compute the emitted tar's SHA-256 in a single streaming pass."""

    def __init__(self, fh: Any) -> None:
        self._fh = fh
        self._hasher = hashlib.sha256()
        self.bytes_written = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        n = self._fh.write(data)
        self._hasher.update(data)
        self.bytes_written += n
        return n

    def flush(self) -> None:
        self._fh.flush()

    def tell(self) -> int:
        return self.bytes_written

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


class _VerifiedStreamReader:
    """Verify streamed source member bytes match the Pass-1 SHA-256 and exact byte length."""

    def __init__(self, stream: Any, expected_sha256: str, expected_size: int, label: str) -> None:
        self._stream = stream
        self._expected_sha256 = expected_sha256
        self._expected_size = expected_size
        self._label = label
        self._hasher = hashlib.sha256()
        self._total = 0

    def read(self, n: int = -1) -> bytes:
        chunk = self._stream.read(n)
        if chunk:
            self._hasher.update(chunk)
            self._total += len(chunk)
        return chunk

    def assert_verified(self) -> None:
        if self._total != self._expected_size:
            raise DebianSourceDedupeError(
                f"stream copy size mismatch for {self._label}: copied {self._total}, expected {self._expected_size}"
            )
        got_sha = self._hasher.hexdigest()
        if got_sha != self._expected_sha256:
            raise DebianSourceDedupeError(
                f"stream copy SHA-256 mismatch for {self._label}: got {got_sha}, expected {self._expected_sha256}"
            )


def _rewrite_device_notice(
    dev: DeviceDebianInput,
    emitted_archives: list[EmittedArchive],
    *,
    all_devices: list[str],
    union_dsc_count: int,
) -> str:
    old_tar_name = f"rootfs-debian-source-{dev.device}.tar"
    archive_names = [a.name for a in emitted_archives]
    archive_list_str = ", ".join(archive_names)
    devices_str = ", ".join(all_devices)
    is_multi = len(emitted_archives) > 1
    archive_noun = "archives" if is_multi else "archive"

    # Preserve Section 3 (Complete Installed Package Manifest) untouched.
    sec3_marker = "3. Complete Installed Package Manifest (from /var/lib/dpkg/status)\n"
    if sec3_marker in dev.notice_text:
        head_text, sec3_tail = dev.notice_text.split(sec3_marker, 1)
        has_sec3 = True
    else:
        head_text = dev.notice_text
        sec3_tail = ""
        has_sec3 = False

    updated = head_text

    # 1. Summary bullet
    bullet_old = f"provided alongside in\n  {old_tar_name}."
    bullet_new = f"provided alongside in\n  {archive_list_str}."
    if bullet_old in updated:
        updated = updated.replace(bullet_old, bullet_new, 1)
    else:
        # Fallback if line wrapping changed slightly.
        updated = updated.replace(f"{old_tar_name}.", f"{archive_list_str}.", 1)

    # 2. Section 1 Source archive line
    src_line_re = re.compile(
        rf"^Source archive   : {re.escape(old_tar_name)}[^\n]*$",
        re.MULTILINE,
    )
    new_src_line = (
        f"Source archive   : {archive_list_str} "
        f"(shared deduplicated {archive_noun} attached to GitHub Releases alongside "
        f"userdata-{dev.device}.simg.zst; covers Debian devices: {devices_str})"
    )
    updated, n_src = src_line_re.subn(new_src_line, updated, count=1)
    if n_src != 1:
        raise DebianSourceDedupeError(
            f"{dev.notice_path}: could not rewrite 'Source archive   :' line for {old_tar_name}"
        )

    # 3. Section 1 Archive SHA-256 line(s)
    sha_line_re = re.compile(
        rf"^Archive SHA-256  : {re.escape(dev.tar_sha256)}$",
        re.MULTILINE,
    )
    sha_entries = "\n".join(f"  {a.sha256}  {a.name}  ({a.size} bytes)" for a in emitted_archives)
    new_sha_block = f"Archive SHA-256  :\n{sha_entries}"
    updated, n_sha = sha_line_re.subn(new_sha_block, updated, count=1)
    if n_sha != 1:
        raise DebianSourceDedupeError(
            f"{dev.notice_path}: could not rewrite 'Archive SHA-256  :' line for {dev.device}"
        )

    # 4. Section 1 Source packages line
    pkg_line_re = re.compile(
        r"^Source packages  : (\d+) unique Debian main \(\+ Built-Using\) source packages[^\n]*$",
        re.MULTILINE,
    )
    m_pkg = pkg_line_re.search(updated)
    if m_pkg is None:
        raise DebianSourceDedupeError(
            f"{dev.notice_path}: missing expected 'Source packages  :' line for {dev.device}"
        )
    declared_count = int(m_pkg.group(1))
    if declared_count != len(dev.dscs):
        raise DebianSourceDedupeError(
            f"{dev.notice_path}: declared source package count ({declared_count}) does not match "
            f".dsc count in {old_tar_name} ({len(dev.dscs)})"
        )
    if is_multi:
        union_note = f"{union_dsc_count} deduplicated source packages across {len(emitted_archives)} archive parts"
    else:
        union_note = f"{union_dsc_count} deduplicated source packages in {archive_names[0]}"
    new_pkg_line = (
        f"Source packages  : {declared_count} unique Debian main (+ Built-Using) source packages "
        f"for {dev.device} ({union_note}; all .dsc and Checksums-Sha256 entries verified)"
    )
    updated = pkg_line_re.sub(new_pkg_line, updated, count=1)

    # 5. Upstream deb-src heading
    upstream_old = f"Upstream Debian deb-src repositories used to assemble {old_tar_name}:"
    upstream_new = f"Upstream Debian deb-src repositories used to assemble {archive_list_str}:"
    if upstream_old not in updated:
        raise DebianSourceDedupeError(
            f"{dev.notice_path}: could not rewrite deb-src repository heading for {old_tar_name}"
        )
    updated = updated.replace(upstream_old, upstream_new, 1)

    rewritten = updated + (sec3_marker + sec3_tail if has_sec3 else "")

    # Self-verify rewritten notice integrity.
    if old_tar_name in rewritten:
        raise DebianSourceDedupeError(
            f"{dev.notice_path}: stale reference to {old_tar_name!r} remained after rewrite"
        )
    new_shas = {a.sha256 for a in emitted_archives}
    if dev.tar_sha256 not in new_shas and dev.tar_sha256 in rewritten:
        raise DebianSourceDedupeError(
            f"{dev.notice_path}: stale per-device archive SHA-256 remained after rewrite"
        )
    for a in emitted_archives:
        if f"  {a.sha256}  {a.name}" not in rewritten:
            raise DebianSourceDedupeError(
                f"{dev.notice_path}: rewritten notice is missing checksum line for {a.name}"
            )
    if has_sec3 and not rewritten.endswith(sec3_marker + sec3_tail):
        raise DebianSourceDedupeError(
            f"{dev.notice_path}: Section 3 installed package manifest was unexpectedly modified"
        )

    return rewritten


def _build_manifest_bytes(
    *,
    all_devices: list[str],
    all_dscs: dict[str, DscInfo],
    unique_members: dict[str, SourceMemberRef],
    device_inputs: list[DeviceDebianInput],
    file_to_devices: dict[str, set[str]],
    archive_names: list[str],
    file_to_archive: dict[str, str],
) -> bytes:
    manifest_obj = {
        "schema_version": 1,
        "distro": "debian",
        "devices": all_devices,
        "archives": archive_names,
        "source_package_count": len(all_dscs),
        "file_count": len(unique_members),
        "total_payload_bytes": sum(m.size for m in unique_members.values()),
        "per_device": {
            dev_in.device: {
                "source_package_count": len(dev_in.dscs),
                "file_count": len(dev_in.files),
                "dsc_files": sorted(dev_in.dscs.keys()),
            }
            for dev_in in device_inputs
        },
        "files": {
            fname: {
                "sha256": unique_members[fname].sha256,
                "size": unique_members[fname].size,
                "archive": file_to_archive[fname],
                "devices": sorted(file_to_devices[fname]),
            }
            for fname in sorted(unique_members)
        },
    }
    return (json.dumps(manifest_obj, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _assign_archive_parts(parts: list[list[str]]) -> tuple[list[str], dict[str, str]]:
    multi = len(parts) > 1
    archive_names = [
        f"rootfs-debian-source-part{idx:02d}.tar" if multi else "rootfs-debian-source.tar"
        for idx in range(1, len(parts) + 1)
    ]
    file_to_archive = {
        fname: arch_name
        for arch_name, members in zip(archive_names, parts)
        for fname in members
    }
    return archive_names, file_to_archive


def dedupe_debian_sources(
    artifacts_dir: Path,
    output_dir: Path,
    *,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    require_specs: bool = True,
) -> dict[str, Any]:
    artifact_dirs = _discover_debian_artifact_dirs(artifacts_dir)
    out_resolved = output_dir.resolve()
    arts_resolved = artifacts_dir.resolve()
    if (
        out_resolved == arts_resolved
        or out_resolved.is_relative_to(arts_resolved)
        or arts_resolved.is_relative_to(out_resolved)
    ):
        raise DebianSourceDedupeError(
            f"output directory ({output_dir}) must not overlap input artifacts directory ({artifacts_dir})"
        )

    unique_members: dict[str, SourceMemberRef] = {}
    file_to_devices: dict[str, set[str]] = {}
    device_inputs: list[DeviceDebianInput] = []

    for device, art_dir in artifact_dirs:
        dev_in = _scan_device_artifact(
            device,
            art_dir,
            unique_members,
            file_to_devices,
            require_specs=require_specs,
        )
        device_inputs.append(dev_in)

    all_devices = [d.device for d in device_inputs]
    all_dscs: dict[str, DscInfo] = {}
    for dev_in in device_inputs:
        for dsc_name, dsc_info in dev_in.dscs.items():
            existing_dsc = all_dscs.get(dsc_name)
            if existing_dsc is not None and existing_dsc != dsc_info:
                raise DebianSourceDedupeError(f"inconsistent parsed .dsc metadata for {dsc_name!r}")
            all_dscs[dsc_name] = dsc_info

    # Size MANIFEST.json accurately using a prototype payload so even small custom
    # max_archive_bytes values partition cleanly on the first pass.
    groups = _build_package_groups(all_dscs, unique_members)
    proto_bytes = _build_manifest_bytes(
        all_devices=all_devices,
        all_dscs=all_dscs,
        unique_members=unique_members,
        device_inputs=device_inputs,
        file_to_devices=file_to_devices,
        archive_names=["rootfs-debian-source-part01.tar"],
        file_to_archive={fname: "rootfs-debian-source-part01.tar" for fname in unique_members},
    )
    estimated_manifest_bytes = _tar_entry_overhead_bytes(MANIFEST_MEMBER_NAME, len(proto_bytes)) + 2048
    parts = _partition_into_parts(
        groups,
        unique_members,
        max_archive_bytes=max_archive_bytes,
        manifest_budget=estimated_manifest_bytes,
    )
    archive_names, file_to_archive = _assign_archive_parts(parts)
    manifest_bytes = _build_manifest_bytes(
        all_devices=all_devices,
        all_dscs=all_dscs,
        unique_members=unique_members,
        device_inputs=device_inputs,
        file_to_devices=file_to_devices,
        archive_names=archive_names,
        file_to_archive=file_to_archive,
    )

    # If the actual MANIFEST.json exceeded our initial estimate, re-partition with exact headroom.
    manifest_tar_bytes = _tar_entry_overhead_bytes(MANIFEST_MEMBER_NAME, len(manifest_bytes))
    if manifest_tar_bytes > estimated_manifest_bytes:
        parts = _partition_into_parts(
            groups,
            unique_members,
            max_archive_bytes=max_archive_bytes,
            manifest_budget=manifest_tar_bytes + 4096,
        )
        archive_names, file_to_archive = _assign_archive_parts(parts)
        manifest_bytes = _build_manifest_bytes(
            all_devices=all_devices,
            all_dscs=all_dscs,
            unique_members=unique_members,
            device_inputs=device_inputs,
            file_to_devices=file_to_devices,
            archive_names=archive_names,
            file_to_archive=file_to_archive,
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    for stale in output_dir.iterdir():
        if stale.is_file() and SHARED_ARCHIVE_NAME_RE.match(stale.name):
            stale.unlink()

    # Keep input tar handles open for O(1) offset_data seeks during streaming copy.
    open_tars: dict[Path, tarfile.TarFile] = {}
    emitted_archives: list[EmittedArchive] = []
    try:
        for idx, (arch_name, members) in enumerate(zip(archive_names, parts), start=1):
            arch_path = output_dir / arch_name
            tmp_path = output_dir / f".{arch_name}.tmp.{os.getpid()}"
            try:
                with tmp_path.open("wb") as raw_fh:
                    hash_writer = _HashingFileWriter(raw_fh)
                    with tarfile.open(fileobj=hash_writer, mode="w", format=tarfile.PAX_FORMAT) as out_tf:
                        if idx == 1:
                            mti = tarfile.TarInfo(name=MANIFEST_MEMBER_NAME)
                            mti.type = tarfile.REGTYPE
                            mti.uid = 0
                            mti.gid = 0
                            mti.uname = "root"
                            mti.gname = "root"
                            mti.mtime = 0
                            mti.mode = 0o644
                            mti.size = len(manifest_bytes)
                            out_tf.addfile(mti, io.BytesIO(manifest_bytes))

                        for fname in members:
                            ref = unique_members[fname]
                            src_tf = open_tars.get(ref.source_tar)
                            if src_tf is None:
                                src_tf = tarfile.open(ref.source_tar, mode="r:")
                                open_tars[ref.source_tar] = src_tf
                            src_stream = src_tf.extractfile(ref.tarinfo)
                            if src_stream is None:
                                raise DebianSourceDedupeError(
                                    f"failed to reopen member {fname!r} from {ref.source_tar}"
                                )
                            verified_reader = _VerifiedStreamReader(
                                src_stream, ref.sha256, ref.size, f"{ref.source_tar.name}:{fname}"
                            )
                            oti = tarfile.TarInfo(name=fname)
                            oti.type = tarfile.REGTYPE
                            oti.uid = 0
                            oti.gid = 0
                            oti.uname = "root"
                            oti.gname = "root"
                            oti.mtime = 0
                            oti.mode = 0o644
                            oti.size = ref.size
                            out_tf.addfile(oti, verified_reader)
                            verified_reader.assert_verified()
                    hash_writer.flush()
                    digest = hash_writer.hexdigest()
                    out_size = hash_writer.bytes_written

                if out_size == 0 or out_size > max_archive_bytes or out_size >= GITHUB_HARD_ASSET_LIMIT:
                    raise DebianSourceDedupeError(
                        f"emitted archive {arch_name} size ({out_size} bytes) is empty or exceeds "
                        f"configured limit ({max_archive_bytes} B) / GitHub 2 GiB cap ({GITHUB_HARD_ASSET_LIMIT} B)"
                    )
                os.replace(tmp_path, arch_path)
            except BaseException:
                if tmp_path.exists():
                    tmp_path.unlink()
                raise

            emitted_archives.append(
                EmittedArchive(
                    path=arch_path,
                    name=arch_name,
                    sha256=digest,
                    size=out_size,
                    member_count=len(members) + (1 if idx == 1 else 0),
                )
            )
    finally:
        for tf in open_tars.values():
            tf.close()

    # Rewrite and emit per-device SOURCES-AND-LICENSES notices into output_dir.
    emitted_notices: list[Path] = []
    for dev_in in device_inputs:
        rewritten_text = _rewrite_device_notice(
            dev_in,
            emitted_archives,
            all_devices=all_devices,
            union_dsc_count=len(all_dscs),
        )
        out_notice = output_dir / dev_in.notice_path.name
        out_notice.write_text(rewritten_text, encoding="utf-8")
        emitted_notices.append(out_notice)

    input_total_bytes = sum(d.tar_size for d in device_inputs)
    output_total_bytes = sum(a.size for a in emitted_archives)
    saved_bytes = max(0, input_total_bytes - output_total_bytes)

    return {
        "devices": all_devices,
        "input_archives": [
            {"device": d.device, "name": d.tar_path.name, "size": d.tar_size, "sha256": d.tar_sha256}
            for d in device_inputs
        ],
        "output_archives": [
            {
                "name": a.name,
                "size": a.size,
                "sha256": a.sha256,
                "member_count": a.member_count,
            }
            for a in emitted_archives
        ],
        "notices": [p.name for p in emitted_notices],
        "source_package_count": len(all_dscs),
        "unique_file_count": len(unique_members),
        "input_total_bytes": input_total_bytes,
        "output_total_bytes": output_total_bytes,
        "saved_bytes": saved_bytes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deduplicate per-device Debian corresponding-source archives for GitHub Releases."
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("release-artifacts"),
        help="Directory containing downloaded rootfs-<device> artifacts (default: release-artifacts)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("release-dist"),
        help="Release staging output directory (default: release-dist)",
    )
    parser.add_argument(
        "--max-archive-bytes",
        type=int,
        default=DEFAULT_MAX_ARCHIVE_BYTES,
        help=f"Maximum emitted tar size before splitting into -partNN.tar (default: {DEFAULT_MAX_ARCHIVE_BYTES})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit summary as JSON on stdout",
    )
    args = parser.parse_args(argv)

    try:
        summary = dedupe_debian_sources(
            args.artifacts_dir,
            args.output_dir,
            max_archive_bytes=args.max_archive_bytes,
        )
    except DebianSourceDedupeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        in_mib = summary["input_total_bytes"] / (1024 * 1024)
        out_mib = summary["output_total_bytes"] / (1024 * 1024)
        saved_mib = summary["saved_bytes"] / (1024 * 1024)
        pct = (
            (summary["saved_bytes"] / summary["input_total_bytes"] * 100.0)
            if summary["input_total_bytes"] > 0
            else 0.0
        )
        print(
            f"Deduplicated Debian corresponding sources across {len(summary['devices'])} device(s) "
            f"({', '.join(summary['devices'])}): {summary['source_package_count']} unique source packages, "
            f"{summary['unique_file_count']} files -> {len(summary['output_archives'])} archive(s) "
            f"({in_mib:.1f} MiB -> {out_mib:.1f} MiB, saved {saved_mib:.1f} MiB / {pct:.1f}%)."
        )
        for a in summary["output_archives"]:
            print(f"  {a['sha256']}  {a['name']}  ({a['size']} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
