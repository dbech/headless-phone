import { describe, expect, it } from "vitest";
import { handleReleaseAsset, handleReleasesIndex } from "../functions/api/releases/_handlers";

describe("Cloudflare Pages Functions: /api/releases & /api/releases/:tag/:asset", () => {
  it("normalizes GitHub releases, uses GITHUB_TOKEN only for metadata, and sets security headers", async () => {
    const seenHeaders: Headers[] = [];
    const mockFetch: typeof fetch = async (input, init) => {
      seenHeaders.push(new Headers(init?.headers));
      expect(String(input)).toBe("https://api.github.com/repos/dbech/headless-phone/releases?per_page=15");
      return new Response(
        JSON.stringify([
          {
            id: 1,
            tag_name: "v0.1.0",
            name: "headless-phone v0.1.0",
            draft: false,
            prerelease: false,
            published_at: "2026-12-03T18:12:27Z",
            html_url: "https://github.com/dbech/headless-phone/releases/tag/v0.1.0",
            target_commitish: "master",
            assets: [
              {
                id: 101,
                name: "SHA256SUMS.txt",
                size: 682,
                updated_at: "2026-12-03T18:12:27Z",
                browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.1.0/SHA256SUMS.txt",
              },
              {
                id: 102,
                name: "headless-phone-boot-raven.tar.zst",
                size: 34256257,
                updated_at: "2026-12-03T18:12:27Z",
                browser_download_url:
                  "https://github.com/dbech/headless-phone/releases/download/v0.1.0/headless-phone-boot-raven.tar.zst",
              },
              {
                id: 103,
                name: "userdata-raven.simg.zst",
                size: 232103288,
                updated_at: "2026-12-03T18:12:27Z",
                browser_download_url:
                  "https://github.com/dbech/headless-phone/releases/download/v0.1.0/userdata-raven.simg.zst",
              },
              {
                id: 104,
                name: "headless-phone-boot-pdx223.tar.zst",
                size: 45123456,
                updated_at: "2026-12-03T18:12:27Z",
                browser_download_url:
                  "https://github.com/dbech/headless-phone/releases/download/v0.1.0/headless-phone-boot-pdx223.tar.zst",
              },
              {
                id: 105,
                name: "userdata-pdx223.simg.zst",
                size: 245000000,
                updated_at: "2026-12-03T18:12:27Z",
                browser_download_url:
                  "https://github.com/dbech/headless-phone/releases/download/v0.1.0/userdata-pdx223.simg.zst",
              },
            ],
          },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    };

    const resp = await handleReleasesIndex(
      new Request("https://installer.example/api/releases", { method: "GET" }),
      { GITHUB_TOKEN: "ghp_secret_metadata_only" },
      { fetchImpl: mockFetch, cache: null }
    );

    expect(resp.status).toBe(200);
    expect(seenHeaders[0]!.get("Authorization")).toBe("Bearer ghp_secret_metadata_only");
    expect(resp.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(resp.headers.get("Content-Security-Policy")).toContain("default-src 'none'");

    const body = (await resp.json()) as {
      releases: Array<{ tag: string; devices: Record<string, { bootBundle: { proxyUrl: string }; rootfs: { proxyUrl: string } }> }>;
    };
    expect(body.releases).toHaveLength(1);
    expect(body.releases[0]!.devices.raven!.bootBundle.proxyUrl).toMatch(
      /^\/api\/releases\/v0\.1\.0\/headless-phone-boot-raven\.tar\.zst\?v=102-\d+$/
    );
    expect(body.releases[0]!.devices.pdx223!.bootBundle.proxyUrl).toMatch(
      /^\/api\/releases\/v0\.1\.0\/headless-phone-boot-pdx223\.tar\.zst\?v=104-\d+$/
    );
    expect(body.releases[0]!.devices.pdx223!.rootfs.proxyUrl).toMatch(
      /^\/api\/releases\/v0\.1\.0\/userdata-pdx223\.simg\.zst\?v=105-\d+$/
    );
  });

  it("rejects non-allowlisted assets, invalid tags, path traversal, and non-GET/HEAD methods", async () => {
    const rPost = await handleReleaseAsset(
      new Request("https://installer.example/api/releases/v0.1.0/SHA256SUMS.txt", { method: "POST" }),
      { tag: "v0.1.0", asset: "SHA256SUMS.txt" }
    );
    expect(rPost.status).toBe(405);

    const rBadTag = await handleReleaseAsset(
      new Request("https://installer.example/api/releases/..%2F..%2Fevil/SHA256SUMS.txt"),
      { tag: "../../evil", asset: "SHA256SUMS.txt" }
    );
    expect(rBadTag.status).toBe(400);

    const rBadAsset = await handleReleaseAsset(
      new Request("https://installer.example/api/releases/v0.1.0/secrets.env"),
      { tag: "v0.1.0", asset: "secrets.env" }
    );
    expect(rBadAsset.status).toBe(400);

    const rBadQuery = await handleReleaseAsset(
      new Request("https://installer.example/api/releases/v0.1.0/SHA256SUMS.txt?v=../../bad"),
      { tag: "v0.1.0", asset: "SHA256SUMS.txt" }
    );
    expect(rBadQuery.status).toBe(400);
  });

  it("validates redirect hops strictly and blocks redirects to non-GitHub hosts or HTTP", async () => {
    const evilFetch: typeof fetch = async () =>
      new Response(null, {
        status: 302,
        headers: { Location: "https://evil.example.com/payload.bin" },
      });

    const blocked = await handleReleaseAsset(
      new Request("https://installer.example/api/releases/v0.1.0/SHA256SUMS.txt"),
      { tag: "v0.1.0", asset: "SHA256SUMS.txt" },
      { fetchImpl: evilFetch }
    );
    expect(blocked.status).toBe(502);
    const errJson = (await blocked.json()) as { error: string };
    expect(errJson.error).toContain("non-allowlisted host");

    // Allowlisted hop to release-assets.githubusercontent.com succeeds with no auth headers forwarded
    const calls: Array<{ url: string; auth: string | null; method: string }> = [];
    const goodFetch: typeof fetch = async (input, init) => {
      const url = String(input);
      calls.push({
        url,
        auth: new Headers(init?.headers).get("Authorization"),
        method: init?.method ?? "GET",
      });
      if (url.startsWith("https://github.com/")) {
        return new Response(null, {
          status: 302,
          headers: {
            Location: "https://release-assets.githubusercontent.com/asset/12345",
          },
        });
      }
      return new Response(init?.method === "HEAD" ? null : "abc123  SHA256SUMS.txt\n", {
        status: 200,
        headers: { "Content-Length": "23", ETag: '"etag-1"' },
      });
    };

    const headResp = await handleReleaseAsset(
      new Request("https://installer.example/api/releases/v0.1.0/SHA256SUMS.txt", {
        method: "HEAD",
        headers: { Authorization: "Bearer client-should-be-stripped", Cookie: "a=b" },
      }),
      { tag: "v0.1.0", asset: "SHA256SUMS.txt" },
      { fetchImpl: goodFetch }
    );
    expect(headResp.status).toBe(200);
    expect(headResp.headers.get("Content-Length")).toBe("23");
    expect(headResp.headers.get("Accept-Ranges")).toBe("none");
    expect(headResp.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(calls.every((c) => c.auth === null)).toBe(true);

    const getResp = await handleReleaseAsset(
      new Request("https://installer.example/api/releases/v0.1.0/SHA256SUMS.txt", { method: "GET" }),
      { tag: "v0.1.0", asset: "SHA256SUMS.txt" },
      { fetchImpl: goodFetch, useFixedLengthStream: false }
    );
    expect(getResp.status).toBe(200);
    expect(getResp.headers.get("Cache-Control")).toBe("no-store");
    expect(await getResp.text()).toBe("abc123  SHA256SUMS.txt\n");
  });

  it("refuses redirects on authenticated /api/releases metadata fetch so GITHUB_TOKEN is never leaked", async () => {
    const redirectFetch: typeof fetch = async (_url, init) => {
      expect(init?.redirect).toBe("manual");
      return new Response(null, { status: 302, headers: { Location: "https://other.example/leak" } });
    };
    const resp = await handleReleasesIndex(
      new Request("https://installer.example/api/releases", { method: "GET" }),
      { GITHUB_TOKEN: "ghp_secret" },
      { fetchImpl: redirectFetch, cache: null }
    );
    expect(resp.status).toBe(502);
  });
});
