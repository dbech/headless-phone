/**
 * Shared constants, validation regexes, redirect verification, and security headers
 * for Cloudflare Pages Functions under /api/releases/*.
 */

export const GITHUB_OWNER = "dbech";
export const GITHUB_REPO = "headless-phone";
export const USER_AGENT = "headless-phone-web-installer/0.1";

export const TAG_RE = /^v[0-9A-Za-z._-]{1,63}$/;
export const COMMIT_SHA_RE = /^[0-9a-f]{40}$/;
export const ARCHIVE_REF_RE = /^(?:v[0-9A-Za-z._-]{1,63}|[0-9a-f]{40})$/;
export const ASSET_RE =
  /^(?:headless-phone-boot-[a-z0-9_-]+\.tar\.zst|userdata-[a-z0-9_-]+\.simg\.zst|SHA256SUMS\.txt|SOURCES-AND-LICENSES-[a-z0-9_-]+\.txt)$/;
export const CACHE_BUST_RE = /^[0-9]{1,20}-[0-9]{1,15}$/;

export const ALLOWED_REDIRECT_HOSTS: ReadonlySet<string> = new Set([
  "github.com",
  "objects.githubusercontent.com",
  "release-assets.githubusercontent.com",
]);

export const ALLOWED_ARCHIVE_REDIRECT_HOSTS: ReadonlySet<string> = new Set([
  "github.com",
  "codeload.github.com",
]);

export const MAX_REDIRECT_HOPS = 3;

export interface PagesEnv {
  /** Optional GitHub PAT for higher api.github.com rate limits; NEVER sent to download hosts. */
  GITHUB_TOKEN?: string;
}

/**
 * Pages _headers only covers static assets, NOT Functions responses.
 * Apply strict defense-in-depth security headers directly on every Function response.
 */
export function applyFunctionSecurityHeaders(headers: Headers): Headers {
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "no-referrer");
  headers.set("Cross-Origin-Resource-Policy", "same-origin");
  headers.set("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'");
  return headers;
}

export function jsonError(status: number, message: string): Response {
  const headers = applyFunctionSecurityHeaders(
    new Headers({
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    })
  );
  return new Response(JSON.stringify({ error: message }), { status, headers });
}

export function assertAllowedRedirectUrl(
  rawUrl: string,
  baseUrl: string,
  allowedHosts: ReadonlySet<string> = ALLOWED_REDIRECT_HOSTS
): URL {
  let resolved: URL;
  try {
    resolved = new URL(rawUrl, baseUrl);
  } catch {
    throw new Error(`Invalid redirect URL: ${rawUrl}`);
  }
  if (resolved.protocol !== "https:") {
    throw new Error(`Blocked non-HTTPS redirect target: ${resolved.protocol}`);
  }
  if (resolved.username || resolved.password) {
    throw new Error("Blocked redirect URL containing userinfo credentials");
  }
  if (resolved.port) {
    throw new Error(`Blocked redirect URL with explicit port: ${resolved.port}`);
  }
  if (!allowedHosts.has(resolved.hostname.toLowerCase())) {
    throw new Error(`Blocked redirect to non-allowlisted host: ${resolved.hostname}`);
  }
  return resolved;
}

/**
 * Follow up to MAX_REDIRECT_HOPS redirects manually, enforcing HTTPS and exact host allowlist
 * on every hop and never forwarding cookies or authorization tokens.
 */
export async function fetchWithValidatedRedirects(
  initialUrl: string,
  options: {
    method: "GET" | "HEAD";
    fetchImpl?: typeof fetch;
    allowedHosts?: ReadonlySet<string>;
    acceptEncoding?: string;
  }
): Promise<Response> {
  const doFetch = options.fetchImpl ?? fetch;
  const hosts = options.allowedHosts ?? ALLOWED_REDIRECT_HOSTS;
  let currentUrl = assertAllowedRedirectUrl(initialUrl, initialUrl, hosts).toString();

  for (let hop = 0; hop <= MAX_REDIRECT_HOPS; hop += 1) {
    const reqHeaders: Record<string, string> = {
      "User-Agent": USER_AGENT,
      Accept: "application/octet-stream, text/plain;q=0.9, */*;q=0.1",
    };
    if (options.acceptEncoding) {
      reqHeaders["Accept-Encoding"] = options.acceptEncoding;
    }
    const resp = await doFetch(currentUrl, {
      method: options.method,
      redirect: "manual",
      headers: reqHeaders,
    });

    if (resp.status >= 300 && resp.status < 400) {
      const location = resp.headers.get("Location");
      if (!location) {
        throw new Error(`Upstream returned ${resp.status} without Location header`);
      }
      if (hop === MAX_REDIRECT_HOPS) {
        throw new Error(`Exceeded maximum redirect hops (${MAX_REDIRECT_HOPS})`);
      }
      // Drain/cancel redirect body before following next hop
      await resp.body?.cancel().catch(() => undefined);
      currentUrl = assertAllowedRedirectUrl(location, currentUrl, hosts).toString();
      continue;
    }

    return resp;
  }

  throw new Error(`Exceeded maximum redirect hops (${MAX_REDIRECT_HOPS})`);
}
