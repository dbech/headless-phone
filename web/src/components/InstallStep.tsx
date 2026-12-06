import { useEffect, useRef, useState, type ReactNode } from "react";
import { fetchReleaseSha256Map, formatBytes, type ReleaseSummary } from "../api/releases";
import { FACTORY_USER, type HeadlessConfig } from "../config/schema";
import { buildNoCloudSeed } from "../config/seed";
import {
  FastbootProtocolError,
  type FastbootLogEntry,
  type FlashStepSpec,
  type WebUsbFastbootClient,
} from "../fastboot/client";
import { validateLooseBootImages, type SlotName } from "../fastboot/guardrails";
import { validateImageSizesAgainstPartitions, type PreflightReport } from "../fastboot/preflight";
import { createEmptyDisabledVbmeta, patchVbmetaDisableVerityAndVerification } from "../fastboot/vbmeta";
import type { DeviceProfile } from "../types/devices";
import { detectLocalUserdataFormat, findSelectedRelease, type ImageSelectionState } from "../types/image-selection";
import type { ImagePipelineClient } from "../workers/client";
import type { BootBundleResult, UserdataPrepareResult, WorkerProgressEvent as PipelineProgress } from "../workers/protocol";
import { Check, CopyButton, Disclosure, Notice, StepTitle, cx } from "./ui";

export interface FlashOutcomeSummary {
  slot: SlotName;
  flashedPartitions: string[];
  rebooted: boolean;
  seedInjected: boolean;
  bootSha256?: string;
  userdataSha256?: string;
  /** Unseeded fallback hostname predicted from the serial number (computed locally). */
  fallbackHostname: string | null;
}

type MilestoneId = "download" | "prepare" | "write" | "reboot";
type MilestoneStatus = "pending" | "active" | "done" | "error";

interface ProgressState {
  label: string;
  /** null = indeterminate */
  percent: number | null;
  loaded?: number;
  total?: number;
}

interface Props {
  device: DeviceProfile;
  releases: ReleaseSummary[];
  imageSelection: ImageSelectionState;
  config: HeadlessConfig;
  preflight: PreflightReport | null;
  preflightGatesSatisfied: boolean;
  targetSlot: SlotName;
  client: WebUsbFastbootClient;
  workerClient: () => ImagePipelineClient;
  onAbortWorker: () => void;
  onSweepScratch: () => Promise<void>;
  logs: FastbootLogEntry[];
  outcome: FlashOutcomeSummary | null;
  onFlashingChange: (flashing: boolean) => void;
  onAppendLog: (entry: FastbootLogEntry) => void;
  onUncertainDisconnect: () => void;
  onComplete: (outcome: FlashOutcomeSummary) => void;
  onBack: () => void;
  onReset: () => void;
}

const STAGE_VERB: Record<PipelineProgress["stage"], string> = {
  downloading: "Downloading",
  verifying: "Verifying SHA-256 of",
  extracting: "Extracting",
  decompressing: "Decompressing",
  injecting: "Injecting configuration into",
  planning: "Preparing",
};

function makeLog(level: FastbootLogEntry["level"], message: string): FastbootLogEntry {
  return { timestamp: new Date().toISOString().slice(11, 19), level, message };
}

export function InstallStep(props: Props) {
  const {
    device,
    releases,
    imageSelection,
    config,
    preflight,
    preflightGatesSatisfied,
    targetSlot,
    client,
    logs,
    outcome,
    onFlashingChange,
    onAppendLog,
    onUncertainDisconnect,
    onComplete,
    onBack,
  } = props;

  const [rebootAfter, setRebootAfter] = useState(true);
  const [phase, setPhase] = useState<"idle" | "staging" | "flashing">("idle");
  const running = phase !== "idle";
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [uncertainFault, setUncertainFault] = useState<null | "before_activate" | "after_activate">(null);
  const [milestones, setMilestones] = useState<Record<MilestoneId, MilestoneStatus> | null>(null);
  const [progress, setProgress] = useState<ProgressState | null>(null);
  const [rate, setRate] = useState<number | null>(null);
  const cancelledRef = useRef(false);
  const stagingAbortRef = useRef<AbortController | null>(null);
  const activationAttemptedRef = useRef(false);
  const rateSample = useRef<{ key: string; t: number; bytes: number } | null>(null);

  const selectedRelease =
    imageSelection.mode === "release" ? findSelectedRelease(releases, device, imageSelection.selectedReleaseTag) : null;

  const plannedPartitions: string[] = [];
  if (imageSelection.vbmeta.mode !== "skip") plannedPartitions.push(`vbmeta_${targetSlot}`);
  plannedPartitions.push(`boot_${targetSlot}`);
  if (device.hasInitBoot || imageSelection.local.initBootImgFile) plannedPartitions.push(`init_boot_${targetSlot}`);
  plannedPartitions.push(`vendor_boot_${targetSlot}`, `dtbo_${targetSlot}`);
  if (!imageSelection.bootOnly) plannedPartitions.push("userdata");

  const mark = (id: MilestoneId, status: MilestoneStatus) =>
    setMilestones((prev) => (prev ? { ...prev, [id]: status } : prev));

  const report = (key: string, label: string, loaded?: number, total?: number) => {
    const percent = total && total > 0 && loaded !== undefined ? Math.min(100, Math.round((loaded / total) * 100)) : null;
    setProgress({ label, percent, loaded, total });
    if (loaded === undefined) {
      rateSample.current = null;
      setRate(null);
      return;
    }
    const now = performance.now();
    const prev = rateSample.current;
    if (!prev || prev.key !== key || loaded < prev.bytes) {
      rateSample.current = { key, t: now, bytes: loaded };
      setRate(null);
    } else if (now - prev.t >= 750) {
      const instant = ((loaded - prev.bytes) * 1000) / (now - prev.t);
      setRate((r) => (r === null ? instant : r * 0.6 + instant * 0.4));
      rateSample.current = { key, t: now, bytes: loaded };
    }
  };

  const onPipelineProgress = (what: string) => (p: PipelineProgress) => {
    mark(p.stage === "injecting" || p.stage === "planning" ? "prepare" : "download", "active");
    if (p.stage === "injecting" || p.stage === "planning") mark("download", "done");
    const bytes = p.stage === "downloading" || p.stage === "decompressing" || p.stage === "extracting";
    report(`${what}:${p.stage}`, `${STAGE_VERB[p.stage]} ${what}…`, bytes ? p.loadedBytes : undefined, bytes ? p.totalBytes : undefined);
  };

  const handleStart = async () => {
    const pf = preflight;
    if (
      !pf ||
      !preflightGatesSatisfied ||
      pf.deviceCodename !== device.codename ||
      pf.product.toLowerCase() !== device.codename.toLowerCase() ||
      client.sessionState !== "connected" ||
      client.sessionId !== pf.usbSessionId
    ) {
      setErrorMsg("Preflight checks, USB session, or confirmations are incomplete. Go back to Connect.");
      return;
    }
    const workerClient = props.workerClient();
    const stagingAbort = new AbortController();
    stagingAbortRef.current = stagingAbort;
    cancelledRef.current = false;
    activationAttemptedRef.current = false;
    setPhase("staging");
    onFlashingChange(true);
    setErrorMsg(null);
    setUncertainFault(null);
    setMilestones({ download: "active", prepare: "pending", write: "pending", reboot: "pending" });
    setProgress({ label: "Starting…", percent: null });
    setRate(null);

    const log = (level: FastbootLogEntry["level"], msg: string) => onAppendLog(makeLog(level, msg));

    try {
      // 1. Release SHA256SUMS.txt
      let releaseSums: Map<string, string> | null = null;
      const devBundle = selectedRelease?.devices[device.codename] ?? null;
      if (imageSelection.mode === "release") {
        if (!selectedRelease || !devBundle?.bootBundle) {
          throw new Error("Selected GitHub Release does not contain boot assets for this device.");
        }
        if (!selectedRelease.checksums) {
          throw new Error(`Release ${selectedRelease.tag} is missing SHA256SUMS.txt; refusing unverified download.`);
        }
        log("info", `Fetching ${selectedRelease.tag} SHA256SUMS.txt...`);
        report("sums", "Downloading checksums…");
        releaseSums = await fetchReleaseSha256Map(selectedRelease.checksums, stagingAbort.signal);
      }

      // 2. Boot images
      let bootResult: BootBundleResult;
      if (imageSelection.mode === "release" && devBundle?.bootBundle) {
        const expectedSha = releaseSums?.get(devBundle.bootBundle.name);
        if (!expectedSha) throw new Error(`SHA256SUMS.txt missing digest for ${devBundle.bootBundle.name}`);
        log("info", `Streaming & verifying ${devBundle.bootBundle.name}...`);
        report("boot:start", "Downloading boot images…");
        bootResult = await workerClient.prepareBootBundle(
          {
            source: {
              kind: "url",
              url: devBundle.bootBundle.proxyUrl,
              expectedSize: devBundle.bootBundle.size,
              expectedSha256: expectedSha,
            },
            expectedDevice: device.codename,
            partitionLimits: device.partitionLimits,
            requireInitBoot: device.hasInitBoot,
          },
          onPipelineProgress("boot images")
        );
      } else if (imageSelection.local.bootBundleFile) {
        log("info", `Extracting local boot bundle ${imageSelection.local.bootBundleFile.name}...`);
        report("boot:start", "Extracting boot images…");
        bootResult = await workerClient.prepareBootBundle(
          {
            source: { kind: "file", file: imageSelection.local.bootBundleFile },
            expectedDevice: device.codename,
            partitionLimits: device.partitionLimits,
            requireInitBoot: device.hasInitBoot,
          },
          onPipelineProgress("boot images")
        );
      } else {
        const b = imageSelection.local.bootImgFile;
        const vb = imageSelection.local.vendorBootImgFile;
        const dt = imageSelection.local.dtboImgFile;
        const ib = imageSelection.local.initBootImgFile;
        if (!b || !vb || !dt || (device.hasInitBoot && !ib)) {
          throw new Error(
            device.hasInitBoot
              ? "Missing required local boot.img, init_boot.img, vendor_boot.img, or dtbo.img."
              : "Missing required local boot.img, vendor_boot.img, or dtbo.img."
          );
        }
        report("local-boot", "Reading & verifying local boot images…");
        const looseImgs = {
          bootImg: new Uint8Array(await b.arrayBuffer()),
          vendorBootImg: new Uint8Array(await vb.arrayBuffer()),
          dtboImg: new Uint8Array(await dt.arrayBuffer()),
          initBootImg: ib ? new Uint8Array(await ib.arrayBuffer()) : undefined,
        };
        validateLooseBootImages(device, looseImgs);
        bootResult = {
          ...looseImgs,
          innerVerified: false,
          innerSha256: {},
        };
      }

      if (cancelledRef.current) throw new Error("Cancelled by user");
      log(
        "ok",
        `Boot set verified (boot.img=${formatBytes(bootResult.bootImg.byteLength)}, vendor_boot.img=${formatBytes(bootResult.vendorBootImg.byteLength)}, dtbo.img=${formatBytes(bootResult.dtboImg.byteLength)})`
      );

      // 3. Userdata (+ optional NoCloud seed injection)
      let userdataResult: UserdataPrepareResult | null = null;
      if (!imageSelection.bootOnly) {
        const maxLogical = pf.partitionSizes.userdata
          ? Math.min(pf.partitionSizes.userdata, 4 * 1024 * 1024 * 1024)
          : 4 * 1024 * 1024 * 1024;
        const seedFiles = config.customize
          ? buildNoCloudSeed(config, {
              frigateSupported: true,
              selectedReleaseTag: imageSelection.mode === "release" ? selectedRelease?.tag ?? null : null,
              maskSecrets: false,
            })
          : undefined;
        const requireFrigateCaps =
          config.customize && config.frigate.enabled
            ? {
                internalCamera: config.frigate.cameraMode === "internal",
                pinnedRef: config.frigate.pinnedRef.trim(),
              }
            : undefined;

        if (imageSelection.mode === "release" && devBundle?.rootfs) {
          const expectedSha = releaseSums?.get(devBundle.rootfs.name);
          if (!expectedSha) throw new Error(`SHA256SUMS.txt missing digest for ${devBundle.rootfs.name}`);
          log("info", `Streaming ${devBundle.rootfs.name} (${formatBytes(devBundle.rootfs.size)}) into OPFS...`);
          report("rootfs:start", "Downloading rootfs…");
          userdataResult = await workerClient.prepareUserdata(
            {
              source: {
                kind: "url",
                url: devBundle.rootfs.proxyUrl,
                format: "simg.zst",
                expectedSize: devBundle.rootfs.size,
                expectedSha256: expectedSha,
              },
              maxLogicalBytes: maxLogical,
              maxDownloadSize: pf.maxDownloadSize,
              seedFiles,
              requireFrigateCaps,
            },
            onPipelineProgress("rootfs")
          );
        } else if (imageSelection.local.userdataFile) {
          const fmt = detectLocalUserdataFormat(imageSelection.local.userdataFile);
          if (!fmt) throw new Error("Unsupported local userdata image extension");
          log("info", `Staging local ${imageSelection.local.userdataFile.name} (${fmt}) into OPFS...`);
          report("rootfs:start", "Reading rootfs…");
          userdataResult = await workerClient.prepareUserdata(
            {
              source: { kind: "file", file: imageSelection.local.userdataFile, format: fmt },
              maxLogicalBytes: maxLogical,
              maxDownloadSize: pf.maxDownloadSize,
              seedFiles,
              requireFrigateCaps,
            },
            onPipelineProgress("rootfs")
          );
        } else {
          throw new Error("No userdata rootfs image selected.");
        }

        if (cancelledRef.current) throw new Error("Cancelled by user");
        log(
          "ok",
          `Userdata staged (${userdataResult.stats.allocatedBlocks} active 4 KiB blocks, ${userdataResult.pieces.length} resparse chunk(s)${
            userdataResult.seedInjected ? ", NoCloud seed verified" : ""
          })`
        );
      }
      mark("download", "done");
      mark("prepare", "active");
      report("plan", "Checking partition sizes…");

      // 4. Validate live partition sizes & assemble slot-bound flash plan
      const steps: FlashStepSpec[] = [];
      const sizeChecks: Array<{ partition: string; byteLength: number }> = [];

      if (imageSelection.vbmeta.mode === "auto") {
        const vbPart = `vbmeta_${targetSlot}`;
        const bytes = createEmptyDisabledVbmeta();
        steps.push({ partition: vbPart, label: `${vbPart} (AVB disabled)`, totalBytes: bytes.byteLength, rawBytes: bytes });
        sizeChecks.push({ partition: vbPart, byteLength: bytes.byteLength });
      } else if (imageSelection.vbmeta.mode === "custom") {
        if (!imageSelection.vbmeta.bytes || !imageSelection.vbmeta.consented) {
          throw new Error("Custom vbmeta.img is missing or unconsented. Go back to Configure.");
        }
        const vbPart = `vbmeta_${targetSlot}`;
        const { patched } = patchVbmetaDisableVerityAndVerification(imageSelection.vbmeta.bytes, pf.partitionSizes[vbPart]);
        steps.push({ partition: vbPart, label: `${vbPart} (AVB disabled)`, totalBytes: patched.byteLength, rawBytes: patched });
        sizeChecks.push({ partition: vbPart, byteLength: patched.byteLength });
      }

      steps.push({
        partition: `boot_${targetSlot}`,
        label: `boot_${targetSlot}`,
        totalBytes: bootResult.bootImg.byteLength,
        rawBytes: bootResult.bootImg,
      });
      sizeChecks.push({ partition: `boot_${targetSlot}`, byteLength: bootResult.bootImg.byteLength });

      if (bootResult.initBootImg) {
        steps.push({
          partition: `init_boot_${targetSlot}`,
          label: `init_boot_${targetSlot}`,
          totalBytes: bootResult.initBootImg.byteLength,
          rawBytes: bootResult.initBootImg,
        });
        sizeChecks.push({ partition: `init_boot_${targetSlot}`, byteLength: bootResult.initBootImg.byteLength });
      }

      steps.push(
        {
          partition: `vendor_boot_${targetSlot}`,
          label: `vendor_boot_${targetSlot}`,
          totalBytes: bootResult.vendorBootImg.byteLength,
          rawBytes: bootResult.vendorBootImg,
        },
        {
          partition: `dtbo_${targetSlot}`,
          label: `dtbo_${targetSlot}`,
          totalBytes: bootResult.dtboImg.byteLength,
          rawBytes: bootResult.dtboImg,
        }
      );
      sizeChecks.push(
        { partition: `vendor_boot_${targetSlot}`, byteLength: bootResult.vendorBootImg.byteLength },
        { partition: `dtbo_${targetSlot}`, byteLength: bootResult.dtboImg.byteLength }
      );

      if (userdataResult) {
        const totalEncoded = userdataResult.pieces.reduce((s, p) => s + p.encodedByteSize, 0);
        steps.push({
          partition: "userdata",
          label: "userdata (Debian rootfs)",
          totalBytes: totalEncoded,
          sparsePieces: userdataResult.pieces.map((meta) => ({
            index: meta.index,
            totalPieces: meta.totalPieces,
            encodedByteSize: meta.encodedByteSize,
            getSlices: () => workerClient.streamResparsePiece(meta.index),
          })),
        });
        sizeChecks.push({ partition: "userdata", byteLength: userdataResult.stats.logicalByteSize });
      }

      // Enforce non-empty payloads and static device.env partition limits even if bootloader omits partition-size:*
      const staticLimits: Record<string, number> = {
        [`boot_${targetSlot}`]: device.partitionLimits.boot,
        [`vendor_boot_${targetSlot}`]: device.partitionLimits.vendor_boot,
        [`dtbo_${targetSlot}`]: device.partitionLimits.dtbo,
        [`init_boot_${targetSlot}`]: device.partitionLimits.init_boot,
      };
      for (const st of steps) {
        if (!st.rawBytes) continue;
        if (st.rawBytes.byteLength === 0) {
          throw new Error(`Refusing to flash empty (0-byte) image for '${st.partition}'.`);
        }
        const staticCap = staticLimits[st.partition];
        if (staticCap !== undefined && st.rawBytes.byteLength > staticCap) {
          throw new Error(
            `Image for '${st.partition}' (${st.rawBytes.byteLength} B) exceeds device.env partition limit (${staticCap} B).`
          );
        }
        if (st.rawBytes.byteLength > pf.maxDownloadSize) {
          throw new Error(
            `Raw image for '${st.partition}' (${st.rawBytes.byteLength} B) exceeds live max-download-size (${pf.maxDownloadSize} B).`
          );
        }
      }

      const overflowErrors = validateImageSizesAgainstPartitions(pf, targetSlot, sizeChecks);
      if (overflowErrors.length > 0) throw new Error(overflowErrors.join(" "));

      if (cancelledRef.current || !stagingAbortRef.current) throw new Error("Cancelled by user");
      if (client.sessionState !== "connected" || client.sessionId !== pf.usbSessionId) {
        throw new Error("USB fastboot session changed or disconnected during staging. Reconnect and re-run checks.");
      }

      // 5. USB writes. Cancel is no longer possible from here on (stagingAbortRef cleared synchronously).
      stagingAbortRef.current = null;
      setPhase("flashing");
      mark("prepare", "done");
      mark("write", "active");
      const totalPlanBytes = steps.reduce((s, st) => s + st.totalBytes, 0);
      let completedBeforeStep = 0;
      let currentLabel = "Writing to phone…";
      report("write", currentLabel, 0, totalPlanBytes);

      await client.executeSlotBoundFlashPlan(
        { slot: targetSlot, steps, rebootAfter, maxDownloadSize: pf.maxDownloadSize },
        {
          onStepStart: (_idx, st) => {
            currentLabel = `Flashing ${st.partition}…`;
            report("write", currentLabel, completedBeforeStep, totalPlanBytes);
          },
          onStepProgress: (_idx, sent) => {
            report("write", currentLabel, completedBeforeStep + sent, totalPlanBytes);
          },
          onStepComplete: (_idx, st) => {
            completedBeforeStep += st.totalBytes;
          },
          onPhaseChange: (p) => {
            if (p === "activating") {
              activationAttemptedRef.current = true;
              mark("write", "done");
              mark("reboot", "active");
              report("activate", `Activating slot ${targetSlot}…`);
            } else if (p === "rebooting") {
              activationAttemptedRef.current = true;
              report("reboot", "Rebooting…");
            }
          },
        }
      );

      mark("write", "done");
      mark("reboot", "done");
      setProgress(null);

      await workerClient.cleanup();
      log("ok", "Cleaned up temporary OPFS scratch files.");

      onComplete({
        slot: targetSlot,
        flashedPartitions: steps.map((s) => s.partition),
        rebooted: rebootAfter,
        seedInjected: Boolean(userdataResult?.seedInjected),
        bootSha256: bootResult.outerSha256,
        userdataSha256: userdataResult?.outerSha256,
        fallbackHostname: pf.predictedFallbackHostname || null,
      });
    } catch (err) {
      stagingAbortRef.current = null;
      if (cancelledRef.current) {
        await props.onSweepScratch();
      } else {
        await workerClient.cleanup();
      }
      const msg = cancelledRef.current ? "Cancelled by user" : err instanceof Error ? err.message : String(err);
      setErrorMsg(msg);
      log(cancelledRef.current ? "warn" : "error", msg);
      setMilestones((prev) =>
        prev
          ? (Object.fromEntries(Object.entries(prev).map(([k, v]) => [k, v === "active" ? "error" : v])) as Record<
              MilestoneId,
              MilestoneStatus
            >)
          : prev
      );
      setProgress(null);
      const uncertainTransfer = err instanceof FastbootProtocolError && err.code === "UNCERTAIN";
      if (uncertainTransfer || activationAttemptedRef.current) {
        if (!uncertainTransfer) {
          await client.disconnect().catch(() => undefined);
        }
        setUncertainFault(activationAttemptedRef.current ? "after_activate" : "before_activate");
        onUncertainDisconnect();
      }
    } finally {
      stagingAbortRef.current = null;
      setPhase("idle");
      onFlashingChange(false);
    }
  };

  const handleCancelStaging = () => {
    const controller = stagingAbortRef.current;
    if (!controller) return;
    stagingAbortRef.current = null;
    cancelledRef.current = true;
    controller.abort();
    props.onAbortWorker();
  };

  if (outcome) {
    return <Completion {...props} outcome={outcome} />;
  }

  const canStart = Boolean(preflight) && preflightGatesSatisfied && !uncertainFault;
  const releaseLabel = imageSelection.mode === "release" ? (selectedRelease?.tag ?? "—") : "Local image files";

  return (
    <div className="space-y-8">
      <StepTitle title="Install" />

      <section>
        <dl className="kv">
          <dt>Phone</dt>
          <dd>
            {device.name} <span className="font-mono text-faint">{device.codename}</span>
          </dd>
          <dt>Image</dt>
          <dd className="font-mono">{releaseLabel}</dd>
          <dt>Slot</dt>
          <dd className="font-mono">{targetSlot}</dd>
          <dt>Writes</dt>
          <dd className="font-mono">{plannedPartitions.join(", ")}</dd>
          <dt>Verified Boot</dt>
          <dd>
            {imageSelection.vbmeta.mode === "auto"
              ? `Disabled on slot ${targetSlot} (replaces stock vbmeta with empty AVB0 header)`
              : imageSelection.vbmeta.mode === "custom"
                ? `Disabled on slot ${targetSlot} (patched stock vbmeta.img)`
                : `Unchanged on slot ${targetSlot}`}
          </dd>
          <dt>First boot</dt>
          <dd>
            {imageSelection.bootOnly
              ? "Existing userdata kept"
              : config.customize
                ? "Your settings"
                : "Stock defaults"}
          </dd>
        </dl>
        <div className="mt-4">
          <Check checked={rebootAfter} disabled={running} onChange={setRebootAfter}>
            Reboot into Debian when finished
          </Check>
        </div>
      </section>

      {uncertainFault && (
        <Notice
          tone="danger"
          role="alert"
          title={
            uncertainFault === "after_activate"
              ? "Active slot state is unknown"
              : "USB connection lost during a write"
          }
        >
          <p>
            {uncertainFault === "after_activate" ? (
              <>
                Slot activation or reboot verification failed, so the active slot state is unknown. The USB session was
                closed and nothing else will be written. Reconnect the phone in Fastboot Mode and verify the live{" "}
                <code>current-slot</code> readout before retrying.
              </>
            ) : (
              <>
                The transfer state is unknown, so the USB session was closed and the active slot was not switched.
                Nothing else will be written. Reconnect the phone in Fastboot Mode and run the checks again before
                retrying.
              </>
            )}
          </p>
          {errorMsg && <p className="mt-2 font-mono text-[13px]">{errorMsg}</p>}
          <button type="button" className="btn btn-secondary btn-sm mt-3" onClick={onBack}>
            Back to Connect
          </button>
        </Notice>
      )}

      {milestones && (
        <section className="space-y-5 border-t border-line pt-6" aria-live="polite">
          {progress && (
            <div className="space-y-2">
              <div className="flex items-baseline justify-between gap-4 text-sm">
                <p className="min-w-0 truncate font-medium">{progress.label}</p>
                {progress.percent !== null && <p className="shrink-0 tabular-nums">{progress.percent}%</p>}
              </div>
              <div
                className="progress"
                role="progressbar"
                aria-label={progress.label}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={progress.percent ?? undefined}
              >
                <span style={{ width: `${progress.percent ?? 0}%` }} />
              </div>
              {progress.loaded !== undefined && progress.total ? (
                <p className="text-[13px] text-faint tabular-nums">
                  {formatBytes(progress.loaded)} of {formatBytes(progress.total)}
                  {rate !== null && rate > 0 ? ` · ${formatBytes(rate)}/s` : ""}
                </p>
              ) : null}
            </div>
          )}

          <ol className="space-y-1.5 text-sm">
            <Milestone status={milestones.download}>Download and verify</Milestone>
            <Milestone status={milestones.prepare}>Prepare image</Milestone>
            <Milestone status={milestones.write}>Write partitions</Milestone>
            <Milestone status={milestones.reboot}>{rebootAfter ? "Activate slot and reboot" : "Activate slot"}</Milestone>
          </ol>

          {phase === "flashing" && (
            <p role="status" className="text-sm font-medium">
              Writing to phone — do not disconnect USB.
            </p>
          )}
        </section>
      )}

      {errorMsg && !uncertainFault && (
        <Notice tone="danger" role="alert" title="Install stopped">
          <span className="font-mono text-[13px]">{errorMsg}</span>
        </Notice>
      )}

      <LogDisclosure logs={logs} />

      <div className="border-t border-line pt-6">
        <div className="flex items-center justify-between gap-3">
          <button type="button" className="btn btn-secondary" disabled={running} onClick={onBack}>
            Back
          </button>
          <div className="flex gap-3">
            {phase === "staging" && (
              <button type="button" className="btn btn-secondary" onClick={handleCancelStaging}>
                Cancel
              </button>
            )}
            <button type="button" className="btn btn-primary" disabled={!canStart || running} onClick={() => void handleStart()}>
              {running ? "Installing…" : errorMsg ? "Retry install" : "Start install"}
            </button>
          </div>
        </div>
        {!canStart && !uncertainFault && !running && (
          <p className="mt-3 text-right text-sm text-faint">Connect the phone and complete the checks first.</p>
        )}
      </div>
    </div>
  );
}

const MILESTONE_MARK: Record<MilestoneStatus, string> = { pending: "", active: "•", done: "✓", error: "✕" };

function Milestone({ status, children }: { status: MilestoneStatus; children: ReactNode }) {
  return (
    <li className="flex items-center gap-3" aria-current={status === "active" ? "step" : undefined}>
      <span
        aria-hidden="true"
        className={cx(
          "flex h-4 w-4 shrink-0 items-center justify-center rounded-full border text-[10px] leading-none font-bold",
          status === "pending" && "border-line-strong",
          status === "active" && "border-accent text-accent",
          status === "done" && "border-ok text-ok",
          status === "error" && "border-danger text-danger"
        )}
      >
        {MILESTONE_MARK[status]}
      </span>
      <span
        className={cx(
          status === "pending" && "text-faint",
          status === "active" && "font-medium",
          status === "error" && "text-danger"
        )}
      >
        {children}
      </span>
      <span className="sr-only">({status})</span>
    </li>
  );
}

function LogDisclosure({ logs }: { logs: FastbootLogEntry[] }) {
  const boxRef = useRef<HTMLPreElement | null>(null);
  useEffect(() => {
    const box = boxRef.current;
    if (box) box.scrollTop = box.scrollHeight;
  }, [logs.length]);
  const text = logs.map((l) => `${l.timestamp} ${l.level.toUpperCase().padEnd(5)} ${l.message}`).join("\n");

  return (
    <Disclosure summary="Show log">
      <div className="space-y-2">
        <div className="flex justify-end">
          <CopyButton text={() => text} label="Copy log" />
        </div>
        <pre ref={boxRef} role="log" tabIndex={0} className="codeblock max-h-64 overflow-y-auto whitespace-pre-wrap">
          {text || "No output yet."}
        </pre>
      </div>
    </Disclosure>
  );
}

function Completion({ device, config, outcome, onReset }: Props & { outcome: FlashOutcomeSummary }) {
  const seeded = outcome.seedInjected;
  const user = seeded && config.username.trim() ? config.username.trim() : FACTORY_USER;
  const host =
    seeded && config.hostname.trim()
      ? config.hostname.trim()
      : (outcome.fallbackHostname ?? `${device.codename}-<serial>`);
  const sshCmd = `ssh ${user}@${host}.local`;

  return (
    <div className="space-y-8">
      <StepTitle title="Installation complete">
        {outcome.rebooted
          ? `Slot ${outcome.slot} is active and the phone is booting Debian. First boot takes about a minute.`
          : `Slot ${outcome.slot} is active. Select Start on the bootloader screen to boot Debian.`}
      </StepTitle>

      <section className="space-y-2">
        <h2 className="text-base font-semibold">Log in</h2>
        <div className="flex items-stretch gap-2">
          <pre className="codeblock min-w-0 flex-1">{sshCmd}</pre>
          <div className="flex items-center">
            <CopyButton text={sshCmd} />
          </div>
        </div>
      </section>

      <section className="border-t border-line pt-6">
        <h2 className="mb-3 text-base font-semibold">First boot</h2>
        <ul className="list-disc space-y-2 pl-5 text-sm text-muted marker:text-faint">
          {seeded ? (
            <li>
              The phone joins {config.wifiEnabled ? `Wi-Fi “${config.wifiSsid}”` : "wired Ethernet"} with your settings.
            </li>
          ) : (
            <>
              <li>Connect a USB-C Ethernet adapter or dock; the phone gets an address over DHCP.</li>
              <li>
                Log in as <code>pixel</code> / <code>headless</code>, then change the password with <code>passwd</code>.
              </li>
            </>
          )}
          <li>
            Not on the network? Plug it into a computer: a serial console appears as <code>/dev/ttyACM0</code> or a COM
            port.
          </li>
          <li>Hold Volume Down while it restarts to get back to Fastboot Mode.</li>
          {config.customize && config.frigate.enabled && seeded && (
            <li>
              Frigate installs in the background after SSH is up: <code>tail -f /var/log/frigate-bootstrap.log</code>
            </li>
          )}
        </ul>
        <p className="mt-4 font-mono text-[13px] text-faint">Wrote {outcome.flashedPartitions.join(", ")}</p>
      </section>

      <div className="border-t border-line pt-6">
        <button type="button" className="btn btn-secondary" onClick={onReset}>
          Flash another device
        </button>
      </div>
    </div>
  );
}
