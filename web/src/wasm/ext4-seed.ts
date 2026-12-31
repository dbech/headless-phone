/**
 * TypeScript bridge to ext4-seed.wasm (e2fsprogs 1.47.2 libext2fs + checked 64-bit byte I/O).
 *
 * Runs synchronously over a SparseBlockStore (backed by OPFS SyncAccessHandle in the Worker
 * or MemoryBackingStore in Vitest/Node tests) to:
 *   1. Probe rootfs accelerator, Docker & marker capabilities via libext2fs
 *   2. Inject & byte-for-byte verify cloud-init NoCloud seed files (headless_inject_nocloud_seed)
 */

import { USERNAME_RE } from "../config/schema";
import type { NoCloudSeedFiles } from "../config/seed";
import type { SparseBlockStore } from "../storage/sparse-store";
import { DEFAULT_DISTRO, isKnownDistro, type Distro } from "../types/devices";
import { instantiateWasiReactor } from "./wasi-stubs";

interface Ext4WasmExports {
  memory: WebAssembly.Memory;
  _initialize?: () => void;
  malloc(size: number): number;
  free(ptr: number): void;
  headless_probe_rootfs_capabilities(): number;
  headless_read_regular_file(
    pathPtr: number,
    pathLen: number,
    outPtr: number,
    maxBytes: number,
    outLenPtr: number
  ): number;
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

export type Ext4RegularFileReadResult =
  | { status: "ok"; bytes: Uint8Array }
  | { status: "absent"; bytes: null }
  | { status: "invalid" | "oversized" | "unreadable"; bytes: null };

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8");
const strictUtf8Decoder = new TextDecoder("utf-8", { fatal: true });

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
    const holder: { instance: Ext4SeedWasm | null } = { instance: null };

    const getStore = (): SparseBlockStore => {
      const s = holder.instance?.activeStore;
      if (!s) throw new Error("No active SparseBlockStore bound to ext4-seed.wasm");
      return s;
    };

    const exports = await instantiateWasiReactor<Ext4WasmExports>(wasmSource, "ext4-seed.wasm", (getMemory) => ({
      env: {
        js_bytes_read: (offLo: number, offHi: number, len: number, dstPtr: number): number => {
          try {
            const store = getStore();
            const offset = (BigInt(offHi >>> 0) << 32n) | BigInt(offLo >>> 0);
            const dst = new Uint8Array(getMemory().buffer, dstPtr >>> 0, len >>> 0);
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
            const src = new Uint8Array(getMemory().buffer, srcPtr >>> 0, len >>> 0);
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
          const view = new DataView(getMemory().buffer);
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
    }));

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

  private readBoundRegularFile(absPath: string, maxBytes: number): Ext4RegularFileReadResult {
    const pathBytes = encoder.encode(absPath);
    const pathPtr = this.exports.malloc(pathBytes.byteLength);
    const outPtr = maxBytes > 0 ? this.exports.malloc(maxBytes) : 0;
    const outLenPtr = this.exports.malloc(4);
    try {
      if (!pathPtr || !outLenPtr || (maxBytes > 0 && !outPtr)) {
        throw new Error("Out of WASM heap memory allocating ext4 read buffers");
      }
      new Uint8Array(this.exports.memory.buffer, pathPtr, pathBytes.byteLength).set(pathBytes);
      const rc = this.exports.headless_read_regular_file(
        pathPtr,
        pathBytes.byteLength,
        outPtr,
        maxBytes,
        outLenPtr
      );
      if (rc === 1) return { status: "absent", bytes: null };
      if (rc === -1) return { status: "invalid", bytes: null };
      if (rc === -2) return { status: "oversized", bytes: null };
      if (rc !== 0) return { status: "unreadable", bytes: null };
      const byteLen = new DataView(this.exports.memory.buffer).getUint32(outLenPtr, true);
      const bytes =
        byteLen > 0 ? new Uint8Array(this.exports.memory.buffer, outPtr, byteLen).slice() : new Uint8Array(0);
      return { status: "ok", bytes };
    } finally {
      if (pathPtr) this.exports.free(pathPtr);
      if (outPtr) this.exports.free(outPtr);
      if (outLenPtr) this.exports.free(outLenPtr);
    }
  }

  readRegularFile(store: SparseBlockStore, absPath: string, maxBytes = 65536): Ext4RegularFileReadResult {
    this.activeStore = store;
    this.lastIoError = null;
    try {
      return this.readBoundRegularFile(absPath, maxBytes);
    } finally {
      this.activeStore = null;
    }
  }

  private readBoundMarker(name: string): string | null {
    const path = `/etc/headless-phone/${name}`;
    const lookup = this.readBoundRegularFile(path, 64);
    if (lookup.status === "absent") return null;
    if (lookup.status !== "ok") {
      throw new Error(`Rootfs image has an invalid or unreadable ${path} marker (${lookup.status}). Refusing to flash.`);
    }
    try {
      return strictUtf8Decoder.decode(lookup.bytes).trim();
    } catch {
      throw new Error(`Rootfs image has a non-UTF-8 ${path} marker. Refusing to flash.`);
    }
  }

  probeCapabilities(store: SparseBlockStore): RootfsCapabilities {
    this.activeStore = store;
    this.lastIoError = null;
    try {
      const mask = this.exports.headless_probe_rootfs_capabilities();
      if (mask < 0) {
        throw new Error(`Rootfs capability probe failed: ${this.readLastError()}`);
      }

      const hasTpuNew = (mask & 32) !== 0;
      const hasMfcNew = (mask & 64) !== 0;
      const hasCameraNew = (mask & 128) !== 0;
      const hasTpuLegacy = (mask & 256) !== 0;
      const hasMfcLegacy = (mask & 512) !== 0;
      const hasCameraLegacy = (mask & 1024) !== 0;

      const hasTpu = (mask & 1) !== 0;
      const hasMfc = (mask & 2) !== 0;
      const hasCamera = (mask & 4) !== 0;
      const hasDockerCompose = (mask & 8) !== 0;
      const hasDocker = (mask & 16) !== 0;
      const hasWave6VpuWorker = (mask & 2048) !== 0;

      const hasAnyNew = hasTpuNew || hasMfcNew || hasCameraNew;
      const hasAnyLegacy = hasTpuLegacy || hasMfcLegacy || hasCameraLegacy;
      const cliLayout: FrigateCliLayout =
        hasAnyNew && hasAnyLegacy ? "mixed" : hasAnyNew ? "descriptive" : hasAnyLegacy ? "legacy" : "none";

      const deviceRes = this.readBoundRegularFile("/etc/headless-phone/device", 256);
      const rawDeviceMarker = deviceRes.status === "ok" ? decoder.decode(deviceRes.bytes) : null;
      const deviceCodename = rawDeviceMarker ? rawDeviceMarker.trim().toLowerCase() || null : null;

      const factoryUser = this.readBoundMarker("factory-user");
      if (factoryUser !== null && (!USERNAME_RE.test(factoryUser) || factoryUser === "root")) {
        throw new Error("Rootfs image has an invalid /etc/headless-phone/factory-user value. Refusing to flash.");
      }
      // Only a genuinely absent marker indicates a legacy default-OS (Debian) image.
      const distro = this.readBoundMarker("distro") ?? DEFAULT_DISTRO;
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
