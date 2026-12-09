import { parseSshKeysBlock, type ValidatedSshKey } from "./ssh-key";

export const FACTORY_USER = "pixel";
export const FACTORY_PASSWORD_DOC = "headless";
export const DEFAULT_CHARGE_START = 55;
export const DEFAULT_CHARGE_STOP = 70;

export type WifiSecurityMode = "wpa2" | "wpa3" | "open";
export type StaticIpTarget = "none" | "wired" | "wifi";
export type ChargeLimitPreset = "server-safe" | "balanced" | "extended" | "custom";
export type KismetWebAccessMode = "lan" | "loopback";

export interface FrigatePresetConfig {
  enabled: boolean;
  /** Either "--no-camera" or a validated comma-separated lens alias list (e.g., "ultrawide,telephoto"). */
  cameraMode: "internal" | "external-only";
  cameras: string;
  width: number;
  height: number;
  fps: number;
  bitrate: number;
  powerState: number;
  /** Pinned GitHub release tag or commit SHA + verified SHA-256 of its source archive. */
  pinnedRef: string;
  pinnedArchiveSha256: string;
}

export interface KismetPresetConfig {
  enabled: boolean;
  /** "lan" binds 0.0.0.0:2501 with pre-provisioned random admin creds; "loopback" binds 127.0.0.1:2501 (SSH tunnel). */
  webAccess: KismetWebAccessMode;
  /** Feed internal `iw dev wlan0 scan` AP results into Kismet Scanning Mode while staying connected to Wi-Fi/LAN. */
  wifiScan: boolean;
  /** Opt in to active Linux HCI Bluetooth/BLE discovery on onboard hci0. */
  enableBluetooth: boolean;
  /** Pinned GitHub release tag or 40-char commit SHA + verified SHA-256 of its source archive. */
  pinnedRef: string;
  pinnedArchiveSha256: string;
}

export interface HeadlessConfig {
  /** If false, flashes stock userdata with zero ext4 edits (wired DHCP + pixel/headless). */
  customize: boolean;
  hostname: string;
  timezone: string;

  username: string;
  password: string;
  sshKeysText: string;
  disablePasswordAuth: boolean;
  /** When disablePasswordAuth is true, keeping user=pixel, and password is empty: lock factory password. */
  lockFactoryPassword: boolean;

  wifiEnabled: boolean;
  wifiSsid: string;
  wifiSecurity: WifiSecurityMode;
  wifiPsk: string;
  wifiCountry: string;

  staticIpTarget: StaticIpTarget;
  /** Which Linux wired interface glob to bind static IP to when staticIpTarget === "wired". */
  wiredMatchGlob: "en*" | "eth*";
  staticIpCidr: string;
  gateway: string;
  dnsServers: string;

  chargePreset: ChargeLimitPreset;
  chargeStart: number;
  chargeStop: number;

  frigate: FrigatePresetConfig;
  kismet: KismetPresetConfig;
}

export function createDefaultConfig(): HeadlessConfig {
  let detectedTz = "UTC";
  try {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (tz && /^[A-Za-z0-9_+-]+(?:\/[A-Za-z0-9_+-]+)*$/.test(tz)) {
      detectedTz = tz;
    }
  } catch {
    detectedTz = "UTC";
  }

  return {
    customize: false,
    hostname: "",
    timezone: detectedTz,
    username: FACTORY_USER,
    password: "",
    sshKeysText: "",
    disablePasswordAuth: false,
    lockFactoryPassword: true,
    wifiEnabled: false,
    wifiSsid: "",
    wifiSecurity: "wpa2",
    wifiPsk: "",
    wifiCountry: "",
    staticIpTarget: "none",
    wiredMatchGlob: "en*",
    staticIpCidr: "",
    gateway: "",
    dnsServers: "",
    chargePreset: "server-safe",
    chargeStart: DEFAULT_CHARGE_START,
    chargeStop: DEFAULT_CHARGE_STOP,
    frigate: {
      enabled: false,
      cameraMode: "internal",
      cameras: "ultrawide,telephoto",
      width: 1600,
      height: 1200,
      fps: 10,
      bitrate: 3000000,
      powerState: 6,
      pinnedRef: "",
      pinnedArchiveSha256: "",
    },
    kismet: {
      enabled: false,
      webAccess: "loopback",
      wifiScan: true,
      enableBluetooth: true,
      pinnedRef: "",
      pinnedArchiveSha256: "",
    },
  };
}

export const CHARGE_PRESET_VALUES: Record<Exclude<ChargeLimitPreset, "custom">, { start: number; stop: number; label: string }> = {
  "server-safe": { start: 55, stop: 70, label: "24/7 Server Safe (55%–70%, built-in default)" },
  balanced: { start: 60, stop: 80, label: "Balanced (60%–80%)" },
  extended: { start: 75, stop: 90, label: "Extended Reserve (75%–90%)" },
};

const HOSTNAME_RE = /^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$/;
const USERNAME_RE = /^[a-z_][a-z0-9_-]{0,31}$/;
const TIMEZONE_RE = /^[A-Za-z0-9_+-]+(?:\/[A-Za-z0-9_+-]+)*$/;
const COUNTRY_RE = /^[A-Z]{2}$/;
const IPV4_RE = /^(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)$/;
const CIDR4_RE = /^(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\/(?:3[0-2]|[12]?\d)$/;
const CAMERA_TOKEN_RE = /^(?:wide|ultrawide|telephoto|tele|rear|front|front_outer|outer_front|front_inner|inner_front|0|1|0\.2|0\.3|0\.4|1\.5|1\.6)$/;
const PINNED_REF_RE = /^(?:v[0-9A-Za-z._-]{1,63}|[0-9a-f]{40})$/;
const SHA256_HEX_RE = /^[0-9a-f]{64}$/i;
const COMMIT_SHA_RE = /^[0-9a-f]{40}$/;

export type ExpectedFrigateCliLayout = "descriptive" | "legacy" | null;

/**
 * Infer expected on-device CLI naming layout from a release tag:
 *   - v0.2.x -> legacy (`headless-tpu.py`, `headless-mfc-encode.py`, `headless-camera.py`)
 *   - v0.3.0+ -> descriptive (`tpu-ctl`, `mfc-encode`, `camera-ctl`)
 * Returns null for commit SHAs or tags earlier than v0.2.0.
 */
export function expectedFrigateCliLayoutForRef(ref: string): ExpectedFrigateCliLayout {
  const m = /^v(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?$/.exec(ref.trim());
  if (!m) return null;
  const major = Number.parseInt(m[1]!, 10);
  const minor = Number.parseInt(m[2]!, 10);
  if (major === 0 && minor < 2) return null;
  if (major === 0 && minor === 2) return "legacy";
  return "descriptive";
}

/**
 * Tensor G5 (rango / lga) Buenos Edge TPU & WAVE6 VPU internal-camera Frigate support
 * ships in v0.4.0+ (v0.3.0 predates the rango WAVE6/Buenos backend).
 * Returns null for commit SHAs or non-semver refs.
 */
export function supportsRangoFrigateForRef(ref: string): boolean | null {
  const m = /^v(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?$/.exec(ref.trim());
  if (!m) return null;
  const major = Number.parseInt(m[1]!, 10);
  const minor = Number.parseInt(m[2]!, 10);
  if (major > 0) return true;
  return minor >= 4;
}

/**
 * Return true if a release tag is known to predate examples/kismet/ (v0.1.0, v0.2.x, v0.3.0).
 * Tags >= v0.3.1 (such as v0.4.0) and 40-char commit SHAs are allowed; on-device bootstrap also
 * verifies examples/kismet/setup.sh exists inside the SHA-256-verified archive.
 */
export function isKnownKismetIncompatibleRef(ref: string): boolean {
  const trimmed = ref.trim();
  const m = /^v(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?$/.exec(trimmed);
  if (!m) return false;
  const major = Number.parseInt(m[1]!, 10);
  const minor = Number.parseInt(m[2]!, 10);
  const patch = m[3] !== undefined ? Number.parseInt(m[3], 10) : 0;
  if (major !== 0) return false;
  return minor < 3 || (minor === 3 && patch === 0);
}

export interface ConfigValidationResult {
  valid: boolean;
  errors: string[];
  warnings: string[];
  parsedSshKeys: ValidatedSshKey[];
  parsedDns: string[];
}

export function validateHeadlessConfig(
  cfg: HeadlessConfig,
  options?: {
    deviceSoc?: string;
    allowedCameraIds?: string[];
    frigateSupported?: boolean;
    frigateInternalCameraSupported?: boolean;
    kismetSupported?: boolean;
    selectedReleaseTag?: string | null;
    rootfsCliLayout?: "descriptive" | "legacy" | "mixed" | "none";
  }
): ConfigValidationResult {
  const errors: string[] = [];
  const warnings: string[] = [];
  const { validKeys, errors: sshKeyErrors } = parseSshKeysBlock(cfg.sshKeysText);
  const parsedDns: string[] = [];

  if (!cfg.customize) {
    return { valid: true, errors: [], warnings: [], parsedSshKeys: [], parsedDns: [] };
  }

  const host = cfg.hostname.trim();
  if (host && !HOSTNAME_RE.test(host)) {
    errors.push("Hostname must be 1–63 ASCII letters, digits, or hyphens (cannot start or end with a hyphen).");
  }

  const tz = cfg.timezone.trim();
  if (tz && !TIMEZONE_RE.test(tz)) {
    errors.push(`Invalid timezone format: ${JSON.stringify(tz)}`);
  }

  const user = (cfg.username.trim() || FACTORY_USER);
  if (user === "root") {
    errors.push(
      "Username 'root' is not allowed because sshd ships with PermitRootLogin no and the root account is locked; choose a non-root sudo user (e.g. 'pixel' or 'ops')."
    );
  } else if (!USERNAME_RE.test(user)) {
    errors.push(`Invalid Linux username '${user}' (must match ^[a-z_][a-z0-9_-]{0,31}$).`);
  }

  for (const e of sshKeyErrors) {
    errors.push(`SSH key error — ${e}`);
  }

  if (cfg.disablePasswordAuth && validKeys.length === 0) {
    errors.push("Disabling SSH password authentication requires at least one valid SSH public key.");
  }

  // Prevent locking out the user when replacing the factory `pixel` account.
  if (user !== FACTORY_USER && !cfg.password && validKeys.length === 0) {
    errors.push(
      `Creating custom admin user '${user}' locks the default 'pixel' account — provide a password or at least one valid SSH public key so you can log in.`
    );
  }

  if (cfg.disablePasswordAuth && user === FACTORY_USER && !cfg.password) {
    if (cfg.lockFactoryPassword) {
      warnings.push(
        "Factory password for 'pixel' will be locked (key-only SSH + passwordless sudo remain active; USB ttyGS0 serial console will not accept a password login)."
      );
    } else {
      warnings.push(
        "SSH password auth is disabled, but the factory 'pixel' password ('headless') remains active for USB ttyGS0 serial login unless you set a new password or lock it."
      );
    }
  }

  if (cfg.wifiEnabled) {
    const ssid = cfg.wifiSsid.trim();
    if (!ssid) {
      errors.push("Wi-Fi SSID is required when Wi-Fi is enabled.");
    } else if (new TextEncoder().encode(ssid).byteLength > 32) {
      errors.push("Wi-Fi SSID cannot exceed 32 UTF-8 bytes.");
    }
    if (cfg.wifiSecurity !== "open") {
      if (!cfg.wifiPsk) {
        errors.push("Wi-Fi passphrase is required for WPA2/WPA3 networks.");
      } else if (cfg.wifiPsk.length < 8 || cfg.wifiPsk.length > 63) {
        errors.push("WPA2/WPA3 passphrase must be 8–63 characters.");
      }
    }
    const cc = cfg.wifiCountry.trim().toUpperCase();
    if (cc && !COUNTRY_RE.test(cc)) {
      errors.push("Wi-Fi country code must be a 2-letter ISO-3166-1 alpha-2 code (e.g. US, AU, GB, DE).");
    }
  }

  if (cfg.staticIpTarget === "wifi" && !cfg.wifiEnabled) {
    errors.push("Static IP target is set to Wi-Fi, but Wi-Fi is disabled.");
  }

  if (cfg.staticIpTarget !== "none") {
    const cidr = cfg.staticIpCidr.trim();
    if (!CIDR4_RE.test(cidr)) {
      errors.push("Static IP must be a valid IPv4 CIDR (for example: 192.168.88.50/24).");
    }
    const gw = cfg.gateway.trim();
    if (gw && !IPV4_RE.test(gw)) {
      errors.push("Default gateway must be a valid IPv4 address (for example: 192.168.88.1).");
    }
    const rawDns = cfg.dnsServers
      .split(/[\s,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    for (const d of rawDns) {
      if (!IPV4_RE.test(d)) {
        errors.push(`Invalid DNS IPv4 address: '${d}'`);
      } else {
        parsedDns.push(d);
      }
    }
  }

  // Charge limit thresholds (matches charge-limit: 20 <= start < stop <= 100)
  const { start, stop } = resolveChargeThresholds(cfg);
  if (!Number.isInteger(start) || !Number.isInteger(stop)) {
    errors.push("Battery charge start/stop levels must be whole integers.");
  } else if (start < 20 || stop > 100 || start >= stop) {
    errors.push(`Battery charge thresholds must satisfy 20 <= start < stop <= 100 (got ${start}%–${stop}%).`);
  }

  if (cfg.frigate.enabled) {
    if (options?.deviceSoc && !["gs101", "lga"].includes(options.deviceSoc.toLowerCase())) {
      errors.push(
        `The Frigate NVR preset requires a supported Pixel Tensor device (GS101 or Tensor G5); it is not supported on ${options.deviceSoc}.`
      );
    } else if (options?.frigateSupported === false) {
      errors.push(
        "The selected release/rootfs does not include tpu-ctl, mfc-encode, and Docker Compose required by the Frigate NVR example."
      );
    }
    const pinnedRef = cfg.frigate.pinnedRef.trim();
    if (!PINNED_REF_RE.test(pinnedRef)) {
      errors.push("Frigate example bootstrap requires a pinned release tag or 40-char commit SHA.");
    } else {
      const pinLayout = expectedFrigateCliLayoutForRef(pinnedRef);
      const imageLayout =
        options?.rootfsCliLayout ??
        (options?.selectedReleaseTag ? expectedFrigateCliLayoutForRef(options.selectedReleaseTag) : null);
      const isLga = options?.deviceSoc?.toLowerCase() === "lga";
      if (isLga && supportsRangoFrigateForRef(pinnedRef) === false) {
        errors.push(
          `Pinned Frigate archive '${pinnedRef}' predates Tensor G5 (rango) Buenos Edge TPU / WAVE6 VPU support. Pin v0.4.0+ or a 40-char commit SHA containing the rango Frigate backend.`
        );
      } else if (
        isLga &&
        options?.selectedReleaseTag &&
        supportsRangoFrigateForRef(options.selectedReleaseTag) === false
      ) {
        errors.push(
          `Selected release '${options.selectedReleaseTag}' predates Tensor G5 (rango) Buenos Edge TPU / WAVE6 VPU Frigate support. Select v0.4.0+ or a local build.`
        );
      } else if (options?.rootfsCliLayout === "mixed") {
        errors.push(
          "Selected rootfs image mixes legacy headless-*.py tools and renamed CLI tools; use a single clean release image."
        );
      } else if (
        pinLayout &&
        imageLayout &&
        (imageLayout === "legacy" || imageLayout === "descriptive") &&
        pinLayout !== imageLayout
      ) {
        const pinDesc =
          pinLayout === "legacy"
            ? "legacy v0.2.x CLIs (headless-tpu.py, headless-mfc-encode.py, headless-camera.py)"
            : "v0.3.0+ descriptive CLIs (tpu-ctl, mfc-encode, camera-ctl)";
        const imgDesc =
          imageLayout === "legacy" ? "legacy v0.2.x rootfs image" : "v0.3.0+ renamed rootfs image";
        errors.push(
          `Pinned Frigate archive '${pinnedRef}' expects ${pinDesc}, which is incompatible with the selected ${imgDesc}. Pin a tag or commit matching the selected rootfs release.`
        );
      } else if (COMMIT_SHA_RE.test(pinnedRef)) {
        warnings.push(
          isLga
            ? "Frigate pin is a raw commit SHA: ensure its examples/frigate/setup.sh includes Tensor G5 (rango) Buenos TPU and WAVE6 VPU support matching this rootfs."
            : "Frigate pin is a raw commit SHA: ensure its examples/frigate/setup.sh matches the selected rootfs image's CLI era (v0.2.x headless-*.py vs v0.3.0+ tpu-ctl/mfc-encode/camera-ctl)."
        );
      }
    }
    if (!SHA256_HEX_RE.test(cfg.frigate.pinnedArchiveSha256.trim())) {
      errors.push("Frigate example bootstrap requires a verified SHA-256 digest for the pinned repository archive.");
    }
    if (cfg.frigate.cameraMode === "internal") {
      const noInternalCameras =
        options?.frigateInternalCameraSupported === false ||
        (options?.allowedCameraIds !== undefined && options.allowedCameraIds.length === 0);
      if (noInternalCameras) {
        errors.push(
          "Internal phone cameras for Frigate are only supported on verified Pixel Tensor devices with camera presets; select External RTSP only or disable Frigate."
        );
      } else {
        const tokens = cfg.frigate.cameras
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        if (tokens.length < 1 || tokens.length > 2) {
          errors.push("Pixel ISP supports 1 or 2 concurrent internal cameras for Frigate.");
        }
        for (const tok of tokens) {
          if (!CAMERA_TOKEN_RE.test(tok)) {
            errors.push(`Unsupported Frigate camera alias: '${tok}'`);
          }
        }
        if (options?.allowedCameraIds && !options.allowedCameraIds.includes(cfg.frigate.cameras)) {
          warnings.push(
            `Custom camera combination '${cfg.frigate.cameras}' is outside the curated presets for this device; verify sensor IDs with 'camera-ctl list-cameras'.`
          );
        }
      }
    }
    const { width, height, fps, bitrate, powerState } = cfg.frigate;
    if (!Number.isInteger(width) || width < 160 || width > 4096 || width % 2 !== 0) {
      errors.push("Frigate camera width must be an even integer in 160..4096.");
    }
    if (!Number.isInteger(height) || height < 120 || height > 3072 || height % 2 !== 0) {
      errors.push("Frigate camera height must be an even integer in 120..3072.");
    }
    if (!Number.isInteger(fps) || fps < 1 || fps > 60) {
      errors.push("Frigate FPS must be an integer in 1..60.");
    }
    if (!Number.isInteger(bitrate) || bitrate < 100_000 || bitrate > 50_000_000) {
      errors.push("Frigate bitrate must be between 100,000 and 50,000,000 bps.");
    }
    if (!Number.isInteger(powerState) || powerState < 0 || powerState > 7) {
      errors.push("Tensor Edge TPU power state must be an integer in 0..7.");
    }
  }

  if (cfg.kismet.enabled) {
    if (options?.kismetSupported === false) {
      errors.push("The selected device profile does not support the Kismet RF Observer & WIDS example.");
    }
    if (cfg.kismet.webAccess !== "lan" && cfg.kismet.webAccess !== "loopback") {
      errors.push(`Unsupported Kismet Web UI access mode: ${JSON.stringify(cfg.kismet.webAccess)}.`);
    }
    const pinnedRef = cfg.kismet.pinnedRef.trim();
    if (!PINNED_REF_RE.test(pinnedRef)) {
      errors.push("Kismet example bootstrap requires a pinned release tag or 40-char commit SHA.");
    } else if (isKnownKismetIncompatibleRef(pinnedRef)) {
      errors.push(
        `Pinned Kismet archive '${pinnedRef}' predates examples/kismet/ (added after v0.3.0). Pin a release tag >= v0.4.0 or a 40-char commit SHA containing examples/kismet/setup.sh.`
      );
    }
    if (!SHA256_HEX_RE.test(cfg.kismet.pinnedArchiveSha256.trim())) {
      errors.push("Kismet example bootstrap requires a verified SHA-256 digest for the pinned repository archive.");
    }
    if (!cfg.kismet.wifiScan && !cfg.kismet.enableBluetooth) {
      warnings.push(
        "Kismet internal Wi-Fi AP scan and Bluetooth discovery are both disabled; attach an external USB-C Wi-Fi monitor adapter or RTL-SDR dongle for capture sources."
      );
    }
    if (cfg.kismet.webAccess === "lan") {
      warnings.push(
        "Kismet LAN access serves its Web UI and login over plaintext HTTP on port 2501; only enable this on trusted networks, or use Localhost only with an SSH tunnel."
      );
    }
  }

  return {
    valid: errors.length === 0,
    errors,
    warnings,
    parsedSshKeys: validKeys,
    parsedDns,
  };
}

export function resolveChargeThresholds(cfg: HeadlessConfig): { start: number; stop: number } {
  if (cfg.chargePreset === "custom") {
    return { start: cfg.chargeStart, stop: cfg.chargeStop };
  }
  const preset = CHARGE_PRESET_VALUES[cfg.chargePreset];
  return { start: preset.start, stop: preset.stop };
}

/**
 * Shared setup.sh flag builder used by both first-boot cloud-init bootstrap and CLI export.
 */
export function buildKismetSetupArgs(cfg: Pick<HeadlessConfig, "username" | "kismet">): string[] {
  const username = cfg.username.trim() || FACTORY_USER;
  const bindAddress = cfg.kismet.webAccess === "lan" ? "0.0.0.0" : "127.0.0.1";
  return [
    "--user",
    username,
    "--bind-address",
    bindAddress,
    ...(cfg.kismet.wifiScan ? ["--wifi-scan"] : []),
    cfg.kismet.enableBluetooth ? "--enable-bluetooth" : "--no-bluetooth",
    "--force-config",
  ];
}
