/**
 * Minimal WASI preview1 stubs for standalone wasm32-wasi reactor modules
 * (zstd-stream.wasm and ext4-seed.wasm). Neither module touches host filesystems
 * or networking; ext4-seed performs all I/O strictly through explicit `env.js_*` callbacks.
 */

export function createMinimalWasiImports(getMemory: () => WebAssembly.Memory): WebAssembly.ModuleImports {
  const ENOSYS = 52;
  const EBADF = 8;

  return {
    args_get: () => 0,
    args_sizes_get: (argcPtr: number, argvBufSizePtr: number) => {
      const view = new DataView(getMemory().buffer);
      view.setUint32(argcPtr, 0, true);
      view.setUint32(argvBufSizePtr, 0, true);
      return 0;
    },
    environ_get: () => 0,
    environ_sizes_get: (countPtr: number, bufSizePtr: number) => {
      const view = new DataView(getMemory().buffer);
      view.setUint32(countPtr, 0, true);
      view.setUint32(bufSizePtr, 0, true);
      return 0;
    },
    clock_time_get: (_clockId: number, _precision: bigint, timeOutPtr: number) => {
      const view = new DataView(getMemory().buffer);
      // Deterministic millisecond wall clock in nanoseconds
      const ns = BigInt(Date.now()) * 1_000_000n;
      view.setBigUint64(timeOutPtr, ns, true);
      return 0;
    },
    clock_res_get: (_clockId: number, resOutPtr: number) => {
      const view = new DataView(getMemory().buffer);
      view.setBigUint64(resOutPtr, 1_000_000n, true);
      return 0;
    },
    fd_close: () => 0,
    fd_fdstat_get: () => EBADF,
    fd_fdstat_set_flags: () => EBADF,
    fd_prestat_get: () => EBADF,
    fd_prestat_dir_name: () => EBADF,
    fd_read: () => EBADF,
    fd_seek: () => EBADF,
    fd_sync: () => 0,
    fd_write: (fd: number, iovsPtr: number, iovsLen: number, nwrittenPtr: number) => {
      // Discard stdout/stderr cleanly (preventing libc print failures)
      if (fd !== 1 && fd !== 2) return EBADF;
      const view = new DataView(getMemory().buffer);
      let total = 0;
      for (let i = 0; i < iovsLen; i += 1) {
        total += view.getUint32(iovsPtr + i * 8 + 4, true);
      }
      view.setUint32(nwrittenPtr, total, true);
      return 0;
    },
    path_open: () => ENOSYS,
    path_filestat_get: () => ENOSYS,
    proc_exit: (code: number) => {
      throw new Error(`WASM module invoked proc_exit(${code})`);
    },
    random_get: (bufPtr: number, bufLen: number) => {
      const target = new Uint8Array(getMemory().buffer, bufPtr, bufLen);
      if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
        // crypto.getRandomValues caps at 65536 bytes per call
        for (let off = 0; off < bufLen; off += 65536) {
          crypto.getRandomValues(target.subarray(off, Math.min(bufLen, off + 65536)));
        }
      } else {
        target.fill(0x5a);
      }
      return 0;
    },
    sched_yield: () => 0,
    poll_oneoff: () => ENOSYS,
  };
}

/**
 * Instantiate a standalone wasm32-wasi reactor module from a URL, pre-compiled WebAssembly.Module,
 * or raw BufferSource, binding minimal WASI preview1 stubs and calling `_initialize()` if exported.
 */
export async function instantiateWasiReactor<
  TExports extends { memory: WebAssembly.Memory; _initialize?: () => void },
>(
  wasmSource: BufferSource | WebAssembly.Module | string,
  label: string,
  extraImports?: (getMemory: () => WebAssembly.Memory) => WebAssembly.Imports
): Promise<TExports> {
  let memRef: WebAssembly.Memory | null = null;
  const getMemory = (): WebAssembly.Memory => {
    if (!memRef) throw new Error("WASM memory accessed before instantiation");
    return memRef;
  };
  const imports: WebAssembly.Imports = {
    wasi_snapshot_preview1: createMinimalWasiImports(getMemory),
    ...(extraImports ? extraImports(getMemory) : {}),
  };

  let instance: WebAssembly.Instance;
  if (typeof wasmSource === "string") {
    const resp = await fetch(wasmSource);
    if (!resp.ok) {
      throw new Error(`Failed to fetch ${label} (HTTP ${resp.status})`);
    }
    const bytes = await resp.arrayBuffer();
    instance = (await WebAssembly.instantiate(bytes, imports)).instance;
  } else if (wasmSource instanceof WebAssembly.Module) {
    instance = await WebAssembly.instantiate(wasmSource, imports);
  } else {
    instance = (await WebAssembly.instantiate(wasmSource, imports)).instance;
  }

  const exports = instance.exports as unknown as TExports;
  memRef = exports.memory;
  exports._initialize?.();
  return exports;
}
