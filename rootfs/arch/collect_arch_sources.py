#!/usr/bin/env python3
"""Record installed ALARM package metadata and archive makepkg --allsource outputs."""

from __future__ import annotations

import argparse
import csv
import hashlib
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

COLUMNS = ("name", "version", "licenses", "url", "pkgbase", "builddate")


def read_manifest(path: Path) -> list[list[str]]:
    packages = []
    names = set()
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
        if next(reader, None) != list(COLUMNS):
            raise ValueError(f"{path}: expected columns {COLUMNS}")
        for row in reader:
            if len(row) != len(COLUMNS) or not all((row[0], row[1], row[4])) or not row[5].isdigit():
                raise ValueError(f"{path}:{reader.line_num}: invalid package record")
            if row[0] in names:
                raise ValueError(f"{path}:{reader.line_num}: duplicate package {row[0]}")
            packages.append(row)
            names.add(row[0])
    if not packages:
        raise ValueError(f"{path}: empty package manifest")
    return sorted(packages)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect(device: str, manifest: Path, output_dir: Path, sources_dir: Path | None) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", device):
        raise ValueError("invalid device name")
    packages = read_manifest(manifest)
    output_dir.mkdir(parents=True, exist_ok=True)
    sources = sorted(sources_dir.iterdir()) if sources_dir and sources_dir.is_dir() else []
    lines = [
        f"Arch Linux ARM root filesystem for {device}",
        "",
        "Before public distribution, obtain and provide the complete corresponding",
        "source for the exact GPL and other copyleft binaries shipped, including",
        "patches and build scripts. Check each license and redistribution terms.",
        "Rolling upstream PKGBUILD links and this inventory alone are insufficient.",
        "",
        "\t".join((*COLUMNS, "PKGBUILD")),
    ]
    for row in packages:
        recipe = f"https://archlinuxarm.org/packages/aarch64/{quote(row[0], safe='')}/files"
        for src in sources:
            if src.name.startswith(f"{row[4]}-{row[1]}.src.tar."):
                recipe = src.name
                break
        lines.append("\t".join((*row, recipe)))
    if sources:
        archive = output_dir / f"rootfs-arch-local-source-{device}.tar.zst"
        lines += ["", "Local source archives (SHA-256)"]
        for src in sources:
            if src.is_symlink() or not src.is_file():
                raise ValueError(f"expected a regular source archive: {src}")
            lines.append(f"{sha256(src)}  {src.name}")
        subprocess.run(
            ["tar", "--sort=name", "--owner=0", "--group=0", "--mtime=@0", "--zstd",
             "-cf", str(archive.resolve()), "-C", str(sources_dir), "--", *(s.name for s in sources)],
            check=True,
        )
        lines.append(f"{sha256(archive)}  {archive.name}")
    report = output_dir / f"SOURCES-AND-LICENSES-rootfs-{device}-arch.txt"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--sources-dir", type=Path)
    args = parser.parse_args()
    collect(args.device, args.manifest, args.output_dir, args.sources_dir)


if __name__ == "__main__":
    main()
