#!/usr/bin/env python3
"""Route, reset, and apply kernel patches across ACK and super-repo trees.

Kleaf Pixel kernel checkouts (such as GrapheneOS ``kernel_pixel_6.1``) split
sources across two Git repositories:
  - the common kernel submodule (``common/ack`` or ``common``), and
  - the top-level kernel super-repo (which hosts out-of-tree modules under
    ``private/google-modules/...``, e.g. Broadcom Wi-Fi drivers).

This helper inspects each unified diff via Git's own patch parser, verifies
that both targets are Git worktree roots and that every touched path is a
tracked non-gitlink file in exactly one of the two repositories, tracks
previously applied paths in each repository's private Git directory so removed
patches are still reset cleanly on subsequent ``baseline``/``custom`` builds,
applies patches in order for ``BUILD_MODE=custom`` with full rollback on apply
or manifest write failure, and atomically writes a tab-separated manifest for
build / license reporting.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import tempfile
from typing import Iterable, Literal, Sequence


TargetKey = Literal["ack", "src"]
STATE_FILENAME = "headless-phone-managed-paths.json"


class PatchError(RuntimeError):
    """Raised when a kernel patch cannot be safely resolved, reset, or applied."""


@dataclasses.dataclass(frozen=True)
class PatchPlan:
    patch: pathlib.Path
    manifest_name: str
    paths: tuple[str, ...]
    target_key: TargetKey
    target_dir: pathlib.Path
    target_label: str


@dataclasses.dataclass(frozen=True)
class PatchResult:
    patch: pathlib.Path
    manifest_name: str
    target_key: TargetKey
    target_label: str
    status: Literal["applied", "skipped"]


def _clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment stripped of ambient Git repo overrides."""
    env = os.environ.copy()
    for var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    ):
        env.pop(var, None)
    if extra:
        env.update(extra)
    return env


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _validate_rel_path(path_str: str, patch_name: str) -> str:
    if not path_str:
        raise PatchError(f"{patch_name}: empty path entry in patch")
    if path_str.startswith("/") or path_str.startswith("\\"):
        raise PatchError(f"{patch_name}: absolute path not allowed: {path_str!r}")
    parts = pathlib.PurePosixPath(path_str).parts
    if any(part in (".", "..", "") for part in parts):
        raise PatchError(f"{patch_name}: invalid relative path: {path_str!r}")
    return path_str


def _patch_manifest_name(
    patch_path: pathlib.Path,
    patches_root: pathlib.Path | None = None,
) -> str:
    if patches_root is None:
        return patch_path.name
    try:
        rel = patch_path.resolve().relative_to(patches_root.resolve())
    except ValueError as exc:
        raise PatchError(
            f"{patch_path}: patch is outside --patches-root ({patches_root})"
        ) from exc
    return rel.as_posix()


def ensure_git_worktree_root(repo_dir: pathlib.Path, label: str) -> pathlib.Path:
    """Verify ``repo_dir`` is the root of a Git worktree (not a nested subdir)."""
    if not repo_dir.is_dir():
        raise PatchError(f"{label} ({repo_dir}) does not exist or is not a directory")

    env = _clean_git_env()
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "rev-parse",
            "--is-inside-work-tree",
            "--show-toplevel",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise PatchError(f"{label} ({repo_dir}) is not a Git worktree root: {err}")

    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 2 or lines[0] != "true":
        raise PatchError(
            f"{label} ({repo_dir}) is not inside a Git worktree (rev-parse returned {lines!r})"
        )

    toplevel = pathlib.Path(lines[1])
    try:
        is_root = toplevel.exists() and os.path.samefile(toplevel, repo_dir)
    except OSError as exc:
        raise PatchError(
            f"{label} ({repo_dir}) could not be verified against Git toplevel {toplevel}: {exc}"
        ) from exc

    if not is_root:
        raise PatchError(
            f"{label} ({repo_dir}) is a nested directory inside Git worktree root "
            f"{toplevel}; target must be a standalone Git worktree root"
        )
    return repo_dir.resolve()


def _git_state_path(repo_dir: pathlib.Path, label: str) -> pathlib.Path:
    env = _clean_git_env()
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--git-path", STATE_FILENAME],
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        err = proc.stderr.strip() or proc.stdout.strip()
        raise PatchError(f"failed to resolve git state path for {label} ({repo_dir}): {err}")
    raw = pathlib.Path(proc.stdout.strip())
    if not raw.is_absolute():
        raw = repo_dir / raw
    return raw.resolve()


def _write_text_atomic(dest: pathlib.Path, content: str) -> None:
    if dest.exists() and dest.is_dir():
        raise OSError(f"destination is a directory: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: pathlib.Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(dest.parent),
            prefix=f".{dest.name}.tmp-",
            delete=False,
        ) as fh:
            tmp_path = pathlib.Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _remove_stale_file(path: pathlib.Path | None) -> None:
    if path is None:
        return
    try:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _read_managed_state(state_path: pathlib.Path, label: str) -> list[str]:
    if not state_path.exists():
        return []
    try:
        raw = state_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise PatchError(f"failed to read managed patch state for {label} ({state_path}): {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("paths"), list):
        raise PatchError(f"corrupt managed patch state for {label} ({state_path})")
    paths: list[str] = []
    for item in data["paths"]:
        if not isinstance(item, str):
            raise PatchError(f"corrupt path entry in managed patch state for {label} ({state_path})")
        paths.append(_validate_rel_path(item, state_path.name))
    return _dedupe(paths)


def _write_managed_state(state_path: pathlib.Path, paths: Sequence[str], label: str) -> None:
    payload = json.dumps({"paths": _dedupe(paths)}, indent=2) + "\n"
    try:
        _write_text_atomic(state_path, payload)
    except OSError as exc:
        raise PatchError(f"failed to write managed patch state for {label} ({state_path}): {exc}") from exc


def extract_patch_paths(patch_path: pathlib.Path) -> list[str]:
    """Return the deduplicated tracked paths modified by ``patch_path``.

    Uses ``git apply --numstat -z`` and ``git apply --summary`` inside an
    isolated non-Git directory so ambient repository working directories never
    filter or rewrite paths. Rejects empty patches, file creations, renames,
    and copies so ``git checkout HEAD -- <paths>`` can always reset cleanly.
    """
    abs_patch = patch_path.resolve()
    if not abs_patch.is_file():
        raise PatchError(f"patch file not found: {patch_path}")

    with tempfile.TemporaryDirectory(prefix="headless-patch-inspect-") as tmpdir:
        ceiling = os.path.dirname(os.path.abspath(tmpdir))
        env = _clean_git_env({"GIT_CEILING_DIRECTORIES": ceiling})

        numstat = subprocess.run(
            ["git", "apply", "--numstat", "-z", str(abs_patch)],
            cwd=tmpdir,
            env=env,
            capture_output=True,
        )
        if numstat.returncode != 0:
            err = numstat.stderr.decode("utf-8", errors="replace").strip()
            raise PatchError(
                f"{patch_path.name}: failed to parse patch with git apply --numstat: {err}"
            )

        summary = subprocess.run(
            ["git", "apply", "--summary", str(abs_patch)],
            cwd=tmpdir,
            env=env,
            capture_output=True,
        )
        if summary.returncode != 0:
            err = summary.stderr.decode("utf-8", errors="replace").strip()
            raise PatchError(
                f"{patch_path.name}: failed to inspect patch summary: {err}"
            )

    summary_text = summary.stdout.decode("utf-8", errors="replace")
    for raw_line in summary_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("create "):
            raise PatchError(
                f"{patch_path.name}: creating new files is unsupported for managed resets ({line})"
            )
        if line.startswith("rename ") or line.startswith("copy "):
            raise PatchError(
                f"{patch_path.name}: file renames/copies are unsupported for managed resets ({line})"
            )

    raw_bytes = numstat.stdout
    if not raw_bytes:
        raise PatchError(f"{patch_path.name}: patch contains no file changes")

    tokens = raw_bytes.split(b"\x00")
    if tokens and tokens[-1] == b"":
        tokens.pop()

    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        rec = tokens[idx]
        idx += 1
        fields = rec.split(b"\t", 2)
        if len(fields) != 3:
            raise PatchError(
                f"{patch_path.name}: unexpected git apply --numstat record: {rec!r}"
            )
        path_bytes = fields[2]
        if not path_bytes:
            # Rename/copy record format in `git apply --numstat -z`:
            # `<ins>\t<del>\t\0<old>\0<new>\0`
            raise PatchError(
                f"{patch_path.name}: file renames/copies are unsupported for managed resets"
            )
        rel_path = _validate_rel_path(
            path_bytes.decode("utf-8", errors="surrogateescape"),
            patch_path.name,
        )
        paths.append(rel_path)

    deduped = _dedupe(paths)
    if not deduped:
        raise PatchError(f"{patch_path.name}: patch contains no file paths")
    return deduped


def is_head_file(repo_dir: pathlib.Path, rel_path: str) -> bool:
    """Return True iff ``rel_path`` is an exact ``blob`` entry in ``repo_dir``'s ``HEAD``."""
    env = _clean_git_env()
    proc = subprocess.run(
        [
            "git",
            "--literal-pathspecs",
            "-C",
            str(repo_dir),
            "ls-tree",
            "-z",
            "HEAD",
            "--",
            rel_path,
        ],
        env=env,
        capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return False

    entries = [e for e in proc.stdout.split(b"\x00") if e]
    for entry in entries:
        meta, sep, path_bytes = entry.partition(b"\t")
        if not sep:
            continue
        entry_path = path_bytes.decode("utf-8", errors="surrogateescape")
        if entry_path != rel_path:
            continue
        parts = meta.decode("ascii", errors="replace").split()
        # `<mode> <type> <oid>`; require an exact blob entry (excludes trees and 160000 gitlinks).
        if len(parts) >= 2 and parts[1] == "blob":
            return True
    return False


def resolve_patch_target(
    patch_path: pathlib.Path,
    ack_dir: pathlib.Path,
    src_dir: pathlib.Path,
    ack_label: str = "common/ack",
    src_label: str = "kernel_pixel_6.1",
    *,
    patches_root: pathlib.Path | None = None,
    _validated_roots: bool = False,
) -> PatchPlan:
    """Determine whether ``patch_path`` targets ``ack_dir`` or ``src_dir``."""
    if not _validated_roots:
        ensure_git_worktree_root(ack_dir, ack_label)
        ensure_git_worktree_root(src_dir, src_label)

    manifest_name = _patch_manifest_name(patch_path, patches_root)
    paths = extract_patch_paths(patch_path)
    same_repo = os.path.samefile(ack_dir, src_dir)

    in_ack: list[bool] = []
    in_src: list[bool] = []
    for rel_path in paths:
        ack_hit = is_head_file(ack_dir, rel_path)
        src_hit = False if same_repo else is_head_file(src_dir, rel_path)
        if not ack_hit and not src_hit:
            raise PatchError(
                f"{manifest_name}: path '{rel_path}' is not tracked in "
                f"{ack_label} ({ack_dir}) or {src_label} ({src_dir})"
            )
        in_ack.append(ack_hit)
        in_src.append(src_hit)

    fits_ack = all(in_ack)
    fits_src = all(in_src)

    if fits_ack and not fits_src:
        return PatchPlan(
            patch=patch_path,
            manifest_name=manifest_name,
            paths=tuple(paths),
            target_key="ack",
            target_dir=ack_dir,
            target_label=ack_label,
        )
    if fits_src and not fits_ack:
        return PatchPlan(
            patch=patch_path,
            manifest_name=manifest_name,
            paths=tuple(paths),
            target_key="src",
            target_dir=src_dir,
            target_label=src_label,
        )
    if fits_ack and fits_src:
        raise PatchError(
            f"{manifest_name}: ambiguous target — all paths ({', '.join(paths)}) "
            f"are tracked in both {ack_label} and {src_label}"
        )
    raise PatchError(
        f"{manifest_name}: mixes paths across {ack_label} and {src_label}; "
        f"split into separate patches per repository"
    )


def _git_checkout_head(repo_dir: pathlib.Path, paths: Sequence[str], label: str) -> None:
    if not paths:
        return
    env = _clean_git_env()
    proc = subprocess.run(
        [
            "git",
            "--literal-pathspecs",
            "-C",
            str(repo_dir),
            "checkout",
            "HEAD",
            "--",
            *paths,
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise PatchError(
            f"failed to reset managed paths in {label} ({repo_dir}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )


def _git_apply(repo_dir: pathlib.Path, patch_path: pathlib.Path, label: str) -> None:
    abs_patch = patch_path.resolve()
    env = _clean_git_env()
    for extra_args in (["--check"], []):
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "apply", *extra_args, str(abs_patch)],
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            phase = "apply --check" if extra_args else "apply"
            raise PatchError(
                f"{patch_path.name}: git {phase} failed in {label} ({repo_dir}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )


def _write_manifest(manifest_path: pathlib.Path | None, results: Sequence[PatchResult]) -> None:
    if manifest_path is None:
        return
    lines = [
        f"{res.manifest_name}\t{res.target_label}\t{res.status}\n"
        for res in results
    ]
    try:
        _write_text_atomic(manifest_path, "".join(lines))
    except OSError as exc:
        raise PatchError(f"failed to write patch manifest ({manifest_path}): {exc}") from exc


def sync_and_apply_patches(
    ack_dir: pathlib.Path,
    src_dir: pathlib.Path,
    patch_files: Sequence[pathlib.Path],
    mode: str,
    *,
    ack_label: str = "common/ack",
    src_label: str = "kernel_pixel_6.1",
    ack_reset_paths: Sequence[str] = (),
    src_reset_paths: Sequence[str] = (),
    patches_root: pathlib.Path | None = None,
    manifest_path: pathlib.Path | None = None,
) -> list[PatchResult]:
    """Reset managed paths across both repos and apply patches in ``custom`` mode."""
    if mode not in ("custom", "baseline"):
        raise PatchError(f"invalid mode {mode!r} (expected 'custom' or 'baseline')")

    ensure_git_worktree_root(ack_dir, ack_label)
    ensure_git_worktree_root(src_dir, src_label)
    same_repo = os.path.samefile(ack_dir, src_dir)

    plans: list[PatchPlan] = []
    seen_names: set[str] = set()
    for pf in patch_files:
        plan = resolve_patch_target(
            pf,
            ack_dir=ack_dir,
            src_dir=src_dir,
            ack_label=ack_label,
            src_label=src_label,
            patches_root=patches_root,
            _validated_roots=True,
        )
        if plan.manifest_name in seen_names:
            raise PatchError(
                f"duplicate patch manifest entry {plan.manifest_name!r}; "
                f"pass --patches-root or rename conflicting patch files"
            )
        seen_names.add(plan.manifest_name)
        plans.append(plan)

    ack_state_path = _git_state_path(ack_dir, ack_label)
    src_state_path = None if same_repo else _git_state_path(src_dir, src_label)

    prior_ack_paths = [
        p for p in _read_managed_state(ack_state_path, ack_label)
        if is_head_file(ack_dir, p)
    ]
    prior_src_paths = (
        []
        if src_state_path is None
        else [
            p for p in _read_managed_state(src_state_path, src_label)
            if is_head_file(src_dir, p)
        ]
    )

    cur_ack_patch_paths = _dedupe(
        p for plan in plans if plan.target_key == "ack" for p in plan.paths
    )
    cur_src_patch_paths = _dedupe(
        p for plan in plans if plan.target_key == "src" for p in plan.paths
    )

    ack_paths = _dedupe([*ack_reset_paths, *prior_ack_paths, *cur_ack_patch_paths])
    src_paths = _dedupe([*src_reset_paths, *prior_src_paths, *cur_src_patch_paths])

    def _rollback() -> None:
        for repo_dir, paths, st_path, label in (
            (ack_dir, ack_paths, ack_state_path, ack_label),
            (src_dir, src_paths, src_state_path, src_label),
        ):
            reset_ok = True
            if paths:
                try:
                    _git_checkout_head(repo_dir, paths, label)
                except PatchError as rb_err:
                    reset_ok = False
                    print(f"WARN: rollback failed for {label}: {rb_err}", file=sys.stderr)
            if reset_ok and st_path is not None:
                try:
                    _write_managed_state(st_path, [], label)
                except PatchError as st_err:
                    print(f"WARN: state clear failed for {label}: {st_err}", file=sys.stderr)
        _remove_stale_file(manifest_path)

    # Phase 1: reset both repos cleanly to HEAD (including paths remembered from prior runs).
    try:
        _git_checkout_head(ack_dir, ack_paths, ack_label)
        _git_checkout_head(src_dir, src_paths, src_label)
    except PatchError:
        _remove_stale_file(manifest_path)
        raise

    # Clear any prior manifest now that both worktrees are back at HEAD so even
    # an abrupt kill mid-apply cannot leave a stale "applied" report behind.
    _remove_stale_file(manifest_path)

    # Phase 2: persist pending managed paths BEFORE the first apply (write-ahead log
    # so even an abrupt crash / SIGKILL mid-apply still resets modified files on the
    # next run), apply patches in custom mode, and atomically publish the manifest.
    results: list[PatchResult] = []
    try:
        if mode == "custom":
            _write_managed_state(ack_state_path, cur_ack_patch_paths, ack_label)
            if src_state_path is not None:
                _write_managed_state(src_state_path, cur_src_patch_paths, src_label)
            for plan in plans:
                print(
                    f"--- Applying kernel patch ({plan.target_label}): {plan.manifest_name} ---",
                    flush=True,
                )
                _git_apply(plan.target_dir, plan.patch, plan.target_label)
                results.append(
                    PatchResult(
                        patch=plan.patch,
                        manifest_name=plan.manifest_name,
                        target_key=plan.target_key,
                        target_label=plan.target_label,
                        status="applied",
                    )
                )
        else:
            _write_managed_state(ack_state_path, [], ack_label)
            if src_state_path is not None:
                _write_managed_state(src_state_path, [], src_label)
            for plan in plans:
                results.append(
                    PatchResult(
                        patch=plan.patch,
                        manifest_name=plan.manifest_name,
                        target_key=plan.target_key,
                        target_label=plan.target_label,
                        status="skipped",
                    )
                )

        _write_manifest(manifest_path, results)
    except (PatchError, OSError) as exc:
        _rollback()
        if isinstance(exc, PatchError):
            raise
        raise PatchError(str(exc)) from exc

    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reset managed kernel paths and apply patches to ACK or super-repo."
    )
    parser.add_argument("--ack-dir", required=True, type=pathlib.Path)
    parser.add_argument("--src-dir", required=True, type=pathlib.Path)
    parser.add_argument("--ack-label", default="common/ack")
    parser.add_argument("--src-label", default="kernel_pixel_6.1")
    parser.add_argument("--mode", required=True, choices=("custom", "baseline"))
    parser.add_argument(
        "--patches-root",
        type=pathlib.Path,
        default=None,
        help="Optional root directory to record relative patch paths in the manifest.",
    )
    parser.add_argument(
        "--ack-reset-path",
        action="append",
        default=[],
        help="Additional tracked path in ack-dir to reset to HEAD (repeatable).",
    )
    parser.add_argument(
        "--src-reset-path",
        action="append",
        default=[],
        help="Additional tracked path in src-dir to reset to HEAD (repeatable).",
    )
    parser.add_argument(
        "--manifest",
        type=pathlib.Path,
        default=None,
        help="Optional TSV file path to record <relpath>\\t<target_label>\\t<status>.",
    )
    parser.add_argument("patches", nargs="*", type=pathlib.Path)

    args = parser.parse_args(argv)
    try:
        sync_and_apply_patches(
            ack_dir=args.ack_dir,
            src_dir=args.src_dir,
            patch_files=args.patches,
            mode=args.mode,
            ack_label=args.ack_label,
            src_label=args.src_label,
            ack_reset_paths=args.ack_reset_path,
            src_reset_paths=args.src_reset_path,
            patches_root=args.patches_root,
            manifest_path=args.manifest,
        )
    except PatchError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
