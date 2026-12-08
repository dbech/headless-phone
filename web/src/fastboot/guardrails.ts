/**
 * Defense-in-depth Fastboot command & partition guardrails for headless-phone WebUSB flasher.
 *
 * Mirrors tools/update-firmware.py's fail-closed design: only permits the exact partitions
 * and commands needed to flash headless-phone boot sets + userdata, and hard-refuses
 * destructive or firmware-critical partitions (super, metadata, misc, devinfo, bootloader, radio).
 */

import { bytesToHex } from "@noble/hashes/utils";
import { StreamingSha256 } from "../crypto/sha256";
import type { DeviceProfile } from "../types/devices";

export type SlotName = "a" | "b";
export type BootPartitionKind = "boot" | "init_boot" | "vendor_boot" | "dtbo";

export const ALLOWED_SLOTS: ReadonlySet<SlotName> = new Set(["a", "b"]);
export const FASTBOOT_PRODUCT_TOKEN_RE = /^[A-Za-z0-9._+-]{1,64}$/;

export const ALLOWED_FLASH_PARTITIONS: ReadonlySet<string> = new Set([
  "vbmeta_a",
  "vbmeta_b",
  "boot_a",
  "boot_b",
  "init_boot_a",
  "init_boot_b",
  "vendor_boot_a",
  "vendor_boot_b",
  "dtbo_a",
  "dtbo_b",
  "userdata",
]);

export const FORBIDDEN_PARTITIONS: ReadonlySet<string> = new Set([
  "super",
  "metadata",
  "misc",
  "devinfo",
  "bootloader",
  "bootloader_a",
  "bootloader_b",
  "radio",
  "radio_a",
  "radio_b",
  "modem",
  "modem_a",
  "modem_b",
  "persist",
  "efs",
  "efs_backup",
  "pvmfw",
  "pvmfw_a",
  "pvmfw_b",
  "abl",
  "abl_a",
  "abl_b",
  "bl1",
  "bl2",
  "bl31",
  "gsa",
  "tzsw",
  "vbmeta",
  "vbmeta_system",
  "vbmeta_system_a",
  "vbmeta_system_b",
  "vbmeta_vendor",
  "vbmeta_vendor_a",
  "vbmeta_vendor_b",
]);

const GETVAR_NAME_RE = /^[a-z0-9:_-]{1,64}$/i;
const DOWNLOAD_CMD_RE = /^download:[0-9a-fA-F]{8}$/;

export class FastbootGuardrailError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "FastbootGuardrailError";
  }
}

export function assertValidSlot(slot: string): asserts slot is SlotName {
  if (slot !== "a" && slot !== "b") {
    throw new FastbootGuardrailError(`Refusing invalid A/B slot: ${JSON.stringify(slot)}`);
  }
}

export function assertAllowedFlashPartition(partition: string): void {
  const lowered = partition.toLowerCase();
  if (FORBIDDEN_PARTITIONS.has(lowered) || !ALLOWED_FLASH_PARTITIONS.has(partition)) {
    throw new FastbootGuardrailError(
      `Refusing to flash forbidden or non-allowlisted partition '${partition}'`
    );
  }
}

/**
 * Validate every outbound Fastboot ASCII command string before writing to WebUSB.
 */
export function assertSafeFastbootCommand(command: string): void {
  if (!command || command.length > 128) {
    throw new FastbootGuardrailError(`Refusing empty or oversized fastboot command: ${JSON.stringify(command)}`);
  }
  if (/[\r\n\0]/.test(command)) {
    throw new FastbootGuardrailError("Refusing fastboot command containing control characters");
  }

  if (command === "reboot" || command === "reboot-bootloader") {
    return;
  }

  if (command.startsWith("getvar:")) {
    const varName = command.slice("getvar:".length);
    if (!GETVAR_NAME_RE.test(varName)) {
      throw new FastbootGuardrailError(`Refusing malformed getvar command: ${JSON.stringify(command)}`);
    }
    return;
  }

  if (DOWNLOAD_CMD_RE.test(command)) {
    const size = Number.parseInt(command.slice("download:".length), 16);
    if (!Number.isSafeInteger(size) || size <= 0) {
      throw new FastbootGuardrailError(`Refusing zero or invalid download size: ${JSON.stringify(command)}`);
    }
    return;
  }

  if (command.startsWith("flash:")) {
    const part = command.slice("flash:".length);
    assertAllowedFlashPartition(part);
    return;
  }

  if (command.startsWith("set_active:")) {
    const slot = command.slice("set_active:".length);
    assertValidSlot(slot);
    return;
  }

  throw new FastbootGuardrailError(`Refusing forbidden or unexpected fastboot command: ${JSON.stringify(command)}`);
}

function assertValidProductToken(value: unknown, label: string): string {
  if (typeof value !== "string") {
    throw new FastbootGuardrailError(
      `Invalid ${label} entry: expected non-empty string, got ${value === null ? "null" : typeof value}`
    );
  }
  const trimmed = value.trim();
  if (!trimmed || !FASTBOOT_PRODUCT_TOKEN_RE.test(trimmed)) {
    throw new FastbootGuardrailError(`Invalid ${label} token: ${JSON.stringify(value)}`);
  }
  return trimmed;
}

/**
 * Parse and normalize a device's `fastboot_products` allowlist (from a whitespace/comma-separated
 * string or string array), always including `codename` first and deduplicating with exact case
 * matching (mirroring `tools/flash.py`'s exact-case product allowlist).
 * Rejects empty/null/non-string entries and invalid tokens.
 */
export function normalizeFastbootProducts(
  raw: unknown,
  codename: string,
  options?: { rejectDuplicates?: boolean }
): string[] {
  const normalizedCodename = assertValidProductToken(codename, "codename");
  let tokens: string[] = [];

  if (raw === undefined) {
    tokens = [];
  } else if (typeof raw === "string") {
    const trimmedRaw = raw.trim();
    if (trimmedRaw.length > 0) {
      tokens = trimmedRaw
        .split(/[\s,]+/)
        .map((s) => s.trim())
        .filter(Boolean)
        .map((t) => assertValidProductToken(t, "fastboot_products"));
      if (tokens.length === 0) {
        throw new FastbootGuardrailError(
          `Invalid fastboot_products value (no valid tokens): ${JSON.stringify(raw)}`
        );
      }
    }
  } else if (Array.isArray(raw)) {
    if (raw.length === 0) {
      throw new FastbootGuardrailError("Invalid fastboot_products: array cannot be empty");
    }
    tokens = raw.map((entry) => assertValidProductToken(entry, "fastboot_products"));
  } else {
    throw new FastbootGuardrailError(
      `Invalid fastboot_products: expected string or string[], got ${raw === null ? "null" : typeof raw}`
    );
  }

  if (options?.rejectDuplicates) {
    const rawSeen = new Set<string>();
    for (const token of tokens) {
      if (rawSeen.has(token)) {
        throw new FastbootGuardrailError(`Invalid fastboot_products: duplicate entry ${JSON.stringify(token)}`);
      }
      rawSeen.add(token);
    }
  }

  const seen = new Set<string>();
  const result: string[] = [];
  for (const token of [normalizedCodename, ...tokens]) {
    if (!seen.has(token)) {
      seen.add(token);
      result.push(token);
    }
  }
  return result;
}

/**
 * Verify that device metadata inside a boot bundle (`boot-manifest.json` and/or `build-info.txt`)
 * matches the selected device codename (exact case after trimming, matching `tools/flash.py`)
 * and that any `fastboot_products` allowlist is well-formed.
 */
export function assertBootBundleDeviceMatch(
  expectedDevice: string,
  bootManifestText?: string,
  buildInfoText?: string,
  connectedProduct?: string
): void {
  const expected = expectedDevice.trim();
  if (!expected) return;

  let manifestDevice: string | null = null;
  let manifestProducts: string[] | null = null;
  if (bootManifestText !== undefined) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(bootManifestText);
    } catch {
      throw new FastbootGuardrailError("Boot bundle contains invalid boot-manifest.json");
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new FastbootGuardrailError("Boot bundle boot-manifest.json must be a JSON object");
    }
    const obj = parsed as Record<string, unknown>;
    if ("device" in obj && obj.device !== undefined) {
      manifestDevice = assertValidProductToken(obj.device, "boot-manifest.json device");
    }
    if ("fastboot_products" in obj && obj.fastboot_products !== undefined) {
      const rawProducts = obj.fastboot_products;
      if (!Array.isArray(rawProducts) || rawProducts.length === 0) {
        throw new FastbootGuardrailError("Boot bundle boot-manifest.json has invalid fastboot_products");
      }
      const seen = new Set<string>();
      const cleaned: string[] = [];
      for (const entry of rawProducts) {
        if (typeof entry !== "string") {
          throw new FastbootGuardrailError("Boot bundle boot-manifest.json has invalid fastboot_products");
        }
        const trimmed = entry.trim();
        if (!trimmed || !FASTBOOT_PRODUCT_TOKEN_RE.test(trimmed)) {
          throw new FastbootGuardrailError("Boot bundle boot-manifest.json has invalid fastboot_products");
        }
        if (seen.has(trimmed)) {
          throw new FastbootGuardrailError(
            `Boot bundle boot-manifest.json has duplicate fastboot_products entry '${trimmed}'`
          );
        }
        seen.add(trimmed);
        cleaned.push(trimmed);
      }
      manifestProducts = cleaned;
    }
    if (manifestDevice && manifestDevice !== expected) {
      throw new FastbootGuardrailError(
        `Boot bundle device mismatch: boot-manifest.json targets '${manifestDevice}', expected '${expected}'.`
      );
    }
    if (connectedProduct && manifestProducts) {
      const actualProduct = connectedProduct.trim();
      const accepted = new Set([manifestDevice ?? expected, ...manifestProducts]);
      if (actualProduct && !accepted.has(actualProduct)) {
        throw new FastbootGuardrailError(
          `Boot bundle fastboot_products [${manifestProducts.join(", ")}] do not match connected device product '${actualProduct}'.`
        );
      }
    }
  }

  let buildInfoDevice: string | null = null;
  if (buildInfoText !== undefined) {
    const m = buildInfoText.match(/^\s*DEVICE\s*=\s*(.+?)\s*$/m);
    if (m?.[1]) {
      const val = m[1].replace(/^['"]|['"]$/g, "").trim();
      if (val) buildInfoDevice = val;
    }
    if (buildInfoDevice && buildInfoDevice !== expected) {
      throw new FastbootGuardrailError(
        `Boot bundle device mismatch: build-info.txt targets '${buildInfoDevice}', expected '${expected}'.`
      );
    }
  }

  if (manifestDevice && buildInfoDevice && manifestDevice !== buildInfoDevice) {
    throw new FastbootGuardrailError(
      `Boot bundle metadata conflict: boot-manifest.json says '${manifestDevice}', build-info.txt says '${buildInfoDevice}'.`
    );
  }
}

const BOOT_MAGIC = [0x41, 0x4e, 0x44, 0x52, 0x4f, 0x49, 0x44, 0x21] as const; // "ANDROID!"
const VENDOR_BOOT_MAGIC = [0x56, 0x4e, 0x44, 0x52, 0x42, 0x4f, 0x4f, 0x54] as const; // "VNDRBOOT"
const DTBO_MAGIC = 0xd7b7ab1e;
const AVB_FOOTER_MAGIC = [0x41, 0x56, 0x42, 0x66] as const; // "AVBf"
const AVB_VBMETA_MAGIC = [0x41, 0x56, 0x42, 0x30] as const; // "AVB0"
const AVB_FOOTER_SIZE = 64;
const AVB_VBMETA_HEADER_SIZE = 256;
const AVB_DESC_HEADER_SIZE = 16;
const AVB_DESC_TAG_HASH = 2n;
const AVB_HASH_DESC_FIXED_BODY_SIZE = 116;
const BOOT_V3_PAGESIZE = 4096;

function hasMagic(bytes: Uint8Array, offset: number, magic: readonly number[]): boolean {
  if (offset < 0 || offset + magic.length > bytes.byteLength) return false;
  for (let i = 0; i < magic.length; i += 1) {
    if (bytes[offset + i] !== magic[i]) return false;
  }
  return true;
}

function numPages(size: number, pageSize: number): number {
  return size > 0 ? Math.ceil(size / pageSize) : 0;
}

function isValidPageSize(pageSize: number): boolean {
  return pageSize >= 512 && pageSize <= 65536 && (pageSize & (pageSize - 1)) === 0;
}

function readAsciiCString(bytes: Uint8Array, offset: number, maxLen: number): string {
  let end = offset;
  const limit = Math.min(bytes.byteLength, offset + maxLen);
  while (end < limit && bytes[end] !== 0) end += 1;
  return new TextDecoder("ascii").decode(bytes.subarray(offset, end));
}

export interface AvbHashFooterInspection {
  originalImageSize: number;
  vbmetaOffset: number;
  vbmetaSize: number;
  partitionName: string;
  hashAlgorithm: string;
  digestHex: string;
}

/**
 * Strictly validate an AVB v1.0 SHA-256 hash footer (`AVBf` in final 64 bytes + embedded `AVB0`
 * vbmeta + hash descriptor matching `expectedPartitionName` & `original_image_size`) and verify
 * SHA-256(salt || image[0:original_image_size]) matches the descriptor digest.
 */
export function verifyAvbHashFooter(
  bytes: Uint8Array,
  expectedPartitionName: string,
  livePartitionSize?: number
): AvbHashFooterInspection {
  if (bytes.byteLength < AVB_VBMETA_HEADER_SIZE + AVB_FOOTER_SIZE) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' (${bytes.byteLength} bytes) is too small to contain an AVB v1.0 hash footer.`
    );
  }

  const footerOffset = bytes.byteLength - AVB_FOOTER_SIZE;
  if (!hasMagic(bytes, footerOffset, AVB_FOOTER_MAGIC)) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' is missing required AVB v1.0 hash footer ('AVBf' magic in final 64 bytes).`
    );
  }

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const footerMajor = view.getUint32(footerOffset + 4, false);
  const footerMinor = view.getUint32(footerOffset + 8, false);
  if (footerMajor !== 1 || footerMinor !== 0) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' has unsupported AVB footer version ${footerMajor}.${footerMinor} (expected 1.0).`
    );
  }

  const origSizeBig = view.getBigUint64(footerOffset + 12, false);
  const vbOffsetBig = view.getBigUint64(footerOffset + 20, false);
  const vbSizeBig = view.getBigUint64(footerOffset + 28, false);
  const footerOffBig = BigInt(footerOffset);

  if (
    origSizeBig <= 0n ||
    vbOffsetBig < origSizeBig ||
    vbSizeBig < BigInt(AVB_VBMETA_HEADER_SIZE) ||
    vbOffsetBig + vbSizeBig > footerOffBig
  ) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' has out-of-bounds AVB footer offsets (orig=${origSizeBig.toString()}, vbmeta_off=${vbOffsetBig.toString()}, vbmeta_size=${vbSizeBig.toString()}, file=${bytes.byteLength}).`
    );
  }

  if (livePartitionSize !== undefined) {
    if (!Number.isSafeInteger(livePartitionSize) || livePartitionSize <= 0) {
      throw new FastbootGuardrailError(
        `Missing or invalid live partition size for '${expectedPartitionName}'.`
      );
    }
    if (bytes.byteLength > livePartitionSize) {
      throw new FastbootGuardrailError(
        `Image for '${expectedPartitionName}' (${bytes.byteLength} bytes) exceeds live partition size (${livePartitionSize} bytes).`
      );
    }
    if (bytes.byteLength !== livePartitionSize) {
      throw new FastbootGuardrailError(
        `Image for '${expectedPartitionName}' (${bytes.byteLength} bytes) does not match live partition size (${livePartitionSize} bytes); AVB v1.0 hash footers must sit in the final 64 bytes of the target partition.`
      );
    }
  }

  const origSize = Number(origSizeBig);
  const vbOffset = Number(vbOffsetBig);
  const vbSize = Number(vbSizeBig);

  if (!hasMagic(bytes, vbOffset, AVB_VBMETA_MAGIC)) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' AVB footer does not point to a valid 'AVB0' header at offset ${vbOffset}.`
    );
  }

  const vbMajor = view.getUint32(vbOffset + 4, false);
  if (vbMajor !== 1) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' embedded AVB0 vbmeta has unsupported major version ${vbMajor} (expected 1).`
    );
  }

  const authBlockSizeBig = view.getBigUint64(vbOffset + 12, false);
  const auxBlockSizeBig = view.getBigUint64(vbOffset + 20, false);
  if (authBlockSizeBig % 64n !== 0n || auxBlockSizeBig % 64n !== 0n) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' embedded AVB0 block sizes are not 64-byte aligned.`
    );
  }
  if (BigInt(AVB_VBMETA_HEADER_SIZE) + authBlockSizeBig + auxBlockSizeBig > vbSizeBig) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' embedded AVB0 vbmeta block exceeds vbmeta_size (${vbSize} bytes).`
    );
  }

  const descOffsetBig = view.getBigUint64(vbOffset + 96, false);
  const descSizeBig = view.getBigUint64(vbOffset + 104, false);
  if (descSizeBig < BigInt(AVB_DESC_HEADER_SIZE) || descOffsetBig + descSizeBig > auxBlockSizeBig) {
    throw new FastbootGuardrailError(
      `Image for '${expectedPartitionName}' embedded AVB0 descriptor range is invalid or empty.`
    );
  }

  const auxStart = vbOffset + AVB_VBMETA_HEADER_SIZE + Number(authBlockSizeBig);
  const descStart = auxStart + Number(descOffsetBig);
  const descEnd = descStart + Number(descSizeBig);

  let foundHash: { partitionName: string; hashAlgorithm: string; digestHex: string } | null = null;
  let pos = descStart;
  while (pos < descEnd) {
    if (pos + AVB_DESC_HEADER_SIZE > descEnd) {
      throw new FastbootGuardrailError(
        `Image for '${expectedPartitionName}' has a truncated AVB descriptor header.`
      );
    }
    const tag = view.getBigUint64(pos, false);
    const numFollowingBig = view.getBigUint64(pos + 8, false);
    if (numFollowingBig % 8n !== 0n || BigInt(pos + AVB_DESC_HEADER_SIZE) + numFollowingBig > BigInt(descEnd)) {
      throw new FastbootGuardrailError(
        `Image for '${expectedPartitionName}' has an out-of-bounds or unaligned AVB descriptor.`
      );
    }
    const numFollowing = Number(numFollowingBig);
    const bodyStart = pos + AVB_DESC_HEADER_SIZE;

    if (tag === AVB_DESC_TAG_HASH) {
      if (foundHash !== null) {
        throw new FastbootGuardrailError(
          `Image for '${expectedPartitionName}' contains multiple AVB hash descriptors.`
        );
      }
      if (numFollowing < AVB_HASH_DESC_FIXED_BODY_SIZE) {
        throw new FastbootGuardrailError(
          `Image for '${expectedPartitionName}' contains a truncated AVB hash descriptor.`
        );
      }
      const descImageSizeBig = view.getBigUint64(bodyStart, false);
      const hashAlgorithm = readAsciiCString(bytes, bodyStart + 8, 32);
      const partNameLen = view.getUint32(bodyStart + 40, false);
      const saltLen = view.getUint32(bodyStart + 44, false);
      const digestLen = view.getUint32(bodyStart + 48, false);
      if (AVB_HASH_DESC_FIXED_BODY_SIZE + partNameLen + saltLen + digestLen > numFollowing) {
        throw new FastbootGuardrailError(
          `Image for '${expectedPartitionName}' AVB hash descriptor lengths exceed descriptor bounds.`
        );
      }
      if (hashAlgorithm !== "sha256" || digestLen !== 32) {
        throw new FastbootGuardrailError(
          `Image for '${expectedPartitionName}' uses unsupported AVB hash algorithm '${hashAlgorithm}' (digestLen=${digestLen}; expected sha256/32).`
        );
      }
      const varStart = bodyStart + AVB_HASH_DESC_FIXED_BODY_SIZE;
      const partNameBytes = bytes.subarray(varStart, varStart + partNameLen);
      const salt = bytes.subarray(varStart + partNameLen, varStart + partNameLen + saltLen);
      const digest = bytes.subarray(varStart + partNameLen + saltLen, varStart + partNameLen + saltLen + digestLen);

      let partitionName: string;
      try {
        partitionName = new TextDecoder("utf-8", { fatal: true }).decode(partNameBytes);
      } catch {
        throw new FastbootGuardrailError(
          `Image for '${expectedPartitionName}' AVB hash descriptor contains invalid UTF-8 partition name.`
        );
      }
      if (partitionName !== expectedPartitionName) {
        throw new FastbootGuardrailError(
          `AVB hash footer partition mismatch for '${expectedPartitionName}': footer targets '${partitionName}'.`
        );
      }
      if (descImageSizeBig !== origSizeBig) {
        throw new FastbootGuardrailError(
          `AVB hash descriptor image_size (${descImageSizeBig.toString()}) does not match AVB footer original_image_size (${origSizeBig.toString()}) for '${expectedPartitionName}'.`
        );
      }

      const hasher = new StreamingSha256();
      hasher.update(salt);
      hasher.update(bytes.subarray(0, origSize));
      const actualDigestHex = hasher.digestHex();
      const expectedDigestHex = bytesToHex(digest);
      if (actualDigestHex !== expectedDigestHex) {
        throw new FastbootGuardrailError(
          `AVB hash footer SHA-256 mismatch for '${expectedPartitionName}': computed ${actualDigestHex}, footer declares ${expectedDigestHex}.`
        );
      }

      foundHash = { partitionName, hashAlgorithm, digestHex: actualDigestHex };
    }

    pos = bodyStart + numFollowing;
  }

  if (!foundHash) {
    throw new FastbootGuardrailError(
      `Embedded AVB0 vbmeta in '${expectedPartitionName}' contains no SHA-256 hash descriptor.`
    );
  }

  return {
    originalImageSize: origSize,
    vbmetaOffset: vbOffset,
    vbmetaSize: vbSize,
    partitionName: foundHash.partitionName,
    hashAlgorithm: foundHash.hashAlgorithm,
    digestHex: foundHash.digestHex,
  };
}

/**
 * Strictly validate an Android boot, init_boot, vendor_boot, or dtbo binary image:
 *   - Magic header (`ANDROID!`, `VNDRBOOT`, or big-endian `0xd7b7ab1e`)
 *   - Android boot header version parity with device profile (offset 40 in `ANDROID!`, offset 8 in `VNDRBOOT`)
 *   - Structural header & section bounds
 *   - When `requireAvbHashFooter` is true, full AVB v1.0 footer + embedded `AVB0` SHA-256 hash verification
 */
function validateSingleFdtBlob(bytes: Uint8Array, start: number, end: number): number | null {
  const avail = end - start;
  if (avail < 40 || start < 0 || end > bytes.byteLength) {
    return null;
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset + start, avail);
  const magic = view.getUint32(0, false);
  const totalsize = view.getUint32(4, false);
  const offStruct = view.getUint32(8, false);
  const offStrings = view.getUint32(12, false);
  const offRsv = view.getUint32(16, false);
  const version = view.getUint32(20, false);
  const lastCompVersion = view.getUint32(24, false);
  const sizeStrings = view.getUint32(32, false);
  const sizeStruct = view.getUint32(36, false);

  if (magic !== 0xd00dfeed) return null;
  if (version < 16 || lastCompVersion > version || lastCompVersion > 17) return null;
  const hdrSz = version >= 17 ? 40 : 36;
  if (totalsize < hdrSz || totalsize > avail) return null;
  if ((offRsv & 7) !== 0 || offRsv < hdrSz || offRsv + 16 > totalsize) return null;
  if ((offStruct & 3) !== 0 || offStruct < hdrSz || offStruct >= totalsize) return null;
  if (offStrings < hdrSz || offStrings > totalsize || offStrings + sizeStrings > totalsize) return null;

  let structEnd: number;
  if (version >= 17) {
    if ((sizeStruct & 3) !== 0 || sizeStruct < 4 || offStruct + sizeStruct > totalsize) return null;
    structEnd = offStruct + sizeStruct;
  } else {
    structEnd = offStrings > offStruct ? offStrings : totalsize;
  }

  // Walk mem_rsvmap until (0, 0) terminator.
  let rpos = offRsv;
  let rsvEnd: number | null = null;
  for (let i = 0; i < 4096; i += 1) {
    if (rpos + 16 > totalsize) return null;
    const addrHi = view.getUint32(rpos, false);
    const addrLo = view.getUint32(rpos + 4, false);
    const szHi = view.getUint32(rpos + 8, false);
    const szLo = view.getUint32(rpos + 12, false);
    rpos += 16;
    if (addrHi === 0 && addrLo === 0 && szHi === 0 && szLo === 0) {
      rsvEnd = rpos;
      break;
    }
  }
  if (rsvEnd === null) return null;

  // Ensure mem_rsvmap, structure block, and strings block are pairwise disjoint.
  const ranges: Array<[number, number]> = [
    [offRsv, rsvEnd],
    [offStruct, structEnd],
  ];
  if (sizeStrings > 0) {
    ranges.push([offStrings, offStrings + sizeStrings]);
  }
  ranges.sort((a, b) => a[0] - b[0]);
  for (let i = 1; i < ranges.length; i += 1) {
    if (ranges[i]![0] < ranges[i - 1]![1]) return null;
  }

  // Walk structure block tokens.
  let pos = offStruct;
  const nodeHasChildren: boolean[] = [];
  let sawRoot = false;
  let sawEnd = false;
  const stringsEnd = offStrings + sizeStrings;
  let lastStringsNul = -1;
  for (let p = stringsEnd - 1; p >= offStrings; p -= 1) {
    if (bytes[start + p] === 0) {
      lastStringsNul = p;
      break;
    }
  }
  while (pos + 4 <= structEnd) {
    const tag = view.getUint32(pos, false);
    pos += 4;
    if (tag === 4) {
      continue;
    }
    if (tag === 1) {
      if (sawRoot && nodeHasChildren.length === 0) return null;
      let nul = -1;
      for (let p = pos; p < structEnd; p += 1) {
        if (bytes[start + p] === 0) {
          nul = p;
          break;
        }
      }
      if (nul < 0) return null;
      if (nodeHasChildren.length === 0) {
        if (nul !== pos) return null;
        sawRoot = true;
      } else {
        if (nul === pos) return null;
        nodeHasChildren[nodeHasChildren.length - 1] = true;
      }
      const nameSpan = nul - pos + 1;
      const alignedName = nameSpan + ((4 - (nameSpan % 4)) % 4);
      if (alignedName > structEnd - pos) return null;
      pos += alignedName;
      nodeHasChildren.push(false);
    } else if (tag === 2) {
      if (nodeHasChildren.length === 0) return null;
      nodeHasChildren.pop();
    } else if (tag === 3) {
      if (
        nodeHasChildren.length === 0 ||
        nodeHasChildren[nodeHasChildren.length - 1] ||
        pos + 8 > structEnd
      ) {
        return null;
      }
      const plen = view.getUint32(pos, false);
      const nameoff = view.getUint32(pos + 4, false);
      pos += 8;
      if (
        plen > structEnd - pos ||
        nameoff >= sizeStrings ||
        offStrings + nameoff >= lastStringsNul ||
        bytes[start + offStrings + nameoff] === 0
      ) {
        return null;
      }
      const alignedProp = plen + ((4 - (plen % 4)) % 4);
      if (alignedProp > structEnd - pos) return null;
      pos += alignedProp;
    } else if (tag === 9) {
      if (nodeHasChildren.length !== 0 || !sawRoot) return null;
      sawEnd = true;
      if (version >= 17 && pos !== structEnd) return null;
      break;
    } else {
      return null;
    }
  }
  if (!sawRoot || !sawEnd || nodeHasChildren.length !== 0) return null;
  return totalsize;
}

function isValidFdtBlob(
  bytes: Uint8Array,
  offset: number,
  size: number,
  limit: number,
  allowConcatenated = false
): boolean {
  if (size < 40 || offset < 0 || offset + size > limit || offset + size > bytes.byteLength) {
    return false;
  }
  if (!allowConcatenated) {
    return validateSingleFdtBlob(bytes, offset, offset + size) !== null;
  }
  let pos = offset;
  const end = offset + size;
  let count = 0;
  while (pos < end) {
    let allZero = true;
    for (let p = pos; p < end; p += 1) {
      if (bytes[p] !== 0) {
        allZero = false;
        break;
      }
    }
    if (allZero) break;
    const tsz = validateSingleFdtBlob(bytes, pos, end);
    if (tsz === null) return false;
    count += 1;
    pos += tsz;
  }
  return count > 0;
}

export function assertValidBootImage(
  kind: BootPartitionKind,
  bytes: Uint8Array,
  options: {
    expectedHeaderVersion: number;
    requireAvbHashFooter: boolean;
    livePartitionSize?: number;
    expectRamdisk?: boolean;
    requireDtb?: boolean;
  }
): void {
  if (bytes.byteLength === 0) {
    throw new FastbootGuardrailError(`Refusing empty (0-byte) ${kind} image.`);
  }

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);

  if (kind === "boot" || kind === "init_boot") {
    if (bytes.byteLength < 44 || !hasMagic(bytes, 0, BOOT_MAGIC)) {
      throw new FastbootGuardrailError(
        `Invalid ${kind} image: missing 'ANDROID!' magic header at offset 0.`
      );
    }
    const headerVersion = view.getUint32(40, true);
    const expectedVersion = kind === "init_boot" ? 4 : options.expectedHeaderVersion;
    if (headerVersion !== expectedVersion) {
      throw new FastbootGuardrailError(
        `Invalid ${kind} image: Android boot header version is ${headerVersion}, expected ${expectedVersion}.`
      );
    }

    const payloadSize = options.requireAvbHashFooter
      ? verifyAvbHashFooter(bytes, kind, options.livePartitionSize).originalImageSize
      : bytes.byteLength;

    if (headerVersion >= 3) {
      const expectedHeaderSize = headerVersion === 3 ? 1580 : 1584;
      if (payloadSize < expectedHeaderSize) {
        throw new FastbootGuardrailError(
          `Truncated ${kind} image: size ${payloadSize} bytes is smaller than Header v${headerVersion} size (${expectedHeaderSize} bytes).`
        );
      }
      const kernelSize = view.getUint32(8, true);
      const ramdiskSize = view.getUint32(12, true);
      const headerSize = view.getUint32(20, true);
      if (headerSize !== expectedHeaderSize) {
        throw new FastbootGuardrailError(
          `Invalid ${kind} image: ANDROID! v${headerVersion} header_size is ${headerSize}, expected ${expectedHeaderSize}.`
        );
      }
      if (kind === "boot" && kernelSize <= 0) {
        throw new FastbootGuardrailError(`Invalid boot image: kernel_size is 0.`);
      }
      if (kind === "boot" && options.expectRamdisk === true && ramdiskSize <= 0) {
        throw new FastbootGuardrailError(
          `Invalid boot image: ramdisk_size is 0, but this device has no init_boot partition to supply a generic ramdisk.`
        );
      }
      if (kind === "boot" && options.expectRamdisk === false && ramdiskSize > 0) {
        throw new FastbootGuardrailError(
          `Invalid boot image: ramdisk_size is ${ramdiskSize}, but this device supplies the generic ramdisk via init_boot.`
        );
      }
      if (kind === "init_boot" && (kernelSize !== 0 || ramdiskSize <= 0)) {
        throw new FastbootGuardrailError(
          `Invalid init_boot image: expected kernel_size=0 and ramdisk_size>0 (got kernel_size=${kernelSize}, ramdisk_size=${ramdiskSize}).`
        );
      }
      const sigSize = headerVersion >= 4 ? view.getUint32(1580, true) : 0;
      const kPages = numPages(kernelSize, BOOT_V3_PAGESIZE);
      const rPages = numPages(ramdiskSize, BOOT_V3_PAGESIZE);
      let minSize = expectedHeaderSize;
      if (kernelSize > 0) minSize = Math.max(minSize, BOOT_V3_PAGESIZE + kernelSize);
      if (ramdiskSize > 0) minSize = Math.max(minSize, BOOT_V3_PAGESIZE * (1 + kPages) + ramdiskSize);
      if (sigSize > 0) minSize = Math.max(minSize, BOOT_V3_PAGESIZE * (1 + kPages + rPages) + sigSize);
      if (payloadSize < minSize) {
        throw new FastbootGuardrailError(
          `Truncated ${kind} image: payload is ${payloadSize} bytes, header requires at least ${minSize} bytes.`
        );
      }
    } else {
      const kernelSize = view.getUint32(8, true);
      const ramdiskSize = view.getUint32(16, true);
      const secondSize = view.getUint32(24, true);
      const pageSize = view.getUint32(36, true);
      if (!isValidPageSize(pageSize)) {
        throw new FastbootGuardrailError(`Invalid ${kind} image: invalid page_size ${pageSize}.`);
      }
      const minHeaderSize = headerVersion === 0 ? 1632 : headerVersion === 1 ? 1648 : 1660;
      if (pageSize < minHeaderSize || payloadSize < pageSize) {
        throw new FastbootGuardrailError(
          `Truncated ${kind} image: payload is ${payloadSize} bytes, need at least page_size=${pageSize} (>= ${minHeaderSize}).`
        );
      }
      if (kernelSize <= 0) {
        throw new FastbootGuardrailError(`Invalid boot image: kernel_size is 0.`);
      }
      if (options.expectRamdisk !== false && ramdiskSize <= 0) {
        throw new FastbootGuardrailError(
          `Invalid boot image: Header v${headerVersion} boot image has ramdisk_size=0.`
        );
      }
      let recDtboSize = 0;
      let dtbSize = 0;
      if (headerVersion >= 1) {
        recDtboSize = view.getUint32(1632, true);
        const headerSize = view.getUint32(1644, true);
        if (headerSize !== minHeaderSize) {
          throw new FastbootGuardrailError(
            `Invalid ${kind} image: ANDROID! v${headerVersion} header_size is ${headerSize}, expected ${minHeaderSize}.`
          );
        }
      }
      if (headerVersion === 2) {
        dtbSize = view.getUint32(1648, true);
      }
      const kPages = numPages(kernelSize, pageSize);
      const rPages = numPages(ramdiskSize, pageSize);
      const sPages = numPages(secondSize, pageSize);
      const rdPages = numPages(recDtboSize, pageSize);
      let minSize = pageSize;
      if (kernelSize > 0) minSize = Math.max(minSize, pageSize + kernelSize);
      if (ramdiskSize > 0) minSize = Math.max(minSize, pageSize * (1 + kPages) + ramdiskSize);
      if (secondSize > 0) minSize = Math.max(minSize, pageSize * (1 + kPages + rPages) + secondSize);
      if (recDtboSize > 0) minSize = Math.max(minSize, pageSize * (1 + kPages + rPages + sPages) + recDtboSize);
      if (dtbSize > 0) minSize = Math.max(minSize, pageSize * (1 + kPages + rPages + sPages + rdPages) + dtbSize);
      if (payloadSize < minSize) {
        throw new FastbootGuardrailError(
          `Truncated ${kind} image: payload is ${payloadSize} bytes, header requires at least ${minSize} bytes.`
        );
      }
    }
    return;
  }

  if (kind === "vendor_boot") {
    if (bytes.byteLength < 12 || !hasMagic(bytes, 0, VENDOR_BOOT_MAGIC)) {
      throw new FastbootGuardrailError(
        "Invalid vendor_boot image: missing 'VNDRBOOT' magic header at offset 0."
      );
    }
    const headerVersion = view.getUint32(8, true);
    if (headerVersion !== 3 && headerVersion !== 4) {
      throw new FastbootGuardrailError(
        `Invalid vendor_boot image: unsupported VNDRBOOT header version ${headerVersion} (expected 3 or 4).`
      );
    }
    if (headerVersion !== options.expectedHeaderVersion) {
      throw new FastbootGuardrailError(
        `Invalid vendor_boot image: VNDRBOOT header version is ${headerVersion}, expected ${options.expectedHeaderVersion}.`
      );
    }

    const payloadSize = options.requireAvbHashFooter
      ? verifyAvbHashFooter(bytes, kind, options.livePartitionSize).originalImageSize
      : bytes.byteLength;

    const expectedHeaderSize = headerVersion === 3 ? 2112 : 2128;
    if (payloadSize < expectedHeaderSize) {
      throw new FastbootGuardrailError(
        `Truncated vendor_boot image: size ${payloadSize} bytes is smaller than VNDRBOOT v${headerVersion} header (${expectedHeaderSize} bytes).`
      );
    }
    const pageSize = view.getUint32(12, true);
    if (!isValidPageSize(pageSize)) {
      throw new FastbootGuardrailError(`Invalid vendor_boot image: invalid page_size ${pageSize}.`);
    }
    const vendorRamdiskSize = view.getUint32(24, true);
    const headerSize = view.getUint32(2096, true);
    if (headerSize !== expectedHeaderSize) {
      throw new FastbootGuardrailError(
        `Invalid vendor_boot image: VNDRBOOT v${headerVersion} header_size is ${headerSize}, expected ${expectedHeaderSize}.`
      );
    }
    const dtbSize = view.getUint32(2100, true);
    const hdrPages = numPages(headerSize, pageSize);
    const rdPages = numPages(vendorRamdiskSize, pageSize);
    const dtbPages = numPages(dtbSize, pageSize);
    let minSize = headerSize;
    if (vendorRamdiskSize > 0) minSize = Math.max(minSize, pageSize * hdrPages + vendorRamdiskSize);
    if (dtbSize > 0) minSize = Math.max(minSize, pageSize * (hdrPages + rdPages) + dtbSize);

    let tableOff = 0;
    let entryNum = 0;
    let entrySize = 0;
    if (headerVersion >= 4) {
      const tableSize = view.getUint32(2112, true);
      entryNum = view.getUint32(2116, true);
      entrySize = view.getUint32(2120, true);
      const bootconfigSize = view.getUint32(2124, true);
      if (entryNum > 256) {
        throw new FastbootGuardrailError(
          `Invalid vendor_boot image: excessive vendor ramdisk table entries (${entryNum}).`
        );
      }
      if (entryNum > 0 && (entrySize < 108 || entryNum * entrySize > tableSize)) {
        throw new FastbootGuardrailError(
          `Invalid vendor_boot image: invalid vendor ramdisk table geometry (num=${entryNum}, entry_size=${entrySize}, table_size=${tableSize}).`
        );
      }
      tableOff = pageSize * (hdrPages + rdPages + dtbPages);
      const tablePages = numPages(tableSize, pageSize);
      if (tableSize > 0) minSize = Math.max(minSize, tableOff + tableSize);
      if (bootconfigSize > 0) {
        minSize = Math.max(minSize, pageSize * (hdrPages + rdPages + dtbPages + tablePages) + bootconfigSize);
      }
    }

    if (payloadSize < minSize) {
      throw new FastbootGuardrailError(
        `Truncated vendor_boot image: payload is ${payloadSize} bytes, header requires at least ${minSize} bytes.`
      );
    }
    if (headerVersion >= 4 && entryNum > 0) {
      for (let idx = 0; idx < entryNum; idx += 1) {
        const eOff = tableOff + idx * entrySize;
        const rSize = view.getUint32(eOff, true);
        const rOff = view.getUint32(eOff + 4, true);
        if (rOff + rSize > vendorRamdiskSize) {
          throw new FastbootGuardrailError(
            `Invalid vendor_boot image: vendor ramdisk table entry ${idx} out of bounds (${rOff}+${rSize} > ${vendorRamdiskSize}).`
          );
        }
      }
    }
    const dtbOffset = pageSize * (hdrPages + rdPages);
    if (options.requireDtb && dtbSize <= 0) {
      throw new FastbootGuardrailError(
        "Invalid vendor_boot image: dtb_size is 0 (missing required base FDT DTB)."
      );
    }
    if ((options.requireDtb || dtbSize > 0) && !isValidFdtBlob(bytes, dtbOffset, dtbSize, payloadSize, true)) {
      throw new FastbootGuardrailError(
        "Invalid vendor_boot image: base DTB payload is not a valid FDT (0xd00dfeed)."
      );
    }
    return;
  }

  // kind === "dtbo"
  if (bytes.byteLength < 32 || view.getUint32(0, false) !== DTBO_MAGIC) {
    throw new FastbootGuardrailError(
      "Invalid dtbo image: missing big-endian DTBO table magic (0xd7b7ab1e) at offset 0."
    );
  }

  const payloadSize = options.requireAvbHashFooter
    ? verifyAvbHashFooter(bytes, kind, options.livePartitionSize).originalImageSize
    : bytes.byteLength;

  const dtboTotalSize = view.getUint32(4, false);
  const headerSize = view.getUint32(8, false);
  const entrySize = view.getUint32(12, false);
  const entryCount = view.getUint32(16, false);
  const entriesOffset = view.getUint32(20, false);

  if (headerSize < 32 || dtboTotalSize < headerSize || payloadSize < dtboTotalSize) {
    throw new FastbootGuardrailError(
      `Invalid or truncated dtbo image (payload=${payloadSize}, total_size=${dtboTotalSize}, header_size=${headerSize}).`
    );
  }
  if (entryCount === 0) {
    throw new FastbootGuardrailError(
      "Invalid dtbo image: entry_count is 0 (must contain at least one FDT overlay)."
    );
  }
  if (entryCount > 4096) {
    throw new FastbootGuardrailError(`Invalid dtbo image: excessive entry_count (${entryCount}).`);
  }
  if (entrySize < 32 || entriesOffset < headerSize || entriesOffset + entryCount * entrySize > dtboTotalSize) {
    throw new FastbootGuardrailError(
      `Invalid dtbo table bounds (entries_offset=${entriesOffset}, count=${entryCount}, entry_size=${entrySize}, total=${dtboTotalSize}).`
    );
  }
  const minPayloadOff = entriesOffset + entryCount * entrySize;
  for (let idx = 0; idx < entryCount; idx += 1) {
    const eOff = entriesOffset + idx * entrySize;
    const dtSize = view.getUint32(eOff, false);
    const dtOffset = view.getUint32(eOff + 4, false);
    if (dtSize === 0 || dtOffset < minPayloadOff || dtOffset + dtSize > dtboTotalSize) {
      throw new FastbootGuardrailError(
        `Invalid dtbo image: entry ${idx} payload out of bounds (offset=${dtOffset}, size=${dtSize}, total=${dtboTotalSize}).`
      );
    }
    if (!isValidFdtBlob(bytes, dtOffset, dtSize, dtboTotalSize)) {
      throw new FastbootGuardrailError(
        `Invalid dtbo image: entry ${idx} payload is not a valid FDT overlay (0xd00dfeed).`
      );
    }
  }
}

export interface BootImageSetPayloads {
  bootImg: Uint8Array;
  initBootImg?: Uint8Array;
  vendorBootImg?: Uint8Array;
  dtboImg?: Uint8Array;
}

/**
 * Validate a complete boot image set against the target device profile's required partitions,
 * header version, static partition limits, optional live device partition sizes, and AVB v1.0
 * hash footers (when `device.avbHashFooter` is true).
 */
export function assertValidBootImageSet(
  device: Pick<
    DeviceProfile,
    "codename" | "bootHeaderVersion" | "hasInitBoot" | "hasVendorBoot" | "hasDtbo" | "avbHashFooter" | "partitionLimits"
  >,
  images: BootImageSetPayloads,
  options?: {
    slot?: SlotName;
    livePartitionSizes?: Partial<Record<string, number>>;
  }
): void {
  const checks: Array<{ kind: BootPartitionKind; bytes: Uint8Array | undefined; required: boolean }> = [
    { kind: "boot", bytes: images.bootImg, required: true },
    { kind: "init_boot", bytes: images.initBootImg, required: device.hasInitBoot },
    { kind: "vendor_boot", bytes: images.vendorBootImg, required: device.hasVendorBoot },
    { kind: "dtbo", bytes: images.dtboImg, required: device.hasDtbo },
  ];

  if (device.hasInitBoot && device.bootHeaderVersion !== 4) {
    throw new FastbootGuardrailError(
      `Invalid device profile '${device.codename}': init_boot requires Android boot header version 4 (got ${device.bootHeaderVersion}).`
    );
  }

  for (const item of checks) {
    if (item.required && !item.bytes) {
      throw new FastbootGuardrailError(
        `Missing required ${item.kind}.img for device '${device.codename}'.`
      );
    }
    if (!item.required && item.bytes) {
      throw new FastbootGuardrailError(
        `Unexpected ${item.kind}.img supplied for device '${device.codename}' (profile does not use '${item.kind}').`
      );
    }
    if (!item.bytes) continue;

    const staticCap = device.partitionLimits[item.kind];
    if (item.bytes.byteLength > staticCap) {
      throw new FastbootGuardrailError(
        `Image for '${item.kind}' (${item.bytes.byteLength} bytes) exceeds device.env partition limit (${staticCap} bytes).`
      );
    }

    let livePartitionSize: number | undefined;
    if (options?.slot && options.livePartitionSizes) {
      const partName = `${item.kind}_${options.slot}`;
      const reported = options.livePartitionSizes[partName];
      if (reported === undefined || !Number.isSafeInteger(reported) || reported <= 0) {
        throw new FastbootGuardrailError(
          `Target partition '${partName}' was not reported by the connected device (missing live partition-size:${partName}).`
        );
      }
      livePartitionSize = reported;
    }

    assertValidBootImage(item.kind, item.bytes, {
      expectedHeaderVersion: device.bootHeaderVersion,
      requireAvbHashFooter: device.avbHashFooter,
      livePartitionSize,
      expectRamdisk: item.kind === "boot" ? !device.hasInitBoot : undefined,
      requireDtb: item.kind === "vendor_boot" ? true : undefined,
    });

    if (livePartitionSize !== undefined && item.bytes.byteLength > livePartitionSize) {
      throw new FastbootGuardrailError(
        `Image for '${item.kind}_${options?.slot}' (${item.bytes.byteLength} bytes) exceeds live partition size (${livePartitionSize} bytes).`
      );
    }
  }
}
