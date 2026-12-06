import type { DeviceCatalog } from "../src/types/devices";

export function parseEnvFile(
  text: string,
  baseScope?: Record<string, string>,
  sourceLabel?: string
): Record<string, string>;

export interface HardwareVerificationOptions {
  codename: string;
  kernelBackend: string;
  expectedKernelCommit: string;
  bootHeaderVersion: number;
  bootctrlBackend: string;
  allowedBootloaders: string[];
  isAb: boolean;
}

export function validateHardwareVerificationRecord(
  record: unknown,
  options: HardwareVerificationOptions
): string[];

export function buildDeviceCatalog(repoRoot?: string): DeviceCatalog;
