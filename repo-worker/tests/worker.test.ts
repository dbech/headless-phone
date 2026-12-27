import { describe, expect, it, vi } from "vitest";
import {
  classifyRepoKey,
  handleRequest,
  inferDeviceFromPackage,
  isMutableSignedMetadata,
  normalizeRepoKey,
  type Env,
} from "../src/index";

function makeFakeR2(files: Record<string, { body: Uint8Array; contentType?: string; cacheControl?: string; etag?: string }>): R2Bucket {
  return {
    async head(key: string) {
      const f = files[key];
      if (!f) return null;
      return {
        key,
        size: f.body.byteLength,
        httpEtag: f.etag ?? `"etag-${key}"`,
        writeHttpMetadata(headers: Headers) {
          if (f.contentType) headers.set("Content-Type", f.contentType);
          if (f.cacheControl) headers.set("Cache-Control", f.cacheControl);
        },
      } as unknown as R2Object;
    },
    async get(key: string, opts?: R2GetOptions) {
      const f = files[key];
      if (!f) return null;
      const etag = f.etag ?? `"etag-${key}"`;
      const onlyIf = opts?.onlyIf as Headers | undefined;
      if (onlyIf && typeof onlyIf.get === "function" && onlyIf.get("If-None-Match") === etag) {
        return {
          key,
          size: f.body.byteLength,
          httpEtag: etag,
          writeHttpMetadata(headers: Headers) {
            if (f.contentType) headers.set("Content-Type", f.contentType);
            if (f.cacheControl) headers.set("Cache-Control", f.cacheControl);
          },
        } as unknown as R2Object;
      }
      return {
        key,
        size: f.body.byteLength,
        httpEtag: etag,
        body: new ReadableStream({
          start(controller) {
            controller.enqueue(f.body);
            controller.close();
          },
        }),
        writeHttpMetadata(headers: Headers) {
          if (f.contentType) headers.set("Content-Type", f.contentType);
          if (f.cacheControl) headers.set("Cache-Control", f.cacheControl);
        },
      } as unknown as R2ObjectBody;
    },
  } as unknown as R2Bucket;
}

describe("repo-worker path parsing and analytics", () => {
  it("normalizes directory paths and rejects traversal", () => {
    expect(normalizeRepoKey("/")).toBe("index.html");
    expect(normalizeRepoKey("/apt")).toBe("apt/index.html");
    expect(normalizeRepoKey("/apt/")).toBe("apt/index.html");
    expect(normalizeRepoKey("/pacman")).toBe("pacman/index.html");
    expect(normalizeRepoKey("/apt/dists/trixie/InRelease")).toBe("apt/dists/trixie/InRelease");
    expect(normalizeRepoKey("/apt/../secret")).toBeNull();
    expect(normalizeRepoKey("/apt/%2e%2e/secret")).toBeNull();
    expect(normalizeRepoKey("/apt/bad\x00path")).toBeNull();
  });

  it("classifies Debian .deb and Arch .pkg.tar.zst package downloads accurately", () => {
    const deb = classifyRepoKey("apt/pool/main/h/headless-phone-kernel-raven/headless-phone-kernel-raven-6.1.145_0.7.0_arm64.deb");
    expect(deb.repo).toBe("apt");
    expect(deb.kind).toBe("deb");
    expect(deb.pkg).toBe("headless-phone-kernel-raven-6.1.145");
    expect(deb.version).toBe("0.7.0");
    expect(deb.device).toBe("raven");
    expect(deb.arch).toBe("arm64");

    const pac = classifyRepoKey("pacman/aarch64/headless-btop-1.4.8-1-aarch64.pkg.tar.zst");
    expect(pac.repo).toBe("pacman");
    expect(pac.kind).toBe("pkg");
    expect(pac.pkg).toBe("headless-btop");
    expect(pac.version).toBe("1.4.8-1");
    expect(pac.device).toBe("common");
    expect(pac.arch).toBe("aarch64");

    const pacSys = classifyRepoKey("pacman/aarch64/headless-phone-system-0.7.0-1-any.pkg.tar.zst");
    expect(pacSys.repo).toBe("pacman");
    expect(pacSys.kind).toBe("pkg");
    expect(pacSys.pkg).toBe("headless-phone-system");
    expect(pacSys.version).toBe("0.7.0-1");
    expect(pacSys.device).toBe("common");
    expect(pacSys.arch).toBe("any");

    const pacKern = classifyRepoKey("pacman/aarch64/headless-phone-kernel-flame-7.3.8-headless-0.7.0-1-aarch64.pkg.tar.zst");
    expect(pacKern.repo).toBe("pacman");
    expect(pacKern.kind).toBe("pkg");
    expect(pacKern.pkg).toBe("headless-phone-kernel-flame-7.3.8-headless");
    expect(pacKern.version).toBe("0.7.0-1");
    expect(pacKern.device).toBe("flame");
    expect(pacKern.arch).toBe("aarch64");

    expect(inferDeviceFromPackage("headless-phone-device-pdx223")).toBe("pdx223");
    expect(inferDeviceFromPackage("headless-phone-system")).toBe("common");
  });

  it("serves R2 objects and records privacy-preserving Analytics Engine data points", async () => {
    const payload = new TextEncoder().encode("synthetic-deb-bytes");
    const writeDataPoint = vi.fn();
    const env: Env = {
      REPO_BUCKET: makeFakeR2({
        "apt/pool/main/b/btop/btop_1.4.8-1+headless5_arm64.deb": {
          body: payload,
          contentType: "application/vnd.debian.binary-package",
          cacheControl: "public, max-age=31536000, immutable",
        },
      }),
      REPO_ANALYTICS: { writeDataPoint } as unknown as AnalyticsEngineDataset,
    };

    const req = new Request(
      "https://repo.headless-phone.funnyhat.club/apt/pool/main/b/btop/btop_1.4.8-1+headless5_arm64.deb"
    );
    const res = await handleRequest(req, env);
    expect(res.status).toBe(200);
    expect(await res.text()).toBe("synthetic-deb-bytes");
    expect(res.headers.get("Cache-Control")).toContain("immutable");
    expect(writeDataPoint).toHaveBeenCalledTimes(1);
    const dp = writeDataPoint.mock.calls[0][0];
    expect(dp.blobs).toHaveLength(9);
    expect(dp.blobs.slice(0, 8)).toEqual([
      "apt",
      "deb",
      "btop",
      "1.4.8-1+headless5",
      "common",
      "arm64",
      "GET",
      "MISS",
    ]);
    expect(dp.doubles).toEqual([200, payload.byteLength]);
    expect(dp.indexes).toEqual(["apt"]);
  });

  it("handles 304 Not Modified, HEAD, 404, and 405 cleanly", async () => {
    const payload = new TextEncoder().encode("inrelease-body");
    const writeDataPoint = vi.fn();
    const env: Env = {
      REPO_BUCKET: makeFakeR2({
        "apt/dists/trixie/InRelease": { body: payload, etag: '"abc123"' },
      }),
      REPO_ANALYTICS: { writeDataPoint } as unknown as AnalyticsEngineDataset,
    };

    const notMod = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/apt/dists/trixie/InRelease", {
        headers: { "If-None-Match": '"abc123"' },
      }),
      env
    );
    expect(notMod.status).toBe(304);

    const headRes = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/apt/dists/trixie/InRelease", { method: "HEAD" }),
      env
    );
    expect(headRes.status).toBe(200);
    expect(headRes.headers.get("Content-Length")).toBe(String(payload.byteLength));

    const notFound = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/pacman/aarch64/person@example.org-1-1-aarch64.pkg.tar.zst"),
      env
    );
    expect(notFound.status).toBe(404);
    const nfDp = writeDataPoint.mock.calls[writeDataPoint.mock.calls.length - 1][0];
    // Package-shaped 404 probes MUST NOT record arbitrary identifiers in blob3..blob6.
    expect(nfDp.blobs.slice(0, 8)).toEqual(["pacman", "pkg", "", "", "", "", "GET", "NOT_FOUND"]);

    const badMethod = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/apt/dists/trixie/InRelease", { method: "POST" }),
      env
    );
    expect(badMethod.status).toBe(405);
  });

  it("returns 200 (not 206) on non-Range GET even if R2 reports obj.range, and 206 only when Range header is present", async () => {
    const payload = new TextEncoder().encode("0123456789abcdef");
    const bucket = {
      async head() {
        return null;
      },
      async get(_key: string, opts?: R2GetOptions) {
        const hasRangeOpt = Boolean(opts && "range" in opts && opts.range);
        return {
          body: new ReadableStream({
            start(c) {
              c.enqueue(hasRangeOpt ? payload.slice(0, 4) : payload);
              c.close();
            },
          }),
          size: payload.byteLength,
          httpEtag: '"r2etag"',
          // Real Cloudflare R2 runtime populates obj.range whenever range is passed
          range: hasRangeOpt ? { offset: 0, length: 4 } : { offset: 0, length: payload.byteLength },
          writeHttpMetadata(h: Headers) {
            h.set("Content-Type", "application/octet-stream");
          },
        };
      },
    } as unknown as R2Bucket;

    const env: Env = { REPO_BUCKET: bucket };
    const fullRes = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/index.html"),
      env
    );
    expect(fullRes.status).toBe(200);
    expect(fullRes.headers.get("Content-Range")).toBeNull();
    expect(fullRes.headers.get("Content-Length")).toBe(String(payload.byteLength));

    const rangeRes = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/index.html", {
        headers: { Range: "bytes=0-3" },
      }),
      env
    );
    expect(rangeRes.status).toBe(206);
    expect(rangeRes.headers.get("Content-Range")).toBe(`bytes 0-3/${payload.byteLength}`);
    expect(rangeRes.headers.get("Content-Length")).toBe("4");
  });

  it("handles suffix ranges, open-ended offset ranges, 416 unsatisfiable ranges, and bypasses edge cache for mutable signed metadata", async () => {
    const payload = new TextEncoder().encode("0123456789");
    let nextRange: R2Range | undefined;
    const bucket = {
      async head() {
        return null;
      },
      async get(_key: string) {
        return {
          body: new ReadableStream({
            start(c) {
              c.enqueue(payload.slice(0, 4));
              c.close();
            },
          }),
          size: payload.byteLength,
          httpEtag: '"r2"',
          range: nextRange,
          writeHttpMetadata(h: Headers) {
            h.set("Cache-Control", "public, max-age=60, must-revalidate");
          },
        };
      },
    } as unknown as R2Bucket;

    const env: Env = { REPO_BUCKET: bucket };

    // Suffix range bytes=-4 -> bytes 6-9/10
    nextRange = { suffix: 4 };
    const sufRes = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/apt/pool/main/b/btop/btop_1.0_arm64.deb", {
        headers: { Range: "bytes=-4" },
      }),
      env
    );
    expect(sufRes.status).toBe(206);
    expect(sufRes.headers.get("Content-Range")).toBe("bytes 6-9/10");
    expect(sufRes.headers.get("Content-Length")).toBe("4");

    // Offset-only range (no length property) -> bytes 4-9/10
    nextRange = { offset: 4 };
    const openRes = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/apt/pool/main/b/btop/btop_1.0_arm64.deb", {
        headers: { Range: "bytes=4-" },
      }),
      env
    );
    expect(openRes.status).toBe(206);
    expect(openRes.headers.get("Content-Range")).toBe("bytes 4-9/10");
    expect(openRes.headers.get("Content-Length")).toBe("6");

    // Length-only range (offset omitted) -> bytes 0-3/10
    nextRange = { length: 4 };
    const lenOnlyRes = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/apt/pool/main/b/btop/btop_1.0_arm64.deb", {
        headers: { Range: "bytes=0-3" },
      }),
      env
    );
    expect(lenOnlyRes.status).toBe(206);
    expect(lenOnlyRes.headers.get("Content-Range")).toBe("bytes 0-3/10");
    expect(lenOnlyRes.headers.get("Content-Length")).toBe("4");

    // Unsatisfiable range -> 416
    nextRange = { offset: 50, length: 0 };
    const unsatRes = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/apt/pool/main/b/btop/btop_1.0_arm64.deb", {
        headers: { Range: "bytes=50-" },
      }),
      env
    );
    expect(unsatRes.status).toBe(416);
    expect(unsatRes.headers.get("Content-Range")).toBe("bytes */10");

    // Mutable signed metadata must never be edge-cached; immutable pkg sigs & by-hash remain cacheable
    expect(isMutableSignedMetadata(classifyRepoKey("pacman/aarch64/headless-phone.db"))).toBe(true);
    expect(isMutableSignedMetadata(classifyRepoKey("pacman/aarch64/headless-phone.db.sig"))).toBe(true);
    expect(isMutableSignedMetadata(classifyRepoKey("apt/dists/trixie/InRelease"))).toBe(true);
    expect(isMutableSignedMetadata(classifyRepoKey("apt/dists/trixie/Release.gpg"))).toBe(true);
    expect(isMutableSignedMetadata(classifyRepoKey("pacman/aarch64/headless-btop-1.4.8-1-aarch64.pkg.tar.zst.sig"))).toBe(false);
    expect(isMutableSignedMetadata(classifyRepoKey("apt/dists/trixie/main/binary-arm64/by-hash/SHA256/deadbeef"))).toBe(false);

    nextRange = undefined;
    const dbRes = await handleRequest(
      new Request("https://repo.headless-phone.funnyhat.club/pacman/aarch64/headless-phone.db"),
      env
    );
    expect(dbRes.status).toBe(200);
    expect(dbRes.headers.get("Cache-Control")).toBe("no-cache, no-store, must-revalidate");
  });
});
