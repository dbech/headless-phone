#!/usr/bin/env node
/**
 * Synchronize device profiles from ../kernel/VERSIONS.env and ../devices/<codename>/device.env
 * into web/src/generated/devices.json so the web installer never drifts from the OS profiles.
 *
 * Enforces the exact same strict declarative env grammar and real-hardware verification gate
 * as tools/verify_device_profiles.py (fail-closed):
 *   - Rejects `export`, duplicate keys, command substitutions, and non-assignment shell lines.
 *   - Rejects untrimmed / invalid enum values for KERNEL_BACKEND, BOOTCTRL_BACKEND,
 *     DEVICE_UNLOCK_METHOD, and DEVICE_VERIFICATION_STATUS.
 *   - Refuses `verificationStatus: "verified"` unless `devices/<codename>/hardware-verification.json`
 *     exists, is valid, binds kernel_backend, kernel_commit, is_ab_device, boot_header_version,
 *     bootctrl_backend, exact tested bootloader_versions set, and all 7 required_checks === true.
 *   - Refuses `verificationStatus: "verified"` for non-A/B (`IS_AB_DEVICE="0"`) profiles because
 *     the WebUSB preflight requires A/B slot-count === 2.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const WEB_ROOT = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(WEB_ROOT, "..");

const OUTPUT_PATH = path.join(WEB_ROOT, "src", "generated", "devices.json");

const SUPPORTED_KERNEL_BACKENDS = new Set(["grapheneos-6.1", "grapheneos-6.18", "motorola-6.1", "mainline"]);
const SUPPORTED_VERIFICATION_STATUSES = new Set(["experimental", "verified"]);
const SUPPORTED_UNLOCK_METHODS = new Set(["standard-fastboot", "motorola-portal"]);
const SUPPORTED_BOOTCTRL_BACKENDS = new Set(["none", "devinfo", "gpt-ab", "bcb"]);

const REQUIRED_HARDWARE_CHECKS = [
  "bootloader_unlocked",
  "stage1_initramfs_boot",
  "debian_cold_boot_ssh",
  "networking_verified",
  "usb_recovery_console",
  "ab_bootctrl_verified",
  "docker_verified",
];

const PLACEHOLDER_RE = /\b(todo|tbd|placeholder|untested|changeme|fixme)\b/i;
const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const HEX4_RE = /^[0-9a-fA-F]{4}$/;
const KEY_RE = /^[A-Z][A-Z0-9_]*$/;
const DISALLOWED_SHELL_EXPR_RE = /\$\(|`|(?<!\\)\$[A-Za-z0-9_]/;

/**
 * Parse a strict declarative shell KEY="VALUE" env file, supporting multi-line double-quoted strings
 * and ${VAR:-default} / ${VAR} substitutions against a provided scope.
 * Rejects `export`, duplicate assignments, command substitutions, unclosed quotes, and arbitrary shell code.
 */
export function parseEnvFile(text, baseScope = {}, sourceLabel = "<env>") {
  const vars = { ...baseScope };
  const seenKeys = new Set();
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  let idx = 0;

  while (idx < lines.length) {
    const lineNo = idx + 1;
    const raw = lines[idx++];
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;

    if (raw !== raw.trimStart()) {
      throw new Error(`${sourceLabel}:${lineNo}: unexpected indented statement outside quotes: ${JSON.stringify(trimmed)}`);
    }

    const eqIdx = raw.indexOf("=");
    if (eqIdx <= 0) {
      throw new Error(`${sourceLabel}:${lineNo}: unsupported non-assignment statement: ${JSON.stringify(trimmed)}`);
    }

    const key = raw.slice(0, eqIdx);
    if (!KEY_RE.test(key)) {
      throw new Error(
        `${sourceLabel}:${lineNo}: invalid variable name ${JSON.stringify(key)} (only bare UPPER_SNAKE_CASE assignments are permitted)`
      );
    }
    if (seenKeys.has(key)) {
      throw new Error(`${sourceLabel}:${lineNo}: duplicate assignment to ${JSON.stringify(key)}`);
    }
    seenKeys.add(key);

    let rest = raw.slice(eqIdx + 1);
    if (rest.startsWith('"')) {
      let val = rest.slice(1);
      let closed = false;
      let trailing = "";
      while (true) {
        const closeIdx = val.indexOf('"');
        if (closeIdx >= 0) {
          trailing = val.slice(closeIdx + 1).trim();
          val = val.slice(0, closeIdx);
          closed = true;
          break;
        }
        if (idx >= lines.length) break;
        val += "\n" + lines[idx++];
      }
      if (!closed) {
        throw new Error(`${sourceLabel}:${lineNo}: unterminated double-quoted string for ${JSON.stringify(key)}`);
      }
      if (trailing && !trailing.startsWith("#")) {
        throw new Error(`${sourceLabel}:${lineNo}: unexpected trailing text after quoted value for ${JSON.stringify(key)}`);
      }
      if (DISALLOWED_SHELL_EXPR_RE.test(val)) {
        throw new Error(`${sourceLabel}:${lineNo}: disallowed shell expansion/substitution in ${JSON.stringify(key)}`);
      }
      vars[key] = expandVars(val, vars);
    } else if (rest.startsWith("'")) {
      let val = rest.slice(1);
      let closed = false;
      let trailing = "";
      while (true) {
        const closeIdx = val.indexOf("'");
        if (closeIdx >= 0) {
          trailing = val.slice(closeIdx + 1).trim();
          val = val.slice(0, closeIdx);
          closed = true;
          break;
        }
        if (idx >= lines.length) break;
        val += "\n" + lines[idx++];
      }
      if (!closed) {
        throw new Error(`${sourceLabel}:${lineNo}: unterminated single-quoted string for ${JSON.stringify(key)}`);
      }
      if (trailing && !trailing.startsWith("#")) {
        throw new Error(`${sourceLabel}:${lineNo}: unexpected trailing text after quoted value for ${JSON.stringify(key)}`);
      }
      vars[key] = val;
    } else {
      const hashIdx = rest.indexOf("#");
      if (hashIdx >= 0) rest = rest.slice(0, hashIdx);
      const valRaw = rest.trim();
      if (/[;|&`]/.test(valRaw) || valRaw.includes("$(") || DISALLOWED_SHELL_EXPR_RE.test(valRaw)) {
        throw new Error(`${sourceLabel}:${lineNo}: disallowed shell expression in ${JSON.stringify(key)}: ${JSON.stringify(valRaw)}`);
      }
      vars[key] = expandVars(valRaw, vars);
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
  if (!/^\d+$/.test(raw)) {
    throw new Error(`Invalid integer for ${label}: ${JSON.stringify(raw)}`);
  }
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isSafeInteger(parsed) || parsed <= 0) {
    throw new Error(`Invalid integer for ${label}: ${JSON.stringify(raw)}`);
  }
  return parsed;
}

function isValidIsoDate(str) {
  const m = DATE_RE.exec(str);
  if (!m) return false;
  const year = Number(m[1]);
  const month = Number(m[2]);
  const day = Number(m[3]);
  const d = new Date(Date.UTC(year, month - 1, day));
  return d.getUTCFullYear() === year && d.getUTCMonth() === month - 1 && d.getUTCDate() === day;
}

function expectedKernelCommit(kernelBackend, parsed) {
  if (kernelBackend === "grapheneos-6.1") return (parsed.GRAPHENEOS_KERNEL_6_1_COMMIT || "").trim();
  if (kernelBackend === "grapheneos-6.18") return (parsed.GRAPHENEOS_KERNEL_6_18_COMMIT || "").trim();
  return (parsed.DEVICE_KERNEL_COMMIT || parsed.MAINLINE_KERNEL_COMMIT || "").trim();
}

/**
 * Enforce the real-hardware verification gate before allowing `verificationStatus === "verified"`.
 */
export function validateHardwareVerificationRecord(
  record,
  {
    codename,
    kernelBackend,
    expectedKernelCommit: expectedCommit,
    bootHeaderVersion,
    bootctrlBackend,
    allowedBootloaders,
    isAb,
  }
) {
  const errors = [];
  if (!record || typeof record !== "object" || Array.isArray(record)) {
    return [`${codename}: hardware-verification.json must be a JSON object`];
  }

  if (typeof record.schema_version !== "number" || !Number.isInteger(record.schema_version) || record.schema_version !== 1) {
    errors.push(`${codename}: hardware-verification.json schema_version must be integer 1`);
  }
  if (typeof record.device !== "string" || record.device.trim().toLowerCase() !== codename.toLowerCase()) {
    errors.push(`${codename}: hardware-verification.json device must be a string matching '${codename}'`);
  }
  if (record.verified_on_real_hardware !== true) {
    errors.push(`${codename}: hardware-verification.json verified_on_real_hardware must be true`);
  }

  const requireStr = (field) => {
    const val = record[field];
    if (typeof val !== "string" || !val.trim()) {
      errors.push(`${codename}: hardware-verification.json '${field}' must be a non-empty string`);
      return "";
    }
    const cleaned = val.trim();
    if (PLACEHOLDER_RE.test(cleaned)) {
      errors.push(`${codename}: hardware-verification.json '${field}' contains placeholder text (${cleaned})`);
    }
    return cleaned;
  };

  const verifiedDate = requireStr("verified_date");
  if (verifiedDate && !isValidIsoDate(verifiedDate)) {
    errors.push(`${codename}: hardware-verification.json verified_date must be a valid YYYY-MM-DD date`);
  }
  requireStr("verified_by");
  requireStr("hardware_units");
  requireStr("kernel_release");
  requireStr("notes");

  const recBackend = requireStr("kernel_backend");
  if (recBackend && recBackend !== kernelBackend) {
    errors.push(
      `${codename}: hardware-verification.json kernel_backend '${recBackend}' does not match device.env KERNEL_BACKEND='${kernelBackend}'`
    );
  }

  const recCommit = requireStr("kernel_commit");
  if (recCommit && expectedCommit && recCommit.toLowerCase() !== expectedCommit.toLowerCase()) {
    errors.push(
      `${codename}: hardware-verification.json kernel_commit '${recCommit}' does not match pinned commit '${expectedCommit}'`
    );
  }

  if (typeof record.is_ab_device !== "boolean") {
    errors.push(`${codename}: hardware-verification.json is_ab_device must be a boolean`);
  } else if (record.is_ab_device !== isAb) {
    errors.push(
      `${codename}: hardware-verification.json is_ab_device=${record.is_ab_device} does not match device.env A/B layout (isAb=${isAb})`
    );
  }

  if (
    typeof record.boot_header_version !== "number" ||
    !Number.isInteger(record.boot_header_version) ||
    record.boot_header_version !== bootHeaderVersion
  ) {
    errors.push(
      `${codename}: hardware-verification.json boot_header_version must match device.env BOOT_HEADER_VERSION=${bootHeaderVersion}`
    );
  }

  const recBootctrl = requireStr("bootctrl_backend");
  if (recBootctrl && recBootctrl !== bootctrlBackend) {
    errors.push(
      `${codename}: hardware-verification.json bootctrl_backend '${recBootctrl}' does not match device.env BOOTCTRL_BACKEND='${bootctrlBackend}'`
    );
  }

  const fastbootProduct = requireStr("fastboot_product");
  if (fastbootProduct && fastbootProduct.toLowerCase() !== codename.toLowerCase()) {
    errors.push(`${codename}: hardware-verification.json fastboot_product must match '${codename}'`);
  }

  const testedBootloaders = [];
  if (!Array.isArray(record.bootloader_versions)) {
    errors.push(`${codename}: hardware-verification.json bootloader_versions must be an array of tested bootloader version strings`);
  } else {
    record.bootloader_versions.forEach((item, i) => {
      if (typeof item !== "string" || !item.trim()) {
        errors.push(`${codename}: hardware-verification.json bootloader_versions[${i}] must be a non-empty string`);
      } else {
        const cleaned = item.trim();
        if (PLACEHOLDER_RE.test(cleaned)) {
          errors.push(`${codename}: hardware-verification.json bootloader_versions[${i}] contains placeholder text (${cleaned})`);
        }
        testedBootloaders.push(cleaned);
      }
    });
  }

  const checks = record.required_checks;
  if (!checks || typeof checks !== "object" || Array.isArray(checks)) {
    errors.push(`${codename}: hardware-verification.json required_checks must be an object`);
  } else {
    for (const chk of REQUIRED_HARDWARE_CHECKS) {
      if (checks[chk] !== true) {
        errors.push(`${codename}: hardware-verification.json required_checks.${chk} must be true`);
      }
    }
  }

  if (isAb) {
    if (bootctrlBackend === "none") {
      errors.push(
        `${codename}: verified A/B device cannot use BOOTCTRL_BACKEND="none"; verify A/B slot-success on real hardware first`
      );
    }
    if (!allowedBootloaders.length) {
      errors.push(`${codename}: verified A/B device must pin at least one bootloader in BOOTCTRL_ALLOW_BOOTLOADERS`);
    }
    if (!testedBootloaders.length) {
      errors.push(`${codename}: verified A/B device must list at least one tested bootloader in bootloader_versions`);
    }
    if (allowedBootloaders.length && testedBootloaders.length) {
      const allowedSet = new Set(allowedBootloaders.map((b) => b.toLowerCase()));
      const testedSet = new Set(testedBootloaders.map((b) => b.toLowerCase()));
      const untested = [...allowedSet].filter((b) => !testedSet.has(b));
      const missingInEnv = [...testedSet].filter((b) => !allowedSet.has(b));
      if (untested.length || missingInEnv.length) {
        errors.push(
          `${codename}: BOOTCTRL_ALLOW_BOOTLOADERS must exactly match hardware-tested bootloader_versions`
        );
      }
    }
  } else {
    errors.push(
      `${codename}: WebUSB installer requires A/B devices (slot-count=2); non-A/B profiles (IS_AB_DEVICE=0) cannot be marked verified on the website`
    );
  }

  return errors;
}

/**
 * Per-device UI copy & camera presets that aren't encoded in device.env.
 * NOTE: `verificationStatus` MUST NEVER be set here — it comes exclusively from
 * `devices/<codename>/device.env` + `devices/<codename>/hardware-verification.json`.
 */
const DEVICE_METADATA = {
  raven: {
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
  malmo: {
    statusLabel: "Experimental (awaiting hardware)",
    statusSummary:
      "Motorola Moto G85 5G (Qualcomm SM6375 / blair, Header v4 with init_boot + vendor_boot + dtbo); awaiting real-hardware verification. Requires Motorola's Bootloader Unlock Portal and uses BOOTCTRL_BACKEND=none until slot-success is verified on hardware.",
    cameras: [],
  },
};

export function buildDeviceCatalog(repoRoot = REPO_ROOT) {
  const versionsEnvPath = path.join(repoRoot, "kernel", "VERSIONS.env");
  const devicesDir = path.join(repoRoot, "devices");
  const versionsText = fs.readFileSync(versionsEnvPath, "utf8");
  const baseVersions = parseEnvFile(versionsText, {}, versionsEnvPath);

  const entries = fs
    .readdirSync(devicesDir, { withFileTypes: true })
    .filter((d) => d.isDirectory())
    .map((d) => d.name)
    .sort((a, b) => a.localeCompare(b));

  const devices = [];
  for (const dirName of entries) {
    const devDir = path.join(devicesDir, dirName);
    const envPath = path.join(devDir, "device.env");
    if (!fs.existsSync(envPath)) continue;

    const parsed = parseEnvFile(fs.readFileSync(envPath, "utf8"), baseVersions, envPath);
    const codename = parsed.DEVICE_CODENAME ?? "";
    if (codename !== dirName) {
      throw new Error(`Device codename mismatch in ${envPath}: '${codename}' !== '${dirName}'`);
    }

    const kernelBackend = parsed.KERNEL_BACKEND ?? "";
    if (!SUPPORTED_KERNEL_BACKENDS.has(kernelBackend)) {
      throw new Error(`Invalid KERNEL_BACKEND=${JSON.stringify(kernelBackend)} in ${envPath}`);
    }

    const bootctrlBackend = parsed.BOOTCTRL_BACKEND ?? "none";
    if (!SUPPORTED_BOOTCTRL_BACKENDS.has(bootctrlBackend)) {
      throw new Error(`Invalid BOOTCTRL_BACKEND=${JSON.stringify(bootctrlBackend)} in ${envPath}`);
    }

    const isAbRaw = parsed.IS_AB_DEVICE ?? "1";
    if (isAbRaw !== "0" && isAbRaw !== "1") {
      throw new Error(`Invalid IS_AB_DEVICE=${JSON.stringify(isAbRaw)} in ${envPath}`);
    }
    const isAb = isAbRaw !== "0";

    const rawVerStatus = parsed.DEVICE_VERIFICATION_STATUS ?? "experimental";
    if (!SUPPORTED_VERIFICATION_STATUSES.has(rawVerStatus)) {
      throw new Error(
        `Invalid DEVICE_VERIFICATION_STATUS=${JSON.stringify(rawVerStatus)} in ${envPath} (expected "experimental" or "verified")`
      );
    }

    const bootHeaderVersion = parseIntStrict(parsed.BOOT_HEADER_VERSION, `${codename}.BOOT_HEADER_VERSION`, 4);
    if (![2, 3, 4].includes(bootHeaderVersion)) {
      throw new Error(`Invalid BOOT_HEADER_VERSION=${bootHeaderVersion} in ${envPath}`);
    }

    const allowRaw = parsed.BOOTCTRL_ALLOW_BOOTLOADERS || "";
    const allowedBootloaders = allowRaw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);

    const hwVerPath = path.join(devDir, "hardware-verification.json");
    let hardwareVerificationDate = null;
    if (rawVerStatus === "verified") {
      if (!fs.existsSync(hwVerPath)) {
        throw new Error(
          `Hardware-verification gate blocked '${codename}': DEVICE_VERIFICATION_STATUS="verified" requires ${path.relative(repoRoot, hwVerPath)}. Devices cannot leave experimental on the website until tested on real hardware.`
        );
      }
      const rawJsonText = fs.readFileSync(hwVerPath, "utf8");
      if (/"schema_version"\s*:\s*1\./.test(rawJsonText)) {
        throw new Error(`${hwVerPath}: schema_version must be integer 1 (not a float)`);
      }
      let record;
      try {
        record = JSON.parse(rawJsonText);
      } catch (err) {
        throw new Error(`Invalid JSON in ${hwVerPath}: ${err instanceof Error ? err.message : String(err)}`);
      }
      const gateErrors = validateHardwareVerificationRecord(record, {
        codename,
        kernelBackend,
        expectedKernelCommit: expectedKernelCommit(kernelBackend, parsed),
        bootHeaderVersion,
        bootctrlBackend,
        allowedBootloaders,
        isAb,
      });
      if (gateErrors.length > 0) {
        throw new Error(`Hardware-verification gate failed for '${codename}':\n  - ${gateErrors.join("\n  - ")}`);
      }
      hardwareVerificationDate = record.verified_date.trim();
    } else if (fs.existsSync(hwVerPath)) {
      let record;
      try {
        record = JSON.parse(fs.readFileSync(hwVerPath, "utf8"));
      } catch (err) {
        throw new Error(`Invalid JSON in ${hwVerPath}: ${err instanceof Error ? err.message : String(err)}`);
      }
      if (record && typeof record === "object" && record.verified_on_real_hardware === true) {
        throw new Error(
          `${hwVerPath} declares verified_on_real_hardware=true while ${envPath} still sets DEVICE_VERIFICATION_STATUS=${JSON.stringify(rawVerStatus)}`
        );
      }
    }

    const usbVendorId = parsed.USB_VENDOR_ID ?? "18d1";
    if (!HEX4_RE.test(usbVendorId)) {
      throw new Error(`Invalid USB_VENDOR_ID=${JSON.stringify(usbVendorId)} in ${envPath}`);
    }
    const unlockMethod = parsed.DEVICE_UNLOCK_METHOD ?? "standard-fastboot";
    if (!SUPPORTED_UNLOCK_METHODS.has(unlockMethod)) {
      throw new Error(`Invalid DEVICE_UNLOCK_METHOD=${JSON.stringify(unlockMethod)} in ${envPath}`);
    }

    const extraMeta = DEVICE_METADATA[codename];
    if (extraMeta && "verificationStatus" in extraMeta) {
      throw new Error(`DEVICE_METADATA.${codename} must not hardcode verificationStatus; use device.env + hardware-verification.json`);
    }

    const extra = extraMeta ?? {
      statusLabel: rawVerStatus === "verified" ? "Verified live" : "Experimental",
      statusSummary:
        rawVerStatus === "verified"
          ? "Hardware-verified device profile."
          : "Experimental device profile awaiting live hardware verification.",
      cameras: [],
    };

    const hasVendorBoot = parsed.HAS_VENDOR_BOOT !== undefined ? parsed.HAS_VENDOR_BOOT === "1" : bootHeaderVersion >= 3;
    const hasDtbo = parsed.HAS_DTBO !== undefined ? parsed.HAS_DTBO === "1" : true;

    devices.push({
      codename,
      name: parsed.DEVICE_NAME || codename,
      arch: parsed.DEVICE_ARCH || "arm64",
      soc: parsed.DEVICE_SOC || "unknown",
      usbVendorId: usbVendorId.toLowerCase(),
      unlockMethod,
      kernelBackend,
      kleafTarget: parsed.KLEAF_TARGET || "",
      bootHeaderVersion,
      hasInitBoot: parsed.HAS_INIT_BOOT === "1",
      hasVendorBoot,
      hasDtbo,
      rootfsPartition: parsed.ROOTFS_PARTITION || "userdata",
      rootfsLabel: parsed.ROOTFS_LABEL || "headless-root",
      partitionLimits: {
        boot: parseIntStrict(parsed.BOOT_PARTITION_SIZE, `${codename}.BOOT_PARTITION_SIZE`, 67108864),
        vendor_boot: parseIntStrict(parsed.VENDOR_BOOT_PARTITION_SIZE, `${codename}.VENDOR_BOOT_PARTITION_SIZE`, 67108864),
        dtbo: parseIntStrict(parsed.DTBO_PARTITION_SIZE, `${codename}.DTBO_PARTITION_SIZE`, 16777216),
        init_boot: parseIntStrict(parsed.INIT_BOOT_PARTITION_SIZE, `${codename}.INIT_BOOT_PARTITION_SIZE`, 8388608),
      },
      bootctrlBackend,
      allowedBootloaders,
      verificationStatus: rawVerStatus,
      hardwareVerified: rawVerStatus === "verified",
      hardwareVerificationDate,
      statusLabel: extra.statusLabel,
      statusSummary: extra.statusSummary,
      cameras: extra.cameras,
    });
  }

  // Sort verified devices first, then alphabetically by codename
  devices.sort((a, b) => {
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
  const catalog = buildDeviceCatalog(REPO_ROOT);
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

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  main();
}
