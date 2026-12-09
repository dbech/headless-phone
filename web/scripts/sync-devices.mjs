/**
 * Synchronize device profiles from ../kernel/VERSIONS.env and ../devices/<codename>/device.env
 * into web/src/generated/devices.json so the web installer never drifts from the OS profiles.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const WEB_ROOT = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(WEB_ROOT, "..");

const VERSIONS_ENV_PATH = path.join(REPO_ROOT, "kernel", "VERSIONS.env");
const DEVICES_DIR = path.join(REPO_ROOT, "devices");
const OUTPUT_PATH = path.join(WEB_ROOT, "src", "generated", "devices.json");

/**
 * Parse a simple shell KEY="VALUE" env file, supporting multi-line double-quoted strings
 * and ${VAR:-default} / ${VAR} substitutions against a provided scope.
 */
export function parseEnvFile(text, baseScope = {}) {
  const vars = { ...baseScope };
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  let i = 0;

  while (i < lines.length) {
    const raw = lines[i];
    i += 1;
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;

    const eqIdx = raw.indexOf("=");
    if (eqIdx <= 0) continue;

    const key = raw.slice(0, eqIdx).trim();
    if (!/^[A-Z0-9_]+$/.test(key)) continue;

    let rest = raw.slice(eqIdx + 1).trim();

    if (rest.startsWith('"')) {
      let val = rest.slice(1);
      // Support multi-line double-quoted values (e.g., VENDOR_BOOTCONFIG)
      while (!val.includes('"') && i < lines.length) {
        val += "\n" + lines[i];
        i += 1;
      }
      const closeIdx = val.indexOf('"');
      if (closeIdx >= 0) {
        val = val.slice(0, closeIdx);
      }
      vars[key] = expandVars(val, vars);
    } else if (rest.startsWith("'")) {
      let val = rest.slice(1);
      while (!val.includes("'") && i < lines.length) {
        val += "\n" + lines[i];
        i += 1;
      }
      const closeIdx = val.indexOf("'");
      if (closeIdx >= 0) {
        val = val.slice(0, closeIdx);
      }
      vars[key] = val;
    } else {
      // Unquoted value — strip trailing comment
      const hashIdx = rest.indexOf("#");
      if (hashIdx >= 0) rest = rest.slice(0, hashIdx);
      vars[key] = expandVars(rest.trim(), vars);
    }
  }

  return vars;
}

function expandVars(input, scope) {
  return input.replace(/\$\{([A-Z0-9_]+)(?::-([^}]*))?\}/g, (_match, name, fallback) => {
    const hit = scope[name];
    if (hit !== undefined && hit !== "") return hit;
    return fallback !== undefined ? expandVars(fallback, scope) : "";
  });
}

function parseIntStrict(raw, label, fallback) {
  if (raw === undefined || raw === "") return fallback;
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isFinite(parsed) || parsed <= 0) {
    throw new Error(`Invalid integer for ${label}: ${JSON.stringify(raw)}`);
  }
  return parsed;
}

const FASTBOOT_PRODUCT_TOKEN_RE = /^[A-Za-z0-9._+-]{1,64}$/;

function assertValidProductToken(value, label) {
  if (typeof value !== "string") {
    throw new Error(`Invalid ${label} entry: expected non-empty string, got ${typeof value}`);
  }
  const trimmed = value.trim();
  if (!trimmed || !FASTBOOT_PRODUCT_TOKEN_RE.test(trimmed)) {
    throw new Error(`Invalid ${label} token: ${JSON.stringify(value)}`);
  }
  return trimmed;
}

/**
 * Parse whitespace/comma-separated FASTBOOT_PRODUCTS from device.env (or a string array),
 * always including `codename` first and deduplicating with exact case matching (mirroring
 * `tools/flash.py`'s exact-case product allowlist). Rejects null/non-string/invalid tokens.
 */
export function parseFastbootProducts(raw, codename) {
  const normalizedCodename = assertValidProductToken(codename, "codename");
  let tokens = [];

  if (raw === undefined) {
    tokens = [];
  } else if (typeof raw === "string") {
    const trimmedRaw = raw.trim();
    if (trimmedRaw.length > 0) {
      tokens = trimmedRaw
        .split(/[\s,]+/)
        .map((s) => s.trim())
        .filter(Boolean)
        .map((t) => assertValidProductToken(t, "FASTBOOT_PRODUCTS"));
      if (tokens.length === 0) {
        throw new Error(`Invalid FASTBOOT_PRODUCTS value (no valid tokens): ${JSON.stringify(raw)}`);
      }
    }
  } else if (Array.isArray(raw)) {
    if (raw.length === 0) {
      throw new Error("Invalid FASTBOOT_PRODUCTS array: cannot be empty");
    }
    tokens = raw.map((entry) => assertValidProductToken(entry, "FASTBOOT_PRODUCTS"));
  } else {
    throw new Error(`Invalid FASTBOOT_PRODUCTS value: expected string or string[], got ${raw === null ? "null" : typeof raw}`);
  }

  const seen = new Set();
  const result = [];
  for (const token of [normalizedCodename, ...tokens]) {
    if (!seen.has(token)) {
      seen.add(token);
      result.push(token);
    }
  }
  return result;
}

const DEFAULT_USB_METADATA = {
  usbVendorId: "18d1",
  usbProductId: "4ee0",
  fastbootInterfaceLabel: "Android Bootloader Interface",
  fastbootEntrySteps: [
    "Power off the phone.",
    "Hold Volume Down + Power until Fastboot Mode appears.",
    "Connect it to this computer with a USB-C data cable.",
  ],
  fastbootReturnHint: "Hold Volume Down while it restarts to get back to Fastboot Mode.",
};

/**
 * Per-device UI metadata that isn't encoded in device.env (camera lenses, USB/fastboot UX, and hardware notes).
 */
export const DEVICE_METADATA = {
  raven: {
    verificationStatus: "verified",
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified: wired GigE, Wi-Fi 6, Docker CE, OLED KMS off (0.22 W idle), devinfo A/B slot-success, Tensor Edge TPU, MFC 4K encode, and 4-lens ISP.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate: true,
    supportsKismet: true,
    ...DEFAULT_USB_METADATA,
    cameras: [
      { id: "ultrawide,telephoto", label: "Rear Ultrawide + 4× Telephoto (0.3 + 0.4)", dual: true },
      { id: "rear,front", label: "Rear + Front (0 + 1)", dual: true },
      { id: "wide,ultrawide", label: "Rear Wide + Ultrawide (0.2 + 0.3)", dual: true },
      { id: "wide,telephoto", label: "Rear Wide + 4× Telephoto (0.2 + 0.4)", dual: true },
      { id: "ultrawide", label: "Rear Ultrawide only (0.3)", dual: false },
      { id: "wide", label: "Rear Wide only (0.2)", dual: false },
      { id: "telephoto", label: "Rear 4× Telephoto only (0.4)", dual: false },
      { id: "front", label: "Front only (1)", dual: false },
    ],
  },
  pdx223: {
    verificationStatus: "verified",
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified on mainline Linux: UFS 3.1, OLED off, Wi-Fi 6E, Bluetooth 5.2, Adreno 730 headless GPU, Docker CE, and USB-C dual-role. Automatic A/B boot-success marking is not enabled yet, so reboots count down slot retries until marked successful manually.",
    defaultSlot: "a",
    preferDefaultSlot: true,
    supportsFrigate: false,
    supportsKismet: true,
    usbVendorId: "0fce",
    usbProductId: "0dde",
    fastbootInterfaceLabel: "S1Boot Fastboot",
    fastbootEntrySteps: [
      "Power off the phone.",
      "Hold Volume Up while plugging in the USB-C data cable until the LED turns blue (Fastboot Mode).",
    ],
    fastbootReturnHint:
      "Power off the phone, then hold Volume Up while plugging in USB-C to get back to Fastboot Mode.",
    cameras: [],
  },
  oriole: {
    verificationStatus: "experimental",
    statusLabel: "Experimental (profile ready)",
    statusSummary:
      "Shares GS101 raviole kernel & Header v4 layout with raven; awaiting live hardware verification. Uses BOOTCTRL_BACKEND=none (slot-retry-count will decrement across reboots until slot-success is marked manually).",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate: true,
    supportsKismet: false,
    ...DEFAULT_USB_METADATA,
    cameras: [
      { id: "rear,front", label: "Rear + Front (0 + 1)", dual: true },
      { id: "wide,ultrawide", label: "Rear Wide + Ultrawide (0.2 + 0.3)", dual: true },
      { id: "ultrawide", label: "Rear Ultrawide only (0.3)", dual: false },
      { id: "wide", label: "Rear Wide only (0.2)", dual: false },
      { id: "front", label: "Front only (1)", dual: false },
    ],
  },
  rango: {
    verificationStatus: "verified",
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified on Pixel 10 Pro Fold (Tensor G5 / lga, Linux 6.18.66 LTS, 5-partition Header v4): Debian 13, Docker CE, /dev/kvm, dual OLED KMS off, devinfo v3.19 active-slot mark-boot-ok (same-slot OTA), Wi-Fi 7, PowerVR DXT OpenCL 3.0 GPU, Buenos Edge TPU + LiteRT-LM on-device LLMs, GXP Aurora DSP, WAVE6 VPU H.264/HEVC/VP9/AV1, all 5 Dublin ISP cameras, direct 8×8/4×4 VL53L8CX ToF, 58 AoC sensors, AoC audio, radios, haptics, torch, hinge Hall switch, and 32-rail ODPM. Requires stock super/vendor matching the 17-qpr2-muzel (Dec 2026 QPR2) release.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate: true,
    supportsKismet: true,
    ...DEFAULT_USB_METADATA,
    cameras: [
      { id: "ultrawide,telephoto", label: "Rear Ultrawide + 5× Telephoto (0.3 + 0.4)", dual: true },
      { id: "rear,front", label: "Rear + Front (0 + 1)", dual: true },
      { id: "wide,ultrawide", label: "Rear Wide + Ultrawide (0.2 + 0.3)", dual: true },
      { id: "wide,telephoto", label: "Rear Wide + 5× Telephoto (0.2 + 0.4)", dual: true },
      { id: "ultrawide", label: "Rear Ultrawide only (0.3)", dual: false },
      { id: "wide", label: "Rear Wide only (0.2)", dual: false },
      { id: "telephoto", label: "Rear 5× Telephoto only (0.4)", dual: false },
      { id: "front", label: "Front logical (1)", dual: false },
      { id: "front_outer", label: "Outer Cover Front (1.5)", dual: false },
      { id: "front_inner", label: "Inner Unfolded Front (1.6)", dual: false },
    ],
  },
};

export function buildDeviceProfile(dirName, parsed) {
  const codename = parsed.DEVICE_CODENAME || dirName;
  const allowRaw = parsed.BOOTCTRL_ALLOW_BOOTLOADERS || "";
  const allowedBootloaders = allowRaw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const fastbootProducts = parseFastbootProducts(parsed.FASTBOOT_PRODUCTS, codename);
  const bootHeaderVersion = parseIntStrict(parsed.BOOT_HEADER_VERSION, `${codename}.BOOT_HEADER_VERSION`, 4);
  const hasInitBoot = parsed.HAS_INIT_BOOT === "1";
  const hasVendorBoot =
    parsed.HAS_VENDOR_BOOT !== undefined ? parsed.HAS_VENDOR_BOOT === "1" : bootHeaderVersion >= 3;
  const hasVendorKernelBoot = parsed.HAS_VENDOR_KERNEL_BOOT === "1";
  const hasDtbo = parsed.HAS_DTBO !== undefined ? parsed.HAS_DTBO === "1" : true;
  const avbHashFooter = parsed.AVB_HASH_FOOTER === "1";
  const requiredDtbSymbols = (parsed.REQUIRED_DTB_SYMBOLS || "")
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  const supportsChargeLimit = parsed.CHARGE_LIMIT_ENABLED !== "0";

  const extra = DEVICE_METADATA[codename] ?? {
    verificationStatus: "experimental",
    statusLabel: "Experimental",
    statusSummary: "Device profile present under devices/.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate:
      (parsed.DEVICE_SOC || "").toLowerCase() === "gs101" &&
      parsed.BUILD_TPU_RUNTIME !== "0" &&
      parsed.BUILD_CAMERA_RUNTIME !== "0",
    supportsKismet: true,
    ...DEFAULT_USB_METADATA,
    cameras: [
      { id: "rear,front", label: "Rear + Front (0 + 1)", dual: true },
      { id: "rear", label: "Rear only (0)", dual: false },
      { id: "front", label: "Front only (1)", dual: false },
    ],
  };

  return {
    codename,
    name: parsed.DEVICE_NAME || codename,
    arch: parsed.DEVICE_ARCH || "arm64",
    soc: parsed.DEVICE_SOC || "unknown",
    fastbootProducts,
    kernelBackend: parsed.KERNEL_BACKEND || "unknown",
    kleafTarget: parsed.KLEAF_TARGET || "",
    bootHeaderVersion,
    hasInitBoot,
    hasVendorBoot,
    hasVendorKernelBoot,
    hasDtbo,
    avbHashFooter,
    requiredDtbSymbols,
    rootfsPartition: parsed.ROOTFS_PARTITION || "userdata",
    rootfsLabel: parsed.ROOTFS_LABEL || "headless-root",
    partitionLimits: {
      boot: parseIntStrict(parsed.BOOT_PARTITION_SIZE, `${codename}.BOOT_PARTITION_SIZE`, 67108864),
      vendor_boot: parseIntStrict(
        parsed.VENDOR_BOOT_PARTITION_SIZE,
        `${codename}.VENDOR_BOOT_PARTITION_SIZE`,
        67108864
      ),
      vendor_kernel_boot: parseIntStrict(
        parsed.VENDOR_KERNEL_BOOT_PARTITION_SIZE,
        `${codename}.VENDOR_KERNEL_BOOT_PARTITION_SIZE`,
        67108864
      ),
      dtbo: parseIntStrict(parsed.DTBO_PARTITION_SIZE, `${codename}.DTBO_PARTITION_SIZE`, 16777216),
      init_boot: parseIntStrict(parsed.INIT_BOOT_PARTITION_SIZE, `${codename}.INIT_BOOT_PARTITION_SIZE`, 8388608),
    },
    bootctrlBackend: parsed.BOOTCTRL_BACKEND || "none",
    allowedBootloaders,
    verificationStatus: extra.verificationStatus,
    statusLabel: extra.statusLabel,
    statusSummary: extra.statusSummary,
    defaultSlot: extra.defaultSlot,
    preferDefaultSlot: extra.preferDefaultSlot,
    supportsChargeLimit,
    supportsFrigate: extra.supportsFrigate,
    supportsKismet: extra.supportsKismet ?? true,
    usbVendorId: extra.usbVendorId,
    usbProductId: extra.usbProductId,
    fastbootInterfaceLabel: extra.fastbootInterfaceLabel,
    fastbootEntrySteps: extra.fastbootEntrySteps,
    fastbootReturnHint: extra.fastbootReturnHint,
    cameras: extra.cameras,
  };
}

export function buildDeviceCatalog() {
  const versionsText = fs.readFileSync(VERSIONS_ENV_PATH, "utf8");
  const baseVersions = parseEnvFile(versionsText);

  const entries = fs
    .readdirSync(DEVICES_DIR, { withFileTypes: true })
    .filter((d) => d.isDirectory())
    .map((d) => d.name);

  const devices = [];
  for (const dirName of entries) {
    const envPath = path.join(DEVICES_DIR, dirName, "device.env");
    if (!fs.existsSync(envPath)) continue;

    const parsed = parseEnvFile(fs.readFileSync(envPath, "utf8"), baseVersions);
    devices.push(buildDeviceProfile(dirName, parsed));
  }

  // Keep primary verified target raven first, then other verified devices, then experimental devices.
  devices.sort((a, b) => {
    if (a.codename === "raven") return -1;
    if (b.codename === "raven") return 1;
    if (a.verificationStatus !== b.verificationStatus) {
      return a.verificationStatus === "verified" ? -1 : 1;
    }
    return a.codename.localeCompare(b.codename);
  });

  return {
    repository: "dbech/headless-phone",
    repoUrl: "https://github.com/dbech/headless-phone",
    debianSuite: baseVersions.DEBIAN_SUITE || "trixie",
    ravenFactoryBuildId: baseVersions.RAVEN_FACTORY_BUILD_ID || "",
    ravenGrapheneOsRelease: baseVersions.RAVEN_GRAPHENEOS_STABLE_RELEASE || "",
    ravenBootloaderVersion: baseVersions.RAVEN_BOOTLOADER_VERSION || "",
    devices,
  };
}

function main() {
  const catalog = buildDeviceCatalog();

  fs.mkdirSync(path.dirname(OUTPUT_PATH), { recursive: true });
  const serialized = JSON.stringify(catalog, null, 2) + "\n";

  // Write only if changed so Vite HMR/timestamps stay clean
  const existing = fs.existsSync(OUTPUT_PATH) ? fs.readFileSync(OUTPUT_PATH, "utf8") : "";
  if (existing !== serialized) {
    fs.writeFileSync(OUTPUT_PATH, serialized, "utf8");
  }
  console.log(`Synced ${catalog.devices.length} device profile(s) -> ${path.relative(WEB_ROOT, OUTPUT_PATH)}`);

  // Bundle WASM license notices + verified checksums directly into public/licenses/ so deployed dist/ is self-contained.
  const wasmNoticePath = path.join(WEB_ROOT, "wasm", "SOURCES-AND-LICENSES.txt");
  const wasmSumsPath = path.join(WEB_ROOT, "wasm", "WASM-CHECKSUMS.txt");
  const bundledNoticeOut = path.join(WEB_ROOT, "public", "licenses", "WASM-SOURCES-AND-LICENSES.txt");
  if (fs.existsSync(wasmNoticePath) && fs.existsSync(wasmSumsPath)) {
    const noticeText = fs.readFileSync(wasmNoticePath, "utf8").trimEnd();
    const sumsText = fs.readFileSync(wasmSumsPath, "utf8").trimEnd();
    const combined =
      `${noticeText}\n\n========================================================================================\n` +
      `5. Bundled WebAssembly Binary SHA-256 Checksums (web/wasm/WASM-CHECKSUMS.txt)\n` +
      `========================================================================================\n\n` +
      `${sumsText}\n`;
    fs.mkdirSync(path.dirname(bundledNoticeOut), { recursive: true });
    const prevBundled = fs.existsSync(bundledNoticeOut) ? fs.readFileSync(bundledNoticeOut, "utf8") : "";
    if (prevBundled !== combined) {
      fs.writeFileSync(bundledNoticeOut, combined, "utf8");
    }
  }
}

function isDirectExecution() {
  if (!process.argv[1]) return false;
  try {
    return fs.realpathSync(process.argv[1]) === fs.realpathSync(__filename);
  } catch {
    return false;
  }
}

if (isDirectExecution()) {
  main();
}
