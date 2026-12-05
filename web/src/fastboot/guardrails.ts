/**
 * Defense-in-depth Fastboot command & partition guardrails for headless-phone WebUSB flasher.
 *
 * Mirrors tools/update-firmware.py's fail-closed design: only permits the exact partitions
 * and commands needed to flash headless-phone boot sets + userdata, and hard-refuses
 * destructive or firmware-critical partitions (super, metadata, misc, devinfo, bootloader, radio).
 */

export type SlotName = "a" | "b";

export const ALLOWED_SLOTS: ReadonlySet<SlotName> = new Set(["a", "b"]);

export const ALLOWED_FLASH_PARTITIONS: ReadonlySet<string> = new Set([
  "vbmeta_a",
  "vbmeta_b",
  "boot_a",
  "boot_b",
  "init_boot_a",
  "init_boot_b",
  "vendor_boot_a",
  "vendor_boot_b",
  "dtbo_a",
  "dtbo_b",
  "userdata",
]);

export const FORBIDDEN_PARTITIONS: ReadonlySet<string> = new Set([
  "super",
  "metadata",
  "misc",
  "devinfo",
  "bootloader",
  "bootloader_a",
  "bootloader_b",
  "radio",
  "radio_a",
  "radio_b",
  "modem",
  "modem_a",
  "modem_b",
  "persist",
  "efs",
  "efs_backup",
  "pvmfw",
  "pvmfw_a",
  "pvmfw_b",
  "abl",
  "abl_a",
  "abl_b",
  "bl1",
  "bl2",
  "bl31",
  "gsa",
  "tzsw",
  "vbmeta",
  "vbmeta_system",
  "vbmeta_system_a",
  "vbmeta_system_b",
  "vbmeta_vendor",
  "vbmeta_vendor_a",
  "vbmeta_vendor_b",
]);

const GETVAR_NAME_RE = /^[a-z0-9:_-]{1,64}$/i;
const DOWNLOAD_CMD_RE = /^download:[0-9a-fA-F]{8}$/;

export class FastbootGuardrailError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "FastbootGuardrailError";
  }
}

export function assertValidSlot(slot: string): asserts slot is SlotName {
  if (slot !== "a" && slot !== "b") {
    throw new FastbootGuardrailError(`Refusing invalid A/B slot: ${JSON.stringify(slot)}`);
  }
}

export function otherSlot(slot: SlotName): SlotName {
  return slot === "a" ? "b" : "a";
}

export function assertAllowedFlashPartition(partition: string): void {
  const lowered = partition.toLowerCase();
  if (FORBIDDEN_PARTITIONS.has(lowered) || !ALLOWED_FLASH_PARTITIONS.has(partition)) {
    throw new FastbootGuardrailError(
      `Refusing to flash forbidden or non-allowlisted partition '${partition}'`
    );
  }
}

/**
 * Validate every outbound Fastboot ASCII command string before writing to WebUSB.
 */
export function assertSafeFastbootCommand(command: string): void {
  if (!command || command.length > 128) {
    throw new FastbootGuardrailError(`Refusing empty or oversized fastboot command: ${JSON.stringify(command)}`);
  }
  if (/[\r\n\0]/.test(command)) {
    throw new FastbootGuardrailError("Refusing fastboot command containing control characters");
  }

  if (command === "reboot" || command === "reboot-bootloader") {
    return;
  }

  if (command.startsWith("getvar:")) {
    const varName = command.slice("getvar:".length);
    if (!GETVAR_NAME_RE.test(varName)) {
      throw new FastbootGuardrailError(`Refusing malformed getvar command: ${JSON.stringify(command)}`);
    }
    return;
  }

  if (DOWNLOAD_CMD_RE.test(command)) {
    const size = Number.parseInt(command.slice("download:".length), 16);
    if (!Number.isSafeInteger(size) || size <= 0) {
      throw new FastbootGuardrailError(`Refusing zero or invalid download size: ${JSON.stringify(command)}`);
    }
    return;
  }

  if (command.startsWith("flash:")) {
    const part = command.slice("flash:".length);
    assertAllowedFlashPartition(part);
    return;
  }

  if (command.startsWith("set_active:")) {
    const slot = command.slice("set_active:".length);
    assertValidSlot(slot);
    return;
  }

  throw new FastbootGuardrailError(`Refusing forbidden or unexpected fastboot command: ${JSON.stringify(command)}`);
}

/**
 * Verify that device metadata inside a boot bundle (`boot-manifest.json` and/or `build-info.txt`)
 * matches the selected device codename whenever present.
 */
export function assertBootBundleDeviceMatch(
  expectedDevice: string,
  bootManifestText?: string,
  buildInfoText?: string
): void {
  const expected = expectedDevice.trim().toLowerCase();
  if (!expected) return;

  let manifestDevice: string | null = null;
  if (bootManifestText !== undefined) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(bootManifestText);
    } catch {
      throw new FastbootGuardrailError("Boot bundle contains invalid boot-manifest.json");
    }
    if (
      parsed &&
      typeof parsed === "object" &&
      "device" in parsed &&
      typeof (parsed as { device: unknown }).device === "string"
    ) {
      const val = (parsed as { device: string }).device.trim().toLowerCase();
      if (val) manifestDevice = val;
    }
    if (manifestDevice && manifestDevice !== expected) {
      throw new FastbootGuardrailError(
        `Boot bundle device mismatch: boot-manifest.json targets '${manifestDevice}', expected '${expected}'.`
      );
    }
  }

  let buildInfoDevice: string | null = null;
  if (buildInfoText !== undefined) {
    const m = buildInfoText.match(/^\s*DEVICE\s*=\s*(.+?)\s*$/m);
    if (m?.[1]) {
      const val = m[1].replace(/^['"]|['"]$/g, "").trim().toLowerCase();
      if (val) buildInfoDevice = val;
    }
    if (buildInfoDevice && buildInfoDevice !== expected) {
      throw new FastbootGuardrailError(
        `Boot bundle device mismatch: build-info.txt targets '${buildInfoDevice}', expected '${expected}'.`
      );
    }
  }

  if (manifestDevice && buildInfoDevice && manifestDevice !== buildInfoDevice) {
    throw new FastbootGuardrailError(
      `Boot bundle metadata conflict: boot-manifest.json says '${manifestDevice}', build-info.txt says '${buildInfoDevice}'.`
    );
  }
}
