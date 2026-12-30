import { DEFAULT_DISTRO, distroSupportsWorkload, isTensorFrigateSoc, type Distro } from "../types/devices";
import { parseSshKeysBlock, type ValidatedSshKey } from "./ssh-key";

export const FACTORY_USER = "admin";
export const LEGACY_FACTORY_USER = "pixel";
export const FACTORY_PASSWORD_DOC = "headless";
export const DEFAULT_CHARGE_START = 55;
export const DEFAULT_CHARGE_STOP = 70;
export const DEFAULT_WIFI_AP_IP_CIDR = "10.42.0.1/24";

export type WifiMode = "client" | "ap";
export type WifiSecurityMode = "wpa2" | "wpa3" | "open";
export type WifiApBand = "2.4ghz" | "5ghz";
export type StaticIpTarget = "none" | "wired" | "wifi";
export type ChargeLimitPreset = "server-safe" | "balanced" | "extended" | "custom";
export type KismetWebAccessMode = "lan" | "loopback";

export const WIFI_AP_BAND_CONFIG: Record<WifiApBand, { frequency: number; channel: number; label: string }> = {
  "2.4ghz": { frequency: 2437, channel: 6, label: "2.4 GHz (channel 6)" },
  "5ghz": { frequency: 5180, channel: 36, label: "5 GHz (channel 36)" },
};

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
  /** Pinned GitHub release tag or commit SHA + SHA-256 of its source archive. */
  pinnedRef: string;
  pinnedArchiveSha256: string;
  /** True once the user edits the tag/SHA fields manually (disables automatic release-tag tracking). */
  manualPin?: boolean;
}

export interface KismetPresetConfig {
  enabled: boolean;
  /** "lan" binds 0.0.0.0:2501 with pre-provisioned random admin creds; "loopback" binds 127.0.0.1:2501 (SSH tunnel). */
  webAccess: KismetWebAccessMode;
  /** Feed internal `iw dev wlan0 scan` AP results into Kismet Scanning Mode while staying connected to Wi-Fi/LAN. */
  wifiScan: boolean;
  /** Opt in to active Linux HCI Bluetooth/BLE discovery on onboard hci0. */
  enableBluetooth: boolean;
  /** Pinned GitHub release tag or 40-char commit SHA + SHA-256 of its source archive. */
  pinnedRef: string;
  pinnedArchiveSha256: string;
  /** True once the user edits the tag/SHA fields manually (disables automatic release-tag tracking). */
  manualPin?: boolean;
}

export interface T3osPresetConfig {
  enabled: boolean;
  /** Install isolated Xvnc/Openbox virtual agent screens + Chrome/Chromium + desktop MCP server. */
  includeDesktop: boolean;
  /** Enable the t3os nftables firewall (preserving LAN, tailnet, SSH, and USB gadget usb0). */
  enableFirewall: boolean;
  /** Install Tailscale and configure the operator user for `tailscale serve`. */
  installTailscale: boolean;
  /** Pinned GitHub release tag or 40-char commit SHA + SHA-256 of its source archive. */
  pinnedRef: string;
  pinnedArchiveSha256: string;
  /** True once the user edits the tag/SHA fields manually (disables automatic release-tag tracking). */
  manualPin?: boolean;
}

export interface HeadlessConfig {
  /** If false, flashes stock userdata with zero ext4 edits (wired DHCP + default factory account / headless). */
  customize: boolean;
  hostname: string;
  timezone: string;

  username: string;
  password: string;
  sshKeysText: string;
  disablePasswordAuth: boolean;
  /** When disablePasswordAuth is true, keeping the image's factory user, and password is empty: lock factory password. */
  lockFactoryPassword: boolean;

  wifiEnabled: boolean;
  wifiMode: WifiMode;
  wifiSsid: string;
  wifiSecurity: WifiSecurityMode;
  wifiPsk: string;
  wifiCountry: string;
  wifiApBand: WifiApBand;
  /** Optional IPv4 CIDR for the AP gateway & DHCP server (blank defaults to 10.42.0.1/24). */
  wifiApIpCidr: string;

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
  t3os: T3osPresetConfig;
  kdeDesktop: {
    enabled: boolean;
    autologin: boolean;
    pinnedRef: string;
    pinnedArchiveSha256: string;
    manualPin?: boolean;
  };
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
    username: "",
    password: "",
    sshKeysText: "",
    disablePasswordAuth: false,
    lockFactoryPassword: true,
    wifiEnabled: false,
    wifiMode: "client",
    wifiSsid: "",
    wifiSecurity: "wpa2",
    wifiPsk: "",
    wifiCountry: "",
    wifiApBand: "2.4ghz",
    wifiApIpCidr: "",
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
    kdeDesktop: { enabled: false, autologin: false, pinnedRef: "", pinnedArchiveSha256: "" },
    kismet: {
      enabled: false,
      webAccess: "loopback",
      wifiScan: true,
      enableBluetooth: true,
      pinnedRef: "",
      pinnedArchiveSha256: "",
    },
    t3os: {
      enabled: false,
      includeDesktop: true,
      enableFirewall: true,
      installTailscale: true,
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
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;
const PRINTABLE_ASCII_RE = /^[\x20-\x7e]+$/;
const IPV4_RE = /^(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)$/;
const CIDR4_RE = /^(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\/(?:3[0-2]|[12]?\d)$/;
const CANONICAL_CIDR4_RE =
  /^(?:(?:0|[1-9]\d?|1\d\d|2[0-4]\d|25[0-5])\.){3}(?:0|[1-9]\d?|1\d\d|2[0-4]\d|25[0-5])\/(?:0|[1-9]|[12]\d|3[0-2])$/;

export interface ParsedApIpv4Cidr {
  cidr: string;
  ip: string;
  prefix: number;
  poolOffset: number | null;
  poolSize: number | null;
}

export function parseApIpv4Cidr(raw: string): { ok: true; value: ParsedApIpv4Cidr } | { ok: false; error: string } {
  const cidr = raw.trim() || DEFAULT_WIFI_AP_IP_CIDR;
  if (!CANONICAL_CIDR4_RE.test(cidr)) {
    return {
      ok: false,
      error: `AP IPv4 address must be a canonical CIDR without leading zeros (for example: ${DEFAULT_WIFI_AP_IP_CIDR}).`,
    };
  }
  const [ipPart, prefixPart] = cidr.split("/") as [string, string];
  const prefix = Number.parseInt(prefixPart, 10);
  if (prefix < 8 || prefix > 29) {
    return { ok: false, error: "AP IPv4 prefix length must be between /8 and /29 so there is room for DHCP clients." };
  }
  const octets = ipPart.split(".").map((o) => Number.parseInt(o, 10));
  const first = octets[0]!;
  const second = octets[1]!;
  if (first === 0 || first === 127 || first >= 224 || (first === 169 && second === 254)) {
    return {
      ok: false,
      error: `AP IPv4 address '${ipPart}' cannot use loopback, link-local, multicast, or reserved ranges.`,
    };
  }
  const ipInt = (((octets[0]! << 24) | (octets[1]! << 16) | (octets[2]! << 8) | octets[3]!) >>> 0);
  const mask = prefix === 0 ? 0 : ((0xffffffff << (32 - prefix)) >>> 0);
  const network = (ipInt & mask) >>> 0;
  const broadcast = (network | (~mask >>> 0)) >>> 0;
  if (ipInt === network || ipInt === broadcast) {
    return {
      ok: false,
      error: `AP IPv4 address '${cidr}' must be a usable host address (not the network or broadcast address).`,
    };
  }
  // For /24 or larger subnets, use a tidy .10..+100 pool (systemd-networkd skips the AP's own IP).
  // For smaller subnets (/25../29), omit explicit PoolOffset/PoolSize so systemd-networkd auto-sizes.
  const canonicalIp = octets.join(".");
  const canonicalCidr = `${canonicalIp}/${prefix}`;
  const poolOffset = prefix <= 24 ? 10 : null;
  const poolSize = prefix <= 24 ? 100 : null;
  return {
    ok: true,
    value: { cidr: canonicalCidr, ip: canonicalIp, prefix, poolOffset, poolSize },
  };
}
const CAMERA_TOKEN_RE = /^(?:wide|ultrawide|telephoto|tele|rear|front|front_outer|outer_front|front_inner|inner_front|0|1|0\.2|0\.3|0\.4|1\.5|1\.6)$/;
export const PINNED_REF_RE = /^(?:v[0-9A-Za-z._-]{1,63}|[0-9a-f]{40})$/;
export const SHA256_HEX_RE = /^[0-9a-f]{64}$/i;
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
 * Pixel 4 (flame / sm8150) external-RTSP Frigate support with Qualcomm Venus 5.4
 * h264_v4l2m2m hardware decode (`--hwaccel auto`) ships in v0.6.0+.
 * Returns null for commit SHAs or non-semver refs.
 */
export function supportsFlameFrigateForRef(ref: string): boolean | null {
  const m =
    /^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$/.exec(
      ref.trim()
    );
  if (!m) return null;
  const major = Number.parseInt(m[1]!, 10);
  const minor = Number.parseInt(m[2]!, 10);
  const patch = Number.parseInt(m[3]!, 10);
  const prerelease = m[4];
  if (major > 0) return true;
  if (minor > 6) return true;
  if (minor < 6) return false;
  // SemVer precedence: v0.6.0-rc.1 < v0.6.0, whereas v0.6.1-rc.1 > v0.6.0
  return patch > 0 || !prerelease;
}

/**
 * Return true if a release tag is known to predate examples/kismet/ (v0.1.0 through v0.4.0).
 * Tags >= v0.4.1 (such as v0.5.0) and 40-char commit SHAs are allowed; on-device bootstrap also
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
  return minor < 4 || (minor === 4 && patch === 0);
}

/**
 * Return true if a release tag is known to predate examples/t3os/ (v0.1.0 through v0.8.0).
 * Tags >= v0.8.1 (such as v0.9.0) and 40-char commit SHAs are allowed; on-device bootstrap also
 * verifies examples/t3os/setup.sh exists inside the SHA-256-verified archive.
 */
export function isKnownT3osIncompatibleRef(ref: string): boolean {
  const trimmed = ref.trim();
  const m = /^v(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?$/.exec(trimmed);
  if (!m) return false;
  const major = Number.parseInt(m[1]!, 10);
  const minor = Number.parseInt(m[2]!, 10);
  const patch = m[3] !== undefined ? Number.parseInt(m[3], 10) : 0;
  if (major !== 0) return false;
  return minor < 8 || (minor === 8 && patch === 0);
}

const AUTO_BOOTCTRL_MIN_RELEASE: Partial<Record<string, { minor: number; label: string }>> = {
  pdx223: { minor: 7, label: "v0.7.0+" },
  oriole: { minor: 8, label: "v0.8.0+" },
};

/**
 * Return the minimum release tag label (e.g. `"v0.7.0+"`, `"v0.8.0+"`) that first
 * shipped automatic A/B boot-success marking for devices that had earlier `none` builds.
 */
export function autoBootctrlMinReleaseLabel(codename: string): string | null {
  return AUTO_BOOTCTRL_MIN_RELEASE[codename]?.label ?? null;
}

/**
 * Determine whether the selected image/release is known to ship automatic A/B
 * boot-success marking (`mark-boot-ok`) in its rootfs `/etc/headless-phone/bootctrl.conf`:
 *   - Returns `false` if the device disables bootctrl (`BOOTCTRL_BACKEND="none"`) or the
 *     selected release predates the device's bootctrl qualification (e.g. `pdx223` `<= v0.6.0`,
 *     `oriole` `< v0.8.0`).
 *   - Returns `null` when rootfs bootctrl support cannot be verified (boot-only installs, which
 *     keep the existing rootfs in place, local images on devices with older `none` builds, or
 *     prereleases of the qualification release such as `v0.7.0-rc.1` / `v0.8.0-rc.1`).
 *   - Returns `true` when the selected rootfs is known to ship automatic boot-success marking.
 */
export function supportsAutoBootctrlForSelection(
  device: {
    codename: string;
    bootctrlBackend: string;
    distroVerificationStatus?: Record<Distro, "verified" | "experimental">;
  },
  mode: "release" | "local",
  selectedReleaseTag: string | null,
  bootOnly: boolean,
  distro: Distro = DEFAULT_DISTRO
): boolean | null {
  if (device.bootctrlBackend === "none") return false;
  if (!bootOnly && distro !== DEFAULT_DISTRO && device.distroVerificationStatus?.[distro] !== "verified") {
    return false;
  }
  const floor = AUTO_BOOTCTRL_MIN_RELEASE[device.codename];
  if (floor) {
    if (bootOnly || mode === "local" || !selectedReleaseTag) return null;
    const m =
      /^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$/.exec(
        selectedReleaseTag.trim()
      );
    if (!m) return null;
    const major = Number.parseInt(m[1]!, 10);
    const minor = Number.parseInt(m[2]!, 10);
    const patch = Number.parseInt(m[3]!, 10);
    const prerelease = m[4];
    if (major > 0) return true;
    if (minor > floor.minor) return true;
    if (minor < floor.minor) return false;
    return patch > 0 || !prerelease ? true : null;
  }
  return true;
}

/**
 * Infer the baked-in factory admin account (`/etc/headless-phone/factory-user`) for a release tag:
 *   - <= v0.6.x -> "pixel" (legacy factory account name)
 *   - >= v0.7.0 -> "admin" (generic device-neutral factory account name)
 * Returns null for commit SHAs, local images, or unrecognized tags.
 */
export function expectedFactoryUserForRelease(tag: string | null | undefined): string | null {
  if (!tag) return null;
  const m = /^v(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?$/.exec(tag.trim());
  if (!m) return null;
  const major = Number.parseInt(m[1]!, 10);
  const minor = Number.parseInt(m[2]!, 10);
  if (major > 0 || minor >= 7) return FACTORY_USER;
  return LEGACY_FACTORY_USER;
}

/**
 * Resolve the effective target username: an explicit non-empty value wins;
 * otherwise keep the selected image's known factory account (e.g. `pixel` for
 * `<= v0.6.x` releases, `admin` for `>= v0.7.0` or unresolved local builds).
 */
export function resolveTargetUsername(rawUsername: string, knownFactoryUser: string | null): string {
  const trimmed = rawUsername.trim();
  if (trimmed) return trimmed;
  return knownFactoryUser ?? FACTORY_USER;
}

/**
 * Return true when `username` matches the image's known factory user, or (for local images whose
 * `/etc/headless-phone/factory-user` is probed later during staging) matches either the current
 * generic default (`admin`) or legacy (`pixel`) factory account.
 */
export function isPossibleFactoryUser(username: string, imageFactoryUser: string | null): boolean {
  if (imageFactoryUser) return username === imageFactoryUser;
  return username === FACTORY_USER || username === LEGACY_FACTORY_USER;
}

export interface ConfigValidationResult {
  valid: boolean;
  errors: string[];
  warnings: string[];
  parsedSshKeys: ValidatedSshKey[];
  parsedDns: string[];
}

export function isXun(codename?: string, soc?: string): boolean {
  return codename === "xun" || soc?.toLowerCase() === "sm6225";
}

export function validateHeadlessConfig(
  cfg: HeadlessConfig,
  options?: {
    deviceCodename?: string;
    deviceSoc?: string;
    allowedCameraIds?: string[];
    frigateSupported?: boolean;
    frigateInternalCameraSupported?: boolean;
    kismetSupported?: boolean;
    distro?: Distro;
    kdeDesktopSupported?: boolean;
    selectedReleaseTag?: string | null;
    imageFactoryUser?: string | null;
    rootfsCliLayout?: "descriptive" | "legacy" | "mixed" | "none";
  }
): ConfigValidationResult {
  const errors: string[] = [];
  const warnings: string[] = [];
  const { validKeys, errors: sshKeyErrors } = parseSshKeysBlock(cfg.sshKeysText);
  const parsedDns: string[] = [];

  if (!cfg.customize && !cfg.kdeDesktop.enabled && !cfg.t3os.enabled) {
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

  const knownFactoryUser =
    options?.imageFactoryUser?.trim() ||
    (options?.selectedReleaseTag ? expectedFactoryUserForRelease(options.selectedReleaseTag) : null);
  const effectiveFactoryUser = knownFactoryUser ?? FACTORY_USER;
  const user = resolveTargetUsername(cfg.username, knownFactoryUser);
  if (user === "root") {
    errors.push(
      "Username 'root' is not allowed because sshd ships with PermitRootLogin no and the root account is locked; choose a non-root sudo user (e.g. 'admin' or 'ops')."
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

  // Prevent locking out the user when replacing the image's factory account.
  // For unresolved local images (`knownFactoryUser === null`), only `FACTORY_USER` (`admin`) may omit
  // credentials here — and the WebUSB worker still verifies `/etc/headless-phone/factory-user` before seeding.
  if (user !== effectiveFactoryUser && !cfg.password && validKeys.length === 0) {
    errors.push(
      knownFactoryUser
        ? `Creating admin user '${user}' locks the selected image's default '${knownFactoryUser}' account — provide a password or at least one valid SSH public key so you can log in (or leave Username blank / set '${knownFactoryUser}').`
        : `Creating custom admin user '${user}' locks the default '${FACTORY_USER}' account — provide a password or at least one valid SSH public key so you can log in.`
    );
  }

  if (cfg.disablePasswordAuth && isPossibleFactoryUser(user, knownFactoryUser) && !cfg.password) {
    const targetFactoryLabel = knownFactoryUser ?? user;
    if (cfg.lockFactoryPassword) {
      warnings.push(
        `Factory password for '${targetFactoryLabel}' will be locked (key-only SSH + passwordless sudo remain active; USB ttyGS0 serial console will not accept a password login).`
      );
    } else {
      warnings.push(
        `SSH password auth is disabled, but the factory '${targetFactoryLabel}' password ('headless') remains active for USB ttyGS0 serial login unless you set a new password or lock it.`
      );
    }
  }

  if (cfg.wifiEnabled) {
    const isAp = cfg.wifiMode === "ap";
    const ssid = isAp ? cfg.wifiSsid.trim() : cfg.wifiSsid;
    if (cfg.wifiMode !== "client" && cfg.wifiMode !== "ap") {
      errors.push(`Unsupported Wi-Fi mode: '${String(cfg.wifiMode)}'.`);
    }
    if (!ssid) {
      errors.push("Wi-Fi SSID is required when Wi-Fi is enabled.");
    } else if (CONTROL_CHAR_RE.test(ssid)) {
      errors.push("Wi-Fi SSID cannot contain control characters or newlines.");
    } else if (new TextEncoder().encode(ssid).byteLength > 32) {
      errors.push("Wi-Fi SSID cannot exceed 32 UTF-8 bytes.");
    }
    if (cfg.wifiMode === "client" && cfg.wifiSecurity === "wpa3" && isXun(options?.deviceCodename, options?.deviceSoc)) {
      errors.push(
        "WCN3990 on xun cannot receive unicast frames with the 802.11w protected management frames (PMF) required by WPA3-only networks. Choose WPA2 / WPA3 transition or Open."
      );
    }
    if (cfg.wifiSecurity !== "open") {
      if (!cfg.wifiPsk) {
        errors.push("Wi-Fi passphrase is required for WPA2/WPA3 networks.");
      } else if (cfg.wifiPsk.length < 8 || cfg.wifiPsk.length > 63) {
        errors.push("WPA2/WPA3 passphrase must be 8–63 characters.");
      } else if (!PRINTABLE_ASCII_RE.test(cfg.wifiPsk)) {
        errors.push("WPA2/WPA3 passphrase must contain printable ASCII characters only.");
      } else if (isAp && cfg.wifiPsk.includes('"')) {
        errors.push('Access point passphrase cannot contain double quotes (").');
      }
    }
    const cc = cfg.wifiCountry.trim().toUpperCase();
    if (cc && !COUNTRY_RE.test(cc)) {
      errors.push("Wi-Fi country code must be a 2-letter ISO-3166-1 alpha-2 code (e.g. US, AU, GB, DE).");
    }
    if (isAp) {
      if (!(cfg.wifiApBand in WIFI_AP_BAND_CONFIG)) {
        errors.push(`Unsupported Wi-Fi AP band: '${String(cfg.wifiApBand)}'.`);
      } else if (cfg.wifiApBand === "5ghz" && !cc) {
        errors.push("A 2-letter Country code (e.g. US, AU, DE) is required for a 5 GHz Access Point.");
      }
      const apIp = parseApIpv4Cidr(cfg.wifiApIpCidr);
      if (!apIp.ok) {
        errors.push(apIp.error);
      }
    }
  }

  if (cfg.staticIpTarget === "wifi" && !cfg.wifiEnabled) {
    errors.push("Static IP target is set to Wi-Fi, but Wi-Fi is disabled.");
  } else if (cfg.staticIpTarget === "wifi" && cfg.wifiMode === "ap") {
    errors.push(
      "Static IP on Wi-Fi is only available in Wi-Fi client mode; set the Access Point address in Wi-Fi settings instead."
    );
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

  const effectiveDistro: Distro = options?.distro ?? DEFAULT_DISTRO;
  if (cfg.frigate.enabled) {
    const socLower = options?.deviceSoc?.toLowerCase() ?? "";
    const isTensor = !socLower || isTensorFrigateSoc(socLower);
    const isLga = socLower === "lga";
    const isFlame = socLower === "sm8150";
    if (!distroSupportsWorkload(effectiveDistro, "frigate")) {
      errors.push(
        "The Frigate NVR example preset currently supports Debian only (examples/frigate/setup.sh uses APT)."
      );
    } else if (!isTensor && options?.frigateSupported !== true) {
      errors.push(
        `The Frigate NVR preset requires a supported Pixel Tensor device (GS101 or Tensor G5) or Pixel 4 (sm8150); it is not supported on ${options?.deviceSoc}.`
      );
    } else if (options?.frigateSupported === false) {
      errors.push(
        isTensor
          ? "The selected release/rootfs does not include tpu-ctl, mfc-encode, and Docker Compose required by the Frigate NVR example."
          : "The selected release/rootfs does not support the Frigate NVR example on this device."
      );
    }
    const pinnedRef = cfg.frigate.pinnedRef.trim();
    if (!PINNED_REF_RE.test(pinnedRef)) {
      errors.push("Frigate example bootstrap requires a pinned release tag or 40-char commit SHA.");
    } else if (isFlame) {
      if (supportsFlameFrigateForRef(pinnedRef) === false) {
        errors.push(
          `Pinned Frigate archive '${pinnedRef}' predates Pixel 4 (flame) external-RTSP + Qualcomm Venus 5.4 (--hwaccel auto) Frigate support. Pin v0.6.0+ or a 40-char commit SHA containing the flame Frigate backend.`
        );
      } else if (
        options?.selectedReleaseTag &&
        supportsFlameFrigateForRef(options.selectedReleaseTag) === false
      ) {
        errors.push(
          `Selected release '${options.selectedReleaseTag}' predates Pixel 4 (flame) Frigate support. Select v0.6.0+ or a local build.`
        );
      } else if (COMMIT_SHA_RE.test(pinnedRef)) {
        warnings.push(
          "Frigate pin is a raw commit SHA: ensure its examples/frigate/setup.sh includes Qualcomm Venus 5.4 (--hwaccel auto) support for Pixel 4."
        );
      }
    } else {
      const pinLayout = expectedFrigateCliLayoutForRef(pinnedRef);
      const imageLayout =
        options?.rootfsCliLayout ??
        (options?.selectedReleaseTag ? expectedFrigateCliLayoutForRef(options.selectedReleaseTag) : null);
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
        !isTensor ||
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
    if (isTensor && (!Number.isInteger(powerState) || powerState < 0 || powerState > 7)) {
      errors.push("Tensor Edge TPU power state must be an integer in 0..7.");
    }
  }

  if (cfg.kdeDesktop.enabled) {
    const keepsFactoryPassword =
      user === knownFactoryUser && !cfg.password && !(cfg.disablePasswordAuth && cfg.lockFactoryPassword);
    if (!cfg.kdeDesktop.autologin && !cfg.password.trim() && !keepsFactoryPassword) {
      errors.push("Set a local password or enable automatic sign-in for KDE Plasma. SSH keys cannot unlock the login screen.");
    }
    if (!distroSupportsWorkload(effectiveDistro, "kde-desktop") || options?.kdeDesktopSupported !== true) {
      errors.push("KDE Plasma requires Arch Linux ARM on a device with desktop support.");
    }
    if (!PINNED_REF_RE.test(cfg.kdeDesktop.pinnedRef.trim())) {
      errors.push("KDE Plasma requires a pinned release tag or 40-character commit SHA containing examples/kde-desktop/setup.sh.");
    }
    if (!SHA256_HEX_RE.test(cfg.kdeDesktop.pinnedArchiveSha256.trim())) {
      errors.push("KDE Plasma requires a verified SHA-256 digest for the pinned repository archive.");
    }
  }

  if (cfg.kismet.enabled) {
    if (!distroSupportsWorkload(effectiveDistro, "kismet")) {
      errors.push(
        "The Kismet RF Observer & WIDS example preset currently supports Debian only (examples/kismet/setup.sh uses APT)."
      );
    } else if (options?.kismetSupported === false) {
      errors.push("The selected device profile does not support the Kismet RF Observer & WIDS example.");
    }
    if (user === "kismet") {
      errors.push(
        "Username 'kismet' is reserved for the unprivileged kismet.service account when the Kismet example is enabled; choose a different SSH operator username."
      );
    }
    if (cfg.kismet.webAccess !== "lan" && cfg.kismet.webAccess !== "loopback") {
      errors.push(`Unsupported Kismet Web UI access mode: ${JSON.stringify(cfg.kismet.webAccess)}.`);
    }
    const pinnedRef = cfg.kismet.pinnedRef.trim();
    if (!PINNED_REF_RE.test(pinnedRef)) {
      errors.push("Kismet example bootstrap requires a pinned release tag or 40-char commit SHA.");
    } else if (isKnownKismetIncompatibleRef(pinnedRef)) {
      errors.push(
        `Pinned Kismet archive '${pinnedRef}' predates examples/kismet/ (added after v0.4.0). Pin a release tag >= v0.5.0 or a 40-char commit SHA containing examples/kismet/setup.sh.`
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

  if (cfg.t3os.enabled) {
    const pinnedRef = cfg.t3os.pinnedRef.trim();
    if (!PINNED_REF_RE.test(pinnedRef)) {
      errors.push("t3os recipe bootstrap requires a pinned release tag or 40-char commit SHA.");
    } else if (isKnownT3osIncompatibleRef(pinnedRef)) {
      errors.push(
        `Pinned t3os archive '${pinnedRef}' predates examples/t3os/ (added after v0.8.0). Pin a release tag >= v0.9.0 or a 40-char commit SHA containing examples/t3os/setup.sh.`
      );
    }
    if (!SHA256_HEX_RE.test(cfg.t3os.pinnedArchiveSha256.trim())) {
      errors.push("t3os recipe bootstrap requires a verified SHA-256 digest for the pinned repository archive.");
    }
    const keepsFactoryPassword =
      isPossibleFactoryUser(user, knownFactoryUser) &&
      !cfg.password.trim() &&
      !(cfg.disablePasswordAuth && cfg.lockFactoryPassword);
    if (keepsFactoryPassword) {
      warnings.push(
        "The factory default password is still active with t3os enabled; set a strong password or SSH keys with password authentication disabled before connecting to untrusted networks."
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
  void cfg.username;
  const bindAddress = cfg.kismet.webAccess === "lan" ? "0.0.0.0" : "127.0.0.1";
  return [
    "--user",
    "kismet",
    "--bind-address",
    bindAddress,
    ...(cfg.kismet.wifiScan ? ["--wifi-scan"] : []),
    cfg.kismet.enableBluetooth ? "--enable-bluetooth" : "--no-bluetooth",
    "--force-config",
  ];
}
