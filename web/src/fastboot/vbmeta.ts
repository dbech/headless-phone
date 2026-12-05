/**
 * Client-side Android Verified Boot (AVB 2.0) vbmeta header validator & flag patcher.
 *
 * Mirrors `fastboot --disable-verity --disable-verification flash vbmeta_<slot> vbmeta.img`
 * without redistributing any stock Google/GrapheneOS vbmeta binaries: users supply their own
 * matching stock `vbmeta.img`, and we validate the AVB0 header bounds and set flags |= 0x03
 * (AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED | AVB_VBMETA_IMAGE_FLAGS_VERIFICATION_DISABLED)
 * at big-endian uint32 offset 120.
 *
 * Reference: AOSP external/avb/libavb/avb_vbmeta_image.h (AvbVBMetaImageHeader, 256 bytes).
 */

export const AVB_VBMETA_HEADER_SIZE = 256;
export const AVB_VBMETA_FLAGS_OFFSET = 120;
export const AVB_FLAG_HASHTREE_DISABLED = 0x01;
export const AVB_FLAG_VERIFICATION_DISABLED = 0x02;
export const AVB_FLAGS_DISABLE_BOTH = AVB_FLAG_HASHTREE_DISABLED | AVB_FLAG_VERIFICATION_DISABLED;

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

export function inspectVbmetaImage(bytes: Uint8Array, partitionLimitBytes?: number): VbmetaInspection {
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

  // Bounds-check top-level AVB image blocks against file length.
  if (authBlockSize % 64n !== 0n || auxBlockSize % 64n !== 0n) {
    throw new Error("Invalid vbmeta image: authentication/auxiliary block sizes are not 64-byte aligned");
  }
  const requiredBig = BigInt(AVB_VBMETA_HEADER_SIZE) + authBlockSize + auxBlockSize;
  if (requiredBig > BigInt(bytes.byteLength)) {
    throw new Error(
      `Truncated vbmeta image: header declares ${requiredBig.toString()} bytes, but file is only ${bytes.byteLength} bytes`
    );
  }

  if (partitionLimitBytes !== undefined && bytes.byteLength > partitionLimitBytes) {
    throw new Error(
      `vbmeta image (${bytes.byteLength} bytes) exceeds target vbmeta partition size (${partitionLimitBytes} bytes)`
    );
  }

  // Offset 120..123: flags (big-endian uint32)
  const originalFlags = view.getUint32(AVB_VBMETA_FLAGS_OFFSET, false);

  // Offset 128..175: release_string (48 bytes NUL-terminated ASCII)
  let end = 128;
  while (end < 176 && bytes[end] !== 0) end += 1;
  const releaseString = new TextDecoder("ascii").decode(bytes.subarray(128, end)).trim();

  return {
    valid: true,
    fileSize: bytes.byteLength,
    requiredMinSize: Number(requiredBig),
    avbVersionMajor,
    avbVersionMinor,
    algorithmType,
    originalFlags,
    patchedFlags: (originalFlags | AVB_FLAGS_DISABLE_BOTH) >>> 0,
    releaseString,
  };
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
