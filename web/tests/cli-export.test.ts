import { spawnSync } from "node:child_process";
import { expect, it } from "vitest";
import { buildFlashPyCliCommands, buildFlashPyNodeYaml } from "../src/config/cli-export";
import { createDefaultConfig } from "../src/config/schema";

it("stops before staging files when the offline test slot is unset", () => {
  const commands = buildFlashPyCliCommands({ device: "flame", slot: null, customize: false, includeUserdata: false });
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
      device: "flame", slot: "a" as const, sourceMode, distro,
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
