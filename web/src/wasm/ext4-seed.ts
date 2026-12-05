/**
 * TypeScript bridge to ext4-seed.wasm (e2fsprogs 1.47.2 libext2fs + checked 64-bit byte I/O).
 *
 * Runs synchronously over a SparseBlockStore (backed by OPFS SyncAccessHandle in the Worker
 * or MemoryBackingStore in Vitest/Node tests) to:
 *   1. Probe rootfs accelerator & Docker capabilities (headless_probe_rootfs_capabilities)
 *   2. Inject & byte-for-byte verify cloud-init NoCloud seed files (headless_inject_nocloud_seed)
 */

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
  hasDockerCompose: boolean;
  hasDocker: boolean;
  cliLayout: FrigateCliLayout;
  supportsFrigateExternalOnly: boolean;
  supportsFrigateInternalCamera: boolean;
}

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8");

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
    this.activeStore = store;
    this.lastIoError = null;
    try {
      const mask = this.exports.headless_probe_rootfs_capabilities();
      if (mask < 0) {
        throw new Error(`Rootfs capability probe failed: ${this.readLastError()}`);
      }
      const hasTpu = (mask & 1) !== 0;
      const hasMfc = (mask & 2) !== 0;
      const hasCamera = (mask & 4) !== 0;
      const hasDockerCompose = (mask & 8) !== 0;
      const hasDocker = (mask & 16) !== 0;
      const hasTpuNew = (mask & 32) !== 0;
      const hasMfcNew = (mask & 64) !== 0;
      const hasCameraNew = (mask & 128) !== 0;
      const hasTpuLegacy = (mask & 256) !== 0;
      const hasMfcLegacy = (mask & 512) !== 0;
      const hasCameraLegacy = (mask & 1024) !== 0;

      const hasAnyNew = hasTpuNew || hasMfcNew || hasCameraNew;
      const hasAnyLegacy = hasTpuLegacy || hasMfcLegacy || hasCameraLegacy;
      const cliLayout: FrigateCliLayout =
        hasAnyNew && hasAnyLegacy ? "mixed" : hasAnyNew ? "descriptive" : hasAnyLegacy ? "legacy" : "none";

      const hasDockerStack = hasDocker && hasDockerCompose;
      const supportsFrigateExternalOnly =
        hasDockerStack &&
        ((cliLayout === "descriptive" && hasTpuNew && hasMfcNew) ||
          (cliLayout === "legacy" && hasTpuLegacy && hasMfcLegacy));
      const supportsFrigateInternalCamera =
        hasDockerStack &&
        ((cliLayout === "descriptive" && hasTpuNew && hasMfcNew && hasCameraNew) ||
          (cliLayout === "legacy" && hasTpuLegacy && hasMfcLegacy && hasCameraLegacy));

      return {
        hasTpu,
        hasMfc,
        hasCamera,
        hasDockerCompose,
        hasDocker,
        cliLayout,
        supportsFrigateExternalOnly,
        supportsFrigateInternalCamera,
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
