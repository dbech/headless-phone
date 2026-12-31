import { vi } from "vitest";
import type { HardwareVerificationContext } from "../../scripts/sync-devices.mjs";
import type { DeviceReleaseBundle, ReleaseAssetInfo, ReleaseSummary } from "../../src/api/releases";
import * as envMod from "../../src/components/Environment";
import { WebUsbFastbootClient } from "../../src/fastboot/client";
import * as preflightMod from "../../src/fastboot/preflight";
import { DEFAULT_DISTRO, KNOWN_DISTROS, type DeviceProfile, type Distro } from "../../src/types/devices";

export function installDialogPolyfill(): () => void {
  const origShowModal = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "showModal");
  const origClose = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "close");

  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.setAttribute("open", "");
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.removeAttribute("open");
    this.open = false;
  });

  return () => {
    if (origShowModal) {
      Object.defineProperty(HTMLDialogElement.prototype, "showModal", origShowModal);
    } else {
      delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).showModal;
    }
    if (origClose) {
      Object.defineProperty(HTMLDialogElement.prototype, "close", origClose);
    } else {
      delete (HTMLDialogElement.prototype as Partial<HTMLDialogElement>).close;
    }
  };
}

function makeAsset(tag: string, id: number, name: string, size: number): ReleaseAssetInfo {
  return {
    id,
    name,
    size,
    updatedAt: "2026-12-16T00:00:00Z",
    proxyUrl: `/api/releases/${tag}/${name}`,
    githubUrl: `https://github.com/dbech/headless-phone/releases/download/${tag}/${name}`,
    digest: null,
  };
}

export interface ReleaseDeviceSpec {
  codename: string;
  includeArch?: boolean;
}

export function makeReleaseSummary(
  tag: string,
  deviceSpecs: Array<string | ReleaseDeviceSpec>,
  opts?: { withChecksums?: boolean }
): ReleaseSummary {
  const devices: Record<string, DeviceReleaseBundle> = {};
  let nextId = 1;
  for (const spec of deviceSpecs) {
    const codename = typeof spec === "string" ? spec : spec.codename;
    const includeArch = typeof spec === "string" ? false : Boolean(spec.includeArch);
    const defaultRootfs = makeAsset(tag, nextId++, `userdata-${codename}.simg.zst`, 400_000_000);
    const archRootfs = includeArch ? makeAsset(tag, nextId++, `userdata-${codename}-arch.simg.zst`, 400_000_000) : null;
    const rootfsByDistro = Object.fromEntries(KNOWN_DISTROS.map((d) => [d, null])) as Record<
      Distro,
      ReleaseAssetInfo | null
    >;
    rootfsByDistro[DEFAULT_DISTRO] = defaultRootfs;
    if (includeArch && "arch" in rootfsByDistro) {
      rootfsByDistro.arch = archRootfs;
    }
    devices[codename] = {
      codename,
      bootBundle: makeAsset(tag, nextId++, `headless-phone-boot-${codename}.tar.zst`, 30_000_000),
      rootfsByDistro,
      rootfs: defaultRootfs,
      archRootfs,
      licenseDocs: [],
      sourceArchives: [],
    };
  }
  return {
    tag,
    name: `headless-phone ${tag}`,
    prerelease: false,
    publishedAt: "2026-12-16T00:00:00Z",
    htmlUrl: `https://github.com/dbech/headless-phone/releases/tag/${tag}`,
    targetCommitish: "master",
    checksums: opts?.withChecksums ? makeAsset(tag, nextId++, "SHA256SUMS.txt", 512) : null,
    devices,
  };
}

export function mockAppFastbootEnv(opts: {
  getPreflightInput: (
    device: DeviceProfile,
    sessionId: number,
    selectedDistro: Distro,
    bootOnly: boolean
  ) => Parameters<typeof preflightMod.evaluatePreflight>[0];
  quotaBytes?: number | null;
}): void {
  vi.spyOn(envMod, "useBrowserEnvironment").mockReturnValue({
    webUsbSupported: true,
    secureContext: true,
    opfsSupported: false,
    quotaBytes: opts.quotaBytes === undefined ? 4 * 1024 * 1024 * 1024 : opts.quotaBytes,
    usageBytes: 0,
    os: "linux",
  });

  let mockSessionId = 0;
  vi.spyOn(WebUsbFastbootClient.prototype, "requestAndConnect").mockImplementation(async () => {
    mockSessionId += 1;
    return {} as USBDevice;
  });
  vi.spyOn(WebUsbFastbootClient.prototype, "sessionId", "get").mockImplementation(() => mockSessionId);
  vi.spyOn(WebUsbFastbootClient.prototype, "sessionState", "get").mockImplementation(() =>
    mockSessionId > 0 ? "connected" : "disconnected"
  );
  vi.spyOn(preflightMod, "runFastbootPreflight").mockImplementation(async (_client, dev, selectedDistro, bootOnly) =>
    preflightMod.evaluatePreflight(opts.getPreflightInput(dev, mockSessionId, selectedDistro ?? DEFAULT_DISTRO, Boolean(bootOnly)))
  );
}

export function createMemoryCache(): Cache {
  const entries = new Map<string, { status: number; headers: [string, string][]; body: string }>();
  const toKey = (req: RequestInfo | URL) => (typeof req === "string" ? req : req instanceof URL ? req.toString() : req.url);
  return {
    match: async (req: RequestInfo | URL) => {
      const hit = entries.get(toKey(req));
      return hit ? new Response(hit.body, { status: hit.status, headers: hit.headers }) : undefined;
    },
    put: async (req: RequestInfo | URL, resp: Response) => {
      entries.set(toKey(req), {
        status: resp.status,
        headers: Array.from(resp.headers.entries()),
        body: await resp.text(),
      });
    },
  } as unknown as Cache;
}

export function makeHardwareVerificationRecord(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  const baseChecks = {
    bootloader_unlocked: true,
    stage1_initramfs_boot: true,
    debian_cold_boot_ssh: true,
    networking_verified: true,
    usb_recovery_console: true,
    docker_verified: true,
    ab_bootctrl_verified: true,
    same_slot_ota_verified: true,
    webusb_install_verified: true,
    cross_slot_ota_verified: false,
  };
  const { required_checks: checkOverrides, ...rest } = overrides;
  return {
    schema_version: 1,
    device: "fake",
    verified_on_real_hardware: true,
    verified_date: "2026-12-18",
    verified_by: "test",
    hardware_units: "Test unit",
    kernel_backend: "mainline",
    kernel_commit: "v7.3.8",
    kernel_release: "7.3.8",
    is_ab_device: true,
    boot_header_version: 4,
    has_init_boot: false,
    has_vendor_boot: true,
    has_vendor_kernel_boot: false,
    has_dtbo: true,
    avb_hash_footer: false,
    bootctrl_backend: "devinfo",
    bootctrl_allow_slot_switch: false,
    fastboot_product: "fake",
    bootloader_versions: ["bl-1"],
    required_checks:
      checkOverrides && typeof checkOverrides === "object"
        ? { ...baseChecks, ...(checkOverrides as Record<string, unknown>) }
        : baseChecks,
    notes: "Synthetic verification check",
    ...rest,
  };
}

export function makeHardwareVerificationContext(
  overrides: Partial<HardwareVerificationContext> = {}
): HardwareVerificationContext {
  return {
    codename: "fake",
    fastbootProducts: ["fake"],
    kernelBackend: "mainline",
    expectedKernelCommit: "v7.3.8",
    bootHeaderVersion: 4,
    hasInitBoot: false,
    hasVendorBoot: true,
    hasVendorKernelBoot: false,
    hasDtbo: true,
    avbHashFooter: false,
    bootctrlBackend: "devinfo",
    bootctrlAllowSlotSwitch: false,
    allowedBootloaders: ["bl-1"],
    isAb: true,
    ...overrides,
  };
}
