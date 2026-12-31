/**
 * Client-side Android Verified Boot (AVB 2.0) vbmeta generator, validator & flag patcher.
 *
 * Generates a minimal 4 KiB empty AVB0 vbmeta header (`algorithm_type = 0`, `flags = 0x03`,
 * zero proprietary bytes — equivalent to `avbtool make_vbmeta_image --flags 3 --padding_size 4096`)
 * so first-time installers coming from stock Android/GrapheneOS don't need to extract a stock
 * `vbmeta.img`. Also supports validating and patching (`flags |= 0x03`) a user-supplied stock
 * `vbmeta.img`, mirroring `fastboot --disable-verity --disable-verification flash vbmeta_<slot>`.
 *
 * Reference: AOSP external/avb/libavb/avb_vbmeta_image.h (AvbVBMetaImageHeader, 256 bytes).
 */

export const AVB_VBMETA_HEADER_SIZE = 256;
export const AVB_EMPTY_VBMETA_SIZE = 4096;
export const AVB_EMPTY_RELEASE_STRING = "headless-phone avb 1.0";
export const AVB_VBMETA_FLAGS_OFFSET = 120;
export const AVB_FLAG_HASHTREE_DISABLED = 0x01;
export const AVB_FLAG_VERIFICATION_DISABLED = 0x02;
export const AVB_FLAGS_DISABLE_BOTH = AVB_FLAG_HASHTREE_DISABLED | AVB_FLAG_VERIFICATION_DISABLED;

export interface VbmetaHeaderInfo {
  avbVersionMajor: number;
  avbVersionMinor: number;
  authBlockSize: bigint;
  auxBlockSize: bigint;
  algorithmType: number;
  requiredMinSize: number;
}

export interface VbmetaInspection {
  valid: boolean;
  fileSize: number;
  requiredMinSize: number;
  avbVersionMajor: number;
  avbVersionMinor: number;
  algorithmType: number;
  originalFlags: number;
  patchedFlags: number;
  releaseString: string;
}

/**
 * Parse and bounds-check an `AVB0` AvbVBMetaImageHeader (magic, major version == 1,
 * 64-byte alignment of authentication/auxiliary blocks, and total-size fit).
 */
export function parseVbmetaHeader(bytes: Uint8Array): VbmetaHeaderInfo {
  if (bytes.byteLength < AVB_VBMETA_HEADER_SIZE) {
    throw new Error(
      `vbmeta image is too small (${bytes.byteLength} bytes; minimum AVB0 header is ${AVB_VBMETA_HEADER_SIZE} bytes)`
    );
  }

  // Offset 0..3: "AVB0" magic
  if (
    bytes[0] !== 0x41 ||
    bytes[1] !== 0x56 ||
    bytes[2] !== 0x42 ||
    bytes[3] !== 0x30
  ) {
    throw new Error("Invalid vbmeta image: missing 'AVB0' magic header at offset 0");
  }

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const avbVersionMajor = view.getUint32(4, false);
  const avbVersionMinor = view.getUint32(8, false);
  if (avbVersionMajor !== 1) {
    throw new Error(`Unsupported AVB vbmeta major version ${avbVersionMajor} (expected 1)`);
  }

  const authBlockSize = view.getBigUint64(12, false);
  const auxBlockSize = view.getBigUint64(20, false);
  const algorithmType = view.getUint32(28, false);

  // Bounds-check top-level AVB image blocks against buffer length.
  if (authBlockSize % 64n !== 0n || auxBlockSize % 64n !== 0n) {
    throw new Error("Invalid vbmeta image: authentication/auxiliary block sizes are not 64-byte aligned");
  }
  const requiredBig = BigInt(AVB_VBMETA_HEADER_SIZE) + authBlockSize + auxBlockSize;
  if (requiredBig > BigInt(bytes.byteLength)) {
    throw new Error(
      `Truncated vbmeta image: header declares ${requiredBig.toString()} bytes, but file is only ${bytes.byteLength} bytes`
    );
  }

  return {
    avbVersionMajor,
    avbVersionMinor,
    authBlockSize,
    auxBlockSize,
    algorithmType,
    requiredMinSize: Number(requiredBig),
  };
}

export function inspectVbmetaImage(bytes: Uint8Array, partitionLimitBytes?: number): VbmetaInspection {
  const hdr = parseVbmetaHeader(bytes);

  if (partitionLimitBytes !== undefined && bytes.byteLength > partitionLimitBytes) {
    throw new Error(
      `vbmeta image (${bytes.byteLength} bytes) exceeds target vbmeta partition size (${partitionLimitBytes} bytes)`
    );
  }

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  // Offset 120..123: flags (big-endian uint32)
  const originalFlags = view.getUint32(AVB_VBMETA_FLAGS_OFFSET, false);

  // Offset 128..175: release_string (48 bytes NUL-terminated ASCII)
  let end = 128;
  while (end < 176 && bytes[end] !== 0) end += 1;
  const releaseString = new TextDecoder("ascii").decode(bytes.subarray(128, end)).trim();

  return {
    valid: true,
    fileSize: bytes.byteLength,
    requiredMinSize: hdr.requiredMinSize,
    avbVersionMajor: hdr.avbVersionMajor,
    avbVersionMinor: hdr.avbVersionMinor,
    algorithmType: hdr.algorithmType,
    originalFlags,
    patchedFlags: (originalFlags | AVB_FLAGS_DISABLE_BOTH) >>> 0,
    releaseString,
  };
}

/**
 * Build a 4 KiB empty AVB0 vbmeta image with HASHTREE_DISABLED | VERIFICATION_DISABLED (0x03)
 * and AVB_ALGORITHM_TYPE_NONE (0), containing zero proprietary bytes.
 */
export function createEmptyDisabledVbmeta(): Uint8Array {
  const bytes = new Uint8Array(AVB_EMPTY_VBMETA_SIZE);
  // Offset 0..3: "AVB0" magic
  bytes[0] = 0x41;
  bytes[1] = 0x56;
  bytes[2] = 0x42;
  bytes[3] = 0x30;

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  // Offset 4..11: required_libavb_version_major = 1, minor = 0
  view.setUint32(4, 1, false);
  view.setUint32(8, 0, false);
  // Offsets 12..119 remain 0 (auth_size=0, aux_size=0, algorithm_type=0, descriptors=0, rollback_index=0).
  // Offset 120..123: flags = HASHTREE_DISABLED | VERIFICATION_DISABLED (0x03)
  view.setUint32(AVB_VBMETA_FLAGS_OFFSET, AVB_FLAGS_DISABLE_BOTH, false);
  // Offset 128..175: NUL-terminated ASCII release_string (48 bytes max)
  const relBytes = new TextEncoder().encode(AVB_EMPTY_RELEASE_STRING);
  bytes.set(relBytes.subarray(0, 47), 128);

  return bytes;
}

/**
 * Return a copy of a validated stock vbmeta.img with HASHTREE_DISABLED | VERIFICATION_DISABLED set.
 */
export function patchVbmetaDisableVerityAndVerification(
  bytes: Uint8Array,
  partitionLimitBytes?: number
): { patched: Uint8Array; inspection: VbmetaInspection } {
  const inspection = inspectVbmetaImage(bytes, partitionLimitBytes);
  const patched = bytes.slice();
  const view = new DataView(patched.buffer, patched.byteOffset, patched.byteLength);
  view.setUint32(AVB_VBMETA_FLAGS_OFFSET, inspection.patchedFlags, false);
  return { patched, inspection };
}
