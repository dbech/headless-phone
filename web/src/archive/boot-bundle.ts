/**
 * Boot bundle tar extraction, device-match checking, partition requirement enforcement,
 * and inner SHA256SUMS.txt verification across 1-to-5 partition Android boot layouts
 * (boot, optional init_boot, optional vendor_boot, optional vendor_kernel_boot, optional dtbo).
 */

import { assertSha256Match, parseSha256Sums, sha256Hex } from "../crypto/sha256";
import { assertBootBundleDeviceMatch } from "../fastboot/guardrails";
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
    ["boot.img", limits.boot],
    ["init_boot.img", limits.init_boot],
    ["vendor_boot.img", limits.vendor_boot],
    ["vendor_kernel_boot.img", limits.vendor_kernel_boot],
    ["dtbo.img", limits.dtbo],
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

  if (options.expectedDevice) {
    assertBootBundleDeviceMatch(
      options.expectedDevice,
      bootManifestText,
      buildInfoText,
      options.connectedProduct
    );
  }

  const bootImg = extracted.get("boot.img");
  const initBootImg = extracted.get("init_boot.img");
  const vendorBootImg = extracted.get("vendor_boot.img");
  const vendorKernelBootImg = extracted.get("vendor_kernel_boot.img");
  const dtboImg = extracted.get("dtbo.img");

  const missing: string[] = [];
  if (!bootImg) missing.push("boot.img");
  if (options.requireInitBoot && !initBootImg) missing.push("init_boot.img");
  if (options.requireVendorBoot && !vendorBootImg) missing.push("vendor_boot.img");
  if (options.requireVendorKernelBoot && !vendorKernelBootImg) missing.push("vendor_kernel_boot.img");
  if (options.requireDtbo && !dtboImg) missing.push("dtbo.img");
  if (missing.length > 0) {
    throw new Error(`Boot bundle is missing required image(s): ${missing.join(", ")}.`);
  }

  const imagesToVerify: Array<[string, Uint8Array]> = [["boot.img", bootImg!]];
  if (initBootImg) imagesToVerify.push(["init_boot.img", initBootImg]);
  if (vendorBootImg) imagesToVerify.push(["vendor_boot.img", vendorBootImg]);
  if (vendorKernelBootImg) imagesToVerify.push(["vendor_kernel_boot.img", vendorKernelBootImg]);
  if (dtboImg) imagesToVerify.push(["dtbo.img", dtboImg]);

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
      bootImg: bootImg!,
      initBootImg,
      vendorBootImg,
      vendorKernelBootImg,
      dtboImg,
      buildInfoText,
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
