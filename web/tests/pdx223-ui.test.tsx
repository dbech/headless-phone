// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "../src/App";
import { CliExportDialog } from "../src/components/CliExport";
import { ConnectStep } from "../src/components/ConnectStep";
import { createDefaultConfig } from "../src/config/schema";
import { WebUsbFastbootClient } from "../src/fastboot/client";
import { evaluatePreflight } from "../src/fastboot/preflight";
import { getDeviceProfile } from "../src/types/devices";
import { createEmptyVbmetaSelection, createInitialImageSelection } from "../src/types/image-selection";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Sony Xperia 1 IV (pdx223 / XQ-CT72) UI flows", () => {
  it("lists raven and pdx223 by default, hides oriole until experimental opt-in, and adapts Configure/Connect copy for pdx223", async () => {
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
      "Sony Xperia 1 IV (pdx223)",
      "Google Pixel 10 Pro Fold (rango)",
    ]);

    // Experimental devices stay hidden until opted in
    fireEvent.click(screen.getByText("Image options"));
    const expCheckbox = screen.getByLabelText(/Show experimental devices/i);
    fireEvent.click(expCheckbox);
    expect(optionTexts()).toEqual([
      "Google Pixel 6 Pro (raven)",
      "Sony Xperia 1 IV (pdx223)",
      "Google Pixel 10 Pro Fold (rango)",
      "Google Pixel 6 (oriole) — experimental",
    ]);
    fireEvent.click(expCheckbox);
    expect(optionTexts()).toEqual([
      "Google Pixel 6 Pro (raven)",
      "Sony Xperia 1 IV (pdx223)",
      "Google Pixel 10 Pro Fold (rango)",
    ]);

    // Switch to pdx223: Frigate NVR switch is disabled, Battery charge-limit is hidden, and CLI export defaults to slot a
    fireEvent.change(deviceSelect, { target: { value: "pdx223" } });
    expect(screen.getByText(/Automatic A\/B boot-success marking is not enabled yet/i)).toBeTruthy();
    fireEvent.click(screen.getByText("More options"));
    const frigateSwitch = screen.getByRole("switch", { name: /Set up Frigate NVR/i }) as HTMLInputElement;
    expect(frigateSwitch.disabled).toBe(true);
    expect(screen.getByText(/Unavailable on Sony Xperia 1 IV \(pdx223\)/i)).toBeTruthy();
    expect(screen.queryByLabelText(/Charge limit/i)).toBeNull();

    // Switching back to raven restores the Battery charge-limit control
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
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_200",
      versionBaseband: "",
      maxDownloadSize: 512 * 1024 * 1024,
      partitionSizes: {
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        vbmeta_a: 65536,
        userdata: 200 * 1024 * 1024 * 1024,
      },
      serialno: "QV7701SECG",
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
        needsExperimentalGate={true}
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

    // Sony bootloader string is displayed cleanly without calling pdx223 an experimental device
    expect(
      screen.getByText(/Bootloader \(8450-0001_X_Boot_SM8450_LA2\.0_U_200\) — automatic boot-success marking not enabled yet/)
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
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_200",
      versionBaseband: "",
      maxDownloadSize: 512 * 1024 * 1024,
      partitionSizes: {
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        vbmeta_a: 65536,
        userdata: 200 * 1024 * 1024 * 1024,
      },
      serialno: "QV7701SECG",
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
        needsExperimentalGate={true}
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
  });
});
