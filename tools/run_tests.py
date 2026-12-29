#!/usr/bin/env python3
"""Zero-dependency parallel Python unittest runner for headless-phone.

Runs `tests/test_*.py` modules across CPU cores via `ProcessPoolExecutor`
while scheduling the longest test modules first to avoid tail stragglers.
Sets `umask 022` (matching CI and `AGENTS.md`) and defaults
`HEADLESS_ZSTD_LEVEL=1` when unset so unit-test archives avoid `-19` CPU/RAM
overhead without changing production defaults.

Usage:
  python3 tools/run_tests.py                         # run full suite in parallel
  python3 tools/run_tests.py --fail-on-skip --timing # CI / pre-merge mode
  python3 tools/run_tests.py tests/test_ci_plan.py   # targeted subset

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import importlib.util
import io
import os
import pathlib
import sys
import time
import traceback
import unittest
from dataclasses import dataclass

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
NO_TESTS_EXITCODE = 5

# Known longest-running test modules scheduled first to avoid parallel tail stragglers.
_PRIORITY_MODULES: tuple[str, ...] = (
    "test_frigate_bridge",
    "test_ci_arch_workflow",
    "test_arch_rootfs",
    "test_update",
    "test_audio_haptics",
    "test_initramfs_fsck",
    "test_multi_device",
    "test_kismet_example",
    "test_pacman_repo",
    "test_boot_ctl",
    "test_apt_repo",
    "test_tof_torch_qi_buttons",
)
_PRIORITY_RANK = {name: idx for idx, name in enumerate(_PRIORITY_MODULES)}


@dataclass(frozen=True)
class ModuleTarget:
    name: str
    path: pathlib.Path


@dataclass(frozen=True)
class ModuleResult:
    module: str
    tests_run: int
    duration_s: float
    failures: list[tuple[str, str]]
    errors: list[tuple[str, str]]
    skipped: list[tuple[str, str]]
    unexpected_successes: list[str]
    output: str


def _module_sort_key(path: pathlib.Path, tests_root: pathlib.Path) -> tuple[int, int, str]:
    rel = path.relative_to(tests_root).as_posix()
    return (_PRIORITY_RANK.get(path.stem, len(_PRIORITY_RANK)), -path.stat().st_size, rel)


def _discover_test_files(root: pathlib.Path) -> list[pathlib.Path]:
    """Recursively discover `test_*.py` files under `root` (skipping non-package subdirs without __init__.py)."""
    found: list[pathlib.Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur = pathlib.Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith((".", "__")) and (cur / d / "__init__.py").is_file()
        )
        for fn in sorted(filenames):
            if fn.startswith("test_") and fn.endswith(".py"):
                found.append(cur / fn)
    return found


def _path_to_module_name(path: pathlib.Path, tests_root: pathlib.Path) -> str:
    rel = path.resolve().relative_to(tests_root.resolve())
    parts = list(rel.with_suffix("").parts)
    return ".".join([tests_root.name, *parts])


def resolve_test_targets(targets: list[str], *, tests_dir: pathlib.Path) -> list[ModuleTarget]:
    """Resolve CLI test paths, directories, or dotted names into verified `ModuleTarget`s under `tests_dir`."""
    tests_root = tests_dir.resolve()
    if not targets:
        paths = _discover_test_files(tests_root)
        paths.sort(key=lambda p: _module_sort_key(p, tests_root))
        return [ModuleTarget(name=_path_to_module_name(p, tests_root), path=p) for p in paths]

    resolved: list[ModuleTarget] = []
    seen: set[pathlib.Path] = set()

    def _add(p: pathlib.Path) -> None:
        rp = p.resolve()
        try:
            rp.relative_to(tests_root)
        except ValueError as exc:
            raise ValueError(f"test target {p} is outside tests directory {tests_root}") from exc
        if rp not in seen:
            seen.add(rp)
            resolved.append(ModuleTarget(name=_path_to_module_name(rp, tests_root), path=rp))

    for raw in targets:
        cand = raw.strip()
        if not cand:
            continue
        while cand.startswith("./"):
            cand = cand[2:]
        p = pathlib.Path(cand)
        if not p.is_absolute():
            p = (REPO_ROOT / cand) if (REPO_ROOT / cand).exists() else (tests_root / cand)
        if p.is_dir():
            sub_paths = _discover_test_files(p.resolve())
            sub_paths.sort(key=lambda x: _module_sort_key(x, tests_root))
            for child in sub_paths:
                _add(child)
            continue
        if p.is_file() and p.suffix == ".py":
            _add(p)
            continue

        # Dotted module name (e.g. `tests.test_ci_plan` or `test_ci_plan`).
        dotted = cand.removesuffix(".py").replace("/", ".").replace("\\", ".")
        prefix = f"{tests_root.name}."
        rel_dotted = dotted[len(prefix):] if dotted.startswith(prefix) else dotted
        candidate_file = tests_root.joinpath(*rel_dotted.split(".")).with_suffix(".py")
        if not candidate_file.is_file():
            raise FileNotFoundError(f"test target not found under {tests_root}: {raw!r}")
        _add(candidate_file)

    return resolved


def resolve_test_modules(targets: list[str], *, tests_dir: pathlib.Path) -> list[str]:
    """Resolve CLI test paths or module names into dotted `tests.<mod>` names."""
    return [t.name for t in resolve_test_targets(targets, tests_dir=tests_dir)]


def _load_module_from_target(target: ModuleTarget, tests_root: pathlib.Path):
    """Load `target.path` directly so installed third-party `tests` packages cannot shadow repo tests."""
    parent_dir = str(tests_root.parent)
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    spec = importlib.util.spec_from_file_location(target.name, target.path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to create module spec for {target.path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[target.name] = module
    spec.loader.exec_module(module)
    loaded_file = getattr(module, "__file__", None)
    if not loaded_file or pathlib.Path(loaded_file).resolve() != target.path.resolve():
        raise ImportError(f"loaded module {target.name} from unexpected origin {loaded_file!r}")
    return module


def _run_module_worker(target: ModuleTarget, tests_root: pathlib.Path, capture_output: bool, parallel: bool) -> ModuleResult:
    if os.name == "posix":
        os.umask(0o022)
    os.environ.setdefault("HEADLESS_ZSTD_LEVEL", "1")
    if parallel:
        os.environ.setdefault("HEADLESS_ZSTD_THREADS", "1")

    t0 = time.perf_counter()
    buf = io.StringIO()
    res = unittest.TestResult()
    load_errors: list[tuple[str, str]] = []

    def _exec() -> None:
        loader = unittest.TestLoader()
        mod = _load_module_from_target(target, tests_root)
        suite = loader.loadTestsFromModule(mod)
        suite.run(res)

    try:
        if capture_output:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                _exec()
        else:
            _exec()
    except KeyboardInterrupt:
        raise
    except BaseException:
        # Capture import-time SyntaxError, RuntimeError, and SystemExit (including sys.exit(0))
        # as a module error instead of letting it abort the pool or exit CI with status 0.
        load_errors.append((target.name, traceback.format_exc()))

    dt = time.perf_counter() - t0
    return ModuleResult(
        module=target.name,
        tests_run=res.testsRun,
        duration_s=dt,
        failures=[(t.id(), tb) for t, tb in res.failures],
        errors=[*load_errors, *((t.id(), tb) for t, tb in res.errors)],
        skipped=[(t.id(), reason) for t, reason in res.skipped],
        unexpected_successes=[t.id() for t in res.unexpectedSuccesses],
        output=buf.getvalue(),
    )


def _format_status(r: ModuleResult, fail_on_skip: bool) -> str:
    if r.failures or r.errors or r.unexpected_successes:
        return "FAIL"
    if fail_on_skip and r.skipped:
        return "SKIP"
    return "OK"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run headless-phone Python unit tests in parallel.")
    parser.add_argument("targets", nargs="*", help="Optional test files, directories, or module names")
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=0,
        help="Worker processes (default: CPU count, clamped to module count)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Print per-module pass lines")
    parser.add_argument("--timing", action="store_true", help="Print slowest modules and effective concurrency")
    parser.add_argument("--fail-on-skip", action="store_true", help="Exit non-zero if any test is skipped")
    parser.add_argument("--show-output", action="store_true", help="Print captured stdout/stderr for passing modules")
    parser.add_argument(
        "--tests-dir",
        type=pathlib.Path,
        default=REPO_ROOT / "tests",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    if args.jobs < 0:
        parser.error("--jobs must be >= 0")

    if os.name == "posix":
        os.umask(0o022)
    os.environ.setdefault("HEADLESS_ZSTD_LEVEL", "1")

    tests_root = args.tests_dir.resolve()
    try:
        targets = resolve_test_targets(args.targets, tests_dir=tests_root)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if not targets:
        print("ERROR: no test modules found", file=sys.stderr)
        return 2

    workers = args.jobs if args.jobs > 0 else (os.cpu_count() or 1)
    workers = max(1, min(workers, len(targets)))
    capture_output = workers > 1 or not args.show_output

    t_wall0 = time.perf_counter()
    results: list[ModuleResult] = []
    if workers == 1:
        for target in targets:
            r = _run_module_worker(target, tests_root, capture_output=capture_output, parallel=False)
            results.append(r)
            if args.verbose:
                status = _format_status(r, args.fail_on_skip)
                skip_note = f", {len(r.skipped)} skipped" if r.skipped else ""
                print(f"[{status}] {r.module} ({r.tests_run} tests{skip_note}, {r.duration_s:.2f}s)", flush=True)
    else:
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
            fut_map = {
                pool.submit(_run_module_worker, target, tests_root, capture_output, True): target
                for target in targets
            }
            for fut in concurrent.futures.as_completed(fut_map):
                target = fut_map[fut]
                try:
                    r = fut.result()
                except KeyboardInterrupt:
                    raise
                except BaseException:
                    r = ModuleResult(
                        module=target.name,
                        tests_run=0,
                        duration_s=0.0,
                        failures=[],
                        errors=[(target.name, traceback.format_exc())],
                        skipped=[],
                        unexpected_successes=[],
                        output="",
                    )
                results.append(r)
                if args.verbose:
                    status = _format_status(r, args.fail_on_skip)
                    skip_note = f", {len(r.skipped)} skipped" if r.skipped else ""
                    print(f"[{status}] {r.module} ({r.tests_run} tests{skip_note}, {r.duration_s:.2f}s)", flush=True)

    wall_s = time.perf_counter() - t_wall0
    cpu_sum_s = sum(r.duration_s for r in results)
    total_tests = sum(r.tests_run for r in results)
    all_failures = [(r.module, tid, tb) for r in results for tid, tb in r.failures]
    all_errors = [(r.module, tid, tb) for r in results for tid, tb in r.errors]
    all_skipped = [(r.module, tid, reason) for r in results for tid, reason in r.skipped]
    all_unexpected = [(r.module, tid) for r in results for tid in r.unexpected_successes]

    for r in sorted(results, key=lambda x: x.module):
        if (r.failures or r.errors or r.unexpected_successes or args.show_output) and r.output.strip():
            print(f"\n--- Output from {r.module} ---\n{r.output.rstrip()}", file=sys.stderr)

    for label, entries in (("ERROR", all_errors), ("FAIL", all_failures)):
        for _mod, tid, tb in entries:
            print(f"\n{'=' * 70}\n{label}: {tid}\n{'-' * 70}\n{tb.rstrip()}", file=sys.stderr)
    for _mod, tid in all_unexpected:
        print(f"\n{'=' * 70}\nUNEXPECTED SUCCESS: {tid}\n{'-' * 70}", file=sys.stderr)

    if args.timing:
        concurrency = (cpu_sum_s / wall_s) if wall_s > 0 else 1.0
        print(
            f"\nSlowest modules (wall={wall_s:.2f}s, module_cpu_sum={cpu_sum_s:.2f}s, "
            f"concurrency={concurrency:.1f}x, workers={workers}):"
        )
        for r in sorted(results, key=lambda x: -x.duration_s)[:10]:
            print(f"  {r.duration_s:6.2f}s  {r.module} ({r.tests_run} tests)")

    summary = (
        f"\nRan {total_tests} tests across {len(results)} modules in {wall_s:.2f}s "
        f"(workers={workers}, failures={len(all_failures)}, errors={len(all_errors)}, "
        f"unexpected_successes={len(all_unexpected)}, skipped={len(all_skipped)})"
    )
    print(summary)

    if all_failures or all_errors or all_unexpected:
        print("FAILED", file=sys.stderr)
        return 1
    if args.fail_on_skip and all_skipped:
        for _mod, tid, reason in all_skipped:
            print(f"SKIPPED (disallowed by --fail-on-skip): {tid}: {reason}", file=sys.stderr)
        print("FAILED (skipped tests present)", file=sys.stderr)
        return 1
    if total_tests == 0 and not all_skipped:
        print("NO TESTS RAN", file=sys.stderr)
        return NO_TESTS_EXITCODE
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
