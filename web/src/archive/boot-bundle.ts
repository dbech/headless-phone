/**
 * Boot bundle tar extraction, device-match checking, partition requirement enforcement,
 * and inner SHA256SUMS.txt verification across 1-to-5 partition Android boot layouts
 * (boot, optional init_boot, optional vendor_boot, optional vendor_kernel_boot, optional dtbo).
 */

import { assertSha256Match, parseSha256Sums, sha256Hex } from "../crypto/sha256";
import { assertBootBundleDeviceMatch, BOOT_PARTITION_SPECS, type BootImageSetPayloads } from "../fastboot/guardrails";
import type { DevicePartitionLimits } from "../types/devices";
import type { BootBundleResult } from "../workers/protocol";
import { StreamingTarExtractor } from "./tar";

export interface BootBundleRequirements {
  expectedDevice?: string;
  connectedProduct?: string;
  requireInitBoot: boolean;
  requireVendorBoot: boolean;
  requireVendorKernelBoot: boolean;
  requireDtbo: boolean;
  outerSha256?: string;
  /** True when the outer archive SHA-256 was verified against a trusted expected digest. */
  outerVerified?: boolean;
}

const META_FILE_CAP = 256 * 1024;

export function buildBootBundleWantedFiles(limits: DevicePartitionLimits): Map<string, number> {
  return new Map<string, number>([
    ...BOOT_PARTITION_SPECS.map((spec): [string, number] => [spec.filename, limits[spec.kind]]),
    ["SHA256SUMS.txt", META_FILE_CAP],
    ["build-info.txt", META_FILE_CAP],
    ["boot-manifest.json", META_FILE_CAP],
  ]);
}

export function finalizeBootBundle(
  extracted: Map<string, Uint8Array>,
  options: BootBundleRequirements
): { result: BootBundleResult; transferables: Transferable[] } {
  const decoder = new TextDecoder("utf-8");
  const buildInfoRaw = extracted.get("build-info.txt");
  const buildInfoText = buildInfoRaw ? decoder.decode(buildInfoRaw) : undefined;
  const bootManifestRaw = extracted.get("boot-manifest.json");
  const bootManifestText = bootManifestRaw ? decoder.decode(bootManifestRaw) : undefined;
  let kernelRelease: string | undefined;
  if (bootManifestText) {
    try {
      const parsed = JSON.parse(bootManifestText) as { kernel_release?: unknown };
      if (typeof parsed.kernel_release === "string" && parsed.kernel_release.trim()) {
        kernelRelease = parsed.kernel_release.trim();
      }
    } catch {
      // Handled by assertBootBundleDeviceMatch below
    }
  }

  if (options.expectedDevice) {
    assertBootBundleDeviceMatch(
      options.expectedDevice,
      bootManifestText,
      buildInfoText,
      options.connectedProduct
    );
  }

  const requiredFlags = {
    hasInitBoot: options.requireInitBoot,
    hasVendorBoot: options.requireVendorBoot,
    hasVendorKernelBoot: options.requireVendorKernelBoot,
    hasDtbo: options.requireDtbo,
  };
  const missing: string[] = [];
  const imagesToVerify: Array<[string, Uint8Array]> = [];
  const payloads: Partial<BootImageSetPayloads> = {};

  for (const spec of BOOT_PARTITION_SPECS) {
    const data = extracted.get(spec.filename);
    const required = spec.profileFlag === null || requiredFlags[spec.profileFlag];
    if (required && !data) {
      missing.push(spec.filename);
    }
    if (data) {
      payloads[spec.payloadKey] = data;
      imagesToVerify.push([spec.filename, data]);
    }
  }
  if (missing.length > 0) {
    throw new Error(`Boot bundle is missing required image(s): ${missing.join(", ")}.`);
  }

  const innerSumsRaw = extracted.get("SHA256SUMS.txt");
  const innerSha256: Record<string, string> = {};
  let innerVerified = false;

  if (innerSumsRaw) {
    const sumsMap = parseSha256Sums(decoder.decode(innerSumsRaw));
    for (const [name, data] of imagesToVerify) {
      const actual = sha256Hex(data);
      const expected = sumsMap.get(name);
      if (!expected) {
        throw new Error(`Inner SHA256SUMS.txt is missing an entry for ${name}`);
      }
      assertSha256Match(`boot bundle inner ${name}`, actual, expected);
      innerSha256[name] = actual;
    }
    if (bootManifestRaw) {
      const expectedManifestSha = sumsMap.get("boot-manifest.json");
      if (expectedManifestSha) {
        assertSha256Match("boot bundle inner boot-manifest.json", sha256Hex(bootManifestRaw), expectedManifestSha);
      } else if (kernelRelease !== undefined) {
        throw new Error("Inner SHA256SUMS.txt is missing an entry for boot-manifest.json");
      }
    }
    innerVerified = true;
  } else {
    // Preserve compatibility with older local boot archives that omit inner SHA256SUMS.txt;
    // InstallStep logs an explicit unverified warning and device/binary/DTB validation still runs.
    for (const [name, data] of imagesToVerify) {
      innerSha256[name] = sha256Hex(data);
    }
  }

  const transferSet = new Set<ArrayBufferLike>();
  for (const [, data] of imagesToVerify) {
    transferSet.add(data.buffer);
  }
  const transferables: Transferable[] = Array.from(transferSet) as Transferable[];

  return {
    result: {
      bootImg: payloads.bootImg!,
      initBootImg: payloads.initBootImg,
      vendorBootImg: payloads.vendorBootImg,
      vendorKernelBootImg: payloads.vendorKernelBootImg,
      dtboImg: payloads.dtboImg,
      buildInfoText,
      kernelRelease,
      outerSha256: options.outerSha256,
      outerVerified: Boolean(options.outerVerified),
      innerVerified,
      innerSha256,
    },
    transferables,
  };
}

export function extractAndVerifyBootBundleTar(
  tarBytes: Uint8Array,
  limits: DevicePartitionLimits,
  options: BootBundleRequirements
): { result: BootBundleResult; transferables: Transferable[] } {
  const tar = new StreamingTarExtractor({
    wantedFiles: buildBootBundleWantedFiles(limits),
    maxEntries: 256,
  });
  tar.push(tarBytes);
  return finalizeBootBundle(tar.finish(), options);
}
