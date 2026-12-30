import { useEffect, useRef, useState, type ReactNode } from "react";
import { fetchReleaseSha256Map, formatBytes, rootfsForDistro, type ReleaseSummary } from "../api/releases";
import {
  DEFAULT_WIFI_AP_IP_CIDR,
  expectedFactoryUserForRelease,
  FACTORY_USER,
  isXun,
  LEGACY_FACTORY_USER,
  parseApIpv4Cidr,
  resolveTargetUsername,
  type HeadlessConfig,
} from "../config/schema";
import { buildNoCloudSeed } from "../config/seed";
import { parseSshKeysBlock } from "../config/ssh-key";
import {
  FastbootProtocolError,
  type FastbootLogEntry,
  type WebUsbFastbootClient,
} from "../fastboot/client";
import { assertValidBootImageSet, type SlotName } from "../fastboot/guardrails";
import {
  assertLivePartitionsPresent,
  buildValidatedSlotBoundFlashPlan,
  getRequiredBootPartitions,
  type PreflightReport,
} from "../fastboot/preflight";
import { createEmptyDisabledVbmeta, patchVbmetaDisableVerityAndVerification } from "../fastboot/vbmeta";
import {
  DISTRO_LABELS,
  distroSupportsWorkload,
  getDistroMetadata,
  matchesDeviceProduct,
  supportsFrigateInternalCamera,
  supportsFrigatePreset,
  type DeviceProfile,
} from "../types/devices";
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
  /** True when only boot partitions were flashed (existing userdata and credentials kept untouched). */
  bootOnly?: boolean;
  /** Baked-in factory account probed from the flashed rootfs (/etc/headless-phone/factory-user, or pixel on legacy images). */
  factoryUser?: string | null;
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

export function formatBootSetLogEntry(
  device: Pick<DeviceProfile, "hasInitBoot" | "hasVendorBoot" | "hasVendorKernelBoot" | "hasDtbo">,
  bootResult: BootBundleResult,
  isLooseLocal: boolean
): { level: FastbootLogEntry["level"]; message: string } {
  const parts = [`boot.img=${formatBytes(bootResult.bootImg.byteLength)}`];
  if (device.hasInitBoot && bootResult.initBootImg) {
    parts.push(`init_boot.img=${formatBytes(bootResult.initBootImg.byteLength)}`);
  }
  if (device.hasVendorBoot && bootResult.vendorBootImg) {
    parts.push(`vendor_boot.img=${formatBytes(bootResult.vendorBootImg.byteLength)}`);
  }
  if (device.hasVendorKernelBoot && bootResult.vendorKernelBootImg) {
    parts.push(`vendor_kernel_boot.img=${formatBytes(bootResult.vendorKernelBootImg.byteLength)}`);
  }
  if (device.hasDtbo && bootResult.dtboImg) {
    parts.push(`dtbo.img=${formatBytes(bootResult.dtboImg.byteLength)}`);
  }
  if (isLooseLocal) {
    return {
      level: "warn",
      message: `Local loose boot images loaded (unverified — no SHA256SUMS.txt) (${parts.join(", ")})`,
    };
  }
  if (!bootResult.innerVerified && !bootResult.outerVerified) {
    return {
      level: "warn",
      message: `Local boot bundle is missing SHA256SUMS.txt (unverified archive — validating device & binary headers only) (${parts.join(", ")})`,
    };
  }
  return {
    level: "ok",
    message: `Boot set verified (${parts.join(", ")})`,
  };
}

/**
 * Resolve the factory account recorded on a finished install:
 * - Boot-only installs leave existing userdata untouched (`null`).
 * - Full installs honor the probed `/etc/headless-phone/factory-user`, falling back to
 *   `LEGACY_FACTORY_USER` (`pixel`) ONLY when a valid image genuinely lacks the marker (`<= v0.6.0`).
 */
export function resolveOutcomeFactoryUser(
  bootOnly: boolean,
  probedFactoryUser: string | null | undefined
): string | null {
  if (bootOnly) return null;
  return probedFactoryUser ?? LEGACY_FACTORY_USER;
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

  const distro = imageSelection.selectedDistro;
  const plannedPartitions: string[] = [];
  if (imageSelection.vbmeta.mode !== "skip") plannedPartitions.push(`vbmeta_${targetSlot}`);
  for (const kind of getRequiredBootPartitions(device)) {
    plannedPartitions.push(`${kind}_${targetSlot}`);
  }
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
      !matchesDeviceProduct(pf.product, device) ||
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
      if (!device.supportedDistros.includes(distro)) throw new Error("Unsupported OS for the selected device.");
      // 0. Fail closed before downloading or flashing if any planned partition size is missing on the device.
      assertLivePartitionsPresent(pf, targetSlot, plannedPartitions);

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
      let isLooseLocalBoot = false;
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
            connectedProduct: pf.product,
            partitionLimits: device.partitionLimits,
            requireInitBoot: device.hasInitBoot,
            requireVendorBoot: device.hasVendorBoot,
            requireVendorKernelBoot: device.hasVendorKernelBoot,
            requireDtbo: device.hasDtbo,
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
            connectedProduct: pf.product,
            partitionLimits: device.partitionLimits,
            requireInitBoot: device.hasInitBoot,
            requireVendorBoot: device.hasVendorBoot,
            requireVendorKernelBoot: device.hasVendorKernelBoot,
            requireDtbo: device.hasDtbo,
          },
          onPipelineProgress("boot images")
        );
      } else {
        isLooseLocalBoot = true;
        const b = imageSelection.local.bootImgFile;
        const ib = device.hasInitBoot ? imageSelection.local.initBootImgFile : null;
        const vb = device.hasVendorBoot ? imageSelection.local.vendorBootImgFile : null;
        const vkb = device.hasVendorKernelBoot ? imageSelection.local.vendorKernelBootImgFile : null;
        const dt = device.hasDtbo ? imageSelection.local.dtboImgFile : null;
        const missingLocal: string[] = [];
        if (!b) missingLocal.push("boot.img");
        if (device.hasInitBoot && !ib) missingLocal.push("init_boot.img");
        if (device.hasVendorBoot && !vb) missingLocal.push("vendor_boot.img");
        if (device.hasVendorKernelBoot && !vkb) missingLocal.push("vendor_kernel_boot.img");
        if (device.hasDtbo && !dt) missingLocal.push("dtbo.img");
        if (missingLocal.length > 0) {
          throw new Error(`Missing required local boot image(s): ${missingLocal.join(", ")}.`);
        }
        report("local-boot", "Reading boot images…");
        bootResult = {
          bootImg: new Uint8Array(await b!.arrayBuffer()),
          initBootImg: ib ? new Uint8Array(await ib.arrayBuffer()) : undefined,
          vendorBootImg: vb ? new Uint8Array(await vb.arrayBuffer()) : undefined,
          vendorKernelBootImg: vkb ? new Uint8Array(await vkb.arrayBuffer()) : undefined,
          dtboImg: dt ? new Uint8Array(await dt.arrayBuffer()) : undefined,
          innerVerified: false,
          innerSha256: {},
        };
      }

      if (cancelledRef.current) throw new Error("Cancelled by user");
      report("boot:verify", "Validating boot image headers & AVB footers…");
      assertValidBootImageSet(device, bootResult, {
        slot: targetSlot,
        livePartitionSizes: pf.partitionSizes,
      });
      const bootLog = formatBootSetLogEntry(device, bootResult, isLooseLocalBoot);
      log(bootLog.level, bootLog.message);

      // 3. Userdata (+ optional NoCloud seed injection)
      let userdataResult: UserdataPrepareResult | null = null;
      if (!imageSelection.bootOnly) {
        const maxLogical = pf.partitionSizes.userdata
          ? Math.min(pf.partitionSizes.userdata, 4 * 1024 * 1024 * 1024)
          : 4 * 1024 * 1024 * 1024;
        const deviceSupportsFrigate = supportsFrigatePreset(device);
        const deviceSupportsInternalCameras = supportsFrigateInternalCamera(device);
        const seedFiles = config.customize
          ? buildNoCloudSeed(config, {
              deviceCodename: device.codename,
              deviceSoc: device.soc,
              allowedCameraIds: device.cameras.map((c) => c.id),
              frigateSupported: deviceSupportsFrigate,
              frigateInternalCameraSupported: deviceSupportsInternalCameras,
              kismetSupported: device.supportsKismet,
              distro,
              kdeDesktopSupported: device.supportsKdeDesktop,
              supportsChargeLimit: device.supportsChargeLimit,
              selectedReleaseTag: imageSelection.mode === "release" ? selectedRelease?.tag ?? null : null,
              maskSecrets: false,
            })
          : undefined;
        const knownFactoryUser =
          imageSelection.mode === "release" ? expectedFactoryUserForRelease(selectedRelease?.tag) : null;
        const seedAccountCheck = config.customize
          ? {
              username: resolveTargetUsername(config.username, knownFactoryUser),
              hasCredentials:
                Boolean(config.password) || parseSshKeysBlock(config.sshKeysText).validKeys.length > 0,
            }
          : undefined;
        const requireFrigateCaps =
          config.customize && deviceSupportsFrigate && config.frigate.enabled
            ? {
                internalCamera: deviceSupportsInternalCameras && config.frigate.cameraMode === "internal",
                pinnedRef: config.frigate.pinnedRef.trim(),
                deviceSoc: device.soc,
              }
            : undefined;

        const rootfs = rootfsForDistro(devBundle, distro);
        if (imageSelection.mode === "release" && rootfs) {
          const expectedSha = releaseSums?.get(rootfs.name);
          if (!expectedSha) throw new Error(`SHA256SUMS.txt missing digest for ${rootfs.name}`);
          log("info", `Streaming ${rootfs.name} (${formatBytes(rootfs.size)}) into OPFS...`);
          report("rootfs:start", "Downloading rootfs…");
          userdataResult = await workerClient.prepareUserdata(
            {
              source: {
                kind: "url",
                url: rootfs.proxyUrl,
                format: "simg.zst",
                expectedSize: rootfs.size,
                expectedSha256: expectedSha,
              },
              maxLogicalBytes: maxLogical,
              maxDownloadSize: pf.maxDownloadSize,
              expectedDevice: device.codename,
              expectedDistro: distro,
              seedFiles,
              seedAccountCheck,
              requireFrigateCaps,
            },
            onPipelineProgress("rootfs")
          );
        } else if (imageSelection.mode === "local" && imageSelection.local.userdataFile) {
          const fmt = detectLocalUserdataFormat(imageSelection.local.userdataFile);
          if (!fmt) throw new Error("Unsupported local userdata image extension");
          log("info", `Staging local ${imageSelection.local.userdataFile.name} (${fmt}) into OPFS...`);
          report("rootfs:start", "Reading rootfs…");
          userdataResult = await workerClient.prepareUserdata(
            {
              source: { kind: "file", file: imageSelection.local.userdataFile, format: fmt },
              maxLogicalBytes: maxLogical,
              maxDownloadSize: pf.maxDownloadSize,
              expectedDevice: device.codename,
              expectedDistro: distro,
              seedFiles,
              seedAccountCheck,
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

      // 4. Validate live partition sizes, boot image headers/AVB footers & assemble slot-bound flash plan
      let vbmetaStep: { label: string; rawBytes: Uint8Array } | undefined;
      if (imageSelection.vbmeta.mode === "auto") {
        const vbPart = `vbmeta_${targetSlot}`;
        vbmetaStep = { label: `${vbPart} (AVB disabled)`, rawBytes: createEmptyDisabledVbmeta() };
      } else if (imageSelection.vbmeta.mode === "custom") {
        if (!imageSelection.vbmeta.bytes || !imageSelection.vbmeta.consented) {
          throw new Error("Custom vbmeta.img is missing or unconsented. Go back to Configure.");
        }
        const vbPart = `vbmeta_${targetSlot}`;
        const { patched } = patchVbmetaDisableVerityAndVerification(imageSelection.vbmeta.bytes, pf.partitionSizes[vbPart]);
        vbmetaStep = { label: `${vbPart} (AVB disabled)`, rawBytes: patched };
      }

      const userdataStep = userdataResult
        ? {
            label: `userdata (${DISTRO_LABELS[distro]} rootfs)`,
            logicalByteSize: userdataResult.stats.logicalByteSize,
            totalEncodedBytes: userdataResult.pieces.reduce((s, p) => s + p.encodedByteSize, 0),
            sparsePieces: userdataResult.pieces.map((meta) => ({
              index: meta.index,
              totalPieces: meta.totalPieces,
              encodedByteSize: meta.encodedByteSize,
              getSlices: () => workerClient.streamResparsePiece(meta.index),
            })),
          }
        : undefined;

      const plan = buildValidatedSlotBoundFlashPlan({
        device,
        preflight: pf,
        slot: targetSlot,
        bootImages: bootResult,
        vbmetaStep,
        userdataStep,
        rebootAfter,
      });

      if (cancelledRef.current || !stagingAbortRef.current) throw new Error("Cancelled by user");
      if (client.sessionState !== "connected" || client.sessionId !== pf.usbSessionId) {
        throw new Error("USB fastboot session changed or disconnected during staging. Reconnect and re-run checks.");
      }

      // 5. USB writes. Cancel is no longer possible from here on (stagingAbortRef cleared synchronously).
      stagingAbortRef.current = null;
      setPhase("flashing");
      mark("prepare", "done");
      mark("write", "active");
      const totalPlanBytes = plan.steps.reduce((s, st) => s + st.totalBytes, 0);
      let completedBeforeStep = 0;
      let currentLabel = "Writing to phone…";
      report("write", currentLabel, 0, totalPlanBytes);

      await client.executeSlotBoundFlashPlan(plan, {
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
      });

      mark("write", "done");
      mark("reboot", "done");
      setProgress(null);

      await workerClient.cleanup();
      log("ok", "Cleaned up temporary OPFS scratch files.");

      onComplete({
        slot: targetSlot,
        flashedPartitions: plan.steps.map((s) => s.partition),
        rebooted: rebootAfter,
        seedInjected: Boolean(userdataResult?.seedInjected),
        bootSha256: bootResult.outerSha256,
        userdataSha256: userdataResult?.outerSha256,
        fallbackHostname: pf.predictedFallbackHostname || null,
        bootOnly: imageSelection.bootOnly,
        factoryUser: resolveOutcomeFactoryUser(imageSelection.bootOnly, userdataResult?.capabilities.factoryUser),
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
            {device.name}{" "}
            <span className="font-mono text-faint">
              {preflight?.product &&
              matchesDeviceProduct(preflight.product, device) &&
              preflight.product.trim() !== device.codename
                ? `${device.codename} · ${preflight.product.trim()}`
                : device.codename}
            </span>
          </dd>
          <dt>Image</dt>
          <dd className="font-mono">{releaseLabel}</dd>
          <dt>Operating system</dt>
          <dd>{imageSelection.bootOnly ? "Keep existing OS" : DISTRO_LABELS[distro]}</dd>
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
            Reboot into {imageSelection.bootOnly ? "the existing OS" : DISTRO_LABELS[distro]} when finished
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

function Completion({ device, releases, imageSelection, config, outcome, onReset }: Props & { outcome: FlashOutcomeSummary }) {
  const bootOnly = Boolean(outcome.bootOnly);
  const os = bootOnly ? "the existing OS" : DISTRO_LABELS[imageSelection.selectedDistro];
  const seeded = !bootOnly && outcome.seedInjected;
  const selectedRelease =
    imageSelection.mode === "release" ? findSelectedRelease(releases, device, imageSelection.selectedReleaseTag) : null;
  const knownFactoryUser =
    imageSelection.mode === "release" ? expectedFactoryUserForRelease(selectedRelease?.tag) : null;
  const unseededUser = outcome.factoryUser ?? knownFactoryUser ?? FACTORY_USER;
  const user = seeded ? resolveTargetUsername(config.username, knownFactoryUser) : unseededUser;
  const host =
    seeded && config.hostname.trim()
      ? config.hostname.trim()
      : (outcome.fallbackHostname ?? `${device.codename}-<serial>`);
  const sshCmd = `ssh ${user}@${host}.local`;
  const isWifiAp = seeded && config.wifiEnabled && config.wifiMode === "ap";
  const useSerial = !bootOnly && isXun(device.codename, device.soc) && !(seeded && config.wifiEnabled);
  const serialLocked = seeded && !config.password &&
    (user !== unseededUser || (config.disablePasswordAuth && config.lockFactoryPassword));
  const parsedAp = isWifiAp ? parseApIpv4Cidr(config.wifiApIpCidr) : null;
  const apIp = parsedAp && parsedAp.ok ? parsedAp.value.ip : DEFAULT_WIFI_AP_IP_CIDR.split("/")[0]!;

  return (
    <div className="space-y-8">
      <StepTitle title="Installation complete">
        {outcome.rebooted
          ? `Slot ${outcome.slot} is active and the phone is booting ${os}. ${bootOnly ? "Boot images updated." : "First boot takes about a minute."}`
          : device.usbVendorId === "0fce"
            ? `Slot ${outcome.slot} is active. Reboot or power-cycle the phone to boot ${os}.`
            : `Slot ${outcome.slot} is active. Select Start on the bootloader screen to boot ${os}.`}
      </StepTitle>

      <section className="space-y-2">
        <h2 className="text-base font-semibold">Log in</h2>
        {bootOnly ? (
          <p className="text-sm text-muted">
            Boot images only: existing <code>userdata</code>, hostname, network settings, and SSH credentials were kept
            untouched. Log in via SSH using your existing account and hostname.
          </p>
        ) : (
          <>
            <div className="flex items-stretch gap-2">
              <pre className="codeblock min-w-0 flex-1">{sshCmd}</pre>
              <div className="flex items-center">
                <CopyButton text={sshCmd} />
              </div>
            </div>
            {isWifiAp && (
              <div className="flex items-stretch gap-2">
                <pre className="codeblock min-w-0 flex-1">{`ssh ${user}@${apIp}`}</pre>
                <div className="flex items-center">
                  <CopyButton text={`ssh ${user}@${apIp}`} />
                </div>
              </div>
            )}
          </>
        )}
      </section>

      <section className="border-t border-line pt-6">
        <h2 className="mb-3 text-base font-semibold">{bootOnly ? "Next steps" : "First boot"}</h2>
        <ul className="list-disc space-y-2 pl-5 text-sm text-muted marker:text-faint">
          {bootOnly ? null : useSerial && serialLocked ? (
            <li>
              This account has no local password for the USB serial console. To connect, provision Wi-Fi or set a
              local password in first-boot settings before reinstalling.
            </li>
          ) : useSerial ? (
            <>
              <li>
                Connect the tablet to a computer and open the USB serial recovery console on <code>/dev/ttyACM0</code>{" "}
                or the corresponding COM port. Log in as <code>{user}</code>
                {seeded && config.password
                  ? " with your configured password."
                  : <> / <code>headless</code> and change the password with <code>passwd</code>.</>}
              </li>
              <li>
                {getDistroMetadata(imageSelection.selectedDistro).serialWifiHintKind === "nmcli" ? (
                  <>Join Wi-Fi with <code>sudo nmcli device wifi connect "YourNetwork" --ask</code>, then use SSH.</>
                ) : "Configure Wi-Fi with Netplan before using SSH."}
              </li>
            </>
          ) : seeded ? (
            isWifiAp ? (
              <li>
                The phone broadcasts Wi-Fi AP “{config.wifiSsid.trim()}” (<code>{apIp}</code>) with DHCP. Connect to it
                and log in with <code>{sshCmd}</code> or <code>ssh {user}@{apIp}</code>.
              </li>
            ) : (
              <li>
                The phone joins {config.wifiEnabled ? `Wi-Fi “${config.wifiSsid}”` : "wired Ethernet"} with your
                settings.
              </li>
            )
          ) : (
            <>
              <li>Connect a USB-C Ethernet adapter or dock; the phone gets an address over DHCP.</li>
              <li>
                Log in as <code>{unseededUser}</code> / <code>headless</code>, then change the password with{" "}
                <code>passwd</code>.
              </li>
            </>
          )}
          {!useSerial && (
            <li>
              Not on the network? Plug it into a computer: a serial console appears as <code>/dev/ttyACM0</code> or a COM
              port.
            </li>
          )}
          <li>{device.fastbootReturnHint}</li>
          {config.customize && distroSupportsWorkload(imageSelection.selectedDistro, "frigate") && supportsFrigatePreset(device) && config.frigate.enabled && seeded && (
            <li>
              Frigate installs in the background after SSH is up: <code>tail -f /var/log/frigate-bootstrap.log</code>
            </li>
          )}
          {config.kdeDesktop.enabled && seeded && (
            <li>
              KDE Plasma installs in the background. Follow progress with <code>journalctl -fu kde-desktop-bootstrap.service</code>.
            </li>
          )}
          {config.t3os.enabled && seeded && (
            <li>
              t3os Agent Host (unofficial arm64 port) installs in the background after SSH is up:{" "}
              <code>tail -f /var/log/t3os-bootstrap.log</code> (or <code>journalctl -fu t3os-bootstrap.service</code>).
            </li>
          )}
          {config.customize && distroSupportsWorkload(imageSelection.selectedDistro, "kismet") && config.kismet.enabled && seeded && (
            <li>
              Kismet installs in the background after SSH is up: <code>tail -f /var/log/kismet-bootstrap.log</code>.{" "}
              {config.kismet.webAccess === "lan" ? (
                <>
                  Once running, view generated Web UI credentials with{" "}
                  <code>sudo cat /etc/headless-kismet/admin.creds</code> and open{" "}
                  <code>{`http://${host}.local:2501`}</code>.
                </>
              ) : config.kismet.wifiScan ? (
                <>
                  Once running, view generated Web UI credentials with{" "}
                  <code>sudo cat /etc/headless-kismet/admin.creds</code>, forward port 2501 with{" "}
                  <code>{`ssh -L 2501:127.0.0.1:2501 ${user}@${host}.local`}</code>, and open{" "}
                  <code>http://127.0.0.1:2501</code>.
                </>
              ) : (
                <>
                  Once running, forward port 2501 with{" "}
                  <code>{`ssh -L 2501:127.0.0.1:2501 ${user}@${host}.local`}</code> and open{" "}
                  <code>http://127.0.0.1:2501</code> to set up your login.
                </>
              )}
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
