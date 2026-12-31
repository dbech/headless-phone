import { describe, expect, it, vi } from "vitest";
import { extractAndVerifyBootBundleTar } from "../src/archive/boot-bundle";
import { StreamingTarExtractor } from "../src/archive/tar";
import { assertSha256Match, parseSha256Sums, sha256Hex, StreamingSha256 } from "../src/crypto/sha256";
import type { DevicePartitionLimits } from "../src/types/devices";
import { ImagePipelineClient } from "../src/workers/client";
import {
  BLOCK_DONT_CARE,
  BLOCK_SIZE,
  BLOCK_ZERO_FILL,
  CHUNK_TYPE_CRC32,
  CHUNK_TYPE_DONT_CARE,
  CHUNK_TYPE_FILL,
  CHUNK_TYPE_RAW,
  MemoryBackingStore,
  SPARSE_CHUNK_HDR_SIZE,
  SPARSE_FILE_HDR_SIZE,
  SPARSE_MAGIC,
  SparseBlockStore,
  StreamingSparseDecoder,
  ingestRawExt4Chunks,
} from "../src/storage/sparse-store";

/**
 * Simulate an Android bootloader applying a sequence of sparse images on top of a
 * prefilled partition (e.g., filled with 0xAA representing stale Android data).
 */
function applySparseImageToPartition(sparseBytes: Uint8Array, partition: Uint8Array): void {
  const view = new DataView(sparseBytes.buffer, sparseBytes.byteOffset, sparseBytes.byteLength);
  expect(view.getUint32(0, true)).toBe(SPARSE_MAGIC);
  const fileHdrSz = view.getUint16(8, true);
  const chunkHdrSz = view.getUint16(10, true);
  const blkSz = view.getUint32(12, true);
  const totalBlks = view.getUint32(16, true);
  const totalChunks = view.getUint32(20, true);

  expect(blkSz).toBe(BLOCK_SIZE);
  expect(totalBlks * blkSz).toBe(partition.byteLength);

  let pos = fileHdrSz;
  let curBlk = 0;

  for (let i = 0; i < totalChunks; i += 1) {
    const type = view.getUint16(pos, true);
    const blocks = view.getUint32(pos + 4, true);
    const totalSz = view.getUint32(pos + 8, true);
    const payloadStart = pos + chunkHdrSz;
    const payloadLen = totalSz - chunkHdrSz;

    if (type === CHUNK_TYPE_RAW) {
      expect(payloadLen).toBe(blocks * blkSz);
      partition.set(sparseBytes.subarray(payloadStart, payloadStart + payloadLen), curBlk * blkSz);
    } else if (type === CHUNK_TYPE_FILL) {
      expect(payloadLen).toBe(4);
      const fillVal = view.getUint32(payloadStart, true);
      const blockFill = new Uint8Array(blkSz);
      new Uint32Array(blockFill.buffer).fill(fillVal);
      for (let b = 0; b < blocks; b += 1) {
        partition.set(blockFill, (curBlk + b) * blkSz);
      }
    } else if (type === CHUNK_TYPE_DONT_CARE) {
      expect(payloadLen).toBe(0);
      // Bootloader skips DONT_CARE blocks, leaving existing partition bytes untouched!
    } else {
      throw new Error(`Unexpected chunk type 0x${type.toString(16)}`);
    }

    curBlk += blocks;
    pos += totalSz;
  }

  expect(curBlk).toBe(totalBlks);
  expect(pos).toBe(sparseBytes.byteLength);
}

function makeTarBuffer(entries: Array<{ name: string; data: Uint8Array }>): Uint8Array {
  const parts: Uint8Array[] = [];
  for (const e of entries) {
    const hdr = new Uint8Array(512);
    hdr.set(new TextEncoder().encode(e.name), 0);
    hdr.set(new TextEncoder().encode("0000644\0"), 100);
    hdr.set(new TextEncoder().encode("0000000\0"), 108);
    hdr.set(new TextEncoder().encode("0000000\0"), 116);
    hdr.set(new TextEncoder().encode(e.data.byteLength.toString(8).padStart(11, "0") + "\0"), 124);
    hdr.set(new TextEncoder().encode("00000000000\0"), 136);
    hdr.fill(0x20, 148, 156);
    hdr[156] = 0x30; // '0' regular file
    hdr.set(new TextEncoder().encode("ustar\0"), 257);
    hdr.set(new TextEncoder().encode("00"), 263);

    let sum = 0;
    for (let i = 0; i < 512; i += 1) sum += hdr[i]!;
    hdr.set(new TextEncoder().encode(sum.toString(8).padStart(6, "0") + "\0 "), 148);

    parts.push(hdr);
    parts.push(e.data);
    const pad = (512 - (e.data.byteLength % 512)) % 512;
    if (pad > 0) parts.push(new Uint8Array(pad));
  }
  parts.push(new Uint8Array(1024)); // 2 zero trailer blocks

  const total = parts.reduce((s, p) => s + p.byteLength, 0);
  const out = new Uint8Array(total);
  let off = 0;
  for (const p of parts) {
    out.set(p, off);
    off += p.byteLength;
  }
  return out;
}

describe("SHA-256 streaming & SHA256SUMS.txt", () => {
  it("matches single-shot sha256 across arbitrary chunk splits and detects tampering", () => {
    const payload = new Uint8Array(50_000);
    for (let i = 0; i < payload.length; i += 1) payload[i] = (i * 31) & 0xff;

    const streaming = new StreamingSha256();
    streaming.update(payload.subarray(0, 777));
    streaming.update(payload.subarray(777, 19_123));
    streaming.update(payload.subarray(19_123));

    const expected = sha256Hex(payload);
    expect(streaming.digestHex()).toBe(expected);

    const parsed = parseSha256Sums(`${expected}  ./boot.img\n`);
    expect(parsed.get("boot.img")).toBe(expected);
    expect(() => assertSha256Match("boot.img", "0".repeat(64), expected)).toThrow(/SHA-256 verification failed/);
  });
});

describe("Streaming tar parser", () => {
  it("extracts wanted files, skips unwanted files, and enforces byte caps", () => {
    const boot = new Uint8Array([1, 2, 3, 4, 5]);
    const bigMod = new Uint8Array(4096).fill(0x99);
    const tar = makeTarBuffer([
      { name: "./modules-6.1.tar.zst", data: bigMod },
      { name: "./boot.img", data: boot },
    ]);

    const extractor = new StreamingTarExtractor({
      wantedFiles: new Map([["boot.img", 1024]]),
    });
    // Push in odd-sized slices
    for (let i = 0; i < tar.byteLength; i += 137) {
      extractor.push(tar.subarray(i, Math.min(tar.byteLength, i + 137)));
    }
    const res = extractor.finish();
    expect(res.get("boot.img")).toEqual(boot);
    expect(res.has("modules-6.1.tar.zst")).toBe(false);

    // Enforce size cap
    const strict = new StreamingTarExtractor({ wantedFiles: new Map([["boot.img", 3]]) });
    expect(() => strict.push(tar)).toThrow(/exceeds partition\/safety limit/);
  });

  it("extracts, inner-SHA256-verifies, and transfers 5-partition rango bundles with vendor_kernel_boot.img + init_boot.img", () => {
    const boot = new Uint8Array([0x10, 0x11, 0x12, 0x13]);
    const initBoot = new Uint8Array([0x20, 0x21, 0x22, 0x23]);
    const vendorBoot = new Uint8Array([0x30, 0x31, 0x32, 0x33]);
    const vendorKernelBoot = new Uint8Array([0x40, 0x41, 0x42, 0x43, 0x44]);
    const dtbo = new Uint8Array([0x50, 0x51]);

    const sumsText = [
      `${sha256Hex(boot)}  boot.img`,
      `${sha256Hex(initBoot)}  init_boot.img`,
      `${sha256Hex(vendorBoot)}  vendor_boot.img`,
      `${sha256Hex(vendorKernelBoot)}  vendor_kernel_boot.img`,
      `${sha256Hex(dtbo)}  dtbo.img`,
    ].join("\n") + "\n";

    const tar = makeTarBuffer([
      { name: "./boot.img", data: boot },
      { name: "./init_boot.img", data: initBoot },
      { name: "./vendor_boot.img", data: vendorBoot },
      { name: "./vendor_kernel_boot.img", data: vendorKernelBoot },
      { name: "./dtbo.img", data: dtbo },
      { name: "./SHA256SUMS.txt", data: new TextEncoder().encode(sumsText) },
      { name: "./boot-manifest.json", data: new TextEncoder().encode('{"device":"rango"}\n') },
      { name: "./build-info.txt", data: new TextEncoder().encode("DEVICE=rango\nKERNEL_BACKEND=grapheneos-6.18\n") },
    ]);

    const limits: DevicePartitionLimits = {
      boot: 64 * 1024 * 1024,
      init_boot: 8 * 1024 * 1024,
      vendor_boot: 64 * 1024 * 1024,
      vendor_kernel_boot: 64 * 1024 * 1024,
      dtbo: 16 * 1024 * 1024,
    };

    const { result, transferables } = extractAndVerifyBootBundleTar(tar, limits, {
      expectedDevice: "rango",
      requireInitBoot: true,
      requireVendorBoot: true,
      requireVendorKernelBoot: true,
      requireDtbo: true,
    });

    expect(result.innerVerified).toBe(true);
    expect(result.bootImg).toEqual(boot);
    expect(result.initBootImg).toEqual(initBoot);
    expect(result.vendorBootImg).toEqual(vendorBoot);
    expect(result.vendorKernelBootImg).toEqual(vendorKernelBoot);
    expect(result.dtboImg).toEqual(dtbo);
    expect(result.innerSha256["vendor_kernel_boot.img"]).toBe(sha256Hex(vendorKernelBoot));
    expect(result.innerSha256["init_boot.img"]).toBe(sha256Hex(initBoot));
    expect(transferables).toHaveLength(5);
    expect(transferables).toContain(result.vendorKernelBootImg!.buffer);
    expect(transferables).toContain(result.initBootImg!.buffer);

    // Rejects mismatched expectedDevice
    expect(() =>
      extractAndVerifyBootBundleTar(tar, limits, {
        expectedDevice: "raven",
        requireInitBoot: false,
        requireVendorBoot: true,
        requireVendorKernelBoot: false,
        requireDtbo: true,
      })
    ).toThrow(/targets 'rango', expected 'raven'/);

    // Enforces partitionLimits.vendor_kernel_boot cap
    expect(() =>
      extractAndVerifyBootBundleTar(
        tar,
        { ...limits, vendor_kernel_boot: 4 },
        {
          expectedDevice: "rango",
          requireInitBoot: true,
          requireVendorBoot: true,
          requireVendorKernelBoot: true,
          requireDtbo: true,
        }
      )
    ).toThrow(/vendor_kernel_boot\.img.*exceeds partition\/safety limit/);
  });

  it("fails closed when required vendor_kernel_boot.img is missing or fails inner SHA-256 verification", () => {
    const boot = new Uint8Array([1, 2, 3, 4]);
    const initBoot = new Uint8Array([5, 6, 7, 8]);
    const vendorBoot = new Uint8Array([9, 10, 11, 12]);
    const dtbo = new Uint8Array([13, 14]);
    const limits: DevicePartitionLimits = {
      boot: 1024,
      init_boot: 1024,
      vendor_boot: 1024,
      vendor_kernel_boot: 1024,
      dtbo: 1024,
    };

    // Missing vendor_kernel_boot.img when required -> fails closed
    const missingVkbTar = makeTarBuffer([
      { name: "boot.img", data: boot },
      { name: "init_boot.img", data: initBoot },
      { name: "vendor_boot.img", data: vendorBoot },
      { name: "dtbo.img", data: dtbo },
    ]);
    expect(() =>
      extractAndVerifyBootBundleTar(missingVkbTar, limits, {
        requireInitBoot: true,
        requireVendorBoot: true,
        requireVendorKernelBoot: true,
        requireDtbo: true,
      })
    ).toThrow(/missing required image\(s\): vendor_kernel_boot\.img/i);

    // Tampered vendor_kernel_boot.img against SHA256SUMS.txt -> fails closed
    const vkbGood = new Uint8Array([0xaa, 0xbb, 0xcc]);
    const vkbBad = new Uint8Array([0xaa, 0xbb, 0xcd]);
    const badSums = [
      `${sha256Hex(boot)}  boot.img`,
      `${sha256Hex(initBoot)}  init_boot.img`,
      `${sha256Hex(vendorBoot)}  vendor_boot.img`,
      `${sha256Hex(vkbGood)}  vendor_kernel_boot.img`,
      `${sha256Hex(dtbo)}  dtbo.img`,
    ].join("\n") + "\n";
    const tamperedTar = makeTarBuffer([
      { name: "boot.img", data: boot },
      { name: "init_boot.img", data: initBoot },
      { name: "vendor_boot.img", data: vendorBoot },
      { name: "vendor_kernel_boot.img", data: vkbBad },
      { name: "dtbo.img", data: dtbo },
      { name: "SHA256SUMS.txt", data: new TextEncoder().encode(badSums) },
    ]);
    expect(() =>
      extractAndVerifyBootBundleTar(tamperedTar, limits, {
        requireInitBoot: true,
        requireVendorBoot: true,
        requireVendorKernelBoot: true,
        requireDtbo: true,
      })
    ).toThrow(/SHA-256 verification failed.*vendor_kernel_boot\.img/);

    // Missing vendor_kernel_boot.img entry in SHA256SUMS.txt -> fails closed
    const incompleteSums = [
      `${sha256Hex(boot)}  boot.img`,
      `${sha256Hex(initBoot)}  init_boot.img`,
      `${sha256Hex(vendorBoot)}  vendor_boot.img`,
      `${sha256Hex(dtbo)}  dtbo.img`,
    ].join("\n") + "\n";
    const missingSumTar = makeTarBuffer([
      { name: "boot.img", data: boot },
      { name: "init_boot.img", data: initBoot },
      { name: "vendor_boot.img", data: vendorBoot },
      { name: "vendor_kernel_boot.img", data: vkbGood },
      { name: "dtbo.img", data: dtbo },
      { name: "SHA256SUMS.txt", data: new TextEncoder().encode(incompleteSums) },
    ]);
    expect(() =>
      extractAndVerifyBootBundleTar(missingSumTar, limits, {
        requireInitBoot: true,
        requireVendorBoot: true,
        requireVendorKernelBoot: true,
        requireDtbo: true,
      })
    ).toThrow(/Inner SHA256SUMS\.txt is missing an entry for vendor_kernel_boot\.img/);

    // Local boot bundle missing SHA256SUMS.txt completely (outerVerified falsy) -> preserves legacy
    // local archive compatibility, flagging innerVerified=false so InstallStep logs a warning
    // while device/binary/DTB validation still runs.
    const noSumsTar = makeTarBuffer([
      { name: "boot.img", data: boot },
      { name: "init_boot.img", data: initBoot },
      { name: "vendor_boot.img", data: vendorBoot },
      { name: "vendor_kernel_boot.img", data: vkbGood },
      { name: "dtbo.img", data: dtbo },
    ]);
    const localUnverifiedRes = extractAndVerifyBootBundleTar(noSumsTar, limits, {
      requireInitBoot: true,
      requireVendorBoot: true,
      requireVendorKernelBoot: true,
      requireDtbo: true,
    });
    expect(localUnverifiedRes.result.outerVerified).toBe(false);
    expect(localUnverifiedRes.result.innerVerified).toBe(false);
    expect(localUnverifiedRes.result.vendorKernelBootImg).toEqual(vkbGood);

    // Release bundle with verified outer SHA-256 still succeeds when inner SHA256SUMS.txt is absent
    const outerVerifiedRes = extractAndVerifyBootBundleTar(noSumsTar, limits, {
      requireInitBoot: true,
      requireVendorBoot: true,
      requireVendorKernelBoot: true,
      requireDtbo: true,
      outerSha256: "a".repeat(64),
      outerVerified: true,
    });
    expect(outerVerifiedRes.result.outerVerified).toBe(true);
    expect(outerVerifiedRes.result.innerVerified).toBe(false);
    expect(outerVerifiedRes.result.vendorKernelBootImg).toEqual(vkbGood);
  });

  it("preserves 3-partition raven extraction and allows omitting optional vendor_boot/dtbo when disabled", () => {
    const boot = new Uint8Array([1, 2, 3, 4]);
    const vendorBoot = new Uint8Array([5, 6, 7, 8]);
    const dtbo = new Uint8Array([9, 10]);
    const limits: DevicePartitionLimits = {
      boot: 1024,
      init_boot: 1024,
      vendor_boot: 1024,
      vendor_kernel_boot: 1024,
      dtbo: 1024,
    };

    // 3-partition raven bundle succeeds without init_boot / vendor_kernel_boot
    const ravenSums = [
      `${sha256Hex(boot)}  boot.img`,
      `${sha256Hex(vendorBoot)}  vendor_boot.img`,
      `${sha256Hex(dtbo)}  dtbo.img`,
    ].join("\n") + "\n";
    const ravenTar = makeTarBuffer([
      { name: "boot.img", data: boot },
      { name: "vendor_boot.img", data: vendorBoot },
      { name: "dtbo.img", data: dtbo },
      { name: "SHA256SUMS.txt", data: new TextEncoder().encode(ravenSums) },
      { name: "boot-manifest.json", data: new TextEncoder().encode('{"device":"raven"}\n') },
    ]);
    const ravenRes = extractAndVerifyBootBundleTar(ravenTar, limits, {
      expectedDevice: "raven",
      requireInitBoot: false,
      requireVendorBoot: true,
      requireVendorKernelBoot: false,
      requireDtbo: true,
    });
    expect(ravenRes.result.innerVerified).toBe(true);
    expect(ravenRes.result.bootImg).toEqual(boot);
    expect(ravenRes.result.vendorBootImg).toEqual(vendorBoot);
    expect(ravenRes.result.dtboImg).toEqual(dtbo);
    expect(ravenRes.result.initBootImg).toBeUndefined();
    expect(ravenRes.result.vendorKernelBootImg).toBeUndefined();
    expect(ravenRes.transferables).toHaveLength(3);

    // Optional vendor_boot + dtbo disabled -> boot-only bundle succeeds
    const bootOnlySums = `${sha256Hex(boot)}  boot.img\n`;
    const bootOnlyTar = makeTarBuffer([
      { name: "boot.img", data: boot },
      { name: "SHA256SUMS.txt", data: new TextEncoder().encode(bootOnlySums) },
    ]);
    const bootOnlyRes = extractAndVerifyBootBundleTar(bootOnlyTar, limits, {
      requireInitBoot: false,
      requireVendorBoot: false,
      requireVendorKernelBoot: false,
      requireDtbo: false,
    });
    expect(bootOnlyRes.result.innerVerified).toBe(true);
    expect(bootOnlyRes.result.bootImg).toEqual(boot);
    expect(bootOnlyRes.result.vendorBootImg).toBeUndefined();
    expect(bootOnlyRes.result.dtboImg).toBeUndefined();
    expect(bootOnlyRes.transferables).toHaveLength(1);
  });
});

describe("SparseBlockStore byte I/O & AOSP full-partition resparse", () => {
  it("handles partial-block read/write at offset 1024 (libext2fs superblock path) and preserves explicit zero writes", () => {
    const backing = new MemoryBackingStore();
    const store = new SparseBlockStore(16, backing);

    // Block 0 initially DONT_CARE (-1)
    expect(store.getBlockState(0)).toBe(BLOCK_DONT_CARE);

    // Write 1024 bytes at byte offset 1024 (middle of block 0)
    const sb = new Uint8Array(1024);
    sb[56] = 0x53;
    sb[57] = 0xef; // ext4 magic
    store.writeBytes(1024n, sb);

    const readBack = new Uint8Array(1024);
    store.readBytes(1024n, readBack);
    expect(readBack).toEqual(sb);

    // Writing an explicit all-zero block marks BLOCK_ZERO_FILL (-2), NOT BLOCK_DONT_CARE (-1)
    store.writeBytes(BigInt(2 * BLOCK_SIZE), new Uint8Array(BLOCK_SIZE));
    expect(store.getBlockState(2)).toBe(BLOCK_ZERO_FILL);
    expect(store.getBlockState(3)).toBe(BLOCK_DONT_CARE);
    store.close();
  });

  it("resplits sparse images <= maxDownloadSize with leading/trailing DONT_CARE and overwrites prefilled 0xAA on explicit ZERO_FILL", () => {
    const totalBlocks = 12;
    const backing = new MemoryBackingStore();
    const store = new SparseBlockStore(totalBlocks, backing);

    // Layout:
    //   blocks 0..1: DONT_CARE (untouched -> 0xAA stays 0xAA on partition)
    //   block 2: RAW pattern 0x11
    //   block 3: explicit ZERO_FILL (0x00 -> MUST overwrite 0xAA with 0x00!)
    //   blocks 4..6: RAW patterns 0x44, 0x55, 0x66
    //   block 7: DONT_CARE (untouched -> 0xAA stays 0xAA)
    //   blocks 8..10: RAW patterns 0x88, 0x99, 0xBB
    //   block 11: DONT_CARE (trailing -> 0xAA stays 0xAA)
    const mkBlk = (byte: number) => new Uint8Array(BLOCK_SIZE).fill(byte);
    store.writeFullBlock(2, mkBlk(0x11));
    store.writeFullBlock(3, mkBlk(0x00)); // becomes BLOCK_ZERO_FILL
    store.writeFullBlock(4, mkBlk(0x44));
    store.writeFullBlock(5, mkBlk(0x55));
    store.writeFullBlock(6, mkBlk(0x66));
    store.writeFullBlock(8, mkBlk(0x88));
    store.writeFullBlock(9, mkBlk(0x99));
    store.writeFullBlock(10, mkBlk(0xbb));

    // Tight maxDownloadSize = 10 KiB (forces splitting into multiple pieces, max ~2 RAW blocks per piece)
    const tightLimit = 10 * 1024;
    const plan = store.buildResparsePlan(tightLimit);
    expect(plan.length).toBeGreaterThan(2);

    // Prefill simulated target partition with 0xAA (stale Android data)
    const partition = new Uint8Array(totalBlocks * BLOCK_SIZE).fill(0xaa);

    for (const piece of plan) {
      expect(piece.encodedByteSize).toBeLessThanOrEqual(tightLimit);
      expect(piece.totalBlocks).toBe(totalBlocks);

      const slices = Array.from(store.iteratePieceSlices(piece, 1500));
      const fullPiece = new Uint8Array(piece.encodedByteSize);
      let off = 0;
      for (const s of slices) {
        fullPiece.set(s, off);
        off += s.byteLength;
      }
      expect(off).toBe(piece.encodedByteSize);

      // Verify piece also parses cleanly through StreamingSparseDecoder
      const checkDec = new StreamingSparseDecoder((tb) => new SparseBlockStore(tb, new MemoryBackingStore()));
      checkDec.push(fullPiece);
      const { store: checkStore } = checkDec.finish();
      checkStore.close();

      applySparseImageToPartition(fullPiece, partition);
    }

    const blk = (idx: number) => partition.subarray(idx * BLOCK_SIZE, (idx + 1) * BLOCK_SIZE);
    // DONT_CARE blocks preserved stale 0xAA
    expect(blk(0)[0]).toBe(0xaa);
    expect(blk(1)[0]).toBe(0xaa);
    expect(blk(7)[0]).toBe(0xaa);
    expect(blk(11)[0]).toBe(0xaa);
    // Explicit ZERO_FILL actively overwrote stale 0xAA -> 0x00!
    expect(blk(3).every((b) => b === 0x00)).toBe(true);
    // All RAW blocks landed at exact offsets!
    expect(blk(2)[0]).toBe(0x11);
    expect(blk(4)[0]).toBe(0x44);
    expect(blk(5)[0]).toBe(0x55);
    expect(blk(6)[0]).toBe(0x66);
    expect(blk(8)[0]).toBe(0x88);
    expect(blk(9)[0]).toBe(0x99);
    expect(blk(10)[0]).toBe(0xbb);

    store.close();
  });

  it("ingests raw .ext4 marking zero blocks as ZERO_FILL so stale flash bytes are wiped", () => {
    const raw = new Uint8Array(4 * BLOCK_SIZE);
    raw.fill(0x77, 0, BLOCK_SIZE);
    // Block 1..3 are zeros
    const store = ingestRawExt4Chunks(raw.byteLength, new MemoryBackingStore(), [raw]);
    expect(store.getBlockState(0)).toBeGreaterThanOrEqual(0);
    expect(store.getBlockState(1)).toBe(BLOCK_ZERO_FILL);
    expect(store.getBlockState(2)).toBe(BLOCK_ZERO_FILL);
    expect(store.getBlockState(3)).toBe(BLOCK_ZERO_FILL);

    const plan = store.buildResparsePlan(64 * 1024);
    expect(plan.length).toBe(1);
    const bytes = new Uint8Array(plan[0]!.encodedByteSize);
    let off = 0;
    for (const s of store.iteratePieceSlices(plan[0]!)) {
      bytes.set(s, off);
      off += s.byteLength;
    }

    const partition = new Uint8Array(4 * BLOCK_SIZE).fill(0xee);
    applySparseImageToPartition(bytes, partition);
    expect(partition[0]).toBe(0x77);
    expect(partition.subarray(BLOCK_SIZE).every((b) => b === 0)).toBe(true);
    store.close();
  });

  it("rejects sparse header overflow and trailing garbage", () => {
    const bad = new Uint8Array(SPARSE_FILE_HDR_SIZE + SPARSE_CHUNK_HDR_SIZE);
    const v = new DataView(bad.buffer);
    v.setUint32(0, SPARSE_MAGIC, true);
    v.setUint16(4, 1, true);
    v.setUint16(8, SPARSE_FILE_HDR_SIZE, true);
    v.setUint16(10, SPARSE_CHUNK_HDR_SIZE, true);
    v.setUint32(12, BLOCK_SIZE, true);
    v.setUint32(16, 4, true); // total_blks = 4
    v.setUint32(20, 1, true); // total_chunks = 1
    // Chunk declares 8 blocks > total_blks (4)
    v.setUint16(28, CHUNK_TYPE_DONT_CARE, true);
    v.setUint32(32, 8, true);
    v.setUint32(36, SPARSE_CHUNK_HDR_SIZE, true);

    const dec = new StreamingSparseDecoder((tb) => new SparseBlockStore(tb, new MemoryBackingStore()));
    expect(() => dec.push(bad)).toThrow(/overflows total_blks/);
  });

  it("rejects mismatched CHUNK_TYPE_CRC32 even when file header image_checksum is 0", () => {
    const img = new Uint8Array(SPARSE_FILE_HDR_SIZE + SPARSE_CHUNK_HDR_SIZE + SPARSE_CHUNK_HDR_SIZE + 4);
    const v = new DataView(img.buffer);
    v.setUint32(0, SPARSE_MAGIC, true);
    v.setUint16(4, 1, true);
    v.setUint16(8, SPARSE_FILE_HDR_SIZE, true);
    v.setUint16(10, SPARSE_CHUNK_HDR_SIZE, true);
    v.setUint32(12, BLOCK_SIZE, true);
    v.setUint32(16, 1, true); // 1 block
    v.setUint32(20, 2, true); // DONT_CARE + CRC32
    v.setUint32(24, 0, true); // header image_checksum = 0
    // Chunk 1: DONT_CARE 1 block
    v.setUint16(28, CHUNK_TYPE_DONT_CARE, true);
    v.setUint32(32, 1, true);
    v.setUint32(36, SPARSE_CHUNK_HDR_SIZE, true);
    // Chunk 2: CHUNK_TYPE_CRC32 with bogus CRC 0xdeadbeef
    v.setUint16(40, CHUNK_TYPE_CRC32, true);
    v.setUint32(44, 0, true);
    v.setUint32(48, SPARSE_CHUNK_HDR_SIZE + 4, true);
    v.setUint32(52, 0xdeadbeef, true);

    const dec = new StreamingSparseDecoder((tb) => new SparseBlockStore(tb, new MemoryBackingStore()));
    expect(() => dec.push(img)).toThrow(/CHUNK_TYPE_CRC32 mismatch/);
  });

  it("recycles physical backing slots when overwriting an allocated block with zeros (BUG237)", () => {
    const backing = new MemoryBackingStore();
    const writeAtSpy = vi.spyOn(backing, "writeAt");
    const store = new SparseBlockStore(8, backing);

    const blkA = new Uint8Array(BLOCK_SIZE).fill(0xaa);
    const blkB = new Uint8Array(BLOCK_SIZE).fill(0xbb);
    const zeros = new Uint8Array(BLOCK_SIZE);

    store.writeFullBlock(0, blkA);
    const slot0 = store.getBlockState(0);
    expect(slot0).toBe(0);
    expect(store.getStats().allocatedBlocks).toBe(1);
    expect(writeAtSpy).toHaveBeenCalledTimes(1);
    expect(writeAtSpy).toHaveBeenLastCalledWith(0, blkA);

    // Overwriting block 0 with all zeros marks BLOCK_ZERO_FILL without dead backing I/O and frees slot 0
    store.writeFullBlock(0, zeros);
    expect(store.getBlockState(0)).toBe(BLOCK_ZERO_FILL);
    expect(store.getStats().allocatedBlocks).toBe(0);
    expect(writeAtSpy).toHaveBeenCalledTimes(1);

    // Writing a new non-zero block reuses freed slot 0 at offset 0 instead of leaking backing storage
    store.writeFullBlock(3, blkB);
    expect(store.getBlockState(3)).toBe(slot0);
    expect(store.getStats().allocatedBlocks).toBe(1);
    expect(writeAtSpy).toHaveBeenCalledTimes(2);
    expect(writeAtSpy).toHaveBeenLastCalledWith(0, blkB);

    const readZero = new Uint8Array(BLOCK_SIZE).fill(0xff);
    store.readBytes(0n, readZero);
    expect(readZero.every((b) => b === 0)).toBe(true);

    const readB = new Uint8Array(BLOCK_SIZE);
    store.readBytes(BigInt(3 * BLOCK_SIZE), readB);
    expect(readB).toEqual(blkB);
    store.close();
  });

  it("leaves blockMap, allocatedSlots, and freeSlots untouched when backing.writeAt throws", () => {
    const backing = new MemoryBackingStore();
    const store = new SparseBlockStore(8, backing);
    const blkA = new Uint8Array(BLOCK_SIZE).fill(0xaa);
    const blkB = new Uint8Array(BLOCK_SIZE).fill(0xbb);
    const zeros = new Uint8Array(BLOCK_SIZE);

    // 1. Fresh allocation path (freeSlots empty): throwing writeAt leaves block DONT_CARE and does not leak slot 0.
    const writeSpy = vi.spyOn(backing, "writeAt");
    writeSpy.mockImplementationOnce(() => {
      throw new DOMException("Simulated quota error", "QuotaExceededError");
    });
    expect(() => store.writeFullBlock(1, blkA)).toThrow(/Simulated quota error/);
    expect(store.getBlockState(1)).toBe(BLOCK_DONT_CARE);
    expect(store.getStats().allocatedBlocks).toBe(0);

    // Subsequent successful write must allocate slot 0 (not 1), proving allocatedSlots was untouched.
    store.writeFullBlock(1, blkA);
    expect(store.getBlockState(1)).toBe(0);
    expect(store.getStats().allocatedBlocks).toBe(1);

    // 2. Recycled free-slot path: free slot 0 by zeroing block 1, then fail writing block 2.
    store.writeFullBlock(1, zeros);
    expect(store.getBlockState(1)).toBe(BLOCK_ZERO_FILL);
    expect(store.getStats().allocatedBlocks).toBe(0);

    writeSpy.mockImplementationOnce(() => {
      throw new DOMException("Simulated quota error on free slot", "QuotaExceededError");
    });
    expect(() => store.writeFullBlock(2, blkB)).toThrow(/Simulated quota error on free slot/);
    expect(store.getBlockState(2)).toBe(BLOCK_DONT_CARE);
    expect(store.getStats().allocatedBlocks).toBe(0);

    // Subsequent successful write must still pop and reuse slot 0 from freeSlots (not allocate slot 1).
    store.writeFullBlock(2, blkB);
    expect(store.getBlockState(2)).toBe(0);
    expect(store.getStats().allocatedBlocks).toBe(1);
    const verifyB = new Uint8Array(BLOCK_SIZE);
    store.readFullBlock(2, verifyB);
    expect(verifyB).toEqual(blkB);

    store.close();
  });
});

describe("ImagePipelineClient lifecycle (BUG241)", () => {
  it("rejects in-flight calls on terminate() and marks client terminated on worker onerror", async () => {
    const createdWorkers: Array<{
      onmessage: ((ev: MessageEvent) => void) | null;
      onerror: ((ev: ErrorEvent) => void) | null;
      postMessage: ReturnType<typeof vi.fn>;
      terminate: ReturnType<typeof vi.fn>;
    }> = [];

    class FakeWorker {
      onmessage: ((ev: MessageEvent) => void) | null = null;
      onerror: ((ev: ErrorEvent) => void) | null = null;
      postMessage = vi.fn();
      terminate = vi.fn();
      constructor() {
        createdWorkers.push(this);
      }
    }

    vi.stubGlobal("Worker", FakeWorker);
    try {
      // 1. terminate() rejects pending calls immediately (and cleanup() settles instead of hanging forever)
      const client1 = new ImagePipelineClient();
      const pendingSweep = client1.sweepStaleScratch();
      const pendingCleanup = client1.cleanup();
      client1.terminate();
      await expect(pendingSweep).rejects.toThrow(/worker was terminated/i);
      await expect(pendingCleanup).resolves.toBeUndefined();
      await expect(client1.sweepStaleScratch()).rejects.toThrow(/terminated/i);
      expect(createdWorkers[0]!.terminate).toHaveBeenCalledTimes(1);

      // 2. worker.onerror rejects pending calls AND marks client terminated so follow-up calls don't hang
      const client2 = new ImagePipelineClient();
      const pending2 = client2.sweepStaleScratch();
      createdWorkers[1]!.onerror?.({ message: "Simulated worker crash" } as ErrorEvent);
      await expect(pending2).rejects.toThrow(/Simulated worker crash/);
      await expect(client2.sweepStaleScratch()).rejects.toThrow(/terminated/i);
      expect(createdWorkers[1]!.postMessage).toHaveBeenCalledTimes(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
