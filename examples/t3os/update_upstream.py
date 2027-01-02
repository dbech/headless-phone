#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Check for new upstream pingdotgg/t3os releases, verify patches (--fuzz=0), and update VERSIONS.env.

Zero third-party Python dependencies (Python 3.11+ stdlib + patch).

Usage:
  examples/t3os/update_upstream.py --check-only [--tag vX.Y.Z] [--github-output FILE]
  examples/t3os/update_upstream.py [--tag vX.Y.Z] [--verify-patches] [--json] [--github-output FILE]

License: MIT
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from typing import Any

_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_ENV_ASSIGN_RE = re.compile(r'^([A-Z0-9_]+)="([^"\r\n]*)"\s*$')
_MAX_JSON_BYTES = 4 * 1024 * 1024
_MAX_TARBALL_BYTES = 64 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
_MAX_ERROR_CHARS = 4000


def parse_semver(version_or_tag: str) -> tuple[int, int, int]:
    """Parse '0.0.8' or 'v0.0.8' into a strict 3-tuple of ints."""
    raw = version_or_tag.strip()
    m = _TAG_RE.match(raw if raw.startswith("v") else "v" + raw)
    if not m:
        raise ValueError(f"invalid t3os version/tag: {version_or_tag!r} (expected vX.Y.Z)")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def parse_versions_env(path: pathlib.Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _ENV_ASSIGN_RE.match(s)
        if m:
            values[m.group(1)] = m.group(2)
    return values


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "headless-phone-t3os-updater/1",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get_json(url: str, *, timeout: float = 30.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=_github_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"unexpected HTTP {status} fetching {url}")
            raw = resp.read(_MAX_JSON_BYTES + 1)
            if len(raw) > _MAX_JSON_BYTES:
                raise RuntimeError(f"JSON response from {url} exceeded {_MAX_JSON_BYTES} byte limit")
            doc = json.loads(raw.decode("utf-8"))
            if not isinstance(doc, dict):
                raise RuntimeError(f"expected JSON object from {url}")
            return doc
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error fetching {url}: {exc.reason}") from exc


def _http_download_file(url: str, dest: pathlib.Path, *, timeout: float = 60.0) -> str:
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-HTTPS download URL: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": "headless-phone-t3os-updater/1"})
    h = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"unexpected HTTP {status} downloading {url}")
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_TARBALL_BYTES:
                        raise RuntimeError(f"tarball from {url} exceeded {_MAX_TARBALL_BYTES} byte limit")
                    h.update(chunk)
                    out.write(chunk)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} downloading {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error downloading {url}: {exc.reason}") from exc
    if total == 0:
        raise RuntimeError(f"empty tarball downloaded from {url}")
    return h.hexdigest()


def fetch_upstream_release(
    *,
    upstream_repo: str = "pingdotgg/t3os",
    tag: str | None = None,
    api_base: str = "https://api.github.com",
) -> dict[str, Any]:
    base = api_base.rstrip("/")
    if tag is not None:
        tag = tag.strip()
    if tag:
        parse_semver(tag)
        if not tag.startswith("v"):
            tag = f"v{tag}"
        url = f"{base}/repos/{upstream_repo}/releases/tags/{tag}"
    else:
        url = f"{base}/repos/{upstream_repo}/releases/latest"

    rel = _http_get_json(url)
    if rel.get("draft"):
        raise RuntimeError(f"release {rel.get('tag_name')!r} is a draft")
    if rel.get("prerelease"):
        raise RuntimeError(f"release {rel.get('tag_name')!r} is a prerelease")

    tag_name = str(rel.get("tag_name", "")).strip()
    m = _TAG_RE.match(tag_name)
    if not m:
        raise RuntimeError(f"upstream tag {tag_name!r} does not match pattern vX.Y.Z")
    version = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    html_url = str(rel.get("html_url") or f"https://github.com/{upstream_repo}/releases/tag/{tag_name}").strip()
    return {
        "tag": tag_name,
        "version": version,
        "published_at": str(rel.get("published_at") or rel.get("created_at") or "").strip(),
        "html_url": html_url,
    }


def resolve_tag_commit(
    *,
    upstream_repo: str = "pingdotgg/t3os",
    tag: str,
    api_base: str = "https://api.github.com",
) -> str:
    base = api_base.rstrip("/")
    ref_doc = _http_get_json(f"{base}/repos/{upstream_repo}/git/ref/tags/{tag}")
    obj = ref_doc.get("object")
    if not isinstance(obj, dict):
        raise RuntimeError(f"malformed git ref response for tag {tag}")
    obj_type = str(obj.get("type", ""))
    obj_sha = str(obj.get("sha", "")).lower()
    hops = 0
    while obj_type == "tag":
        hops += 1
        if hops > 5:
            raise RuntimeError(f"too many nested tag objects resolving {tag}")
        if not _COMMIT_RE.match(obj_sha):
            raise RuntimeError(f"invalid tag object SHA {obj_sha!r} for {tag}")
        tag_doc = _http_get_json(f"{base}/repos/{upstream_repo}/git/tags/{obj_sha}")
        inner = tag_doc.get("object")
        if not isinstance(inner, dict):
            raise RuntimeError(f"malformed annotated tag object {obj_sha}")
        obj_type = str(inner.get("type", ""))
        obj_sha = str(inner.get("sha", "")).lower()
    if obj_type != "commit" or not _COMMIT_RE.match(obj_sha):
        raise RuntimeError(f"tag {tag} did not resolve to a valid commit SHA")
    return obj_sha


def update_versions_env_text(
    text: str,
    *,
    version: str,
    tag: str,
    commit: str,
    tarball_url: str,
    tarball_sha256: str,
) -> str:
    updates = {
        "T3OS_UPSTREAM_VERSION": version,
        "T3OS_UPSTREAM_TAG": tag,
        "T3OS_UPSTREAM_COMMIT": commit,
        "T3OS_UPSTREAM_TARBALL_URL": tarball_url,
        "T3OS_UPSTREAM_TARBALL_SHA256": tarball_sha256,
    }
    seen: set[str] = set()
    out_lines: list[str] = []
    for raw in text.splitlines():
        m = _ENV_ASSIGN_RE.match(raw.strip())
        if m and m.group(1) in updates:
            key = m.group(1)
            out_lines.append(f'{key}="{updates[key]}"')
            seen.add(key)
        else:
            out_lines.append(raw)
    missing = sorted(set(updates) - seen)
    if missing:
        raise ValueError(f"VERSIONS.env missing expected keys: {', '.join(missing)}")
    return "\n".join(out_lines) + "\n"


def _verify_tarball_pax_commit(tarball: pathlib.Path, expected_commit: str) -> None:
    """Verify GitHub git-archive PAX global comment commit header when present."""
    with tarfile.open(tarball, "r:gz") as tf:
        pax_commit = str(tf.pax_headers.get("comment") or "").strip().lower()
    if pax_commit:
        if not _COMMIT_RE.match(pax_commit):
            raise RuntimeError(f"malformed tarball PAX commit header: {pax_commit!r}")
        if pax_commit != expected_commit.lower():
            raise RuntimeError(
                f"tarball PAX commit {pax_commit} does not match resolved tag commit {expected_commit}"
            )


def _safe_extract_tarball(tarball: pathlib.Path, dest: pathlib.Path) -> pathlib.Path:
    dest_resolved = dest.resolve()
    extracted_bytes = 0
    top_dirs: set[str] = set()
    with tarfile.open(tarball, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            if not name or name == ".":
                continue
            parts = pathlib.PurePosixPath(name).parts
            if not parts or parts[0].startswith("/") or ".." in parts:
                raise RuntimeError(f"unsafe tarball member path: {member.name!r}")
            top_dirs.add(parts[0])
            if member.issym():
                target_path = (dest_resolved / pathlib.Path(*parts).parent / member.linkname).resolve()
                try:
                    target_path.relative_to(dest_resolved)
                except ValueError as exc:
                    raise RuntimeError(f"unsafe tarball symlink {member.name!r} -> {member.linkname!r}") from exc
            elif member.islnk():
                link_name = member.linkname
                while link_name.startswith("./"):
                    link_name = link_name[2:]
                link_parts = pathlib.PurePosixPath(link_name).parts
                if not link_parts or link_parts[0].startswith("/") or ".." in link_parts:
                    raise RuntimeError(f"unsafe tarball hardlink {member.name!r} -> {member.linkname!r}")
                target_path = (dest_resolved / pathlib.Path(*link_parts)).resolve()
                try:
                    target_path.relative_to(dest_resolved)
                except ValueError as exc:
                    raise RuntimeError(f"unsafe tarball hardlink {member.name!r} -> {member.linkname!r}") from exc
            elif member.isfile():
                extracted_bytes += member.size
                if extracted_bytes > _MAX_EXTRACTED_BYTES:
                    raise RuntimeError(f"tarball extraction exceeded {_MAX_EXTRACTED_BYTES} byte cap")
            elif not member.isdir():
                raise RuntimeError(f"unsupported tarball member type: {member.name!r}")
        tf.extractall(dest_resolved, filter="data")
    if len(top_dirs) != 1:
        raise RuntimeError(f"expected single top-level directory in tarball, got {sorted(top_dirs)}")
    return dest_resolved / next(iter(top_dirs))


# Source files and directories required by examples/t3os/setup.sh inside the patched upstream tree.
REQUIRED_UPSTREAM_FILES: tuple[str, ...] = (
    "bin/t3os-doctor",
    "stick/install-linux-user.sh",
    "stick/root/usr/local/bin/t3os",
    "stick/root/usr/local/bin/t3os-space",
    "stick/root/usr/local/bin/t3os-update-agents",
    "stick/root/usr/local/bin/google-chrome",
    "stick/root/usr/local/lib/t3os/panel",
    "stick/root/usr/local/lib/t3os/release",
    "stick/root/usr/local/lib/t3os/agent-shell.sh",
    "stick/root/usr/local/lib/t3os/desktop_mcp.py",
    "stick/root/usr/local/lib/t3os/wait_button.py",
    "stick/root/usr/local/sbin/net-watchdog",
    "stick/root/etc/t3os/firewall.nft",
    "stick/root/etc/systemd/system/t3os-firewall.service",
    "stick/root/etc/systemd/system/net-watchdog.service",
    "stick/root/etc/systemd/system/net-watchdog.timer",
    "stick/root/etc/apt/apt.conf.d/55t3os-lock",
    "stick/root/etc/security/limits.d/90-t3os.conf",
    "stick/root/etc/systemd/user.conf.d/90-t3os.conf",
    "stick/root/etc/tmpfiles.d/t3os-spaces.conf",
    "stick/root/etc/tmpfiles.d/t3os-terminals.conf",
    "stick/root/etc/tmux.conf",
    "stick/root/usr/local/share/dbus-1/services/org.freedesktop.portal.Desktop.service",
    "stick/root/etc/systemd/user/t3os-display.service",
    "stick/root/etc/systemd/user/t3os-wm.service",
    "stick/root/etc/systemd/user/t3os-panel.service",
    "stick/root/etc/systemd/user/t3os-spaced.service",
    "stick/root/etc/systemd/user/t3os-update-agents.service",
    "stick/root/etc/systemd/user/t3os-update-agents.timer",
    "stick/root/usr/local/share/applications/com.google.Chrome.desktop",
    "stick/root/usr/local/share/applications/t3os-chrome.desktop",
    "stick/root/etc/xdg/t3os/Xresources",
    "stick/root/etc/xdg/t3os/openbox-menu.xml",
    "stick/root/etc/xdg/t3os/tint2rc",
    "stick/root/etc/gtk-3.0/settings.ini",
    "stick/root/etc/gtk-4.0/settings.ini",
    "stick/root/usr/share/glib-2.0/schemas/90_t3os.gschema.override",
)
REQUIRED_UPSTREAM_DIRS: tuple[str, ...] = (
    "stick/root/usr/local/share/t3os",
    "stick/root/usr/local/share/fonts/t3os",
    "stick/root/usr/local/share/themes/t3os",
)


def verify_patches_against_tarball(tarball: pathlib.Path, patch_dir: pathlib.Path) -> tuple[bool, str]:
    patches = sorted(patch_dir.glob("*.patch"))
    if not patches:
        return False, f"no patches found in {patch_dir}"
    with tempfile.TemporaryDirectory(prefix="t3os-patch-verify-") as tmp:
        try:
            src_dir = _safe_extract_tarball(tarball, pathlib.Path(tmp))
        except Exception as exc:
            return False, f"tarball extraction failed: {exc}"
        for p in patches:
            proc = subprocess.run(
                ["patch", "-d", str(src_dir), "-p1", "--fuzz=0", "--batch", "--forward"],
                input=p.read_bytes(),
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
                return False, f"patch {p.name} failed (--fuzz=0):\n{msg[:_MAX_ERROR_CHARS]}"
        missing = [rel for rel in REQUIRED_UPSTREAM_FILES if not (src_dir / rel).is_file()]
        missing += [rel for rel in REQUIRED_UPSTREAM_DIRS if not (src_dir / rel).is_dir()]
        if missing:
            return False, f"patched upstream tree missing required path(s): {', '.join(missing[:10])}"
    total = len(REQUIRED_UPSTREAM_FILES) + len(REQUIRED_UPSTREAM_DIRS)
    return True, f"all {len(patches)} patches applied cleanly (--fuzz=0) and all {total} required paths present"


def _write_github_output(path: pathlib.Path, items: dict[str, str]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for k, v in items.items():
            clean = str(v).replace("\r", " ").replace("\n", " ")
            fh.write(f"{k}={clean}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check/update pinned pingdotgg/t3os release.")
    parser.add_argument("--check-only", action="store_true", help="Check latest release without editing files")
    parser.add_argument("--tag", default="", help="Explicit pingdotgg/t3os tag (e.g. v0.0.9)")
    parser.add_argument("--verify-patches", action="store_true", help="Verify all patches/*.patch apply with --fuzz=0")
    parser.add_argument("--tarball", default="", help="Optional local tarball path (skips download)")
    parser.add_argument("--expected-commit", default="", help="Fail unless resolved commit equals this 40-char SHA")
    parser.add_argument("--expected-sha256", default="", help="Fail unless downloaded tarball SHA-256 equals this digest")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON result to stdout")
    parser.add_argument("--github-output", default="", help="Optional $GITHUB_OUTPUT file path")
    parser.add_argument("--repo-root", default="", help="Override repository root path")
    args = parser.parse_args(argv)

    repo_root = pathlib.Path(args.repo_root).resolve() if args.repo_root else pathlib.Path(__file__).resolve().parents[2]
    t3os_dir = repo_root / "examples" / "t3os"
    versions_path = t3os_dir / "VERSIONS.env"
    patch_dir = t3os_dir / "patches"

    current = parse_versions_env(versions_path)
    upstream_repo = current.get("T3OS_UPSTREAM_REPO", "pingdotgg/t3os")
    old_version = current["T3OS_UPSTREAM_VERSION"]

    rel = fetch_upstream_release(upstream_repo=upstream_repo, tag=args.tag or None)
    new_version = rel["version"]
    new_tag = rel["tag"]
    update_available = (parse_semver(new_version) > parse_semver(old_version)) or bool(args.tag)

    result: dict[str, Any] = {
        "upstream_repo": upstream_repo,
        "old_version": old_version,
        "new_version": new_version,
        "new_tag": new_tag,
        "release_url": rel["html_url"],
        "update_available": update_available,
        "patch_ok": None,
        "patch_message": "",
        "new_commit": "",
        "tarball_sha256": "",
    }

    if not args.check_only and update_available:
        new_commit = resolve_tag_commit(upstream_repo=upstream_repo, tag=new_tag)
        tarball_url = f"https://github.com/{upstream_repo}/archive/refs/tags/{new_tag}.tar.gz"
        with tempfile.TemporaryDirectory(prefix="t3os-dl-") as tmp:
            tgz = pathlib.Path(tmp) / f"t3os-{new_version}.tar.gz"
            if args.tarball:
                src_tgz = pathlib.Path(args.tarball)
                tgz.write_bytes(src_tgz.read_bytes())
                sha = hashlib.sha256(tgz.read_bytes()).hexdigest()
            else:
                sha = _http_download_file(tarball_url, tgz)
            if not _SHA256_RE.match(sha):
                raise RuntimeError(f"invalid SHA-256 computed: {sha!r}")
            _verify_tarball_pax_commit(tgz, new_commit)
            if args.expected_commit and new_commit != args.expected_commit.strip().lower():
                raise RuntimeError(
                    f"resolved commit {new_commit} does not match expected {args.expected_commit.strip().lower()}"
                )
            if args.expected_sha256 and sha != args.expected_sha256.strip().lower():
                raise RuntimeError(
                    f"tarball SHA-256 {sha} does not match expected {args.expected_sha256.strip().lower()}"
                )
            result["new_commit"] = new_commit
            result["tarball_sha256"] = sha
            if args.verify_patches:
                ok, msg = verify_patches_against_tarball(tgz, patch_dir)
                result["patch_ok"] = ok
                result["patch_message"] = msg
                if ok:
                    updated = update_versions_env_text(
                        versions_path.read_text(encoding="utf-8"),
                        version=new_version,
                        tag=new_tag,
                        commit=new_commit,
                        tarball_url=tarball_url,
                        tarball_sha256=sha,
                    )
                    versions_path.write_text(updated, encoding="utf-8", newline="\n")
            else:
                updated = update_versions_env_text(
                    versions_path.read_text(encoding="utf-8"),
                    version=new_version,
                    tag=new_tag,
                    commit=new_commit,
                    tarball_url=tarball_url,
                    tarball_sha256=sha,
                )
                versions_path.write_text(updated, encoding="utf-8", newline="\n")

    if args.github_output:
        _write_github_output(
            pathlib.Path(args.github_output),
            {
                "update_available": "true" if result["update_available"] else "false",
                "old_version": result["old_version"],
                "new_version": result["new_version"],
                "new_tag": result["new_tag"],
                "release_url": result["release_url"],
                "patch_ok": "true" if result["patch_ok"] is True else "false",
                "new_commit": result["new_commit"],
                "tarball_sha256": result["tarball_sha256"],
            },
        )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"t3os upstream: current={old_version} latest={new_version} "
            f"update_available={update_available} patch_ok={result['patch_ok']}"
        )
        if result["patch_message"]:
            print(result["patch_message"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
