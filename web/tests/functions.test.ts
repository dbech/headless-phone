import { describe, expect, it } from "vitest";
import {
  handleArchiveSha256,
  handleReleaseAsset,
  handleReleasesIndex,
  normalizeGitHubReleases,
} from "../functions/api/releases/_handlers";
import type { ReleasesResponse } from "../src/api/releases";
import { buildDeviceProfile } from "../scripts/sync-devices.mjs";
import { createInitialImageSelection, imageSelectionProblem } from "../src/types/image-selection";
import { sha256Hex } from "../src/crypto/sha256";
import { createMemoryCache } from "./helpers/test-fixtures";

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
      releases: Array<{
        tag: string;
        devices: Record<
          string,
          { bootBundle: { proxyUrl: string }; rootfsByDistro: Record<string, { proxyUrl: string } | null> }
        >;
      }>;
    };
    expect(body.releases).toHaveLength(1);
    expect(body.releases[0]!.devices.raven!.bootBundle.proxyUrl).toMatch(
      /^\/api\/releases\/v0\.1\.0\/headless-phone-boot-raven\.tar\.zst\?v=102-\d+$/
    );
    expect(body.releases[0]!.devices.pdx223!.bootBundle.proxyUrl).toMatch(
      /^\/api\/releases\/v0\.1\.0\/headless-phone-boot-pdx223\.tar\.zst\?v=104-\d+$/
    );
    expect(body.releases[0]!.devices.pdx223!.rootfsByDistro.debian!.proxyUrl).toMatch(
      /^\/api\/releases\/v0\.1\.0\/userdata-pdx223\.simg\.zst\?v=105-\d+$/
    );
    expect(body.releases[0]!.devices.pdx223!.rootfsByDistro.arch).toBeNull();
  });

  it("groups Arch and Debian images with the same boot bundle, source archives, and license documents", async () => {
    const names = [
      "headless-phone-boot-xun.tar.zst",
      "userdata-xun-arch.simg.zst",
      "userdata-xun.simg.zst",
      "SOURCES-AND-LICENSES-rootfs-xun-arch.txt",
      "e2fsprogs-source-xun.tar.zst",
      "rootfs-debian-source-xun.tar",
      "rootfs-arch-source-xun.tar",
      "rootfs-arch-source-xun-part01.tar",
    ];
    const assets = names.map((name, id) => ({
      name, id, size: 512, updated_at: "2026-12-01T00:00:00Z", browser_download_url: "https://example.org/" + name,
    }));
    const response = await handleReleasesIndex(new Request("https://installer.example/api/releases"), {}, {
      cache: null,
      fetchImpl: async () => Response.json([{ tag_name: "v1.0.0", assets }]),
    });
    const { releases } = await response.json() as ReleasesResponse;
    const devices = releases[0]!.devices;
    expect(Object.keys(devices)).toEqual(["xun"]);
    const bundle = devices.xun!;
    expect(bundle.bootBundle?.name).toBe(names[0]);
    expect(bundle.rootfsByDistro.arch?.name).toBe(names[1]);
    expect(bundle.rootfsByDistro.debian?.name).toBe(names[2]);
    expect(bundle.licenseDocs.map((a) => a.name)).toEqual([names[3]]);
    expect(bundle.sourceArchives.map((a) => a.name)).toEqual(names.slice(4));
    const device = buildDeviceProfile("xun", { SUPPORTED_DISTROS: "debian arch" });
    const selection = createInitialImageSelection();
    selection.selectedDistro = "arch";
    expect(imageSelectionProblem(selection, device, releases, false)).toBeNull();
    bundle.rootfsByDistro.arch = null;
    expect(imageSelectionProblem(selection, device, releases, false)).toMatch(/Arch Linux ARM/);
    selection.bootOnly = true;
    expect(imageSelectionProblem(selection, device, releases, false)).toBeNull();
  });

  it("attaches shared deduplicated rootfs-debian-source archives to Debian devices without creating phantom devices", async () => {
    const names = [
      "SHA256SUMS.txt",
      "headless-phone-boot-raven.tar.zst",
      "userdata-raven.simg.zst",
      "SOURCES-AND-LICENSES-rootfs-raven.txt",
      "kernel-source-raven.tar.zst",
      "headless-phone-boot-flame.tar.zst",
      "userdata-flame.simg.zst",
      "userdata-flame-arch.simg.zst",
      "SOURCES-AND-LICENSES-rootfs-flame.txt",
      "SOURCES-AND-LICENSES-rootfs-flame-arch.txt",
      "kernel-source-flame.tar.zst",
      "rootfs-arch-source-flame.tar",
      "headless-phone-boot-archonly.tar.zst",
      "userdata-archonly-arch.simg.zst",
      "SOURCES-AND-LICENSES-rootfs-archonly-arch.txt",
      "rootfs-arch-source-archonly.tar",
      "rootfs-debian-source.tar",
    ];
    const assets = names.map((name, id) => ({
      name,
      id: id + 1,
      size: 1024,
      updated_at: "2026-12-30T00:00:00Z",
      browser_download_url: "https://example.org/" + name,
    }));
    const response = await handleReleasesIndex(new Request("https://installer.example/api/releases"), {}, {
      cache: null,
      fetchImpl: async () => Response.json([{ tag_name: "v0.8.1", assets }]),
    });
    const { releases } = (await response.json()) as ReleasesResponse;
    const devices = releases[0]!.devices;
    expect(Object.keys(devices).sort()).toEqual(["archonly", "flame", "raven"]);
    expect(devices.raven!.sourceArchives.map((a) => a.name)).toEqual([
      "kernel-source-raven.tar.zst",
      "rootfs-debian-source.tar",
    ]);
    expect(devices.flame!.sourceArchives.map((a) => a.name)).toEqual([
      "kernel-source-flame.tar.zst",
      "rootfs-arch-source-flame.tar",
      "rootfs-debian-source.tar",
    ]);
    expect(devices.archonly!.sourceArchives.map((a) => a.name)).toEqual([
      "rootfs-arch-source-archonly.tar",
    ]);

    // Multi-part shared Debian source archives must attach to Debian devices and never create a "part01" device.
    const splitNames = [
      "headless-phone-boot-raven.tar.zst",
      "userdata-raven.simg.zst",
      "rootfs-debian-source-part01.tar",
      "rootfs-debian-source-part02.tar",
    ];
    const splitAssets = splitNames.map((name, id) => ({
      name,
      id: id + 100,
      size: 2048,
      updated_at: "2026-12-30T00:00:00Z",
      browser_download_url: "https://example.org/" + name,
    }));
    const splitResp = await handleReleasesIndex(new Request("https://installer.example/api/releases"), {}, {
      cache: null,
      fetchImpl: async () => Response.json([{ tag_name: "v0.9.0", assets: splitAssets }]),
    });
    const { releases: splitReleases } = (await splitResp.json()) as ReleasesResponse;
    expect(Object.keys(splitReleases[0]!.devices)).toEqual(["raven"]);
    expect(splitReleases[0]!.devices.raven!.sourceArchives.map((a) => a.name)).toEqual([
      "rootfs-debian-source-part01.tar",
      "rootfs-debian-source-part02.tar",
    ]);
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

    // HEAD /api/releases reads & populates edge cache (avoiding repeated GitHub API calls)
    let apiCalls = 0;
    const okApiFetch: typeof fetch = async () => {
      apiCalls += 1;
      return new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } });
    };
    const relCache = createMemoryCache();

    const head1 = await handleReleasesIndex(
      new Request("https://installer.example/api/releases", { method: "HEAD" }),
      {},
      { fetchImpl: okApiFetch, cache: relCache }
    );
    expect(head1.status).toBe(200);
    expect(await head1.text()).toBe("");
    expect(apiCalls).toBe(1);

    const head2 = await handleReleasesIndex(
      new Request("https://installer.example/api/releases", { method: "HEAD" }),
      {},
      { fetchImpl: okApiFetch, cache: relCache }
    );
    expect(head2.status).toBe(200);
    expect(await head2.text()).toBe("");
    expect(apiCalls).toBe(1);
  });

  it("resolves /api/archive-sha256/:ref via codeload.github.com and rejects mutable refs or bad redirects", async () => {
    // Reject branch names, path traversal, and non-GET/HEAD methods
    const badBranch = await handleArchiveSha256(
      new Request("https://installer.example/api/archive-sha256/master"),
      { ref: "master" },
      { cache: null }
    );
    expect(badBranch.status).toBe(400);

    const badPost = await handleArchiveSha256(
      new Request("https://installer.example/api/archive-sha256/v0.6.0", { method: "POST" }),
      { ref: "v0.6.0" },
      { cache: null }
    );
    expect(badPost.status).toBe(405);

    // Block redirect to non-codeload host
    const evilFetch: typeof fetch = async () =>
      new Response(null, { status: 302, headers: { Location: "https://evil.example/archive.tar.gz" } });
    const blocked = await handleArchiveSha256(
      new Request("https://installer.example/api/archive-sha256/v0.6.0"),
      { ref: "v0.6.0" },
      { fetchImpl: evilFetch, cache: null }
    );
    expect(blocked.status).toBe(502);

    // Valid tag and 40-char commit SHA each redirect github.com/archive/<ref>.tar.gz -> codeload.github.com
    const archiveBytes = new TextEncoder().encode("synthetic-tar-gz-payload-for-v0.6.0");
    const expectedDigest = sha256Hex(archiveBytes);
    const makeArchiveFetch = (expectedRef: string): typeof fetch => {
      const expectedGithubUrl = `https://github.com/dbech/headless-phone/archive/${expectedRef}.tar.gz`;
      const expectedCodeloadUrl = `https://codeload.github.com/dbech/headless-phone/tar.gz/${expectedRef}`;
      return async (input) => {
        const url = String(input);
        if (url === expectedGithubUrl) {
          return new Response(null, { status: 302, headers: { Location: expectedCodeloadUrl } });
        }
        expect(url).toBe(expectedCodeloadUrl);
        return new Response(archiveBytes, { status: 200, headers: { "Content-Type": "application/x-gzip" } });
      };
    };

    const okTag = await handleArchiveSha256(
      new Request("https://installer.example/api/archive-sha256/v0.6.0"),
      { ref: "v0.6.0" },
      { fetchImpl: makeArchiveFetch("v0.6.0"), cache: null }
    );
    expect(okTag.status).toBe(200);
    expect(okTag.headers.get("Cache-Control")).toContain("max-age=3600");
    expect(okTag.headers.get("X-Content-Type-Options")).toBe("nosniff");
    const body = (await okTag.json()) as { ref: string; sha256: string; bytes: number };
    expect(body.ref).toBe("v0.6.0");
    expect(body.sha256).toBe(expectedDigest);
    expect(body.bytes).toBe(archiveBytes.byteLength);

    // Valid 40-char commit SHA gets immutable cache header, constructs exact commit archive URL,
    // and HEAD uses & populates edge cache
    const commitSha = "a".repeat(40);
    let fetchCount = 0;
    const commitFetch = makeArchiveFetch(commitSha);
    const countingFetch: typeof fetch = async (input, init) => {
      fetchCount += 1;
      return commitFetch(input, init);
    };
    const fakeCache = createMemoryCache();

    const headMiss = await handleArchiveSha256(
      new Request(`https://installer.example/api/archive-sha256/${commitSha}`, { method: "HEAD" }),
      { ref: commitSha },
      { fetchImpl: countingFetch, cache: fakeCache }
    );
    expect(headMiss.status).toBe(200);
    expect(headMiss.headers.get("Cache-Control")).toContain("immutable");
    expect(await headMiss.text()).toBe("");
    const fetchesAfterFirst = fetchCount;

    const headHit = await handleArchiveSha256(
      new Request(`https://installer.example/api/archive-sha256/${commitSha}`, { method: "HEAD" }),
      { ref: commitSha },
      { fetchImpl: countingFetch, cache: fakeCache }
    );
    expect(headHit.status).toBe(200);
    expect(await headHit.text()).toBe("");
    expect(fetchCount).toBe(fetchesAfterFirst);

    const getHit = await handleArchiveSha256(
      new Request(`https://installer.example/api/archive-sha256/${commitSha}`, { method: "GET" }),
      { ref: commitSha },
      { fetchImpl: countingFetch, cache: fakeCache }
    );
    expect(getHit.status).toBe(200);
    expect(((await getHit.json()) as { sha256: string }).sha256).toBe(expectedDigest);
    expect(fetchCount).toBe(fetchesAfterFirst);

    // Block explicit redirect port and non-identity Content-Encoding
    const portFetch: typeof fetch = async () =>
      new Response(null, { status: 302, headers: { Location: "https://codeload.github.com:8443/dbech/headless-phone/tar.gz/v0.6.0" } });
    const badPort = await handleArchiveSha256(
      new Request("https://installer.example/api/archive-sha256/v0.6.0"),
      { ref: "v0.6.0" },
      { fetchImpl: portFetch, cache: null }
    );
    expect(badPort.status).toBe(502);

    const encodedFetch: typeof fetch = async () =>
      new Response(archiveBytes, { status: 200, headers: { "Content-Encoding": "gzip" } });
    const badEncoding = await handleArchiveSha256(
      new Request("https://installer.example/api/archive-sha256/v0.6.0"),
      { ref: "v0.6.0" },
      { fetchImpl: encodedFetch, cache: null }
    );
    expect(badEncoding.status).toBe(502);
  });

  it("normalizes decoupled base-rootfs + device-pkgs releases alongside legacy releases", () => {
    const normalized = normalizeGitHubReleases([
      {
        id: 2,
        tag_name: "v0.9.0",
        name: "headless-phone v0.9.0",
        draft: false,
        prerelease: false,
        published_at: "2026-12-30T00:00:00Z",
        html_url: "https://github.com/dbech/headless-phone/releases/tag/v0.9.0",
        target_commitish: "master",
        assets: [
          {
            id: 100,
            name: "SHA256SUMS.txt",
            size: 1024,
            updated_at: "2026-12-30T00:00:00Z",
            browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.9.0/SHA256SUMS.txt",
          },
          {
            id: 101,
            name: "base-rootfs-debian.simg.zst",
            size: 590_000_000,
            updated_at: "2026-12-30T00:00:00Z",
            browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.9.0/base-rootfs-debian.simg.zst",
          },
          {
            id: 102,
            name: "base-rootfs-arch.simg.zst",
            size: 780_000_000,
            updated_at: "2026-12-30T00:00:00Z",
            browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.9.0/base-rootfs-arch.simg.zst",
          },
          {
            id: 103,
            name: "headless-phone-boot-raven.tar.zst",
            size: 42_000_000,
            updated_at: "2026-12-30T00:00:00Z",
            browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.9.0/headless-phone-boot-raven.tar.zst",
          },
          {
            id: 104,
            name: "headless-phone-device-pkgs-raven-debian.tar",
            size: 48_000_000,
            updated_at: "2026-12-30T00:00:00Z",
            browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.9.0/headless-phone-device-pkgs-raven-debian.tar",
          },
          {
            id: 105,
            name: "headless-phone-device-pkgs-raven-arch.tar",
            size: 49_000_000,
            updated_at: "2026-12-30T00:00:00Z",
            browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.9.0/headless-phone-device-pkgs-raven-arch.tar",
          },
          {
            id: 106,
            name: "SOURCES-AND-LICENSES-rootfs-debian.txt",
            size: 12_000,
            updated_at: "2026-12-30T00:00:00Z",
            browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.9.0/SOURCES-AND-LICENSES-rootfs-debian.txt",
          },
          {
            id: 107,
            name: "rootfs-debian-source.tar",
            size: 1_200_000_000,
            updated_at: "2026-12-30T00:00:00Z",
            browser_download_url: "https://github.com/dbech/headless-phone/releases/download/v0.9.0/rootfs-debian-source.tar",
          },
        ],
      },
    ]);
    expect(normalized).toHaveLength(1);
    const rel = normalized[0]!;
    expect(rel.baseRootfs?.debian?.name).toBe("base-rootfs-debian.simg.zst");
    expect(rel.baseRootfs?.arch?.name).toBe("base-rootfs-arch.simg.zst");
    expect(rel.devices.raven?.devicePkgs?.debian?.name).toBe("headless-phone-device-pkgs-raven-debian.tar");
    expect(rel.devices.raven?.devicePkgs?.arch?.name).toBe("headless-phone-device-pkgs-raven-arch.tar");
    expect(rel.sharedLicenseDocs?.map((d) => d.name)).toEqual(["SOURCES-AND-LICENSES-rootfs-debian.txt"]);
    expect(rel.sharedSourceArchives?.map((s) => s.name)).toEqual(["rootfs-debian-source.tar"]);
  });
});
