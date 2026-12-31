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

export type Distro = keyof typeof rawCatalog.distros & string;
export type VerificationStatus = "verified" | "experimental";
export type NetworkBackend = "netplan" | "networkmanager";
export type WorkloadId = "frigate" | "kismet" | "kde-desktop";
export type SerialWifiHintKind = "netplan" | "nmcli";

export interface DistroMetadata {
  id: Distro;
  label: string;
  shortLabel: string;
  rootfsSubdir: string;
  imageSuffix: string;
  networkBackend: NetworkBackend;
  sshService: string;
  userGroups: string[];
  optionalGroups: string[];
  packageManager: string;
  supportedWorkloads: WorkloadId[];
  hasLegacyFactoryUser: boolean;
  apBandShowsChannel: boolean;
  serialWifiHintKind: SerialWifiHintKind;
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
  verificationStatus: VerificationStatus;
  supportedDistros: Distro[];
  distroVerificationStatus: Record<Distro, VerificationStatus>;
  panelVariants: Record<string, string>;
  supportsKdeDesktop: boolean;
  statusLabel: string;
  statusSummary: string;
  defaultSlot: "a" | "b";
  preferDefaultSlot: boolean;
  preferInactiveSlot?: boolean;
  supportsChargeLimit: boolean;
  supportsFrigate: boolean;
  supportsKismet: boolean;
  usbVendorId: string;
  usbProductId: string;
  fastbootInterfaceLabel: string;
  fastbootEntrySteps: string[];
  fastbootReturnHint: string;
  unlockHint?: string;
  windowsDriverLabel?: string;
  manualRebootHint?: string;
  stockOsLabel?: string;
  cameras: CameraPresetOption[];
}

export interface DeviceCatalog {
  repository: string;
  repoUrl: string;
  debianSuite: string;
  defaultDistro: Distro;
  distros: Record<Distro, DistroMetadata>;
  ravenFactoryBuildId: string;
  ravenGrapheneOsRelease: string;
  ravenBootloaderVersion: string;
  devices: DeviceProfile[];
}

export const DEVICE_CATALOG: DeviceCatalog = rawCatalog as DeviceCatalog;
export const DOCS_URL = "https://docs.headless-phone.funnyhat.club/";

export const DEFAULT_DISTRO: Distro = DEVICE_CATALOG.defaultDistro;
export const DISTRO_REGISTRY: Readonly<Record<Distro, DistroMetadata>> = DEVICE_CATALOG.distros;
export const KNOWN_DISTROS: readonly Distro[] = Object.keys(DISTRO_REGISTRY) as Distro[];
export const DISTRO_LABELS: Readonly<Record<Distro, string>> = Object.fromEntries(
  KNOWN_DISTROS.map((d) => [d, DISTRO_REGISTRY[d].label])
) as Record<Distro, string>;

export function isKnownDistro(value: string): value is Distro {
  return Object.prototype.hasOwnProperty.call(DISTRO_REGISTRY, value);
}

export function getDistroMetadata(distro: Distro): DistroMetadata {
  return DISTRO_REGISTRY[distro] ?? DISTRO_REGISTRY[DEFAULT_DISTRO];
}

export function distroSupportsWorkload(distro: Distro, workload: WorkloadId): boolean {
  return getDistroMetadata(distro).supportedWorkloads.includes(workload);
}

export function distroImageBasename(deviceCodename: string, distro: Distro): string {
  return `${deviceCodename}${getDistroMetadata(distro).imageSuffix}`;
}

export function getEffectiveVerificationStatus(device: DeviceProfile, distro: Distro): VerificationStatus {
  return device.verificationStatus === "verified" &&
    device.supportedDistros.includes(distro) &&
    device.distroVerificationStatus[distro] === "verified"
    ? "verified"
    : "experimental";
}

/**
 * True when flashing a full rootfs image of an experimental non-default OS build
 * (where `rootfs/build.sh` forces `BOOTCTRL_BACKEND=none` until verified on hardware).
 * Boot-only installs keep the existing rootfs in place and do not write a new rootfs.
 */
export function isExperimentalDistroInstall(
  device: DeviceProfile,
  distro: Distro,
  bootOnly: boolean
): boolean {
  return !bootOnly && distro !== DEFAULT_DISTRO && getEffectiveVerificationStatus(device, distro) === "experimental";
}

/** @deprecated Use `isExperimentalDistroInstall` for distro-agnostic checks. */
export const isExperimentalArchInstall = isExperimentalDistroInstall;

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

/** Whether the SoC is a Pixel Tensor platform with Edge TPU + ISP camera bridge support. */
export function isTensorFrigateSoc(soc: string): boolean {
  const s = soc.toLowerCase();
  return s === "gs101" || s === "lga";
}

/**
 * Whether the device profile supports the Frigate NVR preset (Pixel Tensor Edge TPU + ISP
 * or verified external-RTSP container targets such as Pixel 4 / sm8150 with Qualcomm Venus 5.4).
 */
export function supportsFrigatePreset(
  device: Pick<DeviceProfile, "soc"> & { supportsFrigate?: boolean }
): boolean {
  if (device.supportsFrigate === true) return true;
  if (device.supportsFrigate === false) return false;
  return isTensorFrigateSoc(device.soc);
}

/** Whether the device has curated internal camera presets supported by the Pixel Frigate ISP pipeline. */
export function supportsFrigateInternalCamera(
  device: Pick<DeviceProfile, "soc" | "cameras"> & { supportsFrigate?: boolean }
): boolean {
  return isTensorFrigateSoc(device.soc) && supportsFrigatePreset(device) && device.cameras.length > 0;
}
