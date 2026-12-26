/**
 * Typed main-thread RPC client for image-pipeline.worker.ts.
 */

import type { NoCloudSeedFiles } from "../config/seed";
import type { DevicePartitionLimits, Distro } from "../types/devices";
import type {
  BootBundleResult,
  UserdataPrepareResult,
  WorkerProgressEvent,
  WorkerRequest,
  WorkerResponse,
} from "./protocol";

type DistributiveOmit<T, K extends PropertyKey> = T extends unknown ? Omit<T, K> : never;
type WorkerRequestPayload = DistributiveOmit<WorkerRequest, "id">;

interface PendingCall {
  resolve: (val: unknown) => void;
  reject: (err: Error) => void;
  onProgress?: (ev: WorkerProgressEvent) => void;
}

export class ImagePipelineClient {
  private worker: Worker;
  private terminated = false;
  private nextId = 1;
  private readonly pending = new Map<number, PendingCall>();

  constructor() {
    this.worker = new Worker(new URL("./image-pipeline.worker.ts", import.meta.url), {
      type: "module",
    });
    this.worker.onmessage = (event: MessageEvent<WorkerResponse>) => {
      const msg = event.data;
      if (msg.type === "progress") {
        this.pending.get(msg.requestId)?.onProgress?.(msg);
        return;
      }
      const entry = this.pending.get(msg.id);
      if (!entry) return;
      this.pending.delete(msg.id);
      if (msg.type === "ok") {
        entry.resolve(msg.payload);
      } else {
        entry.reject(new Error(msg.message));
      }
    };
    this.worker.onerror = (ev) => {
      const err = new Error(ev.message || "Image pipeline Web Worker crashed");
      for (const entry of this.pending.values()) {
        entry.reject(err);
      }
      this.pending.clear();
    };
  }

  private call<T>(
    req: WorkerRequestPayload,
    onProgress?: (ev: WorkerProgressEvent) => void
  ): Promise<T> {
    if (this.terminated) {
      return Promise.reject(new Error("Image pipeline worker was terminated"));
    }
    const id = this.nextId;
    this.nextId += 1;
    return new Promise<T>((resolve, reject) => {
      this.pending.set(id, {
        resolve: resolve as (val: unknown) => void,
        reject,
        onProgress,
      });
      this.worker.postMessage({ ...req, id });
    });
  }

  sweepStaleScratch(): Promise<{ removed: number }> {
    return this.call({ type: "sweep_stale" });
  }

  prepareBootBundle(
    params: {
      source:
        | { kind: "url"; url: string; expectedSize?: number; expectedSha256?: string }
        | { kind: "file"; file: File; expectedSha256?: string };
      expectedDevice?: string;
      connectedProduct?: string;
      partitionLimits: DevicePartitionLimits;
      requireInitBoot: boolean;
      requireVendorBoot: boolean;
      requireVendorKernelBoot: boolean;
      requireDtbo: boolean;
    },
    onProgress?: (ev: WorkerProgressEvent) => void
  ): Promise<BootBundleResult> {
    return this.call(
      {
        type: "prepare_boot_bundle",
        source: params.source,
        expectedDevice: params.expectedDevice,
        connectedProduct: params.connectedProduct,
        partitionLimits: params.partitionLimits,
        requireInitBoot: params.requireInitBoot,
        requireVendorBoot: params.requireVendorBoot,
        requireVendorKernelBoot: params.requireVendorKernelBoot,
        requireDtbo: params.requireDtbo,
      },
      onProgress
    );
  }

  prepareUserdata(
    params: {
      source:
        | { kind: "url"; url: string; format: "simg.zst"; expectedSize?: number; expectedSha256?: string }
        | { kind: "file"; file: File; format: "simg.zst" | "simg" | "ext4"; expectedSha256?: string };
      maxLogicalBytes: number;
      maxDownloadSize: number;
      expectedDevice?: string;
      expectedDistro: Distro;
      seedFiles?: NoCloudSeedFiles;
      seedAccountCheck?: { username: string; hasCredentials: boolean };
      requireFrigateCaps?: { internalCamera: boolean; pinnedRef?: string; deviceSoc?: string };
    },
    onProgress?: (ev: WorkerProgressEvent) => void
  ): Promise<UserdataPrepareResult> {
    return this.call(
      {
        type: "prepare_userdata",
        source: params.source,
        maxLogicalBytes: params.maxLogicalBytes,
        maxDownloadSize: params.maxDownloadSize,
        expectedDevice: params.expectedDevice,
        expectedDistro: params.expectedDistro,
        seedFiles: params.seedFiles,
        seedAccountCheck: params.seedAccountCheck,
        requireFrigateCaps: params.requireFrigateCaps,
      },
      onProgress
    );
  }

  /**
   * Stream a single pre-planned resparse piece in bounded 1 MiB slices (double-buffered by consumer).
   */
  async *streamResparsePiece(pieceIndex: number, sliceBytes = 1024 * 1024): AsyncGenerator<Uint8Array> {
    await this.call({ type: "open_piece_stream", pieceIndex, sliceBytes });
    while (true) {
      const res = await this.call<{ done: boolean; slice?: Uint8Array }>({
        type: "next_piece_slice",
      });
      if (res.done || !res.slice) break;
      yield res.slice;
    }
  }

  async cleanup(): Promise<void> {
    await this.call({ type: "cleanup" }).catch(() => undefined);
  }

  abortAndTerminate(reason = "Cancelled by user"): void {
    this.terminated = true;
    const err = new Error(reason);
    for (const entry of this.pending.values()) {
      entry.reject(err);
    }
    this.pending.clear();
    this.worker.terminate();
  }

  terminate(): void {
    this.terminated = true;
    this.worker.terminate();
  }
}
