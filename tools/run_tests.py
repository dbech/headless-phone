#!/usr/bin/env python3
"""Zero-dependency parallel Python unittest runner for headless-phone.

Runs `tests/test_*.py` modules across CPU cores via `ProcessPoolExecutor`
while scheduling the largest test modules first to avoid tail stragglers.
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
import io
import os
import pathlib
import sys
import time
import unittest
from dataclasses import dataclass

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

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
class ModuleResult:
    module: str
    tests_run: int
    duration_s: float
    failures: list[tuple[str, str]]
    errors: list[tuple[str, str]]
    skipped: list[tuple[str, str]]
    unexpected_successes: list[str]
    output: str


def resolve_test_modules(targets: list[str], *, tests_dir: pathlib.Path) -> list[str]:
    """Resolve CLI test paths or module names into dotted `tests.<mod>` names."""
    if not targets:
        paths = sorted(tests_dir.glob("test_*.py"))
        # Schedule known heavy modules first, then largest files, to minimize parallel tail latency.
        paths.sort(key=lambda p: (_PRIORITY_RANK.get(p.stem, len(_PRIORITY_RANK)), -p.stat().st_size, p.name))
        return [f"tests.{p.stem}" for p in paths]

    modules: list[str] = []
    seen: set[str] = set()
    for raw in targets:
        cand = raw.strip()
        if not cand:
            continue
        p = pathlib.Path(cand)
        if not p.is_absolute():
            p = (REPO_ROOT / cand) if (REPO_ROOT / cand).exists() else (tests_dir / cand)
        if p.is_dir():
            for child in sorted(p.glob("test_*.py"), key=lambda x: (-x.stat().st_size, x.name)):
                mod = f"tests.{child.stem}"
                if mod not in seen:
                    seen.add(mod)
                    modules.append(mod)
            continue
        if p.is_file() and p.suffix == ".py":
            mod = f"tests.{p.stem}"
        else:
            stem = cand.removesuffix(".py").replace("/", ".").replace("\\", ".")
            if not stem.startswith("tests."):
                stem = f"tests.{stem}"
            mod = stem
        if mod not in seen:
            seen.add(mod)
            modules.append(mod)
    return modules


def _run_module_worker(module_name: str, capture_output: bool, parallel: bool) -> ModuleResult:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    if os.name == "posix":
        os.umask(0o022)
    os.environ.setdefault("HEADLESS_ZSTD_LEVEL", "1")
    if parallel:
        os.environ.setdefault("HEADLESS_ZSTD_THREADS", "1")

    t0 = time.perf_counter()
    buf = io.StringIO()
    res = unittest.TestResult()

    def _exec() -> None:
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromName(module_name)
        suite.run(res)

    if capture_output:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            _exec()
    else:
        _exec()

    dt = time.perf_counter() - t0
    return ModuleResult(
        module=module_name,
        tests_run=res.testsRun,
        duration_s=dt,
        failures=[(t.id(), tb) for t, tb in res.failures],
        errors=[(t.id(), tb) for t, tb in res.errors],
        skipped=[(t.id(), reason) for t, reason in res.skipped],
        unexpected_successes=[t.id() for t in res.unexpectedSuccesses],
        output=buf.getvalue(),
    )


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
    parser.add_argument("--timing", action="store_true", help="Print slowest modules and parallel speedup")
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

    modules = resolve_test_modules(args.targets, tests_dir=args.tests_dir)
    if not modules:
        print("ERROR: no test modules found", file=sys.stderr)
        return 2

    workers = args.jobs if args.jobs > 0 else (os.cpu_count() or 1)
    workers = max(1, min(workers, len(modules)))
    capture_output = workers > 1 or not args.show_output

    t_wall0 = time.perf_counter()
    results: list[ModuleResult] = []
    if workers == 1:
        for mod in modules:
            r = _run_module_worker(mod, capture_output=capture_output, parallel=False)
            results.append(r)
            if args.verbose:
                status = "OK" if (not r.failures and not r.errors and not r.unexpected_successes) else "FAIL"
                print(f"[{status}] {r.module} ({r.tests_run} tests, {r.duration_s:.2f}s)", flush=True)
    else:
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
            fut_map = {pool.submit(_run_module_worker, mod, capture_output, True): mod for mod in modules}
            for fut in concurrent.futures.as_completed(fut_map):
                r = fut.result()
                results.append(r)
                if args.verbose:
                    status = "OK" if (not r.failures and not r.errors and not r.unexpected_successes) else "FAIL"
                    print(f"[{status}] {r.module} ({r.tests_run} tests, {r.duration_s:.2f}s)", flush=True)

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
        speedup = (cpu_sum_s / wall_s) if wall_s > 0 else 1.0
        print(f"\nSlowest modules (wall={wall_s:.2f}s, serial_sum={cpu_sum_s:.2f}s, speedup={speedup:.1f}x, workers={workers}):")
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
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
