#!/usr/bin/env python3
"""Pixel 6 / 6 Pro (GS101) Mali-G78 MP20 GPU OpenCL 3.0 Compute CLI.

Drives the 20-core ARM Mali-G78 GPU (`/dev/mali0`) directly on vanilla Debian
arm64 Linux via Android's read-only `/vendor/lib64/libOpenCL.so` +
`libGLES_mali.so` and ephemeral read-only bionic runtime extracted from the
phone's own `super` partition — zero Android init, zero Binder, zero
proprietary binary redistribution.

Subcommands:
  setup     Extract ephemeral /run/headless-bionic runtime from super (idempotent).
  teardown  Remove ephemeral /run/headless-bionic runtime.
  status    Show /dev/mali0 node, kernel DVFS frequency/utilization, and readiness.
  info      Query OpenCL 3.0 platform/device specs (CUs, clock, memory, extensions).
  bench     Run verified SAXPY memory bandwidth (GB/s) + FP32 FMA compute (GFLOPS).
  run       Compile and execute a custom OpenCL C (.cl) kernel on the Mali-G78 GPU.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

DEFAULT_LIB_DIR = pathlib.Path("/usr/local/lib/headless-gpu")
DEFAULT_RUNTIME_DIR = pathlib.Path("/run/headless-bionic")
DEFAULT_MALI_DEV = pathlib.Path("/dev/mali0")
DEFAULT_MALI_SYSFS = pathlib.Path("/sys/devices/platform/1c500000.mali")


def _load_bionic_helper() -> Any:
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent / "lib" / "headless_bionic.py",
        pathlib.Path("/usr/local/lib/headless_bionic.py"),
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("headless_bionic", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate headless_bionic.py")


def _read_text(path: pathlib.Path) -> str | None:
    try:
        val = path.read_text(encoding="utf-8", errors="replace").strip()
        return val if val else None
    except OSError:
        return None


def _read_int(path: pathlib.Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw.split()[0], 0)
    except ValueError:
        return None


def read_mali_sysfs(mali_sysfs: pathlib.Path = DEFAULT_MALI_SYSFS) -> dict[str, Any]:
    """Read live Mali-G78 kernel DVFS telemetry from sysfs."""
    cur_khz = _read_int(mali_sysfs / "cur_freq")
    min_khz = _read_int(mali_sysfs / "min_freq")
    max_khz = _read_int(mali_sysfs / "max_freq")
    util = _read_int(mali_sysfs / "utilization")
    gpuinfo = _read_text(mali_sysfs / "gpuinfo")
    # Exynos Mali sysfs reports kHz on some kernels, Hz on devfreq
    def _to_mhz(v: int | None) -> float | None:
        if v is None:
            return None
        if v > 10_000_000:
            return round(v / 1_000_000.0, 1)
        if v > 10_000:
            return round(v / 1_000.0, 1)
        return float(v)

    return {
        "sysfs_present": mali_sysfs.is_dir(),
        "gpuinfo": gpuinfo,
        "cur_freq_mhz": _to_mhz(cur_khz),
        "min_freq_mhz": _to_mhz(min_khz),
        "max_freq_mhz": _to_mhz(max_khz),
        "utilization_pct": util,
    }


def _run_worker(args: argparse.Namespace, worker_args: list[str]) -> dict[str, Any]:
    bio = _load_bionic_helper()
    runtime_dir = pathlib.Path(args.runtime_dir)
    lib_dir = bio.verify_trusted_path(pathlib.Path(args.lib_dir), expect_dir=True, allow_missing_leaf=False)
    worker = bio.verify_trusted_path(lib_dir / "headless-gpu-worker", expect_dir=False, strict_ancestors=False)
    with bio.use_runtime(runtime_dir, auto_setup=True) as paths:
        env = dict(os.environ)
        env["LD_LIBRARY_PATH"] = bio.build_ld_library_path(runtime_dir, paths=paths)
        proc = subprocess.run(
            [str(paths["linker"]), str(worker), *worker_args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    if proc.returncode != 0:
        raise RuntimeError(f"GPU worker failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout)


def cmd_setup(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    res = bio.setup_runtime(pathlib.Path(args.runtime_dir), force=args.force)
    print(json.dumps(res, indent=2))
    return 0


def cmd_teardown(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    bio.teardown_runtime(pathlib.Path(args.runtime_dir))
    print(json.dumps({"status": "ok"}))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    runtime_dir = pathlib.Path(args.runtime_dir)
    lib_dir = pathlib.Path(args.lib_dir)
    sysfs = read_mali_sysfs()
    data = {
        "device": str(DEFAULT_MALI_DEV),
        "device_present": DEFAULT_MALI_DEV.exists(),
        "libopencl_present": pathlib.Path("/vendor/lib64/libOpenCL.so").is_file(),
        "libgles_mali_present": pathlib.Path("/vendor/lib64/egl/libGLES_mali.so").is_file(),
        "worker_present": (lib_dir / "headless-gpu-worker").is_file(),
        "bionic_ready": bio.is_runtime_ready(runtime_dir),
        "sysfs": sysfs,
    }
    data["ready"] = bool(
        data["device_present"]
        and data["libopencl_present"]
        and data["libgles_mali_present"]
        and data["worker_present"]
    )
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"Mali-G78 MP20 OpenCL GPU: {'READY' if data['ready'] else 'NOT READY'}")
        print(f"  Device node:    {data['device']} ({'present' if data['device_present'] else 'missing'})")
        if sysfs["gpuinfo"]:
            print(f"  Kernel gpuinfo: {sysfs['gpuinfo']}")
        if sysfs["cur_freq_mhz"] is not None:
            print(
                f"  Clock / Util:   {sysfs['cur_freq_mhz']} MHz "
                f"(min={sysfs['min_freq_mhz']} max={sysfs['max_freq_mhz']} util={sysfs['utilization_pct']}%)"
            )
        print(f"  Worker binary:  {'present' if data['worker_present'] else 'missing'}")
        print(f"  Bionic runtime: {'ready' if data['bionic_ready'] else 'not staged (auto-stages on run)'}")
    return 0 if data["ready"] else 1


def cmd_info(args: argparse.Namespace) -> int:
    data = _run_worker(args, ["info"])
    data["sysfs"] = read_mali_sysfs()
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        gmem_mb = data["global_mem_bytes"] / (1024 * 1024)
        lmem_kb = data["local_mem_bytes"] / 1024
        print(f"GPU Device:     {data['device_name']} ({data['device_vendor']})")
        print(f"OpenCL Version: {data['device_version']}")
        print(f"OpenCL C:       {data['opencl_c_version']}")
        print(f"Compute Units:  {data['compute_units']} @ {data['max_clock_mhz']} MHz max")
        print(f"Memory:         {gmem_mb:.0f} MiB global, {lmem_kb:.0f} KiB local, max WG={data['max_work_group_size']}")
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    data = _run_worker(args, ["bench", str(args.elements), str(args.iters)])
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"Mali-G78 Compute Benchmark ({data['device_name']}, {data['compute_units']} CUs @ {data['max_clock_mhz']} MHz):")
        print(
            f"  SAXPY ({data['saxpy_elements']:,} f32 x {data['saxpy_iters']} runs): "
            f"{data['saxpy_per_iter_ms']:.3f} ms/run | {data['saxpy_bandwidth_gbps']:.2f} GB/s | "
            f"verify_errors={data['saxpy_verify_errors']}"
        )
        print(f"  FP32 FMA Peak Compute: {data['fp32_gflops']:.2f} GFLOPS ({data['fp32_fma_ms']:.2f} ms)")
    return 0 if data.get("saxpy_verify_errors", 1) == 0 else 1


def cmd_run(args: argparse.Namespace) -> int:
    cl_path = pathlib.Path(args.kernel_file).resolve()
    if not cl_path.is_file():
        raise FileNotFoundError(f"OpenCL kernel file not found: {cl_path}")
    in_arg = str(pathlib.Path(args.input).resolve()) if args.input else "-"
    out_arg = str(pathlib.Path(args.output).resolve()) if args.output else "-"
    data = _run_worker(args, ["run", str(cl_path), args.kernel, str(args.size), in_arg, out_arg])
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(
            f"OpenCL kernel '{data['kernel']}' (N={data['global_size']}): "
            f"{data['elapsed_ms']:.3f} ms, out[0]={data['sample0']:.6f}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pixel 6 / 6 Pro Mali-G78 MP20 OpenCL 3.0 Compute CLI")
    p.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help="Bionic runtime staging dir")
    p.add_argument("--lib-dir", default=str(DEFAULT_LIB_DIR), help="Worker install dir")
    p.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = p.add_subparsers(dest="command", required=True)
    p_setup = sub.add_parser("setup", help="Extract ephemeral bionic runtime from super")
    p_setup.add_argument("--force", action="store_true", help="Force re-extraction")
    p_setup.set_defaults(func=cmd_setup)

    sub.add_parser("teardown", help="Remove ephemeral bionic runtime").set_defaults(func=cmd_teardown)
    sub.add_parser("status", help="Show Mali GPU kernel and runtime status").set_defaults(func=cmd_status)
    sub.add_parser("info", help="Query OpenCL 3.0 device capabilities").set_defaults(func=cmd_info)

    p_bench = sub.add_parser("bench", help="Run SAXPY bandwidth and FP32 FMA GFLOPS benchmarks")
    p_bench.add_argument("--elements", type=int, default=1048576, help="SAXPY float count (default: 1048576)")
    p_bench.add_argument("--iters", type=int, default=20, help="SAXPY iterations (default: 20)")
    p_bench.set_defaults(func=cmd_bench)

    p_run = sub.add_parser("run", help="Compile and execute a custom OpenCL C kernel")
    p_run.add_argument("kernel_file", help="Path to .cl OpenCL C source file")
    p_run.add_argument("--kernel", required=True, help="Kernel function name (__kernel void <name>(in, out))")
    p_run.add_argument("--size", type=int, default=1024, help="1D global work size (float32 elements)")
    p_run.add_argument("--input", default=None, help="Optional raw float32 input file (default: 0..N-1)")
    p_run.add_argument("--output", default=None, help="Optional raw float32 output file")
    p_run.set_defaults(func=cmd_run)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"headless-gpu: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
