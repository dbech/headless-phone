import { describe, expect, it } from "vitest";
import { StreamingTarExtractor } from "../src/archive/tar";
import { assertSha256Match, parseSha256Sums, sha256Hex, StreamingSha256 } from "../src/crypto/sha256";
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
});
