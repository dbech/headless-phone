/**
 * Fastboot preflight inspection and anti-rollback bootloader verification.
 *
 * Addresses key safety invariants on Google Tensor (GS101) A/B devices:
 *   - Verifies product == selected device, unlocked == yes, slot-count == 2, is-userspace != yes.
 *   - Reads live max-download-size and live partition sizes before flashing.
 *   - Checks active slot version-bootloader against BOOTCTRL_ALLOW_BOOTLOADERS AND highlights
 *     that fastboot getvar version-bootloader only inspects the active slot (requiring explicit
 *     user attestation for both slots rather than mutating A/B metadata via set_active).
 *   - Computes predicted unseeded mDNS hostname locally from serialno (never leaves the browser).
 */

import type { DeviceProfile } from "../types/devices";
import { otherSlot, type SlotName } from "./guardrails";
import type { WebUsbFastbootClient } from "./client";

export interface SlotStatus {
  slot: SlotName;
  successful: string;
  unbootable: string;
  retryCount: string;
}

export interface PreflightReport {
  /** Target device profile codename this report was evaluated against. */
  deviceCodename: string;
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
  blockingErrors: string[];
  warnings: string[];
}

export function parseFastbootSize(raw: string | null, fallback: number): number {
  if (!raw) return fallback;
  const cleaned = raw.trim();
  const parsed = cleaned.startsWith("0x") || cleaned.startsWith("0X")
    ? Number.parseInt(cleaned.slice(2), 16)
    : Number.parseInt(cleaned, 10);
  if (!Number.isSafeInteger(parsed) || parsed <= 0) return fallback;
  return parsed;
}

/**
 * Predict headless-firstboot.sh's unseeded fallback hostname (`<codename>-<last6-alnum-lower>`).
 * Mirrors rootfs/overlay/usr/local/sbin/headless-firstboot.sh line 42 exactly.
 */
export function predictFallbackHostname(codename: string, serialno: string): string {
  const alnum = serialno.replace(/[^A-Za-z0-9]/g, "").toLowerCase();
  const suffix = alnum.length >= 6 ? alnum.slice(-6) : alnum || "node";
  return `${codename.toLowerCase()}-${suffix}`;
}

export interface PreflightEvalInput {
  device: DeviceProfile;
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

export function evaluatePreflight(input: PreflightEvalInput): PreflightReport {
  const { device } = input;
  const blockingErrors: string[] = [];
  const warnings: string[] = [];

  if (!input.product) {
    blockingErrors.push("Could not read fastboot variable 'product' from connected device.");
  } else if (input.product.toLowerCase() !== device.codename.toLowerCase()) {
    blockingErrors.push(
      `Product mismatch: connected device reports '${input.product}', but you selected '${device.codename}' (${device.name}).`
    );
  }

  if (input.isUserspace) {
    blockingErrors.push(
      "Device is in userspace fastbootd (is-userspace=yes). Reboot into the bootloader first before flashing."
    );
  }

  if (!input.unlocked) {
    blockingErrors.push(
      "Bootloader is locked (unlocked != yes). Enable OEM unlocking in Android Developer Options and run `fastboot flashing unlock` first."
    );
  }

  if (input.slotCount !== 2 || !input.currentSlot) {
    blockingErrors.push(
      `Expected an A/B device with slot-count=2 and valid current-slot (got slot-count=${input.slotCount}, current-slot=${input.currentSlot ?? "<unknown>"}).`
    );
  }

  let bootloaderAllowlistStatus: PreflightReport["bootloaderAllowlistStatus"];

  if (device.bootctrlBackend === "none" || device.allowedBootloaders.length === 0) {
    bootloaderAllowlistStatus = "unverified_device";
    warnings.push(
      `${device.name} (${device.codename}) is an experimental profile with BOOTCTRL_BACKEND="none". Automatic slot-success marking is disabled, so slot-retry-count will decrement across reboots until slot-success is marked manually.`
    );
  } else {
    const allowedLower = new Set(device.allowedBootloaders.map((v) => v.toLowerCase()));
    const activeMatched = Boolean(
      input.versionBootloader && allowedLower.has(input.versionBootloader.toLowerCase())
    );

    if (activeMatched) {
      bootloaderAllowlistStatus = "matched";
      warnings.push(
        `Active slot bootloader (${input.versionBootloader}) matches BOOTCTRL_ALLOW_BOOTLOADERS, but fastboot only reports the currently booted slot. Because marking a slot successful on Tensor GS101 advances device-wide one-way anti-rollback counters, confirm both A/B slots already run ${device.allowedBootloaders.join(", ")} (for example via tools/update-firmware.py).`
      );
    } else {
      bootloaderAllowlistStatus = "mismatched";
      warnings.push(
        `Running bootloader '${input.versionBootloader || "<unknown>"}' is NOT in BOOTCTRL_ALLOW_BOOTLOADERS [${device.allowedBootloaders.join(", ")}]. On boot, headless-mark-boot-ok.py will refuse to mark the slot successful (so retries will count down after reboots) until both A/B slots are updated via tools/update-firmware.py.`
      );
    }
  }

  const recommendedSlot: SlotName = input.currentSlot ? otherSlot(input.currentSlot) : "b";

  return {
    deviceCodename: device.codename,
    usbSessionId: input.usbSessionId ?? 0,
    product: input.product,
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
    blockingErrors,
    warnings,
  };
}

export async function runFastbootPreflight(
  client: WebUsbFastbootClient,
  device: DeviceProfile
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
  const partQueries = [
    "boot_a",
    "boot_b",
    "vendor_boot_a",
    "vendor_boot_b",
    "dtbo_a",
    "dtbo_b",
    "vbmeta_a",
    "vbmeta_b",
    "userdata",
  ];
  if (device.hasInitBoot) {
    partQueries.push("init_boot_a", "init_boot_b");
  }
  for (const part of partQueries) {
    const sz = await client.getVar(`partition-size:${part}`);
    if (sz) {
      const parsed = parseFastbootSize(sz, 0);
      if (parsed > 0) partitionSizes[part] = parsed;
    }
  }

  return evaluatePreflight({
    device,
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
 * Validate that every image in a planned flash fits inside the live target partition sizes.
 */
export function validateImageSizesAgainstPartitions(
  report: PreflightReport,
  slot: SlotName,
  sizes: Array<{ partition: string; byteLength: number }>
): string[] {
  const errors: string[] = [];
  for (const item of sizes) {
    const limit = report.partitionSizes[item.partition];
    if (limit !== undefined && item.byteLength > limit) {
      errors.push(
        `Image for '${item.partition}' (${item.byteLength} bytes) exceeds live partition size (${limit} bytes) on slot ${slot}.`
      );
    }
  }
  return errors;
}
