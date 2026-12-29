/**
 * Cloudflare Worker fronting the headless-phone R2 APT & Pacman repository bucket
 * (`repo.headless-phone.funnyhat.club/{apt,pacman}`) with zero-PII usage tracking
 * via Cloudflare Workers Analytics Engine.
 *
 * - Serves GET/HEAD (with ETag/304 and Range support) directly from R2 + edge Cache API.
 * - Logs non-blocking per-repo, per-package, per-version, per-device, cache-status,
 *   and country metrics without storing client IP addresses or user identifiers.
 *
 * License: AGPL-3.0-only
 */

export interface Env {
  REPO_BUCKET: R2Bucket;
  REPO_ANALYTICS?: AnalyticsEngineDataset;
}

export interface ParsedRepoPath {
  repo: "apt" | "pacman" | "root" | "other";
  kind: "deb" | "pkg" | "index" | "key" | "sig" | "page" | "other";
  pkg: string;
  version: string;
  device: string;
  arch: string;
  key: string;
}

const DEVICE_PKG_RE = /^headless-phone-(?:device|kernel)-([a-z0-9]+)(?:-.+)?$/;
const DEB_NAME_RE = /^([a-z0-9][a-z0-9+.-]*)_([0-9A-Za-z.+~:-]+)_([a-z0-9]+)\.deb$/;
const PACMAN_PKG_RE = /^([a-z0-9@._+-]+)-([^-]+-[^-]+)-([a-z0-9_]+)\.pkg\.tar(?:\.[a-z0-9]+)?$/;

export function inferDeviceFromPackage(pkg: string): string {
  const m = DEVICE_PKG_RE.exec(pkg);
  if (m && m[1]) return m[1];
  if (pkg === "headless-phone-system" || pkg === "btop" || pkg === "headless-btop") {
    return "common";
  }
  return "";
}

/**
 * Normalize and validate URL pathname -> R2 object key.
 * Returns null if the path attempts directory traversal or contains unsafe characters.
 */
export function normalizeRepoKey(pathname: string): string | null {
  let decoded: string;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  if (/[\x00-\x1f\x7f\\]/.test(decoded)) {
    return null;
  }
  let start = 0;
  while (start < decoded.length && decoded.charCodeAt(start) === 47) {
    start++;
  }
  const trimmed = decoded.slice(start);
  if (!trimmed) {
    return "index.html";
  }
  const isDir = trimmed.endsWith("/");
  let end = trimmed.length;
  while (end > 0 && trimmed.charCodeAt(end - 1) === 47) {
    end--;
  }
  const segments = trimmed.slice(0, end).split("/");
  for (const seg of segments) {
    if (!seg || seg === "." || seg === "..") {
      return null;
    }
  }
  const joined = segments.join("/");
  if (isDir || joined === "apt" || joined === "pacman") {
    return `${joined}/index.html`;
  }
  return joined;
}

export function classifyRepoKey(key: string): ParsedRepoPath {
  const firstSeg = key.split("/", 1)[0] || "";
  let repo: ParsedRepoPath["repo"] = "other";
  if (firstSeg === "apt") repo = "apt";
  else if (firstSeg === "pacman") repo = "pacman";
  else if (key === "index.html") repo = "root";

  const fileName = key.slice(key.lastIndexOf("/") + 1);
  let kind: ParsedRepoPath["kind"] = "other";
  let pkg = "";
  let version = "";
  let arch = "";
  let device = "";

  if (fileName.endsWith(".deb")) {
    kind = "deb";
    const m = DEB_NAME_RE.exec(fileName);
    if (m) {
      pkg = m[1];
      version = m[2];
      arch = m[3];
      device = inferDeviceFromPackage(pkg);
    }
  } else if (fileName.endsWith(".sig") || fileName.endsWith(".gpg")) {
    kind = "sig";
  } else if (/\.pkg\.tar(?:\.[a-z0-9]+)?$/.test(fileName)) {
    kind = "pkg";
    const m = PACMAN_PKG_RE.exec(fileName);
    if (m) {
      pkg = m[1];
      version = m[2];
      arch = m[3];
      device = inferDeviceFromPackage(pkg);
    }
  } else if (
    fileName === "InRelease" ||
    fileName === "Release" ||
    fileName.startsWith("Packages") ||
    fileName.endsWith(".db") ||
    fileName.includes(".db.tar") ||
    fileName.endsWith(".files") ||
    fileName.includes(".files.tar") ||
    fileName === "repo-manifest.json" ||
    fileName === "recipe-manifest.json" ||
    fileName === "by-hash-generations.json" ||
    key.includes("/by-hash/")
  ) {
    kind = "index";
  } else if (fileName.endsWith(".asc")) {
    kind = "key";
  } else if (fileName.endsWith(".html")) {
    kind = "page";
  }

  return { repo, kind, pkg, version, device, arch, key };
}

export function isMutableSignedMetadata(parsed: ParsedRepoPath): boolean {
  if (parsed.key.includes("/by-hash/")) return false;
  if (parsed.kind === "index") return true;
  if (parsed.kind === "sig") {
    return !/\.pkg\.tar(?:\.[a-z0-9]+)?\.sig$/.test(parsed.key);
  }
  return false;
}

function recordAnalytics(
  env: Env,
  parsed: ParsedRepoPath,
  opts: {
    method: string;
    status: number;
    bytesSent: number;
    cacheStatus: string;
    country: string;
  }
): void {
  if (!env.REPO_ANALYTICS) return;
  try {
    // Never log arbitrary raw request paths or package-shaped 404/error probes:
    // emit package/version/device/arch dimensions ONLY for existing objects (2xx/3xx).
    const isOk = opts.status >= 200 && opts.status < 400;
    env.REPO_ANALYTICS.writeDataPoint({
      blobs: [
        parsed.repo,
        parsed.kind,
        isOk ? parsed.pkg : "",
        isOk ? parsed.version : "",
        isOk ? parsed.device : "",
        isOk ? parsed.arch : "",
        opts.method,
        opts.cacheStatus,
        opts.country,
      ],
      doubles: [opts.status, opts.bytesSent],
      indexes: [parsed.repo],
    });
  } catch {
    // Analytics must never break package delivery.
  }
}

function securityHeaders(headers: Headers): Headers {
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "no-referrer");
  return headers;
}

export async function handleRequest(
  request: Request,
  env: Env,
  ctx?: ExecutionContext
): Promise<Response> {
  const method = request.method.toUpperCase();
  if (method !== "GET" && method !== "HEAD") {
    return new Response("Method Not Allowed\n", {
      status: 405,
      headers: securityHeaders(new Headers({ Allow: "GET, HEAD" })),
    });
  }

  const url = new URL(request.url);
  const key = normalizeRepoKey(url.pathname);
  if (!key) {
    return new Response("Bad Request\n", { status: 400, headers: securityHeaders(new Headers()) });
  }

  const parsed = classifyRepoKey(key);
  const cf = (request as Request & { cf?: { country?: string } }).cf;
  const country = typeof cf?.country === "string" && cf.country ? cf.country : "XX";

  // Check Cloudflare edge Cache API for normal GET requests without Range headers.
  // Never edge-cache mutable signed metadata (e.g. .db + .db.sig, Release + Release.gpg)
  // so databases and detached signatures cannot skew across edge cache TTL boundaries.
  const hasRange = request.headers.has("Range");
  const mutableMeta = isMutableSignedMetadata(parsed);
  const cache = typeof caches !== "undefined" ? (caches as CacheStorage & { default?: Cache }).default : undefined;
  const cacheKey = new Request(new URL(`/${key}`, url.origin).toString(), { method: "GET" });

  if (cache && method === "GET" && !hasRange && !mutableMeta && !url.searchParams.has("cb")) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      const etag = cached.headers.get("ETag");
      const inm = request.headers.get("If-None-Match");
      if (etag && inm && inm.replace(/^W\//, "") === etag.replace(/^W\//, "")) {
        recordAnalytics(env, parsed, { method, status: 304, bytesSent: 0, cacheStatus: "NOT_MODIFIED", country });
        return new Response(null, { status: 304, headers: cached.headers });
      }
      const len = Number(cached.headers.get("Content-Length") || "0") || 0;
      recordAnalytics(env, parsed, { method, status: cached.status, bytesSent: len, cacheStatus: "HIT", country });
      return cached;
    }
  }

  if (method === "HEAD") {
    const headObj = await env.REPO_BUCKET.head(key);
    if (!headObj) {
      recordAnalytics(env, parsed, { method, status: 404, bytesSent: 0, cacheStatus: "NOT_FOUND", country });
      return new Response(null, { status: 404, headers: securityHeaders(new Headers()) });
    }
    const headers = securityHeaders(new Headers());
    headObj.writeHttpMetadata(headers);
    if (mutableMeta) {
      headers.set("Cache-Control", "no-cache, no-store, must-revalidate");
    }
    headers.set("ETag", headObj.httpEtag);
    headers.set("Content-Length", String(headObj.size));
    headers.set("Accept-Ranges", "bytes");
    recordAnalytics(env, parsed, { method, status: 200, bytesSent: 0, cacheStatus: "MISS", country });
    return new Response(null, { status: 200, headers });
  }

  let obj: R2Object | R2ObjectBody | null;
  try {
    obj = await env.REPO_BUCKET.get(key, {
      onlyIf: request.headers,
      ...(hasRange ? { range: request.headers } : {}),
    });
  } catch (err) {
    if (hasRange && err instanceof Error && /range|10039/i.test(err.message)) {
      const errHeaders = securityHeaders(new Headers());
      errHeaders.set("Content-Range", "bytes */*");
      recordAnalytics(env, parsed, { method, status: 416, bytesSent: 0, cacheStatus: "RANGE_ERR", country });
      return new Response("Range Not Satisfiable\n", { status: 416, headers: errHeaders });
    }
    throw err;
  }

  if (!obj) {
    recordAnalytics(env, parsed, { method, status: 404, bytesSent: 0, cacheStatus: "NOT_FOUND", country });
    return new Response("Not Found\n", { status: 404, headers: securityHeaders(new Headers()) });
  }

  const headers = securityHeaders(new Headers());
  obj.writeHttpMetadata(headers);
  headers.set("ETag", obj.httpEtag);
  headers.set("Accept-Ranges", "bytes");
  if (mutableMeta) {
    headers.set("Cache-Control", "no-cache, no-store, must-revalidate");
  } else if (!headers.has("Cache-Control")) {
    headers.set(
      "Cache-Control",
      parsed.kind === "deb" || parsed.kind === "pkg" || parsed.kind === "sig" || key.includes("/by-hash/")
        ? "public, max-age=31536000, immutable"
        : "public, max-age=300"
    );
  }

  // Conditional request not modified (R2 returns R2Object without body).
  if (!("body" in obj) || obj.body === null) {
    recordAnalytics(env, parsed, { method, status: 304, bytesSent: 0, cacheStatus: "NOT_MODIFIED", country });
    return new Response(null, { status: 304, headers });
  }

  let status = 200;
  let bytesSent = obj.size;
  if (hasRange && obj.range) {
    let start: number;
    let len: number;
    if ("suffix" in obj.range && typeof obj.range.suffix === "number") {
      len = Math.min(obj.size, Math.max(0, obj.range.suffix));
      start = Math.max(0, obj.size - len);
    } else if (
      ("offset" in obj.range && typeof obj.range.offset === "number") ||
      ("length" in obj.range && typeof obj.range.length === "number")
    ) {
      start = "offset" in obj.range && typeof obj.range.offset === "number" ? obj.range.offset : 0;
      len =
        "length" in obj.range && typeof obj.range.length === "number"
          ? Math.min(obj.range.length, Math.max(0, obj.size - start))
          : Math.max(0, obj.size - start);
    } else {
      start = 0;
      len = 0;
    }
    if (obj.size === 0 || start >= obj.size || len <= 0) {
      await obj.body.cancel();
      const errHeaders = securityHeaders(new Headers());
      errHeaders.set("Content-Range", `bytes */${obj.size}`);
      recordAnalytics(env, parsed, { method, status: 416, bytesSent: 0, cacheStatus: "RANGE_ERR", country });
      return new Response("Range Not Satisfiable\n", { status: 416, headers: errHeaders });
    }
    const end = start + len - 1;
    status = 206;
    bytesSent = len;
    headers.set("Content-Range", `bytes ${start}-${end}/${obj.size}`);
    headers.set("Content-Length", String(len));
  } else {
    headers.set("Content-Length", String(obj.size));
  }

  const response = new Response(obj.body, { status, headers });
  if (cache && status === 200 && !hasRange && !mutableMeta) {
    const cachePut = cache.put(cacheKey, response.clone());
    if (ctx) ctx.waitUntil(cachePut);
  }

  recordAnalytics(env, parsed, { method, status, bytesSent, cacheStatus: "MISS", country });
  return response;
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    return handleRequest(request, env, ctx);
  },
};
