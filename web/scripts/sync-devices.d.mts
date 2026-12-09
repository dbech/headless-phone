export function parseEnvFile(text: string, baseScope?: Record<string, string>): Record<string, string>;
export function parseFastbootProducts(raw: unknown, codename: string): string[];
export function buildDeviceProfile(dirName: string, parsed: Record<string, string>): unknown;
export function buildDeviceCatalog(): unknown;
export const DEVICE_METADATA: Record<string, unknown>;
