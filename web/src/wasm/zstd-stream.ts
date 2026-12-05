/**
 * Streaming Zstandard decoder backed by zstd-stream.wasm (Meta libzstd 1.5.7, capped at 32 MiB window).
 */

import { createMinimalWasiImports } from "./wasi-stubs";

interface ZstdWasmExports {
  memory: WebAssembly.Memory;
  _initialize?: () => void;
  malloc(size: number): number;
  free(ptr: number): void;
  zstd_init(): number;
  zstd_reset(): number;
  zstd_decompress_step(inPtr: number, inLen: number, outPtr: number, outCap: number): number;
  zstd_get_last_in_consumed(): number;
  zstd_get_last_out_produced(): number;
  zstd_get_last_hint(): number;
  zstd_free(): void;
}

const IN_BUF_SIZE = 128 * 1024;
const OUT_BUF_SIZE = 256 * 1024;

export class ZstdStreamDecoder {
  private readonly exports: ZstdWasmExports;
  private readonly inPtr: number;
  private readonly outPtr: number;
  private frameComplete = true;
  private sawAnyBytes = false;
  private disposed = false;

  private constructor(exports: ZstdWasmExports) {
    this.exports = exports;
    const rc = this.exports.zstd_init();
    if (rc !== 0) {
      throw new Error(`zstd_init() failed with code ${rc}`);
    }
    this.inPtr = this.exports.malloc(IN_BUF_SIZE);
    this.outPtr = this.exports.malloc(OUT_BUF_SIZE);
    if (!this.inPtr || !this.outPtr) {
      throw new Error("Failed to allocate WASM Zstd streaming I/O buffers");
    }
  }

  static async create(wasmSource: BufferSource | WebAssembly.Module | string): Promise<ZstdStreamDecoder> {
    let memRef: WebAssembly.Memory | null = null;
    const imports: WebAssembly.Imports = {
      wasi_snapshot_preview1: createMinimalWasiImports(() => {
        if (!memRef) throw new Error("WASM memory accessed before instantiation");
        return memRef;
      }),
    };

    let instance: WebAssembly.Instance;
    if (typeof wasmSource === "string") {
      const resp = await fetch(wasmSource);
      if (!resp.ok) {
        throw new Error(`Failed to fetch zstd-stream.wasm (HTTP ${resp.status})`);
      }
      const bytes = await resp.arrayBuffer();
      const instantiated = await WebAssembly.instantiate(bytes, imports);
      instance = instantiated.instance;
    } else if (wasmSource instanceof WebAssembly.Module) {
      instance = await WebAssembly.instantiate(wasmSource, imports);
    } else {
      const instantiated = await WebAssembly.instantiate(wasmSource, imports);
      instance = instantiated.instance;
    }

    const exports = instance.exports as unknown as ZstdWasmExports;
    memRef = exports.memory;
    exports._initialize?.();
    return new ZstdStreamDecoder(exports);
  }

  /**
   * Feed a compressed Zstandard chunk and invoke `onOutput` for each decompressed slice.
   * Note: the Uint8Array passed to `onOutput` is a copy safe to retain or stream downstream.
   */
  push(chunk: Uint8Array, onOutput: (decompressed: Uint8Array) => void): void {
    if (this.disposed) {
      throw new Error("ZstdStreamDecoder has already been disposed");
    }
    if (chunk.byteLength === 0) return;
    this.sawAnyBytes = true;

    let offset = 0;
    while (offset < chunk.byteLength) {
      const take = Math.min(IN_BUF_SIZE, chunk.byteLength - offset);
      new Uint8Array(this.exports.memory.buffer, this.inPtr, take).set(
        chunk.subarray(offset, offset + take)
      );

      let localInPos = 0;
      while (localInPos < take) {
        const rc = this.exports.zstd_decompress_step(
          this.inPtr + localInPos,
          take - localInPos,
          this.outPtr,
          OUT_BUF_SIZE
        );
        if (rc < 0) {
          throw new Error(`Zstandard decompression failed (code ${rc}; corrupt stream or >32 MiB window)`);
        }

        const consumed = this.exports.zstd_get_last_in_consumed();
        const produced = this.exports.zstd_get_last_out_produced();
        this.frameComplete = rc === 0;

        if (produced > 0) {
          const outCopy = new Uint8Array(this.exports.memory.buffer, this.outPtr, produced).slice();
          onOutput(outCopy);
        }

        if (consumed === 0 && produced === 0) {
          throw new Error("Zstandard decoder made zero progress on non-empty input");
        }
        localInPos += consumed;
      }

      offset += take;
    }
  }

  finish(): void {
    if (this.disposed) return;
    if (!this.sawAnyBytes) {
      throw new Error("Empty Zstandard input stream");
    }
    if (!this.frameComplete) {
      throw new Error("Truncated Zstandard frame: stream ended before frame completion");
    }
  }

  reset(): void {
    if (this.disposed) return;
    const rc = this.exports.zstd_reset();
    if (rc !== 0) {
      throw new Error(`zstd_reset() failed with code ${rc}`);
    }
    this.frameComplete = true;
    this.sawAnyBytes = false;
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.exports.zstd_free();
    this.exports.free(this.inPtr);
    this.exports.free(this.outPtr);
  }
}
