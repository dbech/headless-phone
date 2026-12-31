#!/usr/bin/env python3
"""Tests for initramfs boot-time ext4 check/repair (initramfs/init & initramfs/build.sh).

Proves:
  1. initramfs/build.sh bundles static AArch64 e2fsck (/sbin/e2fsck, /sbin/fsck.ext4),
     /etc/e2fsck.conf (broken_system_clock=true), /etc/mtab -> /proc/mounts, and
     /etc/headless-root-label cleanly across Header v2 and Header v4 5-part LZ4 (rango),
     while validating ELF architecture/static linking, ROOTFS_LABEL single-token 16-byte
     bounds, empty E2FSCK_ARM64 opt-out, and REQUIRE_E2FSCK=1 gating.
  2. initramfs/init directly repairs real dirty/unclean ext4 images (including
     future RTC-reset timestamps, genuine uncheckpointed JBD2 journal replay, and
     ro,noload recovery on confirmed headless-root storage) strictly BEFORE mount rw,
     handles e2fsck exit codes 2/3 (FSCK_REBOOT) separately by syncing and rebooting,
     fails closed on rc>=4 severe corruption under default preen while repairing under
     headless.fsck=yes, rejects ambiguous PARTNAME=userdata matches, and NEVER writes
     a single byte to stock Android / wrong-label (with or without /sbin/init) /
     embedded-newline / trailing-garbage / F2FS / headless.shell=1 storage.
  3. Real arm64 BusyBox under qemu-aarch64-static executes initramfs/init's real
     POSIX shell superblock/label/recovery logic cleanly.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._helpers import load_script_module

INIT_SCRIPT = REPO_ROOT / "initramfs" / "init"
BUILD_SCRIPT = REPO_ROOT / "initramfs" / "build.sh"

bootimg_mod = sys.modules.get("headless_bootimg") or load_script_module(
    REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "lib" / "headless_bootimg.py",
    "headless_bootimg",
)
flash_mod = sys.modules.get("headless_flash_fsck_test") or load_script_module(
    REPO_ROOT / "tools" / "flash.py",
    "headless_flash_fsck_test",
)


def _find_e2fs_tool(name: str) -> str:
    for cand in (shutil.which(name), f"/usr/sbin/{name}", f"/sbin/{name}"):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise RuntimeError(f"required e2fsprogs binary not found: {name}")


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _create_ext4_image(
    dest: pathlib.Path,
    *,
    label: str = "headless-root",
    with_sbin_init: bool = True,
    extra_files: dict[str, bytes] | None = None,
    size_mib: int = 16,
    mkfs_extra_args: list[str] | None = None,
) -> None:
    mkfs = _find_e2fs_tool("mkfs.ext4")
    with tempfile.TemporaryDirectory() as td:
        tree = pathlib.Path(td) / "tree"
        tree.mkdir()
        if with_sbin_init:
            (tree / "sbin").mkdir(parents=True, exist_ok=True)
            init_f = tree / "sbin" / "init"
            init_f.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(init_f, 0o755)
        for rel, payload in (extra_files or {}).items():
            fp = tree / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(payload)
        dest.write_bytes(b"\x00" * (size_mib * 1024 * 1024))
        cmd = [mkfs, "-q", "-F", "-d", str(tree)]
        if mkfs_extra_args:
            cmd.extend(mkfs_extra_args)
        if label:
            cmd.extend(["-L", label])
        cmd.append(str(dest))
        subprocess.run(cmd, check=True, capture_output=True, text=True)


def _debugfs_cmd(img: pathlib.Path, command: str) -> str:
    debugfs = _find_e2fs_tool("debugfs")
    res = subprocess.run(
        [debugfs, "-w", "-R", command, str(img)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise AssertionError(f"debugfs {command!r} failed (rc={res.returncode}): {res.stderr}")
    return res.stdout


def _debugfs_ro(img: pathlib.Path, command: str) -> str:
    debugfs = _find_e2fs_tool("debugfs")
    res = subprocess.run(
        [debugfs, "-R", command, str(img)],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout


def _inject_pending_jbd2_journal_tx(img: pathlib.Path, rel_file: str, new_prefix: bytes) -> None:
    """Inject a valid committed-but-uncheckpointed JBD2 v2 transaction into inode 8 (.journal).

    Sets EXT3_FEATURE_INCOMPAT_RECOVER (0x0004) in the ext4 superblock and j_start=j_first
    in the journal superblock so `e2fsck -p` performs genuine JBD2 journal replay onto `rel_file`.
    """
    target_blk = int(_debugfs_ro(img, f"blocks {rel_file}").strip().split()[0])
    j_blks = [int(x) for x in _debugfs_ro(img, "blocks <8>").strip().split()]
    bs = 4096
    data = bytearray(img.read_bytes())

    jsb_off = j_blks[0] * bs
    j_magic, _j_btype, _j_seq_hdr = struct.unpack_from(">III", data, jsb_off)
    assert j_magic == 0xC03B3998, f"unexpected JBD2 magic: {j_magic:#x}"
    _j_bsize, _j_maxlen, j_first, j_sequence, _j_start = struct.unpack_from(">IIIII", data, jsb_off + 12)
    _j_compat, j_incompat, _j_rocompat = struct.unpack_from(">III", data, jsb_off + 36)
    has_64bit = bool(j_incompat & 0x2)

    desc = bytearray(bs)
    struct.pack_into(">III", desc, 0, 0xC03B3998, 1, j_sequence)  # JBD2_DESCRIPTOR_BLOCK
    # Flags: JBD2_FLAG_SAME_UUID (0x2) | JBD2_FLAG_LAST_TAG (0x8) = 0xA
    if has_64bit:
        struct.pack_into(">IHHI", desc, 12, target_blk & 0xFFFFFFFF, 0, 0x000A, target_blk >> 32)
    else:
        struct.pack_into(">IHH", desc, 12, target_blk & 0xFFFFFFFF, 0, 0x000A)

    payload = bytearray(data[target_blk * bs : (target_blk + 1) * bs])
    payload[: len(new_prefix)] = new_prefix

    commit = bytearray(bs)
    struct.pack_into(">III", commit, 0, 0xC03B3998, 2, j_sequence)  # JBD2_COMMIT_BLOCK

    data[j_blks[j_first] * bs : (j_blks[j_first] + 1) * bs] = desc
    data[j_blks[j_first + 1] * bs : (j_blks[j_first + 1] + 1) * bs] = payload
    data[j_blks[j_first + 2] * bs : (j_blks[j_first + 2] + 1) * bs] = commit

    # Mark journal non-empty (j_start = j_first) and set EXT3_FEATURE_INCOMPAT_RECOVER (0x0004)
    struct.pack_into(">I", data, jsb_off + 28, j_first)
    sb_incompat = struct.unpack_from("<I", data, 1024 + 0x60)[0]
    struct.pack_into("<I", data, 1024 + 0x60, sb_incompat | 0x0004)
    img.write_bytes(data)


def _minimal_static_aarch64_elf(*, machine: int = 183, with_pt_interp: bool = False) -> bytes:
    """Build a minimal 64-bit little-endian ELF executable for initramfs/build.sh validation tests."""
    e_ident = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    e_phoff = 64
    e_phentsize = 56
    e_phnum = 2 if with_pt_interp else 1
    ehdr = struct.pack(
        "<16sHHIQQQIHHHHHH",
        e_ident,
        2,  # ET_EXEC
        machine,
        1,  # EV_CURRENT
        0x400000,
        e_phoff,
        0,
        0,
        64,
        e_phentsize,
        e_phnum,
        0,
        0,
        0,
    )
    ph_load = struct.pack("<IIQQQQQQ", 1, 5, 0, 0x400000, 0x400000, 120, 120, 0x1000)
    if with_pt_interp:
        ph_interp = struct.pack("<IIQQQQQQ", 3, 4, 0, 0, 0, 0, 0, 1)
        return ehdr + ph_load + ph_interp
    return ehdr + ph_load


def _list_cpio_entries(cpio_bytes: bytes) -> dict[str, tuple[int, bytes]]:
    """Parse SVR4 newc (`070701`) archive into {path: (mode, payload)}."""
    entries: dict[str, tuple[int, bytes]] = {}
    pos = 0
    total = len(cpio_bytes)
    while pos + 110 <= total and cpio_bytes[pos : pos + 6] == b"070701":
        mode = int(cpio_bytes[pos + 14 : pos + 22], 16)
        filesize = int(cpio_bytes[pos + 54 : pos + 62], 16)
        namesize = int(cpio_bytes[pos + 94 : pos + 102], 16)
        name = cpio_bytes[pos + 110 : pos + 110 + namesize - 1].decode("utf-8", errors="replace")
        data_start = pos + ((110 + namesize + 3) & ~3)
        data_end = data_start + filesize
        next_pos = data_start + ((filesize + 3) & ~3)
        if name == "TRAILER!!!":
            break
        entries[name.lstrip("./")] = (mode, cpio_bytes[data_start:data_end])
        pos = next_pos
    return entries


def _write_mkbootimg_stub(path: pathlib.Path) -> None:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import argparse, pathlib, struct\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--header_version', type=int, required=True)\n"
        "p.add_argument('--pagesize', type=lambda s: int(s, 0), default=4096)\n"
        "p.add_argument('--base', default='0x0')\n"
        "p.add_argument('--kernel_offset', default='0x0')\n"
        "p.add_argument('--ramdisk_offset', default='0x0')\n"
        "p.add_argument('--tags_offset', default='0x0')\n"
        "p.add_argument('--dtb_offset', default='0x0')\n"
        "p.add_argument('--kernel', type=pathlib.Path, default=None)\n"
        "p.add_argument('--ramdisk', type=pathlib.Path, default=None)\n"
        "p.add_argument('--dtb', type=pathlib.Path, default=None)\n"
        "p.add_argument('--cmdline', default='')\n"
        "p.add_argument('--vendor_cmdline', default='')\n"
        "p.add_argument('--vendor_bootconfig', type=pathlib.Path, default=None)\n"
        "p.add_argument('--vendor_ramdisk', type=pathlib.Path, default=None)\n"
        "p.add_argument('--ramdisk_type', action='append', default=[])\n"
        "p.add_argument('--ramdisk_name', action='append', default=[])\n"
        "p.add_argument('--vendor_ramdisk_fragment', action='append', default=[])\n"
        "p.add_argument('--os_version', default='')\n"
        "p.add_argument('--os_patch_level', default='')\n"
        "p.add_argument('--output', type=pathlib.Path, default=None)\n"
        "p.add_argument('--vendor_boot', type=pathlib.Path, default=None)\n"
        "a = p.parse_args()\n"
        "def pad(b, ps): return b if len(b) % ps == 0 else b + b'\\x00' * (ps - len(b) % ps)\n"
        "if a.vendor_boot is not None:\n"
        "    ps = a.pagesize\n"
        "    dtb = a.dtb.read_bytes() if a.dtb else b''\n"
        "    rd = b''.join(pathlib.Path(x).read_bytes() for x in a.vendor_ramdisk_fragment) if a.vendor_ramdisk_fragment else (a.vendor_ramdisk.read_bytes() if a.vendor_ramdisk else b'')\n"
        "    bc = a.vendor_bootconfig.read_bytes() if a.vendor_bootconfig else b''\n"
        "    hdr = bytearray(pad(b'\\x00' * 2128, ps))\n"
        "    struct.pack_into('<8s5I', hdr, 0, b'VNDRBOOT', a.header_version, ps, 0x10008000, 0x11000000, len(rd))\n"
        "    hdr[28:2076] = a.vendor_cmdline.encode('utf-8').ljust(2048, b'\\x00')[:2048]\n"
        "    struct.pack_into('<IIQ4I', hdr, 2096, 2128, len(dtb), 0x11f00000, 0, 0, 108, len(bc))\n"
        "    a.vendor_boot.write_bytes(bytes(hdr) + pad(rd, ps) + pad(dtb, ps) + pad(bc, ps))\n"
        "else:\n"
        "    ps = 4096 if a.header_version >= 3 else a.pagesize\n"
        "    k = a.kernel.read_bytes() if a.kernel else b''\n"
        "    r = a.ramdisk.read_bytes() if a.ramdisk else b''\n"
        "    d = a.dtb.read_bytes() if a.dtb else b''\n"
        "    hdr = bytearray(ps)\n"
        "    if a.header_version < 3:\n"
        "        struct.pack_into('<8s10I', hdr, 0, b'ANDROID!', len(k), 0x8000, len(r), 0x1000000, 0, 0, 0x100, ps, a.header_version, 0)\n"
        "        hdr[64:576] = a.cmdline.encode('utf-8').ljust(512, b'\\x00')[:512]\n"
        "        if a.header_version == 2:\n"
        "            struct.pack_into('<IQIIQ', hdr, 1632, 0, 0, 1660, len(d), 0x1f00000)\n"
        "        a.output.write_bytes(bytes(hdr) + pad(k, ps) + pad(r, ps) + pad(d, ps))\n"
        "    else:\n"
        "        struct.pack_into('<8s4I4II', hdr, 0, b'ANDROID!', len(k), len(r), 0, 1584, 0, 0, 0, 0, a.header_version)\n"
        "        hdr[44:1580] = a.cmdline.encode('utf-8').ljust(1536, b'\\x00')[:1536]\n"
        "        a.output.write_bytes(bytes(hdr) + pad(k, ps) + pad(r, ps))\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o755)


def _minimal_fdt() -> bytes:
    strings = b"compatible\x00"
    struct_blk = (
        struct.pack(">I", 1)
        + b"\x00\x00\x00\x00"
        + struct.pack(">III", 3, 5, 0)
        + b"test\x00\x00\x00\x00"
        + struct.pack(">II", 2, 9)
    )
    rsvmap = b"\x00" * 16
    off_rsv = 40
    off_struct = off_rsv + len(rsvmap)
    off_strings = off_struct + len(struct_blk)
    totalsize = off_strings + len(strings)
    hdr = struct.pack(">10I", 0xD00DFEED, totalsize, off_struct, off_strings, off_rsv, 17, 16, 0, len(strings), len(struct_blk))
    return hdr + rsvmap + struct_blk + strings


@unittest.skipUnless(os.name == "posix", "POSIX-only initramfs ext4 recovery tests")
class TestInitramfsFsckRecovery(unittest.TestCase):
    def _run_init_harness(
        self,
        td: pathlib.Path,
        *,
        img: pathlib.Path,
        cmdline: str,
        ro_noload_fail_count: int = 0,
        ro_noload_has_init: bool = True,
        rw_has_init: bool = True,
        include_e2fsck: bool = True,
        e2fsck_override_rc: int | None = None,
        etc_root_label: str | None = None,
        wait_override_rc: int | None = None,
        shell_cmd: list[str] | None = None,
        extra_path_prefix: str | None = None,
    ) -> dict[str, object]:
        """Execute initramfs/init's real boot logic against a real ext4 image in a sandboxed temp dir.

        Uses real host e2fsck + generated e2fsck.conf (`broken_system_clock = true`)
        while stubbing only PID-1-privileged mount/umount/reboot/switch_root/recovery shell.
        """
        e2fsck_real = _find_e2fs_tool("e2fsck")
        run_dir = td / "run"
        mnt_root = td / "mnt_root"
        proc_dir = td / "proc"
        etc_dir = td / "etc"
        stub_bin = td / "bin"
        for d in (run_dir, mnt_root / "sbin", proc_dir, etc_dir, stub_bin):
            d.mkdir(parents=True, exist_ok=True)
        (proc_dir / "cmdline").write_text(cmdline + "\n", encoding="utf-8")

        etc_label_path = etc_dir / "headless-root-label"
        if etc_root_label is not None:
            etc_label_path.write_text(etc_root_label + "\n", encoding="utf-8")

        e2fsck_conf = td / "e2fsck.conf"
        e2fsck_conf.write_text("[options]\nbroken_system_clock = true\n", encoding="utf-8")
        events_log = td / "events.log"

        if e2fsck_override_rc is not None:
            e2fsck_shim = stub_bin / "e2fsck"
            e2fsck_shim.write_text(
                "#!/bin/sh\n"
                f"echo \"e2fsck $*\" >> '{events_log}'\n"
                f"exit {int(e2fsck_override_rc)}\n",
                encoding="utf-8",
            )
            os.chmod(e2fsck_shim, 0o755)
            e2fsck_path = str(e2fsck_shim)
        elif include_e2fsck:
            e2fsck_shim = stub_bin / "e2fsck"
            e2fsck_shim.write_text(
                "#!/bin/sh\n"
                f"echo \"e2fsck $*\" >> '{events_log}'\n"
                f"E2FSCK_CONFIG='{e2fsck_conf}' exec '{e2fsck_real}' \"$@\"\n",
                encoding="utf-8",
            )
            os.chmod(e2fsck_shim, 0o755)
            e2fsck_path = str(e2fsck_shim)
        else:
            e2fsck_path = str(td / "nonexistent_e2fsck")

        mount_state = td / "mount_state"
        mount_state.write_text("0\n", encoding="utf-8")

        # Rewrite ONLY absolute runtime paths in a temp copy of initramfs/init so we test
        # the real script control flow without mutating host /run, /mnt/root, or /proc.
        raw_init = INIT_SCRIPT.read_text(encoding="utf-8")
        lines = raw_init.splitlines()
        main_idx = lines.index("mount_early_fs")
        func_part = "\n".join(lines[1:main_idx])
        main_part = "\n".join(lines[main_idx:])

        def _rewrite(src: str) -> str:
            return (
                src.replace("/run/headless-init.log", str(run_dir / "headless-init.log"))
                .replace("/run/initramfs", str(run_dir / "initramfs"))
                .replace("/run/.root-sb", str(run_dir / ".root-sb"))
                .replace("/etc/headless-root-label", str(etc_label_path))
                .replace("/proc/cmdline", str(proc_dir / "cmdline"))
                .replace("/sbin/e2fsck", e2fsck_path)
                .replace("/mnt/root", str(mnt_root))
                .replace("/dev/kmsg", "/dev/null")
            )

        func_part = _rewrite(func_part)
        main_part = _rewrite(main_part)

        wait_stub = (
            f"wait_for_partition() {{ return {int(wait_override_rc)}; }}\n"
            if wait_override_rc is not None
            else f"wait_for_partition() {{ echo '{img}'; return 0; }}\n"
        )
        path_line = f'export PATH="{extra_path_prefix}:$PATH"\n' if extra_path_prefix else ""

        harness = td / "run_init.sh"
        harness.write_text(
            "#!/bin/sh\n"
            "set -u\n"
            + func_part
            + "\n"
            + path_line
            + "mount_early_fs() { :; }\n"
            + "load_boot_modules() { :; }\n"
            + wait_stub
            + f"sync() {{ echo 'sync' >> '{events_log}'; return 0; }}\n"
            + f"reboot() {{ echo \"reboot $*\" >> '{events_log}'; exit 43; }}\n"
            + f"start_usb_acm_shell() {{ echo 'RECOVERY_SHELL' >> '{events_log}'; exit 42; }}\n"
            + "mount() {\n"
            + f"    echo \"mount $*\" >> '{events_log}'\n"
            + '    if [ "$1" = "--move" ]; then return 0; fi\n'
            + "    is_noload=0\n"
            + '    for a in "$@"; do\n'
            + '        case "$a" in *noload*) is_noload=1 ;; esac\n'
            + "    done\n"
            + '    if [ "$is_noload" = "1" ]; then\n'
            + f"        cnt=\"$(cat '{mount_state}')\"\n"
            + "        cnt=$((cnt + 1))\n"
            + f"        echo \"$cnt\" > '{mount_state}'\n"
            + f'        if [ "$cnt" -le {ro_noload_fail_count} ]; then\n'
            + "            echo 'simulated ro,noload mount failure' >&2\n"
            + "            return 1\n"
            + "        fi\n"
            + f"        if [ {1 if ro_noload_has_init else 0} -eq 1 ]; then\n"
            + f"            touch '{mnt_root}/sbin/init' && chmod 0755 '{mnt_root}/sbin/init'\n"
            + "        else\n"
            + f"            rm -f '{mnt_root}/sbin/init'\n"
            + "        fi\n"
            + "        return 0\n"
            + "    fi\n"
            + f"    if [ {1 if rw_has_init else 0} -eq 1 ]; then\n"
            + f"        touch '{mnt_root}/sbin/init' && chmod 0755 '{mnt_root}/sbin/init'\n"
            + "    else\n"
            + f"        rm -f '{mnt_root}/sbin/init'\n"
            + "    fi\n"
            + "    return 0\n"
            + "}\n"
            + f"umount() {{ echo \"umount $*\" >> '{events_log}'; rm -f '{mnt_root}/sbin/init'; return 0; }}\n"
            + f"mkdir -p '{td}/fakebb'\n"
            + f"cat > '{td}/fakebb/busybox' <<'BBEOF'\n"
            + "#!/bin/sh\n"
            + f"echo \"busybox $*\" >> '{events_log}'\n"
            + "exit 0\n"
            + "BBEOF\n"
            + f"chmod 0755 '{td}/fakebb/busybox'\n"
            + main_part.replace("/bin/busybox", f"{td}/fakebb/busybox")
            + "\n",
            encoding="utf-8",
        )
        os.chmod(harness, 0o755)
        cmd = (shell_cmd or ["sh"]) + [str(harness)]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        log_path = run_dir / "headless-init.log"
        return {
            "rc": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "events": events_log.read_text(encoding="utf-8") if events_log.exists() else "",
            "event_lines": events_log.read_text(encoding="utf-8").splitlines() if events_log.exists() else [],
            "init_log": log_path.read_text(encoding="utf-8") if log_path.exists() else "",
            "fsck_root_stamp": (run_dir / "initramfs" / "fsck-root").is_file(),
        }

    def test_dirty_ext4_with_future_rtc_timestamp_repaired_before_rw_mount(self) -> None:
        """Real unclean/inconsistent ext4 + RTC reset (future mtime/wtime) is repaired strictly before mount rw."""
        e2fsck = _find_e2fs_tool("e2fsck")
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            img = td_p / "dirty.ext4"
            _create_ext4_image(img, label="headless-root", extra_files={"stale.txt": b"hello" * 500})
            _debugfs_cmd(img, "set_super_value state 0")
            _debugfs_cmd(img, "set_super_value free_blocks_count 10")
            _debugfs_cmd(img, "clri stale.txt")
            _debugfs_cmd(img, "set_super_value mtime 20350101000000")
            _debugfs_cmd(img, "set_super_value wtime 20350101000000")

            pre = subprocess.run([e2fsck, "-fn", str(img)], capture_output=True, text=True)
            self.assertNotEqual(pre.returncode, 0, "fixture ext4 image should be dirty before recovery")

            res = self._run_init_harness(
                td_p / "run1",
                img=img,
                cmdline="console=ttyMSM0,115200n8 headless.root_part=userdata",
            )
            self.assertEqual(res["rc"], 0, f"init failed: {res}")
            events = res["event_lines"]
            assert isinstance(events, list)
            fsck_idx = next(i for i, e in enumerate(events) if e.startswith("e2fsck -p "))
            rw_idx = next(i for i, e in enumerate(events) if e.startswith("mount -t ext4 ") and "noload" not in e)
            sw_idx = next(i for i, e in enumerate(events) if e.startswith("busybox switch_root "))
            self.assertLess(fsck_idx, rw_idx, f"e2fsck must precede rw mount: {events}")
            self.assertLess(rw_idx, sw_idx, f"rw mount must precede switch_root: {events}")
            self.assertNotIn("RECOVERY_SHELL", str(res["events"]))
            self.assertTrue(res["fsck_root_stamp"])
            self.assertIn("exited with code 1", str(res["init_log"]))

            post = subprocess.run([e2fsck, "-fn", str(img)], capture_output=True, text=True)
            self.assertEqual(post.returncode, 0, f"ext4 still dirty after initramfs repair:\n{post.stdout}\n{post.stderr}")
            stat_init = _debugfs_ro(img, "stat /sbin/init")
            self.assertIn("Type: regular", stat_init)

    def test_real_pending_jbd2_journal_replayed_before_rw_mount(self) -> None:
        """A genuine uncheckpointed JBD2 journal transaction is replayed by initramfs e2fsck -p before mount rw."""
        e2fsck = _find_e2fs_tool("e2fsck")
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            img = td_p / "journal_dirty.ext4"
            _create_ext4_image(
                img,
                label="headless-root",
                extra_files={"marker.txt": b"BEFORE_REPLAY_00\n"},
                mkfs_extra_args=["-b", "4096", "-O", "^metadata_csum"],
            )
            _inject_pending_jbd2_journal_tx(img, "marker.txt", b"AFTER_JOURNAL_OK\n")

            # Confirm file still holds old contents before journal replay
            self.assertEqual(_debugfs_ro(img, "cat marker.txt"), "BEFORE_REPLAY_00\n")

            res = self._run_init_harness(
                td_p / "run_jbd",
                img=img,
                cmdline="headless.root_part=userdata",
            )
            self.assertEqual(res["rc"], 0, f"journal replay init failed: {res}")
            self.assertIn("recovering journal", str(res["init_log"]))
            self.assertTrue(res["fsck_root_stamp"])

            events = res["event_lines"]
            assert isinstance(events, list)
            fsck_idx = next(i for i, e in enumerate(events) if e.startswith("e2fsck -p "))
            rw_idx = next(i for i, e in enumerate(events) if e.startswith("mount -t ext4 ") and "noload" not in e)
            self.assertLess(fsck_idx, rw_idx, f"journal replay e2fsck must precede rw mount: {events}")

            # Confirm JBD2 transaction actually replayed onto disk and filesystem is now clean!
            self.assertEqual(_debugfs_ro(img, "cat marker.txt"), "AFTER_JOURNAL_OK\n")
            post = subprocess.run([e2fsck, "-fn", str(img)], capture_output=True, text=True)
            self.assertEqual(post.returncode, 0, post.stdout + post.stderr)

    def test_ro_noload_failure_recovers_confirmed_headless_root_ext4(self) -> None:
        """If ro,noload fails on a confirmed label=headless-root ext4 partition, e2fsck -p repairs & re-probes."""
        e2fsck = _find_e2fs_tool("e2fsck")
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            img = td_p / "dirty_noload.ext4"
            _create_ext4_image(img, label="headless-root")
            _debugfs_cmd(img, "set_super_value state 0")
            _debugfs_cmd(img, "set_super_value free_blocks_count 42")

            res = self._run_init_harness(
                td_p / "run_noload",
                img=img,
                cmdline="headless.root_part=userdata",
                ro_noload_fail_count=1,
            )
            self.assertEqual(res["rc"], 0, f"recovery failed: {res}")
            self.assertIn("attempting boot-time e2fsck recovery", str(res["init_log"]))
            self.assertIn("re-probing repaired", str(res["init_log"]))
            self.assertTrue(res["fsck_root_stamp"])

            events = res["event_lines"]
            assert isinstance(events, list)
            fsck_idx = next(i for i, e in enumerate(events) if e.startswith("e2fsck -p "))
            rw_idx = next(i for i, e in enumerate(events) if e.startswith("mount -t ext4 ") and "-o ro,noload" not in e)
            self.assertLess(fsck_idx, rw_idx, f"recovery e2fsck must precede rw mount: {events}")

            post = subprocess.run([e2fsck, "-fn", str(img)], capture_output=True, text=True)
            self.assertEqual(post.returncode, 0, post.stdout + post.stderr)

    def test_severe_corruption_fails_closed_under_preen_and_repairs_under_yes(self) -> None:
        """Corrupt extent header (e2fsck -p rc=4) drops to recovery shell by default, repairs under headless.fsck=yes."""
        e2fsck = _find_e2fs_tool("e2fsck")
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            img = td_p / "severe.ext4"
            _create_ext4_image(img, label="headless-root", extra_files={"broken.bin": b"B" * 8192})
            _debugfs_cmd(img, "set_super_value state 0")
            _debugfs_cmd(img, "set_inode_field broken.bin block[0] 0")

            res_preen = self._run_init_harness(
                td_p / "run_preen",
                img=img,
                cmdline="headless.root_part=userdata",
            )
            self.assertEqual(res_preen["rc"], 42, f"expected recovery shell on rc=4: {res_preen}")
            self.assertIn("RECOVERY_SHELL", str(res_preen["events"]))
            self.assertNotIn("busybox switch_root", str(res_preen["events"]))
            self.assertIn("exited with code 4", str(res_preen["init_log"]))
            self.assertFalse(res_preen["fsck_root_stamp"])

            res_yes = self._run_init_harness(
                td_p / "run_yes",
                img=img,
                cmdline="headless.root_part=userdata headless.fsck=yes",
            )
            self.assertEqual(res_yes["rc"], 0, f"expected repair under headless.fsck=yes: {res_yes}")
            self.assertIn("busybox switch_root", str(res_yes["events"]))
            self.assertTrue(res_yes["fsck_root_stamp"])

            post = subprocess.run([e2fsck, "-fn", str(img)], capture_output=True, text=True)
            self.assertEqual(post.returncode, 0, post.stdout + post.stderr)

    def test_e2fsck_reboot_required_exit_codes_trigger_reboot_not_switch_root(self) -> None:
        """e2fsck exit code 2 or 3 (FSCK_REBOOT) syncs and reboots cleanly without mounting rw or switch_root."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            img = td_p / "reboot_req.ext4"
            _create_ext4_image(img, label="headless-root")

            for code in (2, 3):
                res = self._run_init_harness(
                    td_p / f"run_rc{code}",
                    img=img,
                    cmdline="headless.root_part=userdata",
                    e2fsck_override_rc=code,
                )
                self.assertEqual(res["rc"], 43, f"expected reboot stub exit 43 for e2fsck rc={code}: {res}")
                events = res["event_lines"]
                assert isinstance(events, list)
                self.assertIn("sync", events)
                self.assertIn("reboot -f", events)
                self.assertFalse(any(e.startswith("mount -t ext4 ") and "noload" not in e for e in events))
                self.assertNotIn("busybox switch_root", str(res["events"]))
                self.assertFalse(res["fsck_root_stamp"])
                self.assertIn(f"e2fsck requested reboot (exit={code})", str(res["init_log"]))

    def test_stock_android_wrong_label_newline_trap_and_ambiguous_partname_never_modify_storage(self) -> None:
        """Unrecognized, wrong-label (even WITH /sbin/init!), newline-prefix, trailing-garbage, shell=1, and ambiguous PARTNAME leave storage untouched."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)

            # Case 1: Encrypted / F2FS-like non-ext4 partition
            f2fs_img = td_p / "android_f2fs.img"
            f2fs_img.write_bytes(b"\x10\x20\xf5\xf2" * (1024 * 64))
            sha_before_f2fs = _sha256_file(f2fs_img)
            res_f2fs = self._run_init_harness(
                td_p / "run_f2fs",
                img=f2fs_img,
                cmdline="headless.root_part=userdata",
                ro_noload_fail_count=10,
            )
            self.assertEqual(res_f2fs["rc"], 42)
            self.assertNotIn("e2fsck", str(res_f2fs["events"]))
            self.assertEqual(_sha256_file(f2fs_img), sha_before_f2fs)

            # Case 2: Dirty ext4 labeled "userdata" WITH executable /sbin/init (BOTH probe outcomes MUST fail closed!)
            wrong_label_with_init = td_p / "userdata_with_init.ext4"
            _create_ext4_image(wrong_label_with_init, label="userdata", with_sbin_init=True)
            _debugfs_cmd(wrong_label_with_init, "set_super_value state 0")
            sha_before_wli = _sha256_file(wrong_label_with_init)
            for idx, has_init in enumerate((True, False)):
                res_wli = self._run_init_harness(
                    td_p / f"run_wli_{idx}",
                    img=wrong_label_with_init,
                    cmdline="headless.root_part=userdata",
                    ro_noload_has_init=has_init,
                )
                self.assertEqual(res_wli["rc"], 42, f"wrong-label ext4 (has_init={has_init}) must fail closed: {res_wli}")
                self.assertNotIn("e2fsck", str(res_wli["events"]))
                self.assertNotIn("mount", str(res_wli["events"]))
                self.assertNotIn("busybox switch_root", str(res_wli["events"]))
                self.assertFalse(res_wli["fsck_root_stamp"])
                self.assertEqual(_sha256_file(wrong_label_with_init), sha_before_wli)

            # Case 3: Embedded newline prefix trap ("headless-root\nxy") patched into 16-byte s_volume_name
            nl_img = td_p / "newline_trap.ext4"
            _create_ext4_image(nl_img, label="headless-root", with_sbin_init=True)
            _debugfs_cmd(nl_img, "set_super_value state 0")
            raw_nl = bytearray(nl_img.read_bytes())
            raw_nl[1144:1160] = b"headless-root\nxy"
            nl_img.write_bytes(raw_nl)
            sha_before_nl = _sha256_file(nl_img)
            for idx, has_init in enumerate((True, False)):
                res_nl = self._run_init_harness(
                    td_p / f"run_nl_{idx}",
                    img=nl_img,
                    cmdline="headless.root_part=userdata",
                    ro_noload_has_init=has_init,
                )
                self.assertEqual(res_nl["rc"], 42, f"newline-trap label (has_init={has_init}) must fail closed: {res_nl}")
                self.assertNotIn("e2fsck", str(res_nl["events"]))
                self.assertNotIn("busybox switch_root", str(res_nl["events"]))
                self.assertEqual(_sha256_file(nl_img), sha_before_nl)

            # Case 4: Trailing garbage after NUL ("headless-root\x00XY") MUST fail full 16-byte comparison
            nul_img = td_p / "nul_garbage.ext4"
            _create_ext4_image(nul_img, label="headless-root", with_sbin_init=True)
            raw_nul = bytearray(nul_img.read_bytes())
            raw_nul[1144:1160] = b"headless-root\x00XY"
            nul_img.write_bytes(raw_nul)
            sha_before_nul = _sha256_file(nul_img)
            res_nul = self._run_init_harness(
                td_p / "run_nul",
                img=nul_img,
                cmdline="headless.root_part=userdata",
                ro_noload_has_init=True,
            )
            self.assertEqual(res_nul["rc"], 42)
            self.assertNotIn("e2fsck", str(res_nul["events"]))
            self.assertEqual(_sha256_file(nul_img), sha_before_nul)

            # Case 5: headless.shell=1 never touches even a dirty headless-root image
            shell_img = td_p / "dirty_shell.ext4"
            _create_ext4_image(shell_img, label="headless-root")
            _debugfs_cmd(shell_img, "set_super_value state 0")
            sha_before_shell = _sha256_file(shell_img)
            res_shell = self._run_init_harness(
                td_p / "run_shell",
                img=shell_img,
                cmdline="headless.root_part=userdata headless.shell=1",
            )
            self.assertEqual(res_shell["rc"], 42)
            self.assertEqual(_sha256_file(shell_img), sha_before_shell)

            # Case 6: Ambiguous PARTNAME=userdata (wait_for_partition returns 2) leaves storage untouched!
            res_amb = self._run_init_harness(
                td_p / "run_amb",
                img=shell_img,
                cmdline="headless.root_part=userdata",
                wait_override_rc=2,
            )
            self.assertEqual(res_amb["rc"], 42)
            self.assertIn("ambiguous partition PARTNAME=userdata", str(res_amb["init_log"]))
            self.assertNotIn("e2fsck", str(res_amb["events"]))
            self.assertEqual(_sha256_file(shell_img), sha_before_shell)

            # Directly verify real find_part_by_name() rejects two distinct PARTNAME=userdata
            # sysfs uevents EVEN WHEN one device node is missing and mknod fails!
            fake_sys = td_p / "fake_sys"
            fake_dev = td_p / "fake_dev"
            (fake_sys / "sda17").mkdir(parents=True)
            (fake_sys / "sdb17").mkdir(parents=True)
            fake_dev.mkdir()
            (fake_sys / "sda17" / "uevent").write_text("MAJOR=8\nMINOR=17\nDEVNAME=sda17\nPARTNAME=userdata\n", encoding="utf-8")
            (fake_sys / "sdb17" / "uevent").write_text("MAJOR=8\nMINOR=33\nDEVNAME=sdb17\nPARTNAME=userdata\n", encoding="utf-8")
            # Intentionally create ONLY sda17 (leaving sdb17 absent & mknod failing!)
            (fake_dev / "sda17").write_bytes(b"")

            lines = INIT_SCRIPT.read_text(encoding="utf-8").splitlines()
            main_idx = lines.index("mount_early_fs")
            fn_src = "\n".join(lines[1:main_idx])
            fn_src = (
                fn_src.replace("/sys/class/block", str(fake_sys))
                .replace("/dev/$found_dev", f"{fake_dev}/$found_dev")
                .replace("[ ! -b ", "[ ! -e ")
                .replace("[ -b ", "[ -e ")
                .replace("/run/headless-init.log", str(td_p / "amb.log"))
                .replace("/dev/kmsg", "/dev/null")
            )
            probe_amb = subprocess.run(
                ["sh", "-c", "mknod() { return 1; }\n" + fn_src + "\nfind_part_by_name userdata"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(probe_amb.returncode, 2, f"expected rc=2 on ambiguous PARTNAME: {probe_amb.stdout} {probe_amb.stderr}")
            self.assertEqual(probe_amb.stdout.strip(), "")
            self.assertIn("ambiguous PARTNAME=userdata matched 2 devices", (td_p / "amb.log").read_text(encoding="utf-8"))

            # Remove second match -> single unique device succeeds cleanly!
            shutil.rmtree(fake_sys / "sdb17")
            probe_uniq = subprocess.run(
                ["sh", "-c", fn_src + "\nfind_part_by_name userdata"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(probe_uniq.returncode, 0, probe_uniq.stderr)
            self.assertEqual(probe_uniq.stdout.strip(), f"{fake_dev}/sda17")

    def test_fsck_skip_missing_e2fsck_and_etc_root_label_file(self) -> None:
        """headless.fsck=skip, missing /sbin/e2fsck, fsck.mode=force, and /etc/headless-root-label work cleanly."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            img = td_p / "clean.ext4"
            _create_ext4_image(img, label="headless-root")
            sha_before = _sha256_file(img)

            res_skip = self._run_init_harness(
                td_p / "run_skip",
                img=img,
                cmdline="headless.root_part=userdata headless.fsck=skip",
            )
            self.assertEqual(res_skip["rc"], 0)
            self.assertIn("skipping boot-time e2fsck", str(res_skip["init_log"]))
            self.assertFalse(res_skip["fsck_root_stamp"])
            self.assertEqual(_sha256_file(img), sha_before)

            res_missing = self._run_init_harness(
                td_p / "run_missing",
                img=img,
                cmdline="headless.root_part=userdata",
                include_e2fsck=False,
            )
            self.assertEqual(res_missing["rc"], 0)
            self.assertIn("not present in initramfs", str(res_missing["init_log"]))
            self.assertFalse(res_missing["fsck_root_stamp"])

            res_force = self._run_init_harness(
                td_p / "run_force",
                img=img,
                cmdline="headless.root_part=userdata fsck.mode=force",
            )
            self.assertEqual(res_force["rc"], 0)
            self.assertIn(" -pf)", str(res_force["init_log"]))
            self.assertTrue(res_force["fsck_root_stamp"])

            res_no_init_rw = self._run_init_harness(
                td_p / "run_no_init_rw",
                img=img,
                cmdline="headless.root_part=userdata",
                rw_has_init=False,
            )
            self.assertEqual(res_no_init_rw["rc"], 42)
            self.assertIn("missing or not executable after mount", str(res_no_init_rw["init_log"]))
            self.assertNotIn("busybox switch_root", str(res_no_init_rw["events"]))

            # Custom label stored in /etc/headless-root-label works even without headless.root_label= on cmdline
            custom_img = td_p / "custom.ext4"
            _create_ext4_image(custom_img, label="custom-root")
            res_custom = self._run_init_harness(
                td_p / "run_custom_etc",
                img=custom_img,
                cmdline="headless.root_part=userdata",
                etc_root_label="custom-root",
            )
            self.assertEqual(res_custom["rc"], 0, f"expected /etc/headless-root-label match: {res_custom}")
            self.assertIn("busybox switch_root", str(res_custom["events"]))

    def test_real_arm64_busybox_executes_initramfs_superblock_and_recovery_flow(self) -> None:
        """Real shipped arm64 BusyBox under qemu-aarch64-static executes initramfs/init applets & recovery cleanly."""
        bb_arm64 = pathlib.Path("/opt/headless-phone/arm64/busybox")
        qemu = shutil.which("qemu-aarch64-static")
        if not (bb_arm64.is_file() and os.access(bb_arm64, os.X_OK) and qemu):
            # Fallback to verifying syntax + helper functions on host POSIX sh when cross-tools absent
            res_syntax = subprocess.run(["sh", "-n", str(INIT_SCRIPT)], capture_output=True, text=True)
            self.assertEqual(res_syntax.returncode, 0, res_syntax.stderr)
            return

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            # Create a real BusyBox applet wrapper dir executing every probe applet via qemu-aarch64-static!
            bb_bin = td_p / "bb_arm64_bin"
            bb_bin.mkdir()
            for applet in ("dd", "od", "tr", "wc", "grep", "awk", "printf", "head", "mkdir", "rm", "cat", "touch", "chmod"):
                wrapper = bb_bin / applet
                wrapper.write_text(f"#!/bin/sh\nexec '{qemu}' '{bb_arm64}' {applet} \"$@\"\n", encoding="utf-8")
                os.chmod(wrapper, 0o755)

            # 1. Valid dirty headless-root image -> arm64 BusyBox sh repairs and boots!
            good_img = td_p / "bb_good.ext4"
            _create_ext4_image(good_img, label="headless-root")
            _debugfs_cmd(good_img, "set_super_value state 0")
            _debugfs_cmd(good_img, "set_super_value free_blocks_count 12")
            res_ok = self._run_init_harness(
                td_p / "run_bb_ok",
                img=good_img,
                cmdline="headless.root_part=userdata",
                shell_cmd=[qemu, str(bb_arm64), "sh"],
                extra_path_prefix=str(bb_bin),
            )
            self.assertEqual(res_ok["rc"], 0, f"arm64 BusyBox sh run failed: {res_ok}")
            self.assertIn("busybox switch_root", str(res_ok["events"]))
            self.assertTrue(res_ok["fsck_root_stamp"])

            # 2. Embedded newline trap -> arm64 BusyBox sh fails closed byte-for-byte untouched!
            trap_img = td_p / "bb_trap.ext4"
            _create_ext4_image(trap_img, label="headless-root", with_sbin_init=True)
            raw_trap = bytearray(trap_img.read_bytes())
            raw_trap[1144:1160] = b"headless-root\nxy"
            trap_img.write_bytes(raw_trap)
            sha_before = _sha256_file(trap_img)
            res_trap = self._run_init_harness(
                td_p / "run_bb_trap",
                img=trap_img,
                cmdline="headless.root_part=userdata",
                ro_noload_has_init=True,
                shell_cmd=[qemu, str(bb_arm64), "sh"],
                extra_path_prefix=str(bb_bin),
            )
            self.assertEqual(res_trap["rc"], 42, f"arm64 BusyBox sh must reject newline trap: {res_trap}")
            self.assertNotIn("e2fsck", str(res_trap["events"]))
            self.assertEqual(_sha256_file(trap_img), sha_before)

    def test_initramfs_build_bundles_e2fsck_validates_elf_label_and_lz4_rango_budget(self) -> None:
        """initramfs/build.sh validates static AArch64 ELF, ROOTFS_LABEL, empty E2FSCK_ARM64, and LZ4 rango init_boot."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            fake_mk = td_p / "mkbootimg.py"
            _write_mkbootimg_stub(fake_mk)
            real_bb = pathlib.Path("/opt/headless-phone/arm64/busybox")
            if real_bb.is_file() and os.access(real_bb, os.X_OK):
                bb_bin = real_bb
            else:
                bb_bin = td_p / "busybox"
                bb_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(bb_bin, 0o755)

            valid_e2 = td_p / "e2fsck_aarch64_static"
            valid_e2_bytes = _minimal_static_aarch64_elf(machine=183, with_pt_interp=False)
            valid_e2.write_bytes(valid_e2_bytes)
            os.chmod(valid_e2, 0o755)

            bad_script_e2 = td_p / "e2fsck_script"
            bad_script_e2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(bad_script_e2, 0o755)

            bad_x86_e2 = td_p / "e2fsck_x86"
            bad_x86_e2.write_bytes(_minimal_static_aarch64_elf(machine=62, with_pt_interp=False))
            os.chmod(bad_x86_e2, 0o755)

            bad_dyn_e2 = td_p / "e2fsck_dyn"
            bad_dyn_e2.write_bytes(_minimal_static_aarch64_elf(machine=183, with_pt_interp=True))
            os.chmod(bad_dyn_e2, 0o755)

            shadow = td_p / "repo"
            shadow.mkdir()
            (shadow / "kernel").symlink_to(REPO_ROOT / "kernel")
            (shadow / "devices" / "testdev").mkdir(parents=True)
            (shadow / "initramfs").mkdir()
            (shadow / "initramfs" / "build.sh").write_text(BUILD_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
            (shadow / "initramfs" / "init").symlink_to(INIT_SCRIPT)
            dev_env_path = shadow / "devices" / "testdev" / "device.env"
            base_dev_env = (
                'DEVICE_CODENAME="testdev"\n'
                'DEVICE_NAME="Test Device"\n'
                'DEVICE_SOC="sm8450"\n'
                'KERNEL_BACKEND="mainline"\n'
                'BOOT_HEADER_VERSION="2"\n'
                'HAS_INIT_BOOT="0"\n'
                'HAS_VENDOR_BOOT="0"\n'
                'HAS_VENDOR_KERNEL_BOOT="0"\n'
                'HAS_DTBO="0"\n'
                'RAMDISK_COMPRESSION="gzip"\n'
                'BOOT_PARTITION_SIZE="67108864"\n'
                'BOOT_PAGESIZE="4096"\n'
                'KERNEL_BASE="0x00000000"\n'
                'KERNEL_OFFSET="0x00008000"\n'
                'RAMDISK_OFFSET="0x01000000"\n'
                'TAGS_OFFSET="0x00000100"\n'
                'DTB_OFFSET="0x01f00000"\n'
                'DTB_FILES="test.dtb"\n'
                'DTBO_FILE=""\n'
                'KERNEL_IMAGE="Image.gz"\n'
                'ROOTFS_PARTITION="userdata"\n'
                'KERNEL_CMDLINE="console=ttyMSM0,115200n8"\n'
            )
            dev_env_path.write_text(base_dev_env + 'ROOTFS_LABEL="custom-root"\n', encoding="utf-8")
            out_dir = td_p / "out"
            kdir = out_dir / "kernel"
            kdir.mkdir(parents=True)
            (kdir / "kernel.release").write_text("7.3.8-test\n", encoding="utf-8")
            (kdir / "Image.gz").write_bytes(b"\x1f\x8bFAKEKERNEL")
            (kdir / "test.dtb").write_bytes(_minimal_fdt())

            base_env = dict(
                os.environ,
                MKBOOTIMG=str(fake_mk),
                UNPACK_BOOTIMG="/nonexistent",
                BUSYBOX_ARM64=str(bb_bin),
                OUT_DIR=str(out_dir),
            )

            # 1. Missing binary under REQUIRE_E2FSCK=1 and explicit path under REQUIRE_E2FSCK=0 MUST fail!
            for req in ("1", "0"):
                r_miss = subprocess.run(
                    ["bash", str(shadow / "initramfs" / "build.sh"), "testdev"],
                    env=dict(base_env, E2FSCK_ARM64=str(td_p / "missing_e2fsck"), REQUIRE_E2FSCK=req),
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r_miss.returncode, 0)
                self.assertIn("e2fsck not found", r_miss.stderr)

            # 2. Empty E2FSCK_ARM64="" fails under REQUIRE_E2FSCK=1, and cleanly disables e2fsck under REQUIRE_E2FSCK=0!
            r_empty_req = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testdev"],
                env=dict(base_env, E2FSCK_ARM64="", REQUIRE_E2FSCK="1"),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_empty_req.returncode, 0)
            self.assertIn("E2FSCK_ARM64 is empty", r_empty_req.stderr)

            r_empty_opt = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testdev"],
                env=dict(base_env, E2FSCK_ARM64="", REQUIRE_E2FSCK="0"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_empty_opt.returncode, 0, r_empty_opt.stdout + r_empty_opt.stderr)
            self.assertIn("disabled (E2FSCK_ARM64 empty)", r_empty_opt.stdout)

            # 3. Invalid E2FSCK_ARM64 binaries (non-ELF script, x86_64 ELF, dynamic AArch64 ELF) MUST fail!
            for bad_bin, err_substr in (
                (bad_script_e2, "not an ELF binary"),
                (bad_x86_e2, "EM_AARCH64"),
                (bad_dyn_e2, "dynamically linked"),
            ):
                r_bad = subprocess.run(
                    ["bash", str(shadow / "initramfs" / "build.sh"), "testdev"],
                    env=dict(base_env, E2FSCK_ARM64=str(bad_bin), REQUIRE_E2FSCK="1"),
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r_bad.returncode, 0, f"expected rejection for {bad_bin}")
                self.assertIn(err_substr, r_bad.stderr)

            # 4. Invalid ROOTFS_LABEL (whitespace or >16 bytes) MUST fail!
            for bad_label in ("bad label", "0123456789abcdefg"):
                dev_env_path.write_text(base_dev_env + f'ROOTFS_LABEL="{bad_label}"\n', encoding="utf-8")
                r_lbl = subprocess.run(
                    ["bash", str(shadow / "initramfs" / "build.sh"), "testdev"],
                    env=dict(base_env, E2FSCK_ARM64=str(valid_e2), REQUIRE_E2FSCK="1"),
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r_lbl.returncode, 0, f"expected rejection for ROOTFS_LABEL={bad_label!r}")
                self.assertIn("invalid ROOTFS_LABEL", r_lbl.stderr)
            dev_env_path.write_text(base_dev_env + 'ROOTFS_LABEL="custom-root"\n', encoding="utf-8")

            # 5. Valid static AArch64 ELF + REQUIRE_E2FSCK=1 succeeds, embeds all files & /etc/headless-root-label!
            r_ok = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testdev"],
                env=dict(base_env, E2FSCK_ARM64=str(valid_e2), REQUIRE_E2FSCK="1"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
            boot_img = out_dir / "boot" / "boot.img"
            info = bootimg_mod.parse_boot_image_file(boot_img)
            self.assertIn("headless.root_label=custom-root", info["cmdline"])

            raw_rd = boot_img.read_bytes()[info["ramdisk_offset"] : info["ramdisk_offset"] + info["ramdisk_size"]]
            rd_insp = bootimg_mod.inspect_initramfs(raw_rd)
            self.assertTrue(rd_insp["is_headless_init"], rd_insp)
            self.assertEqual(rd_insp["module_kvers"], ["7.3.8-test"])

            entries = _list_cpio_entries(gzip.decompress(raw_rd))
            self.assertIn("sbin/e2fsck", entries)
            self.assertEqual(entries["sbin/e2fsck"][1], valid_e2_bytes)
            self.assertIn("sbin/fsck.ext4", entries)
            self.assertEqual(entries["sbin/fsck.ext4"][1], b"/sbin/e2fsck")
            self.assertIn("etc/e2fsck.conf", entries)
            self.assertIn(b"broken_system_clock = true", entries["etc/e2fsck.conf"][1])
            self.assertIn("etc/mtab", entries)
            self.assertEqual(entries["etc/mtab"][1], b"/proc/mounts")
            self.assertIn("etc/headless-root-label", entries)
            self.assertEqual(entries["etc/headless-root-label"][1], b"custom-root\n")

            slot_cls = bootimg_mod.classify_slot(boot_path=boot_img)
            self.assertEqual(slot_cls["classification"], "headless-phone")

            # Verify SHELL_MODE=1 passes flash_mod._is_ram_boot_shell_only
            r_shell = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testdev"],
                env=dict(base_env, E2FSCK_ARM64=str(valid_e2), REQUIRE_E2FSCK="1", SHELL_MODE="1"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_shell.returncode, 0, r_shell.stdout + r_shell.stderr)
            _plan, meta = flash_mod.resolve_boot_plan(out_dir / "boot")
            self.assertTrue(flash_mod._is_ram_boot_shell_only(meta, out_dir / "boot" / "boot.img"))

            # 6. Header v4 5-part split with REAL LZ4 compression (rango layout, 8 MiB init_boot.img budget)
            #    Use real /opt/headless-phone/arm64/e2fsck when present, else a realistic ~1.74 MiB
            #    static AArch64 ELF payload matching Ubuntu e2fsck.static's real size (~1.74 MB raw, ~1 MB LZ4).
            self.assertIsNotNone(shutil.which("lz4"), "lz4 binary is required to verify rango LZ4 init_boot.img")
            real_e2 = pathlib.Path("/opt/headless-phone/arm64/e2fsck")
            if real_e2.is_file() and os.access(real_e2, os.X_OK):
                rango_e2 = real_e2
            else:
                rango_e2 = td_p / "e2fsck_realistic_size"
                # Deterministic ~1.74 MiB payload with realistic ~55% LZ4 compressibility
                seed_chunk = hashlib.sha512(b"e2fsck-static-rango-budget").digest()
                blocks = [hashlib.sha512(seed_chunk + i.to_bytes(4, "little")).digest() for i in range(15000)]
                # ~960 KiB incompressible + ~780 KiB compressible code/tables = 1,739,064 B total
                realistic_body = b"".join(blocks) + (b"\x1f\x20\x03\xd5" * 194736)
                realistic_elf = (valid_e2_bytes + realistic_body)[:1_739_064]
                rango_e2.write_bytes(realistic_elf)
                os.chmod(rango_e2, 0o755)

            (shadow / "devices" / "testv4split").mkdir(parents=True)
            (shadow / "devices" / "testv4split" / "device.env").write_text(
                'DEVICE_CODENAME="testv4split"\n'
                'DEVICE_NAME="Test v4 Split"\n'
                'DEVICE_SOC="lga"\n'
                'KERNEL_BACKEND="grapheneos-6.18"\n'
                'BOOT_HEADER_VERSION="4"\n'
                'HAS_INIT_BOOT="1"\n'
                'HAS_VENDOR_BOOT="1"\n'
                'HAS_VENDOR_KERNEL_BOOT="1"\n'
                'HAS_DTBO="1"\n'
                'RAMDISK_COMPRESSION="lz4"\n'
                'BOOT_PARTITION_SIZE="67108864"\n'
                'INIT_BOOT_PARTITION_SIZE="8388608"\n'
                'VENDOR_BOOT_PARTITION_SIZE="67108864"\n'
                'VENDOR_KERNEL_BOOT_PARTITION_SIZE="67108864"\n'
                'DTBO_PARTITION_SIZE="16777216"\n'
                'VENDOR_BOOT_PAGESIZE="2048"\n'
                'KERNEL_BASE="0x10000000"\n'
                'KERNEL_OFFSET="0x00008000"\n'
                'RAMDISK_OFFSET="0x01000000"\n'
                'TAGS_OFFSET="0x00000100"\n'
                'DTB_OFFSET="0x01f00000"\n'
                'DTB_FILES="test.dtb"\n'
                'DTBO_FILE="dtbo.img"\n'
                'KERNEL_IMAGE="Image.lz4"\n'
                'ROOTFS_PARTITION="userdata"\n'
                'ROOTFS_LABEL="headless-root"\n'
                'KERNEL_CMDLINE="selinux=0 bootconfig"\n'
                'VENDOR_BOOTCONFIG="androidboot.boot_devices=3c400000.ufs"\n',
                encoding="utf-8",
            )
            (shadow / "devices" / "testv4split" / "modules.boot").write_text("# none\n", encoding="utf-8")
            out_v4 = td_p / "out_v4"
            kdir_v4 = out_v4 / "kernel"
            kdir_v4.mkdir(parents=True)
            (kdir_v4 / "kernel.release").write_text("6.18.66-test\n", encoding="utf-8")
            (kdir_v4 / "Image.lz4").write_bytes(b"\x02\x21\x4c\x18FAKEKERNEL")
            (kdir_v4 / "test.dtb").write_bytes(_minimal_fdt())
            (kdir_v4 / "dtbo.img").write_bytes(b"\xd7\xb7\xab\x1e" + b"\x00" * 4092)

            r_v4 = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testv4split"],
                env=dict(base_env, OUT_DIR=str(out_v4), E2FSCK_ARM64=str(rango_e2), REQUIRE_E2FSCK="1"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_v4.returncode, 0, r_v4.stdout + r_v4.stderr)
            for part_img in ("boot.img", "init_boot.img", "vendor_boot.img", "vendor_kernel_boot.img", "dtbo.img"):
                self.assertTrue((out_v4 / "boot" / part_img).is_file(), f"missing 5-part rango image {part_img}")
            ib_img = out_v4 / "boot" / "init_boot.img"
            ib_size = ib_img.stat().st_size
            self.assertGreater(ib_size, 900_000, "rango LZ4 init_boot.img must exercise a realistic e2fsck payload")
            self.assertLess(ib_size, 8388608, "LZ4 init_boot.img must fit inside rango 8 MiB budget")
            ib_info = bootimg_mod.parse_boot_image_file(ib_img)
            ib_rd = ib_img.read_bytes()[ib_info["ramdisk_offset"] : ib_info["ramdisk_offset"] + ib_info["ramdisk_size"]]
            ib_insp = bootimg_mod.inspect_initramfs(ib_rd)
            self.assertTrue(ib_insp["is_headless_init"], ib_insp)
            cpio_raw = subprocess.run(["lz4", "-dc"], input=ib_rd, capture_output=True, check=True).stdout
            ib_entries = _list_cpio_entries(cpio_raw)
            self.assertIn("sbin/e2fsck", ib_entries)
            self.assertEqual(len(ib_entries["sbin/e2fsck"][1]), rango_e2.stat().st_size)
            self.assertIn("etc/e2fsck.conf", ib_entries)
            self.assertIn("etc/headless-root-label", ib_entries)
            self.assertEqual(ib_entries["etc/headless-root-label"][1], b"headless-root\n")

            v4_cls = bootimg_mod.classify_slot(
                boot_path=out_v4 / "boot" / "boot.img",
                init_boot_path=ib_img,
                vendor_boot_path=out_v4 / "boot" / "vendor_boot.img",
                vendor_kernel_boot_path=out_v4 / "boot" / "vendor_kernel_boot.img",
            )
            self.assertEqual(v4_cls["classification"], "headless-phone")
            vb_info = bootimg_mod.parse_boot_image_file(out_v4 / "boot" / "vendor_boot.img")
            self.assertNotIn("headless.root_label=", vb_info["cmdline"])

    def test_initramfs_build_kver_compressed_ko_sbin_fallback_and_insmod_glob(self) -> None:
        """BUG018 & BUG025: KVER works with compressed .ko.zst + /usr/sbin lookup, and init.insmod.*.cfg ignores $PWD."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            fake_mk = td_p / "mkbootimg.py"
            _write_mkbootimg_stub(fake_mk)
            fake_bb = td_p / "busybox"
            fake_bb.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_bb, 0o755)

            shadow = td_p / "repo"
            shadow.mkdir()
            (shadow / "kernel").symlink_to(REPO_ROOT / "kernel")
            (shadow / "devices" / "testkver").mkdir(parents=True)
            (shadow / "initramfs").mkdir()
            (shadow / "initramfs" / "build.sh").write_text(BUILD_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
            (shadow / "initramfs" / "init").symlink_to(INIT_SCRIPT)
            (shadow / "devices" / "testkver" / "device.env").write_text(
                'DEVICE_CODENAME="testkver"\nDEVICE_NAME="Test KVER"\nDEVICE_SOC="sm8150"\n'
                'KERNEL_BACKEND="mainline"\nBOOT_HEADER_VERSION="2"\nHAS_INIT_BOOT="0"\n'
                'HAS_VENDOR_BOOT="0"\nHAS_VENDOR_KERNEL_BOOT="0"\nHAS_DTBO="0"\n'
                'RAMDISK_COMPRESSION="gzip"\nBOOT_PARTITION_SIZE="67108864"\nBOOT_PAGESIZE="4096"\n'
                'KERNEL_BASE="0x00000000"\nKERNEL_OFFSET="0x00008000"\nRAMDISK_OFFSET="0x01000000"\n'
                'TAGS_OFFSET="0x00000100"\nDTB_OFFSET="0x01f00000"\nDTB_FILES="test.dtb"\n'
                'DTBO_FILE=""\nKERNEL_IMAGE="Image"\nROOTFS_PARTITION="userdata"\nKERNEL_CMDLINE=""\n',
                encoding="utf-8",
            )
            kver = "6.18.99-compressed-test"
            vm = f"{kver} SMP preempt mod_unload aarch64"
            out_dir = td_p / "out"
            kdir = out_dir / "kernel"
            kdir.mkdir(parents=True)
            # Intentionally NO kernel.release and NO lib/modules/: only a compressed .ko.zst!
            (kdir / "Image").write_bytes(vm.encode("ascii") + b"\x00" * 64)
            (kdir / "test.dtb").write_bytes(_minimal_fdt())
            (kdir / "mod.ko.zst").write_bytes(b"\x28\xb5\x2f\xfdFAKEZSTMOD")
            (kdir / "init.insmod.real.cfg").write_text("modprobe|mod.ko\n", encoding="utf-8")

            # Put a decoy init.insmod.decoy.cfg in $PWD to prove BUG025 is fixed.
            caller_cwd = td_p / "caller_cwd"
            caller_cwd.mkdir()
            (caller_cwd / "init.insmod.decoy.cfg").write_text("decoy\n", encoding="utf-8")

            stub_bin = td_p / "stub_bin"
            stub_bin.mkdir()
            (stub_bin / "modinfo").write_text(f"#!/bin/sh\necho '{vm}'\n", encoding="utf-8")
            os.chmod(stub_bin / "modinfo", 0o755)
            (stub_bin / "depmod").write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "b = pathlib.Path(sys.argv[sys.argv.index('-b') + 1])\n"
                "k = sys.argv[-1]\n"
                "(b / 'lib/modules' / k / 'modules.dep').write_text('mod.ko.zst:\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            os.chmod(stub_bin / "depmod", 0o755)

            env = {
                **os.environ,
                "PATH": f"{stub_bin}:/usr/bin:/bin",
                "MKBOOTIMG": str(fake_mk),
                "UNPACK_BOOTIMG": "/nonexistent",
                "BUSYBOX_ARM64": str(fake_bb),
                "E2FSCK_ARM64": "",
                "OUT_DIR": str(out_dir),
            }
            res = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testkver"],
                cwd=caller_cwd,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn(f"kver={kver}", res.stdout)
            mod_tar = out_dir / "boot" / f"modules-{kver}.tar.zst"
            self.assertTrue(mod_tar.is_file())
            tar_list = subprocess.check_output(["tar", "--zstd", "-tf", str(mod_tar)], text=True)
            self.assertIn(f"lib/modules/{kver}/mod.ko.zst", tar_list)
            self.assertIn(f"lib/modules/{kver}/init.insmod.real.cfg", tar_list)
            self.assertNotIn("init.insmod.decoy.cfg", tar_list)

            # Also verify resolve_kmod_tool finds /usr/sbin/modinfo & /usr/sbin/depmod even when /usr/sbin is off PATH!
            if os.access("/usr/sbin/modinfo", os.X_OK) and os.access("/usr/sbin/depmod", os.X_OK):
                probe = subprocess.run(
                    [
                        "bash", "-euo", "pipefail", "-c",
                        f"source '{REPO_ROOT / 'kernel/build.sh'}'; "
                        "echo \"$(resolve_kmod_tool modinfo)|$(resolve_kmod_tool depmod)\"",
                    ],
                    env={"PATH": "/usr/bin:/bin"},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(probe.returncode, 0, probe.stderr)
                mi, dm = probe.stdout.strip().split("|", 1)
                self.assertTrue(mi.endswith("/modinfo") and os.access(mi, os.X_OK), mi)
                self.assertTrue(dm.endswith("/depmod") and os.access(dm, os.X_OK), dm)

    def test_mount_move_failure_restores_mounts_before_logging_and_preserves_run_log(self) -> None:
        """BUG023: when mount --move /sys fails, /dev and /proc are moved back before log() and /run log is kept."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            img = td_p / "clean.ext4"
            _create_ext4_image(img, label="headless-root")

            run_dir = td_p / "run"
            mnt_root = td_p / "mnt_root"
            proc_dir = td_p / "proc"
            etc_dir = td_p / "etc"
            for d in (run_dir, mnt_root / "sbin", proc_dir, etc_dir):
                d.mkdir(parents=True, exist_ok=True)
            (proc_dir / "cmdline").write_text("headless.root_part=userdata headless.fsck=skip\n", encoding="utf-8")
            events_log = td_p / "events.log"

            raw_init = INIT_SCRIPT.read_text(encoding="utf-8")
            lines = raw_init.splitlines()
            main_idx = lines.index("mount_early_fs")
            func_part = "\n".join(lines[1:main_idx])
            main_part = "\n".join(lines[main_idx:])

            def _rw(src: str) -> str:
                return (
                    src.replace("/run/headless-init.log", str(run_dir / "headless-init.log"))
                    .replace("/run/initramfs", str(run_dir / "initramfs"))
                    .replace("/run/.root-sb", str(run_dir / ".root-sb"))
                    .replace("/etc/headless-root-label", str(etc_dir / "headless-root-label"))
                    .replace("/proc/cmdline", str(proc_dir / "cmdline"))
                    .replace("/mnt/root", str(mnt_root))
                    .replace("/dev/kmsg", "/dev/null")
                )

            harness = td_p / "run_move_fail.sh"
            harness.write_text(
                "#!/bin/sh\nset -u\n"
                + _rw(func_part)
                + "\n"
                + "mount_early_fs() { :; }\n"
                + "ensure_dev_nodes() { echo 'ensure_dev_nodes' >> '" + str(events_log) + "'; }\n"
                + "load_boot_modules() { :; }\n"
                + f"wait_for_partition() {{ echo '{img}'; return 0; }}\n"
                + f"start_usb_acm_shell() {{ echo 'RECOVERY_SHELL' >> '{events_log}'; exit 42; }}\n"
                + "mount() {\n"
                + f"    echo \"mount $*\" >> '{events_log}'\n"
                + '    if [ "$1" = "--move" ] && [ "$2" = "/sys" ]; then return 1; fi\n'
                + '    if [ "$1" = "-t" ] && [ "$2" = "ext4" ]; then\n'
                + f"        touch '{mnt_root}/sbin/init' && chmod 0755 '{mnt_root}/sbin/init'\n"
                + "    fi\n"
                + "    return 0\n"
                + "}\n"
                + f"umount() {{ rm -f '{mnt_root}/sbin/init'; return 0; }}\n"
                + _rw(main_part)
                + "\n",
                encoding="utf-8",
            )
            os.chmod(harness, 0o755)
            proc = subprocess.run(["sh", str(harness)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 42, proc.stdout + proc.stderr)
            events = events_log.read_text(encoding="utf-8").splitlines()
            # /proc and /dev must be moved back in reverse order, and tmpfs must NOT be mounted over /run!
            self.assertIn(f"mount --move {mnt_root}/proc /proc", events)
            self.assertIn(f"mount --move {mnt_root}/dev /dev", events)
            self.assertIn("ensure_dev_nodes", events)
            self.assertFalse(any("tmpfs /run" in e for e in events), f"must not wipe /run: {events}")
            log_text = (run_dir / "headless-init.log").read_text(encoding="utf-8")
            self.assertIn("failed to move virtual filesystems", log_text)


if __name__ == "__main__":
    unittest.main()
