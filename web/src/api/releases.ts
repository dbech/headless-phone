/**
 * Client for same-origin Cloudflare Pages Functions (/api/releases and /api/releases/:tag/:asset).
 */

import { DEFAULT_DISTRO, type Distro } from "../types/devices";
import { parseSha256Sums } from "../crypto/sha256";

export interface ReleaseAssetInfo {
  id: number;
  name: string;
  size: number;
  updatedAt: string;
  proxyUrl: string;
  githubUrl: string;
  digest: string | null;
}

export interface DeviceReleaseBundle {
  codename: string;
  bootBundle: ReleaseAssetInfo | null;
  rootfsByDistro: Partial<Record<Distro, ReleaseAssetInfo | null>>;
  /** @deprecated Legacy v1 /api/releases compatibility field (browser cache rollout). */
  rootfs?: ReleaseAssetInfo | null;
  /** @deprecated Legacy v1 /api/releases compatibility field (browser cache rollout). */
  archRootfs?: ReleaseAssetInfo | null;
  licenseDocs: ReleaseAssetInfo[];
  sourceArchives: Array<{ name: string; size: number; githubUrl: string }>;
}

export function rootfsForDistro(bundle: DeviceReleaseBundle | null, distro: Distro): ReleaseAssetInfo | null {
  if (!bundle) return null;
  if (bundle.rootfsByDistro && distro in bundle.rootfsByDistro) {
    return bundle.rootfsByDistro[distro] ?? null;
  }
  if (distro === DEFAULT_DISTRO) return bundle.rootfs ?? null;
  if (distro === "arch") return bundle.archRootfs ?? null;
  return null;
}

export interface ReleaseSummary {
  tag: string;
  name: string;
  prerelease: boolean;
  publishedAt: string;
  htmlUrl: string;
  targetCommitish: string;
  checksums: ReleaseAssetInfo | null;
  devices: Record<string, DeviceReleaseBundle>;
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
const ARCHIVE_COMMIT_SHA_RE = /^[0-9a-f]{40}$/;

const archiveSha256Cache = new Map<string, { promise: Promise<ArchiveSha256Response>; expiresAt: number }>();

export function clearArchiveSha256Cache(): void {
  archiveSha256Cache.clear();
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
      let detail = `HTTP ${resp.status}`;
      try {
        const body = (await resp.json()) as { error?: string };
        if (body.error) detail = body.error;
      } catch {
        // ignore non-JSON error
      }
      throw new Error(`Could not resolve source archive SHA-256 for ${cleanRef} (${detail}).`);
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

  const ttlMs = ARCHIVE_COMMIT_SHA_RE.test(cleanRef) ? ARCHIVE_COMMIT_TTL_MS : ARCHIVE_TAG_TTL_MS;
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
    let detail = `HTTP ${resp.status}`;
    try {
      const body = (await resp.json()) as { error?: string };
      if (body.error) detail = body.error;
    } catch {
      // ignore non-JSON error
    }
    throw new Error(`Could not load GitHub Releases (${detail}). You can still use Local Build files.`);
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
  return tag === "v0.1.0";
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
