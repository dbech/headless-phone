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
import { assertSha256Match, parseSha256Sums, StreamingSha256 } from "../crypto/sha256";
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
  DevicePkgsSource,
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

const STAGE_BASENAME_RE = /^[A-Za-z0-9][A-Za-z0-9._+~@-]{0,199}$/;
const MANIFEST_DEVICE_RE = /^[a-z0-9][a-z0-9._-]{0,63}$/;
const MANIFEST_KVER_RE = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$/;
const MANIFEST_UNIT_RE = /^[A-Za-z0-9_.@-]+\.(?:service|socket|timer|target)$/;
const ALLOWED_DEVICE_PKG_ROLES = new Set(["device", "kernel-versioned", "kernel-meta", "extra"]);
const MAX_DEVICE_PKG_ENTRY_BYTES = 256 * 1024 * 1024;

interface DevicePkgsManifest {
  schema_version: number;
  device: string;
  distro: string;
  package_format: string;
  version: string;
  required_system_version: string;
  kernel_release: string;
  signed?: boolean;
  enable_services?: unknown;
  disable_services?: unknown;
  capabilities?: {
    has_wave6_vpu_worker?: boolean;
    runtimes?: string[];
  };
  packages: Array<{
    filename: string;
    role: string;
    size: number;
    sha256: string;
  }>;
}

async function stageDevicePkgsIntoExt4(
  reqId: number,
  ext4: Ext4SeedWasm,
  store: SparseBlockStore,
  source: DevicePkgsSource,
  constraints: {
    expectedDevice?: string;
    expectedDistro: string;
    expectedSystemVersion: string | null;
    expectedKernelRelease?: string;
    requiresSignedDevicePkgs?: boolean;
  }
): Promise<DevicePkgsManifest> {
  const session = ext4.openFirstbootStageSession(store);
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const outerHasher = new StreamingSha256();
  const stagedFiles: Array<{ name: string; size: number; sha256: string; mode: number }> = [];
  const stagedByName = new Map<string, { size: number; sha256: string }>();
  const smallMetaBuffers = new Map<string, Uint8Array>();

  let activeFileName: string | null = null;
  let activeHasher: StreamingSha256 | null = null;
  let activeSize = 0;
  let activeSmallChunks: Uint8Array[] | null = null;

  const tar = new StreamingTarExtractor({
    maxEntries: 64,
    strictFlatFiles: true,
    streamSink: {
      onEntryStart(name, size) {
        if (!name || name.includes("/") || !STAGE_BASENAME_RE.test(name)) {
          throw new Error(`Device package archive contains unsafe entry name '${name}'.`);
        }
        if (size > MAX_DEVICE_PKG_ENTRY_BYTES) {
          throw new Error(`Device package entry '${name}' (${size} B) exceeds safety cap.`);
        }
        if (stagedByName.has(name)) {
          throw new Error(`Device package archive contains duplicate entry '${name}'.`);
        }
        session.openFile(name, 0o644);
        activeFileName = name;
        activeHasher = new StreamingSha256();
        activeSize = 0;
        activeSmallChunks = (name === "manifest.json" || name === "SHA256SUMS.txt") && size <= 256 * 1024 ? [] : null;
        return true;
      },
      onEntryChunk(name, chunk) {
        if (activeFileName !== name || !activeHasher) {
          throw new Error(`Unexpected streaming tar chunk for '${name}'.`);
        }
        session.writeChunk(chunk);
        activeHasher.update(chunk);
        activeSize += chunk.byteLength;
        if (activeSmallChunks) {
          activeSmallChunks.push(chunk.slice());
        }
      },
      onEntryEnd(name) {
        if (activeFileName !== name || !activeHasher) {
          throw new Error(`Unexpected streaming tar end for '${name}'.`);
        }
        session.closeFile();
        const sha = activeHasher.digestHex();
        stagedFiles.push({ name, size: activeSize, sha256: sha, mode: 0o644 });
        stagedByName.set(name, { size: activeSize, sha256: sha });
        if (activeSmallChunks) {
          const merged = new Uint8Array(activeSize);
          let off = 0;
          for (const c of activeSmallChunks) {
            merged.set(c, off);
            off += c.byteLength;
          }
          smallMetaBuffers.set(name, merged);
        }
        activeFileName = null;
        activeHasher = null;
        activeSize = 0;
        activeSmallChunks = null;
      },
    },
  });

  let reader: ReadableStreamDefaultReader<Uint8Array> | null = null;
  let readerDone = false;
  try {
    const opened = await openInputStream(source);
    reader = opened.reader;
    const totalBytes = opened.totalBytes;
    let loaded = 0;
    let lastProgressAt = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        readerDone = true;
        break;
      }
      if (!value || value.byteLength === 0) continue;
      outerHasher.update(value);
      tar.push(value);
      loaded += value.byteLength;
      const now = performance.now();
      if (now - lastProgressAt >= 80 || (totalBytes > 0 && loaded >= totalBytes)) {
        lastProgressAt = now;
        postProgress({
          requestId: reqId,
          stage: "injecting",
          loadedBytes: loaded,
          totalBytes,
          detail: "Streaming device & kernel packages into ext4",
        });
      }
    }
    tar.finish();

    const outerSha = outerHasher.digestHex();
    if (source.expectedSha256) {
      assertSha256Match("device packages archive", outerSha, source.expectedSha256);
    }

    const manifestRaw = smallMetaBuffers.get("manifest.json");
    if (!manifestRaw) {
      throw new Error("Device packages archive is missing manifest.json.");
    }
    const manifestText = decoder.decode(manifestRaw);
    if (/"size"\s*:\s*[0-9]+(?:\.|[eE])/.test(manifestText)) {
      throw new Error("Device packages manifest.json 'size' values must be canonical integers (no decimals or exponents).");
    }
    const manifest = JSON.parse(manifestText) as Partial<DevicePkgsManifest>;
    if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)) {
      throw new Error("Device packages manifest.json must be a JSON object.");
    }
    if (manifest.schema_version !== 1) {
      throw new Error(`Unsupported device packages manifest schema_version: ${String(manifest.schema_version)}`);
    }
    const reqStr = (field: keyof DevicePkgsManifest): string => {
      const val = manifest[field];
      if (typeof val !== "string" || val.includes("\ufeff") || val !== val.trim()) {
        throw new Error(`Device packages manifest.json field '${String(field)}' must be a canonical trimmed string.`);
      }
      return val;
    };
    const mDev = reqStr("device");
    const mDistro = reqStr("distro");
    const mFmt = reqStr("package_format");
    const mReqSys = reqStr("required_system_version");
    const mKver = reqStr("kernel_release");
    const wantFmt = constraints.expectedDistro === "debian" ? "deb" : "arch";

    if (!MANIFEST_DEVICE_RE.test(mDev)) {
      throw new Error(`Device packages manifest.json has invalid or non-canonical device '${mDev}'.`);
    }
    if (constraints.expectedDevice && mDev !== constraints.expectedDevice) {
      throw new Error(
        `Device packages mismatch: archive targets '${mDev}', but selected device is '${constraints.expectedDevice}'.`
      );
    }
    if (mDistro !== constraints.expectedDistro) {
      throw new Error(
        `Device packages OS mismatch: archive targets '${mDistro}', but selected OS is '${constraints.expectedDistro}'.`
      );
    }
    if (mFmt !== wantFmt) {
      throw new Error(
        `Device packages format mismatch: manifest declares '${mFmt}', expected '${wantFmt}'.`
      );
    }
    if (!constraints.expectedSystemVersion) {
      throw new Error(
        "Generic base rootfs is missing /etc/headless-phone/system-version; refusing unversioned base image."
      );
    }
    if (!mReqSys) {
      throw new Error("Device packages manifest.json is missing 'required_system_version'.");
    }
    if (mReqSys !== constraints.expectedSystemVersion) {
      throw new Error(
        `Base rootfs version mismatch: device packages require headless-phone-system '${mReqSys}', ` +
          `but base rootfs has '${constraints.expectedSystemVersion}'. Use matching assets from the same release.`
      );
    }
    if (!MANIFEST_KVER_RE.test(mKver)) {
      throw new Error(`Device packages manifest.json has invalid 'kernel_release' '${mKver}'.`);
    }
    if (!constraints.expectedKernelRelease) {
      throw new Error(
        "Boot bundle is missing kernel_release metadata in boot-manifest.json; " +
          "generic base rootfs requires a boot bundle (.tar.zst) with matching kernel_release."
      );
    }
    if (mKver !== constraints.expectedKernelRelease) {
      throw new Error(
        `Kernel version mismatch: boot bundle has kernel '${constraints.expectedKernelRelease}', ` +
          `but device packages contain modules for '${mKver}'. Use matching assets from the same release.`
      );
    }
    for (const svcKey of ["enable_services", "disable_services"] as const) {
      const rawSvcs = manifest[svcKey];
      if (rawSvcs === undefined || rawSvcs === null) continue;
      if (!Array.isArray(rawSvcs)) {
        throw new Error(`Device packages manifest.json '${svcKey}' must be a list.`);
      }
      for (const unit of rawSvcs) {
        if (typeof unit !== "string" || !MANIFEST_UNIT_RE.test(unit.trim())) {
          throw new Error(`Device packages manifest.json has invalid unit '${String(unit)}' in '${svcKey}'.`);
        }
      }
    }

    const sumsRaw = smallMetaBuffers.get("SHA256SUMS.txt");
    if (!sumsRaw) {
      throw new Error("Device packages archive is missing SHA256SUMS.txt.");
    }
    const sumsMap = parseSha256Sums(decoder.decode(sumsRaw));
    for (const [fname, info] of stagedByName.entries()) {
      if (fname === "SHA256SUMS.txt") continue;
      const expected = sumsMap.get(fname);
      if (!expected) {
        throw new Error(`Device packages SHA256SUMS.txt is missing entry for '${fname}'.`);
      }
      assertSha256Match(`device package '${fname}'`, info.sha256, expected);
    }
    for (const fname of sumsMap.keys()) {
      if (!stagedByName.has(fname)) {
        throw new Error(`Device packages SHA256SUMS.txt references missing file '${fname}'.`);
      }
    }

    const pkgEntries = Array.isArray(manifest.packages) ? manifest.packages : [];
    const isSigned = Boolean(manifest.signed);
    const anySigPresent = Array.from(stagedByName.keys()).some((k) => k.endsWith(".sig"));
    const mustHaveSigs = isSigned || Boolean(constraints.requiresSignedDevicePkgs) || anySigPresent;
    if (constraints.requiresSignedDevicePkgs && !isSigned) {
      throw new Error(
        "Selected base rootfs requires GPG-signed device packages (/etc/headless-phone/require-signed-firstboot-pkgs), " +
          "but the selected bundle is unsigned."
      );
    }
    const roles = new Set<string>();
    const seenPkgNames = new Set<string>();
    const declaredFiles = new Set<string>(["manifest.json", "SHA256SUMS.txt"]);
    if (stagedByName.has("manifest.json.sig")) {
      declaredFiles.add("manifest.json.sig");
    } else if (mustHaveSigs) {
      throw new Error("Signed device packages archive is missing manifest.json.sig.");
    }
    for (const p of pkgEntries) {
      if (
        !p ||
        typeof p !== "object" ||
        typeof p.role !== "string" ||
        typeof p.filename !== "string" ||
        typeof p.sha256 !== "string"
      ) {
        throw new Error("Device packages manifest contains malformed package entry.");
      }
      if (!ALLOWED_DEVICE_PKG_ROLES.has(p.role)) {
        throw new Error(`Device packages manifest contains unsupported package role '${String(p.role)}'.`);
      }
      if (seenPkgNames.has(p.filename)) {
        throw new Error(`Device packages manifest contains duplicate package entry '${p.filename}'.`);
      }
      seenPkgNames.add(p.filename);
      const staged = stagedByName.get(p.filename);
      if (!staged) {
        throw new Error(`Device packages archive is missing declared package '${p.filename}'.`);
      }
      if (!Number.isInteger(p.size) || p.size <= 0 || staged.size !== p.size) {
        throw new Error(`Size mismatch or empty package '${p.filename}': got ${staged.size}, manifest says ${p.size}.`);
      }
      assertSha256Match(`manifest package '${p.filename}'`, staged.sha256, p.sha256);
      roles.add(p.role);
      declaredFiles.add(p.filename);
      const sigName = `${p.filename}.sig`;
      if (stagedByName.has(sigName)) {
        declaredFiles.add(sigName);
      } else if (mustHaveSigs) {
        throw new Error(`Signed device packages archive is missing detached signature '${sigName}'.`);
      }
    }
    for (const reqRole of ["device", "kernel-versioned", "kernel-meta"]) {
      if (!roles.has(reqRole)) {
        throw new Error(`Device packages manifest is missing required package role '${reqRole}'.`);
      }
    }
    for (const fname of stagedByName.keys()) {
      if (!declaredFiles.has(fname)) {
        throw new Error(`Device packages archive contains undeclared file '${fname}'.`);
      }
    }

    postProgress({
      requestId: reqId,
      stage: "verifying",
      loadedBytes: 1,
      totalBytes: 2,
      detail: "Read-back verifying staged device & kernel packages inside ext4",
    });
    session.commitAndVerify(stagedFiles);
    return manifest as DevicePkgsManifest;
  } catch (err) {
    session.abort();
    throw err;
  } finally {
    if (reader) {
      if (!readerDone) {
        await reader.cancel().catch(() => undefined);
      }
      try {
        reader.releaseLock();
      } catch {
        // Ignore if stream was already released.
      }
    }
  }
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
    let capabilities = ext4.probeCapabilities(store);
    assertRootfsDistro(capabilities.distro, req.expectedDistro);

    const expectedDevice = req.expectedDevice?.trim().toLowerCase();
    let devicePkgsInjected = false;

    if (capabilities.imageKind === "generic-base") {
      if (capabilities.deviceCodename) {
        throw new Error(
          `Generic base rootfs image unexpectedly contains /etc/headless-phone/device ('${capabilities.deviceCodename}'). ` +
            "Refusing ambiguous rootfs image."
        );
      }
      if (!req.devicePkgsSource) {
        throw new Error(
          `Selected rootfs is a generic '${capabilities.distro}' base image and requires a matching ` +
            `headless-phone-device-pkgs-${expectedDevice ?? "<device>"}-${capabilities.distro}.tar bundle.`
        );
      }
      const stagedManifest = await stageDevicePkgsIntoExt4(req.id, ext4, store, req.devicePkgsSource, {
        expectedDevice,
        expectedDistro: req.expectedDistro,
        expectedSystemVersion: capabilities.systemVersion,
        expectedKernelRelease: req.expectedKernelRelease,
        requiresSignedDevicePkgs: capabilities.requiresSignedDevicePkgs,
      });
      devicePkgsInjected = true;
      const hasWave6 = stagedManifest.capabilities?.has_wave6_vpu_worker === true;
      capabilities = {
        ...capabilities,
        deviceCodename: stagedManifest.device.toLowerCase(),
        hasWave6VpuWorker: capabilities.hasWave6VpuWorker || hasWave6,
        supportsRangoFrigateInternalCamera:
          capabilities.supportsFrigateInternalCamera &&
          capabilities.cliLayout === "descriptive" &&
          (capabilities.hasWave6VpuWorker || hasWave6),
      };
    } else {
      if (req.devicePkgsSource) {
        throw new Error(
          "Selected rootfs is already a pre-composed per-device image; omit device packages (.tar) when flashing legacy images."
        );
      }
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
            "Selected rootfs/device-pkgs image does not include the WAVE6 VPU worker required for Tensor G5 (rango) internal-camera Frigate support."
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
      devicePkgsInjected,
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
