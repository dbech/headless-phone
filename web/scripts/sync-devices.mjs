/**
 * Synchronize device profiles from ../kernel/VERSIONS.env and ../devices/<codename>/device.env
 * into web/src/generated/devices.json so the web installer never drifts from the OS profiles.
 *
 * Enforces the same strict declarative env grammar and fail-closed real-hardware verification gate
 * as tools/verify_device_profiles.py:
 *   - Rejects `export`, duplicate keys, command substitutions, and non-assignment shell lines on
 *     real repository profiles.
 *   - Derives `verificationStatus` exclusively from `DEVICE_VERIFICATION_STATUS` in `device.env`
 *     (never hardcoded in `DEVICE_METADATA`), defaulting to `"experimental"`.
 *   - Refuses `verificationStatus: "verified"` unless `devices/<codename>/hardware-verification.json`
 *     exists, is valid, and binds kernel_backend, kernel_commit, is_ab_device, boot_header_version,
 *     partition layout flags, bootctrl_backend, fastboot_product, tested bootloader_versions, and
 *     required hardware checks.
 *   - Refuses `verificationStatus: "verified"` for non-A/B (`IS_AB_DEVICE="0"`) profiles because
 *     the WebUSB preflight enforces A/B `slot-count === 2`.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const WEB_ROOT = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(WEB_ROOT, "..");

const OUTPUT_PATH = path.join(WEB_ROOT, "src", "generated", "devices.json");
const FUNCTIONS_DISTROS_OUTPUT_PATH = path.join(WEB_ROOT, "functions", "api", "releases", "_distros.generated.ts");

const SUPPORTED_KERNEL_BACKENDS = new Set(["grapheneos-6.1", "grapheneos-6.18", "mainline"]);
const SUPPORTED_VERIFICATION_STATUSES = new Set(["experimental", "verified"]);
const SUPPORTED_BOOTCTRL_BACKENDS = new Set(["none", "devinfo", "gpt-ab", "bcb"]);
const DISTRO_ID_RE = /^[a-z][a-z0-9-]{0,23}$/;
const RESERVED_DISTRO_IDS = new Set(["auto", "all"]);
const GROUP_NAME_RE = /^[a-z_][a-z0-9_-]{0,31}$/;
const SSH_SERVICE_RE = /^[A-Za-z0-9@_.-]{1,64}$/;
const PKG_MANAGER_RE = /^[a-z0-9][a-z0-9_-]{0,31}$/;
const ENV_VAR_RE = /^[A-Z][A-Z0-9_]*$/;
const REL_PATH_RE = /^[A-Za-z0-9._/-]+$/;
const SUPPORTED_NETWORK_BACKENDS = new Set(["netplan", "networkmanager"]);
const SUPPORTED_WORKLOADS = new Set(["frigate", "kismet", "kde-desktop"]);
const SUPPORTED_SERIAL_WIFI_HINT_KINDS = new Set(["netplan", "nmcli"]);

export function loadDistroRegistry(repoRoot = REPO_ROOT) {
  const manifestPath = path.join(repoRoot, "rootfs", "distros.json");
  let raw;
  try {
    raw = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  } catch (err) {
    throw new Error(`Failed to read ${manifestPath}: ${err instanceof Error ? err.message : String(err)}`);
  }
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new Error(`${manifestPath}: root value must be a JSON object`);
  }
  if (raw.schema_version !== 1 || !Number.isInteger(raw.schema_version)) {
    throw new Error(`${manifestPath}: schema_version must be integer 1`);
  }
  const defaultDistro = raw.default_distro;
  if (typeof defaultDistro !== "string" || !DISTRO_ID_RE.test(defaultDistro) || RESERVED_DISTRO_IDS.has(defaultDistro)) {
    throw new Error(`${manifestPath}: invalid default_distro ${JSON.stringify(defaultDistro)}`);
  }
  const rawDistros = raw.distros;
  if (!rawDistros || typeof rawDistros !== "object" || Array.isArray(rawDistros)) {
    throw new Error(`${manifestPath}: distros must be a non-empty JSON object`);
  }
  const order = Object.keys(rawDistros);
  if (order.length === 0 || order[0] !== defaultDistro) {
    throw new Error(`${manifestPath}: default_distro '${defaultDistro}' must be listed first in distros`);
  }
  const distros = {};
  const seenMatrixVars = new Set();
  for (const key of order) {
    const entry = rawDistros[key];
    if (!DISTRO_ID_RE.test(key) || RESERVED_DISTRO_IDS.has(key) || !entry || typeof entry !== "object" || Array.isArray(entry)) {
      throw new Error(`${manifestPath}: invalid or reserved distro entry '${key}'`);
    }
    if (entry.id !== key) {
      throw new Error(`${manifestPath}: distros.${key}.id must match key '${key}'`);
    }
    const isDefault = key === defaultDistro;
    const expectedSuffix = isDefault ? "" : `-${key}`;
    if (entry.image_suffix !== expectedSuffix) {
      throw new Error(`${manifestPath}: distros.${key}.image_suffix must be ${JSON.stringify(expectedSuffix)}`);
    }
    const expectedSubdir = isDefault ? "rootfs" : `rootfs-${key}`;
    if (entry.rootfs_subdir !== expectedSubdir) {
      throw new Error(`${manifestPath}: distros.${key}.rootfs_subdir must be ${JSON.stringify(expectedSubdir)}`);
    }
    const expectedAttest = isDefault ? "top_level" : "distros";
    if (entry.attestation_location !== expectedAttest) {
      throw new Error(
        `${manifestPath}: distros.${key}.attestation_location must be ${JSON.stringify(expectedAttest)}`
      );
    }
    const expectedVerVar = isDefault
      ? "DEVICE_VERIFICATION_STATUS"
      : `${key.toUpperCase().replace(/-/g, "_")}_VERIFICATION_STATUS`;
    if (entry.verification_env_var !== expectedVerVar) {
      throw new Error(
        `${manifestPath}: distros.${key}.verification_env_var must be canonical ${JSON.stringify(expectedVerVar)}`
      );
    }
    if (typeof entry.ci_matrix_var !== "string" || !ENV_VAR_RE.test(entry.ci_matrix_var)) {
      throw new Error(`${manifestPath}: distros.${key}.ci_matrix_var is invalid (${JSON.stringify(entry.ci_matrix_var)})`);
    }
    if (seenMatrixVars.has(entry.ci_matrix_var)) {
      throw new Error(`${manifestPath}: duplicate ci_matrix_var ${JSON.stringify(entry.ci_matrix_var)}`);
    }
    seenMatrixVars.add(entry.ci_matrix_var);
    for (const pathField of ["builder", "ci_action"]) {
      const p = entry[pathField];
      if (typeof p !== "string" || !p || p.startsWith("/") || p.split("/").includes("..") || !REL_PATH_RE.test(p)) {
        throw new Error(`${manifestPath}: distros.${key}.${pathField} is invalid (${JSON.stringify(p)})`);
      }
    }
    if (typeof entry.label !== "string" || !entry.label.trim() || typeof entry.short_label !== "string" || !entry.short_label.trim()) {
      throw new Error(`${manifestPath}: distros.${key} must provide non-empty label and short_label`);
    }
    if (typeof entry.docs_table_label !== "string" || !entry.docs_table_label.trim()) {
      throw new Error(`${manifestPath}: distros.${key}.docs_table_label must be a non-empty string`);
    }
    if (!SUPPORTED_NETWORK_BACKENDS.has(entry.network_backend)) {
      throw new Error(`${manifestPath}: distros.${key}.network_backend is unsupported (${entry.network_backend})`);
    }
    if (typeof entry.ssh_service !== "string" || !SSH_SERVICE_RE.test(entry.ssh_service)) {
      throw new Error(`${manifestPath}: distros.${key}.ssh_service is invalid (${JSON.stringify(entry.ssh_service)})`);
    }
    if (typeof entry.package_manager !== "string" || !PKG_MANAGER_RE.test(entry.package_manager)) {
      throw new Error(`${manifestPath}: distros.${key}.package_manager is invalid (${JSON.stringify(entry.package_manager)})`);
    }
    if (!SUPPORTED_SERIAL_WIFI_HINT_KINDS.has(entry.serial_wifi_hint_kind)) {
      throw new Error(`${manifestPath}: distros.${key}.serial_wifi_hint_kind is unsupported`);
    }
    if (!Array.isArray(entry.supported_workloads) || entry.supported_workloads.some((w) => !SUPPORTED_WORKLOADS.has(w))) {
      throw new Error(`${manifestPath}: distros.${key}.supported_workloads contains unsupported workload`);
    }
    if (
      !Array.isArray(entry.user_groups) ||
      entry.user_groups.length === 0 ||
      entry.user_groups.some((g) => typeof g !== "string" || !GROUP_NAME_RE.test(g))
    ) {
      throw new Error(`${manifestPath}: distros.${key}.user_groups must contain valid Linux group names`);
    }
    if (
      !Array.isArray(entry.optional_groups) ||
      entry.optional_groups.some((g) => typeof g !== "string" || !GROUP_NAME_RE.test(g))
    ) {
      throw new Error(`${manifestPath}: distros.${key}.optional_groups must contain valid Linux group names`);
    }
    if (typeof entry.has_legacy_factory_user !== "boolean" || typeof entry.ap_band_shows_channel !== "boolean") {
      throw new Error(`${manifestPath}: distros.${key} boolean flags must be JSON booleans`);
    }
    distros[key] = {
      id: entry.id,
      label: entry.label,
      shortLabel: entry.short_label,
      rootfsSubdir: entry.rootfs_subdir,
      imageSuffix: entry.image_suffix,
      verificationEnvVar: entry.verification_env_var,
      networkBackend: entry.network_backend,
      sshService: entry.ssh_service,
      userGroups: [...entry.user_groups],
      optionalGroups: [...entry.optional_groups],
      packageManager: entry.package_manager,
      supportedWorkloads: [...entry.supported_workloads],
      hasLegacyFactoryUser: entry.has_legacy_factory_user,
      apBandShowsChannel: entry.ap_band_shows_channel,
      serialWifiHintKind: entry.serial_wifi_hint_kind,
    };
  }
  const nonDefaultDistros = order.filter((d) => d !== defaultDistro);
  return { defaultDistro, order, nonDefaultDistros, knownDistros: new Set(order), distros };
}

const DEFAULT_DISTRO_REGISTRY = loadDistroRegistry(REPO_ROOT);

const CORE_HARDWARE_CHECKS = [
  "bootloader_unlocked",
  "stage1_initramfs_boot",
  "debian_cold_boot_ssh",
  "networking_verified",
  "usb_recovery_console",
  "docker_verified",
];

// Pre-gate shipped profiles promoted before Stage 7 attestation fields were added.
// Only these specific unrecorded historical checks may remain `false` until confirmed live;
// never add new devices here (all newly promoted devices must pass every applicable Stage 7 check).
const PRE_GATE_GRANDFATHERED_CHECKS = {
  rango: new Set(["same_slot_ota_verified", "webusb_install_verified"]),
};

const PLACEHOLDER_RE = /\b(todo|tbd|placeholder|untested|changeme|fixme)\b/i;
const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const KEY_RE = /^[A-Z][A-Z0-9_]*$/;
const DISALLOWED_SHELL_EXPR_RE = /\$(?!\{[A-Z][A-Z0-9_]*(?::-[^}$]*)?\})|`/;
const DISALLOWED_DQUOTE_ESCAPE_RE = /\\[\\"$`\n]|\\$/;
const UNQUOTED_VALUE_RE = /^(?:[A-Za-z0-9_./:+,-]|\$\{[A-Z][A-Z0-9_]*(?::-[A-Za-z0-9_./:+,-]*)?\})*$/;
// Fields read literally (without shell variable expansion) by tools/flash.py, tools/update-firmware.py, or gate policy.
const LITERAL_FLAG_KEYS = new Set([
  "DEVICE_CODENAME",
  "DEVICE_ARCH",
  "DEVICE_SOC",
  "KERNEL_BACKEND",
  "BOOTCTRL_BACKEND",
  "AVB_HASH_FOOTER",
  "BOOT_HEADER_VERSION",
  "HAS_INIT_BOOT",
  "HAS_VENDOR_BOOT",
  "HAS_VENDOR_KERNEL_BOOT",
  "HAS_DTBO",
  "IS_AB_DEVICE",
  "BOOTCTRL_ALLOW_SLOT_SWITCH",
  "DEVICE_VERIFICATION_STATUS",
  "SUPPORTED_DISTROS",
  ...DEFAULT_DISTRO_REGISTRY.nonDefaultDistros.map((d) => DEFAULT_DISTRO_REGISTRY.distros[d].verificationEnvVar),
  "PANEL_DTBS",
  "EXTRA_DTB_FILES",
  "FASTBOOT_PRODUCTS",
  "REQUIRED_DTB_SYMBOLS",
]);
const FASTBOOT_PRODUCT_TOKEN_RE = /^[A-Za-z0-9._+-]{1,64}$/;
const DTB_SYMBOL_TOKEN_RE = /^[A-Za-z_][A-Za-z0-9_.-]{0,63}$/;
const ABL_SHA256_RE = /^[0-9a-f]{64}$/;

function literalFlagKeysForRegistry(registry = DEFAULT_DISTRO_REGISTRY) {
  const keys = new Set(LITERAL_FLAG_KEYS);
  for (const d of registry.nonDefaultDistros) {
    keys.add(registry.distros[d].verificationEnvVar);
  }
  return keys;
}

/**
 * Parse a shell KEY="VALUE" env file, supporting multi-line double-quoted strings
 * and ${VAR:-default} / ${VAR} substitutions against a provided scope.
 * When `strict` is true (used for all real repo profiles), rejects `export`,
 * duplicate keys, command substitution, unclosed quotes, and arbitrary shell code.
 */
export function parseEnvFile(text, baseScope = {}, options = {}) {
  const { strict = false, sourceLabel = "<env>", distroRegistry = DEFAULT_DISTRO_REGISTRY } =
    typeof options === "string" ? { strict: true, sourceLabel: options } : options || {};
  const literalFlagKeys = literalFlagKeysForRegistry(distroRegistry);
  const vars = { ...baseScope };
  const seenKeys = new Set();
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  let i = 0;

  while (i < lines.length) {
    const lineNo = i + 1;
    const raw = lines[i];
    i += 1;
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;

    if (strict && raw !== raw.trimStart()) {
      throw new Error(`${sourceLabel}:${lineNo}: unexpected indented statement outside quotes: ${JSON.stringify(trimmed)}`);
    }

    const eqIdx = raw.indexOf("=");
    if (eqIdx <= 0) {
      if (strict) {
        throw new Error(`${sourceLabel}:${lineNo}: unsupported non-assignment statement: ${JSON.stringify(trimmed)}`);
      }
      continue;
    }

    const key = strict ? raw.slice(0, eqIdx) : raw.slice(0, eqIdx).trim();
    if (!KEY_RE.test(key)) {
      if (strict) {
        throw new Error(
          `${sourceLabel}:${lineNo}: invalid variable name ${JSON.stringify(key)} (only bare UPPER_SNAKE_CASE assignments are permitted)`
        );
      }
      continue;
    }

    if (strict) {
      if (seenKeys.has(key)) {
        throw new Error(`${sourceLabel}:${lineNo}: duplicate assignment to ${JSON.stringify(key)}`);
      }
      seenKeys.add(key);
    }

    let rest = strict ? raw.slice(eqIdx + 1) : raw.slice(eqIdx + 1).trim();

    if (rest.startsWith('"')) {
      let val = rest.slice(1);
      let closed = false;
      let trailing = "";
      while (true) {
        const closeIdx = val.indexOf('"');
        if (closeIdx >= 0) {
          trailing = val.slice(closeIdx + 1);
          val = val.slice(0, closeIdx);
          closed = true;
          break;
        }
        if (i >= lines.length) break;
        val += "\n" + lines[i];
        i += 1;
      }
      if (strict && !closed) {
        throw new Error(`${sourceLabel}:${lineNo}: unterminated double-quoted string for ${JSON.stringify(key)}`);
      }
      const trailingTrimmed = trailing.replace(/^[ \t]+|[ \t]+$/g, "");
      if (strict && trailingTrimmed && !(/^[ \t]/.test(trailing) && trailingTrimmed.startsWith("#"))) {
        throw new Error(`${sourceLabel}:${lineNo}: unexpected trailing text after quoted value for ${JSON.stringify(key)}`);
      }
      if (strict && (DISALLOWED_SHELL_EXPR_RE.test(val) || DISALLOWED_DQUOTE_ESCAPE_RE.test(val))) {
        throw new Error(`${sourceLabel}:${lineNo}: disallowed shell expansion/escape in ${JSON.stringify(key)}`);
      }
      if (strict && literalFlagKeys.has(key) && val.includes("${")) {
        throw new Error(
          `${sourceLabel}:${lineNo}: ${key} must be a literal value (no \${VAR} expansion; tools/flash.py reads it literally)`
        );
      }
      vars[key] = expandVars(val, vars);
    } else if (rest.startsWith("'")) {
      let val = rest.slice(1);
      let closed = false;
      let trailing = "";
      while (true) {
        const closeIdx = val.indexOf("'");
        if (closeIdx >= 0) {
          trailing = val.slice(closeIdx + 1);
          val = val.slice(0, closeIdx);
          closed = true;
          break;
        }
        if (i >= lines.length) break;
        val += "\n" + lines[i];
        i += 1;
      }
      if (strict && !closed) {
        throw new Error(`${sourceLabel}:${lineNo}: unterminated single-quoted string for ${JSON.stringify(key)}`);
      }
      const trailingTrimmed = trailing.replace(/^[ \t]+|[ \t]+$/g, "");
      if (strict && trailingTrimmed && !(/^[ \t]/.test(trailing) && trailingTrimmed.startsWith("#"))) {
        throw new Error(`${sourceLabel}:${lineNo}: unexpected trailing text after quoted value for ${JSON.stringify(key)}`);
      }
      vars[key] = val;
    } else {
      let valRaw;
      if (strict) {
        // Use ASCII space/tab matching Bash blank tokenization so Unicode whitespace
        // (e.g. trailing NBSP U+00A0) is never silently stripped before validation.
        if (/^[ \t]/.test(rest)) {
          const restTrimStart = rest.replace(/^[ \t]+/, "");
          if (restTrimStart && !restTrimStart.startsWith("#")) {
            throw new Error(
              `${sourceLabel}:${lineNo}: disallowed whitespace after '=' in ${JSON.stringify(key)}: ${JSON.stringify(rest)}`
            );
          }
          valRaw = "";
        } else {
          valRaw = rest.split(/[ \t]+#/)[0].replace(/[ \t]+$/, "");
        }
        if (!UNQUOTED_VALUE_RE.test(valRaw)) {
          throw new Error(
            `${sourceLabel}:${lineNo}: disallowed unquoted syntax in ${JSON.stringify(key)}: ${JSON.stringify(valRaw)}`
          );
        }
        if (literalFlagKeys.has(key) && valRaw.includes("${")) {
          throw new Error(
            `${sourceLabel}:${lineNo}: ${key} must be a literal value (no \${VAR} expansion; tools/flash.py reads it literally)`
          );
        }
      } else {
        const hashIdx = rest.indexOf("#");
        if (hashIdx >= 0) rest = rest.slice(0, hashIdx);
        valRaw = rest.trim();
      }
      vars[key] = expandVars(valRaw, vars);
    }
  }

  return vars;
}

function expandVars(input, scope) {
  return input.replace(/\$\{([A-Z][A-Z0-9_]*)(?::-([^}]*))?\}/g, (_match, name, fallback) => {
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

function validateHardwareBindings(
  record,
  {
    codename,
    fastbootProducts,
    kernelBackend,
    expectedKernelCommit: expectedCommit,
    bootHeaderVersion,
    hasInitBoot,
    hasVendorBoot,
    hasVendorKernelBoot,
    hasDtbo,
    avbHashFooter,
    bootctrlBackend,
    bootctrlAllowSlotSwitch,
    allowedBootloaders,
    isAb,
  }
) {
  const errors = [];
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

  const requireBoolMatch = (field, expected) => {
    if (typeof record[field] !== "boolean") {
      errors.push(`${codename}: hardware-verification.json '${field}' must be a boolean`);
    } else if (record[field] !== expected) {
      errors.push(`${codename}: hardware-verification.json ${field}=${record[field]} does not match device.env (${expected})`);
    }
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
  if (!expectedCommit) {
    errors.push(
      `${codename}: pinned kernel commit missing in kernel/VERSIONS.env or device.env for KERNEL_BACKEND='${kernelBackend}'`
    );
  } else if (recCommit && recCommit.toLowerCase() !== expectedCommit.toLowerCase()) {
    errors.push(
      `${codename}: hardware-verification.json kernel_commit '${recCommit}' does not match pinned commit '${expectedCommit}'`
    );
  }

  requireBoolMatch("is_ab_device", isAb);

  if (
    typeof record.boot_header_version !== "number" ||
    !Number.isInteger(record.boot_header_version) ||
    record.boot_header_version !== bootHeaderVersion
  ) {
    errors.push(
      `${codename}: hardware-verification.json boot_header_version must match device.env BOOT_HEADER_VERSION=${bootHeaderVersion}`
    );
  }

  requireBoolMatch("has_init_boot", hasInitBoot);
  requireBoolMatch("has_vendor_boot", hasVendorBoot);
  requireBoolMatch("has_vendor_kernel_boot", hasVendorKernelBoot);
  requireBoolMatch("has_dtbo", hasDtbo);
  requireBoolMatch("avb_hash_footer", avbHashFooter);

  const recBootctrl = requireStr("bootctrl_backend");
  if (recBootctrl && recBootctrl !== bootctrlBackend) {
    errors.push(
      `${codename}: hardware-verification.json bootctrl_backend '${recBootctrl}' does not match device.env BOOTCTRL_BACKEND='${bootctrlBackend}'`
    );
  }
  requireBoolMatch("bootctrl_allow_slot_switch", bootctrlAllowSlotSwitch);

  const fastbootProduct = requireStr("fastboot_product");
  if (fastbootProduct && !fastbootProducts.includes(fastbootProduct)) {
    errors.push(
      `${codename}: hardware-verification.json fastboot_product '${fastbootProduct}' must be in FASTBOOT_PRODUCTS allowlist (${fastbootProducts.join(", ")})`
    );
  }

  const testedBootloaders = [];
  if (!Array.isArray(record.bootloader_versions) || record.bootloader_versions.length === 0) {
    errors.push(`${codename}: hardware-verification.json bootloader_versions must be a non-empty array of tested bootloader version strings`);
  } else {
    record.bootloader_versions.forEach((item, idx) => {
      if (typeof item !== "string" || !item.trim()) {
        errors.push(`${codename}: hardware-verification.json bootloader_versions[${idx}] must be a non-empty string`);
      } else {
        const cleaned = item.trim();
        if (PLACEHOLDER_RE.test(cleaned)) {
          errors.push(`${codename}: hardware-verification.json bootloader_versions[${idx}] contains placeholder text (${cleaned})`);
        }
        testedBootloaders.push(cleaned);
      }
    });
  }

  if (isAb && bootctrlBackend !== "none") {
    if (!allowedBootloaders.length) {
      errors.push(`${codename}: verified device with BOOTCTRL_BACKEND="${bootctrlBackend}" must pin at least one bootloader in BOOTCTRL_ALLOW_BOOTLOADERS`);
    }
    if (allowedBootloaders.length && testedBootloaders.length) {
      const allowedSet = new Set(allowedBootloaders);
      const testedSet = new Set(testedBootloaders);
      const untested = [...allowedSet].filter((b) => !testedSet.has(b));
      const missingInEnv = [...testedSet].filter((b) => !allowedSet.has(b));
      if (untested.length || missingInEnv.length) {
        errors.push(
          `${codename}: BOOTCTRL_ALLOW_BOOTLOADERS must exactly match hardware-tested bootloader_versions`
        );
      }
    }
  } else if (bootctrlBackend === "none" && allowedBootloaders.length > 0) {
    errors.push(`${codename}: device with BOOTCTRL_BACKEND="none" must keep BOOTCTRL_ALLOW_BOOTLOADERS empty`);
  }

  return errors;
}

function validateBootChainHashes(record, profile) {
  const { codename, isAb, bootctrlBackend, allowedAblSha256, allowedXblSha256 } = profile;
  const errors = [];
  const ablHashesEnv = Array.isArray(allowedAblSha256) ? allowedAblSha256 : [];
  ablHashesEnv.forEach((h, idx) => {
    if (typeof h !== "string" || !ABL_SHA256_RE.test(h)) {
      errors.push(`${codename}: BOOTCTRL_ALLOW_ABL_SHA256[${idx}] must be a 64-char lowercase hex SHA-256`);
    }
  });

  const xblHashesEnv = Array.isArray(allowedXblSha256) ? allowedXblSha256 : [];
  xblHashesEnv.forEach((h, idx) => {
    if (typeof h !== "string" || !ABL_SHA256_RE.test(h)) {
      errors.push(`${codename}: BOOTCTRL_ALLOW_XBL_SHA256[${idx}] must be a 64-char lowercase hex SHA-256`);
    }
  });

  const testedAblHashes = [];
  if (record.abl_sha256 !== undefined) {
    if (!Array.isArray(record.abl_sha256)) {
      errors.push(`${codename}: hardware-verification.json abl_sha256 must be an array of 64-char lowercase hex SHA-256 strings`);
    } else {
      record.abl_sha256.forEach((item, idx) => {
        if (typeof item !== "string" || !ABL_SHA256_RE.test(item.trim())) {
          errors.push(`${codename}: hardware-verification.json abl_sha256[${idx}] must be a 64-char lowercase hex SHA-256`);
        } else {
          testedAblHashes.push(item.trim());
        }
      });
    }
  }

  const testedXblHashes = [];
  if (record.xbl_sha256 !== undefined) {
    if (!Array.isArray(record.xbl_sha256)) {
      errors.push(`${codename}: hardware-verification.json xbl_sha256 must be an array of 64-char lowercase hex SHA-256 strings`);
    } else {
      record.xbl_sha256.forEach((item, idx) => {
        if (typeof item !== "string" || !ABL_SHA256_RE.test(item.trim())) {
          errors.push(`${codename}: hardware-verification.json xbl_sha256[${idx}] must be a 64-char lowercase hex SHA-256`);
        } else {
          testedXblHashes.push(item.trim());
        }
      });
    }
  }

  const arraysEqual = (a, b) => a.length === b.length && a.every((v, i) => v === b[i]);

  if (!isAb) {
    if (ablHashesEnv.length > 0 || testedAblHashes.length > 0 || xblHashesEnv.length > 0 || testedXblHashes.length > 0) {
      errors.push(`${codename}: non-A/B device must keep BOOTCTRL_ALLOW_ABL_SHA256, BOOTCTRL_ALLOW_XBL_SHA256, abl_sha256, and xbl_sha256 empty`);
    }
  } else if (bootctrlBackend !== "none") {
    if (ablHashesEnv.length || testedAblHashes.length || xblHashesEnv.length || testedXblHashes.length) {
      if (!arraysEqual(ablHashesEnv, testedAblHashes)) {
        errors.push(
          `${codename}: BOOTCTRL_ALLOW_ABL_SHA256 must exactly match hardware-tested abl_sha256 in order`
        );
      }
      if (!arraysEqual(xblHashesEnv, testedXblHashes)) {
        errors.push(
          `${codename}: BOOTCTRL_ALLOW_XBL_SHA256 must exactly match hardware-tested xbl_sha256 in order`
        );
      }
      if (ablHashesEnv.length !== xblHashesEnv.length) {
        errors.push(
          `${codename}: BOOTCTRL_ALLOW_ABL_SHA256 and BOOTCTRL_ALLOW_XBL_SHA256 must have the same number of paired entries`
        );
      }
      if (testedAblHashes.length !== testedXblHashes.length) {
        errors.push(
          `${codename}: hardware-verification.json abl_sha256 and xbl_sha256 must have the same number of paired entries`
        );
      }
    }
  } else if (ablHashesEnv.length > 0 || testedAblHashes.length > 0 || xblHashesEnv.length > 0 || testedXblHashes.length > 0) {
    errors.push(`${codename}: device with BOOTCTRL_BACKEND="none" must keep BOOTCTRL_ALLOW_ABL_SHA256, BOOTCTRL_ALLOW_XBL_SHA256, abl_sha256, and xbl_sha256 empty`);
  }

  return errors;
}

/**
 * Enforce the real-hardware verification gate before allowing `verificationStatus === "verified"`.
 * Mirrors `tools/verify_device_profiles.py` and additionally requires A/B (`isAb === true`) for
 * website promotion since `web/src/fastboot/preflight.ts` requires `slot-count === 2`.
 */
export function validateHardwareVerificationRecord(record, profile) {
  const { codename, isAb, bootctrlBackend, bootctrlAllowSlotSwitch } = profile;
  const errors = [];
  if (!record || typeof record !== "object" || Array.isArray(record)) {
    return [`${codename}: hardware-verification.json must be a JSON object`];
  }

  if (typeof record.schema_version !== "number" || !Number.isInteger(record.schema_version) || record.schema_version !== 1) {
    errors.push(`${codename}: hardware-verification.json schema_version must be integer 1`);
  }
  if (typeof record.device !== "string" || record.device.trim() !== codename) {
    errors.push(`${codename}: hardware-verification.json device must be a string matching '${codename}'`);
  }
  errors.push(...validateHardwareBindings(record, profile));

  const checks = record.required_checks;
  if (!checks || typeof checks !== "object" || Array.isArray(checks)) {
    errors.push(`${codename}: hardware-verification.json required_checks must be an object`);
  } else {
    for (const chk of CORE_HARDWARE_CHECKS) {
      if (checks[chk] !== true) {
        errors.push(`${codename}: hardware-verification.json required_checks.${chk} must be true`);
      }
    }
    if (bootctrlBackend !== "none") {
      if (checks.ab_bootctrl_verified !== true) {
        errors.push(
          `${codename}: hardware-verification.json required_checks.ab_bootctrl_verified must be true when BOOTCTRL_BACKEND="${bootctrlBackend}"`
        );
      }
    } else if (checks.ab_bootctrl_verified !== false) {
      errors.push(
        `${codename}: hardware-verification.json required_checks.ab_bootctrl_verified must be false when BOOTCTRL_BACKEND="none"`
      );
    }

    const grandfathered = PRE_GATE_GRANDFATHERED_CHECKS[codename] || new Set();
    const checkStage7Bool = (chkName, requiredActive, contextDesc) => {
      const val = checks[chkName];
      if (typeof val !== "boolean") {
        errors.push(`${codename}: hardware-verification.json required_checks.${chkName} must be a boolean`);
        return;
      }
      if (requiredActive) {
        if (val !== true && !grandfathered.has(chkName)) {
          errors.push(
            `${codename}: hardware-verification.json required_checks.${chkName} must be true ${contextDesc}`
          );
        }
      } else if (val !== false) {
        errors.push(
          `${codename}: hardware-verification.json required_checks.${chkName} must be false ${contextDesc}`
        );
      }
    };

    checkStage7Bool("same_slot_ota_verified", true, "for all verified devices");
    checkStage7Bool(
      "webusb_install_verified",
      isAb,
      isAb ? "for A/B devices (WebUSB)" : "for CLI-only non-A/B devices"
    );
    checkStage7Bool(
      "cross_slot_ota_verified",
      bootctrlAllowSlotSwitch,
      bootctrlAllowSlotSwitch
        ? "when BOOTCTRL_ALLOW_SLOT_SWITCH is enabled (including by default)"
        : "when cross-slot OTA switching is disabled"
    );
  }

  if (!isAb) {
    errors.push(
      `${codename}: WebUSB installer requires A/B devices (slot-count=2); non-A/B profiles (IS_AB_DEVICE=0) cannot be marked verified on the website`
    );
  }
  errors.push(...validateBootChainHashes(record, profile));

  return errors;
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
 * NOTE: `verificationStatus` MUST NEVER be hardcoded here — it comes exclusively from
 * `devices/<codename>/device.env` (`DEVICE_VERIFICATION_STATUS`) gated by
 * `devices/<codename>/hardware-verification.json`.
 */
export const DEVICE_METADATA = {
  raven: {
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified (Debian 13 & Arch Linux ARM): wired GigE, Wi-Fi 6, Docker, OLED KMS off (0.22 W idle), devinfo A/B slot-success + cross-slot OTA, Tensor Edge TPU, MFC 4K encode, and 4-lens ISP.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate: true,
    supportsKdeDesktop: false,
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
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified on mainline Linux v7.3.8 (Snapdragon 8 Gen 1 / sm8450, Header v4 boot + vendor_boot + dtbo with AVB footers): UFS 3.1, OLED off, gpt-ab active-slot mark-boot-ok (same-slot OTA), Wi-Fi 6E, Bluetooth 5.2, NFC, QMI LOC GNSS, AudioReach stereo audio, Adreno 730 headless GPU, Docker CE, Kismet, and USB-C dual-role.",
    defaultSlot: "a",
    preferDefaultSlot: true,
    supportsFrigate: false,
    supportsKdeDesktop: false,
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
  flame: {
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified on mainline Linux v7.3.8 (Snapdragon 855 / sm8150, Header v2 boot + dtbo with AVB footers): Debian 13 & Arch Linux ARM, UFS 2.1, early OLED shutoff, gpt-ab active-slot mark-boot-ok (same-slot OTA), Wi-Fi 5 (ath10k_snoc), Bluetooth 5.0/BLE, Adreno 640 headless DRM GPU, Qualcomm Venus 5.4 VPU (H.264/HEVC/VP8/VP9 decode, VP8 encode, Frigate h264_v4l2m2m), dual CS35L36 stereo speakers, QMI LOC GNSS, ST54J NFC, rear dual flash/torch, max1720x fuel gauge, Docker, and Kismet.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate: true,
    supportsKdeDesktop: false,
    supportsKismet: true,
    ...DEFAULT_USB_METADATA,
    cameras: [],
  },
  oriole: {
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified (Debian 13, by @nonragiono): Wi-Fi 6E, Docker, OLED KMS off, charge-limit, devinfo active-slot mark-boot-ok (slider-17.0-15681480, same-slot updates), Mali-G78 OpenCL (555 GFLOPS), Abrolhos Edge TPU (298 FPS), Exynos MFC/SMFC, 3-lens ISP, AoC audio/sensors, BT/NFC/GNSS/ToF/torch/haptics (20/21 onboard; no UWB or telephoto on Pixel 6 SKU).",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate: true,
    supportsKdeDesktop: false,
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
    statusLabel: "Verified live",
    statusSummary:
      "Hardware-verified on Pixel 10 Pro Fold (Tensor G5 / lga, Linux 6.18.66 LTS, 5-partition Header v4): Debian 13, Docker CE, /dev/kvm, dual OLED KMS off, devinfo v3.19 active-slot mark-boot-ok (same-slot OTA), Wi-Fi 7, PowerVR DXT OpenCL 3.0 GPU, Buenos Edge TPU + LiteRT-LM on-device LLMs, GXP Aurora DSP, WAVE6 VPU H.264/HEVC/VP9/AV1, all 5 Dublin ISP cameras, direct 8×8/4×4 VL53L8CX ToF, 58 AoC sensors, AoC audio, radios, haptics, torch, hinge Hall switch, and 32-rail ODPM. Requires stock super/vendor matching the 17-qpr2-muzel (Dec 2026 QPR2) release.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate: true,
    supportsKdeDesktop: false,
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
  xun: {
    statusLabel: "Experimental",
    statusSummary:
      "Mainline Linux (sm6225-mainline 7.2.9) for Xiaomi Redmi Pad SE 11\" (Snapdragon 680 / SM6225). Experimental for both Debian 13 and Arch Linux ARM: CLI full install (`boot` + `init_boot` keeping stock `vendor_boot`/`dtbo`) and same-slot `os-upgrade` apply/rollback passed on an 8 GB Huaxing tablet; WebUSB install, 4/6 GB models, and the BOE panel remain untested. Uses BOOTCTRL_BACKEND=none.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    preferInactiveSlot: true,
    supportsFrigate: false,
    supportsKdeDesktop: true,
    supportsKismet: false,
    usbVendorId: "18d1",
    usbProductId: "d00d",
    fastbootInterfaceLabel: "Android Bootloader Interface",
    fastbootEntrySteps: [
      "Power off the tablet.",
      "Hold Volume Down + Power until the Xiaomi FASTBOOT screen appears.",
      "Connect it to this computer with a USB-C data cable.",
    ],
    fastbootReturnHint: "Hold Volume Down + Power while it restarts to get back to Fastboot Mode.",
    cameras: [],
  },
};

function parsePanelVariants(parsed) {
  const variants = {};
  for (const token of (parsed.EXTRA_DTB_FILES ?? "").split(/[ \t\n]+/).filter(Boolean)) {
    if (!/^[A-Za-z0-9][A-Za-z0-9._+/:,-]*\.dtb$/.test(token) || token.includes("..")) {
      throw new Error("Invalid EXTRA_DTB_FILES entry: " + token);
    }
  }
  const files = new Set([parsed.DTB_FILES, parsed.EXTRA_DTB_FILES].join(" ").split(/[ \t\n]+/).filter(Boolean));
  for (const entry of (parsed.PANEL_DTBS ?? "").split(/[ \t\n]+/).filter(Boolean)) {
    const match = /^([a-z0-9][a-z0-9_-]{0,31})=((?:[a-zA-Z0-9_-]+\/)*[a-zA-Z0-9_+.-]+\.dtb)$/.exec(entry);
    if (!match || entry.includes("..") || match[1] in variants || (files.size && !files.has(match[2]))) {
      throw new Error("Invalid, duplicate or undeclared PANEL_DTBS entry: " + entry);
    }
    variants[match[1]] = match[2];
  }
  return variants;
}

export function validateDistroVerificationRecord(record, profile, distro = "arch") {
  const { codename, isAb, bootctrlBackend, bootctrlAllowSlotSwitch } = profile;
  const entry = record?.distros?.[distro];
  if (isAb !== true) throw new Error(`${distro} WebUSB verification requires an A/B device`);
  if (record?.schema_version !== 1 || record.device !== codename) {
    throw new Error(`${distro} hardware-verification.json must have schema_version 1 and match device ${codename}`);
  }
  if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
    throw new Error(`hardware-verification.json requires a distros.${distro} object`);
  }
  const errors = [...validateHardwareBindings(entry, profile), ...validateBootChainHashes(entry, profile)];
  if (errors.length) throw new Error(`distros.${distro}: ` + errors.join("\n"));
  const checks = {
    bootloader_unlocked: true,
    stage1_initramfs_boot: true,
    os_cold_boot_ssh: true,
    networking_verified: true,
    usb_recovery_console: true,
    docker_verified: true,
    same_slot_ota_verified: true,
    webusb_install_verified: true,
    ab_bootctrl_verified: bootctrlBackend !== "none",
    cross_slot_ota_verified: bootctrlAllowSlotSwitch,
  };
  for (const [key, expected] of Object.entries(checks)) {
    if (entry.required_checks?.[key] !== expected) {
      throw new Error(`distros.${distro}.required_checks.${key} must be ${expected}`);
    }
  }
}

export function validateArchVerificationRecord(record, profile) {
  return validateDistroVerificationRecord(record, profile, "arch");
}

export function buildDeviceProfile(dirName, parsed, options = {}) {
  const { devDir = null, enforceGate = false, repoRoot = REPO_ROOT, distroRegistry = null } = options || {};
  const registry =
    distroRegistry ??
    (repoRoot !== REPO_ROOT && fs.existsSync(path.join(repoRoot, "rootfs", "distros.json"))
      ? loadDistroRegistry(repoRoot)
      : DEFAULT_DISTRO_REGISTRY);
  const codename = parsed.DEVICE_CODENAME || dirName;
  for (const d of registry.nonDefaultDistros) {
    const suffix = registry.distros[d].imageSuffix;
    if (suffix && codename.endsWith(suffix)) {
      throw new Error(
        `DEVICE_CODENAME '${codename}' ends in ${suffix}, reserved for ${registry.distros[d].label} rootfs images`
      );
    }
  }
  if (enforceGate && codename !== dirName) {
    throw new Error(`Device codename mismatch in devices/${dirName}/device.env: '${codename}' !== '${dirName}'`);
  }

  const allowRaw = parsed.BOOTCTRL_ALLOW_BOOTLOADERS || "";
  const allowedBootloaders = allowRaw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const allowAblRaw = parsed.BOOTCTRL_ALLOW_ABL_SHA256 || "";
  const allowedAblSha256 = allowAblRaw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const allowXblRaw = parsed.BOOTCTRL_ALLOW_XBL_SHA256 || "";
  const allowedXblSha256 = allowXblRaw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const fastbootProducts = parseFastbootProducts(parsed.FASTBOOT_PRODUCTS, codename);
  const bootHeaderVersion = parseIntStrict(parsed.BOOT_HEADER_VERSION, `${codename}.BOOT_HEADER_VERSION`, 4);
  if (enforceGate && ![2, 3, 4].includes(bootHeaderVersion)) {
    throw new Error(`Invalid BOOT_HEADER_VERSION=${bootHeaderVersion} for '${codename}'`);
  }

  const hasInitBoot = parsed.HAS_INIT_BOOT === "1";
  const hasVendorBoot =
    parsed.HAS_VENDOR_BOOT !== undefined ? parsed.HAS_VENDOR_BOOT === "1" : bootHeaderVersion >= 3;
  const hasVendorKernelBoot = parsed.HAS_VENDOR_KERNEL_BOOT === "1";
  const hasDtbo = parsed.HAS_DTBO !== undefined ? parsed.HAS_DTBO === "1" : true;
  const avbHashFooter = parsed.AVB_HASH_FOOTER === "1";
  // kernel/build.sh iterates with default Bash IFS ($' \t\n') (`for sym in ${REQUIRED_DTB_SYMBOLS}`).
  const reqDtbRaw = (parsed.REQUIRED_DTB_SYMBOLS || "").replace(/^[ \t\n]+|[ \t\n]+$/g, "");
  const requiredDtbSymbols = reqDtbRaw ? reqDtbRaw.split(/[ \t\n]+/) : [];
  if (enforceGate) {
    for (const sym of requiredDtbSymbols) {
      if (!DTB_SYMBOL_TOKEN_RE.test(sym)) {
        throw new Error(
          `Invalid REQUIRED_DTB_SYMBOLS token for '${codename}': ${JSON.stringify(sym)} (must be ASCII space-separated FDT symbols)`
        );
      }
    }
  }
  const supportsChargeLimit = parsed.CHARGE_LIMIT_ENABLED !== "0";

  const kernelBackend = parsed.KERNEL_BACKEND || "unknown";
  const bootctrlBackend = parsed.BOOTCTRL_BACKEND || "none";
  const isAbRaw = parsed.IS_AB_DEVICE ?? "1";
  if (enforceGate) {
    if (!SUPPORTED_KERNEL_BACKENDS.has(kernelBackend)) {
      throw new Error(`Invalid KERNEL_BACKEND=${JSON.stringify(kernelBackend)} for '${codename}'`);
    }
    if (!SUPPORTED_BOOTCTRL_BACKENDS.has(bootctrlBackend)) {
      throw new Error(`Invalid BOOTCTRL_BACKEND=${JSON.stringify(bootctrlBackend)} for '${codename}'`);
    }
    if (isAbRaw !== "0" && isAbRaw !== "1") {
      throw new Error(`Invalid IS_AB_DEVICE=${JSON.stringify(isAbRaw)} for '${codename}'`);
    }
    for (const flagName of [
      "HAS_INIT_BOOT",
      "HAS_VENDOR_BOOT",
      "HAS_VENDOR_KERNEL_BOOT",
      "HAS_DTBO",
      "AVB_HASH_FOOTER",
      "BOOTCTRL_ALLOW_SLOT_SWITCH",
    ]) {
      if (parsed[flagName] !== undefined && parsed[flagName] !== "0" && parsed[flagName] !== "1") {
        throw new Error(`Invalid ${flagName}=${JSON.stringify(parsed[flagName])} for '${codename}' (expected "0" or "1")`);
      }
    }
    if (bootctrlBackend === "none" && parsed.BOOTCTRL_ALLOW_SLOT_SWITCH === "1") {
      throw new Error(`BOOTCTRL_ALLOW_SLOT_SWITCH="1" is invalid when BOOTCTRL_BACKEND="none" for '${codename}'`);
    }
  }
  const isAb = isAbRaw !== "0";
  const bootctrlAllowSlotSwitch =
    bootctrlBackend !== "none" && (parsed.BOOTCTRL_ALLOW_SLOT_SWITCH ?? "1") !== "0";

  const rawVerStatus = parsed.DEVICE_VERIFICATION_STATUS ?? "experimental";
  if (!SUPPORTED_VERIFICATION_STATUSES.has(rawVerStatus)) {
    throw new Error(
      `Invalid DEVICE_VERIFICATION_STATUS=${JSON.stringify(rawVerStatus)} for '${codename}' (expected "experimental" or "verified")`
    );
  }

  const supportedDistros = (parsed.SUPPORTED_DISTROS ?? registry.defaultDistro).split(/[ \t\n]+/).filter(Boolean);
  if (
    !supportedDistros.length ||
    supportedDistros[0] !== registry.defaultDistro ||
    supportedDistros.some((d) => !registry.knownDistros.has(d)) ||
    new Set(supportedDistros).size !== supportedDistros.length
  ) {
    throw new Error(
      `Invalid SUPPORTED_DISTROS for ${codename} (${registry.defaultDistro} must be listed first; known: ${registry.order.join(", ")})`
    );
  }
  const distroVerificationStatus = { [registry.defaultDistro]: rawVerStatus };
  const verifiedNonDefaultDistros = [];
  for (const d of registry.nonDefaultDistros) {
    const envVar = registry.distros[d].verificationEnvVar;
    const status = parsed[envVar] ?? "experimental";
    if (!SUPPORTED_VERIFICATION_STATUSES.has(status) || (parsed[envVar] !== undefined && !supportedDistros.includes(d))) {
      throw new Error(`Invalid ${envVar} for ${codename} (requires ${d} in SUPPORTED_DISTROS)`);
    }
    distroVerificationStatus[d] = status;
    if (status === "verified") {
      verifiedNonDefaultDistros.push(d);
    }
  }

  if (enforceGate) {
    let record;
    const hwVerPath = devDir ? path.join(devDir, "hardware-verification.json") : null;
    if (hwVerPath && fs.existsSync(hwVerPath)) {
      const rawJsonText = fs.readFileSync(hwVerPath, "utf8");
      if (/"schema_version"\s*:\s*1\./.test(rawJsonText)) {
        throw new Error(`${hwVerPath}: schema_version must be integer 1 (not a float)`);
      }
      try {
        record = JSON.parse(rawJsonText);
      } catch (err) {
        throw new Error(`Invalid JSON in ${hwVerPath}: ${err instanceof Error ? err.message : String(err)}`);
      }
    } else if (rawVerStatus === "verified" || verifiedNonDefaultDistros.length > 0) {
      const relPath = hwVerPath ? path.relative(repoRoot, hwVerPath) : `devices/${codename}/hardware-verification.json`;
      const flag =
        rawVerStatus === "verified"
          ? "DEVICE_VERIFICATION_STATUS"
          : registry.distros[verifiedNonDefaultDistros[0]].verificationEnvVar;
      throw new Error(`Hardware-verification gate blocked '${codename}': ${flag}="verified" requires ${relPath}`);
    }
    if (record?.distros !== undefined) {
      const { distros } = record;
      const nonDefaultSet = new Set(registry.nonDefaultDistros);
      if (
        !distros ||
        typeof distros !== "object" ||
        Array.isArray(distros) ||
        Object.keys(distros).some((name) => !nonDefaultSet.has(name)) ||
        Object.entries(distros).some(([, val]) => !val || typeof val !== "object" || Array.isArray(val))
      ) {
        throw new Error(
          `hardware-verification.json distros may only contain objects for: ${registry.nonDefaultDistros.join(", ")}`
        );
      }
    }
    const profile = {
      codename,
      fastbootProducts,
      kernelBackend,
      expectedKernelCommit: expectedKernelCommit(kernelBackend, parsed),
      bootHeaderVersion,
      hasInitBoot,
      hasVendorBoot,
      hasVendorKernelBoot,
      hasDtbo,
      avbHashFooter,
      bootctrlBackend,
      bootctrlAllowSlotSwitch,
      allowedBootloaders,
      allowedAblSha256,
      allowedXblSha256,
      isAb,
    };
    for (const d of registry.nonDefaultDistros) {
      const envVar = registry.distros[d].verificationEnvVar;
      if (distroVerificationStatus[d] === "verified") {
        validateDistroVerificationRecord(record, profile, d);
      } else if (record?.distros?.[d]?.verified_on_real_hardware === true) {
        throw new Error(`distros.${d}.verified_on_real_hardware conflicts with experimental ${envVar}`);
      }
    }
    if (rawVerStatus === "verified") {
      const gateErrors = validateHardwareVerificationRecord(record, profile);
      if (gateErrors.length > 0) {
        throw new Error(`Hardware-verification gate failed for '${codename}':\n  - ${gateErrors.join("\n  - ")}`);
      }
    } else {
      if (bootctrlBackend !== "none") {
        throw new Error(
          `Experimental device '${codename}' must keep BOOTCTRL_BACKEND="none" until verified on real hardware (got ${JSON.stringify(bootctrlBackend)})`
        );
      }
      if (allowedBootloaders.length > 0) {
        throw new Error(
          `Experimental device '${codename}' must keep BOOTCTRL_ALLOW_BOOTLOADERS empty until verified on real hardware`
        );
      }
      if (allowedAblSha256.length > 0) {
        throw new Error(
          `Experimental device '${codename}' must keep BOOTCTRL_ALLOW_ABL_SHA256 empty until verified on real hardware`
        );
      }
      if (allowedXblSha256.length > 0) {
        throw new Error(
          `Experimental device '${codename}' must keep BOOTCTRL_ALLOW_XBL_SHA256 empty until verified on real hardware`
        );
      }
      if (record?.verified_on_real_hardware === true) {
        throw new Error(`${hwVerPath} declares verified_on_real_hardware=true while DEVICE_VERIFICATION_STATUS="experimental"`);
      }
    }
  }

  const extraMeta = DEVICE_METADATA[codename];
  if (extraMeta && "verificationStatus" in extraMeta) {
    throw new Error(
      `DEVICE_METADATA.${codename} must not hardcode verificationStatus; use device.env (DEVICE_VERIFICATION_STATUS) + hardware-verification.json`
    );
  }

  if (extraMeta && "distroVerificationStatus" in extraMeta) {
    throw new Error(`DEVICE_METADATA.${codename} must not hardcode distroVerificationStatus`);
  }

  const extra = extraMeta ?? {
    statusLabel: rawVerStatus === "verified" ? "Verified live" : "Experimental",
    statusSummary:
      rawVerStatus === "verified"
        ? "Hardware-verified device profile."
        : "Device profile present under devices/ awaiting live hardware verification.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsFrigate:
      (parsed.DEVICE_SOC || "").toLowerCase() === "gs101" &&
      parsed.BUILD_TPU_RUNTIME !== "0" &&
      parsed.BUILD_CAMERA_RUNTIME !== "0",
    supportsKdeDesktop: false,
    supportsKismet: rawVerStatus === "verified",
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
    kernelBackend,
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
    bootctrlBackend,
    allowedBootloaders,
    verificationStatus: rawVerStatus,
    supportedDistros,
    distroVerificationStatus,
    panelVariants: parsePanelVariants(parsed),
    statusLabel: extra.statusLabel,
    statusSummary: extra.statusSummary,
    defaultSlot: extra.defaultSlot,
    preferDefaultSlot: extra.preferDefaultSlot,
    preferInactiveSlot: Boolean(extra.preferInactiveSlot),
    supportsChargeLimit,
    supportsFrigate: extra.supportsFrigate,
    supportsKdeDesktop: extra.supportsKdeDesktop,
    supportsKismet: extra.supportsKismet ?? false,
    usbVendorId: extra.usbVendorId,
    usbProductId: extra.usbProductId,
    fastbootInterfaceLabel: extra.fastbootInterfaceLabel,
    fastbootEntrySteps: extra.fastbootEntrySteps,
    fastbootReturnHint: extra.fastbootReturnHint,
    cameras: extra.cameras,
  };
}

export function buildDeviceCatalog(repoRoot = REPO_ROOT) {
  const registry = repoRoot === REPO_ROOT ? DEFAULT_DISTRO_REGISTRY : loadDistroRegistry(repoRoot);
  const versionsEnvPath = path.join(repoRoot, "kernel", "VERSIONS.env");
  const devicesDir = path.join(repoRoot, "devices");
  const versionsText = fs.readFileSync(versionsEnvPath, "utf8");
  const baseVersions = parseEnvFile(versionsText, {}, { strict: true, sourceLabel: versionsEnvPath });

  const entries = fs
    .readdirSync(devicesDir, { withFileTypes: true })
    .filter((d) => d.isDirectory())
    .map((d) => d.name);

  const devices = [];
  for (const dirName of entries) {
    const devDir = path.join(devicesDir, dirName);
    const envPath = path.join(devDir, "device.env");
    if (!fs.existsSync(envPath)) continue;

    const parsed = parseEnvFile(fs.readFileSync(envPath, "utf8"), baseVersions, {
      strict: true,
      sourceLabel: envPath,
      distroRegistry: registry,
    });
    devices.push(
      buildDeviceProfile(dirName, parsed, { devDir, enforceGate: true, repoRoot, distroRegistry: registry })
    );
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

  const serializedDistros = {};
  for (const id of registry.order) {
    const d = registry.distros[id];
    serializedDistros[id] = {
      id: d.id,
      label: d.label,
      shortLabel: d.shortLabel,
      rootfsSubdir: d.rootfsSubdir,
      imageSuffix: d.imageSuffix,
      networkBackend: d.networkBackend,
      sshService: d.sshService,
      userGroups: d.userGroups,
      optionalGroups: d.optionalGroups,
      packageManager: d.packageManager,
      supportedWorkloads: d.supportedWorkloads,
      hasLegacyFactoryUser: d.hasLegacyFactoryUser,
      apBandShowsChannel: d.apBandShowsChannel,
      serialWifiHintKind: d.serialWifiHintKind,
    };
  }

  return {
    repository: "dbech/headless-phone",
    repoUrl: "https://github.com/dbech/headless-phone",
    debianSuite: baseVersions.DEBIAN_SUITE || "trixie",
    defaultDistro: registry.defaultDistro,
    distros: serializedDistros,
    ravenFactoryBuildId: baseVersions.RAVEN_FACTORY_BUILD_ID || "",
    ravenGrapheneOsRelease: baseVersions.RAVEN_GRAPHENEOS_STABLE_RELEASE || "",
    ravenBootloaderVersion: baseVersions.RAVEN_BOOTLOADER_VERSION || "",
    devices,
  };
}

function renderFunctionsDistrosModule(registry) {
  const suffixes = Object.fromEntries(registry.order.map((id) => [id, registry.distros[id].imageSuffix]));
  return [
    "// AUTO-GENERATED by web/scripts/sync-devices.mjs from rootfs/distros.json — DO NOT EDIT.",
    "",
    `export const DEFAULT_DISTRO = ${JSON.stringify(registry.defaultDistro)} as const;`,
    `export const KNOWN_DISTROS = ${JSON.stringify(registry.order)} as const;`,
    "export type DistroId = (typeof KNOWN_DISTROS)[number];",
    `export const NON_DEFAULT_DISTROS: readonly DistroId[] = ${JSON.stringify(registry.nonDefaultDistros)};`,
    `export const DISTRO_IMAGE_SUFFIXES: Readonly<Record<DistroId, string>> = ${JSON.stringify(suffixes, null, 2)};`,
    "",
  ].join("\n");
}

function main() {
  const registry = loadDistroRegistry(REPO_ROOT);
  const catalog = buildDeviceCatalog(REPO_ROOT);

  fs.mkdirSync(path.dirname(OUTPUT_PATH), { recursive: true });
  const serialized = JSON.stringify(catalog, null, 2) + "\n";

  // Write only if changed so Vite HMR/timestamps stay clean
  const existing = fs.existsSync(OUTPUT_PATH) ? fs.readFileSync(OUTPUT_PATH, "utf8") : "";
  if (existing !== serialized) {
    fs.writeFileSync(OUTPUT_PATH, serialized, "utf8");
  }
  console.log(`Synced ${catalog.devices.length} device profile(s) -> ${path.relative(WEB_ROOT, OUTPUT_PATH)}`);

  fs.mkdirSync(path.dirname(FUNCTIONS_DISTROS_OUTPUT_PATH), { recursive: true });
  const functionsDistrosText = renderFunctionsDistrosModule(registry);
  const prevFunctionsDistros = fs.existsSync(FUNCTIONS_DISTROS_OUTPUT_PATH)
    ? fs.readFileSync(FUNCTIONS_DISTROS_OUTPUT_PATH, "utf8")
    : "";
  if (prevFunctionsDistros !== functionsDistrosText) {
    fs.writeFileSync(FUNCTIONS_DISTROS_OUTPUT_PATH, functionsDistrosText, "utf8");
  }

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
