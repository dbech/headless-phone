#!/usr/bin/env python3
"""Unit tests for Tensor G5 Chips&Media WAVE6 VPU worker (`tools/vpu/`) and CLI integration.

Covers:
  - `tools/vpu/` source invariants (LF endings, zero compiled ELFs, freestanding Bionic
    entry point, stdout/proto_fd isolation, WAVE6 ABI assertions, bash syntax).
  - Backend priority (`v4l2-m2m` > `wave6-vpu` > `tensor-g5-custom` > `none`) across
    `mfc-encode`, `mfc-decode`, and `hw-jpeg` so GS101 MFC and Qualcomm Venus (`pdx223`)
    stay 100% regression-free.
  - WAVE6 encode/decode command builders, Frigate raw-NV12 streaming invocation,
    built-in NV12 test-pattern generator fallback, AV1 IVF header, container demux
    dispatch, and `-o -` stdout NV12 + stderr JSON decoding.
  - `hw-jpeg` accurate Tensor G5 (`lga`) reporting (WAVE6 video-only, no dedicated JPU).
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOLS_VPU_DIR = REPO_ROOT / "tools" / "vpu"
ENC_SCRIPT = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "mfc-encode"
DEC_SCRIPT = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "mfc-decode"
JPG_SCRIPT = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "hw-jpeg"


def _load_script(path: pathlib.Path, mod_name: str):
    loader = importlib.machinery.SourceFileLoader(mod_name, str(path))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


enc_mod = _load_script(ENC_SCRIPT, "mfc_encode_vpu_under_test")
dec_mod = _load_script(DEC_SCRIPT, "mfc_decode_vpu_under_test")
jpg_mod = _load_script(JPG_SCRIPT, "hw_jpeg_vpu_under_test")


def _make_rango_tree(root: pathlib.Path, *, with_worker: bool = True, with_v4l2: bool = False) -> dict[str, pathlib.Path]:
    """Create a mock sysfs/dev/vendor/vpu_lib tree matching Pixel 10 Pro Fold (`rango` / `lga`)."""
    sysfs = root / "sys"
    dev_dir = root / "dev"
    dev_dir.mkdir(parents=True, exist_ok=True)

    # Real Tensor G5 (lga): /dev/vpu + /sys/class/vpu_codec/vpu, NO bigo and NO jpu
    (sysfs / "class" / "vpu_codec" / "vpu").mkdir(parents=True, exist_ok=True)
    (dev_dir / "vpu").write_text("", encoding="utf-8")

    proc_mods = root / "modules"
    proc_mods.write_text("vpu 204800 0 - Live 0x0\n", encoding="utf-8")

    vendor = root / "vendor"
    (vendor / "lib64").mkdir(parents=True, exist_ok=True)
    (vendor / "bin" / "hw").mkdir(parents=True, exist_ok=True)
    (vendor / "lib64" / "libgc2_vdi_vpu.so").write_bytes(b"\x7fELF")
    (vendor / "bin" / "hw" / "google.hardware.media.c2@3.0-service").write_bytes(b"\x7fELF")

    vpu_lib = root / "vpu_lib"
    vpu_lib.mkdir(parents=True, exist_ok=True)
    if with_worker:
        (vpu_lib / "headless-vpu-worker").write_bytes(b"\x7fELF")

    if with_v4l2:
        for vid, vname, drv in (
            ("video32", "qcom-venus-decoder", "qcom-venus"),
            ("video33", "qcom-venus-encoder", "qcom-venus"),
            ("video12", "1c700000.smfc", "exynos-jpeg"),
        ):
            (dev_dir / vid).write_text("", encoding="utf-8")
            vdir = sysfs / "class" / "video4linux" / vid
            (vdir / "device").mkdir(parents=True, exist_ok=True)
            (vdir / "name").write_text(f"{vname}\n", encoding="utf-8")
            ddir = sysfs / "drivers" / drv
            ddir.mkdir(parents=True, exist_ok=True)
            (vdir / "device" / "driver").symlink_to(ddir)

    return {
        "sysfs_root": sysfs,
        "dev_dir": dev_dir,
        "proc_modules": proc_mods,
        "vendor_root": vendor,
        "vpu_lib_dir": vpu_lib,
    }


class _FakeBionicHelper:
    """Minimal mock of `headless_bionic` for unit-testing WAVE6 worker subprocess dispatch."""

    def __init__(self, runtime_dir: pathlib.Path) -> None:
        self.runtime_dir = runtime_dir
        self.linker = runtime_dir / "runtime" / "bionic" / "linker64"
        self.bionic_dir = runtime_dir / "runtime" / "bionic"
        self.syslib_dir = runtime_dir / "runtime" / "syslib64"
        self.used = False

    def verify_trusted_path(self, path: pathlib.Path, **kwargs: object) -> pathlib.Path:
        return path

    @contextlib.contextmanager
    def use_runtime(self, runtime_dir: pathlib.Path, *, auto_setup: bool = True):
        self.used = True
        yield {
            "runtime_dir": self.runtime_dir,
            "bionic_dir": self.bionic_dir,
            "syslib_dir": self.syslib_dir,
            "linker": self.linker,
        }

    def build_ld_library_path(self, runtime_dir: pathlib.Path, *, paths: dict[str, pathlib.Path] | None = None) -> str:
        p = paths or {"bionic_dir": self.bionic_dir, "syslib_dir": self.syslib_dir}
        return f"{p['bionic_dir']}:{p['syslib_dir']}:/vendor/lib64"


class TestToolsVpuSources(unittest.TestCase):
    def test_vpu_sources_exist_lf_only_and_no_elf_blobs(self) -> None:
        expected = {"build.sh", "vpu_abi.h", "worker.c"}
        actual = {p.name for p in TOOLS_VPU_DIR.iterdir() if p.is_file()}
        self.assertEqual(actual, expected)

        private_ip_re = re.compile(r"\b192\.168\.\d+\.\d+\b")
        for path in (*sorted(TOOLS_VPU_DIR.iterdir()), ENC_SCRIPT, DEC_SCRIPT, JPG_SCRIPT):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\x7fELF"), f"compiled ELF committed in repo: {path}")
            self.assertNotIn(b"\r", raw, f"CRLF detected in {path}")
            text = raw.decode("utf-8")
            self.assertIsNone(private_ip_re.search(text), f"private LAN IP found in {path}")

    def test_vpu_worker_invariants_and_build_script_syntax(self) -> None:
        abi_src = (TOOLS_VPU_DIR / "vpu_abi.h").read_text(encoding="utf-8")
        worker_src = (TOOLS_VPU_DIR / "worker.c").read_text(encoding="utf-8")
        build_src = (TOOLS_VPU_DIR / "build.sh").read_text(encoding="utf-8")

        # Pure freestanding Bionic PIE + ABI layout assertions
        self.assertIn("_Static_assert", abi_src)
        for token in ("VPU_STD_AVC", "VPU_STD_HEVC", "VPU_STD_VP9", "VPU_STD_AV1"):
            self.assertIn(token, abi_src)
        self.assertIn("dup(1)", worker_src)
        self.assertIn("dup2(2, 1)", worker_src)
        self.assertIn("b __libc_init", worker_src)
        self.assertIn("libgc2_vdi_vpu.so", worker_src)
        self.assertIn("/system/bin/linker64", build_src)
        self.assertIn("headless-vpu-worker", build_src)

        bash_bin = shutil.which("bash")
        if bash_bin:
            res = subprocess.run([bash_bin, "-n", str(TOOLS_VPU_DIR / "build.sh")], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"bash -n tools/vpu/build.sh failed: {res.stderr}")


class TestWave6BackendDiscoveryPriority(unittest.TestCase):
    def test_rango_wave6_discovery_and_v4l2_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Real Tensor G5 (rango) with worker installed -> wave6-vpu ready
            rango_ready = _make_rango_tree(root / "rango_ready", with_worker=True, with_v4l2=False)
            for mod in (enc_mod, dec_mod):
                info = mod.discover_video_backends(**rango_ready, probe_ioctl=False)
                self.assertEqual(info["backend"], "wave6-vpu")
                self.assertTrue(info["wave6_vpu"]["ready"])
                self.assertEqual(info["wave6_vpu"]["device"], str(rango_ready["dev_dir"] / "vpu"))
                self.assertEqual(info["wave6_vpu"]["encoders"], ["h264", "hevc", "av1"])
                self.assertEqual(info["wave6_vpu"]["decoders"], ["h264", "hevc", "vp9", "av1"])
                self.assertFalse(info["tensor_g5"]["bigocean"]["present"])
                self.assertFalse(info["tensor_g5"]["jpu"]["present"])

            self.assertEqual(
                enc_mod.select_encoder_backend(None, **rango_ready, probe_ioctl=False),
                ("wave6-vpu", str(rango_ready["dev_dir"] / "vpu")),
            )
            self.assertEqual(
                dec_mod.select_decoder_backend(None, **rango_ready, probe_ioctl=False),
                ("wave6-vpu", str(rango_ready["dev_dir"] / "vpu")),
            )

            # 2. V4L2 M2M (Exynos MFC / Qualcomm Venus) ALWAYS takes priority over WAVE6 if present
            both = _make_rango_tree(root / "both", with_worker=True, with_v4l2=True)
            self.assertEqual(
                enc_mod.select_encoder_backend(None, **both, probe_ioctl=False),
                ("v4l2-m2m", str(both["dev_dir"] / "video33")),
            )
            self.assertEqual(
                dec_mod.select_decoder_backend(None, **both, probe_ioctl=False),
                ("v4l2-m2m", str(both["dev_dir"] / "video32")),
            )
            self.assertEqual(
                jpg_mod.resolve_jpeg_device(None, **both, probe_ioctl=False),
                str(both["dev_dir"] / "video12"),
            )

            # 3. Missing worker -> tensor-g5-custom diagnostic mentioning headless-vpu-worker
            rango_no_worker = _make_rango_tree(root / "rango_no_worker", with_worker=False, with_v4l2=False)
            info_missing = enc_mod.discover_video_backends(**rango_no_worker, probe_ioctl=False)
            self.assertEqual(info_missing["backend"], "tensor-g5-custom")
            self.assertFalse(info_missing["wave6_vpu"]["ready"])
            with self.assertRaises(RuntimeError) as exc_enc:
                enc_mod.select_encoder_backend(None, **rango_no_worker, probe_ioctl=False)
            self.assertIn("headless-vpu-worker", str(exc_enc.exception))

            # 4. Explicit --device selection
            self.assertEqual(enc_mod.select_encoder_backend("/dev/vpu"), ("wave6-vpu", "/dev/vpu"))
            self.assertEqual(enc_mod.select_encoder_backend("wave6"), ("wave6-vpu", "/dev/vpu"))
            self.assertEqual(enc_mod.select_encoder_backend("/dev/video7"), ("v4l2-m2m", "/dev/video7"))
            self.assertEqual(dec_mod.select_decoder_backend("/dev/vpu"), ("wave6-vpu", "/dev/vpu"))
            self.assertEqual(dec_mod.select_decoder_backend("/dev/video6"), ("v4l2-m2m", "/dev/video6"))

    def test_hw_jpeg_reports_no_jpu_on_rango_lga(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rango = _make_rango_tree(pathlib.Path(td), with_worker=True, with_v4l2=False)
            info = jpg_mod.discover_video_backends(**rango, probe_ioctl=False)
            self.assertEqual(info["backend"], "wave6-vpu")
            self.assertFalse(info["jpeg_hardware_available"])
            self.assertTrue(info["wave6_vpu"]["ready"])
            self.assertFalse(info["tensor_g5"]["jpu"]["present"])
            self.assertFalse(info["tensor_g5"]["bigocean"]["present"])
            self.assertIsNotNone(info["note"])
            self.assertIn("no dedicated hardware JPEG (JPU)", info["note"])

            # Human info output omits non-existent bigo/jpu blocks and states JPEG unavailable
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                jpg_mod._print_backends_human(info)
            human = buf.getvalue()
            self.assertIn("Hardware JPEG: unavailable", human)
            self.assertIn("WAVE6 VPU", human)
            self.assertNotIn("Tensor G5 JPU:", human)
            self.assertNotIn("bigo", human.lower())

            # resolve_jpeg_device raises a clear no-JPU diagnostic instead of falling back to /dev/video12
            with self.assertRaises(RuntimeError) as ctx:
                jpg_mod.resolve_jpeg_device(None, **rango, probe_ioctl=False)
            msg = str(ctx.exception)
            self.assertIn("no dedicated hardware JPEG (JPU)", msg)
            self.assertIn("mfc-encode", msg)


class TestWave6EncodeAndDecodeDispatch(unittest.TestCase):
    def test_wave6_encode_cmd_av1_ivf_and_builtin_nv12_pattern(self) -> None:
        cmd = enc_mod.build_wave6_encode_cmd(
            linker_path=pathlib.Path("/run/headless-bionic/runtime/bionic/linker64"),
            worker_path=pathlib.Path("/usr/local/lib/headless-vpu/headless-vpu-worker"),
            codec="h264",
            width=1280,
            height=720,
            fps=15.0,
            bitrate=2_000_000,
            gop=30,
            input_path="-",
            output_path="-",
            h264_profile="high",
            verbose=True,
        )
        self.assertEqual(cmd[:3], ["/run/headless-bionic/runtime/bionic/linker64", "/usr/local/lib/headless-vpu/headless-vpu-worker", "encode"])
        self.assertIn("--h264-profile", cmd)
        self.assertIn("high", cmd)
        self.assertIn("-v", cmd)

        # AV1 does not pass --h264-profile; VP8/VP9 rejected on WAVE6 encode
        cmd_av1 = enc_mod.build_wave6_encode_cmd(
            linker_path=pathlib.Path("/linker64"),
            worker_path=pathlib.Path("/worker"),
            codec="av1",
            width=1280,
            height=720,
            fps=30.0,
            bitrate=4_000_000,
            gop=60,
            input_path="-",
            output_path="out.ivf",
            h264_profile="high",
        )
        self.assertNotIn("--h264-profile", cmd_av1)
        for bad_codec in ("vp8", "vp9"):
            with self.assertRaises(ValueError):
                enc_mod.build_wave6_encode_cmd(
                    linker_path=pathlib.Path("/linker64"),
                    worker_path=pathlib.Path("/worker"),
                    codec=bad_codec,
                    width=640,
                    height=480,
                    fps=30.0,
                    bitrate=1_000_000,
                    gop=30,
                    input_path="-",
                    output_path="-",
                )

        # AV1 IVF file header
        ivf_hdr = enc_mod.build_ivf_file_header(1280, 720, "av1", 30.0)
        self.assertEqual(len(ivf_hdr), 32)
        self.assertEqual(ivf_hdr[:4], b"DKIF")
        self.assertEqual(ivf_hdr[8:12], b"AV01")

        # Built-in NV12 scrolling SMPTE color-bar test pattern generator
        count, gen = enc_mod.generate_nv12_test_pattern_frames(64, 32, 10.0, 0.3)
        frames = list(gen)
        self.assertEqual(count, 3)
        self.assertEqual(len(frames), 3)
        expected_sz = 64 * 32 * 3 // 2
        for fr in frames:
            self.assertEqual(len(fr), expected_sz)
        self.assertNotEqual(frames[0], frames[1])

    def test_frigate_raw_nv12_stream_dispatches_directly_to_wave6_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bio = _FakeBionicHelper(root / "bionic")
            captured: dict[str, object] = {}

            def fake_run(cmd: list[str], *, env: dict[str, str], check: bool = False):
                captured["cmd"] = list(cmd)
                captured["env"] = dict(env)
                return mock.Mock(returncode=0)

            with (
                mock.patch.object(enc_mod, "select_encoder_backend", return_value=("wave6-vpu", "/dev/vpu")),
                mock.patch.object(enc_mod, "_load_bionic_helper", return_value=bio),
                mock.patch.object(enc_mod.subprocess, "run", side_effect=fake_run),
            ):
                rc = enc_mod.main(
                    [
                        "--raw-nv12",
                        "-i",
                        "-",
                        "--codec",
                        "h264",
                        "--width",
                        "1280",
                        "--height",
                        "720",
                        "--fps",
                        "15",
                        "--bitrate",
                        "2M",
                        "--gop",
                        "30",
                        "-o",
                        "-",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(bio.used)
            cmd = captured["cmd"]
            assert isinstance(cmd, list)
            self.assertEqual(cmd[0], str(bio.linker))
            self.assertEqual(cmd[2], "encode")
            self.assertIn("--codec", cmd)
            self.assertEqual(cmd[cmd.index("--codec") + 1], "h264")
            self.assertEqual(cmd[cmd.index("-i") + 1], "-")
            self.assertEqual(cmd[cmd.index("-o") + 1], "-")
            env = captured["env"]
            assert isinstance(env, dict)
            self.assertIn("/vendor/lib64", env["LD_LIBRARY_PATH"])

    def test_wave6_test_pattern_without_ffmpeg_pipes_nv12_into_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bio = _FakeBionicHelper(root / "bionic")
            out_path = root / "out.ivf"
            fed = bytearray()

            class _CaptureStdin(io.BytesIO):
                def write(self, b: bytes) -> int:  # type: ignore[override]
                    fed.extend(b)
                    return len(b)

            class _FakeWorkerProc:
                def __init__(self) -> None:
                    self.stdin = _CaptureStdin()
                    self.returncode: int | None = None

                def poll(self) -> int | None:
                    return self.returncode

                def wait(self, timeout: float | None = None) -> int:
                    self.returncode = 0
                    return 0

            with (
                mock.patch.object(enc_mod, "select_encoder_backend", return_value=("wave6-vpu", "/dev/vpu")),
                mock.patch.object(enc_mod, "_load_bionic_helper", return_value=bio),
                mock.patch.object(enc_mod.shutil, "which", return_value=None),
                mock.patch.object(enc_mod.subprocess, "Popen", return_value=_FakeWorkerProc()) as mock_popen,
            ):
                rc = enc_mod.main(
                    [
                        "--test-pattern",
                        "--codec",
                        "av1",
                        "--width",
                        "64",
                        "--height",
                        "32",
                        "--fps",
                        "10",
                        "--duration",
                        "0.4",
                        "-o",
                        str(out_path),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(fed), 4 * (64 * 32 * 3 // 2))
            cmd = mock_popen.call_args[0][0]
            self.assertEqual(cmd[cmd.index("--codec") + 1], "av1")
            self.assertEqual(cmd[cmd.index("-i") + 1], "-")
            self.assertEqual(cmd[cmd.index("-o") + 1], str(out_path))

    def test_wave6_decode_null_file_and_stdout_modes_and_vp8_rejection(self) -> None:
        # Command builder checks
        cmd_null = dec_mod.build_wave6_decode_cmd(
            linker_path=pathlib.Path("/linker64"),
            worker_path=pathlib.Path("/worker"),
            codec="vp9",
            input_path="in.ivf",
            null_output=True,
            max_frames=10,
            emit_json=True,
        )
        self.assertIn("--null", cmd_null)
        self.assertIn("--json", cmd_null)
        self.assertEqual(cmd_null[cmd_null.index("--max-frames") + 1], "10")

        with self.assertRaises(ValueError):
            dec_mod.build_wave6_decode_cmd(
                linker_path=pathlib.Path("/linker64"),
                worker_path=pathlib.Path("/worker"),
                codec="vp8",
                input_path="in.ivf",
            )

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bio = _FakeBionicHelper(root / "bionic")
            in_h264 = root / "clip.h264"
            in_h264.write_bytes(b"\x00\x00\x00\x01\x67\x64\x00\x28")

            fake_stats = {
                "device": "/dev/vpu",
                "driver": "wave6-vpu",
                "card": "Chips&Media WAVE677 VPU",
                "capture_format": "NV12",
                "codec": "h264",
                "coded_width": 1920,
                "coded_height": 1088,
                "width": 1920,
                "height": 1080,
                "stride": 1920,
                "input_access_units": 30,
                "decoded_frames": 30,
                "output_bytes": 93312000,
                "elapsed_s": 0.5,
                "avg_fps": 60.0,
            }

            # 1. --null --json mode reads JSON from worker stdout
            stdout_buf = io.StringIO()
            with (
                mock.patch.object(dec_mod, "select_decoder_backend", return_value=("wave6-vpu", "/dev/vpu")),
                mock.patch.object(dec_mod, "_load_bionic_helper", return_value=bio),
                mock.patch.object(
                    dec_mod.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0, stdout=json.dumps(fake_stats) + "\n", stderr=""),
                ),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = dec_mod.main([str(in_h264), "--null", "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(stdout_buf.getvalue())
            self.assertEqual(parsed["driver"], "wave6-vpu")
            self.assertEqual(parsed["decoded_frames"], 30)

            # 2. -o - --json mode streams NV12 on inherited stdout and parses JSON from stderr
            stderr_buf = io.StringIO()
            with (
                mock.patch.object(dec_mod, "select_decoder_backend", return_value=("wave6-vpu", "/dev/vpu")),
                mock.patch.object(dec_mod, "_load_bionic_helper", return_value=bio),
                mock.patch.object(
                    dec_mod.subprocess,
                    "run",
                    return_value=mock.Mock(
                        returncode=0,
                        stdout=None,
                        stderr="linker warning\n" + json.dumps(fake_stats) + "\n",
                    ),
                ) as mock_run,
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc_pipe = dec_mod.main([str(in_h264), "-o", "-", "--json"])
            self.assertEqual(rc_pipe, 0)
            self.assertNotIn("capture_output", mock_run.call_args.kwargs)
            self.assertEqual(mock_run.call_args.kwargs["stderr"], dec_mod.subprocess.PIPE)
            self.assertEqual(json.loads(stderr_buf.getvalue())["codec"], "h264")


if __name__ == "__main__":
    unittest.main()
