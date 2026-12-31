/**
 * Typed main-thread RPC client for image-pipeline.worker.ts.
 */

import type {
  BootBundleResult,
  UserdataPrepareResult,
  WorkerProgressEvent,
  WorkerRequest,
  WorkerResponse,
} from "./protocol";

type DistributiveOmit<T, K extends PropertyKey> = T extends unknown ? Omit<T, K> : never;
type WorkerRequestPayload = DistributiveOmit<WorkerRequest, "id">;
type WorkerRequestParams<T extends WorkerRequest["type"]> = Omit<Extract<WorkerRequest, { type: T }>, "id" | "type">;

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
      this.terminated = true;
      this.rejectAllPending(new Error(ev.message || "Image pipeline Web Worker crashed"));
    };
  }

  private rejectAllPending(err: Error): void {
    for (const entry of this.pending.values()) {
      entry.reject(err);
    }
    this.pending.clear();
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
    params: WorkerRequestParams<"prepare_boot_bundle">,
    onProgress?: (ev: WorkerProgressEvent) => void
  ): Promise<BootBundleResult> {
    return this.call({ ...params, type: "prepare_boot_bundle" }, onProgress);
  }

  prepareUserdata(
    params: WorkerRequestParams<"prepare_userdata">,
    onProgress?: (ev: WorkerProgressEvent) => void
  ): Promise<UserdataPrepareResult> {
    return this.call({ ...params, type: "prepare_userdata" }, onProgress);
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
    this.rejectAllPending(new Error(reason));
    this.worker.terminate();
  }

  terminate(): void {
    this.abortAndTerminate("Image pipeline worker was terminated");
  }
}
