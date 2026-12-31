/**
 * Byte-granular Android Sparse Image + OPFS block store for headless-phone WebUSB installer.
 *
 * Design invariants:
 *   - Logical-to-physical block map is an Int32Array(totalBlocks) (~2 MiB for a 2 GiB ext4):
 *       -1 (BLOCK_DONT_CARE): unallocated / untouched block -> emitted as CHUNK_TYPE_DONT_CARE
 *       -2 (BLOCK_ZERO_FILL): explicitly zeroed block       -> emitted as CHUNK_TYPE_FILL(0)
 *       >= 0: physical 4 KiB slot index in BackingStore     -> emitted as CHUNK_TYPE_RAW
 *   - Supports checked 64-bit byte-granular readBytes()/writeBytes() with partial-block
 *     read-modify-write so libext2fs's superblock open path (offset 1024, count -1024)
 *     and 4 KiB block writes both work identically.
 *   - Resparse matches AOSP libsparse/sparse.cpp: every split sparse sub-image encodes the
 *     full partition `total_blks` with explicit leading, internal, and trailing DONT_CARE
 *     chunks while budgeting every header and payload byte strictly <= maxDownloadSize.
 */

export const SPARSE_MAGIC = 0xed26ff3a;
export const SPARSE_FILE_HDR_SIZE = 28;
export const SPARSE_CHUNK_HDR_SIZE = 12;
export const CHUNK_TYPE_RAW = 0xcac1;
export const CHUNK_TYPE_FILL = 0xcac2;
export const CHUNK_TYPE_DONT_CARE = 0xcac3;
export const CHUNK_TYPE_CRC32 = 0xcac4;

export const BLOCK_SIZE = 4096;
export const BLOCK_DONT_CARE = -1;
export const BLOCK_ZERO_FILL = -2;

/** Hard cap on logical expanded userdata size (4 GiB) to guard against sparse bombs. */
export const DEFAULT_MAX_LOGICAL_BYTES = 4 * 1024 * 1024 * 1024;

export interface BlockBackingStore {
  readAt(byteOffset: number, dst: Uint8Array): void;
  writeAt(byteOffset: number, src: Uint8Array): void;
  truncate(byteSize: number): void;
  flush(): void;
  close(): void;
}

/**
 * OPFS FileSystemSyncAccessHandle backing store (runs inside a dedicated Web Worker).
 * Enforces exact read/write lengths and translates quota errors cleanly.
 */
export class OpfsSyncBackingStore implements BlockBackingStore {
  private readonly handle: FileSystemSyncAccessHandle;
  private closed = false;

  constructor(handle: FileSystemSyncAccessHandle) {
    this.handle = handle;
  }

  readAt(byteOffset: number, dst: Uint8Array): void {
    this.assertOpen();
    const got = this.handle.read(dst, { at: byteOffset });
    if (got !== dst.byteLength) {
      throw new Error(
        `Short OPFS read at offset ${byteOffset}: expected ${dst.byteLength} bytes, got ${got}`
      );
    }
  }

  writeAt(byteOffset: number, src: Uint8Array): void {
    this.assertOpen();
    try {
      const written = this.handle.write(src, { at: byteOffset });
      if (written !== src.byteLength) {
        throw new Error(
          `Short OPFS write at offset ${byteOffset}: expected ${src.byteLength} bytes, wrote ${written}`
        );
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "QuotaExceededError") {
        throw new Error(
          "Browser OPFS storage quota exceeded while staging userdata image (~850 MiB free disk space required; avoid Incognito mode or free local disk space)."
        );
      }
      throw err;
    }
  }

  truncate(byteSize: number): void {
    this.assertOpen();
    this.handle.truncate(byteSize);
  }

  flush(): void {
    if (!this.closed) {
      this.handle.flush();
    }
  }

  close(): void {
    if (!this.closed) {
      this.closed = true;
      this.handle.flush();
      this.handle.close();
    }
  }

  private assertOpen(): void {
    if (this.closed) {
      throw new Error("OPFS backing store is already closed");
    }
  }
}

/**
 * In-memory dynamic backing store for Vitest / Node testing and small fixtures.
 */
export class MemoryBackingStore implements BlockBackingStore {
  private pages: Uint8Array[] = [];
  private readonly pageSize = 1024 * 1024; // 1 MiB pages
  private length = 0;

  readAt(byteOffset: number, dst: Uint8Array): void {
    if (byteOffset < 0 || byteOffset + dst.byteLength > this.length) {
      throw new Error(
        `Short memory store read at offset ${byteOffset} (len ${dst.byteLength}, store size ${this.length})`
      );
    }
    let remaining = dst.byteLength;
    let dstOff = 0;
    let cur = byteOffset;
    while (remaining > 0) {
      const pageIdx = Math.floor(cur / this.pageSize);
      const pageOff = cur % this.pageSize;
      const take = Math.min(remaining, this.pageSize - pageOff);
      const page = this.pages[pageIdx];
      if (!page) {
        dst.fill(0, dstOff, dstOff + take);
      } else {
        dst.set(page.subarray(pageOff, pageOff + take), dstOff);
      }
      cur += take;
      dstOff += take;
      remaining -= take;
    }
  }

  writeAt(byteOffset: number, src: Uint8Array): void {
    if (byteOffset < 0) throw new Error(`Invalid negative write offset ${byteOffset}`);
    let remaining = src.byteLength;
    let srcOff = 0;
    let cur = byteOffset;
    while (remaining > 0) {
      const pageIdx = Math.floor(cur / this.pageSize);
      const pageOff = cur % this.pageSize;
      const take = Math.min(remaining, this.pageSize - pageOff);
      let page = this.pages[pageIdx];
      if (!page) {
        page = new Uint8Array(this.pageSize);
        this.pages[pageIdx] = page;
      }
      page.set(src.subarray(srcOff, srcOff + take), pageOff);
      cur += take;
      srcOff += take;
      remaining -= take;
    }
    if (byteOffset + src.byteLength > this.length) {
      this.length = byteOffset + src.byteLength;
    }
  }

  truncate(byteSize: number): void {
    this.length = Math.max(0, byteSize);
    const keepPages = Math.ceil(this.length / this.pageSize);
    if (this.pages.length > keepPages) {
      this.pages.length = keepPages;
    }
  }

  flush(): void {
    // no-op
  }

  close(): void {
    this.pages = [];
    this.length = 0;
  }
}

export function isAllZeroBlock(block: Uint8Array): boolean {
  // Fast 32-bit scan when aligned, byte fallback otherwise
  if (block.byteOffset % 4 === 0 && block.byteLength % 4 === 0) {
    const u32 = new Uint32Array(block.buffer, block.byteOffset, block.byteLength / 4);
    for (let i = 0; i < u32.length; i += 1) {
      if (u32[i] !== 0) return false;
    }
    return true;
  }
  for (let i = 0; i < block.byteLength; i += 1) {
    if (block[i] !== 0) return false;
  }
  return true;
}

export interface ResparseRun {
  type: typeof CHUNK_TYPE_RAW | typeof CHUNK_TYPE_FILL | typeof CHUNK_TYPE_DONT_CARE;
  startBlock: number;
  blockCount: number;
}

export interface ResparsePiece {
  index: number;
  totalPieces: number;
  totalBlocks: number;
  encodedByteSize: number;
  runs: ResparseRun[];
}

export interface SparseIngestStats {
  totalBlocks: number;
  logicalByteSize: number;
  allocatedBlocks: number;
  zeroFillBlocks: number;
  dontCareBlocks: number;
  crcVerified: boolean;
}

/** Standard IEEE 802.3 CRC-32 used by AOSP libsparse CHUNK_TYPE_CRC32 / header image_checksum. */
const CRC32_TABLE = (() => {
  const tbl = new Uint32Array(256);
  for (let i = 0; i < 256; i += 1) {
    let c = i;
    for (let b = 0; b < 8; b += 1) {
      c = (c & 1) !== 0 ? (0xedb88320 ^ (c >>> 1)) >>> 0 : c >>> 1;
    }
    tbl[i] = c >>> 0;
  }
  return tbl;
})();

export function crc32Update(crc: number, bytes: Uint8Array): number {
  let c = (crc ^ 0xffffffff) >>> 0;
  for (let i = 0; i < bytes.byteLength; i += 1) {
    c = (CRC32_TABLE[(c ^ bytes[i]!) & 0xff]! ^ (c >>> 8)) >>> 0;
  }
  return (c ^ 0xffffffff) >>> 0;
}

const ZERO_BLOCK = new Uint8Array(BLOCK_SIZE);

export class SparseBlockStore {
  private readonly backing: BlockBackingStore;
  private blockMap: Int32Array;
  private readonly freeSlots: number[] = [];
  private allocatedSlots = 0;
  private readonly tmpBlock = new Uint8Array(BLOCK_SIZE);

  constructor(totalBlocks: number, backing: BlockBackingStore, maxLogicalBytes = DEFAULT_MAX_LOGICAL_BYTES) {
    if (!Number.isInteger(totalBlocks) || totalBlocks <= 0) {
      throw new Error(`Invalid totalBlocks: ${totalBlocks}`);
    }
    if (totalBlocks * BLOCK_SIZE > maxLogicalBytes) {
      throw new Error(
        `Expanded userdata image (${totalBlocks * BLOCK_SIZE} bytes) exceeds safety limit (${maxLogicalBytes} bytes)`
      );
    }
    this.backing = backing;
    this.blockMap = new Int32Array(totalBlocks);
    this.blockMap.fill(BLOCK_DONT_CARE);
  }

  get totalBlocks(): number {
    return this.blockMap.length;
  }

  get logicalByteSize(): number {
    return this.blockMap.length * BLOCK_SIZE;
  }

  getBlockState(blockIdx: number): number {
    if (blockIdx < 0 || blockIdx >= this.blockMap.length) {
      throw new RangeError(`Block index out of range: ${blockIdx}`);
    }
    return this.blockMap[blockIdx]!;
  }

  private releaseBlockSlot(blockIdx: number): void {
    const existing = this.blockMap[blockIdx]!;
    if (existing >= 0) {
      this.freeSlots.push(existing);
    }
  }

  setDontCare(blockIdx: number): void {
    this.releaseBlockSlot(blockIdx);
    this.blockMap[blockIdx] = BLOCK_DONT_CARE;
  }

  setZeroFill(blockIdx: number): void {
    this.releaseBlockSlot(blockIdx);
    this.blockMap[blockIdx] = BLOCK_ZERO_FILL;
  }

  writeFullBlock(blockIdx: number, data: Uint8Array): void {
    if (data.byteLength !== BLOCK_SIZE) {
      throw new Error(`writeFullBlock requires ${BLOCK_SIZE} bytes, got ${data.byteLength}`);
    }
    if (blockIdx < 0 || blockIdx >= this.blockMap.length) {
      throw new RangeError(`Block index out of range: ${blockIdx}`);
    }
    const existing = this.blockMap[blockIdx]!;
    if (isAllZeroBlock(data)) {
      if (existing >= 0) {
        this.freeSlots.push(existing);
      }
      this.blockMap[blockIdx] = BLOCK_ZERO_FILL;
      return;
    }
    if (existing >= 0) {
      this.backing.writeAt(existing * BLOCK_SIZE, data);
      return;
    }
    const reuseFree = this.freeSlots.length > 0;
    const slot = reuseFree ? this.freeSlots[this.freeSlots.length - 1]! : this.allocatedSlots;
    this.backing.writeAt(slot * BLOCK_SIZE, data);
    if (reuseFree) {
      this.freeSlots.pop();
    } else {
      this.allocatedSlots += 1;
    }
    this.blockMap[blockIdx] = slot;
  }

  readFullBlock(blockIdx: number, dst: Uint8Array): void {
    if (dst.byteLength !== BLOCK_SIZE) {
      throw new Error(`readFullBlock requires ${BLOCK_SIZE} bytes, got ${dst.byteLength}`);
    }
    if (blockIdx < 0 || blockIdx >= this.blockMap.length) {
      throw new RangeError(`Block index out of range: ${blockIdx}`);
    }
    const slot = this.blockMap[blockIdx]!;
    if (slot < 0) {
      dst.fill(0);
      return;
    }
    this.backing.readAt(slot * BLOCK_SIZE, dst);
  }

  /**
   * Checked 64-bit byte-granular read (handles libext2fs's offset 1024, count -1024 superblock read
   * as well as arbitrary multi-block reads).
   */
  readBytes(byteOffset: bigint, dst: Uint8Array): void {
    const totalSize = BigInt(this.logicalByteSize);
    const lenBig = BigInt(dst.byteLength);
    if (byteOffset < 0n || byteOffset > totalSize || lenBig > totalSize - byteOffset) {
      throw new RangeError(
        `readBytes out of bounds: offset=${byteOffset} len=${dst.byteLength} imageSize=${totalSize}`
      );
    }
    if (dst.byteLength === 0) return;

    let remaining = dst.byteLength;
    let dstOff = 0;
    let cur = Number(byteOffset);

    while (remaining > 0) {
      const blkIdx = Math.floor(cur / BLOCK_SIZE);
      const inBlkOff = cur % BLOCK_SIZE;
      const take = Math.min(remaining, BLOCK_SIZE - inBlkOff);
      const slot = this.blockMap[blkIdx]!;

      if (slot < 0) {
        dst.fill(0, dstOff, dstOff + take);
      } else {
        this.backing.readAt(slot * BLOCK_SIZE + inBlkOff, dst.subarray(dstOff, dstOff + take));
      }

      cur += take;
      dstOff += take;
      remaining -= take;
    }
  }

  /**
   * Checked 64-bit byte-granular write with read-modify-write for partial 4 KiB blocks.
   * Explicitly distinguishes zeroed blocks (BLOCK_ZERO_FILL) from untouched DONT_CARE blocks.
   */
  writeBytes(byteOffset: bigint, src: Uint8Array): void {
    const totalSize = BigInt(this.logicalByteSize);
    const lenBig = BigInt(src.byteLength);
    if (byteOffset < 0n || byteOffset > totalSize || lenBig > totalSize - byteOffset) {
      throw new RangeError(
        `writeBytes out of bounds: offset=${byteOffset} len=${src.byteLength} imageSize=${totalSize}`
      );
    }
    if (src.byteLength === 0) return;

    let remaining = src.byteLength;
    let srcOff = 0;
    let cur = Number(byteOffset);

    while (remaining > 0) {
      const blkIdx = Math.floor(cur / BLOCK_SIZE);
      const inBlkOff = cur % BLOCK_SIZE;
      const take = Math.min(remaining, BLOCK_SIZE - inBlkOff);

      if (inBlkOff === 0 && take === BLOCK_SIZE) {
        this.writeFullBlock(blkIdx, src.subarray(srcOff, srcOff + BLOCK_SIZE));
      } else {
        this.readFullBlock(blkIdx, this.tmpBlock);
        this.tmpBlock.set(src.subarray(srcOff, srcOff + take), inBlkOff);
        this.writeFullBlock(blkIdx, this.tmpBlock);
      }

      cur += take;
      srcOff += take;
      remaining -= take;
    }
  }

  flush(): void {
    this.backing.flush();
  }

  close(): void {
    this.backing.close();
  }

  getStats(crcVerified = false): SparseIngestStats {
    let allocated = 0;
    let zeroFill = 0;
    let dontCare = 0;
    for (let i = 0; i < this.blockMap.length; i += 1) {
      const s = this.blockMap[i]!;
      if (s === BLOCK_DONT_CARE) dontCare += 1;
      else if (s === BLOCK_ZERO_FILL) zeroFill += 1;
      else allocated += 1;
    }
    return {
      totalBlocks: this.blockMap.length,
      logicalByteSize: this.logicalByteSize,
      allocatedBlocks: allocated,
      zeroFillBlocks: zeroFill,
      dontCareBlocks: dontCare,
      crcVerified,
    };
  }

  /**
   * Build AOSP-compliant full-partition resparse pieces strictly <= maxDownloadSize.
   *
   * Every piece has total_blks == this.totalBlocks, a leading DONT_CARE chunk if startBlock > 0,
   * active RAW/FILL(0)/internal DONT_CARE chunks, and a trailing DONT_CARE chunk if endBlock < totalBlocks.
   * Every encoded header and payload byte is budgeted upfront against maxDownloadSize.
   */
  buildResparsePlan(maxDownloadSize: number): ResparsePiece[] {
    const minNeeded = SPARSE_FILE_HDR_SIZE + 3 * SPARSE_CHUNK_HDR_SIZE + BLOCK_SIZE;
    if (!Number.isInteger(maxDownloadSize) || maxDownloadSize < minNeeded) {
      throw new Error(
        `Invalid maxDownloadSize (${maxDownloadSize}); must be an integer >= ${minNeeded} bytes`
      );
    }

    // Step 1: Collapse blockMap into maximal runs of RAW / FILL(0) / DONT_CARE.
    const allRuns: ResparseRun[] = [];
    const totalBlocks = this.blockMap.length;
    let blk = 0;
    while (blk < totalBlocks) {
      const state = this.blockMap[blk]!;
      const runType =
        state === BLOCK_DONT_CARE
          ? CHUNK_TYPE_DONT_CARE
          : state === BLOCK_ZERO_FILL
            ? CHUNK_TYPE_FILL
            : CHUNK_TYPE_RAW;
      const start = blk;
      blk += 1;
      while (blk < totalBlocks) {
        const next = this.blockMap[blk]!;
        const nextType =
          next === BLOCK_DONT_CARE
            ? CHUNK_TYPE_DONT_CARE
            : next === BLOCK_ZERO_FILL
              ? CHUNK_TYPE_FILL
              : CHUNK_TYPE_RAW;
        if (nextType !== runType) break;
        blk += 1;
      }
      allRuns.push({ type: runType, startBlock: start, blockCount: blk - start });
    }

    // Step 2: Pack active runs into pieces budgeted <= maxDownloadSize.
    const rawPieces: Array<{ runs: ResparseRun[]; encodedByteSize: number }> = [];
    let curRuns: ResparseRun[] = [];
    let curEncoded = SPARSE_FILE_HDR_SIZE;
    let curEndBlock = 0;

    const finalizePiece = () => {
      if (curRuns.length === 0) return;
      // Strip any trailing active DONT_CARE before adding unified trailing DONT_CARE
      while (curRuns.length > 0 && curRuns[curRuns.length - 1]!.type === CHUNK_TYPE_DONT_CARE) {
        curRuns.pop();
        curEncoded -= SPARSE_CHUNK_HDR_SIZE;
      }
      if (curRuns.length === 0) {
        curEncoded = SPARSE_FILE_HDR_SIZE;
        return;
      }
      const last = curRuns[curRuns.length - 1]!;
      const coveredEnd = last.startBlock + last.blockCount;
      if (coveredEnd < totalBlocks) {
        curRuns.push({
          type: CHUNK_TYPE_DONT_CARE,
          startBlock: coveredEnd,
          blockCount: totalBlocks - coveredEnd,
        });
        curEncoded += SPARSE_CHUNK_HDR_SIZE;
      }
      if (curEncoded > maxDownloadSize) {
        throw new Error(
          `Internal resparse budget error: piece size ${curEncoded} exceeded maxDownloadSize ${maxDownloadSize}`
        );
      }
      rawPieces.push({ runs: curRuns, encodedByteSize: curEncoded });
      curRuns = [];
      curEncoded = SPARSE_FILE_HDR_SIZE;
      curEndBlock = 0;
    };

    const startNewPieceAt = (startBlock: number) => {
      curRuns = [];
      curEncoded = SPARSE_FILE_HDR_SIZE;
      if (startBlock > 0) {
        curRuns.push({
          type: CHUNK_TYPE_DONT_CARE,
          startBlock: 0,
          blockCount: startBlock,
        });
        curEncoded += SPARSE_CHUNK_HDR_SIZE;
      }
      curEndBlock = startBlock;
    };

    for (const run of allRuns) {
      if (run.type === CHUNK_TYPE_DONT_CARE) {
        // Only emit internal DONT_CARE if we already have active runs in this piece.
        // We defer emitting it until the next active run fits in this piece.
        continue;
      }

      let remStart = run.startBlock;
      let remBlocks = run.blockCount;

      while (remBlocks > 0) {
        if (curRuns.length === 0) {
          startNewPieceAt(remStart);
        }

        const gapBlocks = remStart - curEndBlock;
        const needGapHdr = gapBlocks > 0 ? SPARSE_CHUNK_HDR_SIZE : 0;

        if (run.type === CHUNK_TYPE_FILL) {
          const fillBytes = SPARSE_CHUNK_HDR_SIZE + 4;
          const needTrailingHdr = remStart + remBlocks < totalBlocks ? SPARSE_CHUNK_HDR_SIZE : 0;
          if (curEncoded + needGapHdr + fillBytes + needTrailingHdr > maxDownloadSize) {
            finalizePiece();
            continue;
          }
          if (gapBlocks > 0) {
            curRuns.push({ type: CHUNK_TYPE_DONT_CARE, startBlock: curEndBlock, blockCount: gapBlocks });
            curEncoded += SPARSE_CHUNK_HDR_SIZE;
          }
          curRuns.push({ type: CHUNK_TYPE_FILL, startBlock: remStart, blockCount: remBlocks });
          curEncoded += fillBytes;
          curEndBlock = remStart + remBlocks;
          remStart += remBlocks;
          remBlocks = 0;
        } else {
          // CHUNK_TYPE_RAW: can be split on any 4 KiB block boundary.
          // Always reserve 12 bytes for a possible trailing DONT_CARE header if not reaching totalBlocks.
          const overhead = needGapHdr + SPARSE_CHUNK_HDR_SIZE;
          const availWithTrailing = maxDownloadSize - curEncoded - overhead - SPARSE_CHUNK_HDR_SIZE;
          const availAtEnd = maxDownloadSize - curEncoded - overhead;

          let maxBlocksFit: number;
          if (remStart + remBlocks === totalBlocks && remBlocks * BLOCK_SIZE <= availAtEnd) {
            maxBlocksFit = remBlocks;
          } else {
            maxBlocksFit = Math.floor(availWithTrailing / BLOCK_SIZE);
          }

          if (maxBlocksFit <= 0) {
            if (curRuns.length === 0 || (curRuns.length === 1 && curRuns[0]!.type === CHUNK_TYPE_DONT_CARE)) {
              throw new Error(`maxDownloadSize (${maxDownloadSize}) is too small to encode a single RAW block`);
            }
            finalizePiece();
            continue;
          }

          const take = Math.min(remBlocks, maxBlocksFit);
          if (gapBlocks > 0) {
            curRuns.push({ type: CHUNK_TYPE_DONT_CARE, startBlock: curEndBlock, blockCount: gapBlocks });
            curEncoded += SPARSE_CHUNK_HDR_SIZE;
          }
          curRuns.push({ type: CHUNK_TYPE_RAW, startBlock: remStart, blockCount: take });
          curEncoded += SPARSE_CHUNK_HDR_SIZE + take * BLOCK_SIZE;
          curEndBlock = remStart + take;
          remStart += take;
          remBlocks -= take;

          if (remBlocks > 0) {
            finalizePiece();
          }
        }
      }
    }

    finalizePiece();

    // Edge case: entirely DONT_CARE image -> still emit one valid sparse header + DONT_CARE chunk.
    if (rawPieces.length === 0) {
      rawPieces.push({
        runs: [{ type: CHUNK_TYPE_DONT_CARE, startBlock: 0, blockCount: totalBlocks }],
        encodedByteSize: SPARSE_FILE_HDR_SIZE + SPARSE_CHUNK_HDR_SIZE,
      });
    }

    return rawPieces.map((p, idx) => ({
      index: idx,
      totalPieces: rawPieces.length,
      totalBlocks,
      encodedByteSize: p.encodedByteSize,
      runs: p.runs,
    }));
  }

  /**
   * Stream the exact encoded bytes of a ResparsePiece in bounded slices (default 1 MiB)
   * without allocating a multi-hundred-MiB ArrayBuffer in memory.
   */
  *iteratePieceSlices(piece: ResparsePiece, maxSliceBytes = 1024 * 1024): Generator<Uint8Array> {
    let outBuf = new Uint8Array(Math.min(maxSliceBytes, piece.encodedByteSize));
    let outPos = 0;

    const flushOut = function* (): Generator<Uint8Array> {
      if (outPos > 0) {
        yield outBuf.slice(0, outPos);
        outPos = 0;
      }
    };

    const emitBytes = function* (data: Uint8Array): Generator<Uint8Array> {
      let off = 0;
      while (off < data.byteLength) {
        const space = outBuf.byteLength - outPos;
        const take = Math.min(space, data.byteLength - off);
        outBuf.set(data.subarray(off, off + take), outPos);
        outPos += take;
        off += take;
        if (outPos === outBuf.byteLength) {
          yield* flushOut();
        }
      }
    };

    // 28-byte Android sparse file header
    const fileHdr = new Uint8Array(SPARSE_FILE_HDR_SIZE);
    const fview = new DataView(fileHdr.buffer);
    fview.setUint32(0, SPARSE_MAGIC, true);
    fview.setUint16(4, 1, true); // major_version
    fview.setUint16(6, 0, true); // minor_version
    fview.setUint16(8, SPARSE_FILE_HDR_SIZE, true);
    fview.setUint16(10, SPARSE_CHUNK_HDR_SIZE, true);
    fview.setUint32(12, BLOCK_SIZE, true);
    fview.setUint32(16, piece.totalBlocks, true);
    fview.setUint32(20, piece.runs.length, true);
    fview.setUint32(24, 0, true); // image_checksum (0 = unused in split chunks)
    yield* emitBytes(fileHdr);

    const chunkHdr = new Uint8Array(SPARSE_CHUNK_HDR_SIZE);
    const cview = new DataView(chunkHdr.buffer);
    const fillZeroPayload = new Uint8Array(4); // 0x00000000
    const blockBuf = new Uint8Array(BLOCK_SIZE);

    for (const run of piece.runs) {
      cview.setUint16(0, run.type, true);
      cview.setUint16(2, 0, true);
      cview.setUint32(4, run.blockCount, true);

      if (run.type === CHUNK_TYPE_DONT_CARE) {
        cview.setUint32(8, SPARSE_CHUNK_HDR_SIZE, true);
        yield* emitBytes(chunkHdr);
      } else if (run.type === CHUNK_TYPE_FILL) {
        cview.setUint32(8, SPARSE_CHUNK_HDR_SIZE + 4, true);
        yield* emitBytes(chunkHdr);
        yield* emitBytes(fillZeroPayload);
      } else {
        cview.setUint32(8, SPARSE_CHUNK_HDR_SIZE + run.blockCount * BLOCK_SIZE, true);
        yield* emitBytes(chunkHdr);
        for (let i = 0; i < run.blockCount; i += 1) {
          this.readFullBlock(run.startBlock + i, blockBuf);
          yield* emitBytes(blockBuf);
        }
      }
    }

    yield* flushOut();
  }
}

/**
 * Streaming Android Sparse Image (.simg) parser that populates a SparseBlockStore directly
 * without buffering the uncompressed sparse file in memory.
 */
export class StreamingSparseDecoder {
  private readonly createStore: (totalBlocks: number) => SparseBlockStore;
  private readonly maxLogicalBytes: number;

  private store: SparseBlockStore | null = null;
  private state: "file_hdr" | "file_hdr_skip" | "chunk_hdr" | "chunk_hdr_skip" | "raw_data" | "fill_data" | "crc_data" | "done" =
    "file_hdr";

  private hdrBuf = new Uint8Array(SPARSE_FILE_HDR_SIZE);
  private hdrPos = 0;
  private skipRemaining = 0;

  private fileHdrSz = SPARSE_FILE_HDR_SIZE;
  private chunkHdrSz = SPARSE_CHUNK_HDR_SIZE;
  private totalBlocks = 0;
  private totalChunks = 0;
  private expectedHeaderChecksum = 0;

  private chunksRead = 0;
  private currentBlock = 0;
  private chunkType = 0;
  private chunkBlocks = 0;
  private chunkTotalBytes = 0;
  private rawBlocksRemaining = 0;

  private blockAccum = new Uint8Array(BLOCK_SIZE);
  private blockAccumPos = 0;
  private smallBuf = new Uint8Array(4);
  private smallPos = 0;

  private runningCrc = 0;
  private crcVerified = false;

  constructor(
    createStore: (totalBlocks: number) => SparseBlockStore,
    maxLogicalBytes = DEFAULT_MAX_LOGICAL_BYTES
  ) {
    this.createStore = createStore;
    this.maxLogicalBytes = maxLogicalBytes;
  }

  push(input: Uint8Array): void {
    let off = 0;
    while (off < input.byteLength) {
      if (this.state === "done") {
        throw new Error(`Unexpected trailing bytes (${input.byteLength - off}) after Android sparse image end`);
      }

      if (this.state === "file_hdr") {
        const take = Math.min(SPARSE_FILE_HDR_SIZE - this.hdrPos, input.byteLength - off);
        this.hdrBuf.set(input.subarray(off, off + take), this.hdrPos);
        this.hdrPos += take;
        off += take;
        if (this.hdrPos === SPARSE_FILE_HDR_SIZE) {
          this.parseFileHeader();
        }
      } else if (this.state === "file_hdr_skip") {
        const take = Math.min(this.skipRemaining, input.byteLength - off);
        this.skipRemaining -= take;
        off += take;
        if (this.skipRemaining === 0) {
          this.hdrPos = 0;
          this.state = this.totalChunks === 0 ? "done" : "chunk_hdr";
        }
      } else if (this.state === "chunk_hdr") {
        const take = Math.min(SPARSE_CHUNK_HDR_SIZE - this.hdrPos, input.byteLength - off);
        this.hdrBuf.set(input.subarray(off, off + take), this.hdrPos);
        this.hdrPos += take;
        off += take;
        if (this.hdrPos === SPARSE_CHUNK_HDR_SIZE) {
          this.parseChunkHeader();
        }
      } else if (this.state === "chunk_hdr_skip") {
        const take = Math.min(this.skipRemaining, input.byteLength - off);
        this.skipRemaining -= take;
        off += take;
        if (this.skipRemaining === 0) {
          this.enterChunkPayload();
        }
      } else if (this.state === "raw_data") {
        const take = Math.min(BLOCK_SIZE - this.blockAccumPos, input.byteLength - off);
        this.blockAccum.set(input.subarray(off, off + take), this.blockAccumPos);
        this.blockAccumPos += take;
        off += take;
        if (this.blockAccumPos === BLOCK_SIZE) {
          this.runningCrc = crc32Update(this.runningCrc, this.blockAccum);
          this.store!.writeFullBlock(this.currentBlock, this.blockAccum);
          this.currentBlock += 1;
          this.rawBlocksRemaining -= 1;
          this.blockAccumPos = 0;
          if (this.rawBlocksRemaining === 0) {
            this.finishChunk();
          }
        }
      } else if (this.state === "fill_data") {
        const take = Math.min(4 - this.smallPos, input.byteLength - off);
        this.smallBuf.set(input.subarray(off, off + take), this.smallPos);
        this.smallPos += take;
        off += take;
        if (this.smallPos === 4) {
          this.applyFillChunk();
          this.finishChunk();
        }
      } else if (this.state === "crc_data") {
        const take = Math.min(4 - this.smallPos, input.byteLength - off);
        this.smallBuf.set(input.subarray(off, off + take), this.smallPos);
        this.smallPos += take;
        off += take;
        if (this.smallPos === 4) {
          const view = new DataView(this.smallBuf.buffer);
          const gotCrc = view.getUint32(0, true);
          if (gotCrc !== this.runningCrc) {
            throw new Error(
              `Android sparse CHUNK_TYPE_CRC32 mismatch: computed 0x${this.runningCrc.toString(16)}, header 0x${gotCrc.toString(16)}`
            );
          }
          this.crcVerified = true;
          this.finishChunk();
        }
      }
    }
  }

  finish(): { store: SparseBlockStore; stats: SparseIngestStats } {
    if (this.state !== "done" || !this.store) {
      throw new Error(
        `Truncated Android sparse image (state=${this.state}, chunks=${this.chunksRead}/${this.totalChunks})`
      );
    }
    if (this.chunksRead !== this.totalChunks) {
      throw new Error(`Sparse chunk count mismatch: read ${this.chunksRead}, header declared ${this.totalChunks}`);
    }
    if (this.currentBlock !== this.totalBlocks) {
      throw new Error(
        `Sparse block count mismatch: chunks covered ${this.currentBlock} blocks, header declared ${this.totalBlocks}`
      );
    }
    if (this.expectedHeaderChecksum !== 0 && this.runningCrc !== this.expectedHeaderChecksum) {
      throw new Error(
        `Android sparse image_checksum mismatch: computed 0x${this.runningCrc.toString(16)}, expected 0x${this.expectedHeaderChecksum.toString(16)}`
      );
    }
    if (this.expectedHeaderChecksum !== 0) {
      this.crcVerified = true;
    }
    this.store.flush();
    return { store: this.store, stats: this.store.getStats(this.crcVerified) };
  }

  private parseFileHeader(): void {
    const view = new DataView(this.hdrBuf.buffer);
    const magic = view.getUint32(0, true);
    if (magic !== SPARSE_MAGIC) {
      throw new Error(`Invalid Android sparse magic 0x${magic.toString(16)} (expected 0x${SPARSE_MAGIC.toString(16)})`);
    }
    const major = view.getUint16(4, true);
    if (major !== 1) {
      throw new Error(`Unsupported Android sparse major version ${major}`);
    }
    this.fileHdrSz = view.getUint16(8, true);
    this.chunkHdrSz = view.getUint16(10, true);
    const blkSz = view.getUint32(12, true);
    this.totalBlocks = view.getUint32(16, true);
    this.totalChunks = view.getUint32(20, true);
    this.expectedHeaderChecksum = view.getUint32(24, true);

    if (this.fileHdrSz < SPARSE_FILE_HDR_SIZE) {
      throw new Error(`Invalid sparse file_hdr_sz ${this.fileHdrSz}`);
    }
    if (this.chunkHdrSz < SPARSE_CHUNK_HDR_SIZE) {
      throw new Error(`Invalid sparse chunk_hdr_sz ${this.chunkHdrSz}`);
    }
    if (blkSz !== BLOCK_SIZE) {
      throw new Error(`Unsupported Android sparse block size ${blkSz} (expected ${BLOCK_SIZE})`);
    }
    if (this.totalBlocks <= 0 || this.totalBlocks * BLOCK_SIZE > this.maxLogicalBytes) {
      throw new Error(
        `Sparse image logical size (${this.totalBlocks * BLOCK_SIZE} bytes) exceeds limit (${this.maxLogicalBytes} bytes)`
      );
    }

    this.store = this.createStore(this.totalBlocks);

    if (this.fileHdrSz > SPARSE_FILE_HDR_SIZE) {
      this.skipRemaining = this.fileHdrSz - SPARSE_FILE_HDR_SIZE;
      this.state = "file_hdr_skip";
    } else {
      this.hdrPos = 0;
      this.state = this.totalChunks === 0 ? "done" : "chunk_hdr";
    }
  }

  private parseChunkHeader(): void {
    const view = new DataView(this.hdrBuf.buffer);
    this.chunkType = view.getUint16(0, true);
    this.chunkBlocks = view.getUint32(4, true);
    this.chunkTotalBytes = view.getUint32(8, true);

    if (this.chunkTotalBytes < this.chunkHdrSz) {
      throw new Error(`Invalid sparse chunk total_sz ${this.chunkTotalBytes} < chunk_hdr_sz ${this.chunkHdrSz}`);
    }
    if (this.currentBlock + this.chunkBlocks > this.totalBlocks) {
      throw new Error(
        `Sparse chunk overflows total_blks (${this.currentBlock} + ${this.chunkBlocks} > ${this.totalBlocks})`
      );
    }

    if (this.chunkHdrSz > SPARSE_CHUNK_HDR_SIZE) {
      this.skipRemaining = this.chunkHdrSz - SPARSE_CHUNK_HDR_SIZE;
      this.state = "chunk_hdr_skip";
    } else {
      this.enterChunkPayload();
    }
  }

  private enterChunkPayload(): void {
    const payloadBytes = this.chunkTotalBytes - this.chunkHdrSz;

    if (this.chunkType === CHUNK_TYPE_RAW) {
      if (payloadBytes !== this.chunkBlocks * BLOCK_SIZE) {
        throw new Error(
          `Sparse RAW chunk size mismatch: payload=${payloadBytes}, expected=${this.chunkBlocks * BLOCK_SIZE}`
        );
      }
      if (this.chunkBlocks === 0) {
        this.finishChunk();
      } else {
        this.rawBlocksRemaining = this.chunkBlocks;
        this.blockAccumPos = 0;
        this.state = "raw_data";
      }
    } else if (this.chunkType === CHUNK_TYPE_FILL) {
      if (payloadBytes !== 4) {
        throw new Error(`Sparse FILL chunk payload must be 4 bytes, got ${payloadBytes}`);
      }
      this.smallPos = 0;
      this.state = "fill_data";
    } else if (this.chunkType === CHUNK_TYPE_DONT_CARE) {
      if (payloadBytes !== 0) {
        throw new Error(`Sparse DONT_CARE chunk payload must be 0 bytes, got ${payloadBytes}`);
      }
      for (let i = 0; i < this.chunkBlocks; i += 1) {
        this.runningCrc = crc32Update(this.runningCrc, ZERO_BLOCK);
        this.store!.setDontCare(this.currentBlock + i);
      }
      this.currentBlock += this.chunkBlocks;
      this.finishChunk();
    } else if (this.chunkType === CHUNK_TYPE_CRC32) {
      if (payloadBytes !== 4 || this.chunkBlocks !== 0) {
        throw new Error(`Invalid sparse CRC32 chunk (blocks=${this.chunkBlocks}, payload=${payloadBytes})`);
      }
      this.smallPos = 0;
      this.state = "crc_data";
    } else {
      throw new Error(`Unknown Android sparse chunk type 0x${this.chunkType.toString(16)}`);
    }
  }

  private applyFillChunk(): void {
    const fillVal = new DataView(this.smallBuf.buffer).getUint32(0, true);
    if (fillVal === 0) {
      for (let i = 0; i < this.chunkBlocks; i += 1) {
        this.runningCrc = crc32Update(this.runningCrc, ZERO_BLOCK);
        this.store!.setZeroFill(this.currentBlock + i);
      }
    } else {
      const filled = new Uint8Array(BLOCK_SIZE);
      const u32 = new Uint32Array(filled.buffer);
      u32.fill(fillVal);
      for (let i = 0; i < this.chunkBlocks; i += 1) {
        this.runningCrc = crc32Update(this.runningCrc, filled);
        this.store!.writeFullBlock(this.currentBlock + i, filled);
      }
    }
    this.currentBlock += this.chunkBlocks;
  }

  private finishChunk(): void {
    this.chunksRead += 1;
    this.hdrPos = 0;
    if (this.chunksRead >= this.totalChunks) {
      this.state = "done";
    } else {
      this.state = "chunk_hdr";
    }
  }
}

/**
 * Streaming 4 KiB block writer for ingesting a raw `.ext4` image into a `SparseBlockStore`.
 * All-zero blocks are marked `BLOCK_ZERO_FILL` (-2, NOT `DONT_CARE`) so previous userdata
 * contents on the phone are actively zeroed.
 */
export class RawExt4BlockWriter {
  readonly store: SparseBlockStore;
  private readonly totalByteSize: number;
  private readonly totalBlocks: number;
  private readonly blockBuf = new Uint8Array(BLOCK_SIZE);
  private blockPos = 0;
  private blockIdx = 0;

  constructor(
    totalByteSize: number,
    backing: BlockBackingStore,
    maxLogicalBytes = DEFAULT_MAX_LOGICAL_BYTES
  ) {
    if (!Number.isInteger(totalByteSize) || totalByteSize <= 0 || totalByteSize % BLOCK_SIZE !== 0) {
      throw new Error(
        `Raw ext4 image size (${totalByteSize} bytes) must be a positive multiple of ${BLOCK_SIZE} bytes`
      );
    }
    this.totalByteSize = totalByteSize;
    this.totalBlocks = totalByteSize / BLOCK_SIZE;
    this.store = new SparseBlockStore(this.totalBlocks, backing, maxLogicalBytes);
  }

  push(chunk: Uint8Array): void {
    let off = 0;
    while (off < chunk.byteLength) {
      const take = Math.min(BLOCK_SIZE - this.blockPos, chunk.byteLength - off);
      this.blockBuf.set(chunk.subarray(off, off + take), this.blockPos);
      this.blockPos += take;
      off += take;
      if (this.blockPos === BLOCK_SIZE) {
        if (this.blockIdx >= this.totalBlocks) {
          throw new Error("Raw ext4 input exceeded declared byte length");
        }
        this.store.writeFullBlock(this.blockIdx, this.blockBuf);
        this.blockIdx += 1;
        this.blockPos = 0;
      }
    }
  }

  finish(): SparseBlockStore {
    if (this.blockPos !== 0 || this.blockIdx !== this.totalBlocks) {
      throw new Error(
        `Truncated raw ext4 input: read ${this.blockIdx * BLOCK_SIZE + this.blockPos} of ${this.totalByteSize} bytes`
      );
    }
    this.store.flush();
    return this.store;
  }
}

export function ingestRawExt4Chunks(
  totalByteSize: number,
  backing: BlockBackingStore,
  chunks: Iterable<Uint8Array>,
  maxLogicalBytes = DEFAULT_MAX_LOGICAL_BYTES
): SparseBlockStore {
  const writer = new RawExt4BlockWriter(totalByteSize, backing, maxLogicalBytes);
  for (const chunk of chunks) {
    writer.push(chunk);
  }
  return writer.finish();
}
