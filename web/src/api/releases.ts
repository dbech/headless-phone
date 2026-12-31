/**
 * Client for same-origin Cloudflare Pages Functions (/api/releases and /api/releases/:tag/:asset).
 */

import {
  COMMIT_SHA_RE,
  type DeviceReleaseBundle,
  type ReleaseAssetInfo,
  type ReleaseSummary,
} from "../../functions/api/releases/_types";
import { isSemverAtLeast } from "../config/schema";
import { parseSha256Sums } from "../crypto/sha256";
import { DEFAULT_DISTRO, type Distro } from "../types/devices";

export type { DeviceReleaseBundle, ReleaseAssetInfo, ReleaseSummary };

export type ReleaseRootfsPlan =
  | { mode: "decoupled"; baseRootfs: ReleaseAssetInfo; devicePkgs: ReleaseAssetInfo }
  | { mode: "legacy"; rootfs: ReleaseAssetInfo };

export function resolveReleaseRootfsPlan(
  release: ReleaseSummary | null,
  codename: string,
  distro: Distro
): ReleaseRootfsPlan | null {
  if (!release) return null;
  const bundle = release.devices[codename] ?? null;
  if (!bundle) return null;
  const baseRootfs = release.baseRootfs?.[distro] ?? null;
  const devicePkgs = bundle.devicePkgs?.[distro] ?? null;
  if (baseRootfs && devicePkgs) {
    return { mode: "decoupled", baseRootfs, devicePkgs };
  }
  const legacy = rootfsForDistro(bundle, distro);
  if (legacy) {
    return { mode: "legacy", rootfs: legacy };
  }
  return null;
}

export function rootfsForDistro(
  bundle: DeviceReleaseBundle | null,
  distro: Distro,
  release?: ReleaseSummary | null
): ReleaseAssetInfo | null {
  if (release && bundle) {
    const baseRootfs = release.baseRootfs?.[distro] ?? null;
    const devicePkgs = bundle.devicePkgs?.[distro] ?? null;
    if (baseRootfs && devicePkgs) {
      return baseRootfs;
    }
  }
  if (!bundle) return null;
  if (bundle.rootfsByDistro && distro in bundle.rootfsByDistro) {
    return bundle.rootfsByDistro[distro] ?? null;
  }
  if (distro === DEFAULT_DISTRO) return bundle.rootfs ?? null;
  if (distro === "arch") return bundle.archRootfs ?? null;
  return null;
}

export interface ReleasesResponse {
  repository: string;
  fetchedAt: string;
  releases: ReleaseSummary[];
}

export interface ArchiveSha256Response {
  ref: string;
  archiveUrl: string;
  sha256: string;
  bytes: number;
}

const ARCHIVE_TAG_TTL_MS = 60 * 60 * 1000;
const ARCHIVE_COMMIT_TTL_MS = 24 * 60 * 60 * 1000;

const archiveSha256Cache = new Map<string, { promise: Promise<ArchiveSha256Response>; expiresAt: number }>();

export function clearArchiveSha256Cache(): void {
  archiveSha256Cache.clear();
}

async function readJsonErrorDetail(resp: Response): Promise<string> {
  try {
    const body = (await resp.json()) as { error?: string };
    if (body.error) return body.error;
  } catch {
    // ignore non-JSON error
  }
  return `HTTP ${resp.status}`;
}

export async function fetchArchiveSha256(ref: string): Promise<ArchiveSha256Response> {
  const cleanRef = ref.trim();
  const now = Date.now();
  const cached = archiveSha256Cache.get(cleanRef);
  if (cached && now < cached.expiresAt) {
    return cached.promise;
  }
  if (cached) {
    archiveSha256Cache.delete(cleanRef);
  }

  const req = (async (): Promise<ArchiveSha256Response> => {
    const resp = await fetch(`/api/archive-sha256/${encodeURIComponent(cleanRef)}`, {
      method: "GET",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    if (!resp.ok) {
      throw new Error(
        `Could not resolve source archive SHA-256 for ${cleanRef} (${await readJsonErrorDetail(resp)}).`
      );
    }
    const data = (await resp.json()) as Partial<ArchiveSha256Response>;
    if (
      typeof data.sha256 !== "string" ||
      !/^[0-9a-f]{64}$/i.test(data.sha256) ||
      typeof data.ref !== "string" ||
      data.ref !== cleanRef
    ) {
      throw new Error(`Invalid archive SHA-256 response for ${cleanRef}.`);
    }
    return {
      ref: data.ref,
      archiveUrl: typeof data.archiveUrl === "string" ? data.archiveUrl : "",
      sha256: data.sha256.toLowerCase(),
      bytes: typeof data.bytes === "number" ? data.bytes : 0,
    };
  })();

  const ttlMs = COMMIT_SHA_RE.test(cleanRef) ? ARCHIVE_COMMIT_TTL_MS : ARCHIVE_TAG_TTL_MS;
  const entry = { promise: req, expiresAt: now + ttlMs };
  archiveSha256Cache.set(cleanRef, entry);
  req.catch(() => {
    if (archiveSha256Cache.get(cleanRef) === entry) {
      archiveSha256Cache.delete(cleanRef);
    }
  });
  return req;
}

export async function fetchReleases(): Promise<ReleasesResponse> {
  const resp = await fetch("/api/releases", {
    method: "GET",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
  });
  if (!resp.ok) {
    throw new Error(
      `Could not load GitHub Releases (${await readJsonErrorDetail(resp)}). You can still use Local Build files.`
    );
  }
  return (await resp.json()) as ReleasesResponse;
}

export async function fetchReleaseSha256Map(
  checksumsAsset: ReleaseAssetInfo,
  signal?: AbortSignal
): Promise<Map<string, string>> {
  const resp = await fetch(checksumsAsset.proxyUrl, {
    method: "GET",
    credentials: "same-origin",
    signal,
  });
  if (!resp.ok) {
    throw new Error(`Failed to fetch release SHA256SUMS.txt (HTTP ${resp.status})`);
  }
  const text = await resp.text();
  return parseSha256Sums(text);
}

/**
 * Determine if a release tag is known to predate the Frigate example & TPU/MFC/camera rootfs helpers.
 * Note: the actual rootfs ext4 is ALSO probed via ext4-seed.wasm before injecting a Frigate bootstrap.
 */
export function isKnownFrigateIncompatibleTag(tag: string): boolean {
  return isSemverAtLeast(tag, 0, 2, 0) === false;
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let val = bytes / 1024;
  let u = 0;
  while (val >= 1024 && u < units.length - 1) {
    val /= 1024;
    u += 1;
  }
  return `${val.toFixed(val >= 100 ? 0 : val >= 10 ? 1 : 2)} ${units[u]}`;
}
