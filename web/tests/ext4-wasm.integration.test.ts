import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { createDefaultConfig } from "../src/config/schema";
import { buildNoCloudSeed } from "../src/config/seed";
import {
  BLOCK_SIZE,
  MemoryBackingStore,
  SparseBlockStore,
  ingestRawExt4Chunks,
} from "../src/storage/sparse-store";
import { assertRootfsDistro, Ext4SeedWasm } from "../src/wasm/ext4-seed";
import { ZstdStreamDecoder } from "../src/wasm/zstd-stream";

const EXT4_WASM_PATH = path.resolve(__dirname, "../src/wasm/ext4-seed.wasm");
const ZSTD_WASM_PATH = path.resolve(__dirname, "../src/wasm/zstd-stream.wasm");

const IS_WIN = process.platform === "win32";

function runLinuxTool(tool: string, args: string[]): { status: number; stdout: string; stderr: string } {
  const res = IS_WIN
    ? spawnSync("wsl", [tool, ...args], { encoding: "utf8" })
    : spawnSync(tool, args, { encoding: "utf8" });
  return {
    status: res.status ?? 1,
    stdout: res.stdout ?? "",
    stderr: res.stderr ?? "",
  };
}

function toToolPath(p: string): string {
  if (!IS_WIN) return p;
  return execFileSync("wsl", ["wslpath", "-a", p.replace(/\\/g, "/")], { encoding: "utf8" }).trim();
}

function hasE2fsTools(): boolean {
  const chk = IS_WIN
    ? spawnSync("wsl", ["sh", "-c", "command -v mkfs.ext4 && command -v e2fsck && command -v debugfs"], {
        encoding: "utf8",
      })
    : spawnSync("sh", ["-c", "command -v mkfs.ext4 && command -v e2fsck && command -v debugfs"], {
        encoding: "utf8",
      });
  return chk.status === 0;
}

function writeStoreToRawFile(store: SparseBlockStore, outPath: string): void {
  const out = new Uint8Array(store.logicalByteSize);
  store.readBytes(0n, out);
  fs.writeFileSync(outPath, out);
}

function buildMarkerStore(tmpDir: string, setup: (etcDir: string) => void, tag: string): SparseBlockStore {
  const mTree = path.join(tmpDir, `fuser-tree-${tag}`);
  const etcDir = path.join(mTree, "etc", "headless-phone");
  fs.mkdirSync(etcDir, { recursive: true });
  setup(etcDir);
  const mImg = path.join(tmpDir, `fuser-${tag}.ext4`);
  fs.writeFileSync(mImg, "");
  fs.truncateSync(mImg, 4 * 1024 * 1024);
  const res = runLinuxTool("mkfs.ext4", [
    "-q",
    "-F",
    "-b",
    String(BLOCK_SIZE),
    "-O",
    "^has_journal",
    "-d",
    toToolPath(mTree),
    toToolPath(mImg),
  ]);
  expect(res.status).toBe(0);
  const raw = fs.readFileSync(mImg);
  return ingestRawExt4Chunks(raw.byteLength, new MemoryBackingStore(), [raw]);
}

describe("WASM zstd-stream.wasm & ext4-seed.wasm real-world integration", () => {
  it("streams zstd decompression cleanly and rejects truncated frames", async () => {
    const wasmBytes = fs.readFileSync(ZSTD_WASM_PATH);
    const dec = await ZstdStreamDecoder.create(wasmBytes);

    // Check if zstd CLI is available (WSL/Linux) to test a live compressed stream, or use a valid Zstd empty/literal frame.
    // Standard Zstd frame for "hello headless-phone!\n" (magic 28 b5 2f fd, FHD=0x20, raw block of 22 bytes):
    const payload = new TextEncoder().encode("hello headless-phone!\n");
    const frame = new Uint8Array(4 + 1 + 1 + 3 + payload.byteLength);
    frame[0] = 0x28;
    frame[1] = 0xb5;
    frame[2] = 0x2f;
    frame[3] = 0xfd;
    frame[4] = 0x20; // Single_Segment_Flag=1, FCS_Field_Size=0 (1 byte)
    frame[5] = payload.byteLength;
    const blockHdr = (payload.byteLength << 3) | 1; // Last_Block=1, Block_Type=0 (Raw)
    frame[6] = blockHdr & 0xff;
    frame[7] = (blockHdr >> 8) & 0xff;
    frame[8] = (blockHdr >> 16) & 0xff;
    frame.set(payload, 9);

    const outChunks: Uint8Array[] = [];
    // Feed 3 bytes at a time to exercise streaming state transitions
    for (let i = 0; i < frame.byteLength; i += 3) {
      dec.push(frame.subarray(i, Math.min(frame.byteLength, i + 3)), (c) => outChunks.push(c));
    }
    dec.finish();
    const combined = Buffer.concat(outChunks);
    expect(combined.toString("utf8")).toBe("hello headless-phone!\n");

    // Truncated frame must fail on finish()
    dec.reset();
    dec.push(frame.subarray(0, 12), () => undefined);
    expect(() => dec.finish()).toThrow(/Truncated Zstandard frame/);
    dec.dispose();
  });

  it("accepts Arch rootfs markers and rejects mismatched or malformed markers", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "headless-distro-"));
    try {
      const ext4 = await Ext4SeedWasm.create(fs.readFileSync(EXT4_WASM_PATH));
      const archStore = buildMarkerStore(tmpDir, (d) => {
        fs.writeFileSync(path.join(d, "distro"), "arch\n");
        fs.writeFileSync(path.join(d, "factory-user"), "admin\n");
      }, "arch");
      const archCaps = ext4.probeCapabilities(archStore);
      expect(archCaps.distro).toBe("arch");
      expect(() => assertRootfsDistro(archCaps.distro, "debian")).toThrow(/mismatch/i);
      assertRootfsDistro(archCaps.distro, "arch");
      for (const [index, value] of ["", "arch\ndebian", "a".repeat(65), Buffer.from([0xff])].entries()) {
        const bad = buildMarkerStore(tmpDir, (d) => fs.writeFileSync(path.join(d, "distro"), value), `bad-distro-${index}`);
        expect(() => ext4.probeCapabilities(bad)).toThrow(/distro/i);
        bad.close();
      }
      archStore.close();
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("injects, replaces, removes stale network-config, probes capabilities, and passes e2fsck -fn + debugfs", async () => {
    if (!hasE2fsTools()) {
      throw new Error("mkfs.ext4, e2fsck, and debugfs are required to verify ext4-seed.wasm");
    }

    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "headless-ext4-wasm-"));
    try {
      const imgPath = path.join(tmpDir, "rootfs.ext4");
      const treeDir = path.join(tmpDir, "tree");
      fs.mkdirSync(path.join(treeDir, "var", "lib", "cloud", "seed", "nocloud"), { recursive: true });
      fs.mkdirSync(path.join(treeDir, "usr", "local", "bin"), { recursive: true });
      fs.mkdirSync(path.join(treeDir, "usr", "bin"), { recursive: true });
      fs.mkdirSync(path.join(treeDir, "usr", "libexec", "docker", "cli-plugins"), { recursive: true });

      // Build a real 16 MiB ext4 filesystem with metadata_csum, 64bit, extents, dir_index, has_journal (Debian 13 defaults)
      fs.writeFileSync(imgPath, "");
      fs.truncateSync(imgPath, 16 * 1024 * 1024);
      const mkfs = runLinuxTool("mkfs.ext4", [
        "-q",
        "-F",
        "-b",
        "4096",
        "-L",
        "headless-root",
        "-d",
        toToolPath(treeDir),
        toToolPath(imgPath),
      ]);
      expect(mkfs.status).toBe(0);

      const wasmBytes = fs.readFileSync(EXT4_WASM_PATH);
      const ext4 = await Ext4SeedWasm.create(wasmBytes);

      // Load ext4 into SparseBlockStore
      const rawBytes = fs.readFileSync(imgPath);
      const store = ingestRawExt4Chunks(rawBytes.byteLength, new MemoryBackingStore(), [rawBytes]);

      // 1. Capability probe on v0.1.0-like image (no TPU/MFC/camera/Docker helpers)
      const capsBefore = ext4.probeCapabilities(store);
      expect(capsBefore.hasTpu).toBe(false);
      expect(capsBefore.supportsFrigateContainerOnly).toBe(false);
      expect(capsBefore.supportsFrigateExternalOnly).toBe(false);
      expect(capsBefore.supportsFrigateInternalCamera).toBe(false);

      // 2. First injection WITH network-config
      const cfg1 = createDefaultConfig();
      cfg1.customize = true;
      cfg1.hostname = "raven-first";
      cfg1.wifiEnabled = true;
      cfg1.wifiSsid = "TestAP";
      cfg1.wifiPsk = "passphrase123";
      cfg1.wifiCountry = "US";
      const seed1 = buildNoCloudSeed(cfg1, { instanceId: "headless-run1" });
      expect(seed1["network-config"]).toBeDefined();

      ext4.injectNoCloudSeed(store, seed1);
      const out1 = path.join(tmpDir, "after-inject-1.ext4");
      writeStoreToRawFile(store, out1);

      const fsck1 = runLinuxTool("e2fsck", ["-fn", toToolPath(out1)]);
      expect(fsck1.status, `e2fsck -fn failed:\n${fsck1.stdout}\n${fsck1.stderr}`).toBe(0);

      // Verify exact contents and permissions via debugfs
      const catMeta = runLinuxTool("debugfs", ["-R", "cat /var/lib/cloud/seed/nocloud/meta-data", toToolPath(out1)]);
      expect(catMeta.stdout).toBe(seed1["meta-data"]);
      const catUser = runLinuxTool("debugfs", ["-R", "cat /var/lib/cloud/seed/nocloud/user-data", toToolPath(out1)]);
      expect(catUser.stdout).toBe(seed1["user-data"]);
      const catNet = runLinuxTool("debugfs", [
        "-R",
        "cat /var/lib/cloud/seed/nocloud/network-config",
        toToolPath(out1),
      ]);
      expect(catNet.stdout).toBe(seed1["network-config"]);

      const statDir = runLinuxTool("debugfs", ["-R", "stat /var/lib/cloud/seed/nocloud", toToolPath(out1)]);
      expect(statDir.stdout).toMatch(/Mode:\s+0700/);
      expect(statDir.stdout).toMatch(/User:\s+0\s+Group:\s+0/);

      const statUser = runLinuxTool("debugfs", [
        "-R",
        "stat /var/lib/cloud/seed/nocloud/user-data",
        toToolPath(out1),
      ]);
      expect(statUser.stdout).toMatch(/Mode:\s+0600/);
      expect(statUser.stdout).toMatch(/User:\s+0\s+Group:\s+0/);

      const statMeta = runLinuxTool("debugfs", [
        "-R",
        "stat /var/lib/cloud/seed/nocloud/meta-data",
        toToolPath(out1),
      ]);
      expect(statMeta.stdout).toMatch(/Mode:\s+0644/);

      // 3. Second injection REPLACING files and OMITTING network-config (must reclaim old inodes/blocks and remove stale network-config)
      const cfg2 = createDefaultConfig();
      cfg2.customize = true;
      cfg2.hostname = "raven-second";
      cfg2.wifiEnabled = false;
      const seed2 = buildNoCloudSeed(cfg2, { instanceId: "headless-run2" });
      expect(seed2["network-config"]).toBeUndefined();

      ext4.injectNoCloudSeed(store, seed2);
      const out2 = path.join(tmpDir, "after-inject-2.ext4");
      writeStoreToRawFile(store, out2);

      const fsck2 = runLinuxTool("e2fsck", ["-fn", toToolPath(out2)]);
      expect(fsck2.status, `e2fsck -fn after replacement failed:\n${fsck2.stdout}\n${fsck2.stderr}`).toBe(0);

      const catMeta2 = runLinuxTool("debugfs", [
        "-R",
        "cat /var/lib/cloud/seed/nocloud/meta-data",
        toToolPath(out2),
      ]);
      expect(catMeta2.stdout).toBe(seed2["meta-data"]);

      const statStaleNet = runLinuxTool("debugfs", [
        "-R",
        "stat /var/lib/cloud/seed/nocloud/network-config",
        toToolPath(out2),
      ]);
      expect(statStaleNet.stderr.toLowerCase()).toContain("not found");

      // 4. Reject dirty filesystem (EXT2_ERROR_FS bit = 0x0002 at superblock byte 1024 + 0x3A = 1082)
      const dirtyStore = ingestRawExt4Chunks(rawBytes.byteLength, new MemoryBackingStore(), [rawBytes]);
      const sbBytes = new Uint8Array(1024);
      dirtyStore.readBytes(1024n, sbBytes);
      // Set EXT2_ERROR_FS (0x0002) in s_state (offset 0x3A) and clear EXT2_VALID_FS (0x0001)
      sbBytes[0x3a] = 0x02;
      sbBytes[0x3b] = 0x00;
      dirtyStore.writeBytes(1024n, sbBytes);
      expect(() => ext4.injectNoCloudSeed(dirtyStore, seed2)).toThrow();
      dirtyStore.close();

      // 5. Capability probe on container-only Docker rootfs (sufficient for Pixel 4 external-RTSP Frigate without TPU/MFC)
      fs.writeFileSync(path.join(treeDir, "usr", "bin", "docker"), "bin");
      fs.writeFileSync(path.join(treeDir, "usr", "libexec", "docker", "cli-plugins", "docker-compose"), "bin");
      const dockerOnlyImg = path.join(tmpDir, "rootfs-docker-only.ext4");
      fs.writeFileSync(dockerOnlyImg, "");
      fs.truncateSync(dockerOnlyImg, 16 * 1024 * 1024);
      const mkfsDockerOnly = runLinuxTool("mkfs.ext4", [
        "-q",
        "-F",
        "-b",
        "4096",
        "-d",
        toToolPath(treeDir),
        toToolPath(dockerOnlyImg),
      ]);
      expect(mkfsDockerOnly.status).toBe(0);
      const dockerOnlyBytes = fs.readFileSync(dockerOnlyImg);
      const dockerOnlyStore = ingestRawExt4Chunks(dockerOnlyBytes.byteLength, new MemoryBackingStore(), [dockerOnlyBytes]);
      const capsDockerOnly = ext4.probeCapabilities(dockerOnlyStore);
      expect(capsDockerOnly.hasDocker).toBe(true);
      expect(capsDockerOnly.hasDockerCompose).toBe(true);
      expect(capsDockerOnly.supportsFrigateContainerOnly).toBe(true);
      expect(capsDockerOnly.supportsFrigateExternalOnly).toBe(false);
      expect(capsDockerOnly.supportsFrigateInternalCamera).toBe(false);
      dockerOnlyStore.close();

      // 5a. Capability probe on full Frigate-capable rootfs (current descriptive CLI names)
      fs.writeFileSync(path.join(treeDir, "usr", "local", "bin", "tpu-ctl"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(treeDir, "usr", "local", "bin", "mfc-encode"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(treeDir, "usr", "local", "bin", "camera-ctl"), "#!/usr/bin/env python3\n");

      const fullImg = path.join(tmpDir, "rootfs-full.ext4");
      fs.writeFileSync(fullImg, "");
      fs.truncateSync(fullImg, 16 * 1024 * 1024);
      const mkfsFull = runLinuxTool("mkfs.ext4", [
        "-q",
        "-F",
        "-b",
        "4096",
        "-d",
        toToolPath(treeDir),
        toToolPath(fullImg),
      ]);
      expect(mkfsFull.status).toBe(0);
      const fullBytes = fs.readFileSync(fullImg);
      const fullStore = ingestRawExt4Chunks(fullBytes.byteLength, new MemoryBackingStore(), [fullBytes]);
      const capsAfter = ext4.probeCapabilities(fullStore);
      expect(capsAfter.hasTpu).toBe(true);
      expect(capsAfter.hasMfc).toBe(true);
      expect(capsAfter.hasCamera).toBe(true);
      expect(capsAfter.hasDocker).toBe(true);
      expect(capsAfter.hasDockerCompose).toBe(true);
      expect(capsAfter.cliLayout).toBe("descriptive");
      expect(capsAfter.supportsFrigateContainerOnly).toBe(true);
      expect(capsAfter.supportsFrigateExternalOnly).toBe(true);
      expect(capsAfter.supportsFrigateInternalCamera).toBe(true);
      expect(capsAfter.hasWave6VpuWorker).toBe(false);
      expect(capsAfter.supportsRangoFrigateInternalCamera).toBe(false);

      // 5a. Adding /usr/local/lib/headless-vpu/headless-vpu-worker unlocks Tensor G5 (rango) internal-camera preflight
      fs.mkdirSync(path.join(treeDir, "usr", "local", "lib", "headless-vpu"), { recursive: true });
      fs.writeFileSync(path.join(treeDir, "usr", "local", "lib", "headless-vpu", "headless-vpu-worker"), "elf");
      const rangoImg = path.join(tmpDir, "rootfs-rango.ext4");
      fs.writeFileSync(rangoImg, "");
      fs.truncateSync(rangoImg, 16 * 1024 * 1024);
      const mkfsRango = runLinuxTool("mkfs.ext4", [
        "-q",
        "-F",
        "-b",
        "4096",
        "-d",
        toToolPath(treeDir),
        toToolPath(rangoImg),
      ]);
      expect(mkfsRango.status).toBe(0);
      const rangoBytes = fs.readFileSync(rangoImg);
      const rangoStore = ingestRawExt4Chunks(rangoBytes.byteLength, new MemoryBackingStore(), [rangoBytes]);
      const capsRango = ext4.probeCapabilities(rangoStore);
      expect(capsRango.hasWave6VpuWorker).toBe(true);
      expect(capsRango.supportsRangoFrigateInternalCamera).toBe(true);
      rangoStore.close();

      // 5b. Capability probe also recognizes legacy v0.2.0 rootfs CLI names and reports cliLayout="legacy"
      const legacyTree = path.join(tmpDir, "legacy-tree");
      fs.mkdirSync(path.join(legacyTree, "usr", "local", "bin"), { recursive: true });
      fs.mkdirSync(path.join(legacyTree, "usr", "bin"), { recursive: true });
      fs.mkdirSync(path.join(legacyTree, "usr", "libexec", "docker", "cli-plugins"), { recursive: true });
      fs.writeFileSync(path.join(legacyTree, "usr", "local", "bin", "headless-tpu.py"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(legacyTree, "usr", "local", "bin", "headless-mfc-encode.py"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(legacyTree, "usr", "local", "bin", "headless-camera.py"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(legacyTree, "usr", "bin", "docker"), "bin");
      fs.writeFileSync(path.join(legacyTree, "usr", "libexec", "docker", "cli-plugins", "docker-compose"), "bin");

      const legacyImg = path.join(tmpDir, "rootfs-legacy.ext4");
      fs.writeFileSync(legacyImg, "");
      fs.truncateSync(legacyImg, 16 * 1024 * 1024);
      const mkfsLegacy = runLinuxTool("mkfs.ext4", [
        "-q",
        "-F",
        "-b",
        "4096",
        "-d",
        toToolPath(legacyTree),
        toToolPath(legacyImg),
      ]);
      expect(mkfsLegacy.status).toBe(0);
      const legacyBytes = fs.readFileSync(legacyImg);
      const legacyStore = ingestRawExt4Chunks(legacyBytes.byteLength, new MemoryBackingStore(), [legacyBytes]);
      const capsLegacy = ext4.probeCapabilities(legacyStore);
      expect(capsLegacy.cliLayout).toBe("legacy");
      expect(capsLegacy.supportsFrigateInternalCamera).toBe(true);
      legacyStore.close();

      // 5c. Mixed CLI layouts (partial old + new tools) are flagged as "mixed" and rejected
      const mixedTree = path.join(tmpDir, "mixed-tree");
      fs.mkdirSync(path.join(mixedTree, "etc", "headless-phone"), { recursive: true });
      fs.writeFileSync(path.join(mixedTree, "etc", "headless-phone", "device"), "rango\n");
      fs.writeFileSync(path.join(mixedTree, "etc", "headless-phone", "factory-user"), "admin\n");
      fs.mkdirSync(path.join(mixedTree, "usr", "local", "bin"), { recursive: true });
      fs.mkdirSync(path.join(mixedTree, "usr", "bin"), { recursive: true });
      fs.mkdirSync(path.join(mixedTree, "usr", "libexec", "docker", "cli-plugins"), { recursive: true });
      fs.writeFileSync(path.join(mixedTree, "usr", "local", "bin", "tpu-ctl"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(mixedTree, "usr", "local", "bin", "headless-mfc-encode.py"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(mixedTree, "usr", "bin", "docker"), "bin");
      fs.writeFileSync(path.join(mixedTree, "usr", "libexec", "docker", "cli-plugins", "docker-compose"), "bin");
      const mixedImg = path.join(tmpDir, "rootfs-mixed.ext4");
      fs.writeFileSync(mixedImg, "");
      fs.truncateSync(mixedImg, 16 * 1024 * 1024);
      const mkfsMixed = runLinuxTool("mkfs.ext4", [
        "-q",
        "-F",
        "-b",
        "4096",
        "-d",
        toToolPath(mixedTree),
        toToolPath(mixedImg),
      ]);
      expect(mkfsMixed.status).toBe(0);
      const mixedBytes = fs.readFileSync(mixedImg);
      const mixedStore = ingestRawExt4Chunks(mixedBytes.byteLength, new MemoryBackingStore(), [mixedBytes]);
      const capsMixed = ext4.probeCapabilities(mixedStore);
      expect(capsMixed.deviceCodename).toBe("rango");
      expect(capsMixed.factoryUser).toBe("admin");
      expect(capsMixed.cliLayout).toBe("mixed");
      expect(capsMixed.supportsFrigateExternalOnly).toBe(false);
      expect(capsMixed.supportsFrigateInternalCamera).toBe(false);
      mixedStore.close();

      // 5d. Truncated ext4 image (64 KiB slice of a 16 MiB filesystem) is rejected before probing/planning
      const truncatedBytes = mixedBytes.subarray(0, 64 * 1024);
      const truncatedStore = ingestRawExt4Chunks(truncatedBytes.byteLength, new MemoryBackingStore(), [truncatedBytes]);
      expect(() => ext4.probeCapabilities(truncatedStore)).toThrow(/truncated or inconsistent/i);
      truncatedStore.close();

      // 5e. /etc/headless-phone/factory-user distinguishes genuine absence (null -> legacy pixel)
      //     from valid "admin" and rejects malformed, oversized (>64 B), "root", or non-regular markers.
      expect(capsBefore.factoryUser).toBeNull();
      const adminMarkerStore = buildMarkerStore(tmpDir, (d) => {
        fs.writeFileSync(path.join(d, "device"), "flame\n");
        fs.writeFileSync(path.join(d, "factory-user"), "admin\n");
      }, "admin");
      const adminCaps = ext4.probeCapabilities(adminMarkerStore);
      expect(adminCaps.deviceCodename).toBe("flame");
      expect(adminCaps.factoryUser).toBe("admin");
      expect(adminCaps.distro).toBe("debian");
      expect(() => assertRootfsDistro(adminCaps.distro, "arch")).toThrow(/switch Operating system/i);
      // Corrupt directory entry (rec_len = 0) on factory-user while keeping `device` readable
      // MUST fail closed as "unreadable" rather than falsely returning null (legacy pixel).
      // Build device-only ext4 first and append factory-user via debugfs so `device` always precedes it.
      const devOnlyStore = buildMarkerStore(tmpDir, (d) => {
        fs.writeFileSync(path.join(d, "device"), "flame\n");
      }, "dev-before-fuser");
      devOnlyStore.close();
      const devOnlyImg = path.join(tmpDir, "fuser-dev-before-fuser.ext4");
      const tmpFuserFile = path.join(tmpDir, "tmp-fuser.txt");
      fs.writeFileSync(tmpFuserFile, "admin\n");
      const dbgAppend = runLinuxTool("debugfs", [
        "-w",
        "-R",
        `write ${toToolPath(tmpFuserFile)} /etc/headless-phone/factory-user`,
        toToolPath(devOnlyImg),
      ]);
      expect(dbgAppend.status).toBe(0);
      const corruptDirRaw = new Uint8Array(fs.readFileSync(devOnlyImg));
      const needle = Buffer.from("factory-user");
      const fuserNameIdx = Buffer.from(corruptDirRaw).indexOf(needle);
      expect(fuserNameIdx).toBeGreaterThan(8);
      expect(corruptDirRaw[fuserNameIdx - 2]).toBe(needle.length);
      corruptDirRaw[fuserNameIdx - 4] = 0;
      corruptDirRaw[fuserNameIdx - 3] = 0;
      const corruptDirStore = ingestRawExt4Chunks(corruptDirRaw.byteLength, new MemoryBackingStore(), [corruptDirRaw]);
      expect(() => ext4.probeCapabilities(corruptDirStore)).toThrow(/invalid or unreadable.*factory-user.*unreadable/i);
      corruptDirStore.close();
      adminMarkerStore.close();

      const oversizedStore = buildMarkerStore(tmpDir, (d) => fs.writeFileSync(path.join(d, "factory-user"), "a".repeat(65)), "oversized");
      expect(() => ext4.probeCapabilities(oversizedStore)).toThrow(/invalid or unreadable.*factory-user.*oversized/i);
      oversizedStore.close();

      const badNameStore = buildMarkerStore(tmpDir, (d) => fs.writeFileSync(path.join(d, "factory-user"), "Bad User\n"), "badname");
      expect(() => ext4.probeCapabilities(badNameStore)).toThrow(/invalid.*factory-user/i);
      badNameStore.close();

      const rootMarkerStore = buildMarkerStore(tmpDir, (d) => fs.writeFileSync(path.join(d, "factory-user"), "root\n"), "root");
      expect(() => ext4.probeCapabilities(rootMarkerStore)).toThrow(/invalid.*factory-user/i);
      rootMarkerStore.close();

      const symlinkStore = buildMarkerStore(tmpDir, (d) => fs.symlinkSync("/etc/passwd", path.join(d, "factory-user")), "symlink");
      expect(() => ext4.probeCapabilities(symlinkStore)).toThrow(/invalid or unreadable.*factory-user.*invalid/i);
      symlinkStore.close();

      // 6. Full filesystem (ENOSPC) returns structured error without crashing WASM
      const tinyImg = path.join(tmpDir, "tiny.ext4");
      // 2 MiB ext4 filled almost completely with a filler file
      const tinyTree = path.join(tmpDir, "tiny-tree");
      fs.mkdirSync(path.join(tinyTree, "var", "lib", "cloud", "seed", "nocloud"), { recursive: true });
      fs.writeFileSync(path.join(tinyTree, "filler.bin"), Buffer.alloc(1500 * 1024, 0x33));
      fs.writeFileSync(tinyImg, "");
      fs.truncateSync(tinyImg, 2 * 1024 * 1024);
      const mkfsTiny = runLinuxTool("mkfs.ext4", [
        "-q",
        "-F",
        "-b",
        String(BLOCK_SIZE),
        "-O",
        "^has_journal",
        "-d",
        toToolPath(tinyTree),
        toToolPath(tinyImg),
      ]);
      expect(mkfsTiny.status).toBe(0);
      const tinyBytes = fs.readFileSync(tinyImg);
      const tinyStore = ingestRawExt4Chunks(tinyBytes.byteLength, new MemoryBackingStore(), [tinyBytes]);
      // Try writing an oversized 700 KiB user-data file that cannot fit in remaining free space
      expect(() =>
        ext4.injectNoCloudSeed(tinyStore, {
          "meta-data": "instance-id: tiny\n",
          "user-data": "#cloud-config\n#" + "x".repeat(700 * 1024) + "\n",
        })
      ).toThrow(/failed/);

      tinyStore.close();
      fullStore.close();
      store.close();
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
