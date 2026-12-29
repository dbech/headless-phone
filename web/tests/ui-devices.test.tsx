// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FirstBootSettings } from "../src/components/FirstBootSettings";
import { ImageSource } from "../src/components/ImageSource";
import { InstallStep, formatBootSetLogEntry, resolveOutcomeFactoryUser } from "../src/components/InstallStep";
import { createDefaultConfig, validateHeadlessConfig, type HeadlessConfig } from "../src/config/schema";
import { WebUsbFastbootClient, type FastbootLogEntry } from "../src/fastboot/client";
import type { PreflightReport } from "../src/fastboot/preflight";
import { getDeviceProfile, type DeviceProfile } from "../src/types/devices";
import { createInitialImageSelection } from "../src/types/image-selection";
import type { ImagePipelineClient } from "../src/workers/client";

afterEach(() => {
  cleanup();
});

const raven = getDeviceProfile("raven")!;

it.each(["arch", "debian"] as const)("guides unseeded xun users through USB serial on %s", (selectedDistro) => {
  render(
    <InstallStep
      device={getDeviceProfile("xun")!}
      releases={[]}
      imageSelection={{ ...createInitialImageSelection(), mode: "local", selectedDistro }}
      config={createDefaultConfig()}
      preflight={null}
      preflightGatesSatisfied={true}
      targetSlot="b"
      client={new WebUsbFastbootClient()}
      workerClient={() => ({}) as ImagePipelineClient}
      onAbortWorker={vi.fn()}
      onSweepScratch={vi.fn(async () => undefined)}
      logs={[]}
      outcome={{
        slot: "b", flashedPartitions: ["userdata"], rebooted: true, seedInjected: false,
        factoryUser: "admin", fallbackHostname: null,
      }}
      onFlashingChange={vi.fn()}
      onAppendLog={vi.fn()}
      onUncertainDisconnect={vi.fn()}
      onComplete={vi.fn()}
      onBack={vi.fn()}
      onReset={vi.fn()}
    />
  );
  expect(screen.getByText("/dev/ttyACM0")).toBeTruthy();
  expect(screen.queryByText(/Ethernet/)).toBeNull();
  expect(Boolean(screen.queryByText(/nmcli device wifi connect .* --ask/))).toBe(selectedDistro === "arch");
});

const rangoFixture: DeviceProfile = getDeviceProfile("rango") ?? {
  codename: "rango",
  name: "Google Pixel 10 Pro Fold",
  arch: "arm64",
  soc: "lga",
  fastbootProducts: ["rango"],
  kernelBackend: "grapheneos-6.18",
  kleafTarget: "rango",
  bootHeaderVersion: 4,
  hasInitBoot: true,
  hasVendorBoot: true,
  hasVendorKernelBoot: true,
  hasDtbo: true,
  avbHashFooter: false,
  rootfsPartition: "userdata",
  rootfsLabel: "headless-root",
  partitionLimits: {
    boot: 67108864,
    init_boot: 8388608,
    vendor_boot: 67108864,
    vendor_kernel_boot: 67108864,
    dtbo: 16777216,
  },
  bootctrlBackend: "none",
  allowedBootloaders: [],
  verificationStatus: "experimental",
  supportedDistros: ["debian"],
  distroVerificationStatus: { debian: "experimental", arch: "experimental" },
  panelVariants: {},
  supportsKdeDesktop: false,
  statusLabel: "Experimental (bring-up in progress)",
  statusSummary: "Pixel 10 Pro Fold experimental bring-up.",
  defaultSlot: "b",
  preferDefaultSlot: false,
  supportsChargeLimit: true,
  supportsFrigate: false,
  supportsKismet: true,
  usbVendorId: "18d1",
  usbProductId: "4ee0",
  fastbootInterfaceLabel: "Android Bootloader Interface",
  fastbootEntrySteps: [
    "Power off the phone.",
    "Hold Volume Down + Power until Fastboot Mode appears.",
    "Connect it to this computer with a USB-C data cable.",
  ],
  fastbootReturnHint: "Hold Volume Down while it restarts to get back to Fastboot Mode.",
  cameras: [],
};

describe("UI multi-partition & non-GS101 device rendering", () => {
  it("shows vendor_kernel_boot.img and init_boot.img local file pickers for rango and hides them for raven", () => {
    const localSel = { ...createInitialImageSelection(), mode: "local" as const };

    const { rerender } = render(
      <ImageSource
        device={rangoFixture}
        onSelectDevice={vi.fn()}
        showExperimental={true}
        onShowExperimentalChange={vi.fn()}
        releases={[]}
        releasesLoading={false}
        releasesError={null}
        onRetryReleases={vi.fn()}
        selection={localSel}
        onDispatchImage={vi.fn()}
      />
    );

    expect(document.querySelector("#local-bootImgFile")).not.toBeNull();
    expect(document.querySelector("#local-initBootImgFile")).not.toBeNull();
    expect(document.querySelector("#local-vendorBootImgFile")).not.toBeNull();
    expect(document.querySelector("#local-vendorKernelBootImgFile")).not.toBeNull();
    expect(document.querySelector("#local-dtboImgFile")).not.toBeNull();

    rerender(
      <ImageSource
        device={raven}
        onSelectDevice={vi.fn()}
        showExperimental={true}
        onShowExperimentalChange={vi.fn()}
        releases={[]}
        releasesLoading={false}
        releasesError={null}
        onRetryReleases={vi.fn()}
        selection={localSel}
        onDispatchImage={vi.fn()}
      />
    );

    expect(document.querySelector("#local-bootImgFile")).not.toBeNull();
    expect(document.querySelector("#local-vendorBootImgFile")).not.toBeNull();
    expect(document.querySelector("#local-dtboImgFile")).not.toBeNull();
    expect(document.querySelector("#local-initBootImgFile")).toBeNull();
    expect(document.querySelector("#local-vendorKernelBootImgFile")).toBeNull();
  });

  it("displays 5-partition planned writes for rango and 3-partition planned writes for raven in InstallStep", () => {
    const client = new WebUsbFastbootClient();
    const dummyWorker = () => ({}) as ImagePipelineClient;
    const selection = createInitialImageSelection();
    const cfg = createDefaultConfig();

    const { rerender } = render(
      <InstallStep
        device={rangoFixture}
        releases={[]}
        imageSelection={selection}
        config={cfg}
        preflight={null}
        preflightGatesSatisfied={false}
        targetSlot="b"
        client={client}
        workerClient={dummyWorker}
        onAbortWorker={vi.fn()}
        onSweepScratch={vi.fn(async () => undefined)}
        logs={[]}
        outcome={null}
        onFlashingChange={vi.fn()}
        onAppendLog={vi.fn()}
        onUncertainDisconnect={vi.fn()}
        onComplete={vi.fn()}
        onBack={vi.fn()}
        onReset={vi.fn()}
      />
    );

    expect(
      screen.getByText("vbmeta_b, boot_b, init_boot_b, vendor_boot_b, vendor_kernel_boot_b, dtbo_b, userdata")
    ).toBeTruthy();

    rerender(
      <InstallStep
        device={raven}
        releases={[]}
        imageSelection={selection}
        config={cfg}
        preflight={null}
        preflightGatesSatisfied={false}
        targetSlot="b"
        client={client}
        workerClient={dummyWorker}
        onAbortWorker={vi.fn()}
        onSweepScratch={vi.fn(async () => undefined)}
        logs={[]}
        outcome={null}
        onFlashingChange={vi.fn()}
        onAppendLog={vi.fn()}
        onUncertainDisconnect={vi.fn()}
        onComplete={vi.fn()}
        onBack={vi.fn()}
        onReset={vi.fn()}
      />
    );

    expect(screen.getByText("vbmeta_b, boot_b, vendor_boot_b, dtbo_b, userdata")).toBeTruthy();

    const flame = getDeviceProfile("flame")!;
    rerender(
      <InstallStep
        device={flame}
        releases={[]}
        imageSelection={selection}
        config={cfg}
        preflight={null}
        preflightGatesSatisfied={false}
        targetSlot="b"
        client={client}
        workerClient={dummyWorker}
        onAbortWorker={vi.fn()}
        onSweepScratch={vi.fn(async () => undefined)}
        logs={[]}
        outcome={null}
        onFlashingChange={vi.fn()}
        onAppendLog={vi.fn()}
        onUncertainDisconnect={vi.fn()}
        onComplete={vi.fn()}
        onBack={vi.fn()}
        onReset={vi.fn()}
      />
    );

    expect(screen.getByText("vbmeta_b, boot_b, dtbo_b, userdata")).toBeTruthy();
  });

  it("hides vendor_boot, init_boot, and vendor_kernel_boot local file pickers for Header v2 flame", () => {
    const flame = getDeviceProfile("flame")!;
    const localSel = { ...createInitialImageSelection(), mode: "local" as const };
    render(
      <ImageSource
        device={flame}
        onSelectDevice={vi.fn()}
        showExperimental={false}
        onShowExperimentalChange={vi.fn()}
        releases={[]}
        releasesLoading={false}
        releasesError={null}
        onRetryReleases={vi.fn()}
        selection={localSel}
        onDispatchImage={vi.fn()}
      />
    );

    expect(document.querySelector("#local-bootImgFile")).not.toBeNull();
    expect(document.querySelector("#local-dtboImgFile")).not.toBeNull();
    expect(document.querySelector("#local-vendorBootImgFile")).toBeNull();
    expect(document.querySelector("#local-initBootImgFile")).toBeNull();
    expect(document.querySelector("#local-vendorKernelBootImgFile")).toBeNull();
  });

  it("shows devinfo v0.8.0+ boot-success warning on oriole for local, boot-only, and pre-v0.8.0 releases", () => {
    const oriole = getDeviceProfile("oriole")!;
    const makeAsset = (id: number, tag: string, name: string, size: number) => ({
      id,
      name,
      size,
      updatedAt: "2026-12-20T00:00:00Z",
      proxyUrl: `/api/releases/${tag}/${name}`,
      githubUrl: `https://github.com/dbech/headless-phone/releases/download/${tag}/${name}`,
      digest: null,
    });
    const makeOrioleRelease = (tag: string) => ({
      tag,
      name: tag,
      targetCommitish: "master",
      publishedAt: "2026-12-20T00:00:00Z",
      prerelease: false,
      htmlUrl: `https://github.com/dbech/headless-phone/releases/tag/${tag}`,
      checksums: makeAsset(1, tag, "SHA256SUMS.txt", 128),
      devices: {
        oriole: {
          codename: "oriole",
          bootBundle: makeAsset(2, tag, "headless-phone-boot-oriole.tar.zst", 1024),
          rootfs: makeAsset(3, tag, "userdata-oriole.simg.zst", 2048),
          archRootfs: null,
          licenseDocs: [],
          sourceArchives: [],
        },
      },
    });
    const v070 = makeOrioleRelease("v0.7.0");
    const v080 = makeOrioleRelease("v0.8.0");

    const { rerender } = render(
      <ImageSource
        device={oriole}
        onSelectDevice={vi.fn()}
        showExperimental={false}
        onShowExperimentalChange={vi.fn()}
        releases={[v080, v070]}
        releasesLoading={false}
        releasesError={null}
        onRetryReleases={vi.fn()}
        selection={{ ...createInitialImageSelection(), mode: "local" }}
        onDispatchImage={vi.fn()}
      />
    );
    expect(screen.getByText(/Local image installs on Google Pixel 6 \(oriole\).*v0\.8\.0\+/i)).toBeTruthy();

    rerender(
      <ImageSource
        device={oriole}
        onSelectDevice={vi.fn()}
        showExperimental={false}
        onShowExperimentalChange={vi.fn()}
        releases={[v080, v070]}
        releasesLoading={false}
        releasesError={null}
        onRetryReleases={vi.fn()}
        selection={{ ...createInitialImageSelection(), mode: "release", selectedReleaseTag: "v0.7.0", bootOnly: false }}
        onDispatchImage={vi.fn()}
      />
    );
    expect(screen.getByText(/Release v0\.7\.0 predates automatic devinfo boot-success marking/i)).toBeTruthy();

    rerender(
      <ImageSource
        device={oriole}
        onSelectDevice={vi.fn()}
        showExperimental={false}
        onShowExperimentalChange={vi.fn()}
        releases={[v080, v070]}
        releasesLoading={false}
        releasesError={null}
        onRetryReleases={vi.fn()}
        selection={{ ...createInitialImageSelection(), mode: "release", selectedReleaseTag: "v0.8.0", bootOnly: true }}
        onDispatchImage={vi.fn()}
      />
    );
    expect(screen.getByText(/Boot-only installs on Google Pixel 6 \(oriole\).*v0\.8\.0\+/i)).toBeTruthy();

    rerender(
      <ImageSource
        device={oriole}
        onSelectDevice={vi.fn()}
        showExperimental={false}
        onShowExperimentalChange={vi.fn()}
        releases={[v080, v070]}
        releasesLoading={false}
        releasesError={null}
        onRetryReleases={vi.fn()}
        selection={{ ...createInitialImageSelection(), mode: "release", selectedReleaseTag: "v0.8.0", bootOnly: false }}
        onDispatchImage={vi.fn()}
      />
    );
    expect(screen.queryByText(/count down slot retries/i)).toBeNull();
  });

  it("enables Frigate preset with foldable lenses on rango, gates non-Pixel SoCs, and hides internal camera lenses when device.cameras is empty", () => {
    const cfg = createDefaultConfig();
    const validation = validateHeadlessConfig(cfg);

    // Non-Pixel SoC (sm8450) keeps Frigate preset disabled with clear guidance
    const sm8450Device: DeviceProfile = {
      ...rangoFixture,
      codename: "pdx223",
      name: "Sony Xperia 1 IV",
      soc: "sm8450",
      supportsFrigate: false,
      cameras: [],
    };
    const { rerender } = render(
      <FirstBootSettings
        device={sm8450Device}
        config={cfg}
        onChange={vi.fn()}
        validation={validation}
        frigateBlockedTag={null}
      />
    );

    const smSwitch = screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement;
    expect(smSwitch.disabled).toBe(true);
    expect(screen.getByText(/requires a supported Pixel Tensor/i)).toBeTruthy();

    // Rango (Tensor G5 with foldable cameras) enables Frigate switch and shows internal camera lens selector
    const enabledRangoCfg = {
      ...cfg,
      customize: true,
      frigate: { ...cfg.frigate, enabled: true, cameraMode: "internal" as const, cameras: rangoFixture.cameras[0]!.id },
    };
    rerender(
      <FirstBootSettings
        device={rangoFixture}
        config={enabledRangoCfg}
        onChange={vi.fn()}
        validation={validateHeadlessConfig(enabledRangoCfg, { deviceSoc: rangoFixture.soc, allowedCameraIds: rangoFixture.cameras.map((c) => c.id) })}
        frigateBlockedTag={null}
      />
    );
    const rangoSwitch = screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement;
    expect(rangoSwitch.disabled).toBe(false);
    expect(document.querySelector("#cfg-frig-cams")).not.toBeNull();
    expect(screen.getByText(/requires v0\.4\.0\+/i)).toBeTruthy();
    expect((document.querySelector("#cfg-frig-ref") as HTMLInputElement | null)?.placeholder).toBe("v0.4.0");

    // Raven (GS101 with cameras) enables Frigate switch and shows internal camera lens selector when enabled
    const enabledCfg = {
      ...cfg,
      customize: true,
      frigate: { ...cfg.frigate, enabled: true, cameraMode: "internal" as const, cameras: raven.cameras[0]!.id },
    };
    rerender(
      <FirstBootSettings
        device={raven}
        config={enabledCfg}
        onChange={vi.fn()}
        validation={validateHeadlessConfig(enabledCfg)}
        frigateBlockedTag={null}
      />
    );
    const ravenSwitch = screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement;
    expect(ravenSwitch.disabled).toBe(false);
    expect(document.querySelector("#cfg-frig-cams")).not.toBeNull();
    expect((document.querySelector("#cfg-frig-ref") as HTMLInputElement | null)?.placeholder).toBe("v0.3.0");

    // GS101 with empty cameras array keeps switch enabled but omits internal camera option & empty Lenses select
    const gs101NoCams: DeviceProfile = { ...raven, codename: "gs101-nocam", cameras: [] };
    rerender(
      <FirstBootSettings
        device={gs101NoCams}
        config={enabledCfg}
        onChange={vi.fn()}
        validation={validateHeadlessConfig(enabledCfg)}
        frigateBlockedTag={null}
      />
    );
    const noCamSwitch = screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement;
    expect(noCamSwitch.disabled).toBe(false);
    const modeSelect = document.querySelector("#cfg-frig-mode") as HTMLSelectElement | null;
    expect(modeSelect).not.toBeNull();
    expect(modeSelect!.value).toBe("external-only");
    expect(Array.from(modeSelect!.options).map((o) => o.value)).toEqual(["external-only"]);
    expect(document.querySelector("#cfg-frig-cams")).toBeNull();

    // Pixel 4 (flame / sm8150) enables external-RTSP Frigate with Venus 5.4 copy and hides internal camera lenses
    const flame = getDeviceProfile("flame")!;
    const enabledFlameCfg = {
      ...cfg,
      customize: true,
      frigate: { ...cfg.frigate, enabled: true, cameraMode: "external-only" as const, cameras: "" },
    };
    rerender(
      <FirstBootSettings
        device={flame}
        config={enabledFlameCfg}
        onChange={vi.fn()}
        validation={validateHeadlessConfig(enabledFlameCfg, {
          deviceSoc: flame.soc,
          allowedCameraIds: [],
          frigateSupported: true,
          frigateInternalCameraSupported: false,
        })}
        frigateBlockedTag={null}
      />
    );
    const flameSwitch = screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement;
    expect(flameSwitch.disabled).toBe(false);
    const flameModeSelect = document.querySelector("#cfg-frig-mode") as HTMLSelectElement | null;
    expect(flameModeSelect).not.toBeNull();
    expect(flameModeSelect!.value).toBe("external-only");
    expect(Array.from(flameModeSelect!.options).map((o) => o.value)).toEqual(["external-only"]);
    expect(document.querySelector("#cfg-frig-cams")).toBeNull();
    expect(screen.getByText(/requires v0\.6\.0\+/i)).toBeTruthy();
    expect((document.querySelector("#cfg-frig-ref") as HTMLInputElement | null)?.placeholder).toBe("v0.6.0");

    // Pre-v0.6.0 release tag blocks Frigate on flame with Pixel 4 specific guidance
    rerender(
      <FirstBootSettings
        device={flame}
        config={cfg}
        onChange={vi.fn()}
        validation={validation}
        frigateBlockedTag="v0.5.0"
      />
    );
    const flameBlockedSwitch = screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement;
    expect(flameBlockedSwitch.disabled).toBe(true);
    expect(screen.getByText(/Unavailable on v0\.5\.0.*Pixel 4 \(flame\)/i)).toBeTruthy();

    // Arch Linux ARM disables Debian-only Frigate and Kismet switches on raven and flame
    rerender(
      <FirstBootSettings
        device={raven}
        distro="arch"
        config={cfg}
        onChange={vi.fn()}
        validation={validation}
        frigateBlockedTag={null}
      />
    );
    expect((screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole("switch", { name: /Set up Kismet RF Observer/i }) as HTMLInputElement).disabled).toBe(true);
    expect(screen.getAllByText(/Currently Debian-only/i).length).toBe(2);
  });

  it("logs loose local boot images as unverified, rejects unverified boot bundles, and blocks flashing before USB writes when vendor_kernel_boot_b is missing", async () => {
    const sampleBoot = {
      bootImg: new Uint8Array([1, 2, 3, 4]),
      initBootImg: new Uint8Array([5, 6, 7, 8]),
      vendorBootImg: new Uint8Array([9, 10, 11, 12]),
      vendorKernelBootImg: new Uint8Array([13, 14, 15, 16]),
      dtboImg: new Uint8Array([17, 18]),
      innerVerified: false,
      outerVerified: false,
      innerSha256: {},
    };

    // Loose local images log an explicit unverified warning instead of "Boot set verified"
    const looseEntry = formatBootSetLogEntry(rangoFixture, sampleBoot, true);
    expect(looseEntry.level).toBe("warn");
    expect(looseEntry.message).toContain("Local loose boot images loaded (unverified — no SHA256SUMS.txt)");
    expect(looseEntry.message).toContain("vendor_kernel_boot.img=");
    expect(looseEntry.message).not.toContain("Boot set verified");

    // Boot bundle without inner or outer SHA-256 verification warns explicitly instead of claiming verified
    const unverifiedArchiveEntry = formatBootSetLogEntry(rangoFixture, sampleBoot, false);
    expect(unverifiedArchiveEntry.level).toBe("warn");
    expect(unverifiedArchiveEntry.message).toContain("Local boot bundle is missing SHA256SUMS.txt");
    expect(unverifiedArchiveEntry.message).not.toContain("Boot set verified");

    // Verified boot bundle logs "Boot set verified"
    const verifiedEntry = formatBootSetLogEntry(rangoFixture, { ...sampleBoot, innerVerified: true }, false);
    expect(verifiedEntry.level).toBe("ok");
    expect(verifiedEntry.message).toMatch(/^Boot set verified \(/);
    expect(verifiedEntry.message).toContain("vendor_kernel_boot.img=");

    // Live InstallStep click: missing vendor_kernel_boot_b must fail BEFORE any USB transferOut
    const transferOutSpy = vi.fn();
    let opened = false;
    const mockUsb = {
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
      transferOut: transferOutSpy,
      transferIn: vi.fn(),
    } as unknown as USBDevice;

    const client = new WebUsbFastbootClient();
    await client.connectDevice(mockUsb);

    const mkFile = (name: string) => {
      const file = new File([new Uint8Array([1, 2, 3, 4])], name);
      if (typeof file.arrayBuffer !== "function") {
        Object.defineProperty(file, "arrayBuffer", {
          value: async () => new Uint8Array([1, 2, 3, 4]).buffer,
        });
      }
      return file;
    };

    const selection = {
      ...createInitialImageSelection(),
      mode: "local" as const,
      bootOnly: true,
      local: {
        bootBundleFile: null,
        bootImgFile: mkFile("boot.img"),
        initBootImgFile: mkFile("init_boot.img"),
        vendorBootImgFile: mkFile("vendor_boot.img"),
        vendorKernelBootImgFile: mkFile("vendor_kernel_boot.img"),
        dtboImgFile: mkFile("dtbo.img"),
        userdataFile: null,
      },
    };

    const preflightMissingVkb: PreflightReport = {
      deviceCodename: "rango",
      distro: "debian",
      bootOnly: true,
      usbSessionId: client.sessionId,
      product: "rango",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "a",
      recommendedSlot: "a",
      slots: {
        a: { slot: "a", successful: "yes", unbootable: "no", retryCount: "7" },
        b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "7" },
      },
      versionBootloader: "rango-1.0",
      versionBaseband: "g5400",
      maxDownloadSize: 256 * 1024 * 1024,
      partitionSizes: {
        boot_a: 67108864,
        boot_b: 67108864,
        init_boot_a: 8388608,
        init_boot_b: 8388608,
        vendor_boot_a: 67108864,
        vendor_boot_b: 67108864,
        vendor_kernel_boot_a: 67108864,
        // vendor_kernel_boot_b intentionally omitted!
        dtbo_a: 16777216,
        dtbo_b: 16777216,
        vbmeta_a: 65536,
        vbmeta_b: 65536,
        userdata: 100 * 1024 * 1024 * 1024,
      },
      serialno: "00000000A1B2C3",
      predictedFallbackHostname: "rango-a1b2c3",
      bootloaderAllowlistStatus: "unverified_device",
      blockingErrors: [],
      warnings: [],
    };

    const appendedLogs: FastbootLogEntry[] = [];
    const mockWorker = { cleanup: vi.fn(async () => undefined) } as unknown as ImagePipelineClient;

    render(
      <InstallStep
        device={rangoFixture}
        releases={[]}
        imageSelection={selection}
        config={createDefaultConfig()}
        preflight={preflightMissingVkb}
        preflightGatesSatisfied={true}
        targetSlot="b"
        client={client}
        workerClient={() => mockWorker}
        onAbortWorker={vi.fn()}
        onSweepScratch={vi.fn(async () => undefined)}
        logs={[]}
        outcome={null}
        onFlashingChange={vi.fn()}
        onAppendLog={(entry) => appendedLogs.push(entry)}
        onUncertainDisconnect={vi.fn()}
        onComplete={vi.fn()}
        onBack={vi.fn()}
        onReset={vi.fn()}
      />
    );

    fireEvent.click(screen.getByRole("button", { name: "Start install" }));

    await waitFor(() => {
      expect(
        screen.getByText(
          "Connected device did not report a live partition-size for: vendor_kernel_boot_b (slot b). Refusing to flash."
        )
      ).toBeTruthy();
    });

    expect(
      appendedLogs.some(
        (l) => l.level === "error" && l.message.includes("vendor_kernel_boot_b")
      )
    ).toBe(true);
    expect(transferOutSpy).not.toHaveBeenCalled();
    await client.disconnect();
  });

  it("switches Wi-Fi between Client and Access Point modes in FirstBootSettings and updates Completion copy", () => {
    let currentCfg: HeadlessConfig = {
      ...createDefaultConfig(),
      customize: true,
      wifiEnabled: true,
      wifiMode: "client",
      wifiSsid: "LabNet",
      wifiPsk: "testpass123",
      staticIpTarget: "wifi",
      staticIpCidr: "192.168.1.50/24",
    };
    const handleChange = vi.fn((next: HeadlessConfig | ((prev: HeadlessConfig) => HeadlessConfig)) => {
      currentCfg = typeof next === "function" ? next(currentCfg) : next;
    });

    const { rerender } = render(
      <FirstBootSettings
        device={raven}
        config={currentCfg}
        onChange={handleChange}
        validation={validateHeadlessConfig(currentCfg)}
        frigateBlockedTag={null}
      />
    );

    const modeSelect = screen.getByLabelText("Mode") as HTMLSelectElement;
    expect(modeSelect.value).toBe("client");
    expect(document.querySelector("#cfg-wifi-band")).toBeNull();
    expect(document.querySelector("#cfg-wifi-ap-cidr")).toBeNull();

    // Switching to AP mode resets staticIpTarget from "wifi" -> "none" and reveals Band & AP IPv4 fields
    fireEvent.change(modeSelect, { target: { value: "ap" } });
    expect(handleChange).toHaveBeenCalledTimes(1);
    expect(currentCfg.wifiMode).toBe("ap");
    expect(currentCfg.staticIpTarget).toBe("none");

    rerender(
      <FirstBootSettings
        device={raven}
        config={currentCfg}
        onChange={handleChange}
        validation={validateHeadlessConfig(currentCfg)}
        frigateBlockedTag={null}
      />
    );

    expect((document.querySelector("#cfg-wifi-band") as HTMLSelectElement | null)?.value).toBe("2.4ghz");
    expect((document.querySelector("#cfg-wifi-ap-cidr") as HTMLInputElement | null)?.placeholder).toBe("10.42.0.1/24");
    const staticSelect = document.querySelector("#cfg-static-target") as HTMLSelectElement;
    const wifiStaticOpt = Array.from(staticSelect.options).find((o) => o.value === "wifi")!;
    expect(wifiStaticOpt.disabled).toBe(true);

    // InstallStep completion screen shows AP hotspot SSID and copyable IPv4 SSH command
    cleanup();
    const apDoneCfg = { ...currentCfg, hostname: "raven-ap", wifiSsid: "PixelAP", wifiApIpCidr: "192.168.4.1/24" };
    render(
      <InstallStep
        device={raven}
        releases={[]}
        imageSelection={createInitialImageSelection()}
        config={apDoneCfg}
        preflight={null}
        preflightGatesSatisfied={true}
        targetSlot="b"
        client={new WebUsbFastbootClient()}
        workerClient={() => ({}) as ImagePipelineClient}
        onAbortWorker={vi.fn()}
        onSweepScratch={vi.fn(async () => undefined)}
        logs={[]}
        outcome={{
          slot: "b",
          flashedPartitions: ["boot_b", "vendor_boot_b", "dtbo_b", "userdata"],
          rebooted: true,
          seedInjected: true,
          fallbackHostname: "raven-a1b2c3",
        }}
        onFlashingChange={vi.fn()}
        onAppendLog={vi.fn()}
        onUncertainDisconnect={vi.fn()}
        onComplete={vi.fn()}
        onBack={vi.fn()}
        onReset={vi.fn()}
      />
    );
    expect(screen.getByText(/broadcasts Wi-Fi AP “PixelAP”/i)).toBeTruthy();
    expect(screen.getAllByText(/ssh admin@192\.168\.4\.1/).length).toBeGreaterThanOrEqual(2);

    // Unseeded local completion resolves missing factory-user marker -> legacy pixel via resolveOutcomeFactoryUser
    expect(resolveOutcomeFactoryUser(false, null)).toBe("pixel");
    expect(resolveOutcomeFactoryUser(false, "admin")).toBe("admin");
    expect(resolveOutcomeFactoryUser(true, "admin")).toBeNull();

    cleanup();
    const localSelection = { ...createInitialImageSelection(), mode: "local" as const };
    render(
      <InstallStep
        device={raven}
        releases={[]}
        imageSelection={localSelection}
        config={createDefaultConfig()}
        preflight={null}
        preflightGatesSatisfied={true}
        targetSlot="b"
        client={new WebUsbFastbootClient()}
        workerClient={() => ({}) as ImagePipelineClient}
        onAbortWorker={vi.fn()}
        onSweepScratch={vi.fn(async () => undefined)}
        logs={[]}
        outcome={{
          slot: "b",
          flashedPartitions: ["boot_b", "vendor_boot_b", "dtbo_b", "userdata"],
          rebooted: true,
          seedInjected: false,
          fallbackHostname: "raven-a1b2c3",
          factoryUser: resolveOutcomeFactoryUser(false, null),
        }}
        onFlashingChange={vi.fn()}
        onAppendLog={vi.fn()}
        onUncertainDisconnect={vi.fn()}
        onComplete={vi.fn()}
        onBack={vi.fn()}
        onReset={vi.fn()}
      />
    );
    expect(screen.getByText("ssh pixel@raven-a1b2c3.local")).toBeTruthy();

    // Boot-only completion preserves existing userdata/credentials without a copyable placeholder SSH command
    cleanup();
    render(
      <InstallStep
        device={raven}
        releases={[]}
        imageSelection={{ ...createInitialImageSelection(), bootOnly: true }}
        config={createDefaultConfig()}
        preflight={null}
        preflightGatesSatisfied={true}
        targetSlot="b"
        client={new WebUsbFastbootClient()}
        workerClient={() => ({}) as ImagePipelineClient}
        onAbortWorker={vi.fn()}
        onSweepScratch={vi.fn(async () => undefined)}
        logs={[]}
        outcome={{
          slot: "b",
          flashedPartitions: ["boot_b", "vendor_boot_b", "dtbo_b"],
          rebooted: true,
          seedInjected: false,
          bootOnly: true,
          fallbackHostname: "raven-a1b2c3",
          factoryUser: resolveOutcomeFactoryUser(true, null),
        }}
        onFlashingChange={vi.fn()}
        onAppendLog={vi.fn()}
        onUncertainDisconnect={vi.fn()}
        onComplete={vi.fn()}
        onBack={vi.fn()}
        onReset={vi.fn()}
      />
    );
    expect(screen.getByText(/Log in via SSH using your existing account and hostname/i)).toBeTruthy();
    expect(screen.queryByText(/^ssh /)).toBeNull();
    expect(document.querySelector("pre.codeblock")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Copy$/i })).toBeNull();
    expect(screen.queryByText(/Log in as/i)).toBeNull();
  });
});
