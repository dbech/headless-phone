import { execFileSync, spawnSync } from "node:child_process";
import crypto from "node:crypto";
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
  return runLinuxTool("sh", ["-c", "command -v mkfs.ext4 && command -v e2fsck && command -v debugfs"]).status === 0;
}

function writeStoreToRawFile(store: SparseBlockStore, outPath: string): void {
  const out = new Uint8Array(store.logicalByteSize);
  store.readBytes(0n, out);
  fs.writeFileSync(outPath, out);
}

function buildExt4StoreFromTree(
  tmpDir: string,
  treeDir: string,
  imgName: string,
  opts: { sizeMiB?: number; label?: string; extraArgs?: string[] } = {}
): { store: SparseBlockStore; imgPath: string; rawBytes: Buffer } {
  const imgPath = path.join(tmpDir, imgName);
  fs.writeFileSync(imgPath, "");
  fs.truncateSync(imgPath, (opts.sizeMiB ?? 16) * 1024 * 1024);
  const args = ["-q", "-F", "-b", String(BLOCK_SIZE)];
  if (opts.label) args.push("-L", opts.label);
  if (opts.extraArgs) args.push(...opts.extraArgs);
  args.push("-d", toToolPath(treeDir), toToolPath(imgPath));
  const res = runLinuxTool("mkfs.ext4", args);
  expect(res.status).toBe(0);
  const rawBytes = fs.readFileSync(imgPath);
  const store = ingestRawExt4Chunks(rawBytes.byteLength, new MemoryBackingStore(), [rawBytes]);
  return { store, imgPath, rawBytes };
}

function buildMarkerStore(tmpDir: string, setup: (etcDir: string) => void, tag: string): SparseBlockStore {
  const mTree = path.join(tmpDir, `fuser-tree-${tag}`);
  const etcDir = path.join(mTree, "etc", "headless-phone");
  fs.mkdirSync(etcDir, { recursive: true });
  setup(etcDir);
  return buildExt4StoreFromTree(tmpDir, mTree, `fuser-${tag}.ext4`, {
    sizeMiB: 4,
    extraArgs: ["-O", "^has_journal"],
  }).store;
}

describe("WASM zstd-stream.wasm & ext4-seed.wasm real-world integration", () => {
  it("streams zstd decompression cleanly and rejects truncated frames", async () => {
    const wasmBytes = fs.readFileSync(ZSTD_WASM_PATH);
    const dec = await ZstdStreamDecoder.create(wasmBytes);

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
      // Trailing slashes on regular files must be rejected as invalid (ENOTDIR), never accepted as regular files.
      expect(ext4.readRegularFile(archStore, "/etc/headless-phone/distro", 64).status).toBe("ok");
      expect(ext4.readRegularFile(archStore, "/etc/headless-phone/distro/", 64).status).toBe("invalid");
      expect(ext4.readRegularFile(archStore, "/etc/headless-phone/distro///", 64).status).toBe("invalid");
      expect(ext4.readRegularFile(archStore, "/etc/headless-phone/", 64).status).toBe("invalid");
      expect(ext4.readRegularFile(archStore, "/", 64).status).toBe("invalid");
      expect(ext4.readRegularFile(archStore, "/etc/headless-phone/nonexistent/", 64).status).toBe("absent");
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
      const treeDir = path.join(tmpDir, "tree");
      fs.mkdirSync(path.join(treeDir, "var", "lib", "cloud", "seed", "nocloud"), { recursive: true });
      fs.mkdirSync(path.join(treeDir, "usr", "local", "bin"), { recursive: true });
      fs.mkdirSync(path.join(treeDir, "usr", "bin"), { recursive: true });
      fs.mkdirSync(path.join(treeDir, "usr", "libexec", "docker", "cli-plugins"), { recursive: true });

      // Build a real 16 MiB ext4 filesystem with metadata_csum, 64bit, extents, dir_index, has_journal (Debian 13 defaults)
      const { store, rawBytes } = buildExt4StoreFromTree(tmpDir, treeDir, "rootfs.ext4", {
        label: "headless-root",
      });
      const wasmBytes = fs.readFileSync(EXT4_WASM_PATH);
      const ext4 = await Ext4SeedWasm.create(wasmBytes);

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
      const { store: dockerOnlyStore } = buildExt4StoreFromTree(tmpDir, treeDir, "rootfs-docker-only.ext4");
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

      const { store: fullStore } = buildExt4StoreFromTree(tmpDir, treeDir, "rootfs-full.ext4");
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
      const { store: rangoStore } = buildExt4StoreFromTree(tmpDir, treeDir, "rootfs-rango.ext4");
      const capsRango = ext4.probeCapabilities(rangoStore);
      expect(capsRango.hasWave6VpuWorker).toBe(true);
      expect(capsRango.supportsRangoFrigateInternalCamera).toBe(true);
      rangoStore.close();

      // 5a2. FHS packaged paths (/usr/bin/* + /usr/lib/headless-phone/vpu/headless-vpu-worker) and sparse holes (BUG239/F0788)
      const fhsTree = path.join(tmpDir, "fhs-tree");
      fs.mkdirSync(path.join(fhsTree, "usr", "bin"), { recursive: true });
      fs.mkdirSync(path.join(fhsTree, "usr", "lib", "headless-phone", "vpu"), { recursive: true });
      fs.mkdirSync(path.join(fhsTree, "usr", "libexec", "docker", "cli-plugins"), { recursive: true });
      fs.mkdirSync(path.join(fhsTree, "etc", "headless-phone"), { recursive: true });
      fs.writeFileSync(path.join(fhsTree, "usr", "bin", "tpu-ctl"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(fhsTree, "usr", "bin", "mfc-encode"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(fhsTree, "usr", "bin", "camera-ctl"), "#!/usr/bin/env python3\n");
      fs.writeFileSync(path.join(fhsTree, "usr", "bin", "docker"), "bin");
      fs.writeFileSync(path.join(fhsTree, "usr", "libexec", "docker", "cli-plugins", "docker-compose"), "bin");
      fs.writeFileSync(path.join(fhsTree, "usr", "lib", "headless-phone", "vpu", "headless-vpu-worker"), "elf");
      // Create a genuine sparse file with a 4 KiB zero hole in the middle (block 0 = "HEAD", block 1 = hole, block 2 = "TAIL")
      const sparseFilePath = path.join(fhsTree, "etc", "headless-phone", "sparse-test");
      const sparseFd = fs.openSync(sparseFilePath, "w");
      try {
        fs.writeSync(sparseFd, Buffer.from("HEAD"), 0, 4, 0);
        fs.writeSync(sparseFd, Buffer.from("TAIL"), 0, 4, 2 * BLOCK_SIZE);
      } finally {
        fs.closeSync(sparseFd);
      }
      const { store: fhsStore } = buildExt4StoreFromTree(tmpDir, fhsTree, "rootfs-fhs.ext4");
      const fhsCaps = ext4.probeCapabilities(fhsStore);
      expect(fhsCaps.hasTpu).toBe(true);
      expect(fhsCaps.hasMfc).toBe(true);
      expect(fhsCaps.hasCamera).toBe(true);
      expect(fhsCaps.hasWave6VpuWorker).toBe(true);
      expect(fhsCaps.cliLayout).toBe("descriptive");
      expect(fhsCaps.supportsRangoFrigateInternalCamera).toBe(true);
      const sparseRead = ext4.readRegularFile(fhsStore, "/etc/headless-phone/sparse-test", 16 * 1024);
      expect(sparseRead.status).toBe("ok");
      if (sparseRead.status === "ok") {
        expect(sparseRead.bytes.byteLength).toBe(2 * BLOCK_SIZE + 4);
        expect(Buffer.from(sparseRead.bytes.subarray(0, 4)).toString("ascii")).toBe("HEAD");
        expect(sparseRead.bytes.subarray(4, 2 * BLOCK_SIZE).every((b) => b === 0)).toBe(true);
        expect(Buffer.from(sparseRead.bytes.subarray(2 * BLOCK_SIZE)).toString("ascii")).toBe("TAIL");
      }
      fhsStore.close();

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

      const { store: legacyStore } = buildExt4StoreFromTree(tmpDir, legacyTree, "rootfs-legacy.ext4");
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
      const { store: mixedStore, rawBytes: mixedBytes } = buildExt4StoreFromTree(tmpDir, mixedTree, "rootfs-mixed.ext4");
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
      // 2 MiB ext4 filled almost completely with a filler file
      const tinyTree = path.join(tmpDir, "tiny-tree");
      fs.mkdirSync(path.join(tinyTree, "var", "lib", "cloud", "seed", "nocloud"), { recursive: true });
      fs.writeFileSync(path.join(tinyTree, "filler.bin"), Buffer.alloc(1500 * 1024, 0x33));
      const { store: tinyStore } = buildExt4StoreFromTree(tmpDir, tinyTree, "tiny.ext4", {
        sizeMiB: 2,
        extraArgs: ["-O", "^has_journal"],
      });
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

  it("streams multi-MiB firstboot packages into generic-base ext4, verifies SHA-256 read-back, and passes e2fsck -fn", async () => {
    const ext4 = await Ext4SeedWasm.create(fs.readFileSync(EXT4_WASM_PATH));
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "headless-stage-wasm-"));
    try {
      const tree = path.join(tmpDir, "tree");
      fs.mkdirSync(path.join(tree, "etc", "headless-phone"), { recursive: true });
      fs.mkdirSync(path.join(tree, "var", "lib", "headless-phone", "firstboot-pkgs"), { recursive: true });
      fs.writeFileSync(path.join(tree, "etc", "headless-phone", "distro"), "debian\n");
      fs.writeFileSync(path.join(tree, "etc", "headless-phone", "factory-user"), "admin\n");
      fs.writeFileSync(path.join(tree, "etc", "headless-phone", "image-kind"), "generic-base\n");
      fs.writeFileSync(path.join(tree, "etc", "headless-phone", "system-version"), "0.9.0\n");
      // Plant a stale file that must be reclaimed on stage_begin
      fs.writeFileSync(path.join(tree, "var", "lib", "headless-phone", "firstboot-pkgs", "stale.deb"), "old-stale-data");

      const rawImg = path.join(tmpDir, "base.ext4");
      fs.writeFileSync(rawImg, "");
      fs.truncateSync(rawImg, 16 * 1024 * 1024);
      const mkfs = runLinuxTool("mkfs.ext4", [
        "-q",
        "-F",
        "-b",
        String(BLOCK_SIZE),
        "-L",
        "headless-root",
        "-d",
        toToolPath(tree),
        toToolPath(rawImg),
      ]);
      expect(mkfs.status).toBe(0);

      const rawBytes = fs.readFileSync(rawImg);
      const store = ingestRawExt4Chunks(rawBytes.byteLength, new MemoryBackingStore(), [rawBytes]);
      const caps = ext4.probeCapabilities(store);
      expect(caps.imageKind).toBe("generic-base");
      expect(caps.systemVersion).toBe("0.9.0");
      expect(caps.deviceCodename).toBeNull();

      // Build a 3.5 MiB synthetic kernel package streamed in 128 KiB chunks (far above the old 1 MiB seed cap)
      const bigPkg = new Uint8Array(3.5 * 1024 * 1024);
      for (let i = 0; i < bigPkg.length; i++) bigPkg[i] = (i * 31 + 7) & 0xff;
      const bigSha = crypto.createHash("sha256").update(bigPkg).digest("hex");
      const manifestBytes = Buffer.from(JSON.stringify({ schema_version: 1, device: "rango" }) + "\n");
      const manifestSha = crypto.createHash("sha256").update(manifestBytes).digest("hex");

      const session = ext4.openFirstbootStageSession(store);
      session.openFile("manifest.json", 0o644);
      session.writeChunk(new Uint8Array(manifestBytes));
      session.closeFile();

      session.openFile("headless-phone-kernel-rango-6.18.12_0.9.0_arm64.deb", 0o644);
      for (let off = 0; off < bigPkg.length; off += 128 * 1024) {
        session.writeChunk(bigPkg.subarray(off, Math.min(off + 128 * 1024, bigPkg.length)));
      }
      session.closeFile();

      session.commitAndVerify([
        { name: "manifest.json", size: manifestBytes.length, sha256: manifestSha, mode: 0o644 },
        {
          name: "headless-phone-kernel-rango-6.18.12_0.9.0_arm64.deb",
          size: bigPkg.length,
          sha256: bigSha,
          mode: 0o644,
        },
      ]);

      // Export modified ext4 and verify with real e2fsck -fn and debugfs
      const outImg = path.join(tmpDir, "staged.ext4");
      const outBuf = Buffer.alloc(store.logicalByteSize);
      store.readBytes(0n, outBuf);
      fs.writeFileSync(outImg, outBuf);

      const fsck = runLinuxTool("e2fsck", ["-fn", toToolPath(outImg)]);
      expect(fsck.status).toBe(0);

      // Stale file must be gone
      const staleCheck = runLinuxTool("debugfs", [
        "-R",
        "stat /var/lib/headless-phone/firstboot-pkgs/stale.deb",
        toToolPath(outImg),
      ]);
      expect(staleCheck.stderr + staleCheck.stdout).toMatch(/File not found/i);

      // Verify manifest.json is intact
      const catMan = runLinuxTool("debugfs", [
        "-R",
        "cat /var/lib/headless-phone/firstboot-pkgs/manifest.json",
        toToolPath(outImg),
      ]);
      expect(catMan.status).toBe(0);
      expect(catMan.stdout).toBe(manifestBytes.toString("utf-8"));

      store.close();
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
