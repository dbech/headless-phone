/**
 * TypeScript bridge to ext4-seed.wasm (e2fsprogs 1.47.2 libext2fs + checked 64-bit byte I/O).
 *
 * Runs synchronously over a SparseBlockStore (backed by OPFS SyncAccessHandle in the Worker
 * or MemoryBackingStore in Vitest/Node tests) to:
 *   1. Probe rootfs accelerator & Docker capabilities (headless_probe_rootfs_capabilities)
 *   2. Inject & byte-for-byte verify cloud-init NoCloud seed files (headless_inject_nocloud_seed)
 */

import { DEFAULT_DISTRO, isKnownDistro, type Distro } from "../types/devices";
import type { NoCloudSeedFiles } from "../config/seed";
import type { SparseBlockStore } from "../storage/sparse-store";
import { createMinimalWasiImports } from "./wasi-stubs";

interface Ext4WasmExports {
  memory: WebAssembly.Memory;
  _initialize?: () => void;
  malloc(size: number): number;
  free(ptr: number): void;
  headless_probe_rootfs_capabilities(): number;
  headless_inject_nocloud_seed(
    metaPtr: number,
    metaLen: number,
    userPtr: number,
    userLen: number,
    netPtr: number,
    netLen: number
  ): number;
  headless_last_error_ptr(): number;
  headless_last_error_len(): number;
}

export type FrigateCliLayout = "descriptive" | "legacy" | "mixed" | "none";

export interface RootfsCapabilities {
  hasTpu: boolean;
  hasMfc: boolean;
  hasCamera: boolean;
  hasWave6VpuWorker: boolean;
  hasDockerCompose: boolean;
  hasDocker: boolean;
  deviceCodename: string | null;
  factoryUser: string | null;
  distro: Distro;
  cliLayout: FrigateCliLayout;
  supportsFrigateContainerOnly: boolean;
  supportsFrigateExternalOnly: boolean;
  supportsFrigateInternalCamera: boolean;
  supportsRangoFrigateInternalCamera: boolean;
}

const EXT4_SUPER_MAGIC = 0xef53;
const EXT4_EXTENTS_FL = 0x80000;
const EXT4_EXT_MAGIC = 0xf30a;
const S_IFMT = 0xf000;
const S_IFDIR = 0x4000;
const S_IFREG = 0x8000;

type Ext4SmallFileLookup =
  | { status: "absent"; bytes: null }
  | { status: "ok"; bytes: Uint8Array | null }
  | { status: "invalid" | "oversized" | "unreadable"; bytes: null };

function lookupExt4RegularFile(store: SparseBlockStore, absPath: string, readMaxBytes: number): Ext4SmallFileLookup {
  const parts = absPath.split("/").filter(Boolean);
  if (parts.length === 0 || store.logicalByteSize < 2048) return { status: "unreadable", bytes: null };

  const sb = new Uint8Array(1024);
  try {
    store.readBytes(1024n, sb);
  } catch {
    return { status: "unreadable", bytes: null };
  }
  const sbv = new DataView(sb.buffer, sb.byteOffset, sb.byteLength);
  if (sbv.getUint16(0x38, true) !== EXT4_SUPER_MAGIC) return { status: "unreadable", bytes: null };
  const logBlockSize = sbv.getUint32(0x18, true);
  if (logBlockSize > 6) return { status: "unreadable", bytes: null };
  const blockSize = 1024 << logBlockSize;
  const inodesPerGroup = sbv.getUint32(0x28, true);
  if (inodesPerGroup === 0) return { status: "unreadable", bytes: null };
  const revLevel = sbv.getUint32(0x4c, true);
  const inodeSize = revLevel >= 1 ? sbv.getUint16(0x58, true) : 128;
  if (inodeSize < 128 || inodeSize > blockSize) return { status: "unreadable", bytes: null };
  const featureIncompat = sbv.getUint32(0x60, true);
  const rawDescSize = (featureIncompat & 0x80) !== 0 ? sbv.getUint16(0xfe, true) : 32;
  const descSize = rawDescSize >= 32 ? rawDescSize : 32;
  const gdtOffset = BigInt(blockSize === 1024 ? 2048 : blockSize);
  const maxByte = BigInt(store.logicalByteSize);

  const readAt = (off: bigint, len: number): Uint8Array | null => {
    if (off < 0n || off + BigInt(len) > maxByte) return null;
    const buf = new Uint8Array(len);
    try {
      store.readBytes(off, buf);
      return buf;
    } catch {
      return null;
    }
  };

  const readInode = (ino: number): { mode: number; size: bigint; flags: number; iBlock: Uint8Array } | null => {
    if (ino < 1) return null;
    const group = Math.floor((ino - 1) / inodesPerGroup);
    const idx = (ino - 1) % inodesPerGroup;
    const gd = readAt(gdtOffset + BigInt(group) * BigInt(descSize), descSize);
    if (!gd) return null;
    const gdv = new DataView(gd.buffer, gd.byteOffset, gd.byteLength);
    const itLo = BigInt(gdv.getUint32(0x08, true));
    const itHi = descSize >= 64 ? BigInt(gdv.getUint32(0x28, true)) : 0n;
    const inodeTableBlk = itLo | (itHi << 32n);
    const raw = readAt(inodeTableBlk * BigInt(blockSize) + BigInt(idx) * BigInt(inodeSize), inodeSize);
    if (!raw) return null;
    const iv = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
    const mode = iv.getUint16(0x00, true);
    const sizeLo = iv.getUint32(0x04, true);
    const sizeHi = raw.byteLength >= 0x70 && (mode & S_IFMT) === S_IFREG ? iv.getUint32(0x6c, true) : 0;
    return {
      mode,
      size: BigInt(sizeLo) | (BigInt(sizeHi) << 32n),
      flags: iv.getUint32(0x20, true),
      iBlock: raw.subarray(0x28, 0x64),
    };
  };

  const collectExtentBlocks = (node: Uint8Array, out: bigint[], depthGuard: number): boolean => {
    if (depthGuard > 6 || node.byteLength < 12) return false;
    const dv = new DataView(node.buffer, node.byteOffset, node.byteLength);
    if (dv.getUint16(0, true) !== EXT4_EXT_MAGIC) return false;
    const entries = dv.getUint16(2, true);
    const depth = dv.getUint16(6, true);
    for (let i = 0; i < entries; i++) {
      const off = 12 + i * 12;
      if (off + 12 > node.byteLength) return false;
      if (depth === 0) {
        const rawLen = dv.getUint16(off + 4, true);
        const len = rawLen > 32768 ? rawLen - 32768 : rawLen;
        const startHi = BigInt(dv.getUint16(off + 6, true));
        const startLo = BigInt(dv.getUint32(off + 8, true));
        const startBlk = startLo | (startHi << 32n);
        for (let b = 0; b < len; b++) {
          if (out.length >= 256) return false;
          out.push(startBlk + BigInt(b));
        }
      } else {
        const leafLo = BigInt(dv.getUint32(off + 4, true));
        const leafHi = BigInt(dv.getUint16(off + 8, true));
        const child = readAt((leafLo | (leafHi << 32n)) * BigInt(blockSize), blockSize);
        if (!child) return false;
        if (!collectExtentBlocks(child, out, depthGuard + 1)) return false;
      }
    }
    return true;
  };

  const collectBlocks = (inode: { flags: number; iBlock: Uint8Array }): bigint[] | null => {
    const out: bigint[] = [];
    if ((inode.flags & EXT4_EXTENTS_FL) !== 0) {
      if (!collectExtentBlocks(inode.iBlock, out, 0)) return null;
    } else {
      const dv = new DataView(inode.iBlock.buffer, inode.iBlock.byteOffset, inode.iBlock.byteLength);
      for (let i = 0; i < 12; i++) {
        const blk = dv.getUint32(i * 4, true);
        if (blk !== 0) out.push(BigInt(blk));
      }
      // Fail closed if indirect/double-indirect/triple-indirect blocks exist
      for (let i = 12; i < 15; i++) {
        if (dv.getUint32(i * 4, true) !== 0) return null;
      }
    }
    return out;
  };

  let curIno = 2; // EXT2_ROOT_INO
  for (let pIdx = 0; pIdx < parts.length; pIdx++) {
    const dirInode = readInode(curIno);
    if (!dirInode) return { status: "unreadable", bytes: null };
    if ((dirInode.mode & S_IFMT) !== S_IFDIR) return { status: "invalid", bytes: null };
    const dirBlocks = collectBlocks(dirInode);
    if (!dirBlocks || (dirInode.size > 0n && BigInt(dirBlocks.length) * BigInt(blockSize) < dirInode.size)) {
      return { status: "unreadable", bytes: null };
    }
    const targetName = parts[pIdx]!;
    let nextIno = 0;
    for (const blk of dirBlocks) {
      const data = readAt(blk * BigInt(blockSize), blockSize);
      if (!data) return { status: "unreadable", bytes: null };
      const dv = new DataView(data.buffer, data.byteOffset, data.byteLength);
      let pos = 0;
      while (pos < blockSize) {
        if (pos + 8 > blockSize) return { status: "unreadable", bytes: null };
        const childIno = dv.getUint32(pos, true);
        const recLen = dv.getUint16(pos + 4, true);
        const nameLen = data[pos + 6]!;
        if (recLen < 8 || (recLen & 3) !== 0 || pos + recLen > blockSize) {
          return { status: "unreadable", bytes: null };
        }
        if (childIno !== 0) {
          if (nameLen === 0 || 8 + nameLen > recLen) {
            return { status: "unreadable", bytes: null };
          }
          const name = decoder.decode(data.subarray(pos + 8, pos + 8 + nameLen));
          if (name === targetName) {
            nextIno = childIno;
            break;
          }
        }
        pos += recLen;
      }
      if (nextIno !== 0) break;
    }
    if (nextIno === 0) return { status: "absent", bytes: null };
    curIno = nextIno;
  }

  const leaf = readInode(curIno);
  if (leaf === null) {
    return { status: "unreadable", bytes: null };
  }
  if ((leaf.mode & S_IFMT) !== S_IFREG) {
    return { status: "invalid", bytes: null };
  }
  if (readMaxBytes <= 0) {
    return { status: "ok", bytes: null };
  }
  if (leaf.size > BigInt(readMaxBytes)) {
    return { status: "oversized", bytes: null };
  }
  const fsize = Number(leaf.size);
  if (fsize === 0) {
    return { status: "ok", bytes: new Uint8Array(0) };
  }
  const leafBlocks = collectBlocks(leaf);
  if (!leafBlocks) {
    return { status: "unreadable", bytes: null };
  }
  const out = new Uint8Array(fsize);
  let written = 0;
  for (const blk of leafBlocks) {
    if (written >= fsize) break;
    const take = Math.min(blockSize, fsize - written);
    const data = readAt(blk * BigInt(blockSize), take);
    if (!data) return { status: "unreadable", bytes: null };
    out.set(data, written);
    written += take;
  }
  return written === fsize ? { status: "ok", bytes: out } : { status: "unreadable", bytes: null };
}

/**
 * Validate ext4 superblock magic and filesystem geometry against store.logicalByteSize
 * (rejecting truncated images whose declared filesystem exceeds the staged backing image).
 */
export function validateExt4SuperblockGeometry(store: SparseBlockStore): void {
  if (!Number.isSafeInteger(store.logicalByteSize) || store.logicalByteSize < 2048) {
    throw new Error(
      `Rootfs image is not a valid ext4 filesystem (image size ${store.logicalByteSize} bytes is smaller than the ext4 superblock).`
    );
  }
  const sb = new Uint8Array(1024);
  store.readBytes(1024n, sb);
  const sbv = new DataView(sb.buffer, sb.byteOffset, sb.byteLength);
  if (sbv.getUint16(0x38, true) !== EXT4_SUPER_MAGIC) {
    throw new Error("Rootfs image is not a valid ext4 filesystem (missing ext4 superblock magic 0xEF53).");
  }
  const logBlockSize = sbv.getUint32(0x18, true);
  if (logBlockSize > 6) {
    throw new Error(`Rootfs image has invalid ext4 log_block_size (${logBlockSize}).`);
  }
  const blockSize = 1024 << logBlockSize;
  const blocksPerGroup = sbv.getUint32(0x20, true);
  const inodesPerGroup = sbv.getUint32(0x28, true);
  if (blocksPerGroup === 0 || inodesPerGroup === 0) {
    throw new Error("Rootfs image has corrupt ext4 superblock group counts.");
  }
  const revLevel = sbv.getUint32(0x4c, true);
  const inodeSize = revLevel >= 1 ? sbv.getUint16(0x58, true) : 128;
  if (inodeSize < 128 || inodeSize > blockSize || (inodeSize & (inodeSize - 1)) !== 0) {
    throw new Error(`Rootfs image has invalid ext4 inode size (${inodeSize}).`);
  }
  const featureIncompat = sbv.getUint32(0x60, true);
  const blocksLo = BigInt(sbv.getUint32(0x04, true));
  const blocksHi = (featureIncompat & 0x80) !== 0 ? BigInt(sbv.getUint32(0x150, true)) : 0n;
  const totalBlocks = blocksLo | (blocksHi << 32n);
  const fsBytes = totalBlocks * BigInt(blockSize);
  const logicalBytes = BigInt(store.logicalByteSize);
  const gdtEnd = BigInt((blockSize === 1024 ? 2048 : blockSize) + 32);
  if (totalBlocks === 0n || fsBytes > logicalBytes || logicalBytes < gdtEnd) {
    throw new Error(
      `Rootfs image ext4 filesystem geometry (${fsBytes.toString()} bytes, ${totalBlocks.toString()} x ${blockSize} B blocks) ` +
        `is truncated or inconsistent with image size (${logicalBytes.toString()} bytes).`
    );
  }
}

/**
 * Minimal read-only ext4 path probe over SparseBlockStore (handles 32/64-bit group descriptors,
 * extent trees, and direct blocks without mutating the image or following symlinks).
 */
export function probeExt4RegularFile(store: SparseBlockStore, absPath: string): boolean {
  return lookupExt4RegularFile(store, absPath, 0).status === "ok";
}

/**
 * Minimal read-only ext4 small regular file reader over SparseBlockStore (e.g. /etc/headless-phone/device).
 */
export function readExt4SmallTextFile(store: SparseBlockStore, absPath: string, maxBytes = 256): string | null {
  const res = lookupExt4RegularFile(store, absPath, maxBytes);
  if (res.status !== "ok" || res.bytes === null) return null;
  return decoder.decode(res.bytes);
}

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8");
const strictUtf8Decoder = new TextDecoder("utf-8", { fatal: true });

function readMarker(store: SparseBlockStore, name: string): string | null {
  const path = `/etc/headless-phone/${name}`;
  const lookup = lookupExt4RegularFile(store, path, 64);
  if (lookup.status === "absent") return null;
  if (lookup.status !== "ok" || lookup.bytes === null) {
    throw new Error(`Rootfs image has an invalid or unreadable ${path} marker (${lookup.status}). Refusing to flash.`);
  }
  try {
    return strictUtf8Decoder.decode(lookup.bytes).trim();
  } catch {
    throw new Error(`Rootfs image has a non-UTF-8 ${path} marker. Refusing to flash.`);
  }
}

export function assertRootfsDistro(actual: Distro, expected: Distro): void {
  if (actual !== expected) {
    throw new Error(
      `Rootfs OS mismatch. The image contains '${actual}', but you selected '${expected}'. ` +
      "Return to Configure and switch Operating system or choose the matching rootfs image."
    );
  }
}

export class Ext4SeedWasm {
  private readonly exports: Ext4WasmExports;
  private activeStore: SparseBlockStore | null = null;
  private lastIoError: Error | null = null;

  private constructor(exports: Ext4WasmExports) {
    this.exports = exports;
  }

  static async create(wasmSource: BufferSource | WebAssembly.Module | string): Promise<Ext4SeedWasm> {
    let memRef: WebAssembly.Memory | null = null;
    const holder: { instance: Ext4SeedWasm | null } = { instance: null };

    const getStore = (): SparseBlockStore => {
      const s = holder.instance?.activeStore;
      if (!s) throw new Error("No active SparseBlockStore bound to ext4-seed.wasm");
      return s;
    };

    const imports: WebAssembly.Imports = {
      wasi_snapshot_preview1: createMinimalWasiImports(() => {
        if (!memRef) throw new Error("WASM memory accessed before instantiation");
        return memRef;
      }),
      env: {
        js_bytes_read: (offLo: number, offHi: number, len: number, dstPtr: number): number => {
          try {
            const store = getStore();
            const offset = (BigInt(offHi >>> 0) << 32n) | BigInt(offLo >>> 0);
            const dst = new Uint8Array(memRef!.buffer, dstPtr >>> 0, len >>> 0);
            store.readBytes(offset, dst);
            return 0;
          } catch (err) {
            if (holder.instance) {
              holder.instance.lastIoError = err instanceof Error ? err : new Error(String(err));
            }
            return -1;
          }
        },
        js_bytes_write: (offLo: number, offHi: number, len: number, srcPtr: number): number => {
          try {
            const store = getStore();
            const offset = (BigInt(offHi >>> 0) << 32n) | BigInt(offLo >>> 0);
            const src = new Uint8Array(memRef!.buffer, srcPtr >>> 0, len >>> 0);
            store.writeBytes(offset, src);
            return 0;
          } catch (err) {
            if (holder.instance) {
              holder.instance.lastIoError = err instanceof Error ? err : new Error(String(err));
            }
            return -1;
          }
        },
        js_get_image_size: (outLoPtr: number, outHiPtr: number): void => {
          const store = getStore();
          const sz = BigInt(store.logicalByteSize);
          const view = new DataView(memRef!.buffer);
          view.setUint32(outLoPtr >>> 0, Number(sz & 0xffffffffn), true);
          view.setUint32(outHiPtr >>> 0, Number((sz >> 32n) & 0xffffffffn), true);
        },
        js_flush: (): number => {
          try {
            getStore().flush();
            return 0;
          } catch (err) {
            if (holder.instance) {
              holder.instance.lastIoError = err instanceof Error ? err : new Error(String(err));
            }
            return -1;
          }
        },
      },
    };

    let wasmInstance: WebAssembly.Instance;
    if (typeof wasmSource === "string") {
      const resp = await fetch(wasmSource);
      if (!resp.ok) {
        throw new Error(`Failed to fetch ext4-seed.wasm (HTTP ${resp.status})`);
      }
      const bytes = await resp.arrayBuffer();
      const instantiated = await WebAssembly.instantiate(bytes, imports);
      wasmInstance = instantiated.instance;
    } else if (wasmSource instanceof WebAssembly.Module) {
      wasmInstance = await WebAssembly.instantiate(wasmSource, imports);
    } else {
      const instantiated = await WebAssembly.instantiate(wasmSource, imports);
      wasmInstance = instantiated.instance;
    }

    const exports = wasmInstance.exports as unknown as Ext4WasmExports;
    memRef = exports.memory;
    exports._initialize?.();
    const bridge = new Ext4SeedWasm(exports);
    holder.instance = bridge;
    return bridge;
  }

  private readLastError(): string {
    const ptr = this.exports.headless_last_error_ptr();
    const len = this.exports.headless_last_error_len();
    const wasmMsg =
      len > 0 ? decoder.decode(new Uint8Array(this.exports.memory.buffer, ptr, len)) : "";
    if (this.lastIoError) {
      return wasmMsg ? `${wasmMsg} (I/O: ${this.lastIoError.message})` : this.lastIoError.message;
    }
    return wasmMsg || "Unknown ext4 WASM error";
  }

  probeCapabilities(store: SparseBlockStore): RootfsCapabilities {
    validateExt4SuperblockGeometry(store);
    this.activeStore = store;
    this.lastIoError = null;
    try {
      const mask = this.exports.headless_probe_rootfs_capabilities();
      if (mask < 0) {
        throw new Error(`Rootfs capability probe failed: ${this.readLastError()}`);
      }
      const fhsTpu = probeExt4RegularFile(store, "/usr/bin/tpu-ctl");
      const fhsMfc = probeExt4RegularFile(store, "/usr/bin/mfc-encode");
      const fhsCamera = probeExt4RegularFile(store, "/usr/bin/camera-ctl");

      const hasTpuNew = (mask & 32) !== 0 || fhsTpu;
      const hasMfcNew = (mask & 64) !== 0 || fhsMfc;
      const hasCameraNew = (mask & 128) !== 0 || fhsCamera;
      const hasTpuLegacy = (mask & 256) !== 0;
      const hasMfcLegacy = (mask & 512) !== 0;
      const hasCameraLegacy = (mask & 1024) !== 0;

      const hasTpu = (mask & 1) !== 0 || hasTpuNew;
      const hasMfc = (mask & 2) !== 0 || hasMfcNew;
      const hasCamera = (mask & 4) !== 0 || hasCameraNew;
      const hasDockerCompose = (mask & 8) !== 0;
      const hasDocker = (mask & 16) !== 0;

      const hasAnyNew = hasTpuNew || hasMfcNew || hasCameraNew;
      const hasAnyLegacy = hasTpuLegacy || hasMfcLegacy || hasCameraLegacy;
      const cliLayout: FrigateCliLayout =
        hasAnyNew && hasAnyLegacy ? "mixed" : hasAnyNew ? "descriptive" : hasAnyLegacy ? "legacy" : "none";

      const hasWave6VpuWorker =
        probeExt4RegularFile(store, "/usr/lib/headless-phone/vpu/headless-vpu-worker") ||
        probeExt4RegularFile(store, "/usr/local/lib/headless-vpu/headless-vpu-worker");
      const rawDeviceMarker = readExt4SmallTextFile(store, "/etc/headless-phone/device");
      const deviceCodename = rawDeviceMarker ? rawDeviceMarker.trim().toLowerCase() || null : null;
      const factoryUser = readMarker(store, "factory-user");
      if (factoryUser !== null && (!/^[a-z_][a-z0-9_-]{0,31}$/.test(factoryUser) || factoryUser === "root")) {
        throw new Error("Rootfs image has an invalid /etc/headless-phone/factory-user value. Refusing to flash.");
      }
      // Only a genuinely absent marker indicates a legacy default-OS (Debian) image.
      const distro = readMarker(store, "distro") ?? DEFAULT_DISTRO;
      if (!isKnownDistro(distro)) {
        throw new Error("Rootfs image has an invalid /etc/headless-phone/distro value. Refusing to flash.");
      }
      const hasDockerStack = hasDocker && hasDockerCompose;
      const supportsFrigateContainerOnly = hasDockerStack;
      const supportsFrigateExternalOnly =
        hasDockerStack &&
        ((cliLayout === "descriptive" && hasTpuNew && hasMfcNew) ||
          (cliLayout === "legacy" && hasTpuLegacy && hasMfcLegacy));
      const supportsFrigateInternalCamera =
        hasDockerStack &&
        ((cliLayout === "descriptive" && hasTpuNew && hasMfcNew && hasCameraNew) ||
          (cliLayout === "legacy" && hasTpuLegacy && hasMfcLegacy && hasCameraLegacy));
      const supportsRangoFrigateInternalCamera =
        supportsFrigateInternalCamera && cliLayout === "descriptive" && hasWave6VpuWorker;

      return {
        hasTpu,
        hasMfc,
        hasCamera,
        hasWave6VpuWorker,
        hasDockerCompose,
        hasDocker,
        deviceCodename,
        factoryUser,
        distro,
        cliLayout,
        supportsFrigateContainerOnly,
        supportsFrigateExternalOnly,
        supportsFrigateInternalCamera,
        supportsRangoFrigateInternalCamera,
      };
    } finally {
      this.activeStore = null;
    }
  }

  injectNoCloudSeed(store: SparseBlockStore, files: NoCloudSeedFiles): void {
    this.activeStore = store;
    this.lastIoError = null;

    const metaBytes = encoder.encode(files["meta-data"]);
    const userBytes = encoder.encode(files["user-data"]);
    const netBytes = files["network-config"] ? encoder.encode(files["network-config"]) : null;

    const metaPtr = this.exports.malloc(metaBytes.byteLength);
    const userPtr = this.exports.malloc(userBytes.byteLength);
    const netPtr = netBytes && netBytes.byteLength > 0 ? this.exports.malloc(netBytes.byteLength) : 0;

    try {
      if (!metaPtr || !userPtr || (netBytes && netBytes.byteLength > 0 && !netPtr)) {
        throw new Error("Out of WASM heap memory allocating NoCloud seed buffers");
      }

      new Uint8Array(this.exports.memory.buffer, metaPtr, metaBytes.byteLength).set(metaBytes);
      new Uint8Array(this.exports.memory.buffer, userPtr, userBytes.byteLength).set(userBytes);
      if (netBytes && netBytes.byteLength > 0 && netPtr) {
        new Uint8Array(this.exports.memory.buffer, netPtr, netBytes.byteLength).set(netBytes);
      }

      const rc = this.exports.headless_inject_nocloud_seed(
        metaPtr,
        metaBytes.byteLength,
        userPtr,
        userBytes.byteLength,
        netPtr,
        netBytes ? netBytes.byteLength : 0
      );

      if (rc !== 0) {
        throw new Error(`ext4 NoCloud seed injection failed (rc=${rc}): ${this.readLastError()}`);
      }
    } finally {
      if (metaPtr) this.exports.free(metaPtr);
      if (userPtr) this.exports.free(userPtr);
      if (netPtr) this.exports.free(netPtr);
      this.activeStore = null;
    }
  }
}
