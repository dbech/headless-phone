/**
 * Runtime-free release API DTOs and ref/SHA validation regexes shared between
 * Cloudflare Pages Functions (`web/functions/`) and the browser client (`web/src/`).
 */

import type { DistroId } from "./_distros.generated";

export const TAG_RE = /^v[0-9A-Za-z._-]{1,63}$/;
export const COMMIT_SHA_RE = /^[0-9a-f]{40}$/;
export const ARCHIVE_REF_RE = /^(?:v[0-9A-Za-z._-]{1,63}|[0-9a-f]{40})$/;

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
  rootfsByDistro: Record<DistroId, ReleaseAssetInfo | null>;
  /** @deprecated Rolling-deploy compatibility alias for rootfsByDistro.debian. */
  rootfs?: ReleaseAssetInfo | null;
  /** @deprecated Rolling-deploy compatibility alias for rootfsByDistro.arch. */
  archRootfs?: ReleaseAssetInfo | null;
  devicePkgs?: Partial<Record<DistroId, ReleaseAssetInfo>>;
  licenseDocs: ReleaseAssetInfo[];
  sourceArchives: Array<{ name: string; size: number; githubUrl: string }>;
}

export interface ReleaseSummary {
  tag: string;
  name: string;
  prerelease: boolean;
  publishedAt: string;
  htmlUrl: string;
  targetCommitish: string;
  checksums: ReleaseAssetInfo | null;
  baseRootfs?: Partial<Record<DistroId, ReleaseAssetInfo>>;
  sharedLicenseDocs?: ReleaseAssetInfo[];
  sharedSourceArchives?: Array<{ name: string; size: number; githubUrl: string }>;
  devices: Record<string, DeviceReleaseBundle>;
}
