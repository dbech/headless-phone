export function parseEnvFile(
  text: string,
  baseScope?: Record<string, string>,
  options?: { strict?: boolean; sourceLabel?: string; distroRegistry?: unknown } | string
): Record<string, string>;
export function parseFastbootProducts(raw: unknown, codename: string): string[];
export interface HardwareVerificationContext {
  codename: string;
  fastbootProducts: string[];
  kernelBackend: string;
  expectedKernelCommit: string;
  bootHeaderVersion: number;
  hasInitBoot: boolean;
  hasVendorBoot: boolean;
  hasVendorKernelBoot: boolean;
  hasDtbo: boolean;
  avbHashFooter: boolean;
  bootctrlBackend: string;
  bootctrlAllowSlotSwitch: boolean;
  allowedBootloaders: string[];
  allowedAblSha256?: string[];
  allowedXblSha256?: string[];
  isAb: boolean;
}
export function validateHardwareVerificationRecord(
  record: unknown,
  context: HardwareVerificationContext
): string[];
export function validateDistroVerificationRecord(
  record: unknown,
  context: HardwareVerificationContext,
  distro?: string
): void;
export function validateArchVerificationRecord(
  record: unknown,
  context: HardwareVerificationContext
): void;
export function loadDistroRegistry(repoRoot?: string): {
  defaultDistro: string;
  order: string[];
  nonDefaultDistros: string[];
  knownDistros: Set<string>;
  distros: Record<string, import("../src/types/devices").DistroMetadata & { verificationEnvVar: string }>;
};
export function buildDeviceProfile(
  dirName: string,
  parsed: Record<string, string>,
  options?: { devDir?: string | null; enforceGate?: boolean; repoRoot?: string; distroRegistry?: unknown }
): import("../src/types/devices").DeviceProfile;
export function buildDeviceCatalog(repoRoot?: string): import("../src/types/devices").DeviceCatalog;
export const DEVICE_METADATA: Record<string, Record<string, unknown>>;
