import { spawnSync } from "node:child_process";
import { expect, it } from "vitest";
import { buildFlashPyCliCommands, buildFlashPyNodeYaml } from "../src/config/cli-export";
import { createDefaultConfig } from "../src/config/schema";

it("stops before staging files when the offline test slot is unset", () => {
  const commands = buildFlashPyCliCommands({ device: "xun", slot: null, customize: false, includeUserdata: false });
  expect(commands).toContain("fastboot getvar current-slot");
  expect(commands).toContain("stock Android fallback");
  expect(commands).toContain('--slot "$TEST_SLOT"');
  expect(commands).not.toMatch(/--slot [ab]/);
  const result = spawnSync("bash", ["-c", commands], { env: { TEST_SLOT: "" }, encoding: "utf8" });
  expect(result.status).not.toBe(0);
  expect(result.stderr).toContain("Set TEST_SLOT");
});

it.each(["debian", "arch"] as const)("pins %s for local and release userdata and config exports", (distro) => {
  const cfg = { ...createDefaultConfig(), customize: true, hostname: "test-node" };
  expect(buildFlashPyNodeYaml(cfg, { distro })).toContain(`distro: ${distro}\n`);
  expect(buildFlashPyNodeYaml(cfg)).toContain("distro: debian\n");
  for (const sourceMode of ["local", "release"] as const) {
    const options = {
      device: "xun", slot: "a" as const, sourceMode, distro,
      local: { userdataFileName: "local.ext4", userdataFormat: "ext4" as const },
    };
    for (const customize of [true, false]) {
      const commands = buildFlashPyCliCommands({ ...options, customize, includeUserdata: true });
      expect(commands).toContain("--userdata");
      expect(commands).toContain(`--distro ${distro}`);
      expect(commands).toContain("--slot a");
    }
    expect(buildFlashPyCliCommands({ ...options, customize: false, includeUserdata: false })).not.toContain("--distro");
  }
});

it.each([
  { distro: "debian" as const, subdir: "rootfs", imageName: "flame" },
  { distro: "arch" as const, subdir: "rootfs-arch", imageName: "flame-arch" },
])("uses actual local build directories for %s when no local files are chosen", ({ distro, subdir, imageName }) => {
  const plain = buildFlashPyCliCommands({
    device: "flame",
    slot: "b",
    sourceMode: "local",
    distro,
    customize: false,
    includeUserdata: true,
  });
  expect(plain).toContain("--boot-dir out/flame/boot");
  expect(plain).toContain(`--userdata out/flame/${subdir}/userdata-${imageName}.simg`);

  const custom = buildFlashPyCliCommands({
    device: "flame",
    slot: "b",
    sourceMode: "local",
    distro,
    customize: true,
    includeUserdata: true,
  });
  expect(custom).toContain("--boot-dir out/flame/boot");
  expect(custom).toContain(`--userdata out/flame/${subdir}/rootfs-${imageName}.ext4`);
  expect(custom).toContain(`simg2img out/flame/${subdir}/userdata-${imageName}.simg out/flame/${subdir}/rootfs-${imageName}.ext4`);
});

it("refuses unverified leftover Arch rootfs in release CLI scripts when SHA256SUMS.txt omits it", () => {
  const script = buildFlashPyCliCommands({
    device: "flame",
    distro: "arch",
    slot: "b",
    sourceMode: "release",
    customize: false,
    includeUserdata: true,
  });
  expect(script).not.toContain("--ignore-missing");
  const scriptB64 = Buffer.from(script, "utf8").toString("base64");
  const harness = [
    "set -euo pipefail",
    'TMP="$(mktemp -d)"',
    'trap \'rm -rf "$TMP"\' EXIT',
    `echo '${scriptB64}' | base64 -d > "$TMP/rel.sh"`,
    'mkdir -p "$TMP/work"',
    'echo BOOT > "$TMP/work/headless-phone-boot-flame.tar.zst"',
    'echo UNVERIFIED_ARCH > "$TMP/work/userdata-flame-arch.simg.zst"',
    '(cd "$TMP/work" && sha256sum headless-phone-boot-flame.tar.zst > SHA256SUMS.txt)',
    'if (cd "$TMP/work" && bash "$TMP/rel.sh") >"$TMP/out" 2>"$TMP/err"; then echo "UNEXPECTED_PASS" >&2; exit 1; fi',
    'grep -q "ERROR: missing SHA-256 digest for userdata-flame-arch.simg.zst in SHA256SUMS.txt" "$TMP/err"',
  ].join("\n");
  const run =
    process.platform === "win32"
      ? spawnSync("wsl", ["bash", "-s"], { input: harness, encoding: "utf8" })
      : spawnSync("bash", ["-s"], { input: harness, encoding: "utf8" });
  expect(run.status, `stderr:\n${run.stderr}`).toBe(0);
});

it("emits --device-pkgs and verifies both base-rootfs and device-pkgs for decoupled releases", () => {
  const script = buildFlashPyCliCommands({
    device: "raven",
    distro: "debian",
    slot: "b",
    sourceMode: "release",
    customize: true,
    includeUserdata: true,
    decoupledRelease: {
      baseRootfsName: "base-rootfs-debian.simg.zst",
      devicePkgsName: "headless-phone-device-pkgs-raven-debian.tar",
    },
  });
  expect(script).toContain("base-rootfs-debian.simg.zst");
  expect(script).toContain("headless-phone-device-pkgs-raven-debian.tar");
  expect(script).toContain("--userdata base-rootfs-debian.simg.zst");
  expect(script).toContain("--device-pkgs headless-phone-device-pkgs-raven-debian.tar");
  expect(script).toContain("--config node.yaml");
  expect(script).not.toContain("userdata-raven.simg.zst");
});
