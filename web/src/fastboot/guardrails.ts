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

export interface LooseBootImageSet {
  bootImg: Uint8Array;
  vendorBootImg: Uint8Array;
  dtboImg: Uint8Array;
  initBootImg?: Uint8Array;
}

function readAscii(bytes: Uint8Array, offset: number, len: number): string {
  return new TextDecoder("ascii").decode(bytes.subarray(offset, offset + len));
}

/**
 * Validate binary headers of loose local boot images against the selected device profile's
 * boot header version and split-init_boot layout before flashing.
 */
export function validateLooseBootImages(
  device: { codename: string; bootHeaderVersion: number; hasInitBoot: boolean },
  images: LooseBootImageSet
): void {
  const { bootImg, vendorBootImg, dtboImg, initBootImg } = images;

  if (bootImg.byteLength < 64 || readAscii(bootImg, 0, 8) !== "ANDROID!") {
    throw new FastbootGuardrailError("Local boot.img is not a valid ANDROID! boot image.");
  }
  const bootView = new DataView(bootImg.buffer, bootImg.byteOffset, bootImg.byteLength);
  const bootKernelSize = bootView.getUint32(8, true);
  const bootRamdiskSize = bootView.getUint32(12, true);
  const bootHeaderVer = bootView.getUint32(40, true);
  if (bootHeaderVer !== device.bootHeaderVersion) {
    throw new FastbootGuardrailError(
      `Local boot.img has Android boot header v${bootHeaderVer}, but '${device.codename}' requires v${device.bootHeaderVersion}.`
    );
  }
  if (bootKernelSize === 0) {
    throw new FastbootGuardrailError("Local boot.img has kernel_size=0 (did you select init_boot.img by mistake?).");
  }
  if (device.hasInitBoot && bootRamdiskSize > 0) {
    throw new FastbootGuardrailError(
      `Local boot.img carries a ramdisk (${bootRamdiskSize} B), but '${device.codename}' uses split init_boot (kernel-only boot.img).`
    );
  }
  if (!device.hasInitBoot && bootRamdiskSize === 0) {
    throw new FastbootGuardrailError(
      `Local boot.img has ramdisk_size=0, but '${device.codename}' does not use init_boot and requires the ramdisk in boot.img.`
    );
  }

  if (device.hasInitBoot) {
    if (!initBootImg || initBootImg.byteLength < 64 || readAscii(initBootImg, 0, 8) !== "ANDROID!") {
      throw new FastbootGuardrailError(
        `Local init_boot.img is missing or not a valid ANDROID! image (required by '${device.codename}').`
      );
    }
    const ibView = new DataView(initBootImg.buffer, initBootImg.byteOffset, initBootImg.byteLength);
    const ibKernelSize = ibView.getUint32(8, true);
    const ibRamdiskSize = ibView.getUint32(12, true);
    const ibHeaderVer = ibView.getUint32(40, true);
    if (ibHeaderVer !== 4 || ibKernelSize !== 0 || ibRamdiskSize === 0) {
      throw new FastbootGuardrailError(
        `Local init_boot.img has invalid Header v4 layout (ver=${ibHeaderVer}, kernel_size=${ibKernelSize}, ramdisk_size=${ibRamdiskSize}).`
      );
    }
  }

  if (vendorBootImg.byteLength < 64 || readAscii(vendorBootImg, 0, 8) !== "VNDRBOOT") {
    throw new FastbootGuardrailError("Local vendor_boot.img is not a valid VNDRBOOT image.");
  }
  const vbView = new DataView(vendorBootImg.buffer, vendorBootImg.byteOffset, vendorBootImg.byteLength);
  const vbHeaderVer = vbView.getUint32(8, true);
  if (vbHeaderVer !== device.bootHeaderVersion) {
    throw new FastbootGuardrailError(
      `Local vendor_boot.img has VNDRBOOT v${vbHeaderVer}, but '${device.codename}' requires v${device.bootHeaderVersion}.`
    );
  }

  if (dtboImg.byteLength < 32) {
    throw new FastbootGuardrailError("Local dtbo.img is too short to be a valid DTBO image.");
  }
  const dtboView = new DataView(dtboImg.buffer, dtboImg.byteOffset, dtboImg.byteLength);
  if (dtboView.getUint32(0, false) !== 0xd7b7ab1e) {
    throw new FastbootGuardrailError("Local dtbo.img is not a valid AOSP DTBO image (bad magic).");
  }
}
