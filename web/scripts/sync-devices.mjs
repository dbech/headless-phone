#!/usr/bin/env node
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
function parseEnvFile(text, baseScope = {}) {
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

/**
 * Per-device UI metadata that isn't encoded in device.env (camera lenses & hardware notes).
 */
const DEVICE_METADATA = {
  raven: {
    verificationStatus: "verified",
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified: wired GigE, Wi-Fi 6, Docker CE, OLED KMS off (0.22 W idle), devinfo A/B slot-success, Tensor Edge TPU, MFC 4K encode, and 4-lens ISP.",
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
  oriole: {
    verificationStatus: "experimental",
    statusLabel: "Experimental (profile ready)",
    statusSummary:
      "Shares GS101 raviole kernel & Header v4 layout with raven; awaiting live hardware verification. Uses BOOTCTRL_BACKEND=none (slot-retry-count will decrement across reboots until slot-success is marked manually).",
    cameras: [
      { id: "rear,front", label: "Rear + Front (0 + 1)", dual: true },
      { id: "wide,ultrawide", label: "Rear Wide + Ultrawide (0.2 + 0.3)", dual: true },
      { id: "ultrawide", label: "Rear Ultrawide only (0.3)", dual: false },
      { id: "wide", label: "Rear Wide only (0.2)", dual: false },
      { id: "front", label: "Front only (1)", dual: false },
    ],
  },
};

function main() {
  const versionsText = fs.readFileSync(VERSIONS_ENV_PATH, "utf8");
  const baseVersions = parseEnvFile(versionsText);

  const entries = fs
    .readdirSync(DEVICES_DIR, { withFileTypes: true })
    .filter((d) => d.isDirectory())
    .map((d) => d.name)
    .sort((a, b) => {
      // Keep verified primary target raven first
      if (a === "raven") return -1;
      if (b === "raven") return 1;
      return a.localeCompare(b);
    });

  const devices = [];
  for (const dirName of entries) {
    const envPath = path.join(DEVICES_DIR, dirName, "device.env");
    if (!fs.existsSync(envPath)) continue;

    const parsed = parseEnvFile(fs.readFileSync(envPath, "utf8"), baseVersions);
    const codename = parsed.DEVICE_CODENAME || dirName;
    const allowRaw = parsed.BOOTCTRL_ALLOW_BOOTLOADERS || "";
    const allowedBootloaders = allowRaw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);

    const extra = DEVICE_METADATA[codename] ?? {
      verificationStatus: "experimental",
      statusLabel: "Experimental",
      statusSummary: "Device profile present under devices/.",
      cameras: [
        { id: "rear,front", label: "Rear + Front (0 + 1)", dual: true },
        { id: "rear", label: "Rear only (0)", dual: false },
        { id: "front", label: "Front only (1)", dual: false },
      ],
    };

    devices.push({
      codename,
      name: parsed.DEVICE_NAME || codename,
      arch: parsed.DEVICE_ARCH || "arm64",
      soc: parsed.DEVICE_SOC || "unknown",
      kernelBackend: parsed.KERNEL_BACKEND || "unknown",
      kleafTarget: parsed.KLEAF_TARGET || "",
      bootHeaderVersion: parseIntStrict(parsed.BOOT_HEADER_VERSION, `${codename}.BOOT_HEADER_VERSION`, 4),
      hasInitBoot: parsed.HAS_INIT_BOOT === "1",
      rootfsPartition: parsed.ROOTFS_PARTITION || "userdata",
      rootfsLabel: parsed.ROOTFS_LABEL || "headless-root",
      partitionLimits: {
        boot: parseIntStrict(parsed.BOOT_PARTITION_SIZE, `${codename}.BOOT_PARTITION_SIZE`, 67108864),
        vendor_boot: parseIntStrict(
          parsed.VENDOR_BOOT_PARTITION_SIZE,
          `${codename}.VENDOR_BOOT_PARTITION_SIZE`,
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
      cameras: extra.cameras,
    });
  }

  const catalog = {
    repository: "dbech/headless-phone",
    repoUrl: "https://github.com/dbech/headless-phone",
    debianSuite: baseVersions.DEBIAN_SUITE || "trixie",
    ravenFactoryBuildId: baseVersions.RAVEN_FACTORY_BUILD_ID || "",
    ravenGrapheneOsRelease: baseVersions.RAVEN_GRAPHENEOS_STABLE_RELEASE || "",
    ravenBootloaderVersion: baseVersions.RAVEN_BOOTLOADER_VERSION || "",
    devices,
  };

  fs.mkdirSync(path.dirname(OUTPUT_PATH), { recursive: true });
  const serialized = JSON.stringify(catalog, null, 2) + "\n";

  // Write only if changed so Vite HMR/timestamps stay clean
  const existing = fs.existsSync(OUTPUT_PATH) ? fs.readFileSync(OUTPUT_PATH, "utf8") : "";
  if (existing !== serialized) {
    fs.writeFileSync(OUTPUT_PATH, serialized, "utf8");
  }
  console.log(`Synced ${devices.length} device profile(s) -> ${path.relative(WEB_ROOT, OUTPUT_PATH)}`);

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

main();
