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

function parseEntityTags(headerValue: string): string[] {
  return headerValue.match(/(?:W\/)?"[^"]*"/g) ?? [];
}

function etagMatchesStrong(headerValue: string, entityTag: string): boolean {
  const trimmed = headerValue.trim();
  if (trimmed === "*") return true;
  if (!entityTag || entityTag.startsWith("W/")) return false;
  return parseEntityTags(trimmed).some((tag) => !tag.startsWith("W/") && tag === entityTag);
}

function etagMatchesWeak(headerValue: string, entityTag: string): boolean {
  const trimmed = headerValue.trim();
  if (trimmed === "*") return true;
  if (!entityTag) return false;
  const normEntity = entityTag.replace(/^W\//, "");
  return parseEntityTags(trimmed).some((tag) => tag.replace(/^W\//, "") === normEntity);
}

type PreconditionResult = 412 | 304 | null;

function getLastModifiedMs(obj: R2Object, responseHeaders: Headers): number {
  if (obj.uploaded instanceof Date) {
    return obj.uploaded.getTime();
  }
  const lastModHeader = responseHeaders.get("Last-Modified");
  return lastModHeader ? Date.parse(lastModHeader) : Number.NaN;
}

/**
 * Evaluate RFC 9110 §13.2.2 preconditions for GET/HEAD against an existing R2 object.
 * Returns 412 (Precondition Failed), 304 (Not Modified), or null (proceed normally).
 */
function evaluatePreconditions(
  request: Request,
  obj: R2Object,
  responseHeaders: Headers
): PreconditionResult {
  // 1. If-Match -> 412 if strong match fails.
  const ifMatch = request.headers.get("If-Match");
  if (ifMatch !== null) {
    if (!etagMatchesStrong(ifMatch, obj.httpEtag)) {
      return 412;
    }
  } else {
    // 2. If-Unmodified-Since (evaluated only when If-Match is absent) -> 412 if modified after date.
    const ifUnmodifiedSince = request.headers.get("If-Unmodified-Since");
    if (ifUnmodifiedSince !== null) {
      const iusMs = Date.parse(ifUnmodifiedSince);
      if (Number.isFinite(iusMs)) {
        const uploadedMs = getLastModifiedMs(obj, responseHeaders);
        if (Number.isFinite(uploadedMs) && Math.floor(uploadedMs / 1000) > Math.floor(iusMs / 1000)) {
          return 412;
        }
      }
    }
  }

  // 3. If-None-Match -> 304 for GET/HEAD if weak match succeeds.
  const ifNoneMatch = request.headers.get("If-None-Match");
  if (ifNoneMatch !== null) {
    return etagMatchesWeak(ifNoneMatch, obj.httpEtag) ? 304 : null;
  }

  // 4. If-Modified-Since (evaluated only when If-None-Match is absent) -> 304 if not modified since date.
  const ifModifiedSince = request.headers.get("If-Modified-Since");
  if (ifModifiedSince !== null) {
    const imsMs = Date.parse(ifModifiedSince);
    if (Number.isFinite(imsMs)) {
      const uploadedMs = getLastModifiedMs(obj, responseHeaders);
      if (Number.isFinite(uploadedMs) && Math.floor(uploadedMs / 1000) <= Math.floor(imsMs / 1000)) {
        return 304;
      }
    }
  }

  return null;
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

  // Check Cloudflare edge Cache API for normal GET requests without Range or precondition headers.
  // Never edge-cache mutable signed metadata (e.g. .db + .db.sig, Release + Release.gpg)
  // so databases and detached signatures cannot skew across edge cache TTL boundaries.
  const hasRange = request.headers.has("Range");
  const hasPrecondition =
    request.headers.has("If-Match") ||
    request.headers.has("If-Unmodified-Since") ||
    request.headers.has("If-Modified-Since");
  const mutableMeta = isMutableSignedMetadata(parsed);
  const cache = typeof caches !== "undefined" ? (caches as CacheStorage & { default?: Cache }).default : undefined;
  const cacheKey = new Request(new URL(`/${key}`, url.origin).toString(), { method: "GET" });

  if (cache && method === "GET" && !hasRange && !hasPrecondition && !mutableMeta && !url.searchParams.has("cb")) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      const etag = cached.headers.get("ETag");
      const inm = request.headers.get("If-None-Match");
      if (etag && inm && etagMatchesWeak(inm, etag)) {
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
    headers.set("Accept-Ranges", "bytes");

    const precond = evaluatePreconditions(request, headObj, headers);
    if (precond === 412) {
      const precondHeaders = securityHeaders(new Headers());
      precondHeaders.set("ETag", headObj.httpEtag);
      recordAnalytics(env, parsed, { method, status: 412, bytesSent: 0, cacheStatus: "PRECONDITION_FAILED", country });
      return new Response(null, { status: 412, headers: precondHeaders });
    }
    if (precond === 304) {
      recordAnalytics(env, parsed, { method, status: 304, bytesSent: 0, cacheStatus: "NOT_MODIFIED", country });
      return new Response(null, { status: 304, headers });
    }

    headers.set("Content-Length", String(headObj.size));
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

  const buildObjectHeaders = (target: R2Object): Headers => {
    const h = securityHeaders(new Headers());
    target.writeHttpMetadata(h);
    h.set("ETag", target.httpEtag);
    h.set("Accept-Ranges", "bytes");
    if (mutableMeta) {
      h.set("Cache-Control", "no-cache, no-store, must-revalidate");
    } else if (!h.has("Cache-Control")) {
      h.set(
        "Cache-Control",
        parsed.kind === "deb" || parsed.kind === "pkg" || parsed.kind === "sig" || key.includes("/by-hash/")
          ? "public, max-age=31536000, immutable"
          : "public, max-age=300"
      );
    }
    return h;
  };

  let headers = buildObjectHeaders(obj);

  // Conditional request did not satisfy preconditions (R2 returns R2Object without body).
  // Distinguish 412 Precondition Failed (If-Match / If-Unmodified-Since) from 304 Not Modified
  // (If-None-Match / If-Modified-Since) per RFC 9110 §13.1.1-§13.1.4 & §13.2.2.
  let bodyObj: R2ObjectBody;
  if (!("body" in obj) || obj.body === null) {
    const precond = evaluatePreconditions(request, obj, headers);
    if (precond === 412) {
      const precondHeaders = securityHeaders(new Headers());
      precondHeaders.set("ETag", obj.httpEtag);
      recordAnalytics(env, parsed, { method, status: 412, bytesSent: 0, cacheStatus: "PRECONDITION_FAILED", country });
      return new Response("Precondition Failed\n", { status: 412, headers: precondHeaders });
    }
    if (precond === 304) {
      recordAnalytics(env, parsed, { method, status: 304, bytesSent: 0, cacheStatus: "NOT_MODIFIED", country });
      return new Response(null, { status: 304, headers });
    }
    // RFC 9110 HTTP-date has 1-second precision, whereas R2 evaluates If-Unmodified-Since at
    // millisecond precision. If our shared evaluator accepts a same-second If-Unmodified-Since
    // (matching HEAD 200), retry guarded by the observed object's etag and re-verify version
    // and preconditions on the returned object (conservatively returning 412 if a concurrent
    // write changed the R2 version, even with an identical ETag within the same second).
    const canRetrySubsecIus =
      request.headers.has("If-Unmodified-Since") &&
      !request.headers.has("If-Match") &&
      Number.isFinite(getLastModifiedMs(obj, headers)) &&
      Boolean(obj.etag || obj.httpEtag);
    if (canRetrySubsecIus) {
      const retryEtag = obj.etag || obj.httpEtag.replace(/^W\//, "").replace(/^"|"$/g, "");
      let retryObj: R2Object | R2ObjectBody | null;
      try {
        retryObj = await env.REPO_BUCKET.get(key, {
          onlyIf: { etagMatches: retryEtag },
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
      if (!retryObj) {
        recordAnalytics(env, parsed, { method, status: 404, bytesSent: 0, cacheStatus: "NOT_FOUND", country });
        return new Response("Not Found\n", { status: 404, headers: securityHeaders(new Headers()) });
      }
      if ("body" in retryObj && retryObj.body !== null) {
        const retryHeaders = buildObjectHeaders(retryObj);
        const versionChanged = Boolean(obj.version && retryObj.version && retryObj.version !== obj.version);
        const retryPrecond = evaluatePreconditions(request, retryObj, retryHeaders);
        if (versionChanged || retryPrecond === 412) {
          await retryObj.body.cancel();
          const precondHeaders = securityHeaders(new Headers());
          precondHeaders.set("ETag", retryObj.httpEtag);
          recordAnalytics(env, parsed, { method, status: 412, bytesSent: 0, cacheStatus: "PRECONDITION_FAILED", country });
          return new Response("Precondition Failed\n", { status: 412, headers: precondHeaders });
        }
        if (retryPrecond === 304) {
          await retryObj.body.cancel();
          recordAnalytics(env, parsed, { method, status: 304, bytesSent: 0, cacheStatus: "NOT_MODIFIED", country });
          return new Response(null, { status: 304, headers: retryHeaders });
        }
        headers = retryHeaders;
        bodyObj = retryObj;
      } else {
        const precondHeaders = securityHeaders(new Headers());
        precondHeaders.set("ETag", retryObj.httpEtag);
        recordAnalytics(env, parsed, { method, status: 412, bytesSent: 0, cacheStatus: "PRECONDITION_FAILED", country });
        return new Response("Precondition Failed\n", { status: 412, headers: precondHeaders });
      }
    } else {
      // Bodyless response with no confirmed 304 (e.g. missing upload timestamp): fail closed as 412.
      const precondHeaders = securityHeaders(new Headers());
      precondHeaders.set("ETag", obj.httpEtag);
      recordAnalytics(env, parsed, { method, status: 412, bytesSent: 0, cacheStatus: "PRECONDITION_FAILED", country });
      return new Response("Precondition Failed\n", { status: 412, headers: precondHeaders });
    }
  } else {
    bodyObj = obj;
  }

  let status = 200;
  let bytesSent = bodyObj.size;
  if (hasRange && bodyObj.range) {
    let start: number;
    let len: number;
    if ("suffix" in bodyObj.range && typeof bodyObj.range.suffix === "number") {
      len = Math.min(bodyObj.size, Math.max(0, bodyObj.range.suffix));
      start = Math.max(0, bodyObj.size - len);
    } else if (
      ("offset" in bodyObj.range && typeof bodyObj.range.offset === "number") ||
      ("length" in bodyObj.range && typeof bodyObj.range.length === "number")
    ) {
      start = "offset" in bodyObj.range && typeof bodyObj.range.offset === "number" ? bodyObj.range.offset : 0;
      len =
        "length" in bodyObj.range && typeof bodyObj.range.length === "number"
          ? Math.min(bodyObj.range.length, Math.max(0, bodyObj.size - start))
          : Math.max(0, bodyObj.size - start);
    } else {
      start = 0;
      len = 0;
    }
    if (bodyObj.size === 0 || start >= bodyObj.size || len <= 0) {
      await bodyObj.body.cancel();
      const errHeaders = securityHeaders(new Headers());
      errHeaders.set("Content-Range", `bytes */${bodyObj.size}`);
      recordAnalytics(env, parsed, { method, status: 416, bytesSent: 0, cacheStatus: "RANGE_ERR", country });
      return new Response("Range Not Satisfiable\n", { status: 416, headers: errHeaders });
    }
    const end = start + len - 1;
    status = 206;
    bytesSent = len;
    headers.set("Content-Range", `bytes ${start}-${end}/${bodyObj.size}`);
    headers.set("Content-Length", String(len));
  } else {
    headers.set("Content-Length", String(bodyObj.size));
  }

  const response = new Response(bodyObj.body, { status, headers });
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
