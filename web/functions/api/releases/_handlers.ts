/**
 * Pure Web-Standard HTTP handlers for /api/releases and /api/releases/:tag/:asset.
 * Separated from Cloudflare Pages `onRequest` adapters so Vitest/Node unit tests and
 * Cloudflare Workers runtime both typecheck strictly without DOM vs Workers type collisions.
 */

import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import {
  DEFAULT_DISTRO,
  DISTRO_IMAGE_SUFFIXES,
  KNOWN_DISTROS,
  NON_DEFAULT_DISTROS,
  type DistroId,
} from "./_distros.generated";
import {
  ALLOWED_ARCHIVE_REDIRECT_HOSTS,
  ARCHIVE_REF_RE,
  ASSET_RE,
  CACHE_BUST_RE,
  COMMIT_SHA_RE,
  GITHUB_OWNER,
  GITHUB_REPO,
  TAG_RE,
  USER_AGENT,
  applyFunctionSecurityHeaders,
  fetchWithValidatedRedirects,
  jsonError,
  type PagesEnv,
} from "./_shared";

import type { DeviceReleaseBundle, ReleaseAssetInfo, ReleaseSummary } from "./_types";

export type NormalizedAsset = ReleaseAssetInfo;
export type NormalizedDeviceRelease = DeviceReleaseBundle;
export type NormalizedRelease = ReleaseSummary;

interface GitHubReleaseAsset {
  id: number;
  name: string;
  size: number;
  updated_at: string;
  browser_download_url: string;
  digest?: string | null;
}

interface GitHubRelease {
  id: number;
  tag_name: string;
  name: string | null;
  draft: boolean;
  prerelease: boolean;
  published_at: string;
  html_url: string;
  target_commitish: string;
  assets: GitHubReleaseAsset[];
}

const BOOT_RE = /^headless-phone-boot-([a-z0-9_-]+)\.tar\.zst$/;
const ROOTFS_STEM_RE = /^userdata-([a-z0-9_-]+)\.simg\.zst$/;
const LICENSE_STEM_RE = /^SOURCES-AND-LICENSES-(?:boot|rootfs)-([a-z0-9_-]+)\.txt$/;
const ROOTFS_LICENSE_STEM_RE = /^SOURCES-AND-LICENSES-rootfs-([a-z0-9_-]+)\.txt$/;
const NON_DEFAULT_SUFFIX_ENTRIES: ReadonlyArray<{ distro: DistroId; suffix: string }> = [...NON_DEFAULT_DISTROS]
  .map((distro) => ({ distro, suffix: DISTRO_IMAGE_SUFFIXES[distro] }))
  .filter((entry) => entry.suffix.length > 0)
  .sort((a, b) => b.suffix.length - a.suffix.length);
const KNOWN_DISTRO_ALT = KNOWN_DISTROS.map((d) => d.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|");
const BASE_ROOTFS_RE = new RegExp(`^base-rootfs-(${KNOWN_DISTRO_ALT})\\.simg\\.zst$`);
const DEVICE_PKGS_RE = new RegExp(`^headless-phone-device-pkgs-([a-z0-9_-]+)-(${KNOWN_DISTRO_ALT})\\.tar$`);
const SHARED_LICENSE_RE = new RegExp(`^SOURCES-AND-LICENSES-rootfs-(${KNOWN_DISTRO_ALT})\\.txt$`);
const SHARED_DISTRO_SOURCE_RE = new RegExp(`^rootfs-(${KNOWN_DISTRO_ALT})-source(?:-part\\d+)?\\.tar(?:\\.zst)?$`);
const SOURCE_RE = new RegExp(
  `^(?:kernel-source|busybox-source|e2fsprogs-source|audioreach-topology-source|rootfs-(?:${KNOWN_DISTRO_ALT})-source)-([a-z0-9_-]+?)(?:-part\\d+)?\\.tar(?:\\.zst)?$`
);

function splitDeviceAndDistro(stem: string): { codename: string; distro: DistroId } {
  for (const { distro, suffix } of NON_DEFAULT_SUFFIX_ENTRIES) {
    if (stem.endsWith(suffix) && stem.length > suffix.length) {
      return { codename: stem.slice(0, -suffix.length), distro };
    }
  }
  return { codename: stem, distro: DEFAULT_DISTRO };
}

function createEmptyRootfsByDistro(): Record<DistroId, NormalizedAsset | null> {
  return Object.fromEntries(KNOWN_DISTROS.map((d) => [d, null])) as Record<DistroId, NormalizedAsset | null>;
}

function toProxyAsset(tag: string, a: GitHubReleaseAsset): NormalizedAsset {
  const updatedMs = Date.parse(a.updated_at);
  const versionStamp = `${a.id}-${Number.isFinite(updatedMs) ? Math.floor(updatedMs / 1000) : 0}`;
  return {
    id: a.id,
    name: a.name,
    size: a.size,
    updatedAt: a.updated_at,
    proxyUrl: `/api/releases/${encodeURIComponent(tag)}/${encodeURIComponent(a.name)}?v=${versionStamp}`,
    githubUrl: a.browser_download_url,
    digest: a.digest ?? null,
  };
}

export function normalizeGitHubReleases(raw: GitHubRelease[]): NormalizedRelease[] {
  const out: NormalizedRelease[] = [];

  for (const rel of raw) {
    if (rel.draft || !TAG_RE.test(rel.tag_name)) continue;

    let checksums: NormalizedAsset | null = null;
    const baseRootfs: Partial<Record<DistroId, NormalizedAsset>> = {};
    const sharedLicenseDocs: NormalizedAsset[] = [];
    const sharedSourceArchives: Array<{ name: string; size: number; githubUrl: string }> = [];
    const devices: Record<string, NormalizedDeviceRelease> = {};
    const sharedDistroSources: Partial<Record<DistroId, Array<{ name: string; size: number; githubUrl: string }>>> =
      {};

    const ensureDev = (codename: string): NormalizedDeviceRelease => {
      let entry = devices[codename];
      if (!entry) {
        entry = {
          codename,
          bootBundle: null,
          rootfsByDistro: createEmptyRootfsByDistro(),
          rootfs: null,
          archRootfs: null,
          devicePkgs: {},
          licenseDocs: [],
          sourceArchives: [],
        };
        devices[codename] = entry;
      }
      return entry;
    };

    for (const asset of rel.assets ?? []) {
      if (asset.name === "SHA256SUMS.txt" && ASSET_RE.test(asset.name)) {
        checksums = toProxyAsset(rel.tag_name, asset);
        continue;
      }
      const mBase = BASE_ROOTFS_RE.exec(asset.name);
      if (mBase && ASSET_RE.test(asset.name)) {
        baseRootfs[mBase[1] as DistroId] = toProxyAsset(rel.tag_name, asset);
        continue;
      }
      const mDevPkgs = DEVICE_PKGS_RE.exec(asset.name);
      if (mDevPkgs && ASSET_RE.test(asset.name)) {
        const dev = ensureDev(mDevPkgs[1]!);
        (dev.devicePkgs ??= {})[mDevPkgs[2] as DistroId] = toProxyAsset(rel.tag_name, asset);
        continue;
      }
      const mBoot = BOOT_RE.exec(asset.name);
      if (mBoot && ASSET_RE.test(asset.name)) {
        ensureDev(mBoot[1]!).bootBundle = toProxyAsset(rel.tag_name, asset);
        continue;
      }
      const mRoot = ROOTFS_STEM_RE.exec(asset.name);
      if (mRoot && ASSET_RE.test(asset.name)) {
        const { codename, distro } = splitDeviceAndDistro(mRoot[1]!);
        const dev = ensureDev(codename);
        const proxy = toProxyAsset(rel.tag_name, asset);
        dev.rootfsByDistro[distro] = proxy;
        if (distro === DEFAULT_DISTRO) dev.rootfs = proxy;
        else if (distro === "arch") dev.archRootfs = proxy;
        continue;
      }
      if (SHARED_LICENSE_RE.test(asset.name) && ASSET_RE.test(asset.name)) {
        sharedLicenseDocs.push(toProxyAsset(rel.tag_name, asset));
        continue;
      }
      const mLic = LICENSE_STEM_RE.exec(asset.name);
      if (mLic && ASSET_RE.test(asset.name)) {
        const { codename } = splitDeviceAndDistro(mLic[1]!);
        ensureDev(codename).licenseDocs.push(toProxyAsset(rel.tag_name, asset));
        continue;
      }
      const mSharedSrc = SHARED_DISTRO_SOURCE_RE.exec(asset.name);
      if (mSharedSrc) {
        const distro = mSharedSrc[1] as DistroId;
        const entry = {
          name: asset.name,
          size: asset.size,
          githubUrl: asset.browser_download_url,
        };
        sharedSourceArchives.push(entry);
        const list = (sharedDistroSources[distro] ??= []);
        list.push(entry);
        continue;
      }
      const mSrc = SOURCE_RE.exec(asset.name);
      if (mSrc) {
        ensureDev(mSrc[1]!).sourceArchives.push({
          name: asset.name,
          size: asset.size,
          githubUrl: asset.browser_download_url,
        });
      }
    }

    for (const [distroKey, sources] of Object.entries(sharedDistroSources) as Array<
      [DistroId, Array<{ name: string; size: number; githubUrl: string }>]
    >) {
      if (!sources || sources.length === 0) continue;
      for (const dev of Object.values(devices)) {
        const hasDistro =
          dev.rootfsByDistro[distroKey] !== null ||
          Boolean(dev.devicePkgs?.[distroKey]) ||
          dev.licenseDocs.some((doc) => {
            const m = ROOTFS_LICENSE_STEM_RE.exec(doc.name);
            return m !== null && splitDeviceAndDistro(m[1]!).distro === distroKey;
          });
        if (hasDistro) {
          dev.sourceArchives.push(...sources);
        }
      }
    }

    if (Object.keys(devices).length > 0) {
      out.push({
        tag: rel.tag_name,
        name: rel.name || `headless-phone ${rel.tag_name}`,
        prerelease: Boolean(rel.prerelease),
        publishedAt: rel.published_at,
        htmlUrl: rel.html_url,
        targetCommitish: rel.target_commitish,
        checksums,
        baseRootfs,
        sharedLicenseDocs,
        sharedSourceArchives,
        devices,
      });
    }
  }

  return out;
}

interface CachedHandlerDeps {
  fetchImpl?: typeof fetch;
  cache?: Cache | null;
  waitUntil?: (p: Promise<unknown>) => void;
}

function rejectDisallowedMethod(request: Request): Response | null {
  if (request.method === "GET" || request.method === "HEAD") return null;
  const resp = jsonError(405, "Method Not Allowed");
  resp.headers.set("Allow", "GET, HEAD");
  return resp;
}

async function serveCachedJson(
  request: Request,
  cacheKeyUrl: string,
  deps: CachedHandlerDeps | undefined,
  buildPayload: () => Promise<Response | { payload: string; cacheControl: string }>
): Promise<Response> {
  const methodErr = rejectDisallowedMethod(request);
  if (methodErr) return methodErr;

  const cache =
    deps?.cache !== undefined
      ? deps.cache
      : typeof caches !== "undefined"
        ? ((caches as unknown as { default?: Cache }).default ?? null)
        : null;
  const canonicalCacheKey = new Request(cacheKeyUrl, { method: "GET" });

  if (cache) {
    const hit = await cache.match(canonicalCacheKey);
    if (hit) {
      if (request.method === "HEAD") {
        await hit.body?.cancel().catch(() => undefined);
        return new Response(null, { status: hit.status, headers: hit.headers });
      }
      return hit;
    }
  }

  const built = await buildPayload();
  if (built instanceof Response) return built;

  const headers = applyFunctionSecurityHeaders(
    new Headers({
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": built.cacheControl,
    })
  );

  if (cache) {
    const putPromise = cache.put(canonicalCacheKey, new Response(built.payload, { status: 200, headers }));
    if (deps?.waitUntil) {
      deps.waitUntil(putPromise);
    } else {
      await putPromise;
    }
  }

  return new Response(request.method === "HEAD" ? null : built.payload, { status: 200, headers });
}

export async function handleReleasesIndex(
  request: Request,
  env: PagesEnv,
  deps?: CachedHandlerDeps
): Promise<Response> {
  return serveCachedJson(request, "https://headless-phone-cache.internal/api/releases/v2", deps, async () => {
    const ghHeaders = new Headers({
      Accept: "application/vnd.github+json",
      "User-Agent": USER_AGENT,
      "X-GitHub-Api-Version": "2022-11-28",
    });
    // GITHUB_TOKEN is strictly isolated to api.github.com metadata calls.
    if (env.GITHUB_TOKEN) {
      ghHeaders.set("Authorization", `Bearer ${env.GITHUB_TOKEN}`);
    }

    const doFetch = deps?.fetchImpl ?? fetch;
    const upstreamUrl = `https://api.github.com/repos/${GITHUB_OWNER}/${GITHUB_REPO}/releases?per_page=15`;
    // Manual redirect mode ensures GITHUB_TOKEN is never automatically forwarded across redirects.
    const upstream = await doFetch(upstreamUrl, {
      method: "GET",
      redirect: "manual",
      headers: ghHeaders,
    });

    if (upstream.status >= 300 && upstream.status < 400) {
      await upstream.body?.cancel().catch(() => undefined);
      return jsonError(502, "Unexpected redirect from GitHub Releases API");
    }

    if (!upstream.ok) {
      return jsonError(
        upstream.status === 403 || upstream.status === 429 ? 503 : 502,
        `GitHub Releases API returned HTTP ${upstream.status}`
      );
    }

    const raw = (await upstream.json()) as GitHubRelease[];
    const releases = normalizeGitHubReleases(Array.isArray(raw) ? raw : []);
    return {
      payload: JSON.stringify({
        repository: `${GITHUB_OWNER}/${GITHUB_REPO}`,
        fetchedAt: new Date().toISOString(),
        releases,
      }),
      cacheControl: "public, max-age=300, must-revalidate",
    };
  });
}

export async function handleReleaseAsset(
  request: Request,
  params: { tag?: string; asset?: string },
  deps?: {
    fetchImpl?: typeof fetch;
    useFixedLengthStream?: boolean;
  }
): Promise<Response> {
  const methodErr = rejectDisallowedMethod(request);
  if (methodErr) return methodErr;

  const tag = params.tag ?? "";
  const asset = params.asset ?? "";

  if (!TAG_RE.test(tag)) {
    return jsonError(400, "Invalid release tag");
  }
  if (!ASSET_RE.test(asset)) {
    return jsonError(400, "Requested asset is not in the release allowlist");
  }

  const reqUrl = new URL(request.url);
  const versionParam = reqUrl.searchParams.get("v");
  if (versionParam !== null && !CACHE_BUST_RE.test(versionParam)) {
    return jsonError(400, "Invalid version query parameter");
  }

  const targetUrl = `https://github.com/${GITHUB_OWNER}/${GITHUB_REPO}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(asset)}`;

  let upstream: Response;
  try {
    upstream = await fetchWithValidatedRedirects(targetUrl, {
      method: request.method === "HEAD" ? "HEAD" : "GET",
      fetchImpl: deps?.fetchImpl,
    });
  } catch (err) {
    return jsonError(502, err instanceof Error ? err.message : "Upstream redirect validation failed");
  }

  if (!upstream.ok) {
    await upstream.body?.cancel().catch(() => undefined);
    return jsonError(
      upstream.status === 404 ? 404 : 502,
      `Upstream release asset returned HTTP ${upstream.status}`
    );
  }

  const isText = asset.endsWith(".txt");
  const rawLength = upstream.headers.get("Content-Length");
  const parsedLength = rawLength && /^[0-9]+$/.test(rawLength.trim()) ? Number.parseInt(rawLength.trim(), 10) : null;
  const trustedLength =
    parsedLength !== null && Number.isSafeInteger(parsedLength) && parsedLength >= 0 ? parsedLength : null;

  const headers = applyFunctionSecurityHeaders(
    new Headers({
      "Content-Type": isText ? "text/plain; charset=utf-8" : "application/octet-stream",
      "Accept-Ranges": "none",
      // Because CI supports `gh release upload --clobber` on mutable tag URLs, avoid edge-caching
      // replacement bytes under older `?v=` URLs (upstream GitHub CDN already serves assets fast).
      "Cache-Control": "no-store",
    })
  );

  const etag = upstream.headers.get("ETag");
  if (etag) headers.set("ETag", etag);
  if (trustedLength !== null) {
    headers.set("X-Expected-Content-Length", String(trustedLength));
  }

  if (request.method === "HEAD") {
    await upstream.body?.cancel().catch(() => undefined);
    if (trustedLength !== null) {
      headers.set("Content-Length", String(trustedLength));
    }
    return new Response(null, { status: 200, headers });
  }

  if (!upstream.body) {
    return jsonError(502, "Upstream returned empty response body");
  }

  // On Cloudflare Workers, pipe through FixedLengthStream so Content-Length is preserved without buffering.
  const FixedStreamCtor = (
    globalThis as unknown as {
      FixedLengthStream?: new (expectedLength: number) => TransformStream<Uint8Array, Uint8Array>;
    }
  ).FixedLengthStream;
  const canUseFixed =
    deps?.useFixedLengthStream !== false &&
    trustedLength !== null &&
    trustedLength > 0 &&
    typeof FixedStreamCtor === "function";

  if (canUseFixed && FixedStreamCtor) {
    const fixed = new FixedStreamCtor(trustedLength);
    upstream.body.pipeTo(fixed.writable).catch(() => undefined);
    return new Response(fixed.readable, { status: 200, headers });
  }

  if (trustedLength !== null) {
    headers.set("Content-Length", String(trustedLength));
  }
  return new Response(upstream.body, { status: 200, headers });
}

const MAX_SOURCE_ARCHIVE_BYTES = 32 * 1024 * 1024;

export async function handleArchiveSha256(
  request: Request,
  params: { ref?: string },
  deps?: CachedHandlerDeps
): Promise<Response> {
  const methodErr = rejectDisallowedMethod(request);
  if (methodErr) return methodErr;

  const ref = (params.ref ?? "").trim();
  if (!ARCHIVE_REF_RE.test(ref)) {
    return jsonError(400, "Invalid archive ref (expected a release tag like v0.6.0 or a 40-char lowercase commit SHA)");
  }

  const cacheKeyUrl = `https://headless-phone-cache.internal/api/archive-sha256/v1/${encodeURIComponent(ref)}`;
  return serveCachedJson(request, cacheKeyUrl, deps, async () => {
    const archiveUrl = `https://github.com/${GITHUB_OWNER}/${GITHUB_REPO}/archive/${encodeURIComponent(ref)}.tar.gz`;
    let upstream: Response;
    try {
      upstream = await fetchWithValidatedRedirects(archiveUrl, {
        method: "GET",
        fetchImpl: deps?.fetchImpl,
        allowedHosts: ALLOWED_ARCHIVE_REDIRECT_HOSTS,
        acceptEncoding: "identity",
      });
    } catch (err) {
      return jsonError(502, err instanceof Error ? err.message : "Upstream redirect validation failed");
    }

    if (!upstream.ok) {
      await upstream.body?.cancel().catch(() => undefined);
      return jsonError(
        upstream.status === 404 ? 404 : 502,
        upstream.status === 404
          ? `Source archive for '${ref}' was not found on GitHub`
          : `Upstream GitHub archive returned HTTP ${upstream.status}`
      );
    }

    const contentEncoding = (upstream.headers.get("Content-Encoding") ?? "").trim().toLowerCase();
    if (contentEncoding && contentEncoding !== "identity") {
      await upstream.body?.cancel().catch(() => undefined);
      return jsonError(502, `Unexpected Content-Encoding '${contentEncoding}' on upstream source archive`);
    }

    const declaredLenHeader = (upstream.headers.get("Content-Length") ?? "").trim();
    if (/^[0-9]+$/.test(declaredLenHeader)) {
      const declaredLen = Number.parseInt(declaredLenHeader, 10);
      if (declaredLen > MAX_SOURCE_ARCHIVE_BYTES) {
        await upstream.body?.cancel().catch(() => undefined);
        return jsonError(502, `Source archive for '${ref}' exceeds ${MAX_SOURCE_ARCHIVE_BYTES}-byte safety limit`);
      }
    }

    if (!upstream.body) {
      return jsonError(502, "Upstream archive returned an empty body");
    }

    const hasher = sha256.create();
    let totalBytes = 0;
    const reader = upstream.body.getReader();
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value || value.byteLength === 0) continue;
        totalBytes += value.byteLength;
        if (totalBytes > MAX_SOURCE_ARCHIVE_BYTES) {
          await reader.cancel().catch(() => undefined);
          return jsonError(502, `Source archive for '${ref}' exceeds ${MAX_SOURCE_ARCHIVE_BYTES}-byte safety limit`);
        }
        hasher.update(value);
      }
    } catch (err) {
      await reader.cancel().catch(() => undefined);
      return jsonError(502, err instanceof Error ? err.message : "Failed while streaming GitHub archive");
    } finally {
      reader.releaseLock();
    }

    if (totalBytes === 0) {
      return jsonError(502, `Source archive for '${ref}' was empty`);
    }

    const digestHex = bytesToHex(hasher.digest());
    return {
      payload: JSON.stringify({
        ref,
        archiveUrl,
        sha256: digestHex,
        bytes: totalBytes,
      }),
      cacheControl: COMMIT_SHA_RE.test(ref)
        ? "public, max-age=86400, immutable"
        : "public, max-age=3600, must-revalidate",
    };
  });
}
