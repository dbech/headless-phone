/// <reference lib="webworker" />

/**
 * Dedicated Web Worker for streaming download, SHA-256 verification, Zstd decompression,
 * tar extraction, OPFS sparse block staging, WASM libext2fs NoCloud seed injection, and
 * bounded-slice resparse streaming for WebUSB fastboot.
 */

import { StreamingTarExtractor } from "../archive/tar";
import { expectedFrigateCliLayoutForRef } from "../config/schema";
import { assertSha256Match, parseSha256Sums, sha256Hex, StreamingSha256 } from "../crypto/sha256";
import { assertBootBundleDeviceMatch } from "../fastboot/guardrails";
import {
  BLOCK_SIZE,
  OpfsSyncBackingStore,
  SparseBlockStore,
  StreamingSparseDecoder,
  type ResparsePiece,
} from "../storage/sparse-store";
import { Ext4SeedWasm } from "../wasm/ext4-seed";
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

let zstdDecoderPromise: Promise<ZstdStreamDecoder> | null = null;
let ext4WasmPromise: Promise<Ext4SeedWasm> | null = null;

let activeBacking: OpfsSyncBackingStore | null = null;
let activeStore: SparseBlockStore | null = null;
let activeScratchName: string | null = null;
let activePieces: ResparsePiece[] = [];
let activeSliceIterator: Generator<Uint8Array> | null = null;

function getZstd(): Promise<ZstdStreamDecoder> {
  if (!zstdDecoderPromise) {
    zstdDecoderPromise = ZstdStreamDecoder.create(zstdWasmUrl);
  }
  return zstdDecoderPromise;
}

function getExt4(): Promise<Ext4SeedWasm> {
  if (!ext4WasmPromise) {
    ext4WasmPromise = Ext4SeedWasm.create(ext4WasmUrl);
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
  if (activeStore) {
    try {
      activeStore.close();
    } catch {
      // Ignore close errors during cleanup
    }
    activeStore = null;
    activeBacking = null;
  } else if (activeBacking) {
    try {
      activeBacking.close();
    } catch {
      // Ignore close errors during cleanup
    }
    activeBacking = null;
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
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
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

  const wanted = new Map<string, number>([
    ["boot.img", req.partitionLimits.boot],
    ["SHA256SUMS.txt", 256 * 1024],
    ["build-info.txt", 256 * 1024],
    ["boot-manifest.json", 256 * 1024],
  ]);
  if (req.requireVendorBoot) wanted.set("vendor_boot.img", req.partitionLimits.vendor_boot);
  if (req.requireDtbo) wanted.set("dtbo.img", req.partitionLimits.dtbo);
  if (req.requireInitBoot) wanted.set("init_boot.img", req.partitionLimits.init_boot);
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
  if (req.source.expectedSha256) {
    postProgress({
      requestId: req.id,
      stage: "verifying",
      loadedBytes: loaded,
      totalBytes: totalBytes || loaded,
      detail: "Checking outer boot bundle SHA-256",
    });
    assertSha256Match("boot bundle archive", outerSha256, req.source.expectedSha256);
  }

  const extracted = tar.finish();
  const bootImg = extracted.get("boot.img");
  const vendorBootImg = req.requireVendorBoot ? extracted.get("vendor_boot.img") : undefined;
  const dtboImg = req.requireDtbo ? extracted.get("dtbo.img") : undefined;
  const initBootImg = req.requireInitBoot ? extracted.get("init_boot.img") : undefined;

  const missing: string[] = [];
  if (!bootImg) missing.push("boot.img");
  if (req.requireVendorBoot && !vendorBootImg) missing.push("vendor_boot.img");
  if (req.requireDtbo && !dtboImg) missing.push("dtbo.img");
  if (req.requireInitBoot && !initBootImg) missing.push("init_boot.img");
  if (missing.length > 0) {
    throw new Error(`Boot bundle is missing required image(s): ${missing.join(", ")}.`);
  }

  const innerSumsRaw = extracted.get("SHA256SUMS.txt");
  const innerSha256: Record<string, string> = {};
  let innerVerified = false;

  const imagesToVerify: Array<[string, Uint8Array]> = [["boot.img", bootImg!]];
  if (vendorBootImg) imagesToVerify.push(["vendor_boot.img", vendorBootImg]);
  if (dtboImg) imagesToVerify.push(["dtbo.img", dtboImg]);
  if (initBootImg) imagesToVerify.push(["init_boot.img", initBootImg]);

  if (innerSumsRaw) {
    const sumsMap = parseSha256Sums(new TextDecoder("utf-8").decode(innerSumsRaw));
    for (const [name, data] of imagesToVerify) {
      const actual = sha256Hex(data);
      const expected = sumsMap.get(name);
      if (!expected) {
        throw new Error(`Inner SHA256SUMS.txt is missing an entry for ${name}`);
      }
      assertSha256Match(`boot bundle inner ${name}`, actual, expected);
      innerSha256[name] = actual;
    }
    innerVerified = true;
  } else {
    for (const [name, data] of imagesToVerify) {
      innerSha256[name] = sha256Hex(data);
    }
  }

  const buildInfoRaw = extracted.get("build-info.txt");
  const buildInfoText = buildInfoRaw ? new TextDecoder("utf-8").decode(buildInfoRaw) : undefined;
  const bootManifestRaw = extracted.get("boot-manifest.json");
  const bootManifestText = bootManifestRaw ? new TextDecoder("utf-8").decode(bootManifestRaw) : undefined;

  if (req.expectedDevice) {
    assertBootBundleDeviceMatch(req.expectedDevice, bootManifestText, buildInfoText, req.connectedProduct);
  }

  const transferables: Transferable[] = [bootImg!.buffer];
  if (vendorBootImg) transferables.push(vendorBootImg.buffer);
  if (dtboImg) transferables.push(dtboImg.buffer);
  if (initBootImg) transferables.push(initBootImg.buffer);

  return {
    result: {
      bootImg: bootImg!,
      vendorBootImg,
      dtboImg,
      initBootImg,
      buildInfoText,
      outerSha256,
      innerVerified,
      innerSha256,
    },
    transferables,
  };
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
      if (totalBytes <= 0 || totalBytes % BLOCK_SIZE !== 0) {
        throw new Error(`Raw .ext4 image size (${totalBytes} B) must be a positive multiple of ${BLOCK_SIZE} B.`);
      }
      const totalBlocks = totalBytes / BLOCK_SIZE;
      store = new SparseBlockStore(totalBlocks, backing, req.maxLogicalBytes);
      activeStore = store;

      const blockBuf = new Uint8Array(BLOCK_SIZE);
      let blockPos = 0;
      let blockIdx = 0;

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value || value.byteLength === 0) continue;
        outerHasher.update(value);

        let off = 0;
        while (off < value.byteLength) {
          const take = Math.min(BLOCK_SIZE - blockPos, value.byteLength - off);
          blockBuf.set(value.subarray(off, off + take), blockPos);
          blockPos += take;
          off += take;
          if (blockPos === BLOCK_SIZE) {
            if (blockIdx >= totalBlocks) {
              throw new Error("Raw .ext4 stream exceeded declared file size");
            }
            store.writeFullBlock(blockIdx, blockBuf);
            blockIdx += 1;
            blockPos = 0;
          }
        }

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
      if (blockPos !== 0 || blockIdx !== totalBlocks) {
        throw new Error(`Truncated raw .ext4 image (${blockIdx * BLOCK_SIZE + blockPos}/${totalBytes} B)`);
      }
      store.flush();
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

    if (req.requireFrigateCaps) {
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
      const pinnedRef = req.requireFrigateCaps.pinnedRef?.trim() ?? "";
      const expectedLayout = pinnedRef ? expectedFrigateCliLayoutForRef(pinnedRef) : null;
      if (expectedLayout && capabilities.cliLayout !== expectedLayout) {
        const pinDesc =
          expectedLayout === "legacy"
            ? "legacy v0.2.x CLIs (headless-tpu.py / headless-mfc-encode.py / headless-camera.py)"
            : "v0.3.0+ descriptive CLIs (tpu-ctl / mfc-encode / camera-ctl)";
        const imgDesc =
          capabilities.cliLayout === "legacy"
            ? "legacy v0.2.x CLIs (headless-*.py)"
            : "v0.3.0+ descriptive CLIs (tpu-ctl / mfc-encode / camera-ctl)";
        throw new Error(
          `Incompatible Frigate pin '${pinnedRef}': archive expects ${pinDesc}, but the selected rootfs image contains ${imgDesc}. Pin a release tag or commit matching this rootfs image.`
        );
      }
    }

    let seedInjected = false;
    if (req.seedFiles) {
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
    activePieces = store.buildResparsePlan(req.maxDownloadSize);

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

self.onmessage = async (event: MessageEvent<WorkerRequest>) => {
  const req = event.data;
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
};
