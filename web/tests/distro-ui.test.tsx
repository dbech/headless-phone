// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../src/App";
import { CliExportDialog } from "../src/components/CliExport";
import * as environment from "../src/components/Environment";
import { createDefaultConfig } from "../src/config/schema";
import { WebUsbFastbootClient } from "../src/fastboot/client";
import * as preflight from "../src/fastboot/preflight";
import { DEVICE_CATALOG, getDeviceProfile } from "../src/types/devices";
import { createInitialImageSelection } from "../src/types/image-selection";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("switches a WPA3 client to transition mode on xun and preserves WPA3 for hotspots", async () => {
  vi.stubGlobal("fetch", async () => Response.json({ releases: [] }));
  render(<App />);
  fireEvent.click(screen.getByText("Image options"));
  fireEvent.click(screen.getByLabelText(/Show experimental devices/i));
  fireEvent.click(screen.getByRole("switch", { name: /^Wi-Fi/ }));
  const security = screen.getByLabelText("Security") as HTMLSelectElement;
  const wpa3 = () => within(security).getByRole("option", { name: "WPA3 only" }) as HTMLOptionElement;
  fireEvent.change(security, { target: { value: "wpa3" } });
  expect(security.value).toBe("wpa3");
  fireEvent.change(screen.getByLabelText("Phone"), { target: { value: "xun" } });
  expect(security.value).toBe("wpa2");
  expect(wpa3().disabled).toBe(true);
  expect(await screen.findByText(/WCN3990 cannot receive/)).toBeTruthy();
  const mode = screen.getByLabelText("Mode");
  fireEvent.change(mode, { target: { value: "ap" } });
  expect(wpa3().disabled).toBe(false);
  fireEvent.change(security, { target: { value: "wpa3" } });
  fireEvent.change(mode, { target: { value: "client" } });
  expect(security.value).toBe("wpa2");
});

it("uses the live xun target only after preflight confirms it", () => {
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  const props = {
    open: true, onClose: vi.fn(), device: getDeviceProfile("xun")!, config: createDefaultConfig(),
    imageSelection: createInitialImageSelection(), frigateSupported: false,
  };
  const { rerender } = render(<CliExportDialog {...props} targetSlot="b" />);
  expect(screen.getByText(/--slot "\$TEST_SLOT"/)).toBeTruthy();
  expect(screen.queryByText(/--slot b/)).toBeNull();
  rerender(<CliExportDialog {...props} targetSlot="a" slotConfirmed />);
  expect(screen.getByText(/--slot a/)).toBeTruthy();
  expect(screen.queryByText(/TEST_SLOT/)).toBeNull();
});

it("selects Arch separately from verified Debian, resets KDE and requires consent after preflight", async () => {
  const device = {
    ...DEVICE_CATALOG.devices[0]!,
    codename: "fixture",
    name: "Test tablet",
    fastbootProducts: ["fixture"],
    supportedDistros: ["debian", "arch"] as const,
    distroVerificationStatus: {
      ...DEVICE_CATALOG.devices[0]!.distroVerificationStatus,
      debian: "verified" as const,
      arch: "experimental" as const,
    },
    supportsKdeDesktop: true,
    allowedBootloaders: ["fixture"],
  };
  const catalog = DEVICE_CATALOG.devices;
  DEVICE_CATALOG.devices = [...catalog, { ...device, supportedDistros: [...device.supportedDistros] }];
  const tag = "v1.0.0";
  const release = {
    tag, checksums: {}, devices: {
      fixture: {
        bootBundle: { name: "headless-phone-boot-fixture.tar.zst", size: 128 },
        rootfsByDistro: {
          debian: { name: "userdata-fixture.simg.zst", size: 256 },
          arch: { name: "userdata-fixture-arch.simg.zst", size: 256 },
        },
      },
      raven: {
        bootBundle: { name: "headless-phone-boot-raven.tar.zst", size: 128 },
        rootfsByDistro: {
          debian: { name: "userdata-raven.simg.zst", size: 256 },
          arch: null,
        },
      },
    },
  };
  vi.stubGlobal("fetch", async (url: string) => Response.json(
    url.startsWith("/api/archive-sha256/") ? { ref: tag, sha256: "a".repeat(64) } : { releases: [release] }
  ));
  vi.spyOn(environment, "useBrowserEnvironment").mockReturnValue({
    webUsbSupported: true, secureContext: true, opfsSupported: false, quotaBytes: null, usageBytes: 0, os: "linux",
  });
  vi.spyOn(WebUsbFastbootClient.prototype, "requestAndConnect").mockResolvedValue({} as USBDevice);
  vi.spyOn(WebUsbFastbootClient.prototype, "sessionId", "get").mockReturnValue(1);
  vi.spyOn(WebUsbFastbootClient.prototype, "sessionState", "get").mockReturnValue("connected");
  vi.spyOn(preflight, "runFastbootPreflight").mockImplementation(async (_, dev, selectedDistro, bootOnly) => preflight.evaluatePreflight({
    device: dev, distro: selectedDistro, bootOnly, usbSessionId: 1, product: "fixture", isUserspace: false, unlocked: true, slotCount: 2,
    currentSlot: "b", versionBootloader: "fixture", versionBaseband: "", serialno: "",
    slots: {
      a: { slot: "a", successful: "yes", unbootable: "no", retryCount: "7" },
      b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "7" },
    },
    maxDownloadSize: 512 * 1024 * 1024,
    partitionSizes: {
      boot_a: 67108864, vendor_boot_a: 67108864, dtbo_a: 16777216, vbmeta_a: 65536,
      boot_b: 67108864, vendor_boot_b: 67108864, dtbo_b: 16777216, vbmeta_b: 65536,
      userdata: 64 * 1024 ** 3,
    },
  }));
  try {
    render(<App />);
    const phone = screen.getByLabelText("Phone");
    expect(screen.getByLabelText("Operating system")).toBeTruthy();
    fireEvent.change(phone, { target: { value: "pdx223" } });
    expect(screen.queryByLabelText("Operating system")).toBeNull();
    fireEvent.change(phone, { target: { value: "fixture" } });
    const os = screen.getByLabelText("Operating system") as HTMLSelectElement;
    expect(os.value).toBe("debian");
    expect(await screen.findByText("userdata-fixture.simg.zst")).toBeTruthy();
    expect(screen.getByRole("option", { name: "Arch Linux ARM — experimental" })).toBeTruthy();
    fireEvent.click(screen.getByText("More options"));
    expect(screen.queryByText(/KDE Plasma desktop/)).toBeNull();
    fireEvent.change(os, { target: { value: "arch" } });
    expect(screen.getByText("userdata-fixture-arch.simg.zst")).toBeTruthy();
    expect(screen.getByText(/Arch Linux ARM is experimental/)).toBeTruthy();
    const plasma = () => screen.getByRole("switch", { name: /KDE Plasma desktop/ }) as HTMLInputElement;
    fireEvent.click(plasma());
    expect((screen.getByLabelText(/Sign in to Plasma automatically/) as HTMLInputElement).checked).toBe(false);
    expect(screen.getByText(/Plasma needs a local password/)).toBeTruthy();
    expect(await screen.findByText(/Source archive pinned/)).toBeTruthy();
    HTMLDialogElement.prototype.showModal = function () { this.open = true; };
    HTMLDialogElement.prototype.close = function () { this.open = false; };
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    fireEvent.click(screen.getByRole("button", { name: /Export for CLI/ }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText(/WARNING: Arch Linux ARM on fixture is experimental/)).toBeTruthy();
    expect(dialog.getByText(/--slot "\$TEST_SLOT"/)).toBeTruthy();
    expect(dialog.getByText(/--distro arch/)).toBeTruthy();
    expect(dialog.getByText(/distro: arch/)).toBeTruthy();
    const yaml = within(dialog.getByRole("heading", { name: "node.yaml" }).closest("section")!);
    fireEvent.click(yaml.getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("distro: arch"));
    fireEvent.click(dialog.getByRole("button", { name: "Close" }));
    fireEvent.change(os, { target: { value: "debian" } });
    expect(screen.queryByText(/KDE Plasma desktop/)).toBeNull();
    fireEvent.change(os, { target: { value: "arch" } });
    expect(plasma().checked).toBe(false);
    fireEvent.change(phone, { target: { value: "pdx223" } });
    expect(screen.queryByLabelText("Operating system")).toBeNull();
    fireEvent.change(phone, { target: { value: "fixture" } });
    expect((screen.getByLabelText("Operating system") as HTMLSelectElement).value).toBe("debian");
    fireEvent.change(screen.getByLabelText("Operating system"), { target: { value: "arch" } });
    fireEvent.click(screen.getByRole("button", { name: /Continue to Connect/ }));
    fireEvent.click(screen.getByRole("button", { name: /Connect phone/ }));
    const consent = await screen.findByRole("checkbox", { name: /Arch Linux ARM is experimental/ });
    fireEvent.click(screen.getByLabelText(/Installing erases all data/));
    const next = screen.getByRole("button", { name: /Continue to Install/ }) as HTMLButtonElement;
    expect(next.disabled).toBe(true);
    fireEvent.click(consent);
    expect(next.disabled).toBe(false);

    // Switching target slot to 'a' on Arch and then returning to Debian must reset targetSlot to defaultSlot ('b')
    fireEvent.click(screen.getByRole("radio", { name: /^a$/ }));
    fireEvent.click(screen.getByRole("button", { name: /^Back$/ }));
    fireEvent.change(screen.getByLabelText("Operating system"), { target: { value: "debian" } });
    fireEvent.click(screen.getByRole("button", { name: /Export for CLI/ }));
    const debDialog = within(screen.getByRole("dialog"));
    expect(debDialog.getByText(/--slot b/)).toBeTruthy();
    expect(debDialog.queryByText(/--slot a/)).toBeNull();
    fireEvent.click(debDialog.getByRole("button", { name: "Close" }));

    // Attesting vbmeta skip on slot 'a' under Arch and then switching OS back to Debian
    // (which resets targetSlot to 'b') must clear vbmetaAttested before Continue to Install unlocks.
    fireEvent.click(screen.getByText("Image options"));
    fireEvent.change(screen.getByLabelText(/Verified Boot/), { target: { value: "skip" } });
    fireEvent.change(screen.getByLabelText("Operating system"), { target: { value: "arch" } });
    fireEvent.click(screen.getByRole("button", { name: /Continue to Connect/ }));
    fireEvent.click(screen.getByRole("radio", { name: /^a$/ }));
    const vbmetaCheckA = screen.getByLabelText(/AVB verification is already disabled on slot/) as HTMLInputElement;
    expect(vbmetaCheckA.checked).toBe(false);
    fireEvent.click(vbmetaCheckA);
    expect(vbmetaCheckA.checked).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: /^Back$/ }));
    fireEvent.change(screen.getByLabelText("Operating system"), { target: { value: "debian" } });
    fireEvent.click(screen.getByRole("button", { name: /Continue to Connect/ }));
    expect((screen.getByRole("radio", { name: /^b\b/ }) as HTMLInputElement).checked).toBe(true);
    const vbmetaCheckB = screen.getByLabelText(/AVB verification is already disabled on slot/) as HTMLInputElement;
    expect(vbmetaCheckB.checked).toBe(false);
    fireEvent.click(screen.getByLabelText(/Installing erases all data/));
    const installBtn = screen.getByRole("button", { name: /Continue to Install/ }) as HTMLButtonElement;
    expect(installBtn.disabled).toBe(true);
    fireEvent.click(vbmetaCheckB);
    expect(installBtn.disabled).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: /^Back$/ }));

    // Boot-only Arch CLI export without a confirmed live slot still requires TEST_SLOT and notes experimental Arch
    const livePhone = screen.getByLabelText("Phone");
    fireEvent.change(livePhone, { target: { value: "pdx223" } });
    fireEvent.change(livePhone, { target: { value: "fixture" } });
    fireEvent.change(screen.getByLabelText("Operating system"), { target: { value: "arch" } });
    fireEvent.click(screen.getByText("Image options"));
    fireEvent.click(screen.getByLabelText(/Boot images only/i));
    fireEvent.click(screen.getByRole("button", { name: /Export for CLI/ }));
    const bootOnlyDialog = within(screen.getByRole("dialog"));
    expect(bootOnlyDialog.getByText(/--slot "\$TEST_SLOT"/)).toBeTruthy();
    expect(bootOnlyDialog.getByText(/WARNING: Arch Linux ARM on fixture is experimental; boot-only/)).toBeTruthy();
    fireEvent.click(bootOnlyDialog.getByRole("button", { name: "Close" }));

    // Selecting Arch on a Debian-only release suppresses release CLI commands; local mode requires TEST_SLOT offline
    fireEvent.change(livePhone, { target: { value: "raven" } });
    fireEvent.click(screen.getByLabelText(/Boot images only/i)); // uncheck boot-only
    fireEvent.change(screen.getByLabelText("Operating system"), { target: { value: "arch" } });
    fireEvent.click(screen.getByRole("button", { name: /Export for CLI/ }));
    const missingRelDialog = within(screen.getByRole("dialog"));
    expect(missingRelDialog.getByText(/does not include an Arch Linux ARM rootfs for raven/)).toBeTruthy();
    expect(missingRelDialog.queryByRole("heading", { name: "Commands" })).toBeNull();
    fireEvent.click(missingRelDialog.getByRole("button", { name: "Close" }));
    fireEvent.click(screen.getByRole("switch", { name: /Use local image files/i }));
    fireEvent.click(screen.getByRole("button", { name: /Export for CLI/ }));
    const verifiedArchLocalDialog = within(screen.getByRole("dialog"));
    expect(verifiedArchLocalDialog.getByText(/--slot "\$TEST_SLOT"/)).toBeTruthy();
    fireEvent.click(verifiedArchLocalDialog.getByRole("button", { name: "Close" }));
  } finally {
    DEVICE_CATALOG.devices = catalog;
  }
});
