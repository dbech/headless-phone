#!/usr/bin/env python3
"""Pure-Python AOSP Android Verified Boot (AVB v1.0) hash footer and vbmeta tool.

Implements the AVB v1.0 binary specification (avb_vbmeta_image.h,
avb_hash_descriptor.h, avb_property_descriptor.h, avb_footer.h) with zero
external dependencies so Qualcomm/Sony ABL bootloaders that require an AVB
footer on boot/vendor_boot/dtbo partitions work out of the box.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import shutil
import stat
import struct
import sys
import tempfile
from pathlib import Path

AVB_MAGIC = b"AVB0"
AVB_FOOTER_MAGIC = b"AVBf"
AVB_VERSION_MAJOR = 1
AVB_VERSION_MINOR = 0
AVB_FOOTER_VERSION_MAJOR = 1
AVB_FOOTER_VERSION_MINOR = 0
AVB_VBMETA_HEADER_SIZE = 256
AVB_FOOTER_SIZE = 64
AVB_BLOCK_SIZE = 4096
AVB_DESC_TAG_PROPERTY = 0
AVB_DESC_TAG_HASH = 2
AVB_VBMETA_FLAGS_HASHTREE_DISABLED = 1 << 0
AVB_VBMETA_FLAGS_VERIFICATION_DISABLED = 1 << 1
DEFAULT_RELEASE_STRING = "headless-phone avb 1.0"


def _round_up(value: int, align: int) -> int:
    rem = value % align
    return value if rem == 0 else value + (align - rem)


def encode_property_descriptor(key: str, value: str) -> bytes:
    key_b = key.encode("utf-8")
    val_b = value.encode("utf-8")
    body = struct.pack("!QQ", len(key_b), len(val_b)) + key_b + b"\x00" + val_b + b"\x00"
    padded = body + b"\x00" * (_round_up(len(body), 8) - len(body))
    return struct.pack("!QQ", AVB_DESC_TAG_PROPERTY, len(padded)) + padded


def encode_hash_descriptor(
    *,
    image_size: int,
    partition_name: str,
    salt: bytes,
    digest: bytes,
    hash_algorithm: str = "sha256",
    flags: int = 0,
) -> bytes:
    alg_b = hash_algorithm.encode("ascii")
    if len(alg_b) > 32:
        raise ValueError(f"hash algorithm too long: {hash_algorithm!r}")
    part_b = partition_name.encode("utf-8")
    body = (
        struct.pack(
            "!Q32sLLLL60x",
            image_size,
            alg_b,
            len(part_b),
            len(salt),
            len(digest),
            flags,
        )
        + part_b
        + salt
        + digest
    )
    padded = body + b"\x00" * (_round_up(len(body), 8) - len(body))
    return struct.pack("!QQ", AVB_DESC_TAG_HASH, len(padded)) + padded


def build_vbmeta_blob(
    *,
    descriptors: bytes = b"",
    flags: int = 0,
    rollback_index: int = 0,
    rollback_index_location: int = 0,
    release_string: str = DEFAULT_RELEASE_STRING,
) -> bytes:
    aux_size = _round_up(len(descriptors), 64)
    aux_block = descriptors + b"\x00" * (aux_size - len(descriptors))
    rel_b = release_string.encode("ascii")[:47]
    header = struct.pack(
        "!4s2L2QL2Q2Q2Q2Q2QQLL47sx80x",
        AVB_MAGIC,
        AVB_VERSION_MAJOR,
        AVB_VERSION_MINOR,
        0,  # authentication_data_block_size
        aux_size,
        0,  # AVB_ALGORITHM_TYPE_NONE
        0,  # hash_offset
        0,  # hash_size
        0,  # signature_offset
        0,  # signature_size
        len(descriptors),  # public_key_offset (follows descriptors per AOSP avbtool)
        0,  # public_key_size
        len(descriptors),  # public_key_metadata_offset (follows public key)
        0,  # public_key_metadata_size
        0,  # descriptors_offset
        len(descriptors),
        rollback_index,
        flags,
        rollback_index_location,
        rel_b,
    )
    assert len(header) == AVB_VBMETA_HEADER_SIZE
    return header + aux_block


def encode_footer(original_image_size: int, vbmeta_offset: int, vbmeta_size: int) -> bytes:
    footer = struct.pack(
        "!4s2LQQQ28x",
        AVB_FOOTER_MAGIC,
        AVB_FOOTER_VERSION_MAJOR,
        AVB_FOOTER_VERSION_MINOR,
        original_image_size,
        vbmeta_offset,
        vbmeta_size,
    )
    assert len(footer) == AVB_FOOTER_SIZE
    return footer


def add_hash_footer(
    *,
    image_path: Path,
    partition_name: str,
    partition_size: int,
    salt: bytes | None = None,
    props: list[tuple[str, str]] | None = None,
    release_string: str = DEFAULT_RELEASE_STRING,
) -> dict[str, int | str]:
    if not partition_name:
        raise ValueError("partition_name must be non-empty")
    if partition_size <= 0 or (partition_size % AVB_BLOCK_SIZE) != 0:
        raise ValueError(f"partition_size must be a positive multiple of {AVB_BLOCK_SIZE} (got {partition_size})")

    original_size = image_path.stat().st_size
    if original_size <= 0:
        raise ValueError(f"image is empty: {image_path}")

    with image_path.open("rb") as fp:
        if original_size >= AVB_FOOTER_SIZE:
            fp.seek(original_size - AVB_FOOTER_SIZE)
            if fp.read(4) == AVB_FOOTER_MAGIC:
                raise ValueError(f"image already contains an AVBf footer: {image_path}")
            fp.seek(0)

        salt_bytes = salt if salt is not None else os.urandom(32)
        h = hashlib.sha256()
        h.update(salt_bytes)
        remaining = original_size
        while remaining > 0:
            chunk = fp.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            h.update(chunk)
            remaining -= len(chunk)
        digest = h.digest()

    desc_chunks = [
        encode_hash_descriptor(
            image_size=original_size,
            partition_name=partition_name,
            salt=salt_bytes,
            digest=digest,
        )
    ]
    for k, v in props or []:
        desc_chunks.append(encode_property_descriptor(k, v))

    vbmeta_blob = build_vbmeta_blob(
        descriptors=b"".join(desc_chunks),
        release_string=release_string,
    )
    vbmeta_offset = _round_up(original_size, AVB_BLOCK_SIZE)
    min_needed = _round_up(vbmeta_offset + len(vbmeta_blob), AVB_BLOCK_SIZE) + AVB_BLOCK_SIZE
    if min_needed > partition_size:
        raise ValueError(
            f"image {image_path} ({original_size} bytes) + AVB footer requires at least "
            f"{min_needed} bytes, exceeding partition_size {partition_size}"
        )

    footer = encode_footer(original_size, vbmeta_offset, len(vbmeta_blob))
    # Stage into an exclusive sibling temp file and atomically replace so an interrupted
    # write or preexisting symlink never corrupts or redirects the target image.
    src_mode = stat.S_IMODE(image_path.stat().st_mode)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{image_path.name}.avb.",
            suffix=".tmp",
            dir=image_path.parent,
            delete=False,
        ) as tmp_fp:
            tmp_path = Path(tmp_fp.name)
            with image_path.open("rb") as src_fp:
                shutil.copyfileobj(src_fp, tmp_fp, 1024 * 1024)
            # Seeking past original_size zero-fills the alignment gap (sparse on supporting FS).
            tmp_fp.seek(vbmeta_offset)
            tmp_fp.write(vbmeta_blob)
            tmp_fp.seek(partition_size - AVB_FOOTER_SIZE)
            tmp_fp.write(footer)
            tmp_fp.truncate(partition_size)
        os.chmod(tmp_path, src_mode)
        os.replace(tmp_path, image_path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise

    return {
        "partition_name": partition_name,
        "original_image_size": original_size,
        "partition_size": partition_size,
        "vbmeta_offset": vbmeta_offset,
        "vbmeta_size": len(vbmeta_blob),
        "digest": digest.hex(),
    }


def verify_hash_footer(
    *,
    image_path: Path,
    expected_partition: str,
    expected_partition_size: int | None = None,
) -> dict[str, int | str]:
    """Strictly verify a trailing AVB v1.0 AVBf hash footer, partition name, digest, and live size."""
    total_size = image_path.stat().st_size
    if expected_partition_size is not None and total_size != expected_partition_size:
        raise ValueError(
            f"{image_path.name}: AVB hash-footered image size ({total_size} bytes) does not equal "
            f"target partition size ({expected_partition_size} bytes); footer would not land in final 64 bytes"
        )
    if total_size < AVB_VBMETA_HEADER_SIZE + AVB_FOOTER_SIZE:
        raise ValueError(f"{image_path.name}: file too small ({total_size} bytes) to contain an AVBf hash footer")

    with image_path.open("rb") as fp:
        fp.seek(total_size - AVB_FOOTER_SIZE)
        footer = fp.read(AVB_FOOTER_SIZE)
        if len(footer) != AVB_FOOTER_SIZE or footer[:4] != AVB_FOOTER_MAGIC:
            raise ValueError(f"{image_path.name}: missing required AVB v1.0 AVBf hash footer")
        _fmagic, f_maj, f_min, orig_sz, vb_off, vb_sz = struct.unpack_from("!4s2LQQQ", footer, 0)
        if (f_maj, f_min) != (1, 0):
            raise ValueError(f"{image_path.name}: unsupported AVB footer version {f_maj}.{f_min}")
        if orig_sz <= 0 or vb_off < orig_sz or vb_sz < AVB_VBMETA_HEADER_SIZE or (vb_off + vb_sz) > (total_size - AVB_FOOTER_SIZE):
            raise ValueError(
                f"{image_path.name}: AVBf offsets out of bounds "
                f"(orig={orig_sz}, vbmeta={vb_off}+{vb_sz}, total={total_size})"
            )

        fp.seek(vb_off)
        vb = fp.read(vb_sz)
        if len(vb) != vb_sz or vb[:4] != AVB_MAGIC:
            raise ValueError(f"{image_path.name}: invalid AVB0 header at offset {vb_off}")
        (
            _magic,
            req_maj,
            req_min,
            auth_sz,
            aux_sz,
            _alg,
            _h_off,
            _h_sz,
            _s_off,
            _s_sz,
            _pk_off,
            _pk_sz,
            _pkm_off,
            _pkm_sz,
            desc_off,
            desc_sz,
            _rb_idx,
            _flags,
            _rb_loc,
        ) = struct.unpack_from("!4s2L2QL2Q2Q2Q2Q2QQLL", vb, 0)
        if req_maj != 1 or req_min > 3:
            raise ValueError(f"{image_path.name}: unsupported AVB0 version {req_maj}.{req_min}")
        if (auth_sz % 64) != 0 or (aux_sz % 64) != 0 or (AVB_VBMETA_HEADER_SIZE + auth_sz + aux_sz) > vb_sz:
            raise ValueError(f"{image_path.name}: AVB0 block sizes invalid or truncated")
        if (desc_off + desc_sz) > aux_sz:
            raise ValueError(f"{image_path.name}: AVB0 descriptor range out of bounds")

        aux_start = AVB_VBMETA_HEADER_SIZE + auth_sz
        desc_blob = vb[aux_start + desc_off : aux_start + desc_off + desc_sz]
        pos = 0
        matched: dict[str, object] | None = None
        while pos + 16 <= len(desc_blob):
            tag, num_following = struct.unpack_from("!QQ", desc_blob, pos)
            pos += 16
            if (num_following % 8) != 0 or pos + num_following > len(desc_blob):
                raise ValueError(f"{image_path.name}: truncated or unaligned AVB descriptor at +{pos}")
            body = desc_blob[pos : pos + num_following]
            pos += num_following
            if tag != AVB_DESC_TAG_HASH:
                continue
            if len(body) < 116:
                raise ValueError(f"{image_path.name}: truncated AVB hash descriptor")
            img_sz, alg_raw, pname_len, salt_len, dig_len, _dflags = struct.unpack_from("!Q32sLLLL", body, 0)
            var_off = 116
            if var_off + pname_len + salt_len + dig_len > len(body):
                raise ValueError(f"{image_path.name}: AVB hash descriptor fields exceed descriptor body")
            alg = alg_raw.split(b"\x00", 1)[0].decode("ascii", errors="strict").lower()
            pname = body[var_off : var_off + pname_len].decode("utf-8", errors="strict")
            salt = body[var_off + pname_len : var_off + pname_len + salt_len]
            digest = body[var_off + pname_len + salt_len : var_off + pname_len + salt_len + dig_len]
            matched = {
                "image_size": img_sz,
                "hash_algorithm": alg,
                "partition_name": pname,
                "salt": salt,
                "digest": digest,
            }
            break

        if matched is None:
            raise ValueError(f"{image_path.name}: AVB0 vbmeta contains no hash descriptor")
        if matched["partition_name"] != expected_partition:
            raise ValueError(
                f"{image_path.name}: AVB hash descriptor partition {matched['partition_name']!r} "
                f"does not match expected partition {expected_partition!r}"
            )
        if matched["image_size"] != orig_sz:
            raise ValueError(
                f"{image_path.name}: AVB hash descriptor image_size ({matched['image_size']}) "
                f"!= footer original_image_size ({orig_sz})"
            )
        alg = str(matched["hash_algorithm"])
        if alg not in ("sha256", "sha512"):
            raise ValueError(f"{image_path.name}: unsupported AVB hash algorithm {alg!r}")

        h = hashlib.new(alg)
        h.update(matched["salt"])  # type: ignore[arg-type]
        fp.seek(0)
        remaining = orig_sz
        while remaining > 0:
            chunk = fp.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError(f"{image_path.name}: unexpected EOF while hashing AVB payload")
            h.update(chunk)
            remaining -= len(chunk)
        computed = h.digest()
        expected_digest = matched["digest"]
        assert isinstance(expected_digest, bytes)
        if not hmac.compare_digest(computed, expected_digest):
            raise ValueError(
                f"{image_path.name}: AVB {alg} digest mismatch "
                f"(got {computed.hex()[:16]}..., want {expected_digest.hex()[:16]}...)"
            )

    return {
        "partition_name": expected_partition,
        "original_image_size": orig_sz,
        "partition_size": total_size,
        "vbmeta_offset": vb_off,
        "vbmeta_size": vb_sz,
        "hash_algorithm": alg,
        "digest": computed.hex(),
    }


def make_vbmeta_disabled(output_path: Path, flags: int = 3, image_size: int = 4096) -> None:
    if image_size < AVB_VBMETA_HEADER_SIZE or (image_size % AVB_BLOCK_SIZE) != 0:
        raise ValueError(f"vbmeta image_size must be a positive multiple of {AVB_BLOCK_SIZE}")
    blob = build_vbmeta_blob(descriptors=b"", flags=flags)
    if len(blob) > image_size:
        raise ValueError(f"vbmeta blob ({len(blob)}) exceeds image_size ({image_size})")
    payload = blob + b"\x00" * (image_size - len(blob))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{output_path.name}.vbmeta.",
            suffix=".tmp",
            dir=output_path.parent,
            delete=False,
        ) as tmp_fp:
            tmp_path = Path(tmp_fp.name)
            tmp_fp.write(payload)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _parse_prop(raw: str) -> tuple[str, str]:
    if ":" not in raw:
        raise argparse.ArgumentTypeError(f"property must be KEY:VALUE, got {raw!r}")
    k, v = raw.split(":", 1)
    if not k:
        raise argparse.ArgumentTypeError(f"empty property key in {raw!r}")
    return k, v


def _parse_hex_salt(raw: str) -> bytes:
    try:
        data = bytes.fromhex(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid hex --salt {raw!r}: {exc}") from exc
    if not data:
        raise argparse.ArgumentTypeError("--salt cannot be empty")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pure-Python AVB v1.0 hash footer and vbmeta helper.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_hash = sub.add_parser("add-hash-footer", help="Append an AVB v1.0 SHA-256 hash footer to an image in place.")
    p_hash.add_argument("--image", type=Path, required=True, help="Partition image to modify in place")
    p_hash.add_argument("--partition-name", required=True, help="AVB partition name (e.g. boot, vendor_boot, dtbo)")
    p_hash.add_argument("--partition-size", type=int, required=True, help="Exact partition size in bytes")
    p_hash.add_argument("--salt", type=_parse_hex_salt, default=None, help="Optional hex salt (default: 32 random bytes)")
    p_hash.add_argument("--prop", action="append", type=_parse_prop, default=[], help="Optional KEY:VALUE property")

    p_vb = sub.add_parser("make-vbmeta-disabled", help="Write an unsigned AVB0 vbmeta image with verity/verification disabled.")
    p_vb.add_argument("--output", type=Path, required=True, help="Output vbmeta.img path")
    p_vb.add_argument("--flags", type=int, default=3, help="AVB flags (default: 3 = disable verity + verification)")
    p_vb.add_argument("--size", type=int, default=4096, help="Output size in bytes (default: 4096)")

    args = parser.parse_args(argv)
    if args.cmd == "add-hash-footer":
        info = add_hash_footer(
            image_path=args.image,
            partition_name=args.partition_name,
            partition_size=args.partition_size,
            salt=args.salt,
            props=args.prop,
        )
        print(
            f"[avb_footer] {info['partition_name']}: orig={info['original_image_size']} "
            f"vbmeta@{info['vbmeta_offset']}({info['vbmeta_size']}B) total={info['partition_size']} "
            f"sha256={info['digest'][:16]}..."
        )
        return 0

    if args.cmd == "make-vbmeta-disabled":
        make_vbmeta_disabled(args.output, flags=args.flags, image_size=args.size)
        print(f"[avb_footer] wrote {args.output} ({args.size} bytes, flags={args.flags})")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
