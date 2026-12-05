import rawCatalog from "../generated/devices.json";

export interface CameraPresetOption {
  id: string;
  label: string;
  dual: boolean;
}

export interface DevicePartitionLimits {
  boot: number;
  vendor_boot: number;
  dtbo: number;
  init_boot: number;
}

export interface DeviceProfile {
  codename: string;
  name: string;
  arch: string;
  soc: string;
  kernelBackend: string;
  kleafTarget: string;
  bootHeaderVersion: number;
  hasInitBoot: boolean;
  rootfsPartition: string;
  rootfsLabel: string;
  partitionLimits: DevicePartitionLimits;
  bootctrlBackend: string;
  allowedBootloaders: string[];
  verificationStatus: "verified" | "experimental";
  statusLabel: string;
  statusSummary: string;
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
  return DEVICE_CATALOG.devices.find((d) => d.codename === codename.toLowerCase());
}
