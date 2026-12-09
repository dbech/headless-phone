import { FASTBOOT_PRODUCT_TOKEN_RE, normalizeFastbootProducts } from "../fastboot/guardrails";
import rawCatalog from "../generated/devices.json";

export interface CameraPresetOption {
  id: string;
  label: string;
  dual: boolean;
}

export interface DevicePartitionLimits {
  boot: number;
  vendor_boot: number;
  vendor_kernel_boot: number;
  dtbo: number;
  init_boot: number;
}

export interface DeviceProfile {
  codename: string;
  name: string;
  arch: string;
  soc: string;
  fastbootProducts: string[];
  kernelBackend: string;
  kleafTarget: string;
  bootHeaderVersion: number;
  hasInitBoot: boolean;
  hasVendorBoot: boolean;
  hasVendorKernelBoot: boolean;
  hasDtbo: boolean;
  avbHashFooter: boolean;
  requiredDtbSymbols?: string[];
  rootfsPartition: string;
  rootfsLabel: string;
  partitionLimits: DevicePartitionLimits;
  bootctrlBackend: string;
  allowedBootloaders: string[];
  verificationStatus: "verified" | "experimental";
  statusLabel: string;
  statusSummary: string;
  defaultSlot: "a" | "b";
  preferDefaultSlot: boolean;
  supportsChargeLimit: boolean;
  supportsFrigate: boolean;
  supportsKismet: boolean;
  usbVendorId: string;
  usbProductId: string;
  fastbootInterfaceLabel: string;
  fastbootEntrySteps: string[];
  fastbootReturnHint: string;
  cameras: CameraPresetOption[];
}

export interface DeviceCatalog {
  repository: string;
  repoUrl: string;
  debianSuite: string;
  ravenFactoryBuildId: string;
  ravenGrapheneOsRelease: string;
  ravenBootloaderVersion: string;
  devices: DeviceProfile[];
}

export const DEVICE_CATALOG: DeviceCatalog = rawCatalog as DeviceCatalog;
export const DOCS_URL = "https://docs.headless-phone.funnyhat.club/";

export function getDeviceProfile(codename: string): DeviceProfile | undefined {
  const normalized = codename.trim().toLowerCase();
  if (!normalized) return undefined;
  return DEVICE_CATALOG.devices.find((d) => d.codename.toLowerCase() === normalized);
}

/**
 * Return deduplicated fastboot `product` identifiers accepted for a device profile,
 * always including `device.codename` first with exact case preserved (mirroring `tools/flash.py`).
 */
export function getAcceptedFastbootProducts(
  device: Pick<DeviceProfile, "codename"> & { fastbootProducts?: readonly string[] }
): string[] {
  return normalizeFastbootProducts(
    device.fastbootProducts && device.fastbootProducts.length > 0 ? device.fastbootProducts : undefined,
    device.codename
  );
}

/**
 * Exact-case match (after trimming whitespace) between a device's `getvar:product` value
 * and a DeviceProfile's accepted `fastbootProducts` allowlist (with `codename` fallback),
 * matching `tools/flash.py`'s allowlist semantics.
 */
export function matchesDeviceProduct(
  product: string | null | undefined,
  device: Pick<DeviceProfile, "codename"> & { fastbootProducts?: readonly string[] }
): boolean {
  if (typeof product !== "string") return false;
  const trimmed = product.trim();
  if (!trimmed || !FASTBOOT_PRODUCT_TOKEN_RE.test(trimmed)) return false;
  return getAcceptedFastbootProducts(device).includes(trimmed);
}

export function findDeviceByFastbootProduct(product: string): DeviceProfile | undefined {
  return DEVICE_CATALOG.devices.find((d) => matchesDeviceProduct(product, d));
}

/** Whether the device's SoC supports the Pixel Tensor Edge TPU + HW H.264 Frigate NVR preset. */
export function supportsFrigatePreset(
  device: Pick<DeviceProfile, "soc"> & { supportsFrigate?: boolean }
): boolean {
  const soc = device.soc.toLowerCase();
  return (soc === "gs101" || soc === "lga") && device.supportsFrigate !== false;
}

/** Whether the device has curated internal camera presets supported by the Pixel Frigate ISP pipeline. */
export function supportsFrigateInternalCamera(
  device: Pick<DeviceProfile, "soc" | "cameras"> & { supportsFrigate?: boolean }
): boolean {
  return supportsFrigatePreset(device) && device.cameras.length > 0;
}
