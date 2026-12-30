// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "../src/App";
import { clearArchiveSha256Cache } from "../src/api/releases";
import { CliExportDialog } from "../src/components/CliExport";
import { ConnectStep } from "../src/components/ConnectStep";
import * as envMod from "../src/components/Environment";
import { createDefaultConfig } from "../src/config/schema";
import { WebUsbFastbootClient } from "../src/fastboot/client";
import * as preflightMod from "../src/fastboot/preflight";
import { evaluatePreflight } from "../src/fastboot/preflight";
import { getDeviceProfile } from "../src/types/devices";
import { createEmptyVbmetaSelection, createInitialImageSelection } from "../src/types/image-selection";

afterEach(() => {
  cleanup();
  clearArchiveSha256Cache();
  vi.restoreAllMocks();
});

describe("Sony Xperia 1 IV (pdx223 / XQ-CT72) UI flows", () => {
  it("lists verified devices (including oriole and pdx223) by default, hides xun until experimental opt-in, and adapts Configure/Connect copy for pdx223", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ repository: "dbech/headless-phone", fetchedAt: "2026-12-08T00:00:00Z", releases: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      )
    );

    render(<App />);

    const deviceSelect = screen.getByRole("combobox", { name: "Phone" }) as HTMLSelectElement;
    expect(deviceSelect.value).toBe("raven");
    const optionTexts = () => Array.from(deviceSelect.options).map((o) => o.textContent ?? "");
    expect(optionTexts()).toEqual([
      "Google Pixel 6 Pro (raven)",
      "Google Pixel 4 (flame)",
      "Google Pixel 6 (oriole)",
      "Sony Xperia 1 IV (pdx223)",
      "Google Pixel 10 Pro Fold (rango)",
    ]);

    expect(getDeviceProfile("raven")?.supportsKismet).toBe(true);
    expect(getDeviceProfile("flame")?.supportsKismet).toBe(true);
    expect(getDeviceProfile("pdx223")?.supportsKismet).toBe(true);
    expect(getDeviceProfile("oriole")?.supportsKismet).toBe(false);

    // Experimental devices stay hidden until opted in
    fireEvent.click(screen.getByText("Image options"));
    const expCheckbox = screen.getByLabelText(/Show experimental devices/i);
    fireEvent.click(expCheckbox);
    expect(optionTexts()).toEqual([
      "Google Pixel 6 Pro (raven)",
      "Google Pixel 4 (flame)",
      "Google Pixel 6 (oriole)",
      "Sony Xperia 1 IV (pdx223)",
      "Google Pixel 10 Pro Fold (rango)",
      "Xiaomi Redmi Pad SE (xun) — experimental",
    ]);
    fireEvent.click(expCheckbox);
    expect(optionTexts()).toEqual([
      "Google Pixel 6 Pro (raven)",
      "Google Pixel 4 (flame)",
      "Google Pixel 6 (oriole)",
      "Sony Xperia 1 IV (pdx223)",
      "Google Pixel 10 Pro Fold (rango)",
    ]);

    // Switch to pdx223: gpt-ab active-slot bootctrl is now verified (no bootctrl-disabled banner), Frigate NVR switch is disabled, Kismet switch is enabled, Battery charge-limit is hidden, and CLI export defaults to slot a
    fireEvent.change(deviceSelect, { target: { value: "pdx223" } });
    expect(screen.queryByText(/Automatic A\/B boot-success marking is not enabled yet/i)).toBeNull();
    fireEvent.click(screen.getByText("More options"));
    const frigateSwitch = screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement;
    expect(frigateSwitch.disabled).toBe(true);
    const kismetSwitch = screen.getByRole("switch", { name: /Set up Kismet RF Observer/i }) as HTMLInputElement;
    expect(kismetSwitch.disabled).toBe(false);
    expect(screen.getByText(/Unavailable on Sony Xperia 1 IV \(pdx223\)/i)).toBeTruthy();
    expect(screen.queryByLabelText(/Charge limit/i)).toBeNull();

    // Enabling Kismet on pdx223 defaults to loopback (SSH tunnel), exposes internal wlan0 scan, Bluetooth, and archive pin fields
    fireEvent.click(kismetSwitch);
    const webAccessSelect = screen.getByLabelText(/Web UI access/i) as HTMLSelectElement;
    expect(webAccessSelect.value).toBe("loopback");
    expect((screen.getByLabelText(/Scan nearby Wi-Fi APs/i) as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText(/Enable Bluetooth/i) as HTMLInputElement).checked).toBe(true);
    fireEvent.change(screen.getByLabelText(/Pinned tag or commit/i), { target: { value: "v0.5.0" } });
    fireEvent.change(screen.getByLabelText(/Source archive SHA-256/i), { target: { value: "f".repeat(64) } });

    // Switching Web UI access to LAN displays an explicit plaintext HTTP warning
    fireEvent.change(webAccessSelect, { target: { value: "lan" } });
    expect(screen.getByText(/plaintext HTTP on port 2501; only enable this on trusted networks/i)).toBeTruthy();
    fireEvent.change(webAccessSelect, { target: { value: "loopback" } });

    // Switching back to raven restores the Battery charge-limit control while keeping Kismet enabled
    fireEvent.change(deviceSelect, { target: { value: "raven" } });
    expect(screen.getByLabelText(/Charge limit/i)).toBeTruthy();
    // Selecting a non-default charge limit on raven and then switching to pdx223 resets it & defaults CLI export to --slot a
    fireEvent.change(screen.getByLabelText(/Charge limit/i), { target: { value: "balanced" } });
    fireEvent.change(deviceSelect, { target: { value: "pdx223" } });
    expect(screen.queryByLabelText(/Charge limit/i)).toBeNull();

    HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    });
    HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
      this.removeAttribute("open");
    });
    fireEvent.click(screen.getAllByRole("button", { name: /Export for CLI/i })[0]!);
    expect(screen.getByText(/--device pdx223[\s\S]*--slot a/)).toBeTruthy();
    expect(screen.queryByText(/--slot b/)).toBeNull();
    expect(screen.queryByText(/charge-limit\.conf/)).toBeNull();
    expect(screen.getByText(/kismet-bootstrap\.timer/)).toBeTruthy();
    expect(screen.getByText(/Post-boot Kismet command \(run on phone\)/)).toBeTruthy();
    expect(
      screen.getAllByText(/sha256sum -c -[\s\S]*--user kismet --bind-address 127\.0\.0\.1 --wifi-scan --enable-bluetooth --force-config/).length
    ).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/OMIT '--config node\.yaml'/)).toBeTruthy();
  });

  it("renders Sony fastboot/driver help and passes ConnectStep product & bootloader checks for XQ-CT72", () => {
    const pdx223 = getDeviceProfile("pdx223")!;
    const client = new WebUsbFastbootClient();
    const preflight = evaluatePreflight({
      device: pdx223,
      usbSessionId: 1,
      product: "XQ-CT72",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "a",
      slots: {
        a: { slot: "a", successful: "yes", unbootable: "no", retryCount: "7" },
        b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "7" },
      },
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_205",
      versionBaseband: "",
      maxDownloadSize: 512 * 1024 * 1024,
      partitionSizes: {
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        vbmeta_a: 65536,
        userdata: 200 * 1024 * 1024 * 1024,
      },
      serialno: "PDX223TEST01",
    });

    render(
      <ConnectStep
        device={pdx223}
        env={{
          webUsbSupported: true,
          secureContext: true,
          opfsSupported: true,
          quotaBytes: 4 * 1024 * 1024 * 1024,
          usageBytes: 0,
          os: "linux",
        }}
        webUsbSupported={true}
        client={client}
        preflight={preflight}
        targetSlot="a"
        includeUserdata={true}
        isSwitchingSlot={false}
        needsBootloaderGate={false}
        needsVbmetaGate={true}
        needsExperimentalGate={false}
        gatesSatisfied={false}
        bootloaderRiskAcked={false}
        vbmetaAttested={false}
        sharedUserdataAcked={false}
        experimentalDeviceAcked={false}
        onBusyChange={vi.fn()}
        onBeginPreflight={() => 1}
        onCommitPreflight={() => true}
        onInvalidatePreflight={vi.fn()}
        onTargetSlotChange={vi.fn()}
        onBootloaderRiskAckedChange={vi.fn()}
        onVbmetaAttestedChange={vi.fn()}
        onSharedUserdataAckedChange={vi.fn()}
        onExperimentalDeviceAckedChange={vi.fn()}
        onOpenCliExport={vi.fn()}
        onBack={vi.fn()}
        onNext={vi.fn()}
      />
    );

    // Sony fastboot instructions and udev VID 0fce / S1Boot Fastboot
    expect(screen.getByText(/Hold Volume Up while plugging in the USB-C data cable/i)).toBeTruthy();
    expect(screen.getByText(/ATTR\{idVendor\}=="0fce"/)).toBeTruthy();
    expect(screen.getByText(/S1Boot Fastboot/)).toBeTruthy();

    // Product check passes and displays both codename and matched fastboot product alias
    const productRow = screen.getByText(/Phone is a Sony Xperia 1 IV \(pdx223 · XQ-CT72\)/).closest("li")!;
    expect(productRow.querySelector('[aria-label="Pass"]')).toBeTruthy();

    // Verified Sony bootloader string on active slot a passes allowlist check with slot identified
    expect(
      screen.getByText(/Bootloader on slot a is supported \(8450-0001_X_Boot_SM8450_LA2\.0_U_205\)/)
    ).toBeTruthy();

    // AVB hash footer note is shown when vbmeta is skipped
    expect(screen.getByText(/require AVB hash footers/i)).toBeTruthy();
  });

  it("warns explicitly when slot b (stock Android fallback) is chosen on pdx223", () => {
    const pdx223 = getDeviceProfile("pdx223")!;
    const client = new WebUsbFastbootClient();
    const preflight = evaluatePreflight({
      device: pdx223,
      usbSessionId: 2,
      product: "XQ-CT72",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "b",
      slots: {
        a: { slot: "a", successful: "yes", unbootable: "no", retryCount: "7" },
        b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "7" },
      },
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_205",
      versionBaseband: "",
      maxDownloadSize: 512 * 1024 * 1024,
      partitionSizes: {
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        vbmeta_a: 65536,
        userdata: 200 * 1024 * 1024 * 1024,
      },
      serialno: "PDX223TEST01",
    });
    expect(preflight.recommendedSlot).toBe("a");

    render(
      <ConnectStep
        device={pdx223}
        env={{
          webUsbSupported: true,
          secureContext: true,
          opfsSupported: true,
          quotaBytes: 4 * 1024 * 1024 * 1024,
          usageBytes: 0,
          os: "linux",
        }}
        webUsbSupported={true}
        client={client}
        preflight={preflight}
        targetSlot="b"
        includeUserdata={true}
        isSwitchingSlot={false}
        needsBootloaderGate={true}
        needsVbmetaGate={false}
        needsExperimentalGate={false}
        gatesSatisfied={false}
        bootloaderRiskAcked={false}
        vbmetaAttested={false}
        sharedUserdataAcked={false}
        experimentalDeviceAcked={false}
        onBusyChange={vi.fn()}
        onBeginPreflight={() => 2}
        onCommitPreflight={() => true}
        onInvalidatePreflight={vi.fn()}
        onTargetSlotChange={vi.fn()}
        onBootloaderRiskAckedChange={vi.fn()}
        onVbmetaAttestedChange={vi.fn()}
        onSharedUserdataAckedChange={vi.fn()}
        onExperimentalDeviceAckedChange={vi.fn()}
        onOpenCliExport={vi.fn()}
        onBack={vi.fn()}
        onNext={vi.fn()}
      />
    );

    expect(screen.getByText(/kept as the stock Android fallback on Sony Xperia 1 IV/i)).toBeTruthy();
  });

  it("renders CliExportDialog with exact vbmetaMode semantics (auto, custom, skip)", () => {
    const pdx223 = getDeviceProfile("pdx223")!;
    const cfg = createDefaultConfig();
    HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    });
    HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
      this.removeAttribute("open");
    });

    const autoSelection = createInitialImageSelection();
    const customSelection = {
      ...createInitialImageSelection(),
      vbmeta: {
        ...createEmptyVbmetaSelection("custom"),
        file: new File(["vbmeta"], "stock-pdx223-vbmeta.img"),
      },
    };
    const skipSelection = {
      ...createInitialImageSelection(),
      vbmeta: createEmptyVbmetaSelection("skip"),
    };

    const { rerender } = render(
      <CliExportDialog
        open={true}
        onClose={vi.fn()}
        device={pdx223}
        config={cfg}
        imageSelection={autoSelection}
        targetSlot="a"
        frigateSupported={false}
      />
    );
    expect(screen.getByText(/avb_footer\.py make-vbmeta-disabled --output vbmeta\.img/)).toBeTruthy();
    expect(screen.getByText(/--vbmeta vbmeta\.img/)).toBeTruthy();

    rerender(
      <CliExportDialog
        open={true}
        onClose={vi.fn()}
        device={pdx223}
        config={cfg}
        imageSelection={customSelection}
        targetSlot="a"
        frigateSupported={false}
      />
    );
    expect(screen.queryByText(/avb_footer\.py/)).toBeNull();
    expect(screen.getByText(/--vbmeta stock-pdx223-vbmeta\.img/)).toBeTruthy();

    rerender(
      <CliExportDialog
        open={true}
        onClose={vi.fn()}
        device={pdx223}
        config={cfg}
        imageSelection={skipSelection}
        targetSlot="a"
        frigateSupported={false}
      />
    );
    expect(screen.queryByText(/avb_footer\.py/)).toBeNull();
    expect(screen.queryByText(/--vbmeta/)).toBeNull();

    // Local-mode customized export with no password/SSH key warns about legacy <= v0.6.0 rootfs
    const localSelection = { ...createInitialImageSelection(), mode: "local" as const };
    rerender(
      <CliExportDialog
        open={true}
        onClose={vi.fn()}
        device={pdx223}
        config={{ ...cfg, customize: true, hostname: "sony-local" }}
        imageSelection={localSelection}
        targetSlot="a"
        frigateSupported={false}
      />
    );
    expect(screen.getByText(/Local image mode assumes a current/i)).toBeTruthy();

    // Adding a password resolves the cross-version warning
    rerender(
      <CliExportDialog
        open={true}
        onClose={vi.fn()}
        device={pdx223}
        config={{ ...cfg, customize: true, hostname: "sony-local", password: "test-password-123" }}
        imageSelection={localSelection}
        targetSlot="a"
        frigateSupported={false}
      />
    );
    expect(screen.queryByText(/Local image mode assumes a current/i)).toBeNull();
  });

  it("gates older pdx223 releases (v0.6.0), boot-only mode, and observed stock slot-b U_206 mismatch through real App gates", async () => {
    const makeRelease = (tag: string) => ({
      tag,
      name: tag,
      prerelease: false,
      publishedAt: "2026-12-18T00:00:00Z",
      htmlUrl: `https://github.com/dbech/headless-phone/releases/tag/${tag}`,
      checksums: {
        name: "SHA256SUMS.txt",
        size: 512,
        downloadUrl: `/api/releases/download?tag=${tag}&asset=SHA256SUMS.txt`,
      },
      devices: {
        pdx223: {
          bootBundle: {
            name: "headless-phone-boot-pdx223.tar.zst",
            size: 10_000_000,
            downloadUrl: `/api/releases/download?tag=${tag}&asset=headless-phone-boot-pdx223.tar.zst`,
          },
          rootfsByDistro: {
            debian: {
              name: "userdata-pdx223.simg.zst",
              size: 500_000_000,
              downloadUrl: `/api/releases/download?tag=${tag}&asset=userdata-pdx223.simg.zst`,
            },
            arch: null,
          },
        },
      },
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            repository: "dbech/headless-phone",
            fetchedAt: "2026-12-18T00:00:00Z",
            releases: [makeRelease("v0.7.0"), makeRelease("v0.6.0")],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      )
    );
    vi.spyOn(envMod, "useBrowserEnvironment").mockReturnValue({
      webUsbSupported: true,
      secureContext: true,
      opfsSupported: false,
      quotaBytes: 4 * 1024 * 1024 * 1024,
      usageBytes: 0,
      os: "linux",
    });

    let activeSlot: "a" | "b" = "b";
    let activeBl = "8450-0001_X_Boot_SM8450_LA2.0_U_206";
    let mockSessionId = 0;

    vi.spyOn(WebUsbFastbootClient.prototype, "requestAndConnect").mockImplementation(async () => {
      mockSessionId += 1;
      return {} as USBDevice;
    });
    vi.spyOn(WebUsbFastbootClient.prototype, "sessionId", "get").mockImplementation(() => mockSessionId);
    vi.spyOn(WebUsbFastbootClient.prototype, "sessionState", "get").mockImplementation(() =>
      mockSessionId > 0 ? "connected" : "disconnected"
    );
    vi.spyOn(preflightMod, "runFastbootPreflight").mockImplementation(async (_client, dev) =>
      evaluatePreflight({
        device: dev,
        usbSessionId: mockSessionId,
        product: "XQ-CT72",
        isUserspace: false,
        unlocked: true,
        slotCount: 2,
        currentSlot: activeSlot,
        slots: {
          a: { slot: "a", successful: "no", unbootable: "no", retryCount: "4" },
          b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "7" },
        },
        versionBootloader: activeBl,
        versionBaseband: "",
        maxDownloadSize: 512 * 1024 * 1024,
        partitionSizes: {
          boot_a: 100663296,
          vendor_boot_a: 100663296,
          dtbo_a: 25165824,
          vbmeta_a: 65536,
          boot_b: 100663296,
          vendor_boot_b: 100663296,
          dtbo_b: 25165824,
          vbmeta_b: 65536,
          userdata: 200 * 1024 * 1024 * 1024,
        },
        serialno: "PDX223TEST01",
      })
    );

    render(<App />);
    const deviceSelect = screen.getByRole("combobox", { name: "Phone" }) as HTMLSelectElement;
    fireEvent.change(deviceSelect, { target: { value: "pdx223" } });

    const releaseSelect = (await screen.findByRole("combobox", { name: "Release" })) as HTMLSelectElement;
    expect(releaseSelect.value).toBe("v0.7.0");
    // v0.7.0 full install needs no legacy retry-countdown warning on Configure step.
    expect(screen.queryByText(/predates automatic gpt-ab boot-success marking/i)).toBeNull();

    // 1. Observed Sony stock state: slot b active (U_206), target slot a recommended ->
    //    CheckRow warns (never Pass) and checkbox discloses BOTH unchecked slot a AND untested slot b U_206.
    fireEvent.click(screen.getByRole("button", { name: /Continue/i }));
    fireEvent.click(screen.getByRole("button", { name: /Connect phone/i }));

    const blRow = (
      await screen.findByText(
        /Bootloader on active slot b \(8450-0001_X_Boot_SM8450_LA2\.0_U_206\) is untested, and target slot a's bootloader couldn't be checked/i
      )
    ).closest("li")!;
    expect(blRow.querySelector('[aria-label="Warning"]')).toBeTruthy();
    expect(blRow.querySelector('[aria-label="Pass"]')).toBeNull();

    const blGateCheckbox = screen.getByLabelText(
      /slot a's bootloader couldn't be checked in fastboot \(and active slot b's bootloader 8450-0001_X_Boot_SM8450_LA2\.0_U_206 is untested\)/i
    ) as HTMLInputElement;
    const userdataCheckbox = screen.getByLabelText(/Installing erases all data/i) as HTMLInputElement;
    const continueBtn = screen.getByRole("button", { name: /Continue to Install/i }) as HTMLButtonElement;
    expect(continueBtn.disabled).toBe(true);
    // v0.7.0 full install has NO retry-countdown checkbox.
    expect(screen.queryByLabelText(/count down slot retries/i)).toBeNull();

    fireEvent.click(blGateCheckbox);
    expect(continueBtn.disabled).toBe(true);
    fireEvent.click(userdataCheckbox);
    expect(continueBtn.disabled).toBe(false);

    // 1b. Manually selecting Sony stock fallback slot b while slot b is active on U_206 MUST disclose
    //     BOTH stock Android fallback overwrite AND active slot b's untested U_206 bootloader!
    fireEvent.click(screen.getByRole("radio", { name: /^b$/i }));
    const slotBActiveU206Gate = screen.getByLabelText(
      /Slot b is kept as the stock Android fallback.*Active slot b's bootloader \(8450-0001_X_Boot_SM8450_LA2\.0_U_206\) is also untested/i
    ) as HTMLInputElement;
    expect(slotBActiveU206Gate.checked).toBe(false);
    expect((screen.getByRole("button", { name: /Continue to Install/i }) as HTMLButtonElement).disabled).toBe(true);

    // 2. Switch to v0.6.0 on Configure step -> retry-countdown warning appears AND ConnectStep gates install
    //    EVEN when active slot a matches U_205!
    fireEvent.click(screen.getByRole("button", { name: /^Back$/i }));
    const releaseSelectBack = (await screen.findByRole("combobox", { name: "Release" })) as HTMLSelectElement;
    fireEvent.change(releaseSelectBack, { target: { value: "v0.6.0" } });
    expect(screen.getByText(/Release v0\.6\.0 predates automatic gpt-ab boot-success marking/i)).toBeTruthy();

    activeSlot = "a";
    activeBl = "8450-0001_X_Boot_SM8450_LA2.0_U_205";
    fireEvent.click(screen.getByRole("button", { name: /Continue/i }));
    fireEvent.click(screen.getByRole("button", { name: /Reconnect/i }));

    await waitFor(() =>
      expect(
        screen.getByText(/Bootloader on slot a is supported \(8450-0001_X_Boot_SM8450_LA2\.0_U_205\)/)
      ).toBeTruthy()
    );
    // 2b. Manually selecting Sony slot b while slot a is active MUST disclose BOTH stock fallback overwrite
    //     AND that target slot b's bootloader couldn't be checked in fastboot!
    fireEvent.click(screen.getByRole("radio", { name: /^b$/i }));
    expect(
      screen.getByLabelText(
        /Slot b is kept as the stock Android fallback.*Slot b also isn't the currently active slot \(slot a is active\), so slot b's bootloader couldn't be checked in fastboot/i
      )
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: /^a/i }));

    const v060Gate = screen.getByLabelText(/Release v0\.6\.0 predates automatic gpt-ab boot-success marking/i);
    const continueBtnV060 = screen.getByRole("button", { name: /Continue to Install/i }) as HTMLButtonElement;
    expect(continueBtnV060.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText(/Installing erases all data/i));
    expect(continueBtnV060.disabled).toBe(true);
    fireEvent.click(v060Gate);
    expect(continueBtnV060.disabled).toBe(false);

    // 3. Switch back to v0.7.0 + Boot-only -> boot-only retry warning & gate must trigger (existing rootfs unknown).
    fireEvent.click(screen.getByRole("button", { name: /^Back$/i }));
    fireEvent.change(await screen.findByRole("combobox", { name: "Release" }), { target: { value: "v0.7.0" } });
    fireEvent.click(screen.getByText("Image options"));
    fireEvent.click(screen.getByLabelText(/Boot images only/i));
    expect(screen.getByText(/Boot-only installs on Sony Xperia 1 IV \(pdx223\) keep the existing rootfs/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Continue/i }));
    const bootOnlyGate = await screen.findByLabelText(/Boot-only installs on Sony Xperia 1 IV \(pdx223\) keep the existing rootfs/i);
    const continueBtnBootOnly = screen.getByRole("button", { name: /Continue to Install/i }) as HTMLButtonElement;
    expect(continueBtnBootOnly.disabled).toBe(true);
    fireEvent.click(bootOnlyGate);
    expect(continueBtnBootOnly.disabled).toBe(false);
  });

  it("auto-populates and hides source archive tag/SHA-256 when enabling Kismet (even in Local image files mode)", async () => {
    const mockSha = "d5ea2bb31cb18518674de9175dd3e52ed45e4d5e17572155685b9b26f2ced77e";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/releases") {
          return new Response(
            JSON.stringify({
              repository: "dbech/headless-phone",
              fetchedAt: "2026-12-18T00:00:00Z",
              releases: [
                {
                  tag: "v0.6.0",
                  name: "headless-phone v0.6.0",
                  prerelease: false,
                  publishedAt: "2026-12-16T00:00:00Z",
                  htmlUrl: "https://github.com/dbech/headless-phone/releases/tag/v0.6.0",
                  targetCommitish: "master",
                  checksums: null,
                  devices: {
                    pdx223: {
                      codename: "pdx223",
                      bootBundle: {
                        id: 1,
                        name: "headless-phone-boot-pdx223.tar.zst",
                        size: 30_000_000,
                        updatedAt: "2026-12-16T00:00:00Z",
                        proxyUrl: "/api/releases/v0.6.0/headless-phone-boot-pdx223.tar.zst",
                        githubUrl: "https://github.com/dbech/headless-phone/releases/download/v0.6.0/headless-phone-boot-pdx223.tar.zst",
                        digest: null,
                      },
                      rootfsByDistro: {
                        debian: {
                          id: 2,
                          name: "userdata-pdx223.simg.zst",
                          size: 400_000_000,
                          updatedAt: "2026-12-16T00:00:00Z",
                          proxyUrl: "/api/releases/v0.6.0/userdata-pdx223.simg.zst",
                          githubUrl: "https://github.com/dbech/headless-phone/releases/download/v0.6.0/userdata-pdx223.simg.zst",
                          digest: null,
                        },
                        arch: null,
                      },
                      licenseDocs: [],
                      sourceArchives: [],
                    },
                  },
                },
              ],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/archive-sha256/v0.6.0") {
          return new Response(
            JSON.stringify({
              ref: "v0.6.0",
              archiveUrl: "https://github.com/dbech/headless-phone/archive/v0.6.0.tar.gz",
              sha256: mockSha,
              bytes: 2_097_152,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        return new Response("not found", { status: 404 });
      })
    );

    render(<App />);
    const deviceSelect = screen.getByRole("combobox", { name: "Phone" }) as HTMLSelectElement;
    fireEvent.change(deviceSelect, { target: { value: "pdx223" } });
    await screen.findByRole("combobox", { name: "Release" });

    // Switch to Local image files mode, then toggle Kismet ON -> must auto-resolve v0.6.0 + SHA-256 with ZERO manual typing!
    fireEvent.click(screen.getByText("Image options"));
    fireEvent.click(screen.getByRole("switch", { name: /Use local image files/i }));
    fireEvent.click(screen.getByText("More options"));
    fireEvent.click(screen.getByRole("switch", { name: /Set up Kismet RF Observer/i }));

    await waitFor(() => {
      expect(screen.getByText(/Source archive pinned:/i)).toBeTruthy();
      expect(screen.getByText(/d5ea2bb31cb1/i)).toBeTruthy();
    });
    // Raw manual inputs stay tucked away until user clicks "Customize tag/SHA", with zero validation errors!
    expect(screen.queryByLabelText(/Source archive SHA-256/i)).toBeNull();
    expect(screen.queryByText(/Kismet example bootstrap requires/i)).toBeNull();

    // Clicking "Customize tag/SHA" reveals the populated fields for power users,
    // and clearing the tag field must NOT snap back to the default tag.
    fireEvent.click(screen.getByRole("button", { name: /Customize tag\/SHA/i }));
    const refInput = screen.getByLabelText(/Pinned tag or commit/i) as HTMLInputElement;
    expect(refInput.value).toBe("v0.6.0");
    expect((screen.getByLabelText(/Source archive SHA-256/i) as HTMLInputElement).value).toBe(mockSha);
    fireEvent.change(refInput, { target: { value: "" } });
    expect((screen.getByLabelText(/Pinned tag or commit/i) as HTMLInputElement).value).toBe("");
  });

  it("updates both Frigate and Kismet pins together on release switch without clobbering, even after step remount", async () => {
    const sha05 = "1".repeat(64);
    const sha06 = "2".repeat(64);
    const makeRel = (tag: string) => ({
      tag,
      name: `headless-phone ${tag}`,
      prerelease: false,
      publishedAt: "2026-12-16T00:00:00Z",
      htmlUrl: `https://github.com/dbech/headless-phone/releases/tag/${tag}`,
      targetCommitish: "master",
      checksums: null,
      devices: {
        raven: {
          codename: "raven",
          bootBundle: {
            id: 1,
            name: "headless-phone-boot-raven.tar.zst",
            size: 30_000_000,
            updatedAt: "2026-12-16T00:00:00Z",
            proxyUrl: `/api/releases/${tag}/headless-phone-boot-raven.tar.zst`,
            githubUrl: `https://github.com/dbech/headless-phone/releases/download/${tag}/headless-phone-boot-raven.tar.zst`,
            digest: null,
          },
          rootfsByDistro: {
            debian: {
              id: 2,
              name: "userdata-raven.simg.zst",
              size: 400_000_000,
              updatedAt: "2026-12-16T00:00:00Z",
              proxyUrl: `/api/releases/${tag}/userdata-raven.simg.zst`,
              githubUrl: `https://github.com/dbech/headless-phone/releases/download/${tag}/userdata-raven.simg.zst`,
              digest: null,
            },
            arch: null,
          },
          licenseDocs: [],
          sourceArchives: [],
        },
      },
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/releases") {
          return new Response(
            JSON.stringify({
              repository: "dbech/headless-phone",
              fetchedAt: "2026-12-18T00:00:00Z",
              releases: [makeRel("v0.5.0"), makeRel("v0.6.0")],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/archive-sha256/v0.5.0") {
          return new Response(
            JSON.stringify({
              ref: "v0.5.0",
              archiveUrl: "https://github.com/dbech/headless-phone/archive/v0.5.0.tar.gz",
              sha256: sha05,
              bytes: 1_000_000,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/archive-sha256/v0.6.0") {
          return new Response(
            JSON.stringify({
              ref: "v0.6.0",
              archiveUrl: "https://github.com/dbech/headless-phone/archive/v0.6.0.tar.gz",
              sha256: sha06,
              bytes: 1_000_000,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        return new Response("not found", { status: 404 });
      })
    );

    render(<App />);
    const releaseSelect = (await screen.findByRole("combobox", { name: "Release" })) as HTMLSelectElement;
    expect(releaseSelect.value).toBe("v0.5.0");

    // Enable BOTH Frigate and Kismet on raven at v0.5.0
    fireEvent.click(screen.getByText("More options"));
    fireEvent.click(screen.getByRole("switch", { name: /Set up Frigate NVR/i }));
    fireEvent.click(screen.getByRole("switch", { name: /Set up Kismet RF Observer/i }));

    await waitFor(() => {
      expect(screen.getAllByText(/Source archive pinned:/i).length).toBe(2);
      expect(screen.getAllByText(/111111111111/i).length).toBe(2);
    });

    // Navigate to Connect and back to Configure (remounting FirstBootSettings), then switch to v0.6.0
    fireEvent.click(screen.getByRole("button", { name: /Continue to Connect/i }));
    fireEvent.click(screen.getByRole("button", { name: /^Back$/i }));
    fireEvent.change(await screen.findByRole("combobox", { name: "Release" }), { target: { value: "v0.6.0" } });

    // Open More options to inspect both workload pins after remount + simultaneous update
    fireEvent.click(screen.getByText("More options"));
    await waitFor(() => {
      expect(screen.getAllByText(/222222222222/i).length).toBe(2);
    });
    expect(screen.queryByText(/111111111111/i)).toBeNull();
  });
});
