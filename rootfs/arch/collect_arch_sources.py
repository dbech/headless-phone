#!/usr/bin/env python3
"""Collect, verify, and archive complete corresponding sources for Arch Linux ARM rootfs builds.

Resolves exact-version corresponding sources for every locally built, copyleft-licensed,
and custom/unrecognized-license package installed in an Arch Linux ARM rootfs image:
  1. Local PKGBUILDs built via `makepkg --allsource` (--sources-dir)
  2. Arch Linux ARM overrides (`archlinuxarm/PKGBUILDs`) at the exact matching commit
  3. Upstream Arch Linux packaging (`gitlab.archlinux.org/archlinux/packaging/packages`)
     at the exact matching version tag, with `sources.archlinux.org/sources/packages/`
     as a checksum-verified fallback

All upstream tarballs, patches, pinned git repositories/submodules, and Mercurial tags
are cryptographically verified against the PKGBUILD's declared checksums (b2sums,
sha512sums, sha256sums, sha1sums, md5sums) using makepkg's exact hashing rules.
Missing/unparseable licenses, version mismatches, checksum mismatches, or unresolved
sources fail closed.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from dataclasses import dataclass, field
import datetime
import email.utils
import hashlib
import http.client
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
from urllib.parse import quote, unquote, urlparse
import urllib.request

COLUMNS = ("name", "version", "licenses", "url", "pkgbase", "builddate", "repo", "arch")

DEFAULT_ALARM_REPO = "https://github.com/archlinuxarm/PKGBUILDs.git"
DEFAULT_GITLAB_BASE_URL = "https://gitlab.archlinux.org/archlinux/packaging/packages"
DEFAULT_SOURCES_BASE_URL = "https://sources.archlinux.org/sources/packages"
DEFAULT_DISTFILES_BASE_URL = "https://distfiles.gentoo.org/distfiles"
DEFAULT_MAX_ARCHIVE_BYTES = 1_900_000_000  # < GitHub's 2 GiB (2,147,483,648 B) asset limit
GITHUB_HARD_ASSET_LIMIT = 2_000_000_000
USER_AGENT = "headless-phone-arch-source-collector/1.0"
MIN_ARCH_HG_VERSION = (7, 2, 6)
NANO_DIST_URL_RE = re.compile(r"^https?://www\.nano-editor\.org/dist/v\d+/([^/?#]+)$")
HG_VERSION_RE = re.compile(r"\(version\s+(\d+(?:\.\d+)+)")

SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+:~@-]*$")
SAFE_DEVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
BOOTSTRAP_GNULIB_REV_RE = re.compile(
    r"""^\s*(?:export\s+)?GNULIB_REVISION\s*=\s*['"]?([0-9a-fA-F]{40})['"]?(?:\s*(?:#.*)?)$""",
    re.MULTILINE,
)
BOOTSTRAP_GNULIB_URL_RE = re.compile(
    r"""^\s*(?:export\s+)?(?:GNULIB_URL|default_gnulib_url)\s*=\s*['"]?((?:https?|git)://[^\s'"#]+)['"]?(?:\s*(?:#.*)?)$""",
    re.MULTILINE,
)
LICENSE_TOKEN_RE = re.compile(r"\(|\)|\bAND\b|\bOR\b|\bWITH\b|[A-Za-z0-9][A-Za-z0-9._+:/-]*")
HEX_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

CHECKSUM_ALGOS: tuple[tuple[str, str, int], ...] = (
    ("b2sums", "blake2b", 128),
    ("sha512sums", "sha512", 128),
    ("sha256sums", "sha256", 64),
    ("sha1sums", "sha1", 40),
    ("md5sums", "md5", 32),
)

SIGNATURE_EXTENSIONS = (".sig", ".asc", ".sign", ".pgp")

# Conservative copyleft / source-sharing license identifier matcher (case-insensitive).
# Any license expression mentioning one of these (even inside an `OR` dual license)
# triggers complete corresponding-source archival.
COPYLEFT_ID_RE = re.compile(
    r"^(?:"
    r"A?L?GPL(?:-[0-9.]+(?:-(?:only|or-later))?|[0-9.]+)?|"
    r"GFDL(?:-[0-9.]+(?:-(?:only|or-later))?)?|"
    r"MPL(?:-[0-9.]+|[0-9.]+)?|"
    r"CDDL(?:-[0-9.]+)?|"
    r"EPL(?:-[0-9.]+)?|"
    r"CPL(?:-[0-9.]+)?|"
    r"EUPL(?:-[0-9.]+)?|"
    r"OSL(?:-[0-9.]+)?|"
    r"Sleepycat|"
    r"CC-BY-SA(?:-[0-9.]+)?|"
    r"OFL(?:-[0-9.]+)?|"
    r"CeCILL(?:-[A-Za-z0-9.]+)?|"
    r"QPL(?:-[0-9.]+)?|"
    r"RPL(?:-[0-9.]+)?|"
    r"CPAL(?:-[0-9.]+)?|"
    r"APSL(?:-[0-9.]+)?|"
    r"Artistic(?:-[0-9.]+(?:-[A-Za-z0-9.]+)?)?|"
    r"LPPL(?:-[0-9.]+)?|"
    r"NPL(?:-[0-9.]+)?|"
    r"SISSL(?:-[0-9.]+)?|"
    r"Reciprocal(?:-[0-9.]+)?"
    r")$",
    re.IGNORECASE,
)

# Strictly audited allowlist of purely permissive / public-domain license identifiers
# that impose no corresponding-source distribution requirement.
STRICT_PERMISSIVE_IDS: frozenset[str] = frozenset(
    {
        "0bsd",
        "afl-2.1",
        "apache",
        "apache-2.0",
        "beerware",
        "bsd",
        "bsd-2-clause",
        "bsd-2-clause-darwin",
        "bsd-2-clause-freebsd",
        "bsd-2-clause-netbsd",
        "bsd-2-clause-patent",
        "bsd-3-clause",
        "bsd-3-clause-attribution",
        "bsd-3-clause-clear",
        "bsd-3-clause-modification",
        "bsd-4-clause",
        "bsd-4-clause-uc",
        "bsl-1.0",
        "bzip2-1.0.6",
        "cc-pddc",
        "cc-pdm-1.0",
        "cc0-1.0",
        "curl",
        "fsfap",
        "fsfullr",
        "isc",
        "licenseref-public-domain",
        "licenseref-publicdomain",
        "licenseref-scancode-public-domain",
        "licenseref-sqlite",
        "licenseref-tz",
        "licenseref-unicode-3.0",
        "mit",
        "mit-0",
        "mit-open-group",
        "naist-2003",
        "ncsa",
        "oldap-2.8",
        "openssl",
        "psf-2.0",
        "python-2.0",
        "python-2.0.1",
        "unicode-3.0",
        "unicode-dfs-2016",
        "unicode-tou",
        "unlicense",
        "wtfpl",
        "x11",
        "zlib",
    }
)

# Redistributable non-copyleft linux-firmware license identifiers (ONLY eligible for
# pkgbase `linux-firmware` / `linux-firmware-*` when NO installed split package carries
# a copyleft license such as GPL-2.0-only).
FIRMWARE_LICENSE_IDS: frozenset[str] = frozenset(
    {
        "licenseref-amdgpu",
        "licenseref-atheros-firmware",
        "licenseref-broadcom",
        "licenseref-broadcom_bcm43xx",
        "licenseref-cirrus",
        "licenseref-dell",
        "licenseref-intel",
        "licenseref-marvell",
        "licenseref-mediatek",
        "licenseref-nvidia",
        "licenseref-open-ath9k-htc-firmware",
        "licenseref-qca",
        "licenseref-qcom",
        "licenseref-qualcommatheros",
        "licenseref-radeon",
        "licenseref-ralink",
        "licenseref-rtlwifi-firmware",
        "licenseref-ti-connectivity",
        "licenseref-whence",
    }
)

# Classifications that require complete corresponding source archival.
ARCHIVED_CLASSIFICATIONS: frozenset[str] = frozenset({"local", "copyleft", "custom-archived"})

LOCAL_DEV_ONLY_MARKER = "LOCAL DEVELOPMENT ONLY — NOT FOR PUBLIC REDISTRIBUTION"


class SourceCollectionError(RuntimeError):
    """Raised whenever corresponding-source resolution or verification fails closed."""


@dataclass(frozen=True)
class PackageRecord:
    name: str
    version: str
    licenses_raw: str
    licenses: tuple[str, ...]
    url: str
    pkgbase: str
    builddate: str
    repo: str = ""
    arch: str = ""


@dataclass(frozen=True)
class ParsedPkgbuild:
    pkgbase: str
    full_version: str
    arch: tuple[str, ...]
    source: tuple[str, ...]
    source_aarch64: tuple[str, ...]
    checksums: dict[str, tuple[str, ...]]
    checksums_aarch64: dict[str, tuple[str, ...]]
    raw_text: str


@dataclass(frozen=True)
class SourceEntry:
    raw: str
    dest: str
    url: str
    kind: str  # "local" | "http" | "git" | "hg"
    vcs_base_url: str = ""
    vcs_frag_kind: str = ""  # "tag" | "commit" | "revision" | "branch" | ""
    vcs_frag_val: str = ""
    checksums: dict[str, str] = field(default_factory=dict)


@dataclass
class ArchivedPackageResult:
    pkgbase: str
    version: str
    safe_dir_name: str
    classification: str
    origin: str  # "local" | "archlinuxarm/PKGBUILDs" | "arch-gitlab" | "sources.archlinux.org"
    origin_ref: str
    origin_url: str
    stage_dir: Path
    binaries: tuple[str, ...]
    licenses: tuple[str, ...]
    files: list[dict[str, Any]] = field(default_factory=list)
    archive_name: str = ""


def _validate_safe_token(value: str, label: str) -> None:
    if not value or not SAFE_TOKEN_RE.fullmatch(value) or ".." in value or "/" in value or "\\" in value:
        raise ValueError(f"invalid {label}: {value!r}")


def _validate_safe_filename(name: str, label: str = "filename") -> None:
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or name.startswith("-")
    ):
        raise ValueError(f"unsafe {label}: {name!r}")


def safe_version_slug(version: str) -> str:
    """Convert a pacman version string to a cross-platform filesystem-safe slug."""
    return version.replace(":", "_")


def gitlab_project_slug(pkgbase: str) -> str:
    """Convert an Arch pkgbase to its GitLab project path (matches Arch devtools)."""
    slug = re.sub(r"([A-Za-z0-9]+)\+([A-Za-z]+)", r"\1-\2", pkgbase)
    slug = slug.replace("+", "plus")
    slug = re.sub(r"[^A-Za-z0-9_.-]", "-", slug)
    slug = re.sub(r"[_-]{2,}", "-", slug)
    if slug == "tree":
        return "unix-tree"
    return slug


def gitlab_version_tag(version: str) -> str:
    """Convert a pacman version string (`[epoch:]pkgver-pkgrel`) to an Arch GitLab tag."""
    return version.replace(":", "-")


def read_manifest(path: Path) -> list[PackageRecord]:
    """Read and strictly validate a canonical 8-column pacman-manifest TSV."""
    packages: list[PackageRecord] = []
    seen_names: set[str] = set()
    pkgbase_versions: dict[str, str] = {}

    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
        header = next(reader, None)
        if header != list(COLUMNS):
            raise ValueError(f"{path}: expected columns {COLUMNS}, got {header!r}")

        expected_len = len(COLUMNS)
        for row in reader:
            if len(row) != expected_len:
                raise ValueError(f"{path}:{reader.line_num}: expected {expected_len} columns, got {len(row)}")
            name, version, licenses_raw, url, pkgbase, builddate, repo, arch = row

            if not all((name, version, pkgbase)) or not builddate.isdigit():
                raise ValueError(f"{path}:{reader.line_num}: invalid package record")
            _validate_safe_token(name, "package name")
            _validate_safe_token(version, "package version")
            _validate_safe_token(pkgbase, "pkgbase")
            if repo and repo not in ("core", "extra", "alarm", "aur", "local", "headless-phone"):
                raise ValueError(f"{path}:{reader.line_num}: unsupported repo {repo!r}")
            if name in seen_names:
                raise ValueError(f"{path}:{reader.line_num}: duplicate package {name}")
            prev_ver = pkgbase_versions.get(pkgbase)
            if prev_ver is not None and prev_ver != version:
                raise ValueError(
                    f"{path}:{reader.line_num}: conflicting versions for pkgbase {pkgbase!r}: "
                    f"{prev_ver!r} vs {version!r}"
                )
            pkgbase_versions[pkgbase] = version

            lic_stripped = licenses_raw.strip()
            if not lic_stripped:
                raise ValueError(f"{path}:{reader.line_num}: missing license for package {name!r}")
            if ";" in lic_stripped:
                lic_parts = tuple(part.strip() for part in lic_stripped.split(";"))
                if any(not p for p in lic_parts):
                    raise ValueError(f"{path}:{reader.line_num}: empty license entry for package {name!r}")
            else:
                lic_parts = (lic_stripped,)

            packages.append(
                PackageRecord(
                    name=name,
                    version=version,
                    licenses_raw=lic_stripped,
                    licenses=lic_parts,
                    url=url.strip(),
                    pkgbase=pkgbase,
                    builddate=builddate,
                    repo=repo,
                    arch=arch.strip(),
                )
            )
            seen_names.add(name)

    if not packages:
        raise ValueError(f"{path}: empty package manifest")
    return sorted(packages, key=lambda r: (r.name, r.version))


def parse_license_expression(expr: str) -> list[str]:
    """Validate an SPDX/Arch license expression and return its extracted license identifiers.

    Fails closed (raises ValueError) on empty strings, illegal characters, unbalanced
    parentheses, dangling operators, or malformed `WITH` clauses.
    """
    text = expr.strip()
    if not text:
        raise ValueError("empty license expression")

    # Reject any unexpected characters outside valid SPDX/Arch tokens and whitespace.
    pos = 0
    tokens: list[str] = []
    for match in LICENSE_TOKEN_RE.finditer(text):
        gap = text[pos : match.start()]
        if gap.strip():
            raise ValueError(f"invalid characters {gap.strip()!r} in license expression {expr!r}")
        tokens.append(match.group(0))
        pos = match.end()
    tail = text[pos:]
    if tail.strip():
        raise ValueError(f"invalid trailing characters {tail.strip()!r} in license expression {expr!r}")

    idx = 0
    ids: list[str] = []

    def parse_expr() -> None:
        nonlocal idx
        parse_term()
        while idx < len(tokens) and tokens[idx] in ("AND", "OR"):
            idx += 1
            parse_term()

    def parse_term() -> None:
        nonlocal idx
        if idx >= len(tokens):
            raise ValueError(f"unexpected end of license expression {expr!r}")
        tok = tokens[idx]
        if tok == "(":
            idx += 1
            parse_expr()
            if idx >= len(tokens) or tokens[idx] != ")":
                raise ValueError(f"unbalanced '(' in license expression {expr!r}")
            idx += 1
            return
        if tok in (")", "AND", "OR", "WITH"):
            raise ValueError(f"unexpected operator/token {tok!r} in license expression {expr!r}")
        ids.append(tok)
        idx += 1
        if idx < len(tokens) and tokens[idx] == "WITH":
            idx += 1
            if idx >= len(tokens) or tokens[idx] in ("(", ")", "AND", "OR", "WITH"):
                raise ValueError(f"missing exception after WITH in license expression {expr!r}")
            idx += 1

    parse_expr()
    if idx != len(tokens):
        raise ValueError(f"unexpected token {tokens[idx]!r} in license expression {expr!r}")
    return ids


def _is_first_party_pkgbase(pkgbase: str, records: list[PackageRecord]) -> bool:
    """Return True for first-party headless-phone-{system,device-*,kernel-*} and repo-hosted headless-btop packages."""
    if pkgbase == "headless-btop":
        return all(rec.name == "headless-btop" and rec.repo == "headless-phone" for rec in records)
    if not pkgbase.startswith("headless-phone-"):
        return False
    return all(rec.name.startswith("headless-phone-") for rec in records)


def classify_pkgbase(
    pkgbase: str,
    records: list[PackageRecord],
    *,
    is_local: bool = False,
) -> tuple[str, list[str]]:
    """Strictly classify a pkgbase across all its installed binary packages.

    Returns (classification, sorted_unique_license_ids) where classification is one of:
      - 'local': built from a local PKGBUILD in this repo (always archived)
      - 'first-party': headless-phone-{system,device-*,kernel-*} and repo-hosted headless-btop built from this repo (source in repo + kernel-source-*.tar.zst)
      - 'copyleft': at least one installed binary carries a copyleft license (archived)
      - 'firmware': non-copyleft linux-firmware split package(s) only (documented, skipped)
      - 'permissive': every license ID is in STRICT_PERMISSIVE_IDS (documented, skipped)
      - 'custom-archived': valid non-permissive/custom/unrecognized license (conservatively archived)

    Raises ValueError (fail closed) on missing or syntactically invalid license strings.
    """
    if not records:
        raise ValueError(f"no package records provided for {pkgbase!r}")

    all_ids: list[str] = []
    for rec in records:
        if not rec.licenses:
            raise ValueError(f"missing licenses for package {rec.name!r}")
        for expr in rec.licenses:
            all_ids.extend(parse_license_expression(expr))

    unique_ids = sorted(set(all_ids))

    if is_local or any(rec.repo == "local" for rec in records):
        return "local", unique_ids

    if _is_first_party_pkgbase(pkgbase, records):
        return "first-party", unique_ids

    if any(COPYLEFT_ID_RE.fullmatch(lid) for lid in unique_ids):
        return "copyleft", unique_ids

    lowered = {lid.lower() for lid in unique_ids}
    if (pkgbase == "linux-firmware" or pkgbase.startswith("linux-firmware-")) and lowered.issubset(
        FIRMWARE_LICENSE_IDS | STRICT_PERMISSIVE_IDS
    ):
        return "firmware", unique_ids

    if lowered.issubset(STRICT_PERMISSIVE_IDS):
        return "permissive", unique_ids

    return "custom-archived", unique_ids


def sha256_file(path: Path) -> str:
    return compute_file_digests(path, {"sha256"})["sha256"]


def compute_file_digests(path: Path, algos: set[str]) -> dict[str, str]:
    hashers = {algo: hashlib.new(algo) for algo in algos}
    with path.open("rb") as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            for h in hashers.values():
                h.update(chunk)
    return {algo: h.hexdigest() for algo, h in hashers.items()}


_STATIC_TOP_VAR_RE = re.compile(r"^(epoch|pkgver|pkgrel)=([^\s#;]+)", re.MULTILINE)
_DYNAMIC_VER_MUTATION_RE = re.compile(
    r"(?:^[ \t]+|[;&|]\s*)(?:epoch|pkgver|pkgrel)\+?=|^(?:epoch|pkgver|pkgrel)\+=",
    re.MULTILINE,
)


def _format_full_version(epoch: str, pkgver: str, pkgrel: str) -> str:
    """Format pacman full version omitting `0:` when epoch is empty or `'0'` (matching makepkg)."""
    return f"{epoch}:{pkgver}-{pkgrel}" if (epoch and epoch != "0") else f"{pkgver}-{pkgrel}"


def _static_pkgbuild_version_hint(pb_text: str) -> str | None:
    """Fast static pre-filter for literal top-level `epoch`/`pkgver`/`pkgrel` assignments.

    Returns the exact version string ONLY when top-level `pkgver`/`pkgrel`/`epoch` are
    plain unexpanded literals with no indented/conditional overrides or `+=` mutations.
    Returns `None` whenever dynamic evaluation is required so callers fall back to `parse_pkgbuild()`.
    """
    if _DYNAMIC_VER_MUTATION_RE.search(pb_text):
        return None
    vals: dict[str, str] = {}
    counts: dict[str, int] = {}
    for m in _STATIC_TOP_VAR_RE.finditer(pb_text):
        key, raw = m.group(1), m.group(2).strip()
        counts[key] = counts.get(key, 0) + 1
        if (raw.startswith("'") and raw.endswith("'")) or (raw.startswith('"') and raw.endswith('"')):
            raw = raw[1:-1]
        if any(ch in raw for ch in ("$", "`", "(", ")", "{", "}", "\\", "'", '"')):
            return None
        vals[key] = raw
    if counts.get("pkgver", 0) != 1 or counts.get("pkgrel", 0) != 1 or counts.get("epoch", 0) > 1:
        return None
    pkgver = vals.get("pkgver", "").strip()
    pkgrel = vals.get("pkgrel", "").strip()
    epoch = vals.get("epoch", "").strip()
    if not pkgver or not pkgrel:
        return None
    return _format_full_version(epoch, pkgver, pkgrel)


def parse_pkgbuild(pb_text: str, *, label: str = "<PKGBUILD>") -> ParsedPkgbuild:
    """Evaluate top-level PKGBUILD variables in a restricted, unprivileged bash sandbox.

    Runs `bash -r -e` with empty `PATH`, disabled shell builtins (`source`, `.`, `exec`,
    `eval`, `command`, `enable`, `read`, `mapfile`, etc.), a read-only empty working
    directory, and drops privileges to `nobody:nogroup` (65534:65534) if invoked as root.
    """
    preamble = (
        "set +u\n"
        "CARCH=aarch64\n"
        "enable -n source . exec eval command enable fc history pushd popd dirs "
        "umask ulimit trap kill jobs bg fg wait disown bind read mapfile readarray "
        "builtin hash suspend\n"
    )
    helper = r"""
unset -f printf 2>/dev/null || true
_emit_scalar() {
  printf 'S\0%s\0%s\0\n' "$1" "$2"
}
_emit_arr() {
  local name="$1"
  local ref="${name}[@]"
  printf 'A\0%s' "$name"
  local v
  for v in "${!ref}"; do
    printf '\0%s' "$v"
  done
  printf '\0\n'
}
_emit_scalar pkgbase "${pkgbase:-${pkgname[0]:-}}"
_emit_scalar epoch "${epoch:-}"
_emit_scalar pkgver "${pkgver:-}"
_emit_scalar pkgrel "${pkgrel:-}"
for _a in arch source source_aarch64 \
          b2sums b2sums_aarch64 sha512sums sha512sums_aarch64 \
          sha256sums sha256sums_aarch64 sha1sums sha1sums_aarch64 \
          md5sums md5sums_aarch64; do
  _emit_arr "$_a"
done
"""
    clean_text = pb_text.replace("\r\n", "\n")
    bash_bin = shutil.which("bash") or "/bin/bash"
    script_bytes = f"{preamble}\n{clean_text}\n{helper}".encode("utf-8")

    priv_kwargs: dict[str, Any] = {}
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
        priv_kwargs = {"user": 65534, "group": 65534, "extra_groups": []}

    with tempfile.TemporaryDirectory(prefix="hp-pb-") as td:
        os.chmod(td, 0o555)
        try:
            proc = subprocess.run(
                [bash_bin, "-r", "-e"],
                input=script_bytes,
                cwd=td,
                env={"PATH": "", "LC_ALL": "C", "HOME": td, "TMPDIR": td, "CARCH": "aarch64"},
                capture_output=True,
                timeout=15,
                check=False,
                **priv_kwargs,
            )
        finally:
            os.chmod(td, 0o700)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SourceCollectionError(f"failed to parse {label}: {err}")

    scalars: dict[str, str] = {}
    arrays: dict[str, tuple[str, ...]] = {}
    for raw_line in proc.stdout.split(b"\x00\n"):
        if not raw_line:
            continue
        fields = [part.decode("utf-8", errors="replace") for part in raw_line.split(b"\x00")]
        if fields[0] == "S" and len(fields) >= 3:
            scalars[fields[1]] = fields[2]
        elif fields[0] == "A" and len(fields) >= 2:
            arrays[fields[1]] = tuple(fields[2:])

    pkgbase = scalars.get("pkgbase", "").strip()
    epoch = scalars.get("epoch", "").strip()
    pkgver = scalars.get("pkgver", "").strip()
    pkgrel = scalars.get("pkgrel", "").strip()
    if not pkgbase or not pkgver or not pkgrel:
        raise SourceCollectionError(
            f"{label}: incomplete PKGBUILD version metadata (pkgbase={pkgbase!r}, pkgver={pkgver!r}, pkgrel={pkgrel!r})"
        )
    full_version = _format_full_version(epoch, pkgver, pkgrel)

    source = arrays.get("source", ())
    source_aarch64 = arrays.get("source_aarch64", ())
    checksums: dict[str, tuple[str, ...]] = {}
    checksums_aarch64: dict[str, tuple[str, ...]] = {}
    for sum_key, _algo, _hexlen in CHECKSUM_ALGOS:
        vals = arrays.get(sum_key, ())
        if vals:
            if len(vals) != len(source):
                raise SourceCollectionError(
                    f"{label}: {sum_key} length ({len(vals)}) != source length ({len(source)})"
                )
            checksums[sum_key] = vals
        vals_a64 = arrays.get(f"{sum_key}_aarch64", ())
        if vals_a64:
            if len(vals_a64) != len(source_aarch64):
                raise SourceCollectionError(
                    f"{label}: {sum_key}_aarch64 length ({len(vals_a64)}) != source_aarch64 length ({len(source_aarch64)})"
                )
            checksums_aarch64[sum_key] = vals_a64

    return ParsedPkgbuild(
        pkgbase=pkgbase,
        full_version=full_version,
        arch=arrays.get("arch", ()),
        source=source,
        source_aarch64=source_aarch64,
        checksums=checksums,
        checksums_aarch64=checksums_aarch64,
        raw_text=clean_text,
    )


def _strip_signed_query(text: str) -> str:
    if text.endswith("?signed"):
        return text[: -len("?signed")]
    if "?signed&" in text:
        return text.replace("?signed&", "?", 1)
    if "&signed" in text:
        return text.replace("&signed", "", 1)
    return text


def parse_source_entries(parsed: ParsedPkgbuild, *, allow_local_vcs: bool = False) -> list[SourceEntry]:
    """Parse PKGBUILD source + source_aarch64 arrays together with their per-entry checksums."""
    entries: list[SourceEntry] = []

    def add_group(sources: tuple[str, ...], sums_map: dict[str, tuple[str, ...]]) -> None:
        for idx, raw in enumerate(sources):
            entry_sums: dict[str, str] = {}
            for sum_key, algo, hexlen in CHECKSUM_ALGOS:
                if sum_key in sums_map:
                    digest = sums_map[sum_key][idx].strip()
                    if digest != "SKIP":
                        if not re.fullmatch(rf"[0-9a-fA-F]{{{hexlen}}}", digest):
                            raise SourceCollectionError(
                                f"{parsed.pkgbase}: invalid {sum_key}[{idx}] digest {digest!r}"
                            )
                        entry_sums[algo] = digest.lower()

            idx_cc = raw.find("::")
            idx_sl = raw.find("/")
            if idx_cc != -1 and (idx_sl == -1 or idx_cc < idx_sl):
                dest_override, raw_url = raw[:idx_cc], raw[idx_cc + 2 :]
            else:
                dest_override, raw_url = "", raw

            if "://" not in raw_url:
                dest = dest_override or raw_url
                _validate_safe_filename(dest, "local source filename")
                entries.append(SourceEntry(raw=raw, dest=dest, url=raw_url, kind="local", checksums=entry_sums))
                continue

            scheme = raw_url.split("://", 1)[0].lower()
            if scheme in ("https", "http", "ftp") or (allow_local_vcs and scheme == "file"):
                url_path = unquote(urlparse(raw_url).path)
                dest = dest_override or PurePosixPath(url_path).name
                _validate_safe_filename(dest, "download filename")
                entries.append(SourceEntry(raw=raw, dest=dest, url=raw_url, kind="http", checksums=entry_sums))
            elif scheme.startswith(("git+", "hg+")):
                vcs_kind = "git" if scheme.startswith("git+") else "hg"
                prefix_len = 4 if vcs_kind == "git" else 3
                base_schemes = ("https", "http", "git") if vcs_kind == "git" else ("https", "http")
                valid_ref_kinds = ("tag", "commit", "branch") if vcs_kind == "git" else ("tag", "revision", "branch")
                inner = raw_url[prefix_len:]
                inner_scheme = inner.split("://", 1)[0].lower()
                allowed_schemes = base_schemes + (("file",) if allow_local_vcs else ())
                if inner_scheme not in allowed_schemes:
                    raise SourceCollectionError(f"{parsed.pkgbase}: disallowed {vcs_kind} URL scheme in {raw!r}")
                base_url, frag = inner.split("#", 1) if "#" in inner else (inner, "")
                base_url = _strip_signed_query(base_url)
                frag = _strip_signed_query(frag)
                frag_kind, frag_val = "", ""
                if frag:
                    if "=" not in frag:
                        raise SourceCollectionError(f"{parsed.pkgbase}: invalid {vcs_kind} fragment in {raw!r}")
                    frag_kind, frag_val = frag.split("=", 1)
                    if frag_kind not in valid_ref_kinds:
                        raise SourceCollectionError(
                            f"{parsed.pkgbase}: unsupported {vcs_kind} ref type {frag_kind!r} in {raw!r}"
                        )
                    if (
                        not frag_val
                        or frag_val.startswith("-")
                        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in frag_val)
                    ):
                        raise SourceCollectionError(
                            f"{parsed.pkgbase}: unsafe or empty {vcs_kind} ref {frag_val!r} in {raw!r}"
                        )
                    if vcs_kind == "git" and frag_kind == "commit" and not HEX_COMMIT_RE.fullmatch(frag_val):
                        raise SourceCollectionError(
                            f"{parsed.pkgbase}: invalid git #commit={frag_val!r} in {raw!r} (must be hex SHA)"
                        )
                repo_name = PurePosixPath(unquote(urlparse(base_url).path).rstrip("/")).name
                if vcs_kind == "git" and repo_name.endswith(".git"):
                    repo_name = repo_name[:-4]
                dest = dest_override or repo_name
                _validate_safe_filename(dest, f"{vcs_kind} source name")
                entries.append(
                    SourceEntry(
                        raw=raw,
                        dest=dest,
                        url=raw_url,
                        kind=vcs_kind,
                        vcs_base_url=base_url,
                        vcs_frag_kind=frag_kind,
                        vcs_frag_val=frag_val,
                        checksums=entry_sums,
                    )
                )
            else:
                raise SourceCollectionError(f"{parsed.pkgbase}: unsupported source scheme {scheme!r} in {raw!r}")

    add_group(parsed.source, parsed.checksums)
    add_group(parsed.source_aarch64, parsed.checksums_aarch64)
    return entries


def _safe_extract_tar(
    tar_stream: tarfile.TarFile,
    dest_dir: Path,
    *,
    strip_components: int = 0,
) -> None:
    """Safely extract regular files, directories, and validated intra-root symlinks from a tar archive."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    pending_symlinks: list[tuple[list[str], str, str]] = []

    for member in tar_stream.getmembers():
        if member.name.startswith("/") or member.name.startswith("\\") or "\x00" in member.name:
            raise SourceCollectionError(f"unsafe absolute tar member path: {member.name!r}")
        raw_parts = [p for p in PurePosixPath(member.name).parts if p not in ("", ".")]
        if any(p == ".." for p in raw_parts):
            raise SourceCollectionError(f"path traversal in tar member: {member.name!r}")
        if len(raw_parts) <= strip_components:
            continue
        rel_parts = raw_parts[strip_components:]
        target = dest_root.joinpath(*rel_parts)
        resolved_parent = target.parent.resolve()
        try:
            resolved_parent.relative_to(dest_root)
        except ValueError as exc:
            raise SourceCollectionError(f"tar member escapes destination: {member.name!r}") from exc

        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        elif member.isfile():
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                raise SourceCollectionError(f"refusing to write through existing symlink: {member.name!r}")
            handle = tar_stream.extractfile(member)
            if handle is None:
                raise SourceCollectionError(f"could not read tar member: {member.name!r}")
            with handle, target.open("wb") as out:
                shutil.copyfileobj(handle, out, length=1024 * 1024)
            mode = 0o755 if (member.mode & 0o111) else 0o644
            target.chmod(mode)
        elif member.issym():
            pending_symlinks.append((rel_parts, member.name, member.linkname))
        elif member.islnk():
            raise SourceCollectionError(f"disallowed hardlink in archive: {member.name!r}")
        else:
            raise SourceCollectionError(f"disallowed special tar member: {member.name!r}")

    # Create validated intra-root symlinks only after all regular files/dirs are extracted.
    for rel_parts, orig_name, linkname in pending_symlinks:
        if not linkname or linkname.startswith("/") or linkname.startswith("\\") or "\x00" in linkname:
            raise SourceCollectionError(f"unsafe symlink target in archive: {orig_name!r} -> {linkname!r}")
        norm_rel = os.path.normpath(os.path.join(*rel_parts[:-1], linkname) if len(rel_parts) > 1 else linkname)
        if norm_rel == ".." or norm_rel.startswith("../") or norm_rel.startswith("/"):
            raise SourceCollectionError(f"symlink escapes destination: {orig_name!r} -> {linkname!r}")
        target = dest_root.joinpath(*rel_parts)
        link_resolved = (target.parent / linkname).resolve()
        try:
            link_resolved.relative_to(dest_root)
        except ValueError as exc:
            raise SourceCollectionError(f"symlink escapes destination: {orig_name!r} -> {linkname!r}") from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            target.unlink()
        target.symlink_to(linkname)


def _normalize_git_url(url: str) -> str:
    """Normalize a git URL for matching PKGBUILD sources against `.gitmodules` entries."""
    cleaned = _strip_signed_query(url.strip())
    if cleaned.startswith("git+"):
        cleaned = cleaned[4:]
    cleaned = cleaned.split("#", 1)[0]
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return f"{host}{path.lower()}"


def _parse_gitmodules(text: str) -> list[dict[str, str]]:
    """Parse `.gitmodules` INI content into a list of {name, path, url} dicts."""
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        m_sec = re.match(r'^\[submodule\s+"([^"]+)"\]$', line)
        if m_sec:
            current = {"name": m_sec.group(1), "path": "", "url": ""}
            entries.append(current)
            continue
        if current is not None and "=" in line:
            key, val = (p.strip() for p in line.split("=", 1))
            if key in ("path", "url"):
                current[key] = val
    return entries


def _parse_retry_after_seconds(headers: Any, fallback: float) -> float:
    """Parse RFC 9110 `Retry-After` (delta-seconds or HTTP-date), clamped to `[0.0, 30.0]`."""
    raw = headers.get("Retry-After") if headers is not None else None
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        try:
            return max(0.0, min(30.0, float(s)))
        except ValueError:
            pass
        try:
            dt = email.utils.parsedate_to_datetime(s)
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                delta = (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
                return max(0.0, min(30.0, delta))
        except (TypeError, ValueError, OverflowError):
            pass
    return min(30.0, fallback)


def _http_request_with_retry(
    url: str,
    reader: Callable[[Any], Any],
    *,
    headers: dict[str, str],
    timeout: int,
    retries: int,
    on_error: Callable[[], None] | None = None,
) -> Any:
    """Shared HTTP(S)/FTP retry/backoff wrapper handling 4xx fail-fast, Retry-After, and HTTPException."""
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return reader(resp)
        except urllib.error.HTTPError as exc:
            if on_error is not None:
                on_error()
            last_err = exc
            if 400 <= exc.code < 500 and exc.code != 429:
                raise
            if attempt < retries:
                time.sleep(_parse_retry_after_seconds(exc.headers, 2.0**attempt))
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            if on_error is not None:
                on_error()
            last_err = exc
            if attempt < retries:
                time.sleep(min(20.0, 2.0**attempt))
    assert last_err is not None
    raise last_err


def _http_get_bytes(url: str, *, timeout: int = 60, retries: int = 4) -> bytes:
    """Download bytes from an HTTP(S)/FTP URL with retry and backoff on transient failures."""
    return _http_request_with_retry(
        url,
        lambda resp: resp.read(),
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
        retries=retries,
    )


# Audited, cryptographically pinned fallbacks for sunset upstream dynamic-archive
# endpoints (e.g., pagure.io `/archive/<tag>/...` returning HTTP 404 since 2026).
# Substitution is ONLY allowed when BOTH `(url, algo, pkgbuild_declared_checksum)`
# AND the fetched git tag's 40-char commit SHA match an audited entry here.
PINNED_SUNSET_GIT_SOURCES: dict[tuple[str, str, str], tuple[str, str, str]] = {
    (
        "https://pagure.io/newt/archive/r0-52-25/newt-r0-52-25.tar.gz",
        "blake2b",
        "d6bdc09589e409687cc56a0a7e4e3d943e8026c769d9f95ef1e9af693b51c818"
        "af32700270d117c5796b52ed3f14417753e6db1e7377118054960721c3b9bb15",
    ): (
        "https://pagure.io/newt.git",
        "r0-52-25",
        "9b9e7e8936f51f83a7259c5f0a9b4ff909cbd39a",
    ),
}
RATE_LIMITED_GIT_HOSTS = frozenset({"sourceware.org", "git.savannah.gnu.org", "git.savannah.nongnu.org"})
TRANSIENT_GIT_ERR_RE = re.compile(
    r"(?:returned error:\s*(?:429|500|502|503|504)|HTTP\s+(?:429|500|502|503|504)|"
    r"Connection reset|Recv failure|Could not resolve|timed out|RPC failed|early EOF|"
    r"The remote end hung up unexpectedly)",
    re.IGNORECASE,
)


def _clean_git_env() -> dict[str, str]:
    """Environment for git archive matching makepkg's isolated git configuration."""
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["LC_ALL"] = "C"
    return env


def _clean_hg_env() -> dict[str, str]:
    """Environment for hg archive matching makepkg's isolated Mercurial configuration."""
    env = dict(os.environ)
    env["HGRCPATH"] = "/dev/null"
    env["HGPLAIN"] = "1"
    env["LC_ALL"] = "C"
    return env


def _detect_hg_version(hg_bin: str) -> tuple[int, ...] | None:
    """Parse `hg --version` into a numeric version tuple (e.g. `(7, 2, 6)`)."""
    try:
        out = subprocess.check_output([hg_bin, "--version"], env=_clean_hg_env(), text=True, stderr=subprocess.STDOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    m = HG_VERSION_RE.search(out)
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def _sanitize_git_attributes(repo_dir: Path) -> None:
    """Match makepkg (pacman 9548d6cc): override .gitattributes export-subst/export-ignore."""
    info_dir = repo_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    attrs = info_dir / "attributes"
    want = "* -export-subst -export-ignore\n"
    if not attrs.is_file() or attrs.read_text(encoding="utf-8", errors="replace") != want:
        attrs.write_text(want, encoding="utf-8")


def _http_download_to_file(url: str, dest: Path, *, timeout: int = 45, retries: int = 3) -> None:
    """Stream an HTTP(S)/FTP URL atomically to `dest` with truncation check and retry/backoff."""
    tmp_path = dest.parent / f".{dest.name}.part.{os.getpid()}.{threading.get_ident()}"

    def _stream(resp: Any) -> None:
        with tmp_path.open("wb") as out:
            raw_len = resp.headers.get("Content-Length") if hasattr(resp, "headers") and resp.headers else None
            expected_len = int(raw_len.strip()) if raw_len and raw_len.strip().isdigit() else None
            written = 0
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                written += len(chunk)
            if expected_len is not None and written != expected_len:
                raise http.client.IncompleteRead(b"", expected_len - written)
        os.replace(tmp_path, dest)

    _http_request_with_retry(
        url,
        _stream,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        timeout=timeout,
        retries=retries,
        on_error=lambda: tmp_path.unlink(missing_ok=True),
    )


def _fallback_urls_for(url: str) -> list[str]:
    """Return checksum-verified mirror URLs for known rate-limited/flaky upstream hosts."""
    for prefix in (
        "https://ftp.gnu.org/pub/gnu/",
        "http://ftp.gnu.org/pub/gnu/",
        "https://ftp.gnu.org/gnu/",
        "http://ftp.gnu.org/gnu/",
    ):
        if url.startswith(prefix):
            return ["https://ftpmirror.gnu.org/" + url[len(prefix) :], url]
    for prefix in (
        "https://gmplib.org/download/gmp/",
        "http://gmplib.org/download/gmp/",
    ):
        if url.startswith(prefix):
            rest = url[len(prefix) :]
            return [
                "https://ftpmirror.gnu.org/gmp/" + rest,
                "https://ftp.gnu.org/gnu/gmp/" + rest,
                url,
            ]
    m_nano = NANO_DIST_URL_RE.match(url)
    if m_nano:
        fname = m_nano.group(1)
        return [
            "https://ftpmirror.gnu.org/nano/" + fname,
            "https://ftp.gnu.org/gnu/nano/" + fname,
            url,
        ]
    return [url]


def _gentoo_distfiles_url(base_url: str, filename: str) -> str:
    """Return the Gentoo Distfiles BLAKE2b-bucketed mirror URL for `filename`."""
    bucket = hashlib.blake2b(filename.encode("utf-8"), digest_size=64).hexdigest()[:2]
    return f"{base_url.rstrip('/')}/{bucket}/{quote(filename, safe='')}"


def _looks_like_pgp_signature(path: Path) -> bool:
    """Validate that an unchecksummed detached signature file is genuine OpenPGP data (not HTML)."""
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > 1_048_576:
            return False
        data = path.read_bytes()
    except OSError:
        return False
    begin = data.find(b"-----BEGIN PGP SIGNATURE-----")
    if begin != -1 and b"-----END PGP SIGNATURE-----" in data[begin:]:
        prefix_lower = data[:begin].lower()
        return b"<html" not in prefix_lower and b"<!doctype" not in prefix_lower
    # RFC 4880 binary OpenPGP Signature packet (tag 2): old-format 0x88..0x8B or new-format 0xC2.
    return len(data) >= 32 and data[0] in (0x88, 0x89, 0x8A, 0x8B, 0xC2)


def _verify_checksums(digests: dict[str, str], expected: dict[str, str], context: str) -> None:
    for algo, want in expected.items():
        got = digests.get(algo)
        if got != want:
            raise SourceCollectionError(
                f"checksum mismatch ({algo}) for {context}: got {got!r}, want {want!r}"
            )


class ArchSourceCollector:
    """Resolves, verifies, and stages complete Arch Linux ARM corresponding sources."""

    def __init__(
        self,
        *,
        work_dir: Path,
        alarm_repo: str = DEFAULT_ALARM_REPO,
        gitlab_base_url: str = DEFAULT_GITLAB_BASE_URL,
        sources_base_url: str = DEFAULT_SOURCES_BASE_URL,
        distfiles_base_url: str | None = DEFAULT_DISTFILES_BASE_URL,
        allow_local_vcs: bool = False,
        http_get_bytes: Callable[[str], bytes] | None = None,
        http_download_file: Callable[[str, Path], None] | None = None,
    ) -> None:
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.alarm_repo_spec = alarm_repo
        self.gitlab_base_url = gitlab_base_url.rstrip("/")
        self.sources_base_url = sources_base_url.rstrip("/")
        self.distfiles_base_url = distfiles_base_url.rstrip("/") if distfiles_base_url else None
        self.allow_local_vcs = allow_local_vcs
        self._http_get_bytes = http_get_bytes or _http_get_bytes
        self._http_download_file = http_download_file or _http_download_to_file

        self._alarm_git_dir: Path | None = None
        self._alarm_head_sha: str = ""
        self._alarm_index: dict[str, list[str]] = {}
        self._alarm_lock = threading.Lock()
        self._vcs_locks: dict[str, threading.Lock] = {}
        self._vcs_locks_guard = threading.Lock()
        self._host_semaphores: dict[str, threading.Semaphore] = {}
        self._sources_tar_cache: dict[tuple[str, str], tuple[Path, str] | None] = {}
        self._sources_tar_lock = threading.Lock()

    def _get_host_semaphore(self, url: str) -> threading.Semaphore:
        host = (urlparse(url).hostname or "").lower()
        with self._vcs_locks_guard:
            sem = self._host_semaphores.get(host)
            if sem is None:
                limit = 1 if host in RATE_LIMITED_GIT_HOSTS else 3
                sem = threading.Semaphore(limit)
                self._host_semaphores[host] = sem
            return sem

    def _get_vcs_lock(self, key: str) -> threading.Lock:
        with self._vcs_locks_guard:
            lock = self._vcs_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._vcs_locks[key] = lock
            return lock

    def ensure_alarm_repo(self) -> Path:
        """Clone (blobless), refresh cached persistent clones, or open `archlinuxarm/PKGBUILDs` once."""
        with self._alarm_lock:
            if self._alarm_git_dir is not None:
                return self._alarm_git_dir

            local_candidate = Path(self.alarm_repo_spec)
            if local_candidate.exists():
                repo_dir = local_candidate.resolve()
            else:
                repo_dir = self.work_dir / "alarm-pkgbuilds"
                if not (repo_dir / ".git").exists() and not (repo_dir / "HEAD").exists():
                    subprocess.run(
                        [
                            "git",
                            "clone",
                            "--filter=blob:none",
                            "--no-checkout",
                            "--",
                            self.alarm_repo_spec,
                            str(repo_dir),
                        ],
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                else:
                    # Refresh persistent --work-dir cache so HEAD and _alarm_index never go stale.
                    subprocess.run(
                        ["git", "-C", str(repo_dir), "fetch", "--filter=blob:none", "--prune", "origin"],
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    sym = subprocess.run(
                        ["git", "-C", str(repo_dir), "symbolic-ref", "-q", "refs/remotes/origin/HEAD"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    ref_target = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "FETCH_HEAD"
                    if ref_target.startswith("-"):
                        raise SourceCollectionError(f"unsafe ALARM symbolic-ref: {ref_target!r}")
                    new_sha = subprocess.check_output(
                        ["git", "-C", str(repo_dir), "rev-parse", "--verify", ref_target],
                        text=True,
                    ).strip()
                    subprocess.run(
                        ["git", "-C", str(repo_dir), "update-ref", "HEAD", new_sha],
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )

            head_sha = subprocess.check_output(
                ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                text=True,
            ).strip()
            tree_files = subprocess.check_output(
                ["git", "-C", str(repo_dir), "ls-tree", "-r", "--name-only", head_sha],
                text=True,
            ).splitlines()
            index: dict[str, list[str]] = {}
            for rel in tree_files:
                parts = rel.split("/")
                if len(parts) == 3 and parts[0] in ("core", "extra", "alarm", "aur") and parts[2] == "PKGBUILD":
                    index.setdefault(parts[1], []).append(f"{parts[0]}/{parts[1]}")

            self._alarm_git_dir = repo_dir
            self._alarm_head_sha = head_sha
            self._alarm_index = index
            return repo_dir

    def _git_show_text(self, repo_dir: Path, spec: str) -> str:
        with self._alarm_lock:
            out = subprocess.check_output(
                ["git", "-C", str(repo_dir), "show", spec],
                stderr=subprocess.PIPE,
            )
        return out.decode("utf-8", errors="replace")

    def _resolve_alarm_recipe(
        self,
        pkgbase: str,
        version: str,
        repo_hint: str,
        dest_dir: Path,
    ) -> tuple[str, str, ParsedPkgbuild] | None:
        """Resolve exact `(pkgbase, version)` from `archlinuxarm/PKGBUILDs`.

        Returns `(commit_sha, rel_path, parsed_pkgbuild)` on exact match, or `None` if
        `pkgbase` is not maintained/overridden for aarch64 in ALARM. Fails closed if
        ALARM actively overrides the package for aarch64 (or `repo_hint` is alarm/aur)
        and no matching commit exists.
        """
        repo_dir = self.ensure_alarm_repo()
        candidates = list(self._alarm_index.get(pkgbase, ()))
        if not candidates:
            if repo_hint in ("alarm", "aur"):
                raise SourceCollectionError(
                    f"{pkgbase}={version} belongs to ALARM repo {repo_hint!r} but was not found in archlinuxarm/PKGBUILDs"
                )
            return None

        # Prefer manifest repo first.
        if repo_hint:
            candidates.sort(key=lambda p: (0 if p.startswith(f"{repo_hint}/") else 1, p))

        pkgver_only = version.split(":", 1)[-1].rsplit("-", 1)[0]
        saw_aarch64_override = False

        for rel_path in candidates:
            pb_path = f"{rel_path}/PKGBUILD"
            head_text = self._git_show_text(repo_dir, f"{self._alarm_head_sha}:{pb_path}")
            head_parsed = parse_pkgbuild(head_text, label=f"ALARM HEAD:{pb_path}")
            if head_parsed.pkgbase == pkgbase and head_parsed.full_version == version:
                self._extract_git_subdir(repo_dir, self._alarm_head_sha, rel_path, dest_dir)
                return self._alarm_head_sha, rel_path, head_parsed

            # Check whether this ALARM override applies only to 32-bit ARM.
            arm32_only = bool(head_parsed.arch) and set(head_parsed.arch).issubset({"arm", "armv6h", "armv7h"})
            if not arm32_only:
                saw_aarch64_override = True

            # Search commit history locally (commit graph is already present with --filter=blob:none).
            with self._alarm_lock:
                log_raw = subprocess.check_output(
                    ["git", "-C", str(repo_dir), "log", "-n", "300", "--format=%H%x00%s", "--", pb_path],
                    stderr=subprocess.PIPE,
                ).decode("utf-8", errors="replace")

            prioritized: list[str] = []
            secondary: list[str] = []
            for line in log_raw.splitlines():
                if "\x00" not in line:
                    continue
                sha, subj = line.split("\x00", 1)
                if sha == self._alarm_head_sha:
                    continue
                if version in subj or pkgver_only in subj:
                    prioritized.append(sha)
                else:
                    secondary.append(sha)

            checked = 0
            for sha in (*prioritized, *secondary[:35]):
                checked += 1
                if checked > 50:
                    break
                try:
                    pb_text = self._git_show_text(repo_dir, f"{sha}:{pb_path}")
                    static_ver = _static_pkgbuild_version_hint(pb_text)
                    if static_ver is not None and static_ver != version:
                        continue
                    parsed = parse_pkgbuild(pb_text, label=f"ALARM {sha[:12]}:{pb_path}")
                except (subprocess.CalledProcessError, SourceCollectionError):
                    continue
                if parsed.pkgbase == pkgbase and parsed.full_version == version:
                    self._extract_git_subdir(repo_dir, sha, rel_path, dest_dir)
                    return sha, rel_path, parsed

        if repo_hint in ("alarm", "aur") or saw_aarch64_override:
            raise SourceCollectionError(
                f"{pkgbase}={version} exists in archlinuxarm/PKGBUILDs ({candidates}) but no commit "
                f"matched exact version {version!r}; refusing to drop potential ARM patches"
            )
        return None

    def _extract_git_subdir(self, repo_dir: Path, commit: str, rel_path: str, dest_dir: Path) -> None:
        with self._alarm_lock:
            archive_bytes = subprocess.check_output(
                ["git", "-C", str(repo_dir), "archive", "--format=tar", commit, "--", rel_path],
                stderr=subprocess.PIPE,
            )
        depth = len(PurePosixPath(rel_path).parts)
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as tf:
            _safe_extract_tar(tf, dest_dir, strip_components=depth)

    def _resolve_gitlab_recipe(
        self,
        pkgbase: str,
        version: str,
        dest_dir: Path,
    ) -> tuple[str, str, ParsedPkgbuild] | None:
        """Fetch and verify exact-version Arch GitLab packaging repo archive."""
        slug = gitlab_project_slug(pkgbase)
        tag = gitlab_version_tag(version)
        url = (
            f"{self.gitlab_base_url}/{quote(slug, safe='')}/-/archive/"
            f"{quote(tag, safe='')}/{quote(slug, safe='')}-{quote(tag, safe='')}.tar.gz"
        )
        try:
            archive_bytes = self._http_get_bytes(url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise SourceCollectionError(f"GitLab fetch failed for {pkgbase}={version} ({url}): HTTP {exc.code}") from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise SourceCollectionError(f"GitLab fetch failed for {pkgbase}={version} ({url}): {exc}") from exc

        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            _safe_extract_tar(tf, dest_dir, strip_components=1)

        pb_path = dest_dir / "PKGBUILD"
        if not pb_path.is_file():
            raise SourceCollectionError(f"GitLab archive for {pkgbase}={version} missing PKGBUILD ({url})")
        parsed = parse_pkgbuild(pb_path.read_text(encoding="utf-8", errors="replace"), label=f"GitLab {slug}@{tag}")
        if parsed.pkgbase != pkgbase or parsed.full_version != version:
            raise SourceCollectionError(
                f"GitLab tag {slug}@{tag} version mismatch: expected {pkgbase}={version}, "
                f"got {parsed.pkgbase}={parsed.full_version}"
            )
        return tag, url, parsed

    def _fetch_official_sources_archive(self, pkgbase: str, version: str) -> tuple[Path, str] | None:
        """Download and cache an official `sources.archlinux.org` `.src.tar.gz` if available.

        Returns `(local_cache_path, remote_filename)` so provenance metadata records the exact
        downloaded remote filename (preserving `:` or epoch-stripped naming).
        """
        key = (pkgbase, version)
        with self._sources_tar_lock:
            if key in self._sources_tar_cache:
                return self._sources_tar_cache[key]

        no_epoch = version.split(":", 1)[-1]
        candidates = [f"{pkgbase}-{version}.src.tar.gz"]
        if no_epoch != version:
            candidates.append(f"{pkgbase}-{no_epoch}.src.tar.gz")

        cache_dir = self.work_dir / "arch-sources-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        found: tuple[Path, str] | None = None
        for fname in candidates:
            url = f"{self.sources_base_url}/{quote(fname, safe='')}"
            target = cache_dir / f"{pkgbase}-{safe_version_slug(version)}.src.tar.gz"
            try:
                self._http_download_file(url, target)
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
                target.unlink(missing_ok=True)
                continue

            # Verify inner PKGBUILD matches exact (pkgbase, version); let SourceCollectionError
            # (e.g. path traversal or malicious PKGBUILD) propagate fail-closed.
            try:
                with tempfile.TemporaryDirectory(prefix="hp-srcchk-") as td:
                    chk_dir = Path(td)
                    with tarfile.open(target, mode="r:gz") as tf:
                        _safe_extract_tar(tf, chk_dir, strip_components=1)
                    pb = chk_dir / "PKGBUILD"
                    if not pb.is_file():
                        target.unlink(missing_ok=True)
                        continue
                    parsed = parse_pkgbuild(pb.read_text(encoding="utf-8", errors="replace"), label=fname)
                    if parsed.pkgbase == pkgbase and parsed.full_version == version:
                        found = (target, fname)
                        break
                    target.unlink(missing_ok=True)
            except (tarfile.TarError, EOFError, OSError):
                target.unlink(missing_ok=True)
                continue

        with self._sources_tar_lock:
            self._sources_tar_cache[key] = found
        return found

    def _ensure_bare_git_repo(self, base_url: str) -> tuple[Path, threading.Lock]:
        key = "git:" + base_url
        lock = self._get_vcs_lock(key)
        cache_root = self.work_dir / "git-cache"
        cache_root.mkdir(parents=True, exist_ok=True)
        repo_dir = cache_root / f"{hashlib.sha256(base_url.encode('utf-8')).hexdigest()[:24]}.git"
        with lock:
            if not (repo_dir / "HEAD").is_file():
                repo_dir.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", "--bare", "--", str(repo_dir)], check=True, capture_output=True)
                subprocess.run(
                    ["git", "-C", str(repo_dir), "remote", "add", "origin", "--", base_url],
                    check=True,
                    capture_output=True,
                )
            _sanitize_git_attributes(repo_dir)
        return repo_dir, lock

    def _run_vcs_net_with_retry(
        self,
        cmd: list[str],
        base_url: str,
        *,
        retries: int = 4,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        sem = self._get_host_semaphore(base_url)
        last_proc: subprocess.CompletedProcess[str] | None = None
        for attempt in range(1, retries + 1):
            with sem:
                proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
            last_proc = proc
            if proc.returncode == 0:
                return proc
            if attempt < retries and TRANSIENT_GIT_ERR_RE.search(proc.stderr):
                time.sleep(min(30.0, 2.5**attempt))
                continue
            return proc
        assert last_proc is not None
        return last_proc

    def _fetch_git_ref(
        self,
        repo_dir: Path,
        lock: threading.Lock,
        frag_kind: str,
        frag_val: str,
        context: str,
        *,
        base_url: str = "",
        allow_git_proto_fallback: bool = False,
    ) -> str:
        """Fetch an exact git tag or commit into the bare cache repo; return verified object ref."""
        if not frag_val or frag_val.startswith("-"):
            raise SourceCollectionError(f"unsafe git ref {frag_val!r} for {context}")
        if frag_kind == "commit" and not HEX_COMMIT_RE.fullmatch(frag_val):
            raise SourceCollectionError(f"invalid git commit {frag_val!r} for {context}")
        if frag_kind not in ("tag", "commit"):
            raise SourceCollectionError(f"unsupported git ref kind {frag_kind!r} for {context}")

        remotes: list[str] = ["origin"]
        if allow_git_proto_fallback and base_url.startswith("https://"):
            remotes.append("git://" + base_url[len("https://") :])

        if frag_kind == "tag":
            ref_name = f"refs/tags/{frag_val}"
            check_cmd = ["git", "-C", str(repo_dir), "rev-parse", "--verify", "--quiet", f"{ref_name}^{{commit}}"]

            def _attempts_for(remote: str) -> list[list[str]]:
                return [
                    ["git", "-C", str(repo_dir), "fetch", "--no-tags", "--depth=1", "--", remote, f"{ref_name}:{ref_name}"],
                    ["git", "-C", str(repo_dir), "fetch", "--no-tags", "--", remote, f"{ref_name}:{ref_name}"],
                    ["git", "-C", str(repo_dir), "fetch", "--tags", "--", remote],
                ]
        else:
            check_cmd = ["git", "-C", str(repo_dir), "cat-file", "-e", f"{frag_val}^{{commit}}"]

            def _attempts_for(remote: str) -> list[list[str]]:
                return [
                    ["git", "-C", str(repo_dir), "fetch", "--no-tags", "--depth=1", "--", remote, frag_val],
                    ["git", "-C", str(repo_dir), "fetch", "--no-tags", "--", remote, frag_val],
                    ["git", "-C", str(repo_dir), "fetch", "--tags", "--", remote, "+refs/heads/*:refs/remotes/origin/*"],
                ]

        with lock:
            if subprocess.run(check_cmd, capture_output=True, check=False).returncode != 0:
                fetched = False
                last_err = ""
                for remote in remotes:
                    for cmd in _attempts_for(remote):
                        p = self._run_vcs_net_with_retry(cmd, base_url or remote)
                        if p.returncode == 0 and subprocess.run(check_cmd, capture_output=True, check=False).returncode == 0:
                            fetched = True
                            break
                        last_err = p.stderr.strip()
                    if fetched:
                        break
                if not fetched:
                    raise SourceCollectionError(f"git {frag_kind} fetch failed for {context} ({frag_val}): {last_err}")

            if frag_kind == "tag":
                # Anti-forgery check matching makepkg's git.sh.
                tag_check = subprocess.check_output(
                    ["git", "-C", str(repo_dir), "tag", "-l", "--format=%(tag)", "--", frag_val],
                    text=True,
                ).strip()
                if tag_check and tag_check != frag_val:
                    raise SourceCollectionError(f"forged git tag for {context}: expected {frag_val!r}, got {tag_check!r}")
                return ref_name

            return subprocess.check_output(
                ["git", "-C", str(repo_dir), "rev-parse", "--verify", f"{frag_val}^{{commit}}"],
                text=True,
            ).strip()

    @staticmethod
    def _stream_archive_to_zst(
        vcs_cmd: list[str],
        out_zst: Path,
        algos: set[str],
        *,
        env: dict[str, str],
        label: str,
    ) -> dict[str, str]:
        """Stream uncompressed tar from `vcs_cmd` while hashing raw tar bytes and compressing to zst."""
        hashers = {algo: hashlib.new(algo) for algo in algos}
        tmp_zst = out_zst.parent / f".{out_zst.name}.part.{os.getpid()}.{threading.get_ident()}"
        vcs_proc = subprocess.Popen(vcs_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        zstd_proc = subprocess.Popen(
            ["zstd", "-q", "-T0", "-o", str(tmp_zst)],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert vcs_proc.stdout is not None and zstd_proc.stdin is not None
        try:
            while True:
                chunk = vcs_proc.stdout.read(1024 * 1024)
                if not chunk:
                    break
                for h in hashers.values():
                    h.update(chunk)
                zstd_proc.stdin.write(chunk)
            zstd_proc.stdin.close()
            vcs_err = vcs_proc.stderr.read().decode("utf-8", errors="replace") if vcs_proc.stderr else ""
            zstd_err = zstd_proc.stderr.read().decode("utf-8", errors="replace") if zstd_proc.stderr else ""
            vcs_rc = vcs_proc.wait()
            zstd_rc = zstd_proc.wait()
            if vcs_rc != 0:
                raise SourceCollectionError(f"{label} failed: {vcs_err.strip()}")
            if zstd_rc != 0:
                raise SourceCollectionError(f"zstd compression failed for {out_zst.name}: {zstd_err.strip()}")
            os.replace(tmp_zst, out_zst)
        except Exception:
            tmp_zst.unlink(missing_ok=True)
            for proc in (vcs_proc, zstd_proc):
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            raise
        finally:
            for stream in (vcs_proc.stdout, vcs_proc.stderr, zstd_proc.stdin, zstd_proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        return {algo: h.hexdigest() for algo, h in hashers.items()}

    def _archive_and_hash_git(
        self,
        repo_dir: Path,
        lock: threading.Lock,
        ref: str,
        out_zst: Path,
        algos: set[str],
        *,
        prefix: str = "",
    ) -> tuple[dict[str, str], list[dict[str, str]]]:
        """Run `git -c core.abbrev=no archive --format tar <ref>`, hash raw tar bytes, compress to zst,
        and inspect any `.gitmodules` + `160000 commit` gitlink entries.
        """
        if not ref or ref.startswith("-"):
            raise SourceCollectionError(f"unsafe git archive ref: {ref!r}")
        git_cmd = ["git", "-c", "core.abbrev=no", "-C", str(repo_dir), "archive", "--format", "tar"]
        if prefix:
            git_cmd.append(f"--prefix={prefix}")
        git_cmd.extend([ref, "--"])

        with lock:
            _sanitize_git_attributes(repo_dir)
            digests = self._stream_archive_to_zst(
                git_cmd, out_zst, algos, env=_clean_git_env(), label=f"git archive ({ref})"
            )

            # Collect pinned gitlink submodules (`160000 commit <sha> <path>`) + `.gitmodules`,
            # as well as GNU bootstrap's pinned `GNULIB_REVISION=<40-char-sha>` in `bootstrap.conf`
            # (used by GNU packages like inetutils when gnulib is supplied via `GNULIB_REFDIR`).
            submodules: list[dict[str, str]] = []
            ls_out = subprocess.check_output(
                ["git", "-C", str(repo_dir), "ls-tree", "-r", ref, "--"],
                text=True,
                errors="replace",
            )
            gitlinks: dict[str, str] = {}
            has_bootstrap_conf = False
            for line in ls_out.splitlines():
                if line.startswith("100") and line.endswith("\tbootstrap.conf"):
                    has_bootstrap_conf = True
                if not line.startswith("160000 commit "):
                    continue
                head, _, path = line.partition("\t")
                parts = head.split()
                if len(parts) == 3 and path:
                    gitlinks[path] = parts[2]

            if gitlinks:
                gm_proc = subprocess.run(
                    ["git", "-C", str(repo_dir), "show", f"{ref}:.gitmodules"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                )
                gm_by_path: dict[str, dict[str, str]] = {}
                if gm_proc.returncode == 0:
                    for item in _parse_gitmodules(gm_proc.stdout):
                        if item["path"]:
                            gm_by_path[item["path"]] = item
                for sub_path, sub_commit in sorted(gitlinks.items()):
                    gm = gm_by_path.get(sub_path, {})
                    submodules.append(
                        {
                            "path": sub_path,
                            "name": gm.get("name", PurePosixPath(sub_path).name),
                            "url": gm.get("url", ""),
                            "commit": sub_commit,
                            "pin_source": "gitlink",
                        }
                    )

            if has_bootstrap_conf and "gnulib" not in gitlinks:
                bc_proc = subprocess.run(
                    ["git", "-C", str(repo_dir), "show", f"{ref}:bootstrap.conf"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                )
                if bc_proc.returncode == 0:
                    revs = {m.lower() for m in BOOTSTRAP_GNULIB_REV_RE.findall(bc_proc.stdout)}
                    if len(revs) == 1:
                        url_match = BOOTSTRAP_GNULIB_URL_RE.search(bc_proc.stdout)
                        submodules.append(
                            {
                                "path": "gnulib",
                                "name": "gnulib",
                                "url": url_match.group(1) if url_match else "",
                                "commit": next(iter(revs)),
                                "pin_source": "bootstrap.conf:GNULIB_REVISION",
                            }
                        )

        return digests, submodules

    def _archive_and_hash_hg(
        self,
        base_url: str,
        dest_name: str,
        frag_kind: str,
        frag_val: str,
        out_zst: Path,
        algos: set[str],
        context: str,
    ) -> tuple[dict[str, str], str]:
        """Clone/pull Mercurial repo and verify `hg archive --type tar --rev <ref> -` checksums.

        The repo directory basename MUST match `dest_name` (e.g. `nss`) because `hg archive`
        uses `<basename(repo_dir)>-<shortnode>/` as its tar prefix, matching makepkg.
        """
        hg_bin = shutil.which("hg")
        if not hg_bin:
            raise SourceCollectionError(
                f"mercurial (`hg`) is required to archive hg+ source for {context} ({base_url})"
            )
        if frag_kind not in ("tag", "revision") or not frag_val or frag_val.startswith("-"):
            raise SourceCollectionError(f"hg+ source for {context} must pin #tag= or #revision= (got {frag_kind!r})")

        key = f"hg:{base_url}:{dest_name}"
        lock = self._get_vcs_lock(key)
        cache_root = self.work_dir / "hg-cache" / hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:24]
        cache_root.mkdir(parents=True, exist_ok=True)
        repo_dir = cache_root / dest_name
        hg_env = _clean_hg_env()

        with lock:
            if not (repo_dir / ".hg").is_dir():
                p = self._run_vcs_net_with_retry(
                    [hg_bin, "clone", "-U", "--", base_url, str(repo_dir)], base_url, env=hg_env
                )
                if p.returncode != 0:
                    raise SourceCollectionError(f"hg clone failed for {context} ({base_url}): {p.stderr.strip()}")
            else:
                chk = subprocess.run(
                    [hg_bin, "--repository", str(repo_dir), "log", "-r", frag_val, "--template", "{node}"],
                    env=hg_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if chk.returncode != 0:
                    p = self._run_vcs_net_with_retry(
                        [hg_bin, "--repository", str(repo_dir), "pull", "--", base_url], base_url, env=hg_env
                    )
                    if p.returncode != 0:
                        raise SourceCollectionError(f"hg pull failed for {context} ({base_url}): {p.stderr.strip()}")

            digests = self._stream_archive_to_zst(
                [hg_bin, "--repository", str(repo_dir), "archive", "--type", "tar", "--rev", frag_val, "--", "-"],
                out_zst,
                algos,
                env=hg_env,
                label=f"hg archive ({context})",
            )

        return digests, hg_bin

    def _match_submodule_commit(
        self,
        entry: SourceEntry,
        submodules: list[dict[str, str]],
        pkgbuild_text: str,
    ) -> dict[str, str] | None:
        """Match a bare `git+` source entry to a parent repo's pinned `160000 commit` gitlink."""
        if not submodules:
            return None

        want_norm = _normalize_git_url(entry.vcs_base_url)
        want_name = entry.dest.lower()

        # 1. Exact normalized URL match against `.gitmodules`.
        url_matches = [s for s in submodules if s["url"] and _normalize_git_url(s["url"]) == want_norm]
        if len(url_matches) == 1:
            return url_matches[0]

        # 2. Match explicit PKGBUILD `submodule.<path>.url` or `submodule set-url <path>` targeting dest.
        escaped_dest = re.escape(entry.dest)
        pb_paths: set[str] = set()
        for m in re.finditer(
            rf'submodule\."?([^"\s]+)"?\.url\s+[^\n]*?/{escaped_dest}(?:["\'\s]|$)',
            pkgbuild_text,
        ):
            pb_paths.add(m.group(1))
        for m in re.finditer(
            rf'submodule\s+set-url\s+"?([^"\s]+)"?\s+[^\n]*?/{escaped_dest}(?:["\'\s]|$)',
            pkgbuild_text,
        ):
            pb_paths.add(m.group(1))
        if pb_paths:
            pb_matches = [s for s in submodules if s["path"] in pb_paths or s["name"] in pb_paths]
            if len(pb_matches) == 1:
                return pb_matches[0]

        # 3. Basename match against submodule path, name, or URL stem.
        want_url_stem = PurePosixPath(want_norm).name.lower() if want_norm else ""
        name_matches = [
            s
            for s in submodules
            if (
                s.get("pin_source") != "bootstrap.conf:GNULIB_REVISION"
                or want_name == "gnulib"
                or want_url_stem == "gnulib"
            )
            and (
                PurePosixPath(s["path"]).name.lower() == want_name
                or s["name"].lower() == want_name
                or (s["url"] and PurePosixPath(_normalize_git_url(s["url"])).name == want_name)
                or (s.get("pin_source") == "bootstrap.conf:GNULIB_REVISION" and want_url_stem == "gnulib")
            )
        ]
        if len(name_matches) == 1:
            return name_matches[0]

        return None

    @staticmethod
    def _finalize_archived_package(
        *,
        pkgbase: str,
        version: str,
        safe_dir: str,
        classification: str,
        origin: str,
        origin_ref: str,
        origin_url: str,
        pkg_stage: Path,
        binaries: tuple[str, ...],
        licenses: tuple[str, ...],
        files: list[dict[str, Any]],
    ) -> ArchivedPackageResult:
        meta = {
            "pkgbase": pkgbase,
            "version": version,
            "classification": classification,
            "origin": origin,
            "origin_ref": origin_ref,
            "origin_url": origin_url,
            "binaries": list(binaries),
            "licenses": list(licenses),
            "files": files,
        }
        (pkg_stage / "SOURCE-METADATA.json").write_text(
            json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return ArchivedPackageResult(
            pkgbase=pkgbase,
            version=version,
            safe_dir_name=safe_dir,
            classification=classification,
            origin=origin,
            origin_ref=origin_ref,
            origin_url=origin_url,
            stage_dir=pkg_stage,
            binaries=binaries,
            licenses=licenses,
            files=files,
        )

    def collect_package(
        self,
        pkgbase: str,
        version: str,
        records: list[PackageRecord],
        classification: str,
        *,
        sources_dir: Path | None,
        stage_root: Path,
    ) -> ArchivedPackageResult:
        """Resolve, verify, and stage one complete source package directory."""
        safe_dir = f"{pkgbase}-{safe_version_slug(version)}"
        pkg_stage = stage_root / safe_dir
        if pkg_stage.exists():
            shutil.rmtree(pkg_stage)
        pkg_stage.mkdir(parents=True, exist_ok=True)

        binaries = tuple(sorted(r.name for r in records))
        licenses = tuple(sorted({expr for r in records for expr in r.licenses}))
        repo_hint = next((r.repo for r in records if r.repo), "")

        # 1. Local PKGBUILD (`makepkg --allsource` output).
        if classification == "local":
            local_match = self._find_local_source_archive(pkgbase, version, sources_dir)
            if local_match is None:
                raise SourceCollectionError(
                    f"local package {pkgbase}={version} missing matching .src.tar.* archive in {sources_dir}"
                )
            self._verify_local_src_archive(local_match, pkgbase, version)
            dest_file = pkg_stage / local_match.name
            shutil.copy2(local_match, dest_file)
            dest_file.chmod(0o644)
            file_entry = {
                "filename": dest_file.name,
                "size": dest_file.stat().st_size,
                "sha256": sha256_file(dest_file),
                "source_kind": "local-allsource",
            }
            return self._finalize_archived_package(
                pkgbase=pkgbase,
                version=version,
                safe_dir=safe_dir,
                classification=classification,
                origin="local",
                origin_ref=local_match.name,
                origin_url="local",
                pkg_stage=pkg_stage,
                binaries=binaries,
                licenses=licenses,
                files=[file_entry],
            )

        # 2. Prefer archlinuxarm/PKGBUILDs (exact commit match), else Arch GitLab tag,
        #    else official sources.archlinux.org `.src.tar.gz`.
        origin = ""
        origin_ref = ""
        origin_url = ""
        parsed: ParsedPkgbuild | None = None

        alarm_res = self._resolve_alarm_recipe(pkgbase, version, repo_hint, pkg_stage)
        if alarm_res is not None:
            commit_sha, rel_path, parsed = alarm_res
            origin = "archlinuxarm/PKGBUILDs"
            origin_ref = f"{commit_sha}:{rel_path}"
            origin_url = f"https://github.com/archlinuxarm/PKGBUILDs/tree/{commit_sha}/{rel_path}"
        else:
            gl_res = self._resolve_gitlab_recipe(pkgbase, version, pkg_stage)
            if gl_res is not None:
                tag, gl_url, parsed = gl_res
                origin = "arch-gitlab"
                origin_ref = tag
                origin_url = gl_url
            else:
                official_res = self._fetch_official_sources_archive(pkgbase, version)
                if official_res is None:
                    raise SourceCollectionError(
                        f"could not resolve exact recipe for {pkgbase}={version} from ALARM, Arch GitLab, "
                        f"or sources.archlinux.org"
                    )
                official_src_tar, official_remote_name = official_res
                with tarfile.open(official_src_tar, mode="r:gz") as tf:
                    _safe_extract_tar(tf, pkg_stage, strip_components=1)
                pb_path = pkg_stage / "PKGBUILD"
                parsed = parse_pkgbuild(
                    pb_path.read_text(encoding="utf-8", errors="replace"), label=official_remote_name
                )
                if parsed.pkgbase != pkgbase or parsed.full_version != version:
                    raise SourceCollectionError(
                        f"official source archive {official_remote_name} mismatch: "
                        f"got {parsed.pkgbase}={parsed.full_version}, expected {pkgbase}={version}"
                    )
                origin = "sources.archlinux.org"
                origin_ref = official_remote_name
                origin_url = f"{self.sources_base_url}/{quote(official_remote_name, safe='')}"

        assert parsed is not None
        source_entries = parse_source_entries(parsed, allow_local_vcs=self.allow_local_vcs)
        verified_files: list[dict[str, Any]] = []
        discovered_submodules: list[dict[str, str]] = []
        bare_git_entries: list[SourceEntry] = []

        # Pass 1: local files, HTTP/FTP downloads, pinned git+, pinned hg+.
        for entry in source_entries:
            context = f"{pkgbase}={version} ({entry.dest})"
            if entry.kind == "local":
                raw_path = pkg_stage / entry.dest
                if raw_path.is_symlink():
                    raise SourceCollectionError(f"local source must not be a symlink: {context}")
                fpath = raw_path.resolve()
                try:
                    fpath.relative_to(pkg_stage.resolve())
                except ValueError as exc:
                    raise SourceCollectionError(f"local source escapes recipe dir: {context}") from exc
                if not fpath.is_file():
                    raise SourceCollectionError(f"missing local source file {entry.dest!r} in {context}")
                if entry.checksums:
                    digests = compute_file_digests(fpath, set(entry.checksums) | {"sha256"})
                    _verify_checksums(digests, entry.checksums, context)
                    fsha = digests["sha256"]
                else:
                    fsha = sha256_file(fpath)
                verified_files.append(
                    {
                        "filename": entry.dest,
                        "size": fpath.stat().st_size,
                        "sha256": fsha,
                        "source_kind": "packaging-local",
                        "verified_checksums": entry.checksums,
                    }
                )
            elif entry.kind == "http":
                is_sig = entry.dest.lower().endswith(SIGNATURE_EXTENSIONS)
                if not entry.checksums and not is_sig:
                    raise SourceCollectionError(
                        f"upstream file {context} has no non-SKIP cryptographic checksum in PKGBUILD"
                    )
                fpath = pkg_stage / entry.dest
                pagure_meta: dict[str, Any] | None = None
                if not fpath.is_file():
                    pagure_meta = self._download_http_with_fallbacks(
                        entry,
                        fpath,
                        pkgbase=pkgbase,
                        version=version,
                        allow_arch_sources_fallback=(origin != "archlinuxarm/PKGBUILDs" or bool(entry.checksums)),
                        is_sig=is_sig,
                    )
                if pagure_meta is not None:
                    verified_files.append(pagure_meta)
                else:
                    digests = compute_file_digests(fpath, set(entry.checksums) | {"sha256"})
                    _verify_checksums(digests, entry.checksums, context)
                    fpath.chmod(0o644)
                    verified_files.append(
                        {
                            "filename": entry.dest,
                            "size": fpath.stat().st_size,
                            "sha256": digests["sha256"],
                            "source_kind": "signature" if is_sig else "upstream-file",
                            "url": entry.url,
                            "verified_checksums": entry.checksums,
                        }
                    )
            elif entry.kind == "git":
                if not entry.vcs_frag_kind:
                    bare_git_entries.append(entry)
                    continue
                if entry.vcs_frag_kind == "branch":
                    raise SourceCollectionError(
                        f"floating git #branch={entry.vcs_frag_val!r} is not allowed for {context}"
                    )
                if entry.vcs_frag_kind == "tag" and not entry.checksums:
                    raise SourceCollectionError(
                        f"git #tag={entry.vcs_frag_val!r} source for {context} has no PKGBUILD checksum"
                    )
                if entry.vcs_frag_kind == "commit" and not entry.checksums and not HEX40_RE.fullmatch(entry.vcs_frag_val):
                    raise SourceCollectionError(
                        f"git #commit={entry.vcs_frag_val!r} for {context} must be a 40-char SHA or have a PKGBUILD checksum"
                    )
                safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "_", entry.vcs_frag_val)[:48]
                out_name = f"{entry.dest}-{safe_ref}.tar.zst"
                out_path = pkg_stage / out_name
                # If extracted from official .src.tar.gz, a bare repo directory `<dest>/` may already exist.
                bundled_git = pkg_stage / entry.dest
                if bundled_git.is_dir() and (bundled_git / "HEAD").is_file():
                    repo_dir = bundled_git
                    lock = threading.Lock()
                    ref = f"refs/tags/{entry.vcs_frag_val}" if entry.vcs_frag_kind == "tag" else entry.vcs_frag_val
                    digests, subs = self._archive_and_hash_git(repo_dir, lock, ref, out_path, set(entry.checksums))
                    shutil.rmtree(bundled_git)
                else:
                    repo_dir, lock = self._ensure_bare_git_repo(entry.vcs_base_url)
                    ref = self._fetch_git_ref(
                        repo_dir,
                        lock,
                        entry.vcs_frag_kind,
                        entry.vcs_frag_val,
                        context,
                        base_url=entry.vcs_base_url,
                        allow_git_proto_fallback=bool(entry.checksums),
                    )
                    digests, subs = self._archive_and_hash_git(repo_dir, lock, ref, out_path, set(entry.checksums))
                _verify_checksums(digests, entry.checksums, context)
                out_path.chmod(0o644)
                discovered_submodules.extend(subs)
                verified_files.append(
                    {
                        "filename": out_name,
                        "size": out_path.stat().st_size,
                        "sha256": sha256_file(out_path),
                        "source_kind": "git-archive",
                        "url": entry.vcs_base_url,
                        "ref": f"{entry.vcs_frag_kind}={entry.vcs_frag_val}",
                        "verified_checksums": entry.checksums,
                    }
                )
            elif entry.kind == "hg":
                if not entry.checksums:
                    raise SourceCollectionError(f"hg+ source for {context} has no PKGBUILD checksum")
                safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "_", entry.vcs_frag_val)[:48]
                out_name = f"{entry.dest}-{safe_ref}.tar.zst"
                out_path = pkg_stage / out_name
                digests, hg_bin = self._archive_and_hash_hg(
                    entry.vcs_base_url,
                    entry.dest,
                    entry.vcs_frag_kind,
                    entry.vcs_frag_val,
                    out_path,
                    set(entry.checksums),
                    context,
                )
                try:
                    _verify_checksums(digests, entry.checksums, context)
                except SourceCollectionError as exc:
                    out_path.unlink(missing_ok=True)
                    hg_ver = _detect_hg_version(hg_bin)
                    if hg_ver is not None and hg_ver < MIN_ARCH_HG_VERSION:
                        ver_str = ".".join(str(p) for p in hg_ver)
                        min_str = ".".join(str(p) for p in MIN_ARCH_HG_VERSION)
                        raise SourceCollectionError(
                            f"{exc} (detected Mercurial {ver_str}; Arch PKGBUILDs built with "
                            f"Mercurial >= {min_str} emit explicit directory tar entries and "
                            f"deferred symlinks — upgrade hg to >= {min_str})"
                        ) from exc
                    raise
                out_path.chmod(0o644)
                verified_files.append(
                    {
                        "filename": out_name,
                        "size": out_path.stat().st_size,
                        "sha256": sha256_file(out_path),
                        "source_kind": "hg-archive",
                        "url": entry.vcs_base_url,
                        "ref": f"{entry.vcs_frag_kind}={entry.vcs_frag_val}",
                        "verified_checksums": entry.checksums,
                    }
                )

        # Pass 2: fixed-point resolution of bare `git+` sources (pinned via parent repo's
        # `160000 commit` gitlink or GNU bootstrap's `bootstrap.conf:GNULIB_REVISION`) so
        # nested submodules resolve cleanly regardless of declaration order in `source=()`.
        pending_bare = list(bare_git_entries)
        while pending_bare:
            still_pending: list[SourceEntry] = []
            made_progress = False
            for entry in pending_bare:
                context = f"{pkgbase}={version} (submodule {entry.dest})"
                sub = self._match_submodule_commit(entry, discovered_submodules, parsed.raw_text)
                if sub is None or not HEX40_RE.fullmatch(sub["commit"]):
                    still_pending.append(entry)
                    continue
                made_progress = True
                sub_commit = sub["commit"]
                out_name = f"{entry.dest}-{sub_commit[:12]}.tar.zst"
                out_path = pkg_stage / out_name
                bundled_git = pkg_stage / entry.dest
                sub_algos = set(entry.checksums)
                if bundled_git.is_dir() and (bundled_git / "HEAD").is_file():
                    sub_digests, nested_subs = self._archive_and_hash_git(
                        bundled_git, threading.Lock(), sub_commit, out_path, sub_algos
                    )
                    shutil.rmtree(bundled_git)
                else:
                    repo_dir, lock = self._ensure_bare_git_repo(entry.vcs_base_url)
                    ref = self._fetch_git_ref(
                        repo_dir,
                        lock,
                        "commit",
                        sub_commit,
                        context,
                        base_url=entry.vcs_base_url,
                        allow_git_proto_fallback=True,
                    )
                    sub_digests, nested_subs = self._archive_and_hash_git(repo_dir, lock, ref, out_path, sub_algos)
                if entry.checksums:
                    _verify_checksums(sub_digests, entry.checksums, context)
                discovered_submodules.extend(nested_subs)
                out_path.chmod(0o644)
                verified_files.append(
                    {
                        "filename": out_name,
                        "size": out_path.stat().st_size,
                        "sha256": sha256_file(out_path),
                        "source_kind": "git-submodule-archive",
                        "url": entry.vcs_base_url,
                        "submodule_path": sub["path"],
                        "commit": sub_commit,
                        "pin_source": sub.get("pin_source", "gitlink"),
                        **({"verified_checksums": entry.checksums} if entry.checksums else {}),
                    }
                )
            if not made_progress:
                unresolved = still_pending[0]
                raise SourceCollectionError(
                    f"bare git+ source {unresolved.raw!r} in {pkgbase}={version} could not be matched to a pinned "
                    f"parent gitlink or bootstrap.conf commit; refusing floating HEAD"
                )
            pending_bare = still_pending

        # Record any additional recipe files (PKGBUILD, .SRCINFO, .install, keys/, etc.).
        recorded_names = {f["filename"] for f in verified_files}
        for path in sorted(p for p in pkg_stage.rglob("*") if not p.is_symlink() and p.is_file()):
            rel = path.relative_to(pkg_stage).as_posix()
            if rel not in recorded_names:
                verified_files.append(
                    {
                        "filename": rel,
                        "size": path.stat().st_size,
                        "sha256": sha256_file(path),
                        "source_kind": "packaging-recipe",
                    }
                )
        verified_files.sort(key=lambda item: item["filename"])

        return self._finalize_archived_package(
            pkgbase=pkgbase,
            version=version,
            safe_dir=safe_dir,
            classification=classification,
            origin=origin,
            origin_ref=origin_ref,
            origin_url=origin_url,
            pkg_stage=pkg_stage,
            binaries=binaries,
            licenses=licenses,
            files=verified_files,
        )

    def _download_http_with_fallbacks(
        self,
        entry: SourceEntry,
        dest_path: Path,
        *,
        pkgbase: str,
        version: str,
        allow_arch_sources_fallback: bool,
        is_sig: bool = False,
    ) -> dict[str, Any] | None:
        context = f"{pkgbase}={version} ({entry.dest})"
        last_err: Exception | None = None
        checksum_err: SourceCollectionError | None = None
        sig_err: SourceCollectionError | None = None
        saw_404 = False

        def validate_downloaded(path: Path) -> None:
            if entry.checksums:
                digests = compute_file_digests(path, set(entry.checksums) | {"sha256"})
                _verify_checksums(digests, entry.checksums, context)
            elif is_sig and not _looks_like_pgp_signature(path):
                raise SourceCollectionError(
                    f"downloaded signature for {context} is not a valid OpenPGP signature"
                )

        for candidate_url in _fallback_urls_for(entry.url):
            try:
                self._http_download_file(candidate_url, dest_path)
                validate_downloaded(dest_path)
                return None
            except SourceCollectionError as exc:
                dest_path.unlink(missing_ok=True)
                last_err = exc
                if entry.checksums:
                    checksum_err = exc
                else:
                    sig_err = exc
            except urllib.error.HTTPError as exc:
                dest_path.unlink(missing_ok=True)
                last_err = exc
                if exc.code == 404:
                    saw_404 = True
            except Exception as exc:
                dest_path.unlink(missing_ok=True)
                last_err = exc

        if allow_arch_sources_fallback:
            src_res = self._fetch_official_sources_archive(pkgbase, version)
            if src_res is not None:
                src_tar, _ = src_res
                with tempfile.TemporaryDirectory(prefix="hp-srcfb-") as td:
                    tmp_dir = Path(td)
                    with tarfile.open(src_tar, mode="r:gz") as tf:
                        _safe_extract_tar(tf, tmp_dir, strip_components=1)
                    cand = tmp_dir / entry.dest
                    if cand.is_file() and not cand.is_symlink():
                        shutil.copy2(cand, dest_path)
                        try:
                            validate_downloaded(dest_path)
                            return None
                        except SourceCollectionError as exc:
                            dest_path.unlink(missing_ok=True)
                            if entry.checksums:
                                checksum_err = exc
                            else:
                                sig_err = exc

        # Last-resort checksum/OpenPGP-verified fallback to Gentoo Distfiles mirror for
        # upstream host outages (e.g., www.nano-editor.org / gmplib.org timeouts).
        # Filename collisions on a checksummed tarball are rejected cryptographically;
        # for unchecksummed (`SKIP`) detached signatures, also require the filename to
        # include `pkgbase` so generic names like `v1.0.tar.gz.asc` cannot cross-match.
        if self.distfiles_base_url and (entry.checksums or is_sig):
            orig_name = PurePosixPath(unquote(urlparse(entry.url).path)).name
            df_names: list[str] = []
            for name in (orig_name, entry.dest):
                if name and "/" not in name and name not in (".", "..") and name not in df_names:
                    if not entry.checksums and pkgbase.lower() not in name.lower():
                        continue
                    df_names.append(name)
            for df_name in df_names:
                df_url = _gentoo_distfiles_url(self.distfiles_base_url, df_name)
                try:
                    self._http_download_file(df_url, dest_path)
                    validate_downloaded(dest_path)
                    return None
                except Exception:
                    dest_path.unlink(missing_ok=True)

        # Audited sunset dynamic-archive fallback (ONLY on HTTP 404, never on corrupted bytes,
        # and ONLY when BOTH the PKGBUILD's declared checksum AND the fetched git commit SHA
        # match an entry in PINNED_SUNSET_GIT_SOURCES).
        pinned_target: tuple[str, str, str] | None = None
        if saw_404 and checksum_err is None and entry.checksums:
            for algo, want_hash in entry.checksums.items():
                cand = PINNED_SUNSET_GIT_SOURCES.get((entry.url, algo, want_hash.lower()))
                if cand is not None:
                    pinned_target = cand
                    break
        if pinned_target is not None:
            git_url, tag, expected_commit = pinned_target
            repo_dir, lock = self._ensure_bare_git_repo(git_url)
            ref = self._fetch_git_ref(
                repo_dir,
                lock,
                "tag",
                tag,
                f"{pkgbase}={version} (pinned sunset git tag {tag})",
                base_url=git_url,
            )
            commit_sha = subprocess.check_output(
                ["git", "-C", str(repo_dir), "rev-parse", f"{ref}^{{commit}}"],
                text=True,
            ).strip()
            if commit_sha.lower() != expected_commit.lower():
                raise SourceCollectionError(
                    f"pinned sunset git fallback for {pkgbase}={version} ({git_url} tag {tag}) "
                    f"resolved to unexpected commit {commit_sha}, expected {expected_commit}"
                )
            prefix = re.sub(r"\.tar\.(?:gz|xz|bz2|zst)$|\.tgz$", "", entry.dest)
            safe_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", tag)[:48]
            out_name = f"{prefix}-pinned-git-{safe_tag}.tar.zst"
            out_path = dest_path.parent / out_name
            self._archive_and_hash_git(repo_dir, lock, commit_sha, out_path, set(), prefix=f"{prefix}/")
            out_path.chmod(0o644)
            return {
                "filename": out_name,
                "size": out_path.stat().st_size,
                "sha256": sha256_file(out_path),
                "source_kind": "pinned-sunset-git-commit",
                "original_url": entry.url,
                "git_url": git_url,
                "tag": tag,
                "commit": commit_sha,
                "pkgbuild_declared_checksums": entry.checksums,
            }

        if checksum_err is not None:
            raise checksum_err
        if sig_err is not None:
            raise sig_err
        raise SourceCollectionError(
            f"failed to download {entry.url!r} for {pkgbase}={version}: {last_err}"
        )

    @staticmethod
    def _find_local_source_archive(pkgbase: str, version: str, sources_dir: Path | None) -> Path | None:
        if sources_dir is None or not sources_dir.is_dir():
            return None
        no_epoch = version.split(":", 1)[-1]
        prefixes = [f"{pkgbase}-{version}.src.tar."]
        if no_epoch != version:
            prefixes.append(f"{pkgbase}-{no_epoch}.src.tar.")
        for item in sorted(sources_dir.iterdir()):
            if any(item.name.startswith(p) for p in prefixes):
                if item.is_symlink() or not item.is_file():
                    raise SourceCollectionError(f"expected a regular source archive file: {item}")
                return item
        return None

    @staticmethod
    def _verify_local_src_archive(archive: Path, pkgbase: str, version: str) -> None:
        with tempfile.TemporaryDirectory(prefix="hp-localchk-") as td:
            tmp_dir = Path(td)
            # Support .gz/.xz/.bz2/.zst via tar CLI (handles zstd cleanly without extra python deps).
            subprocess.run(
                ["tar", "-xf", str(archive), "-C", str(tmp_dir)],
                check=True,
                capture_output=True,
            )
            candidates = list(tmp_dir.glob("*/PKGBUILD"))
            if len(candidates) != 1:
                raise SourceCollectionError(f"local archive {archive.name} must contain exactly one <pkg>/PKGBUILD")
            parsed = parse_pkgbuild(candidates[0].read_text(encoding="utf-8", errors="replace"), label=archive.name)
            if parsed.pkgbase != pkgbase or parsed.full_version != version:
                raise SourceCollectionError(
                    f"local archive {archive.name} version mismatch: expected {pkgbase}={version}, "
                    f"got {parsed.pkgbase}={parsed.full_version}"
                )


def _dir_total_bytes(path: Path) -> int:
    # Account for root directory entry + all files/dirs/symlinks with 512-byte tar rounding + PAX header overhead.
    total = 1536
    for p in path.rglob("*"):
        if not p.is_symlink() and p.is_file():
            sz = p.stat().st_size
            padded = ((sz + 511) // 512) * 512
            total += padded + 1536
        else:
            total += 1536
    return total


def _add_path_deterministic(tf: tarfile.TarFile, src_path: Path, arcname: str) -> None:
    ti = tarfile.TarInfo(name=arcname)
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = 0
    if src_path.is_symlink():
        ti.type = tarfile.SYMTYPE
        ti.linkname = os.readlink(src_path)
        ti.mode = 0o777
        ti.size = 0
        tf.addfile(ti)
    elif src_path.is_dir():
        ti.type = tarfile.DIRTYPE
        ti.mode = 0o755
        ti.size = 0
        tf.addfile(ti)
    else:
        st = src_path.stat()
        ti.type = tarfile.REGTYPE
        ti.mode = 0o755 if (st.st_mode & 0o111) else 0o644
        ti.size = st.st_size
        with src_path.open("rb") as fh:
            tf.addfile(ti, fh)


def pack_source_archives(
    device: str,
    archived_results: list[ArchivedPackageResult],
    output_dir: Path,
    *,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
) -> list[tuple[Path, str, int]]:
    """Deterministically pack staged source package directories into `.tar` archive(s) < 2 GiB."""
    if max_archive_bytes <= 0 or max_archive_bytes >= GITHUB_HARD_ASSET_LIMIT:
        raise ValueError(f"max_archive_bytes must be in (0, {GITHUB_HARD_ASSET_LIMIT})")

    ordered = sorted(archived_results, key=lambda r: (r.pkgbase, r.version))
    # Reserve space for tar EOF blocks (10 KiB) + MANIFEST.json in archive 1 (scales with package count).
    trailer_reserve = 10240
    manifest_reserve = max(8192, len(ordered) * 768 + 4096)
    first_group_reserve = trailer_reserve + manifest_reserve

    groups: list[list[ArchivedPackageResult]] = []
    current_group: list[ArchivedPackageResult] = []
    current_bytes = first_group_reserve

    for res in ordered:
        pkg_bytes = _dir_total_bytes(res.stage_dir)
        min_reserve = first_group_reserve if (not groups and not current_group) else trailer_reserve
        if pkg_bytes + min_reserve > max_archive_bytes:
            raise SourceCollectionError(
                f"single package {res.pkgbase}={res.version} ({pkg_bytes} bytes + {min_reserve} reserve) "
                f"exceeds max_archive_bytes ({max_archive_bytes} bytes)"
            )
        if current_group and current_bytes + pkg_bytes > max_archive_bytes:
            groups.append(current_group)
            current_group = []
            current_bytes = trailer_reserve
        current_group.append(res)
        current_bytes += pkg_bytes
    if current_group:
        groups.append(current_group)
    if not groups:
        groups.append([])

    is_base = device == "base"
    multi = len(groups) > 1
    manifest_entries: list[dict[str, Any]] = []
    archive_names: list[str] = []
    for idx, grp in enumerate(groups, 1):
        if is_base:
            arch_name = f"rootfs-arch-source-part{idx:02d}.tar" if multi else "rootfs-arch-source.tar"
        else:
            arch_name = (
                f"rootfs-arch-source-{device}-part{idx:02d}.tar" if multi else f"rootfs-arch-source-{device}.tar"
            )
        archive_names.append(arch_name)
        for res in grp:
            res.archive_name = arch_name
            manifest_entries.append(
                {
                    "pkgbase": res.pkgbase,
                    "version": res.version,
                    "classification": res.classification,
                    "origin": res.origin,
                    "origin_ref": res.origin_ref,
                    "origin_url": res.origin_url,
                    "archive": arch_name,
                    "member_dir": f"packages/{res.safe_dir_name}",
                    "binaries": list(res.binaries),
                    "licenses": list(res.licenses),
                    "file_count": len(res.files),
                }
            )

    manifest_bytes = (
        json.dumps(
            {
                "schema_version": 1,
                "device": device,
                "distro": "arch",
                "archives": archive_names,
                "packages": manifest_entries,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")

    # Remove only stale source archive(s) belonging to THIS exact target.
    if is_base:
        single_old = output_dir / "rootfs-arch-source.tar"
        if single_old.is_file():
            single_old.unlink()
        part_pat = re.compile(r"^rootfs-arch-source-part\d+\.tar$")
        for old in output_dir.glob("rootfs-arch-source-part*.tar"):
            if part_pat.fullmatch(old.name) and old.is_file():
                old.unlink()
    else:
        single_old = output_dir / f"rootfs-arch-source-{device}.tar"
        if single_old.exists():
            single_old.unlink()
        part_pat = re.compile(rf"^rootfs-arch-source-{re.escape(device)}-part\d+\.tar$")
        for old in output_dir.glob(f"rootfs-arch-source-{device}-part*.tar"):
            if part_pat.fullmatch(old.name):
                old.unlink()

    emitted: list[tuple[Path, str, int]] = []
    for idx, (grp, arch_name) in enumerate(zip(groups, archive_names), 1):
        arch_path = output_dir / arch_name
        with tarfile.open(arch_path, mode="w") as tf:
            if idx == 1:
                ti = tarfile.TarInfo(name="MANIFEST.json")
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                ti.mtime = 0
                ti.mode = 0o644
                ti.size = len(manifest_bytes)
                tf.addfile(ti, io.BytesIO(manifest_bytes))

            for res in grp:
                base_arc = f"packages/{res.safe_dir_name}"
                _add_path_deterministic(tf, res.stage_dir, base_arc)
                for path in sorted(res.stage_dir.rglob("*"), key=lambda p: p.relative_to(res.stage_dir).as_posix()):
                    rel = path.relative_to(res.stage_dir).as_posix()
                    _add_path_deterministic(tf, path, f"{base_arc}/{rel}")

        size = arch_path.stat().st_size
        if size == 0 or size > max_archive_bytes or size >= GITHUB_HARD_ASSET_LIMIT:
            raise SourceCollectionError(
                f"archive {arch_path.name} size ({size} bytes) is empty or exceeds limit ({max_archive_bytes} bytes)"
            )
        emitted.append((arch_path, sha256_file(arch_path), size))

    return emitted


def _write_full_notice(
    *,
    device: str,
    packages: list[PackageRecord],
    by_pkgbase: dict[str, list[PackageRecord]],
    classifications: dict[str, tuple[str, list[str]]],
    archived_map: dict[str, ArchivedPackageResult],
    emitted_archives: list[tuple[Path, str, int]],
    output_dir: Path,
    docker_enabled: bool,
    git_sha: str,
    repo_url: str,
) -> Path:
    counts: dict[str, int] = {
        "local": 0,
        "first-party": 0,
        "copyleft": 0,
        "custom-archived": 0,
        "permissive": 0,
        "firmware": 0,
    }
    for cls, _ in classifications.values():
        counts[cls] = counts.get(cls, 0) + 1

    firmware_bins = sorted(
        r.name for base, recs in by_pkgbase.items() if classifications[base][0] == "firmware" for r in recs
    )
    docker_pkgs = [r for r in packages if r.name in ("docker", "docker-buildx", "docker-compose", "containerd", "runc")]

    is_base = device == "base"
    target_label = "generic-base (shared across supported arm64 devices)" if is_base else device
    kernel_ref_line = (
        "                       companion per-device kernel-source-<device>.tar.zst (GPL-2.0-only)."
        if is_base
        else f"                       companion kernel-source-{device}.tar.zst (GPL-2.0-only)."
    )
    boot_ref_line = (
        "- Linux kernel modules (/usr/lib/modules/*, GPL-2.0-only) are installed from the\n"
        "  companion per-device headless-phone-device-pkgs-<device>-arch.tar; complete\n"
        "  patched kernel and module source is provided in kernel-source-<device>.tar.zst\n"
        "  (see SOURCES-AND-LICENSES-boot-<device>.txt)."
        if is_base
        else (
            "- Linux kernel modules (/usr/lib/modules/*, GPL-2.0-only) match the companion\n"
            f"  boot-bundle-{device} artifact; complete patched kernel and module source is\n"
            f"  provided in kernel-source-{device}.tar.zst (see SOURCES-AND-LICENSES-boot-{device}.txt)."
        )
    )

    lines = [
        "headless-phone Arch Linux ARM Rootfs — Corresponding Source & License Notice",
        "============================================================================",
        "",
        f"Device                : {target_label}",
        "Architecture          : aarch64 (arm64)",
        "Distribution          : Arch Linux ARM (rolling)",
        f"Docker Engine baked   : {'1' if docker_enabled else '0'}",
        f"Installed binaries    : {len(packages)} ({len(by_pkgbase)} unique pkgbases)",
        (
            f"Archived source pkgs  : {len(archived_map)} "
            f"(local={counts['local']}, copyleft={counts['copyleft']}, "
            f"custom/unrecognized={counts['custom-archived']})"
        ),
        (
            f"Non-copyleft / repo   : first-party={counts['first-party']}, "
            f"permissive={counts['permissive']}, firmware={counts['firmware']}"
        ),
        f"headless-phone repo   : {repo_url or 'https://github.com/dbech/headless-phone'}",
        f"headless-phone commit : {git_sha or 'local'}",
        "",
        "License & Corresponding Source Policy",
        "-------------------------------------",
        "- Arch Linux ARM is a rolling release; upstream PKGBUILD links alone are NOT",
        "  corresponding source. Every installed package is strictly classified from",
        "  its libalpm %LICENSE% metadata (missing or unparseable licenses fail closed):",
        "  * local            : Locally built PKGBUILDs (makepkg --allsource) — ALWAYS archived.",
        "  * first-party      : First-party headless-phone-{system,device-*,kernel-*} and headless-btop",
        "                       packages built from this repository (AGPL-3.0-only / Apache-2.0) and",
        kernel_ref_line,
        "  * copyleft         : Any package whose license expression includes GPL, LGPL,",
        "                       AGPL, GFDL, MPL, Sleepycat, CDDL, EPL, CPL, EUPL, OSL,",
        "                       Artistic, OFL, CC-BY-SA, SISSL, etc. (including dual-",
        "                       licensed OR expressions and any linux-firmware-* split",
        "                       package carrying a copyleft license) — COMPLETE exact-",
        "                       version corresponding source archived.",
        "  * custom-archived  : Non-firmware packages with `custom`, `LicenseRef-*`, or",
        "                       unrecognized open-source licenses — conservatively",
        "                       archived in full.",
        "  * permissive       : Packages whose every license identifier belongs to the",
        "                       audited purely-permissive/public-domain allowlist (MIT,",
        "                       BSD-*, ISC, Apache-2.0, Zlib, PSF-2.0, CC0-1.0, etc.) —",
        "                       per-package licenses are present in /usr/share/licenses/",
        "                       inside the image.",
        "  * firmware         : Redistributable non-copyleft linux-firmware split packages",
        "                       (" + (", ".join(firmware_bins) if firmware_bins else "none") + ") —",
        "                       redistributable binary firmware (not copyleft); license",
        "                       notices are present in /usr/share/licenses/ inside the image.",
        boot_ref_line,
        "- Original headless-phone overlay scripts, systemd units, configs, and runtime",
        "  shims/workers are licensed under AGPL-3.0-only (see LICENSE in repository).",
        "- Zero proprietary Android /vendor, super, modem, or bluetooth binaries are",
        "  redistributed; stock device firmware is read strictly read-only at runtime.",
        "",
        "1. Corresponding Source Archive(s) (GPLv2 §3(a) / GPLv3 §6(d) / LGPL / MPL)",
        "---------------------------------------------------------------------------",
    ]
    for arch_path, digest, size in emitted_archives:
        lines.append(f"  {digest}  {arch_path.name}  ({size} bytes)")
    lines += [
        "",
        "Upstream packaging sources resolved at exact matching commit/version:",
        "  - Arch Linux ARM PKGBUILDs : https://github.com/archlinuxarm/PKGBUILDs",
        "  - Arch Linux Packaging     : https://gitlab.archlinux.org/archlinux/packaging/packages",
        "  - Arch Linux Sources       : https://sources.archlinux.org/sources/packages/",
        "",
    ]

    if docker_pkgs:
        lines += [
            "2. Docker / Container Runtime Packages (Apache-2.0, Permissive)",
            "---------------------------------------------------------------",
        ]
        for rec in docker_pkgs:
            lines.append(f"  {rec.name:18s} {rec.version:24s} ({rec.licenses_raw}) -> {rec.url}")
        lines.append("")

    lines += [
        "3. Archived Corresponding Source Packages",
        "-----------------------------------------",
        "pkgbase\tversion\tclassification\torigin\torigin_ref\tarchive\tmember_dir\tfiles",
    ]
    for base in sorted(archived_map):
        res = archived_map[base]
        lines.append(
            "\t".join(
                (
                    res.pkgbase,
                    res.version,
                    res.classification,
                    res.origin,
                    res.origin_ref,
                    res.archive_name,
                    f"packages/{res.safe_dir_name}",
                    str(len(res.files)),
                )
            )
        )

    lines += [
        "",
        "4. Complete Installed Package Manifest (from /var/lib/pacman/local)",
        "-------------------------------------------------------------------",
        "\t".join((*COLUMNS, "classification", "source_reference")),
    ]
    for rec in packages:
        cls, _ = classifications[rec.pkgbase]
        if rec.pkgbase in archived_map:
            res = archived_map[rec.pkgbase]
            src_ref = f"{res.archive_name}:packages/{res.safe_dir_name}"
        elif cls == "first-party" and rec.name == "headless-btop":
            base_repo = (repo_url or "https://github.com/dbech/headless-phone").rstrip("/")
            ref = git_sha or "master"
            src_ref = f"{base_repo}/tree/{ref}/packages/btop"
        else:
            src_ref = rec.url or f"https://archlinuxarm.org/packages/aarch64/{quote(rec.name, safe='')}/files"
        lines.append(
            "\t".join(
                (
                    rec.name,
                    rec.version,
                    rec.licenses_raw,
                    rec.url,
                    rec.pkgbase,
                    rec.builddate,
                    rec.repo,
                    rec.arch,
                    cls,
                    src_ref,
                )
            )
        )

    report_name = "SOURCES-AND-LICENSES-rootfs-arch.txt" if is_base else f"SOURCES-AND-LICENSES-rootfs-{device}-arch.txt"
    report = output_dir / report_name
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def _collect_local_only(
    device: str,
    packages: list[PackageRecord],
    output_dir: Path,
    sources_dir: Path | None,
    *,
    git_sha: str = "",
    repo_url: str = "",
) -> dict[str, Any]:
    """Local development fallback (`--mode local-only`): archives only local PKGBUILDs."""
    sources = sorted(sources_dir.iterdir()) if sources_dir and sources_dir.is_dir() else []
    lines = [
        f"Arch Linux ARM root filesystem for {device} ({LOCAL_DEV_ONLY_MARKER})",
        "",
        "WARNING: Generated with --mode local-only (COLLECT_ARCH_SOURCES=0).",
        "Upstream Arch Linux ARM corresponding sources were NOT archived.",
        "Before public distribution, re-run with --mode full (COLLECT_ARCH_SOURCES=1)",
        "to package complete corresponding source for all GPL/copyleft binaries.",
        "",
        "\t".join((*COLUMNS, "PKGBUILD")),
    ]
    if repo_url:
        base_repo_url = repo_url.rstrip("/")
    else:
        repo_base = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
        repo_slug = os.environ.get("GITHUB_REPOSITORY", "dbech/headless-phone").strip("/")
        base_repo_url = f"{repo_base}/{repo_slug}"
    repo_sha = (git_sha or os.environ.get("GITHUB_SHA", "")).strip() or "master"
    for rec in packages:
        if rec.name.startswith("headless-phone-") and rec.url:
            recipe = rec.url
        elif rec.name == "headless-btop" and rec.repo == "headless-phone":
            recipe = f"{base_repo_url}/tree/{repo_sha}/packages/btop"
        else:
            recipe = f"https://archlinuxarm.org/packages/aarch64/{quote(rec.name, safe='')}/files"
        no_epoch = rec.version.split(":", 1)[-1]
        prefixes = (f"{rec.pkgbase}-{rec.version}.src.tar.", f"{rec.pkgbase}-{no_epoch}.src.tar.")
        for src in sources:
            if src.name.startswith(prefixes):
                recipe = src.name
                break
        lines.append(
            "\t".join((rec.name, rec.version, rec.licenses_raw, rec.url, rec.pkgbase, rec.builddate, rec.repo, rec.arch, recipe))
        )
    is_base = device == "base"
    archive_paths: list[str] = []
    if sources:
        archive_name = "rootfs-arch-local-source.tar.zst" if is_base else f"rootfs-arch-local-source-{device}.tar.zst"
        archive = output_dir / archive_name
        lines += ["", "Local source archives (SHA-256)"]
        for src in sources:
            if src.is_symlink() or not src.is_file():
                raise ValueError(f"expected a regular source archive: {src}")
            lines.append(f"{sha256_file(src)}  {src.name}")
        subprocess.run(
            [
                "tar",
                "--sort=name",
                "--owner=0",
                "--group=0",
                "--mtime=@0",
                "--zstd",
                "-cf",
                str(archive.resolve()),
                "-C",
                str(sources_dir),
                "--",
                *(s.name for s in sources),
            ],
            check=True,
        )
        lines.append(f"{sha256_file(archive)}  {archive.name}")
        archive_paths.append(str(archive))
    report_name = "SOURCES-AND-LICENSES-rootfs-arch.txt" if is_base else f"SOURCES-AND-LICENSES-rootfs-{device}-arch.txt"
    report = output_dir / report_name
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"mode": "local-only", "report": str(report), "archives": archive_paths}


def collect(
    device: str,
    manifest: Path,
    output_dir: Path,
    sources_dir: Path | None,
    *,
    mode: str = "full",
    work_dir: Path | None = None,
    jobs: int = 6,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    alarm_repo: str = DEFAULT_ALARM_REPO,
    gitlab_base_url: str = DEFAULT_GITLAB_BASE_URL,
    sources_base_url: str = DEFAULT_SOURCES_BASE_URL,
    distfiles_base_url: str | None = DEFAULT_DISTFILES_BASE_URL,
    allow_local_vcs: bool = False,
    docker_enabled: bool = True,
    git_sha: str = "",
    repo_url: str = "",
    http_get_bytes: Callable[[str], bytes] | None = None,
    http_download_file: Callable[[str, Path], None] | None = None,
) -> dict[str, Any]:
    """Run full or local-only Arch corresponding source archival."""
    if not SAFE_DEVICE_RE.fullmatch(device):
        raise ValueError("invalid device name")
    if mode not in ("full", "local-only"):
        raise ValueError(f"unsupported mode: {mode!r}")
    if jobs < 1:
        raise ValueError("jobs must be >= 1")

    packages = read_manifest(manifest)
    output_dir.mkdir(parents=True, exist_ok=True)

    by_pkgbase: dict[str, list[PackageRecord]] = {}
    for rec in packages:
        by_pkgbase.setdefault(rec.pkgbase, []).append(rec)

    local_archive_names = set()
    if sources_dir and sources_dir.is_dir():
        for item in sources_dir.iterdir():
            if item.is_symlink() or not item.is_file():
                raise SourceCollectionError(f"expected a regular source archive file: {item}")
            local_archive_names.add(item.name)

    classifications: dict[str, tuple[str, list[str]]] = {}
    to_archive: list[tuple[str, str, list[PackageRecord], str]] = []
    for base, recs in sorted(by_pkgbase.items()):
        ver = recs[0].version
        no_epoch = ver.split(":", 1)[-1]
        has_local = any(
            n.startswith(f"{base}-{ver}.src.tar.") or n.startswith(f"{base}-{no_epoch}.src.tar.")
            for n in local_archive_names
        )
        cls, lic_ids = classify_pkgbase(base, recs, is_local=has_local)
        classifications[base] = (cls, lic_ids)
        if cls in ARCHIVED_CLASSIFICATIONS:
            to_archive.append((base, ver, recs, cls))

    if mode == "local-only":
        return _collect_local_only(
            device, packages, output_dir, sources_dir, git_sha=git_sha, repo_url=repo_url
        )

    if not to_archive:
        raise SourceCollectionError("zero packages selected for corresponding-source archival")

    owned_tmp: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        owned_tmp = tempfile.TemporaryDirectory(prefix=f"hp-arch-src-{device}-")
        effective_work = Path(owned_tmp.name)
    else:
        effective_work = work_dir
        effective_work.mkdir(parents=True, exist_ok=True)

    stage_root = Path(tempfile.mkdtemp(prefix=f"stage-{device}-", dir=effective_work))
    try:
        collector = ArchSourceCollector(
            work_dir=effective_work,
            alarm_repo=alarm_repo,
            gitlab_base_url=gitlab_base_url,
            sources_base_url=sources_base_url,
            distfiles_base_url=distfiles_base_url,
            allow_local_vcs=allow_local_vcs,
            http_get_bytes=http_get_bytes,
            http_download_file=http_download_file,
        )

        # Pre-initialize ALARM repo once if any non-local package is present.
        if any(cls != "local" for _, _, _, cls in to_archive):
            collector.ensure_alarm_repo()

        archived_results: list[ArchivedPackageResult] = []
        errors: list[str] = []
        if jobs == 1 or len(to_archive) <= 1:
            for base, ver, recs, cls in to_archive:
                try:
                    archived_results.append(
                        collector.collect_package(
                            base, ver, recs, cls, sources_dir=sources_dir, stage_root=stage_root
                        )
                    )
                except Exception as exc:
                    errors.append(f"{base}={ver}: {exc}")
        else:
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                futures = {
                    pool.submit(
                        collector.collect_package,
                        base,
                        ver,
                        recs,
                        cls,
                        sources_dir=sources_dir,
                        stage_root=stage_root,
                    ): (base, ver)
                    for base, ver, recs, cls in to_archive
                }
                for fut in as_completed(futures):
                    base, ver = futures[fut]
                    try:
                        archived_results.append(fut.result())
                    except Exception as exc:
                        errors.append(f"{base}={ver}: {exc}")

        if errors:
            errors.sort()
            joined = "\n  - ".join(errors)
            raise SourceCollectionError(
                f"failed to resolve/verify {len(errors)} Arch corresponding source package(s):\n  - {joined}"
            )

        emitted_archives = pack_source_archives(
            device,
            archived_results,
            output_dir,
            max_archive_bytes=max_archive_bytes,
        )
        archived_map = {res.pkgbase: res for res in archived_results}
        report = _write_full_notice(
            device=device,
            packages=packages,
            by_pkgbase=by_pkgbase,
            classifications=classifications,
            archived_map=archived_map,
            emitted_archives=emitted_archives,
            output_dir=output_dir,
            docker_enabled=docker_enabled,
            git_sha=git_sha,
            repo_url=repo_url,
        )
        return {
            "mode": "full",
            "device": device,
            "binaries": len(packages),
            "pkgbases": len(by_pkgbase),
            "archived": len(archived_results),
            "classifications": {
                cls: sum(1 for c, _ in classifications.values() if c == cls)
                for cls in ("local", "first-party", "copyleft", "custom-archived", "permissive", "firmware")
            },
            "origins": {
                orig: sum(1 for r in archived_results if r.origin == orig)
                for orig in sorted({r.origin for r in archived_results})
            },
            "archives": [
                {"path": str(p), "name": p.name, "sha256": sha, "size": sz}
                for p, sha, sz in emitted_archives
            ],
            "report": str(report),
        }
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)
        if owned_tmp is not None:
            owned_tmp.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target_group = parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument("--device", help="Device codename (legacy per-device rootfs mode)")
    target_group.add_argument(
        "--target",
        help="Target name ('base' for generic shared Arch rootfs, or a device codename)",
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--sources-dir", type=Path)
    parser.add_argument("--mode", choices=("full", "local-only"), default="full")
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--max-archive-bytes", type=int, default=DEFAULT_MAX_ARCHIVE_BYTES)
    parser.add_argument("--alarm-repo", default=DEFAULT_ALARM_REPO)
    parser.add_argument("--gitlab-base-url", default=DEFAULT_GITLAB_BASE_URL)
    parser.add_argument("--sources-base-url", default=DEFAULT_SOURCES_BASE_URL)
    parser.add_argument("--distfiles-base-url", default=DEFAULT_DISTFILES_BASE_URL)
    parser.add_argument("--docker-enabled", choices=("0", "1"), default=os.environ.get("INSTALL_DOCKER", "1"))
    parser.add_argument("--git-sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument(
        "--repo-url",
        default=(
            f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
            if os.environ.get("GITHUB_SERVER_URL") and os.environ.get("GITHUB_REPOSITORY")
            else ""
        ),
    )
    parser.add_argument("--json", action="store_true", help="Print collection summary as JSON")
    args = parser.parse_args(argv)
    target_name = args.target if args.target is not None else args.device
    summary = collect(
        target_name,
        args.manifest,
        args.output_dir,
        args.sources_dir,
        mode=args.mode,
        work_dir=args.work_dir,
        jobs=args.jobs,
        max_archive_bytes=args.max_archive_bytes,
        alarm_repo=args.alarm_repo,
        gitlab_base_url=args.gitlab_base_url,
        sources_base_url=args.sources_base_url,
        distfiles_base_url=args.distfiles_base_url or None,
        docker_enabled=(args.docker_enabled == "1"),
        git_sha=args.git_sha,
        repo_url=args.repo_url,
    )
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(
            f"Arch source collection ({summary['mode']}) complete for {target_name}: "
            f"archived={summary.get('archived', 'local-only')}, report={summary['report']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
