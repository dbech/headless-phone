import { describe, expect, it } from "vitest";
import { FastbootProtocolError, WebUsbFastbootClient } from "../src/fastboot/client";
import {
  assertAllowedFlashPartition,
  assertBootBundleDeviceMatch,
  assertSafeFastbootCommand,
  FastbootGuardrailError,
  validateLooseBootImages,
} from "../src/fastboot/guardrails";
import { evaluatePreflight, isFastbootUnlocked, predictFallbackHostname, runFastbootPreflight } from "../src/fastboot/preflight";
import {
  AVB_EMPTY_RELEASE_STRING,
  AVB_EMPTY_VBMETA_SIZE,
  AVB_FLAGS_DISABLE_BOTH,
  AVB_VBMETA_FLAGS_OFFSET,
  createEmptyDisabledVbmeta,
  inspectVbmetaImage,
  patchVbmetaDisableVerityAndVerification,
} from "../src/fastboot/vbmeta";
import { getDeviceProfile } from "../src/types/devices";
import { createInitialImageFlowState, imageFlowReducer, imageSelectionProblem } from "../src/types/image-selection";

function makeFakeVbmeta(size = 4096, flags = 0): Uint8Array {
  const buf = new Uint8Array(size);
  buf.set(new TextEncoder().encode("AVB0"), 0);
  const view = new DataView(buf.buffer);
  view.setUint32(4, 1, false); // avb major 1
  view.setUint32(8, 2, false); // avb minor 2
  view.setBigUint64(12, 512n, false); // auth block size (64-byte aligned)
  view.setBigUint64(20, 1024n, false); // aux block size (64-byte aligned)
  view.setUint32(AVB_VBMETA_FLAGS_OFFSET, flags, false);
  buf.set(new TextEncoder().encode("avbtool 1.2.0"), 128);
  return buf;
}

describe("Fastboot safety guardrails", () => {
  it("allows expected slotted boot + userdata commands", () => {
    for (const cmd of [
      "getvar:product",
      "getvar:slot-successful:b",
      "getvar:partition-size:boot_a",
      "download:00010000",
      "flash:vbmeta_b",
      "flash:boot_b",
      "flash:init_boot_b",
      "flash:vendor_boot_b",
      "flash:dtbo_b",
      "flash:userdata",
      "set_active:b",
      "reboot",
      "reboot-bootloader",
    ]) {
      expect(() => assertSafeFastbootCommand(cmd)).not.toThrow();
    }
  });

  it("hard-blocks dangerous operations and firmware partitions", () => {
    for (const cmd of [
      "erase:userdata",
      "format:userdata",
      "oem uart enable",
      "flashing unlock",
      "flash:super",
      "flash:metadata",
      "flash:misc",
      "flash:devinfo",
      "flash:bootloader",
      "flash:bootloader_a",
      "flash:radio",
      "flash:persist",
      "flash:efs",
      "flash:vbmeta",
      "set_active:c",
      "download:00000000",
    ]) {
      expect(() => assertSafeFastbootCommand(cmd)).toThrow(FastbootGuardrailError);
    }
    expect(() => assertAllowedFlashPartition("super")).toThrow(FastbootGuardrailError);
  });

  it("validates boot bundle device metadata from boot-manifest.json and build-info.txt", () => {
    expect(() =>
      assertBootBundleDeviceMatch("raven", '{"device":"raven"}', "DEVICE=raven\nKERNEL_BACKEND=grapheneos-6.1\n")
    ).not.toThrow();
    expect(() => assertBootBundleDeviceMatch("raven", undefined, undefined)).not.toThrow();
    expect(() => assertBootBundleDeviceMatch("raven", '{"device":"oriole"}', undefined)).toThrow(
      /boot-manifest\.json targets 'oriole'/
    );
    expect(() => assertBootBundleDeviceMatch("raven", undefined, "DEVICE=oriole\n")).toThrow(
      /build-info\.txt targets 'oriole'/
    );
    expect(() => assertBootBundleDeviceMatch("raven", "{not-json", undefined)).toThrow(
      /invalid boot-manifest\.json/
    );
  });
});

describe("AVB0 vbmeta header validation & flag patching", () => {
  it("validates AVB0 bounds and patches offset 120 flags |= 0x03", () => {
    const raw = makeFakeVbmeta(4096, 0);
    const { patched, inspection } = patchVbmetaDisableVerityAndVerification(raw, 65536);
    expect(inspection.valid).toBe(true);
    expect(inspection.originalFlags).toBe(0);
    expect(inspection.patchedFlags).toBe(3);
    expect(inspection.releaseString).toBe("avbtool 1.2.0");
    // Original buffer untouched; patched has 0x03 at big-endian uint32 offset 120 (byte 123)
    expect(raw[123]).toBe(0);
    expect(patched[123]).toBe(3);
    expect(new DataView(patched.buffer).getUint32(AVB_VBMETA_FLAGS_OFFSET, false)).toBe(3);
  });

  it("generates a 4 KiB empty AVB0 vbmeta with flags=0x03 and zero proprietary bytes", () => {
    const bytes = createEmptyDisabledVbmeta();
    const inspection = inspectVbmetaImage(bytes, 65536);
    expect(bytes.byteLength).toBe(AVB_EMPTY_VBMETA_SIZE);
    expect(new TextDecoder("ascii").decode(bytes.subarray(0, 4))).toBe("AVB0");
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    expect(view.getUint32(4, false)).toBe(1);
    expect(view.getUint32(8, false)).toBe(0);
    expect(view.getBigUint64(12, false)).toBe(0n);
    expect(view.getBigUint64(20, false)).toBe(0n);
    expect(view.getUint32(28, false)).toBe(0);
    expect(view.getBigUint64(112, false)).toBe(0n);
    expect(view.getUint32(AVB_VBMETA_FLAGS_OFFSET, false)).toBe(AVB_FLAGS_DISABLE_BOTH);
    expect(view.getUint32(124, false)).toBe(0);
    expect(inspection.valid).toBe(true);
    expect(inspection.avbVersionMajor).toBe(1);
    expect(inspection.avbVersionMinor).toBe(0);
    expect(inspection.algorithmType).toBe(0);
    expect(inspection.originalFlags).toBe(3);
    expect(inspection.patchedFlags).toBe(3);
    expect(inspection.releaseString).toBe(AVB_EMPTY_RELEASE_STRING);
    // All padding bytes after the 256-byte header must be zero.
    expect(bytes.subarray(256).every((b) => b === 0)).toBe(true);
    expect(() => inspectVbmetaImage(bytes, 2048)).toThrow(/exceeds/);
  });

  it("rejects non-AVB0, truncated, and oversized vbmeta images", () => {
    expect(() => inspectVbmetaImage(new Uint8Array(4096))).toThrow(/AVB0/);
    const truncated = makeFakeVbmeta(4096);
    // Declare aux block larger than file
    new DataView(truncated.buffer).setBigUint64(20, 8192n, false);
    expect(() => inspectVbmetaImage(truncated)).toThrow(/Truncated/);
    expect(() => inspectVbmetaImage(makeFakeVbmeta(4096), 2048)).toThrow(/exceeds/);
  });
});

interface MockUsbConfig {
  responses: string[];
  shortWriteOnTransfer?: number;
  stallOnIn?: number;
}

function createMockUsbDevice(cfg: MockUsbConfig): { device: USBDevice; sentCommands: string[] } {
  const sentCommands: string[] = [];
  let outCalls = 0;
  let inCalls = 0;
  let respIdx = 0;
  let opened = false;

  const mock = {
    get opened() {
      return opened;
    },
    manufacturerName: "Google",
    productName: "Android Bootloader",
    configuration: { configurationValue: 1 },
    configurations: [
      {
        configurationValue: 1,
        interfaces: [
          {
            interfaceNumber: 0,
            alternates: [
              {
                alternateSetting: 0,
                interfaceClass: 0xff,
                interfaceSubclass: 0x42,
                interfaceProtocol: 0x03,
                endpoints: [
                  { direction: "in", type: "bulk", endpointNumber: 1 },
                  { direction: "out", type: "bulk", endpointNumber: 2 },
                ],
              },
            ],
          },
        ],
      },
    ],
    open: async () => {
      opened = true;
    },
    close: async () => {
      opened = false;
    },
    selectConfiguration: async () => undefined,
    claimInterface: async () => undefined,
    releaseInterface: async () => undefined,
    selectAlternateInterface: async () => undefined,
    transferOut: async (_ep: number, data: BufferSource) => {
      outCalls += 1;
      const bytes =
        data instanceof ArrayBuffer
          ? new Uint8Array(data)
          : new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
      if (bytes.byteLength <= 64) {
        sentCommands.push(new TextDecoder().decode(bytes));
      }
      if (cfg.shortWriteOnTransfer === outCalls) {
        return { status: "ok", bytesWritten: Math.max(0, bytes.byteLength - 1) } as USBOutTransferResult;
      }
      return { status: "ok", bytesWritten: bytes.byteLength } as USBOutTransferResult;
    },
    transferIn: async () => {
      inCalls += 1;
      if (cfg.stallOnIn === inCalls) {
        return { status: "stall", data: new DataView(new ArrayBuffer(0)) } as USBInTransferResult;
      }
      const next = cfg.responses[respIdx++] ?? "OKAY";
      const encoded = new TextEncoder().encode(next);
      return {
        status: "ok",
        data: new DataView(encoded.buffer, encoded.byteOffset, encoded.byteLength),
      } as USBInTransferResult;
    },
  };

  return { device: mock as unknown as USBDevice, sentCommands };
}

describe("WebUSB fastboot protocol client & uncertain-state handling", () => {
  it("executes slot-bound flash plan, verifies current-slot read-back, then reboots", async () => {
    const { device, sentCommands } = createMockUsbDevice({
      responses: [
        "DATA00000008",
        "OKAY",
        "INFOflashing boot_b",
        "OKAY",
        "OKAY", // set_active:b
        "OKAYb", // getvar:current-slot verification
        "OKAY", // reboot
      ],
    });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    await client.executeSlotBoundFlashPlan({
      slot: "b",
      rebootAfter: true,
      steps: [
        {
          partition: "boot_b",
          label: "boot_b",
          totalBytes: 8,
          rawBytes: new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8]),
        },
      ],
    });

    expect(sentCommands).toContain("download:00000008");
    expect(sentCommands).toContain("flash:boot_b");
    expect(sentCommands).toContain("set_active:b");
    expect(sentCommands).toContain("getvar:current-slot");
    expect(sentCommands).toContain("reboot");
    expect(client.sessionState).toBe("disconnected");
  });

  it("transitions to terminal uncertain state on DATA length mismatch or short USB OUT transfer", async () => {
    const { device } = createMockUsbDevice({
      responses: ["DATA00000010"], // wrong length (16 instead of 8)
    });
    const client = new WebUsbFastbootClient();
    expect(client.sessionId).toBe(0);
    await client.connectDevice(device);
    const firstSession = client.sessionId;
    expect(firstSession).toBeGreaterThan(0);

    await expect(client.downloadBuffer(new Uint8Array(8))).rejects.toMatchObject({
      name: "FastbootProtocolError",
      code: "UNCERTAIN",
    } satisfies Partial<FastbootProtocolError>);
    expect(client.sessionState).toBe("uncertain");
    expect(client.sessionId).toBe(0);
    expect(device.opened).toBe(false);

    // Subsequent commands refused while uncertain
    await expect(client.getVar("product")).rejects.toMatchObject({ code: "UNCERTAIN" });

    // Reconnecting allocates a strictly newer session ID
    const { device: device2 } = createMockUsbDevice({ responses: [] });
    await client.connectDevice(device2);
    expect(client.sessionId).toBeGreaterThan(firstSession);
    await client.disconnect();
    expect(client.sessionId).toBe(0);
  });

  it("transitions to uncertain state on short USB transferOut", async () => {
    const { device } = createMockUsbDevice({
      responses: ["OKAYraven"],
      shortWriteOnTransfer: 1,
    });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    await expect(client.getVar("product")).rejects.toMatchObject({ code: "UNCERTAIN" });
    expect(client.sessionState).toBe("uncertain");
  });

  it("transitions to uncertain state if payload iterator throws mid-download", async () => {
    const { device } = createMockUsbDevice({
      responses: ["DATA00000008"],
    });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    async function* failingSlices() {
      yield new Uint8Array([1, 2, 3, 4]);
      throw new Error("worker stream closed");
    }

    await expect(client.downloadStream(8, failingSlices())).rejects.toMatchObject({ code: "UNCERTAIN" });
    expect(client.sessionState).toBe("uncertain");
    expect(device.opened).toBe(false);
  });

  it("rejects empty or max-download-size overflowing payloads before touching USB", async () => {
    const { device, sentCommands } = createMockUsbDevice({ responses: [] });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    await expect(
      client.executeSlotBoundFlashPlan({
        slot: "b",
        rebootAfter: false,
        maxDownloadSize: 16,
        steps: [
          { partition: "boot_b", label: "boot_b", totalBytes: 8, rawBytes: new Uint8Array(8) },
          { partition: "vendor_boot_b", label: "vendor_boot_b", totalBytes: 0, rawBytes: new Uint8Array(0) },
        ],
      })
    ).rejects.toThrow(/empty \(0-byte\)/);
    expect(sentCommands).toEqual([]);

    await expect(
      client.executeSlotBoundFlashPlan({
        slot: "b",
        rebootAfter: false,
        maxDownloadSize: 16,
        steps: [
          { partition: "boot_b", label: "boot_b", totalBytes: 32, rawBytes: new Uint8Array(32) },
        ],
      })
    ).rejects.toThrow(/exceeds max-download-size/);
    expect(sentCommands).toEqual([]);
  });
});

describe("Preflight & anti-rollback evaluation", () => {
  const raven = getDeviceProfile("raven")!;
  const oriole = getDeviceProfile("oriole")!;

  const baseInput = {
    device: raven,
    product: "raven",
    isUserspace: false,
    unlocked: true,
    slotCount: 2,
    currentSlot: "a" as const,
    slots: {
      a: { slot: "a" as const, successful: "yes", unbootable: "no", retryCount: "7" },
      b: { slot: "b" as const, successful: "yes", unbootable: "no", retryCount: "7" },
    },
    versionBootloader: "slider-17.0-15681480",
    versionBaseband: "g5123b",
    usbSessionId: 42,
    maxDownloadSize: 256 * 1024 * 1024,
    partitionSizes: { boot_b: 67108864, userdata: 100 * 1024 * 1024 * 1024 },
    serialno: "1A2B3C99F0E1",
  };

  it("recommends the verified active slot with no warnings when bootloader matches", () => {
    const matched = evaluatePreflight(baseInput);
    expect(matched.blockingErrors).toEqual([]);
    expect(matched.warnings).toEqual([]);
    expect(matched.deviceCodename).toBe("raven");
    expect(matched.usbSessionId).toBe(42);
    expect(matched.bootloaderAllowlistStatus).toBe("matched");
    expect(matched.recommendedSlot).toBe("a");
    expect(matched.predictedFallbackHostname).toBe("raven-99f0e1");
  });

  it("warns in plain language when active bootloader does not match tested versions", () => {
    const mismatched = evaluatePreflight({
      ...baseInput,
      versionBootloader: "slider-16.0-11111111",
    });
    expect(mismatched.blockingErrors).toEqual([]);
    expect(mismatched.bootloaderAllowlistStatus).toBe("mismatched");
    expect(mismatched.warnings.length).toBe(1);
    expect(mismatched.warnings[0]).toMatch(/slider-16\.0-11111111/);
    expect(mismatched.warnings[0]).not.toMatch(/BOOTCTRL_ALLOW_BOOTLOADERS|update-firmware\.py/);
  });

  it("blocks product mismatch, locked bootloader, and userspace fastbootd", () => {
    const bad = evaluatePreflight({
      ...baseInput,
      product: "oriole",
      unlocked: false,
      isUserspace: true,
    });
    expect(bad.blockingErrors.length).toBe(3);
  });

  it("flags oriole as experimental without automatic boot-success marking", () => {
    const report = evaluatePreflight({
      ...baseInput,
      device: oriole,
      product: "oriole",
    });
    expect(report.blockingErrors).toEqual([]);
    expect(report.bootloaderAllowlistStatus).toBe("unverified_device");
    expect(report.warnings.some((w) => w.includes("experimental profile"))).toBe(true);
    expect(predictFallbackHostname("oriole", "AB-123456")).toBe("oriole-123456");
  });

  it("defaults vbmeta to auto, guards mode switches, and binds custom vbmeta consent to its file", () => {
    const fileA = new File(["vbmeta-a"], "vbmeta-a.img");
    const fileB = new File(["vbmeta-b"], "vbmeta-b.img");
    const bytesA = makeFakeVbmeta();
    const bytesB = makeFakeVbmeta();
    const inspA = inspectVbmetaImage(bytesA);
    const inspB = inspectVbmetaImage(bytesB);

    let state = createInitialImageFlowState();
    expect(state.selection.vbmeta.mode).toBe("auto");

    // Stale set_vbmeta and set_vbmeta_attested are ignored in auto mode
    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: fileA, bytes: bytesA, inspection: inspA, error: null, consented: false },
    });
    expect(state.selection.vbmeta.file).toBeNull();
    state = imageFlowReducer(state, { type: "set_vbmeta_attested", attested: true });
    expect(state.vbmetaAttested).toBe(false);

    // Switch to custom mode: blocks Configure until a valid stock vbmeta.img is selected and consented
    state = imageFlowReducer(state, { type: "set_release_tag", tag: "v0.1.0", onlyIfEmpty: true });
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "custom" });
    expect(imageSelectionProblem(state.selection, raven, [], false)).toMatch(/stock vbmeta\.img/i);

    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: fileA, bytes: bytesA, inspection: inspA, error: null, consented: false },
    });
    state = imageFlowReducer(state, { type: "set_boot_only", bootOnly: true });
    expect(state.selection.selectedReleaseTag).toBe("v0.1.0");
    expect(state.selection.vbmeta.file).toBe(fileA);
    expect(state.selection.bootOnly).toBe(true);
    expect(imageSelectionProblem(state.selection, raven, [], false)).toMatch(/consent/i);

    // Switching back from boot-only clears sharedUserdataAcked
    state = imageFlowReducer(state, { type: "set_shared_userdata_acked", acked: true });
    state = imageFlowReducer(state, { type: "set_boot_only", bootOnly: false });
    expect(state.sharedUserdataAcked).toBe(false);

    // Consent for fileA is ignored if fileB is now active
    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: fileB, bytes: bytesB, inspection: inspB, error: null, consented: false },
    });
    state = imageFlowReducer(state, { type: "set_vbmeta_consent", file: fileA, consented: true });
    expect(state.selection.vbmeta.consented).toBe(false);

    // Consent for active fileB succeeds
    state = imageFlowReducer(state, { type: "set_vbmeta_consent", file: fileB, consented: true });
    expect(state.selection.vbmeta.consented).toBe(true);

    // Switching to skip clears custom vbmeta file/consent and allows vbmetaAttested
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "skip" });
    expect(state.selection.vbmeta.file).toBeNull();
    expect(state.selection.vbmeta.bytes).toBeNull();
    expect(state.selection.vbmeta.consented).toBe(false);
    expect(state.vbmetaAttested).toBe(false);
    state = imageFlowReducer(state, { type: "set_vbmeta_attested", attested: true });
    expect(state.vbmetaAttested).toBe(true);

    // Switching devices preserves skip mode while clearing attestation
    state = imageFlowReducer(state, { type: "select_device", releaseTag: "v0.2.0" });
    expect(state.selection.vbmeta.mode).toBe("skip");
    expect(state.vbmetaAttested).toBe(false);

    // Switching devices in custom mode preserves mode while clearing device-specific file/consent
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "custom" });
    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: fileB, bytes: bytesB, inspection: inspB, error: null, consented: false },
    });
    state = imageFlowReducer(state, { type: "set_vbmeta_consent", file: fileB, consented: true });
    state = imageFlowReducer(state, { type: "select_device", releaseTag: "v0.2.0" });
    expect(state.selection.vbmeta.mode).toBe("custom");
    expect(state.selection.vbmeta.file).toBeNull();
    expect(state.selection.vbmeta.consented).toBe(false);

    // Switching back to auto clears vbmetaAttested
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "auto" });
    expect(state.vbmetaAttested).toBe(false);
  });

  it("loads malmo with Motorola unlock metadata and enforces verification invariants across catalog", () => {
    const malmo = getDeviceProfile("malmo");
    expect(malmo).toBeDefined();
    expect(malmo!.usbVendorId).toBe("22b8");
    expect(malmo!.unlockMethod).toBe("motorola-portal");
    expect(malmo!.hasInitBoot).toBe(true);
    expect(malmo!.hasVendorBoot).toBe(true);
    expect(malmo!.hasDtbo).toBe(true);
    expect(malmo!.cameras).toEqual([]);
    expect(malmo!.hardwareVerified).toBe(malmo!.verificationStatus === "verified");

    expect(raven.verificationStatus).toBe("verified");
    expect(raven.hardwareVerified).toBe(true);
    expect(raven.hardwareVerificationDate).toBe("2026-12-03");
    expect(raven.usbVendorId).toBe("18d1");
    expect(raven.unlockMethod).toBe("standard-fastboot");
  });

  it("clears local files when switching devices and validates loose boot image headers", () => {
    const fakeBoot = new File([new Uint8Array(64)], "boot.img");
    const fakeUserdata = new File([new Uint8Array(64)], "userdata.simg");
    let state = createInitialImageFlowState();
    state = imageFlowReducer(state, { type: "set_mode", mode: "local" });
    state = imageFlowReducer(state, { type: "set_local_file", field: "bootImgFile", file: fakeBoot });
    state = imageFlowReducer(state, { type: "set_local_file", field: "userdataFile", file: fakeUserdata });
    expect(state.selection.local.bootImgFile).toBe(fakeBoot);
    expect(state.selection.local.userdataFile).toBe(fakeUserdata);

    // Switching devices MUST clear device-specific local boot/userdata files
    state = imageFlowReducer(state, { type: "select_device", releaseTag: "" });
    expect(state.selection.local.bootImgFile).toBeNull();
    expect(state.selection.local.userdataFile).toBeNull();

    const makeAndroidHdr = (headerVer: number, kSize: number, rdSize: number) => {
      const buf = new Uint8Array(4096);
      buf.set(new TextEncoder().encode("ANDROID!"), 0);
      const v = new DataView(buf.buffer);
      v.setUint32(8, kSize, true);
      v.setUint32(12, rdSize, true);
      v.setUint32(40, headerVer, true);
      return buf;
    };
    const makeVbootHdr = (headerVer: number) => {
      const buf = new Uint8Array(4096);
      buf.set(new TextEncoder().encode("VNDRBOOT"), 0);
      new DataView(buf.buffer).setUint32(8, headerVer, true);
      return buf;
    };
    const makeDtbo = () => {
      const buf = new Uint8Array(64);
      new DataView(buf.buffer).setUint32(0, 0xd7b7ab1e, false);
      return buf;
    };

    const malmo = getDeviceProfile("malmo")!;
    // Pixel raven boot.img (has ramdisk) MUST be rejected for malmo (split init_boot)
    expect(() =>
      validateLooseBootImages(malmo, {
        bootImg: makeAndroidHdr(4, 1024, 512),
        initBootImg: makeAndroidHdr(4, 0, 512),
        vendorBootImg: makeVbootHdr(4),
        dtboImg: makeDtbo(),
      })
    ).toThrow(/split init_boot/);

    // Valid malmo loose image set passes
    expect(() =>
      validateLooseBootImages(malmo, {
        bootImg: makeAndroidHdr(4, 1024, 0),
        initBootImg: makeAndroidHdr(4, 0, 512),
        vendorBootImg: makeVbootHdr(4),
        dtboImg: makeDtbo(),
      })
    ).not.toThrow();
  });

  it("evaluates AOSP unlocked and Motorola securestate fail-closed (scoped and non-contradictory)", async () => {
    expect(isFastbootUnlocked("yes", null)).toBe(true);
    expect(isFastbootUnlocked("no", "flashing_unlocked", { allowMotorolaSecurestate: true })).toBe(false);
    // Contradictory unlocked=yes + securestate=oem_locked MUST fail closed
    expect(isFastbootUnlocked("yes", "oem_locked", { allowMotorolaSecurestate: true })).toBe(false);
    // Motorola fallback refused unless explicitly scoped
    expect(isFastbootUnlocked(null, "flashing_unlocked")).toBe(false);
    expect(isFastbootUnlocked(null, "flashing_unlocked", { allowMotorolaSecurestate: true })).toBe(true);
    expect(isFastbootUnlocked("", "unlocked", { allowMotorolaSecurestate: true })).toBe(true);
    expect(isFastbootUnlocked(null, "oem_locked", { allowMotorolaSecurestate: true })).toBe(false);

    const malmo = getDeviceProfile("malmo")!;
    const locked = evaluatePreflight({
      ...baseInput,
      device: malmo,
      product: "malmo",
      unlocked: false,
      securestate: "oem_locked",
    });
    expect(locked.blockingErrors.some((e) => e.includes("Motorola Bootloader Unlock Portal"))).toBe(true);
    expect(locked.blockingErrors.some((e) => e.includes("fastboot oem get_unlock_data"))).toBe(true);

    // Live runFastbootPreflight against a mock Motorola device that returns FAILnot found for unlocked
    const { device } = createMockUsbDevice({
      responses: [
        "OKAYmalmo", // product
        "FAILnot found", // is-userspace
        "FAILnot found", // unlocked (unsupported on Motorola MBM)
        "OKAYflashing_unlocked", // securestate
        "OKAY2", // slot-count
        "OKAYa", // current-slot
        "OKAYyes", // slot-successful:a
        "OKAYno", // slot-unbootable:a
        "OKAY7", // slot-retry-count:a
        "OKAYyes", // slot-successful:b
        "OKAYno", // slot-unbootable:b
        "OKAY7", // slot-retry-count:b
        "OKAYMBM-3.0-malmo-test", // version-bootloader
        "OKAYM6375", // version-baseband
        "OKAYZY22MALMO1", // serialno
        "OKAY0x10000000", // max-download-size
        "OKAY0x6000000", // boot_a
        "OKAY0x6000000", // boot_b
        "OKAY0x6000000", // vendor_boot_a
        "OKAY0x6000000", // vendor_boot_b
        "OKAY0x800000", // dtbo_a
        "OKAY0x800000", // dtbo_b
        "OKAY0x10000", // vbmeta_a
        "OKAY0x10000", // vbmeta_b
        "OKAY0x1000000000", // userdata
        "OKAY0x800000", // init_boot_a
        "OKAY0x800000", // init_boot_b
      ],
    });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);
    const report = await runFastbootPreflight(client, malmo);
    expect(report.product).toBe("malmo");
    expect(report.unlocked).toBe(true);
    expect(report.securestate).toBe("flashing_unlocked");
    expect(report.blockingErrors).toEqual([]);
    expect(report.bootloaderAllowlistStatus).toBe("unverified_device");
    expect(report.partitionSizes.init_boot_a).toBe(0x800000);
    expect(report.predictedFallbackHostname).toBe("malmo-malmo1");

    // Non-unsupported FAIL error on getvar:unlocked MUST stay locked (never fall back to securestate!)
    const { device: errDev } = createMockUsbDevice({
      responses: [
        "OKAYmalmo",
        "FAILnot found",
        "FAILinternal command error", // NOT an unsupported-variable response!
        "OKAYflashing_unlocked",
        "OKAY2",
        "OKAYa",
        "OKAYyes", "OKAYno", "OKAY7",
        "OKAYyes", "OKAYno", "OKAY7",
        "OKAYMBM-3.0-malmo-test",
        "OKAYM6375",
        "OKAYZY22MALMO1",
        "OKAY0x10000000",
      ],
    });
    const errClient = new WebUsbFastbootClient();
    await errClient.connectDevice(errDev);
    const errReport = await runFastbootPreflight(errClient, malmo);
    expect(errReport.unlocked).toBe(false);
    expect(errReport.blockingErrors.some((e) => e.includes("locked"))).toBe(true);
  });

  it("enforces strict env grammar and hardware-verification gate in web/scripts/sync-devices.mjs", async () => {
    const syncMod = await import("../scripts/sync-devices.mjs");

    // Rejects `export` and duplicate assignments in device.env
    expect(() =>
      syncMod.parseEnvFile('BOOTCTRL_BACKEND="devinfo"\nexport BOOTCTRL_BACKEND=bcb\n')
    ).toThrow(/invalid variable name/);
    expect(() =>
      syncMod.parseEnvFile('BOOTCTRL_BACKEND="devinfo"\nBOOTCTRL_BACKEND="bcb"\n')
    ).toThrow(/duplicate assignment/);

    // Rejects backend mismatch, untested bootloader, array device, and non-A/B verified bypass
    const errs = syncMod.validateHardwareVerificationRecord(
      {
        schema_version: 1,
        device: ["malmo"],
        verified_on_real_hardware: false,
        verified_date: "2026-12-05",
        verified_by: "TODO",
        hardware_units: "Unit 1",
        kernel_backend: "grapheneos-6.1",
        kernel_commit: "deadbeef",
        is_ab_device: true,
        boot_header_version: 4,
        bootctrl_backend: "gpt-ab",
        bootloader_versions: ["MBM-3.0-1"],
        fastboot_product: "malmo",
        kernel_release: "6.1.145",
        required_checks: {
          bootloader_unlocked: true,
          stage1_initramfs_boot: true,
          debian_cold_boot_ssh: true,
          networking_verified: true,
          usb_recovery_console: true,
          ab_bootctrl_verified: true,
          docker_verified: false,
        },
        notes: "Pending",
      },
      {
        codename: "malmo",
        kernelBackend: "motorola-6.1",
        expectedKernelCommit: "e84e985ceaffdd728f2c71e0b551ad3ce13a05ea",
        bootHeaderVersion: 4,
        bootctrlBackend: "bcb",
        allowedBootloaders: ["MBM-3.0-1", "MBM-3.0-untested"],
        isAb: true,
      }
    );
    expect(errs.some((e) => e.includes("device must be a string"))).toBe(true);
    expect(errs.some((e) => e.includes("verified_on_real_hardware"))).toBe(true);
    expect(errs.some((e) => e.includes("placeholder"))).toBe(true);
    expect(errs.some((e) => e.includes("kernel_backend"))).toBe(true);
    expect(errs.some((e) => e.includes("kernel_commit"))).toBe(true);
    expect(errs.some((e) => e.includes("bootctrl_backend"))).toBe(true);
    expect(errs.some((e) => e.includes("docker_verified"))).toBe(true);
    expect(errs.some((e) => e.includes("BOOTCTRL_ALLOW_BOOTLOADERS must exactly match"))).toBe(true);

    // Non-A/B (isAb: false) cannot be marked verified on the WebUSB installer
    const nonAbErrs = syncMod.validateHardwareVerificationRecord(
      {
        schema_version: 1,
        device: "malmo",
        verified_on_real_hardware: true,
        verified_date: "2026-12-05",
        verified_by: "tester",
        hardware_units: "Unit 1",
        kernel_backend: "motorola-6.1",
        kernel_commit: "e84e985ceaffdd728f2c71e0b551ad3ce13a05ea",
        is_ab_device: false,
        boot_header_version: 4,
        bootctrl_backend: "none",
        bootloader_versions: [],
        fastboot_product: "malmo",
        kernel_release: "6.1.145",
        required_checks: {
          bootloader_unlocked: true,
          stage1_initramfs_boot: true,
          debian_cold_boot_ssh: true,
          networking_verified: true,
          usb_recovery_console: true,
          ab_bootctrl_verified: true,
          docker_verified: true,
        },
        notes: "Tested.",
      },
      {
        codename: "malmo",
        kernelBackend: "motorola-6.1",
        expectedKernelCommit: "e84e985ceaffdd728f2c71e0b551ad3ce13a05ea",
        bootHeaderVersion: 4,
        bootctrlBackend: "none",
        allowedBootloaders: [],
        isAb: false,
      }
    );
    expect(nonAbErrs.some((e) => e.includes("IS_AB_DEVICE=0"))).toBe(true);
  });
});
