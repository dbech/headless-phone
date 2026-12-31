#!/usr/bin/env python3
"""Compute canonical LF-normalized recipe SHA-256 digests for Pixel/Qualcomm btop packages.

Matches the exact digest formulas recorded in signed repository metadata:
  - `debian`: recorded in `InRelease`-signed `recipe-manifest.json`
  - `arch`  : recorded in `InRelease`-signed `repo-manifest.json` (`RECIPE-SHA256.txt`)

Also provides `match-apt-manifest` and `match-pacman-manifest` helpers to verify
whether GPG-verified repository metadata contains an active `btop` / `headless-btop`
package matching exact version, architecture, SHA-256, and canonical recipe digest.

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pacman import build_repo as pacman_build_repo  # noqa: E402

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _normalize_sha256(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    return norm if _SHA256_RE.fullmatch(norm) else None


def compute_debian_btop_recipe_sha256(repo_root: pathlib.Path = REPO_ROOT) -> str:
    """Compute the exact canonical SHA-256 for the Debian arm64 btop package recipe."""
    btop_dir = repo_root / "packages" / "btop"
    rel_paths = [
        "packages/btop/VERSIONS.env",
        "packages/btop/build-deb.sh",
        "packages/btop/src/btop_pixel.hpp",
    ]
    patches = sorted(
        (p for p in (btop_dir / "patches").glob("*.patch") if not p.name.startswith(".")),
        key=lambda p: p.name,
    )
    if not patches:
        raise FileNotFoundError(f"no patch files found under {btop_dir / 'patches'}")
    for patch in patches:
        rel_paths.append(patch.relative_to(repo_root).as_posix())

    lines: list[str] = []
    for rel in rel_paths:
        fpath = repo_root / rel
        if not fpath.is_file():
            raise FileNotFoundError(f"required Debian btop recipe file missing: {fpath}")
        data = fpath.read_bytes().replace(b"\r\n", b"\n")
        digest = hashlib.sha256(data).hexdigest()
        lines.append(f"{digest}  {rel}\n")
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def compute_arch_btop_recipe_sha256(repo_root: pathlib.Path = REPO_ROOT) -> str:
    """Compute the exact canonical SHA-256 for the Arch aarch64 headless-btop recipe."""
    btop_dir = repo_root / "packages" / "btop"
    pkgbuild = repo_root / "rootfs" / "arch" / "packages" / "btop" / "PKGBUILD"
    versions_env = btop_dir / "VERSIONS.env"
    builder = btop_dir / "build-arch-pkg.sh"
    src_files = sorted(
        [
            *(p for p in (btop_dir / "src").iterdir() if p.is_file() and not p.name.startswith(".")),
            *(p for p in (btop_dir / "patches").glob("*.patch") if not p.name.startswith(".")),
        ],
        key=lambda p: p.as_posix(),
    )
    if not src_files:
        raise FileNotFoundError(f"no btop source/patch files found under {btop_dir}")
    recipe_paths = [pkgbuild, versions_env, builder, *src_files]
    return pacman_build_repo.compute_recipe_digest(recipe_paths)


def _load_manifest_entries(
    manifest_path: pathlib.Path,
    *,
    list_key: str,
    expected_version: str,
    expected_recipe_sha256: str,
) -> tuple[str, list[dict[str, object]]] | None:
    want_sha = _normalize_sha256(expected_recipe_sha256)
    if want_sha is None or not expected_version or not manifest_path.is_file():
        return None
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    entries = doc.get(list_key)
    if not isinstance(entries, list):
        return None
    return want_sha, [item for item in entries if isinstance(item, dict)]


def manifest_has_matching_btop(
    manifest_path: pathlib.Path,
    *,
    expected_pkgver: str,
    expected_recipe_sha256: str,
    pkgname: str = "headless-btop",
    arch: str = "aarch64",
) -> str | None:
    """Return matching package filename if verified Pacman manifest matches version & recipe SHA-256."""
    loaded = _load_manifest_entries(
        manifest_path,
        list_key="active",
        expected_version=expected_pkgver,
        expected_recipe_sha256=expected_recipe_sha256,
    )
    if loaded is None:
        return None
    want_sha, entries = loaded
    for item in entries:
        item_recipe = _normalize_sha256(item.get("recipe_sha256"))
        if (
            item.get("pkgname") == pkgname
            and item.get("pkgver") == expected_pkgver
            and item.get("arch") == arch
            and item_recipe == want_sha
            and isinstance(item.get("filename"), str)
            and item["filename"]
        ):
            return item["filename"]
    return None


def apt_manifest_has_matching_btop(
    manifest_path: pathlib.Path,
    *,
    expected_version: str,
    expected_recipe_sha256: str,
    package: str = "btop",
    arch: str = "arm64",
    deb_path: pathlib.Path | None = None,
) -> str | None:
    """Return matching .deb SHA-256 if InRelease-verified APT recipe-manifest.json matches version & recipe."""
    loaded = _load_manifest_entries(
        manifest_path,
        list_key="packages",
        expected_version=expected_version,
        expected_recipe_sha256=expected_recipe_sha256,
    )
    if loaded is None:
        return None
    want_recipe, entries = loaded
    for item in entries:
        item_recipe = _normalize_sha256(item.get("recipe_sha256"))
        item_deb_sha = _normalize_sha256(item.get("sha256"))
        if (
            item.get("package") == package
            and item.get("version") == expected_version
            and item.get("arch") == arch
            and item_recipe == want_recipe
            and item_deb_sha is not None
        ):
            if deb_path is not None:
                if not deb_path.is_file():
                    return None
                actual_sha = hashlib.sha256(deb_path.read_bytes()).hexdigest()
                if actual_sha != item_deb_sha:
                    return None
            return item_deb_sha
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute canonical btop package recipe SHA-256 digests.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_deb = sub.add_parser("debian", help="Print canonical Debian btop recipe SHA-256")
    p_deb.add_argument("--repo-root", type=pathlib.Path, default=REPO_ROOT)

    p_arch = sub.add_parser("arch", help="Print canonical Arch headless-btop recipe SHA-256")
    p_arch.add_argument("--repo-root", type=pathlib.Path, default=REPO_ROOT)

    p_match_apt = sub.add_parser("match-apt-manifest", help="Check InRelease-verified APT recipe-manifest.json for btop")
    p_match_apt.add_argument("--manifest", type=pathlib.Path, required=True)
    p_match_apt.add_argument("--version", required=True)
    p_match_apt.add_argument("--recipe-sha256", required=True)
    p_match_apt.add_argument("--deb-path", type=pathlib.Path, default=None)

    p_match = sub.add_parser("match-pacman-manifest", help="Check verified Pacman repo-manifest.json for headless-btop")
    p_match.add_argument("--manifest", type=pathlib.Path, required=True)
    p_match.add_argument("--pkgver", required=True)
    p_match.add_argument("--recipe-sha256", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "debian":
        print(compute_debian_btop_recipe_sha256(args.repo_root))
        return 0
    if args.cmd == "arch":
        print(compute_arch_btop_recipe_sha256(args.repo_root))
        return 0
    if args.cmd == "match-apt-manifest":
        sha = apt_manifest_has_matching_btop(
            args.manifest,
            expected_version=args.version,
            expected_recipe_sha256=args.recipe_sha256,
            deb_path=args.deb_path,
        )
        if sha is None:
            return 1
        print(sha)
        return 0
    fn = manifest_has_matching_btop(
        args.manifest,
        expected_pkgver=args.pkgver,
        expected_recipe_sha256=args.recipe_sha256,
    )
    if fn is None:
        return 1
    print(fn)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
