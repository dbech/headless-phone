export function parseEnvFile(
  text: string,
  baseScope?: Record<string, string>,
  options?: { strict?: boolean; sourceLabel?: string } | string
): Record<string, string>;
export function parseFastbootProducts(raw: unknown, codename: string): string[];
export function validateHardwareVerificationRecord(
  record: unknown,
  context: {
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
): string[];
export function buildDeviceProfile(
  dirName: string,
  parsed: Record<string, string>,
  options?: { devDir?: string | null; enforceGate?: boolean; repoRoot?: string }
): unknown;
export function buildDeviceCatalog(repoRoot?: string): unknown;
export const DEVICE_METADATA: Record<string, Record<string, unknown>>;
