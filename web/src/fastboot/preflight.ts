/**
 * Fastboot preflight inspection and bootloader verification.
 *
 * Addresses key safety invariants on Google Tensor A/B devices:
 *   - Verifies product == selected device, unlocked == yes, slot-count == 2, is-userspace != yes.
 *   - Reads live max-download-size and live partition sizes before flashing.
 *   - Recommends the currently active slot (whose bootloader was just verified in fastboot)
 *     so installs don't jump onto an unverified inactive slot.
 *   - Checks active slot version-bootloader against the device's tested bootloader list without
 *     mutating A/B metadata via set_active.
 *   - Computes predicted unseeded mDNS hostname locally from serialno (never leaves the browser).
 */

import {
  DEFAULT_DISTRO,
  DISTRO_LABELS,
  getAcceptedFastbootProducts,
  isExperimentalDistroInstall,
  matchesDeviceProduct,
  type DeviceProfile,
  type Distro,
} from "../types/devices";
import {
  assertValidBootImageSet,
  assertValidSlot,
  FastbootGuardrailError,
  type BootImageSetPayloads,
  type BootPartitionKind,
  type SlotName,
} from "./guardrails";
import type { FlashStepSpec, SlotBoundFlashPlan, WebUsbFastbootClient } from "./client";
import { inspectVbmetaImage } from "./vbmeta";

export interface SlotStatus {
  slot: SlotName;
  successful: string;
  unbootable: string;
  retryCount: string;
}

export interface PreflightReport {
  /** Target device profile codename this report was evaluated against. */
  deviceCodename: string;
  /** Selected OS distro this report was evaluated against. */
  distro: Distro;
  /** Whether the install is boot-only (keeps existing rootfs untouched). */
  bootOnly: boolean;
  /** Monotonic WebUSB session identifier bound to the connected device handle. */
  usbSessionId: number;
  product: string;
  isUserspace: boolean;
  unlocked: boolean;
  slotCount: number;
  currentSlot: SlotName | null;
  recommendedSlot: SlotName;
  slots: Record<SlotName, SlotStatus>;
  versionBootloader: string;
  versionBaseband: string;
  maxDownloadSize: number;
  partitionSizes: Partial<Record<string, number>>;
  /** Local-only serial used to predict unseeded fallback hostname; never sent over network. */
  serialno: string;
  predictedFallbackHostname: string;
  bootloaderAllowlistStatus: "matched" | "mismatched" | "unverified_device";
  /** Slot-independent blocking errors (product, unlocked, fastbootd, slot-count). */
  baseBlockingErrors?: string[];
  /** Per-slot required partition presence errors. */
  slotPartitionErrors?: Record<SlotName, string[]>;
  blockingErrors: string[];
  warnings: string[];
}

export function parseFastbootSize(raw: string | null, fallback: number): number {
  if (!raw) return fallback;
  const cleaned = raw.trim();
  let parsed: number;
  if (/^0[xX][0-9a-fA-F]+$/.test(cleaned)) {
    parsed = Number.parseInt(cleaned.slice(2), 16);
  } else if (/^[0-9]+$/.test(cleaned)) {
    parsed = Number.parseInt(cleaned, 10);
  } else if (/^[0-9a-fA-F]+$/.test(cleaned)) {
    parsed = Number.parseInt(cleaned, 16);
  } else {
    return fallback;
  }
  if (!Number.isSafeInteger(parsed) || parsed <= 0) return fallback;
  return parsed;
}

/**
 * Return the ordered boot partition kinds required by a device profile.
 */
export function getRequiredBootPartitions(
  device: Pick<DeviceProfile, "hasInitBoot" | "hasVendorBoot" | "hasVendorKernelBoot" | "hasDtbo">
): BootPartitionKind[] {
  const parts: BootPartitionKind[] = ["boot"];
  if (device.hasInitBoot) parts.push("init_boot");
  if (device.hasVendorBoot) parts.push("vendor_boot");
  if (device.hasVendorKernelBoot) parts.push("vendor_kernel_boot");
  if (device.hasDtbo) parts.push("dtbo");
  return parts;
}

/**
 * Predict firstboot-setup's unseeded fallback hostname (`<codename>-<last6-alnum-lower>`).
 * Mirrors rootfs/overlay/usr/local/sbin/firstboot-setup line 42 exactly.
 */
export function predictFallbackHostname(codename: string, serialno: string): string {
  const alnum = serialno.replace(/[^A-Za-z0-9]/g, "").toLowerCase();
  const suffix = alnum.length >= 6 ? alnum.slice(-6) : alnum || "node";
  return `${codename.toLowerCase()}-${suffix}`;
}

export interface PreflightEvalInput {
  device: DeviceProfile;
  distro?: Distro;
  bootOnly?: boolean;
  usbSessionId?: number;
  product: string;
  isUserspace: boolean;
  unlocked: boolean;
  slotCount: number;
  currentSlot: SlotName | null;
  slots: Record<SlotName, SlotStatus>;
  versionBootloader: string;
  versionBaseband: string;
  maxDownloadSize: number;
  partitionSizes: Partial<Record<string, number>>;
  serialno: string;
}

/** Return the required slotted boot partition names for a device profile on a given slot. */
export function requiredBootPartitionsForSlot(
  device: Pick<DeviceProfile, "hasInitBoot" | "hasVendorBoot" | "hasVendorKernelBoot" | "hasDtbo">,
  slot: SlotName
): string[] {
  return getRequiredBootPartitions(device).map((kind) => `${kind}_${slot}`);
}

export function evaluatePreflight(input: PreflightEvalInput): PreflightReport {
  const { device } = input;
  const effectiveDistro: Distro = input.distro ?? DEFAULT_DISTRO;
  const effectiveBootOnly = Boolean(input.bootOnly);
  const experimentalDistroRootfs = isExperimentalDistroInstall(device, effectiveDistro, effectiveBootOnly);
  const baseBlockingErrors: string[] = [];
  const warnings: string[] = [];
  const product = input.product.trim();

  if (!product) {
    baseBlockingErrors.push("Could not read fastboot variable 'product' from connected device.");
  } else if (!matchesDeviceProduct(product, device)) {
    const accepted = getAcceptedFastbootProducts(device);
    const expectedDesc =
      accepted.length > 1
        ? `'${device.codename}' (${device.name}; accepted products: ${accepted.join(", ")})`
        : `'${device.codename}' (${device.name})`;
    baseBlockingErrors.push(
      `Product mismatch: connected device reports '${product}', but you selected ${expectedDesc}.`
    );
  }

  if (input.isUserspace) {
    baseBlockingErrors.push(
      "Device is in userspace fastbootd (is-userspace=yes). Reboot into the bootloader first before flashing."
    );
  }

  if (!input.unlocked) {
    const unlockHint =
      device.usbVendorId === "0fce"
        ? "Unlock the bootloader with Sony's unlock code (`fastboot oem unlock 0x<KEY>`) first."
        : device.codename === "xun"
          ? "Enable OEM unlocking in Android Developer Options and unlock the bootloader via Xiaomi Mi Unlock first."
          : "Enable OEM unlocking in Android Developer Options and run `fastboot flashing unlock` first.";
    baseBlockingErrors.push(`Bootloader is locked (unlocked != yes). ${unlockHint}`);
  }

  const slotPartitionErrors: Record<SlotName, string[]> = { a: [], b: [] };
  if (input.slotCount !== 2 || !input.currentSlot) {
    baseBlockingErrors.push(
      `Expected an A/B device with slot-count=2 and valid current-slot (got slot-count=${input.slotCount}, current-slot=${input.currentSlot ?? "<unknown>"}).`
    );
  } else {
    for (const s of ["a", "b"] as const) {
      for (const part of requiredBootPartitionsForSlot(device, s)) {
        const limit = input.partitionSizes[part];
        if (limit === undefined || !Number.isFinite(limit) || limit <= 0) {
          slotPartitionErrors[s].push(
            `Target partition '${part}' was not reported by the bootloader (missing or zero size); refusing to flash.`
          );
        }
      }
    }
  }

  let recommendedSlot: SlotName;
  if (device.preferDefaultSlot) {
    recommendedSlot = device.defaultSlot;
  } else if (device.preferInactiveSlot && input.currentSlot) {
    const inactive = input.currentSlot === "a" ? "b" : "a";
    const activeSuccess = input.slots[input.currentSlot]?.successful?.trim().toLowerCase();
    const inactiveSuccess = input.slots[inactive]?.successful?.trim().toLowerCase();
    // Stage 1 leaves its slot explicitly unsuccessful. Missing metadata cannot establish that.
    if (![activeSuccess, inactiveSuccess].every((value) => value === "yes" || value === "no")) {
      recommendedSlot = inactive;
      warnings.push(
        "Fastboot slot-successful metadata was unavailable for one or both slots. Verify which slot holds stock Android before flashing. Keep that fallback slot untouched."
      );
    } else {
      recommendedSlot = activeSuccess === "no" ? input.currentSlot : inactive;
    }
  } else {
    recommendedSlot = input.currentSlot ?? device.defaultSlot;
  }
  const blockingErrors = [...baseBlockingErrors, ...slotPartitionErrors[recommendedSlot]];

  let bootloaderAllowlistStatus: PreflightReport["bootloaderAllowlistStatus"];

  if (device.bootctrlBackend === "none" || device.allowedBootloaders.length === 0) {
    bootloaderAllowlistStatus = "unverified_device";
    warnings.push(
      device.verificationStatus === "experimental"
        ? `${device.name} (${device.codename}) is an experimental profile without automatic boot-success marking. Reboots will count down slot retries until marked successful manually.`
        : `${device.name} (${device.codename}) does not mark A/B slot success automatically yet. Reboots will count down slot retries until marked successful manually.`
    );
  } else {
    const allowedSet = new Set(device.allowedBootloaders);
    const activeMatched = Boolean(
      input.versionBootloader && allowedSet.has(input.versionBootloader)
    );

    if (activeMatched) {
      bootloaderAllowlistStatus = "matched";
    } else {
      bootloaderAllowlistStatus = "mismatched";
      const slotDesc = input.currentSlot ? `Active slot ${input.currentSlot}'s` : "This phone's";
      warnings.push(
        `${slotDesc} bootloader (${input.versionBootloader || "unknown"}) isn't on the tested list (${device.allowedBootloaders.join(", ")}). If the installed slot boots an untested bootloader, automatic boot-success marking won't run and the phone may fail to boot or roll back after a few reboots. Update to a supported firmware version (or verify the target slot's bootloader) and reconnect to re-check before installing.`
      );
    }
    if (experimentalDistroRootfs && device.verificationStatus === "verified") {
      warnings.push(
        `${DISTRO_LABELS[effectiveDistro]} on ${device.name} (${device.codename}) is experimental and ships with automatic boot-success marking disabled (BOOTCTRL_BACKEND=none). Reboots will count down slot retries until marked successful manually.`
      );
    }
  }

  return {
    deviceCodename: device.codename,
    distro: effectiveDistro,
    bootOnly: effectiveBootOnly,
    usbSessionId: input.usbSessionId ?? 0,
    product,
    isUserspace: input.isUserspace,
    unlocked: input.unlocked,
    slotCount: input.slotCount,
    currentSlot: input.currentSlot,
    recommendedSlot,
    slots: input.slots,
    versionBootloader: input.versionBootloader,
    versionBaseband: input.versionBaseband,
    maxDownloadSize: input.maxDownloadSize,
    partitionSizes: input.partitionSizes,
    serialno: input.serialno,
    predictedFallbackHostname: predictFallbackHostname(device.codename, input.serialno),
    bootloaderAllowlistStatus,
    baseBlockingErrors,
    slotPartitionErrors,
    blockingErrors,
    warnings,
  };
}

/**
 * Evaluate blocking preflight errors for the user's currently selected target slot
 * (using slot-independent checks plus required partitions on `targetSlot`).
 */
export function getPreflightBlockingErrorsForSlot(report: PreflightReport, targetSlot: SlotName): string[] {
  const base = report.baseBlockingErrors ?? report.blockingErrors;
  const slotErrs = report.slotPartitionErrors?.[targetSlot] ?? [];
  return [...base, ...slotErrs];
}

export async function runFastbootPreflight(
  client: WebUsbFastbootClient,
  device: DeviceProfile,
  distro: Distro = DEFAULT_DISTRO,
  bootOnly = false
): Promise<PreflightReport> {
  const usbSessionId = client.sessionId;
  const product = (await client.getVar("product")) ?? "";
  const isUserspace = ((await client.getVar("is-userspace")) ?? "no").toLowerCase() === "yes";
  const unlocked = ((await client.getVar("unlocked")) ?? "no").toLowerCase() === "yes";
  const slotCount = parseFastbootSize(await client.getVar("slot-count"), 0);
  const rawCurrentSlot = ((await client.getVar("current-slot")) ?? "").replace(/^_/, "").toLowerCase();
  const currentSlot: SlotName | null = rawCurrentSlot === "a" || rawCurrentSlot === "b" ? rawCurrentSlot : null;

  const readSlot = async (s: SlotName): Promise<SlotStatus> => ({
    slot: s,
    successful: (await client.getVar(`slot-successful:${s}`)) ?? "unknown",
    unbootable: (await client.getVar(`slot-unbootable:${s}`)) ?? "unknown",
    retryCount: (await client.getVar(`slot-retry-count:${s}`)) ?? "unknown",
  });

  const slots: Record<SlotName, SlotStatus> = {
    a: await readSlot("a"),
    b: await readSlot("b"),
  };

  const versionBootloader = (await client.getVar("version-bootloader")) ?? "";
  const versionBaseband = (await client.getVar("version-baseband")) ?? "";
  const serialno = (await client.getVar("serialno")) ?? "";

  // Conservative 128 MiB fallback if max-download-size is absent; GS101 reports 0x10000000 (256 MiB).
  const maxDownloadSize = parseFastbootSize(
    await client.getVar("max-download-size"),
    128 * 1024 * 1024
  );

  const partitionSizes: Partial<Record<string, number>> = {};
  const partQueries: string[] = [];
  for (const kind of getRequiredBootPartitions(device)) {
    partQueries.push(`${kind}_a`, `${kind}_b`);
  }
  partQueries.push("vbmeta_a", "vbmeta_b", "userdata");
  for (const part of partQueries) {
    const sz = await client.getVar(`partition-size:${part}`);
    if (sz) {
      const parsed = parseFastbootSize(sz, 0);
      if (parsed > 0) partitionSizes[part] = parsed;
    }
  }

  return evaluatePreflight({
    device,
    distro,
    bootOnly,
    usbSessionId,
    product,
    isUserspace,
    unlocked,
    slotCount,
    currentSlot,
    slots,
    versionBootloader,
    versionBaseband,
    maxDownloadSize,
    partitionSizes,
    serialno,
  });
}

/**
 * Validate that every image in a planned flash targets an existing live partition
 * with a positive reported size (fail-closed) and fits inside that partition.
 */
export function validateImageSizesAgainstPartitions(
  report: PreflightReport,
  slot: SlotName,
  sizes: Array<{ partition: string; byteLength: number }>
): string[] {
  const errors: string[] = [];
  for (const item of sizes) {
    const limit = report.partitionSizes[item.partition];
    if (limit === undefined || !Number.isSafeInteger(limit) || limit <= 0) {
      errors.push(
        `Target partition '${item.partition}' was not reported by the bootloader (missing live partition-size:${item.partition} or zero size); refusing to flash on slot ${slot}.`
      );
      continue;
    }
    if (!Number.isSafeInteger(item.byteLength) || item.byteLength <= 0) {
      errors.push(`Image for '${item.partition}' is empty or has invalid byte size (${item.byteLength}).`);
      continue;
    }
    if (item.byteLength > limit) {
      errors.push(
        `Image for '${item.partition}' (${item.byteLength} bytes) exceeds live partition size (${limit} bytes) on slot ${slot}.`
      );
    }
  }
  return errors;
}

/**
 * Verify that every target partition in a planned flash has a positive live partition-size
 * reported by the connected device. Fails closed before downloads or USB writes begin.
 */
export function assertLivePartitionsPresent(
  report: PreflightReport,
  slot: SlotName,
  partitions: readonly string[]
): void {
  const missing: string[] = [];
  for (const part of partitions) {
    const limit = report.partitionSizes[part];
    if (limit === undefined || !Number.isSafeInteger(limit) || limit <= 0) {
      missing.push(part);
    }
  }
  if (missing.length > 0) {
    throw new FastbootGuardrailError(
      `Connected device did not report a live partition-size for: ${missing.join(", ")} (slot ${slot}). Refusing to flash.`
    );
  }
}

export interface BuildValidatedFlashPlanParams {
  device: DeviceProfile;
  preflight: PreflightReport;
  slot: SlotName;
  bootImages: BootImageSetPayloads;
  vbmetaStep?: {
    label: string;
    rawBytes: Uint8Array;
  };
  userdataStep?: {
    label: string;
    logicalByteSize: number;
    totalEncodedBytes: number;
    sparsePieces: NonNullable<FlashStepSpec["sparsePieces"]>;
  };
  rebootAfter: boolean;
}

/**
 * Assemble and strictly validate a slot-bound flash plan BEFORE any USB write occurs:
 *   1. Confirms preflight matches the selected device and has zero blocking errors.
 *   2. Validates all boot images (magic headers, Android boot header version, structural bounds,
 *      profile partition requirements, static limits, live partition presence, and AVB v1.0
 *      SHA-256 hash footers when `device.avbHashFooter` is true).
 *   3. Validates vbmeta header bounds when flashing vbmeta.
 *   4. Fails closed if ANY target partition (`vbmeta`, boot partitions, `userdata`) is missing a
 *      live `partition-size` on the connected device or overflows live/static/max-download limits.
 */
export function buildValidatedSlotBoundFlashPlan(params: BuildValidatedFlashPlanParams): SlotBoundFlashPlan {
  const { device, preflight, slot, bootImages, vbmetaStep, userdataStep, rebootAfter } = params;
  assertValidSlot(slot);

  const baseErrors = preflight.baseBlockingErrors ?? preflight.blockingErrors;
  if (
    preflight.deviceCodename !== device.codename ||
    !matchesDeviceProduct(preflight.product, device) ||
    baseErrors.length > 0
  ) {
    throw new FastbootGuardrailError(
      "Preflight report does not match the selected device or has unresolved blocking errors."
    );
  }

  // Validate every boot image's binary headers, AVB v1.0 hash footer (when required),
  // static partitionLimits, and live partition presence/size before touching USB.
  assertValidBootImageSet(device, bootImages, {
    slot,
    livePartitionSizes: preflight.partitionSizes,
  });

  const steps: FlashStepSpec[] = [];
  const sizeChecks: Array<{ partition: string; byteLength: number }> = [];

  if (vbmetaStep) {
    const vbPart = `vbmeta_${slot}`;
    const vbLimit = preflight.partitionSizes[vbPart];
    if (vbLimit === undefined || !Number.isSafeInteger(vbLimit) || vbLimit <= 0) {
      throw new FastbootGuardrailError(
        `Target partition '${vbPart}' was not reported by the connected device (missing live partition-size:${vbPart}). Refusing to flash on slot ${slot}.`
      );
    }
    inspectVbmetaImage(vbmetaStep.rawBytes, vbLimit);
    steps.push({
      partition: vbPart,
      label: vbmetaStep.label,
      totalBytes: vbmetaStep.rawBytes.byteLength,
      rawBytes: vbmetaStep.rawBytes,
    });
    sizeChecks.push({ partition: vbPart, byteLength: vbmetaStep.rawBytes.byteLength });
  }

  const bootPayloadByKind: Record<BootPartitionKind, Uint8Array | undefined> = {
    boot: bootImages.bootImg,
    init_boot: bootImages.initBootImg,
    vendor_boot: bootImages.vendorBootImg,
    vendor_kernel_boot: bootImages.vendorKernelBootImg,
    dtbo: bootImages.dtboImg,
  };

  for (const kind of getRequiredBootPartitions(device)) {
    const rawBytes = bootPayloadByKind[kind];
    if (!rawBytes) {
      throw new FastbootGuardrailError(`Missing required ${kind}.img for device '${device.codename}'.`);
    }
    const partition = `${kind}_${slot}`;
    steps.push({
      partition,
      label: partition,
      totalBytes: rawBytes.byteLength,
      rawBytes,
    });
    sizeChecks.push({ partition, byteLength: rawBytes.byteLength });
  }

  if (userdataStep) {
    steps.push({
      partition: "userdata",
      label: userdataStep.label,
      totalBytes: userdataStep.totalEncodedBytes,
      sparsePieces: userdataStep.sparsePieces,
    });
    sizeChecks.push({ partition: "userdata", byteLength: userdataStep.logicalByteSize });
  }

  const staticLimits: Record<string, number> = {
    [`boot_${slot}`]: device.partitionLimits.boot,
    [`init_boot_${slot}`]: device.partitionLimits.init_boot,
    [`vendor_boot_${slot}`]: device.partitionLimits.vendor_boot,
    [`vendor_kernel_boot_${slot}`]: device.partitionLimits.vendor_kernel_boot,
    [`dtbo_${slot}`]: device.partitionLimits.dtbo,
  };

  for (const st of steps) {
    if (st.rawBytes) {
      if (st.rawBytes.byteLength === 0) {
        throw new FastbootGuardrailError(`Refusing to flash empty (0-byte) image for '${st.partition}'.`);
      }
      const staticCap = staticLimits[st.partition];
      if (staticCap !== undefined && st.rawBytes.byteLength > staticCap) {
        throw new FastbootGuardrailError(
          `Image for '${st.partition}' (${st.rawBytes.byteLength} B) exceeds device.env partition limit (${staticCap} B).`
        );
      }
      if (st.rawBytes.byteLength > preflight.maxDownloadSize) {
        throw new FastbootGuardrailError(
          `Raw image for '${st.partition}' (${st.rawBytes.byteLength} B) exceeds live max-download-size (${preflight.maxDownloadSize} B).`
        );
      }
    }
  }

  const sizeErrors = validateImageSizesAgainstPartitions(preflight, slot, sizeChecks);
  if (sizeErrors.length > 0) {
    throw new FastbootGuardrailError(sizeErrors.join(" "));
  }

  return {
    slot,
    steps,
    rebootAfter,
    maxDownloadSize: preflight.maxDownloadSize,
  };
}
