import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { buildDeviceProfile, DEVICE_METADATA, parseEnvFile } from "../scripts/sync-devices.mjs";
import { createDefaultConfig, supportsAutoBootctrlForSelection, validateHeadlessConfig } from "../src/config/schema";
import { evaluatePreflight } from "../src/fastboot/preflight";
import { getDeviceProfile, getEffectiveVerificationStatus } from "../src/types/devices";
import { createInitialImageFlowState, imageFlowReducer, imageSelectionProblem } from "../src/types/image-selection";

const profile = { KERNEL_BACKEND: "mainline", SUPPORTED_DISTROS: "debian arch" };
const verified = { ...profile, ARCH_VERIFICATION_STATUS: "verified", DEVICE_KERNEL_COMMIT: "a".repeat(40) };

describe("per-OS device verification", () => {
  it("parses panel variants and literal OS flags, preserving the Debian-only default", () => {
    expect(buildDeviceProfile("fake", {}).supportedDistros).toEqual(["debian"]);
    expect(() => buildDeviceProfile("fake-arch", { DEVICE_CODENAME: "fake-arch" })).toThrow(/-arch.*reserved/);
    const device = buildDeviceProfile("xun", {
      ...profile,
      DTB_FILES: "qcom/sm6225-xiaomi-xun.dtb",
      EXTRA_DTB_FILES: "qcom/sm6225-xiaomi-xun-boe.dtb",
      PANEL_DTBS: "huaxing=qcom/sm6225-xiaomi-xun.dtb boe=qcom/sm6225-xiaomi-xun-boe.dtb",
    }, { enforceGate: true });
    expect(device.supportedDistros).toEqual(["debian", "arch"]);
    expect(device.distroVerificationStatus).toEqual({ debian: "experimental", arch: "experimental" });
    expect(device.supportsKdeDesktop).toBe(true);
    expect(device.panelVariants).toEqual({ huaxing: "qcom/sm6225-xiaomi-xun.dtb", boe: "qcom/sm6225-xiaomi-xun-boe.dtb" });
    for (const value of ["", "arch linux", "debian,arch", "arch arch", "debian\u00a0arch"]) {
      expect(() => buildDeviceProfile("fake", { SUPPORTED_DISTROS: value })).toThrow(/SUPPORTED_DISTROS/);
    }
    for (const key of ["SUPPORTED_DISTROS", "ARCH_VERIFICATION_STATUS"]) {
      expect(() => parseEnvFile(key + '="${VALUE}"', {}, { strict: true })).toThrow(/literal/);
    }
    expect(() => buildDeviceProfile("fake", { ARCH_VERIFICATION_STATUS: "experimental" })).toThrow(/requires arch/);
    expect(() => buildDeviceProfile("fake", { ...profile, ARCH_VERIFICATION_STATUS: "yes" })).toThrow(/ARCH_VERIFICATION_STATUS/);
    for (const panel of ["boe=../a.dtb", "boe=a.dtb boe=b.dtb", "a.dtb"]) {
      expect(() => buildDeviceProfile("fake", { PANEL_DTBS: panel })).toThrow(/PANEL_DTBS/);
    }
    for (const meta of Object.values(DEVICE_METADATA)) expect(meta).not.toHaveProperty("distroVerificationStatus");
    const meta = DEVICE_METADATA.xun!;
    try {
      meta.distroVerificationStatus = { arch: "verified" };
      expect(() => buildDeviceProfile("xun", profile)).toThrow(/must not hardcode distroVerificationStatus/);
    } finally {
      delete meta.distroVerificationStatus;
    }
  });

  it("requires independent evidence for every Arch check, including WebUSB, OTA, date and board identity", () => {
    const devDir = fs.mkdtempSync(path.join(os.tmpdir(), "arch-gate-"));
    const sync = (env: Record<string, string> = verified) =>
      buildDeviceProfile("xun", env, { devDir, enforceGate: true });
    const checks = {
      bootloader_unlocked: true, stage1_initramfs_boot: true, os_cold_boot_ssh: true,
      networking_verified: true, usb_recovery_console: true, docker_verified: true,
      same_slot_ota_verified: true, webusb_install_verified: true,
      ab_bootctrl_verified: false, cross_slot_ota_verified: false,
    };
    const evidence = {
      verified_on_real_hardware: true, verified_date: "2026-12-01", verified_by: "fixture",
      hardware_units: "synthetic", kernel_release: "7.2", notes: "Simulated checks", required_checks: checks,
      kernel_backend: "mainline", kernel_commit: verified.DEVICE_KERNEL_COMMIT, is_ab_device: true,
      boot_header_version: 4, has_init_boot: false, has_vendor_boot: true, has_vendor_kernel_boot: false,
      has_dtbo: true, avb_hash_footer: false, bootctrl_backend: "none", bootctrl_allow_slot_switch: false,
      fastboot_product: "xun", bootloader_versions: ["bl-1"],
    };
    const write = (arch?: unknown, device = "xun") => fs.writeFileSync(
      path.join(devDir, "hardware-verification.json"),
      JSON.stringify({ schema_version: 1, device, bootloader_versions: ["bl-1"], distros: { arch } })
    );
    try {
      expect(sync(profile).distroVerificationStatus.arch).toBe("experimental");
      expect(() => sync()).toThrow(/hardware-verification.json/);
      write();
      expect(() => sync()).toThrow(/distros.arch/);
      const mismatches = {
        kernel_backend: "grapheneos-6.1", kernel_commit: "b".repeat(40), is_ab_device: false,
        boot_header_version: 3, has_init_boot: true, has_vendor_boot: false, has_vendor_kernel_boot: true,
        has_dtbo: false, avb_hash_footer: true, bootctrl_backend: "gpt-ab", bootctrl_allow_slot_switch: true,
        fastboot_product: "other", bootloader_versions: ["TBD"],
      };
      for (const [key, value] of Object.entries(mismatches)) {
        for (const invalid of [undefined, value]) {
          write({ ...evidence, [key]: invalid });
          expect(() => sync()).toThrow(key);
        }
      }
      for (const versions of [[], [""], [42]]) {
        write({ ...evidence, bootloader_versions: versions });
        expect(() => sync()).toThrow(/bootloader_versions/);
      }
      write({ ...evidence, bootctrl_backend: "gpt-ab", bootctrl_allow_slot_switch: true,
        required_checks: { ...checks, ab_bootctrl_verified: true, cross_slot_ota_verified: true } });
      expect(() => sync({ ...verified, BOOTCTRL_BACKEND: "gpt-ab", BOOTCTRL_ALLOW_BOOTLOADERS: "bl-1,bl-2" }))
        .toThrow(/exactly match.*bootloader_versions/);
      for (const [key, expected] of Object.entries(checks)) {
        write({ ...evidence, required_checks: { ...checks, [key]: !expected } });
        expect(() => sync()).toThrow(key);
      }
      write({ ...evidence, verified_date: "2026-02-30" });
      expect(() => sync()).toThrow(/verified_date/);
      write({ ...evidence, notes: "TBD" });
      expect(() => sync()).toThrow(/notes/);
      write(evidence, "fake");
      expect(() => sync()).toThrow(/match device/);
      write(evidence);
      expect(() => sync(profile)).toThrow(/experimental/);
      expect(() => sync({ ...verified, IS_AB_DEVICE: "0" })).toThrow(/A\/B/);
      expect(sync().distroVerificationStatus.arch).toBe("verified");
    } finally {
      fs.rmSync(devDir, { recursive: true, force: true });
    }
  });

  it("drops acknowledgements on OS changes and refuses unsupported selections", () => {
    const initial = createInitialImageFlowState();
    const debianOnly = getDeviceProfile("pdx223")!;
    const arch = imageFlowReducer(
      { ...initial, experimentalDeviceAcked: true, sharedUserdataAcked: true },
      { type: "set_distro", distro: "arch" }
    );
    expect(arch.experimentalDeviceAcked).toBe(false);
    expect(arch.sharedUserdataAcked).toBe(false);
    expect(getEffectiveVerificationStatus(debianOnly, "debian")).toBe("verified");
    expect(getEffectiveVerificationStatus(debianOnly, "arch")).toBe("experimental");
    expect(imageSelectionProblem(arch.selection, debianOnly, [], false)).toMatch(/unavailable/);
    expect(imageFlowReducer(arch, { type: "select_device", releaseTag: "" }).selection.selectedDistro).toBe("debian");
  });

  it("handles mixed (raven) and dual-verified (flame) Debian/Arch profiles safely", () => {
    const raven = getDeviceProfile("raven")!;
    const flame = getDeviceProfile("flame")!;

    // raven: Debian verified, Arch experimental
    expect(raven.verificationStatus).toBe("verified");
    expect(raven.supportedDistros).toEqual(["debian", "arch"]);
    expect(raven.distroVerificationStatus).toEqual({ debian: "verified", arch: "experimental" });
    expect(raven.supportsKdeDesktop).toBe(false);
    expect(getEffectiveVerificationStatus(raven, "debian")).toBe("verified");
    expect(getEffectiveVerificationStatus(raven, "arch")).toBe("experimental");
    expect(supportsAutoBootctrlForSelection(raven, "release", "v0.7.0", false, "debian")).toBe(true);
    expect(supportsAutoBootctrlForSelection(raven, "release", "v0.7.0", false, "arch")).toBe(false);
    expect(supportsAutoBootctrlForSelection(raven, "local", null, true, "arch")).toBe(true);

    // flame: both Debian and Arch verified live on hardware (gpt-ab active-slot mark-boot-ok)
    expect(flame.verificationStatus).toBe("verified");
    expect(flame.supportedDistros).toEqual(["debian", "arch"]);
    expect(flame.distroVerificationStatus).toEqual({ debian: "verified", arch: "verified" });
    expect(flame.supportsKdeDesktop).toBe(false);
    expect(getEffectiveVerificationStatus(flame, "debian")).toBe("verified");
    expect(getEffectiveVerificationStatus(flame, "arch")).toBe("verified");
    expect(supportsAutoBootctrlForSelection(flame, "release", "v0.7.0", false, "debian")).toBe(true);
    expect(supportsAutoBootctrlForSelection(flame, "release", "v0.7.0", false, "arch")).toBe(true);
    expect(supportsAutoBootctrlForSelection(flame, "local", null, false, "arch")).toBe(true);

    const baseSlots = {
      a: { slot: "a" as const, successful: "yes", unbootable: "no", retryCount: "7" },
      b: { slot: "b" as const, successful: "yes", unbootable: "no", retryCount: "7" },
    };
    const ravenParts = {
      boot_a: raven.partitionLimits.boot, boot_b: raven.partitionLimits.boot,
      vendor_boot_a: raven.partitionLimits.vendor_boot, vendor_boot_b: raven.partitionLimits.vendor_boot,
      dtbo_a: raven.partitionLimits.dtbo, dtbo_b: raven.partitionLimits.dtbo,
      userdata: 100 * 1024 * 1024 * 1024,
    };
    const ravenDeb = evaluatePreflight({
      device: raven, distro: "debian", product: "raven", isUserspace: false, unlocked: true,
      slotCount: 2, currentSlot: "a", slots: baseSlots, versionBootloader: raven.allowedBootloaders[0]!,
      versionBaseband: "", maxDownloadSize: 256 * 1024 * 1024, partitionSizes: ravenParts, serialno: "AABBCC112233",
    });
    expect(ravenDeb.recommendedSlot).toBe("a");
    expect(ravenDeb.bootloaderAllowlistStatus).toBe("matched");

    const ravenArch = evaluatePreflight({
      device: raven, distro: "arch", product: "raven", isUserspace: false, unlocked: true,
      slotCount: 2, currentSlot: "b", slots: baseSlots, versionBootloader: raven.allowedBootloaders[0]!,
      versionBaseband: "", maxDownloadSize: 256 * 1024 * 1024, partitionSizes: ravenParts, serialno: "AABBCC112233",
    });
    expect(ravenArch.recommendedSlot).toBe("b");
    expect(ravenArch.bootloaderAllowlistStatus).toBe("matched");
    expect(ravenArch.warnings.join(" ")).toContain("BOOTCTRL_BACKEND=none");

    // Unlisted bootloader must still report mismatched and warn even when Arch is selected
    const ravenArchBadBl = evaluatePreflight({
      device: raven, distro: "arch", product: "raven", isUserspace: false, unlocked: true,
      slotCount: 2, currentSlot: "b", slots: baseSlots, versionBootloader: "slider-untested-999",
      versionBaseband: "", maxDownloadSize: 256 * 1024 * 1024, partitionSizes: ravenParts, serialno: "AABBCC112233",
    });
    expect(ravenArchBadBl.bootloaderAllowlistStatus).toBe("mismatched");
    expect(ravenArchBadBl.warnings.join(" ")).toContain("isn't on the tested list");
    expect(ravenArchBadBl.warnings.join(" ")).toContain("BOOTCTRL_BACKEND=none");

    // Boot-only with Arch selected keeps existing rootfs and must not claim BOOTCTRL_BACKEND=none is shipped
    const ravenArchBootOnly = evaluatePreflight({
      device: raven, distro: "arch", bootOnly: true, product: "raven", isUserspace: false, unlocked: true,
      slotCount: 2, currentSlot: "b", slots: baseSlots, versionBootloader: raven.allowedBootloaders[0]!,
      versionBaseband: "", maxDownloadSize: 256 * 1024 * 1024, partitionSizes: ravenParts, serialno: "AABBCC112233",
    });
    expect(ravenArchBootOnly.bootOnly).toBe(true);
    expect(ravenArchBootOnly.recommendedSlot).toBe("b");
    expect(ravenArchBootOnly.warnings.join(" ")).not.toContain("BOOTCTRL_BACKEND=none");

    const flameParts = {
      boot_a: flame.partitionLimits.boot, boot_b: flame.partitionLimits.boot,
      dtbo_a: flame.partitionLimits.dtbo, dtbo_b: flame.partitionLimits.dtbo,
      userdata: 100 * 1024 * 1024 * 1024,
    };
    const flameArch = evaluatePreflight({
      device: flame, distro: "arch", product: "flame", isUserspace: false, unlocked: true,
      slotCount: 2, currentSlot: "b", slots: baseSlots, versionBootloader: flame.allowedBootloaders[0]!,
      versionBaseband: "", maxDownloadSize: 256 * 1024 * 1024, partitionSizes: flameParts, serialno: "DDEEFF445566",
    });
    expect(flameArch.recommendedSlot).toBe("b");
    expect(flameArch.bootloaderAllowlistStatus).toBe("matched");
    expect(flameArch.warnings.join(" ")).not.toContain("BOOTCTRL_BACKEND=none");

    const cfg = createDefaultConfig();
    const sha = "a".repeat(64);
    const frigateOnArch = validateHeadlessConfig(
      { ...cfg, customize: true, frigate: { ...cfg.frigate, enabled: true, pinnedRef: "v0.7.0", pinnedArchiveSha256: sha } },
      { deviceCodename: "raven", deviceSoc: "gs101", distro: "arch", frigateSupported: false }
    );
    expect(frigateOnArch.valid).toBe(false);
    expect(frigateOnArch.errors.join(" ")).toMatch(/Frigate.*Debian only/);

    const kismetOnArch = validateHeadlessConfig(
      { ...cfg, customize: true, kismet: { ...cfg.kismet, enabled: true, pinnedRef: "v0.7.0", pinnedArchiveSha256: sha } },
      { deviceCodename: "flame", deviceSoc: "sm8150", distro: "arch", kismetSupported: false }
    );
    expect(kismetOnArch.valid).toBe(false);
    expect(kismetOnArch.errors.join(" ")).toMatch(/Kismet.*Debian only/);
  });
});
