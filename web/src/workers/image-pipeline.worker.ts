/// <reference lib="webworker" />

/**
 * Dedicated Web Worker for streaming download, SHA-256 verification, Zstd decompression,
 * tar extraction, OPFS sparse block staging, WASM libext2fs NoCloud seed injection, and
 * bounded-slice resparse streaming for WebUSB fastboot.
 */

import { buildBootBundleWantedFiles, finalizeBootBundle } from "../archive/boot-bundle";
import { StreamingTarExtractor } from "../archive/tar";
import { checkFrigatePinCompatibility, LEGACY_FACTORY_USER } from "../config/schema";
import { isTensorFrigateSoc } from "../types/devices";
import { assertSha256Match, StreamingSha256 } from "../crypto/sha256";
import {
  OpfsSyncBackingStore,
  RawExt4BlockWriter,
  SparseBlockStore,
  StreamingSparseDecoder,
  type ResparsePiece,
} from "../storage/sparse-store";
import { assertRootfsDistro, Ext4SeedWasm } from "../wasm/ext4-seed";
import { ZstdStreamDecoder } from "../wasm/zstd-stream";
import ext4WasmUrl from "../wasm/ext4-seed.wasm?url";
import zstdWasmUrl from "../wasm/zstd-stream.wasm?url";
import type {
  BootBundleResult,
  UserdataPrepareResult,
  WorkerProgressEvent,
  WorkerRequest,
  WorkerResponse,
} from "./protocol";

const SCRATCH_PREFIX = "headless-scratch-";
const SCRATCH_SUFFIX = ".bin";
/** Cap sparse resparse pieces at 256 MiB even on bootloaders advertising larger limits (e.g. 768 MiB on SM8450) for smoother USB transfers. */
const MAX_WEBUSB_SPARSE_PIECE_BYTES = 256 * 1024 * 1024;

let zstdDecoderPromise: Promise<ZstdStreamDecoder> | null = null;
let ext4WasmPromise: Promise<Ext4SeedWasm> | null = null;

let activeBacking: OpfsSyncBackingStore | null = null;
let activeStore: SparseBlockStore | null = null;
let activeScratchName: string | null = null;
let activePieces: ResparsePiece[] = [];
let activeSliceIterator: Generator<Uint8Array> | null = null;

function getZstd(): Promise<ZstdStreamDecoder> {
  if (!zstdDecoderPromise) {
    const pending = ZstdStreamDecoder.create(zstdWasmUrl);
    zstdDecoderPromise = pending;
    pending.catch(() => {
      if (zstdDecoderPromise === pending) zstdDecoderPromise = null;
    });
  }
  return zstdDecoderPromise;
}

function getExt4(): Promise<Ext4SeedWasm> {
  if (!ext4WasmPromise) {
    const pending = Ext4SeedWasm.create(ext4WasmUrl);
    ext4WasmPromise = pending;
    pending.catch(() => {
      if (ext4WasmPromise === pending) ext4WasmPromise = null;
    });
  }
  return ext4WasmPromise;
}

function postProgress(ev: Omit<WorkerProgressEvent, "type">): void {
  const msg: WorkerProgressEvent = { type: "progress", ...ev };
  self.postMessage(msg);
}

async function sweepStaleScratchFiles(): Promise<number> {
  if (!navigator.storage || typeof navigator.storage.getDirectory !== "function") {
    return 0;
  }
  const root = await navigator.storage.getDirectory();
  let removed = 0;
  // TypeScript's lib.webworker FileSystemDirectoryHandle supports async iteration in Chromium.
  const iter = (root as unknown as { entries?: () => AsyncIterable<[string, FileSystemHandle]> }).entries?.();
  if (!iter) return 0;
  for await (const [name] of iter) {
    if (name.startsWith(SCRATCH_PREFIX) && name.endsWith(SCRATCH_SUFFIX) && name !== activeScratchName) {
      await root.removeEntry(name).catch(() => undefined);
      removed += 1;
    }
  }
  return removed;
}

async function cleanupActiveStore(): Promise<void> {
  activeSliceIterator = null;
  activePieces = [];
  const toClose = activeStore ?? activeBacking;
  activeStore = null;
  activeBacking = null;
  if (toClose) {
    try {
      toClose.close();
    } catch {
      // Ignore close errors during cleanup
    }
  }
  if (activeScratchName && navigator.storage?.getDirectory) {
    const nameToRemove = activeScratchName;
    activeScratchName = null;
    try {
      const root = await navigator.storage.getDirectory();
      await root.removeEntry(nameToRemove);
    } catch {
      // Best-effort cleanup
    }
  }
}

async function createSessionOpfsBacking(): Promise<{ backing: OpfsSyncBackingStore; name: string }> {
  if (!navigator.storage || typeof navigator.storage.getDirectory !== "function") {
    throw new Error(
      "Origin Private File System (OPFS) is unavailable in this browser context. Use Chromium over HTTPS or localhost."
    );
  }
  const root = await navigator.storage.getDirectory();
  const uuid =
    typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
          b.toString(16).padStart(2, "0")
        ).join("");
  const name = `${SCRATCH_PREFIX}${uuid}${SCRATCH_SUFFIX}`;
  const fileHandle = await root.getFileHandle(name, { create: true });
  const syncHandle = await (
    fileHandle as unknown as { createSyncAccessHandle: () => Promise<FileSystemSyncAccessHandle> }
  ).createSyncAccessHandle();
  syncHandle.truncate(0);
  return { backing: new OpfsSyncBackingStore(syncHandle), name };
}

async function openInputStream(
  source:
    | { kind: "url"; url: string; expectedSize?: number }
    | { kind: "file"; file: File }
): Promise<{ reader: ReadableStreamDefaultReader<Uint8Array>; totalBytes: number }> {
  if (source.kind === "file") {
    return {
      reader: source.file.stream().getReader(),
      totalBytes: source.file.size,
    };
  }
  const resp = await fetch(source.url, { method: "GET", credentials: "same-origin" });
  if (!resp.ok) {
    throw new Error(`Download failed for ${source.url}: HTTP ${resp.status}`);
  }
  if (!resp.body) {
    throw new Error(`Download returned empty body for ${source.url}`);
  }
  const hdrLen =
    resp.headers.get("Content-Length") ?? resp.headers.get("X-Expected-Content-Length");
  const parsedLen = hdrLen && /^[0-9]+$/.test(hdrLen.trim()) ? Number.parseInt(hdrLen.trim(), 10) : 0;
  const totalBytes = parsedLen > 0 ? parsedLen : (source.expectedSize ?? 0);
  return { reader: resp.body.getReader(), totalBytes };
}

async function handlePrepareBootBundle(
  req: Extract<WorkerRequest, { type: "prepare_boot_bundle" }>
): Promise<{ result: BootBundleResult; transferables: Transferable[] }> {
  const zstd = await getZstd();
  zstd.reset();

  const wanted = buildBootBundleWantedFiles(req.partitionLimits);
  const tar = new StreamingTarExtractor({ wantedFiles: wanted, maxEntries: 256 });
  const outerHasher = new StreamingSha256();

  const { reader, totalBytes } = await openInputStream(req.source);
  let loaded = 0;
  let lastProgressAt = 0;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    if (!value || value.byteLength === 0) continue;

    outerHasher.update(value);
    zstd.push(value, (decompressed) => {
      tar.push(decompressed);
    });

    loaded += value.byteLength;
    const now = performance.now();
    if (now - lastProgressAt >= 80 || (totalBytes > 0 && loaded >= totalBytes)) {
      lastProgressAt = now;
      postProgress({
        requestId: req.id,
        stage: req.source.kind === "url" ? "downloading" : "extracting",
        loadedBytes: loaded,
        totalBytes,
        detail: "Streaming & verifying boot bundle",
      });
    }
  }

  zstd.finish();
  const outerSha256 = outerHasher.digestHex();
  let outerVerified = false;
  if (req.source.expectedSha256) {
    postProgress({
      requestId: req.id,
      stage: "verifying",
      loadedBytes: loaded,
      totalBytes: totalBytes || loaded,
      detail: "Checking outer boot bundle SHA-256",
    });
    assertSha256Match("boot bundle archive", outerSha256, req.source.expectedSha256);
    outerVerified = true;
  }

  const extracted = tar.finish();
  return finalizeBootBundle(extracted, {
    expectedDevice: req.expectedDevice,
    connectedProduct: req.connectedProduct,
    requireInitBoot: req.requireInitBoot,
    requireVendorBoot: req.requireVendorBoot,
    requireVendorKernelBoot: req.requireVendorKernelBoot,
    requireDtbo: req.requireDtbo,
    outerSha256,
    outerVerified,
  });
}

async function handlePrepareUserdata(
  req: Extract<WorkerRequest, { type: "prepare_userdata" }>
): Promise<UserdataPrepareResult> {
  await cleanupActiveStore();

  const { backing, name } = await createSessionOpfsBacking();
  activeBacking = backing;
  activeScratchName = name;

  try {
    const outerHasher = new StreamingSha256();
    const { reader, totalBytes } = await openInputStream(req.source);
    let loaded = 0;
    let lastProgressAt = 0;

    let store: SparseBlockStore;
    let crcVerified = false;

    if (req.source.format === "ext4") {
      const rawWriter = new RawExt4BlockWriter(totalBytes, backing, req.maxLogicalBytes);
      activeStore = rawWriter.store;

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value || value.byteLength === 0) continue;
        outerHasher.update(value);
        rawWriter.push(value);

        loaded += value.byteLength;
        const now = performance.now();
        if (now - lastProgressAt >= 100 || loaded >= totalBytes) {
          lastProgressAt = now;
          postProgress({
            requestId: req.id,
            stage: "decompressing",
            loadedBytes: loaded,
            totalBytes,
            detail: "Indexing raw ext4 image into OPFS sparse store",
          });
        }
      }
      store = rawWriter.finish();
    } else {
      const sparseDecoder = new StreamingSparseDecoder((totalBlocks) => {
        const s = new SparseBlockStore(totalBlocks, backing, req.maxLogicalBytes);
        activeStore = s;
        return s;
      }, req.maxLogicalBytes);

      const useZstd = req.source.format === "simg.zst";
      const zstd = useZstd ? await getZstd() : null;
      zstd?.reset();

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value || value.byteLength === 0) continue;
        outerHasher.update(value);

        if (zstd) {
          zstd.push(value, (decompressed) => {
            sparseDecoder.push(decompressed);
          });
        } else {
          sparseDecoder.push(value);
        }

        loaded += value.byteLength;
        const now = performance.now();
        if (now - lastProgressAt >= 100 || (totalBytes > 0 && loaded >= totalBytes)) {
          lastProgressAt = now;
          postProgress({
            requestId: req.id,
            stage: req.source.kind === "url" ? "downloading" : "decompressing",
            loadedBytes: loaded,
            totalBytes,
            detail: useZstd
              ? "Streaming download, SHA-256 & Zstd decompress into OPFS"
              : "Parsing Android sparse image into OPFS",
          });
        }
      }

      zstd?.finish();
      const finished = sparseDecoder.finish();
      store = finished.store;
      crcVerified = finished.stats.crcVerified;
    }

    const outerSha256 = outerHasher.digestHex();
    let outerVerified = false;
    if (req.source.expectedSha256) {
      postProgress({
        requestId: req.id,
        stage: "verifying",
        loadedBytes: loaded,
        totalBytes: totalBytes || loaded,
        detail: "Verifying userdata SHA-256 digest",
      });
      assertSha256Match("userdata rootfs image", outerSha256, req.source.expectedSha256);
      outerVerified = true;
    }

    const ext4 = await getExt4();
    const capabilities = ext4.probeCapabilities(store);
    assertRootfsDistro(capabilities.distro, req.expectedDistro);

    const expectedDevice = req.expectedDevice?.trim().toLowerCase();
    if (expectedDevice) {
      if (!capabilities.deviceCodename) {
        throw new Error(
          `Rootfs device verification failed: image is missing readable /etc/headless-phone/device (expected '${expectedDevice}'). ` +
            `Select a valid headless-phone rootfs image built for '${expectedDevice}'.`
        );
      }
      if (capabilities.deviceCodename !== expectedDevice) {
        throw new Error(
          `Rootfs device mismatch: image /etc/headless-phone/device is '${capabilities.deviceCodename}', ` +
            `but target device is '${expectedDevice}'. Select the rootfs image built for '${expectedDevice}'.`
        );
      }
    }

    if (req.requireFrigateCaps) {
      const socLower = req.requireFrigateCaps.deviceSoc?.toLowerCase() ?? "";
      const isTensor = !socLower || isTensorFrigateSoc(socLower);
      const isLga = socLower === "lga";
      const pinnedRef = req.requireFrigateCaps.pinnedRef?.trim() ?? "";

      if (!isTensor) {
        if (req.requireFrigateCaps.internalCamera) {
          throw new Error(
            `Internal phone cameras for Frigate are only supported on Pixel Tensor devices (not ${req.requireFrigateCaps.deviceSoc}).`
          );
        }
        if (!capabilities.supportsFrigateContainerOnly) {
          throw new Error(
            "Selected rootfs image does not include Docker and Docker Compose required for the Frigate NVR example preset."
          );
        }
      } else {
        if (capabilities.cliLayout === "mixed") {
          throw new Error(
            "Selected rootfs image mixes legacy headless-*.py tools and renamed CLI tools; refusing Frigate bootstrap."
          );
        }
        const ok = req.requireFrigateCaps.internalCamera
          ? capabilities.supportsFrigateInternalCamera
          : capabilities.supportsFrigateExternalOnly;
        if (!ok) {
          throw new Error(
            "Selected rootfs image does not include tpu-ctl, mfc-encode, camera-ctl (or a matching legacy v0.2.x set), and Docker Compose required for the Frigate NVR example preset."
          );
        }
        if (isLga && req.requireFrigateCaps.internalCamera && !capabilities.supportsRangoFrigateInternalCamera) {
          throw new Error(
            "Selected rootfs image does not include /usr/local/lib/headless-vpu/headless-vpu-worker required for Tensor G5 (rango) internal-camera Frigate support."
          );
        }
      }

      if (pinnedRef) {
        const compat = checkFrigatePinCompatibility({
          deviceSoc: req.requireFrigateCaps.deviceSoc,
          pinnedRef,
          rootfsCliLayout: capabilities.cliLayout,
        });
        if (compat.errors.length > 0) {
          throw new Error(compat.errors[0]);
        }
      }
    }

    let seedInjected = false;
    if (req.seedFiles) {
      if (req.seedAccountCheck && !req.seedAccountCheck.hasCredentials) {
        const imgFactory = capabilities.factoryUser ?? LEGACY_FACTORY_USER;
        if (req.seedAccountCheck.username !== imgFactory) {
          throw new Error(
            `Account lockout prevented: this rootfs image's default user is '${imgFactory}', ` +
              `but first-boot config targets '${req.seedAccountCheck.username}' with no password or SSH public key. ` +
              `Go back to Configure and add an SSH public key or password.`
          );
        }
      }
      postProgress({
        requestId: req.id,
        stage: "injecting",
        loadedBytes: 1,
        totalBytes: 2,
        detail: "Injecting & read-back verifying cloud-init NoCloud seed via WASM libext2fs",
      });
      ext4.injectNoCloudSeed(store, req.seedFiles);
      seedInjected = true;
    }

    postProgress({
      requestId: req.id,
      stage: "planning",
      loadedBytes: 1,
      totalBytes: 1,
      detail: "Planning AOSP-compliant sparse chunks for fastboot max-download-size",
    });
    const sparseMaxBytes = Math.min(req.maxDownloadSize, MAX_WEBUSB_SPARSE_PIECE_BYTES);
    activePieces = store.buildResparsePlan(sparseMaxBytes);

    return {
      stats: store.getStats(crcVerified),
      capabilities,
      outerSha256,
      outerVerified,
      seedInjected,
      pieces: activePieces.map((p) => ({
        index: p.index,
        totalPieces: p.totalPieces,
        encodedByteSize: p.encodedByteSize,
      })),
    };
  } catch (err) {
    await cleanupActiveStore();
    throw err;
  }
}

let messageQueue: Promise<void> = Promise.resolve();

async function dispatchWorkerRequest(req: WorkerRequest): Promise<void> {
  try {
    if (req.type === "sweep_stale") {
      const removed = await sweepStaleScratchFiles();
      const resp: WorkerResponse = { id: req.id, type: "ok", payload: { removed } };
      self.postMessage(resp);
      return;
    }

    if (req.type === "prepare_boot_bundle") {
      const { result, transferables } = await handlePrepareBootBundle(req);
      const resp: WorkerResponse = { id: req.id, type: "ok", payload: result };
      self.postMessage(resp, transferables);
      return;
    }

    if (req.type === "prepare_userdata") {
      const result = await handlePrepareUserdata(req);
      const resp: WorkerResponse = { id: req.id, type: "ok", payload: result };
      self.postMessage(resp);
      return;
    }

    if (req.type === "open_piece_stream") {
      if (!activeStore) throw new Error("No staged userdata image in OPFS");
      const piece = activePieces[req.pieceIndex];
      if (!piece) throw new Error(`Invalid resparse piece index ${req.pieceIndex}`);
      activeSliceIterator = activeStore.iteratePieceSlices(piece, req.sliceBytes);
      const resp: WorkerResponse = { id: req.id, type: "ok", payload: { opened: true } };
      self.postMessage(resp);
      return;
    }

    if (req.type === "next_piece_slice") {
      if (!activeSliceIterator) {
        const resp: WorkerResponse = { id: req.id, type: "ok", payload: { done: true } };
        self.postMessage(resp);
        return;
      }
      const next = activeSliceIterator.next();
      if (next.done) {
        activeSliceIterator = null;
        const resp: WorkerResponse = { id: req.id, type: "ok", payload: { done: true } };
        self.postMessage(resp);
      } else {
        const slice = next.value;
        const resp: WorkerResponse = { id: req.id, type: "ok", payload: { done: false, slice } };
        self.postMessage(resp, [slice.buffer]);
      }
      return;
    }

    if (req.type === "cleanup") {
      await cleanupActiveStore();
      const resp: WorkerResponse = { id: req.id, type: "ok", payload: { cleaned: true } };
      self.postMessage(resp);
      return;
    }
  } catch (err) {
    const resp: WorkerResponse = {
      id: req.id,
      type: "error",
      message: err instanceof Error ? err.message : String(err),
    };
    self.postMessage(resp);
  }
}

self.onmessage = (event: MessageEvent<WorkerRequest>) => {
  const req = event.data;
  const run = () => dispatchWorkerRequest(req);
  messageQueue = messageQueue.then(run, run);
};
