/**
 * Generates CLI companion artifacts (node.yaml compatible with tools/flash.py --config,
 * plus exact shell commands including zstd decompression and simg2img conversion when
 * pre-boot provisioning is enabled) for non-Chromium browsers or offline CLI operators.
 */

import {
  DEFAULT_DISTRO,
  distroImageBasename,
  getDistroMetadata,
  supportsFrigateInternalCamera,
  supportsFrigatePreset,
  type DeviceProfile,
  type Distro,
} from "../types/devices";
import {
  buildKismetSetupArgs,
  DEFAULT_CHARGE_START,
  DEFAULT_CHARGE_STOP,
  DEFAULT_WIFI_AP_IP_CIDR,
  expectedFactoryUserForRelease,
  FACTORY_USER,
  isPossibleFactoryUser,
  parseApIpv4Cidr,
  resolveChargeThresholds,
  resolveTargetUsername,
  validateHeadlessConfig,
  type HeadlessConfig,
} from "./schema";
import type { VbmetaMode } from "../types/image-selection";

function formatShellPathArg(raw: string | null | undefined, fallback: string): string {
  const cleaned = (raw ?? "").replace(/[\r\n\0]/g, "").trim();
  if (!cleaned) return fallback;
  if (/^[A-Za-z0-9._/@:+-]+$/.test(cleaned)) return cleaned;
  return `'${cleaned.replace(/'/g, "'\\''")}'`;
}

export interface CliExportDeviceOptions {
  distro?: Distro;
  device?: Pick<DeviceProfile, "soc" | "cameras"> & {
    supportsFrigate?: boolean;
    supportsKismet?: boolean;
    supportsChargeLimit?: boolean;
  };
  selectedReleaseTag?: string | null;
}

function yamlScalar(val: string): string {
  return JSON.stringify(val);
}

/**
 * Build a self-contained, SHA-256-verified post-boot shell command for the phone that downloads
 * the pinned headless-phone archive and runs examples/kismet/setup.sh with the selected options.
 */
export function buildKismetPostBootCommand(
  cfg: Pick<HeadlessConfig, "username" | "kismet">,
  options?: { selectedReleaseTag?: string | null }
): string {
  const ref = cfg.kismet.pinnedRef.trim();
  const sha = cfg.kismet.pinnedArchiveSha256.trim().toLowerCase();
  const args = buildKismetSetupArgs(cfg).join(" ");
  const knownFactoryUser = options?.selectedReleaseTag
    ? expectedFactoryUserForRelease(options.selectedReleaseTag)
    : null;
  const operatorUser = resolveTargetUsername(cfg.username, knownFactoryUser);
  if (!/^[a-z_][a-z0-9_-]{0,31}$/.test(operatorUser) || operatorUser === "root" || operatorUser === "kismet") {
    throw new Error(`Invalid operator username for Kismet post-boot command: '${operatorUser}'`);
  }
  return (
    `(set -euo pipefail; ` +
    `TMP_DIR="$(mktemp -d /tmp/headless-kismet-src-XXXXXX)"; ` +
    `trap 'rm -rf "$TMP_DIR"' EXIT; ` +
    `curl -fsSL "https://github.com/dbech/headless-phone/archive/${ref}.tar.gz" -o "$TMP_DIR/repo.tar.gz"; ` +
    `printf '%s  %s\\n' '${sha}' "$TMP_DIR/repo.tar.gz" | sha256sum -c -; ` +
    `tar -xzf "$TMP_DIR/repo.tar.gz" -C "$TMP_DIR" --strip-components=1; ` +
    `sudo sh -c 'if id kismet >/dev/null 2>&1 && id -nG kismet 2>/dev/null | grep -qw sudo; then echo "ERROR: refusing to run kismet.service as sudo-privileged account kismet" >&2; exit 1; fi; if ! id kismet >/dev/null 2>&1 && getent group kismet >/dev/null 2>&1; then useradd --system --home-dir /var/lib/headless-kismet --shell /usr/sbin/nologin -g kismet kismet; fi'; ` +
    `sudo env HEADLESS_OPERATOR_USER=${operatorUser} bash "$TMP_DIR/examples/kismet/setup.sh" ${args}; ` +
    `sudo sh -c 'if [ -d /var/lib/headless-kismet/.kismet ] && [ ! -L /var/lib/headless-kismet/.kismet ]; then chmod 0700 /var/lib/headless-kismet/.kismet; fi'; ` +
    `if id ${operatorUser} >/dev/null 2>&1 && getent group kismet >/dev/null 2>&1; then sudo usermod -aG kismet ${operatorUser}; fi)`
  );
}

/**
 * List settings selected in the wizard that tools/mkconfig.py's simplified `node.yaml`
 * schema does not natively express (in which case users should flash via Chromium WebUSB
 * or inject the exported standalone meta-data / user-data / network-config files directly).
 */
export function getNodeYamlUnsupportedSettings(
  cfg: HeadlessConfig,
  options?: CliExportDeviceOptions
): string[] {
  if (!cfg.customize && !cfg.kdeDesktop.enabled && !cfg.t3os.enabled) return [];
  const gaps: string[] = [];
  if (cfg.staticIpTarget === "wifi") {
    gaps.push("Static IPv4 on Wi-Fi wlan0 (tools/mkconfig.py applies static_ip to wired Ethernet only)");
  }
  const effectiveDistro: Distro = options?.distro ?? DEFAULT_DISTRO;
  const distroMeta = getDistroMetadata(effectiveDistro);
  if (distroMeta.networkBackend === "netplan" && cfg.staticIpTarget === "wired" && cfg.wiredMatchGlob === "eth*") {
    gaps.push("eth*-only static IP scoping (tools/mkconfig.py applies static_ip to both en* and eth*)");
  }
  const knownFactoryUser = options?.selectedReleaseTag
    ? expectedFactoryUserForRelease(options.selectedReleaseTag)
    : null;
  const targetUser = resolveTargetUsername(cfg.username, knownFactoryUser);
  if (
    cfg.disablePasswordAuth &&
    isPossibleFactoryUser(targetUser, knownFactoryUser) &&
    !cfg.password &&
    cfg.lockFactoryPassword
  ) {
    const label = knownFactoryUser ?? targetUser;
    gaps.push(`Locking factory '${label}' password (use exported user-data directly for early bootcmd locking)`);
  }
  if (cfg.frigate.enabled) {
    const dev = options?.device;
    if (dev && !supportsFrigatePreset(dev)) {
      gaps.push(
        `Frigate NVR preset requires a supported Pixel Tensor device (GS101 / Tensor G5) or Pixel 4 (sm8150) and is unavailable on ${dev.soc} devices (omitted from node.yaml)`
      );
    } else if (dev && cfg.frigate.cameraMode === "internal" && !supportsFrigateInternalCamera(dev)) {
      gaps.push(
        "Frigate internal-camera preset is unavailable on this device (no verified camera presets); use external RTSP only or configure Frigate manually after boot"
      );
    } else {
      gaps.push(
        "Optional Frigate NVR first-boot bootstrap timer (use exported user-data directly or run examples/frigate/setup.sh after boot)"
      );
    }
  }
  if (cfg.kdeDesktop.enabled) {
    gaps.push("KDE Plasma desktop bootstrap (use the exported user-data directly or run examples/kde-desktop/setup.sh after boot)");
  }
  if (cfg.t3os.enabled) {
    gaps.push("Unofficial t3os Agent Host recipe bootstrap (use the exported user-data directly or run examples/t3os/setup.sh after boot)");
  }
  if (cfg.kismet.enabled) {
    const dev = options?.device;
    if (dev && dev.supportsKismet === false) {
      gaps.push("Kismet RF Observer preset is unavailable on this device (omitted from node.yaml)");
    } else {
      gaps.push(
        "Optional Kismet RF Observer & WIDS first-boot bootstrap timer (inject exported meta-data/user-data/network-config directly into rootfs without --config node.yaml, or run the SHA-256-verified post-boot command below on the phone after boot)"
      );
    }
  }
  return gaps;
}

/**
 * Render a `node.yaml` file consumable directly by `python tools/flash.py --config node.yaml`
 * and `python tools/mkconfig.py --config node.yaml`.
 */
export function buildFlashPyNodeYaml(
  cfg: HeadlessConfig,
  options?: {
    maskSecrets?: boolean;
    distro?: Distro;
    supportsChargeLimit?: boolean;
    selectedReleaseTag?: string | null;
    device?: Pick<DeviceProfile, "soc" | "cameras"> & {
      codename?: string;
      supportsFrigate?: boolean;
      supportsKismet?: boolean;
      supportsKdeDesktop?: boolean;
      supportsChargeLimit?: boolean;
    };
  }
): string {
  const mask = Boolean(options?.maskSecrets);
  const dev = options?.device;
  const validation = validateHeadlessConfig(cfg, {
    deviceCodename: dev?.codename,
    deviceSoc: dev?.soc,
    allowedCameraIds: dev?.cameras.map((c) => c.id),
    frigateSupported: dev ? supportsFrigatePreset(dev) : undefined,
    frigateInternalCameraSupported: dev ? supportsFrigateInternalCamera(dev) : undefined,
    kismetSupported: dev?.supportsKismet,
    distro: options?.distro,
    kdeDesktopSupported: dev?.supportsKdeDesktop,
    selectedReleaseTag: options?.selectedReleaseTag,
  });
  const gaps = getNodeYamlUnsupportedSettings(cfg, {
    device: dev,
    distro: options?.distro,
    selectedReleaseTag: options?.selectedReleaseTag,
  });
  const lines: string[] = [
    "# Generated by headless-phone Web Installer for tools/flash.py --config node.yaml",
  ];
  if (gaps.length > 0) {
    lines.push("# WARNING: Some wizard options are not natively supported by tools/mkconfig.py node.yaml:");
    for (const g of gaps) {
      lines.push(`#   - ${g}`);
    }
    lines.push("# For full fidelity, flash via Chromium WebUSB or use the exported meta-data/user-data/network-config files.");
  }

  const effectiveDistro: Distro = options?.distro ?? DEFAULT_DISTRO;
  lines.push(`distro: ${effectiveDistro}`);
  if (cfg.hostname.trim()) {
    lines.push(`hostname: ${yamlScalar(cfg.hostname.trim())}`);
  }
  const knownFactoryUser = options?.selectedReleaseTag
    ? expectedFactoryUserForRelease(options.selectedReleaseTag)
    : null;
  const user = resolveTargetUsername(cfg.username, knownFactoryUser);
  if (user !== FACTORY_USER || (knownFactoryUser !== null && user !== knownFactoryUser)) {
    lines.push(`user: ${yamlScalar(user)}`);
  }
  if (cfg.password) {
    lines.push(`password: ${yamlScalar(mask ? "••••••••" : cfg.password)}`);
  }
  if (validation.parsedSshKeys.length > 0) {
    lines.push("ssh_authorized_keys:");
    for (const key of validation.parsedSshKeys) {
      lines.push(`  - ${yamlScalar(key.raw)}`);
    }
  }
  if (cfg.disablePasswordAuth) {
    lines.push("disable_password_auth: true");
  }
  const wifiSsid = cfg.wifiMode === "ap" ? cfg.wifiSsid.trim() : cfg.wifiSsid;
  if (cfg.wifiEnabled && wifiSsid) {
    if (cfg.wifiMode === "ap") {
      lines.push(`wifi_mode: ${yamlScalar("ap")}`);
    }
    lines.push(`wifi_ssid: ${yamlScalar(wifiSsid)}`);
    if (cfg.wifiMode === "ap" || cfg.wifiSecurity !== "wpa2") {
      lines.push(`wifi_security: ${yamlScalar(cfg.wifiSecurity)}`);
    }
    if (cfg.wifiSecurity !== "open" && cfg.wifiPsk) {
      lines.push(`wifi_psk: ${yamlScalar(mask ? "••••••••" : cfg.wifiPsk)}`);
    }
    const cc = cfg.wifiCountry.trim().toUpperCase();
    if (cc) {
      lines.push(`wifi_country: ${yamlScalar(cc)}`);
    }
    if (cfg.wifiMode === "ap") {
      lines.push(`wifi_ap_band: ${yamlScalar(cfg.wifiApBand)}`);
      const parsedAp = parseApIpv4Cidr(cfg.wifiApIpCidr);
      const apCidr = parsedAp.ok ? parsedAp.value.cidr : cfg.wifiApIpCidr.trim() || DEFAULT_WIFI_AP_IP_CIDR;
      lines.push(`wifi_ap_ip: ${yamlScalar(apCidr)}`);
    }
  }
  if (cfg.staticIpTarget === "wired" && cfg.staticIpCidr.trim()) {
    lines.push(`static_ip: ${yamlScalar(cfg.staticIpCidr.trim())}`);
    if (cfg.gateway.trim()) {
      lines.push(`gateway: ${yamlScalar(cfg.gateway.trim())}`);
    }
    if (validation.parsedDns.length > 0) {
      lines.push("dns:");
      for (const d of validation.parsedDns) {
        lines.push(`  - ${yamlScalar(d)}`);
      }
    }
  }

  const extraRuncmd: string[] = [];
  if (cfg.timezone.trim()) {
    extraRuncmd.push(`timedatectl set-timezone ${cfg.timezone.trim()} || true`);
  }
  const { start, stop } = resolveChargeThresholds(cfg);
  const supportsChargeLimit = options?.supportsChargeLimit ?? dev?.supportsChargeLimit ?? true;
  if (supportsChargeLimit && (start !== DEFAULT_CHARGE_START || stop !== DEFAULT_CHARGE_STOP)) {
    extraRuncmd.push(
      `printf 'CHARGE_START=${start}\\nCHARGE_STOP=${stop}\\n' > /etc/headless-phone/charge-limit.conf && (systemctl restart charge-limit.service 2>/dev/null || systemctl restart headless-charge-limit.service)`
    );
  }
  if (extraRuncmd.length > 0) {
    lines.push("runcmd:");
    for (const cmd of extraRuncmd) {
      lines.push(`  - ${yamlScalar(cmd)}`);
    }
  }

  return lines.join("\n") + "\n";
}

function shellQuote(arg: string): string {
  const cleaned = arg.replace(/[\r\n\0]/g, "");
  if (/^[A-Za-z0-9._/@:+-]+$/.test(cleaned)) return cleaned;
  return `'${cleaned.replace(/'/g, "'\\''")}'`;
}

export interface LocalCliImageSelection {
  bootBundleName?: string | null;
  looseBootFiles?: Array<{ partition: string; fileName: string }>;
  userdataFileName?: string | null;
  userdataFormat?: "simg.zst" | "simg" | "ext4" | null;
  vbmetaFileName?: string | null;
}

export function buildFlashPyCliCommands(params: {
  device: string;
  distro?: Distro;
  /** Null when selecting a test slot requires live fastboot information. */
  slot: "a" | "b" | null;
  customize: boolean;
  vbmetaMode?: VbmetaMode;
  includeVbmeta?: boolean;
  customVbmetaFileName?: string | null;
  vbmetaFileName?: string | null;
  includeUserdata: boolean;
  keepStockPartitions?: string[];
  avbHashFooter?: boolean;
  experimentalDistro?: boolean;
  sourceMode?: "release" | "local";
  local?: LocalCliImageSelection;
  kismetPostBootCommand?: string | null;
}): string {
  const { device, slot, customize, includeUserdata, kismetPostBootCommand } = params;
  const effectiveDistro: Distro = params.distro ?? DEFAULT_DISTRO;
  const distroMeta = getDistroMetadata(effectiveDistro);
  const isLocal = params.sourceMode === "local";
  const local = params.local;
  const effectiveVbmetaMode: VbmetaMode =
    params.vbmetaMode ?? (params.includeVbmeta ? "custom" : "skip");
  const resolvedVbmeta =
    (params.customVbmetaFileName ?? params.vbmetaFileName ?? local?.vbmetaFileName ?? "").trim() || null;

  const cmds: string[] = ["set -euo pipefail", ""];
  if (params.experimentalDistro && effectiveDistro !== DEFAULT_DISTRO) {
    cmds.push(
      includeUserdata
        ? `# WARNING: ${distroMeta.label} on ${device} is experimental (not yet verified on hardware; ships BOOTCTRL_BACKEND=none).`
        : `# WARNING: ${distroMeta.label} on ${device} is experimental; boot-only keeps the existing rootfs in place.`,
      ""
    );
  }
  if (slot === null) {
    cmds.push(
      "# Check fastboot getvar current-slot. Never overwrite the stock Android fallback.",
      "# For a reinstall, reuse your existing test slot even if it is now active.",
      'TEST_SLOT="${TEST_SLOT:?Set TEST_SLOT to a or b (the inactive slot for a first install)}"',
      ""
    );
  }
  let stepNum = 1;
  let bootDirArg = '"$BOOT_DIR"';

  const imageName = distroImageBasename(device, effectiveDistro);
  const rootfsSubdir = distroMeta.rootfsSubdir;
  if (!isLocal) {
    const requiredFiles = [
      `headless-phone-boot-${device}.tar.zst`,
      ...(includeUserdata ? [`userdata-${imageName}.simg.zst`] : []),
    ];
    cmds.push(
      `# ${stepNum}. Verify exact SHA-256 digests for required release assets and extract matched boot bundle`,
      `for f in ${requiredFiles.map(shellQuote).join(" ")}; do`,
      `  line="$(TARGET_FILE="$f" awk '{ sub(/\\r$/, ""); h=substr($0, 1, 64); s=substr($0, 65, 2); n=substr($0, 67); f=ENVIRON["TARGET_FILE"]; if (length(h) == 64 && h ~ /^[0-9a-fA-F]+$/ && (s == "  " || s == " *") && (n == f || n == "./" f)) { print; found=1; exit 0 } } END { if (!found) exit 1 }' SHA256SUMS.txt)" || { echo "ERROR: missing SHA-256 digest for $f in SHA256SUMS.txt" >&2; exit 1; }`,
      `  printf '%s\\n' "$line" | sha256sum -c -`,
      "done",
      `BOOT_DIR="$(mktemp -d "./boot-${device}-XXXXXX")"`,
      `tar --zstd -xf headless-phone-boot-${device}.tar.zst -C "$BOOT_DIR"/`
    );
    stepNum += 1;
  } else if (local?.bootBundleName) {
    cmds.push(
      `# ${stepNum}. Extract local boot bundle into a fresh staging directory and verify inner SHA256SUMS.txt when present`,
      `BOOT_DIR="$(mktemp -d "./boot-${device}-XXXXXX")"`,
      `tar --zstd -xf ${shellQuote(local.bootBundleName)} -C "$BOOT_DIR"/`,
      "(",
      '  cd "$BOOT_DIR"',
      "  if [ -e SHA256SUMS.txt ]; then",
      "    if [ ! -f SHA256SUMS.txt ] || [ ! -s SHA256SUMS.txt ]; then",
      '      echo "ERROR: SHA256SUMS.txt is empty or not a regular file" >&2',
      "      exit 1",
      "    fi",
      "    found=0",
      "    for f in *.img; do",
      '      [ -e "$f" ] || continue',
      "      found=1",
      `      TARGET_FILE="$f" awk '{ h=substr($0, 1, 64); s=substr($0, 65, 2); n=substr($0, 67); f=ENVIRON["TARGET_FILE"]; if (length(h) == 64 && h ~ /^[0-9a-fA-F]+$/ && (s == "  " || s == " *") && (n == f || n == "./" f)) ok=1 } END { exit !ok }' SHA256SUMS.txt || { echo "ERROR: missing SHA-256 digest for $f in SHA256SUMS.txt" >&2; exit 1; }`,
      "    done",
      '    if [ "$found" -ne 1 ]; then',
      '      echo "ERROR: no *.img files found in boot bundle" >&2',
      "      exit 1",
      "    fi",
      "    sha256sum -c SHA256SUMS.txt",
      "  else",
      '    echo "WARNING: local boot bundle is missing SHA256SUMS.txt; skipping inner checksum verification" >&2',
      "  fi",
      ")"
    );
    stepNum += 1;
  } else if (local?.looseBootFiles && local.looseBootFiles.length > 0) {
    cmds.push(
      `# ${stepNum}. Stage local boot partition images into a fresh directory for tools/flash.py`,
      `BOOT_DIR="$(mktemp -d "./boot-${device}-XXXXXX")"`
    );
    for (const f of local.looseBootFiles) {
      cmds.push(`cp ${shellQuote(f.fileName)} "$BOOT_DIR/${f.partition}.img"`);
    }
    stepNum += 1;
  } else {
    bootDirArg = `out/${device}/boot`;
    cmds.push(`# ${stepNum}. Point --boot-dir at your local build directory (e.g. out/${device}/boot)`);
    stepNum += 1;
  }

  let userdataArg = "";
  if (includeUserdata) {
    if (!isLocal) {
      cmds.push("", `# ${stepNum}. Decompress rootfs image`);
      stepNum += 1;
      cmds.push(`zstd -d userdata-${imageName}.simg.zst`);
      if (customize) {
        cmds.push(
          "# tools/flash.py requires raw .ext4 (not .simg) when injecting --config node.yaml:",
          `simg2img userdata-${imageName}.simg rootfs-${imageName}.ext4`
        );
        userdataArg = ` \\\n  --userdata rootfs-${imageName}.ext4 \\\n  --config node.yaml`;
      } else {
        userdataArg = ` \\\n  --userdata userdata-${imageName}.simg`;
      }
    } else {
      const udFile = local?.userdataFileName?.trim() || "";
      const udFmt = local?.userdataFormat ?? null;
      if (udFile && udFmt === "ext4") {
        userdataArg = customize
          ? ` \\\n  --userdata ${shellQuote(udFile)} \\\n  --config node.yaml`
          : ` \\\n  --userdata ${shellQuote(udFile)}`;
      } else if (udFile && udFmt === "simg") {
        if (customize) {
          cmds.push(
            "",
            `# ${stepNum}. Convert local sparse rootfs to raw .ext4 (required for --config node.yaml)`,
            `simg2img ${shellQuote(udFile)} rootfs-${imageName}.ext4`
          );
          stepNum += 1;
          userdataArg = ` \\\n  --userdata rootfs-${imageName}.ext4 \\\n  --config node.yaml`;
        } else {
          userdataArg = ` \\\n  --userdata ${shellQuote(udFile)}`;
        }
      } else if (udFile && udFmt === "simg.zst") {
        const decompressed = udFile.replace(/\.zst$/i, "");
        cmds.push("", `# ${stepNum}. Decompress local rootfs image`, `zstd -d ${shellQuote(udFile)}`);
        if (customize) {
          cmds.push(
            "# tools/flash.py requires raw .ext4 (not .simg) when injecting --config node.yaml:",
            `simg2img ${shellQuote(decompressed)} rootfs-${imageName}.ext4`
          );
          userdataArg = ` \\\n  --userdata rootfs-${imageName}.ext4 \\\n  --config node.yaml`;
        } else {
          userdataArg = ` \\\n  --userdata ${shellQuote(decompressed)}`;
        }
        stepNum += 1;
      } else if (udFile) {
        userdataArg = customize
          ? ` \\\n  --userdata ${shellQuote(udFile)} \\\n  --config node.yaml`
          : ` \\\n  --userdata ${shellQuote(udFile)}`;
      } else {
        cmds.push(
          "",
          `# ${stepNum}. Prepare your local rootfs image (.simg.zst -> .simg, or raw .ext4 for --config)`
        );
        if (customize) {
          cmds.push(
            `# Local builds write out/${device}/${rootfsSubdir}/rootfs-${imageName}.ext4 directly (or convert .simg via: simg2img out/${device}/${rootfsSubdir}/userdata-${imageName}.simg out/${device}/${rootfsSubdir}/rootfs-${imageName}.ext4)`
          );
          userdataArg = ` \\\n  --userdata out/${device}/${rootfsSubdir}/rootfs-${imageName}.ext4 \\\n  --config node.yaml`;
        } else {
          userdataArg = ` \\\n  --userdata out/${device}/${rootfsSubdir}/userdata-${imageName}.simg`;
        }
        stepNum += 1;
      }
    }
  }

  let vbmetaArg = "";
  if (effectiveVbmetaMode === "auto") {
    cmds.push(
      "",
      `# ${stepNum}. Generate unsigned AVB-disabled vbmeta.img (flags=3) for first-time flash`,
      "python3 tools/avb_footer.py make-vbmeta-disabled --output vbmeta.img"
    );
    stepNum += 1;
    vbmetaArg = " \\\n  --vbmeta vbmeta.img";
  } else if (effectiveVbmetaMode === "custom") {
    const customPath = formatShellPathArg(resolvedVbmeta, "path/to/stock-vbmeta.img");
    vbmetaArg = ` \\\n  --vbmeta ${customPath}`;
  }

  const keepStockArgs = (params.keepStockPartitions ?? []).map(
    (part) => `  --keep-stock-partition ${shellQuote(part)} \\`
  );
  cmds.push(
    "",
    `# ${stepNum}. Preview with --dry-run, then remove --dry-run to flash`,
    `python3 tools/flash.py \\`,
    `  --boot-dir ${bootDirArg} \\`,
    `  --device ${device} \\`,
    ...keepStockArgs,
    ...(includeUserdata ? [`  --distro ${effectiveDistro} \\`] : []),
    `  --slot ${slot ?? '"$TEST_SLOT"'}${vbmetaArg}${userdataArg} \\`,
    "  --reboot \\",
    "  --dry-run"
  );

  if (includeUserdata && customize && kismetPostBootCommand) {
    stepNum += 1;
    cmds.push(
      "",
      `# ${stepNum}. Kismet first-boot timer is not expressed in node.yaml. Choose ONE of:`,
      "#    (a) Flash with --config node.yaml above, then run this SHA-256-verified command on the phone after boot:",
      `#        ${kismetPostBootCommand}`,
      `#    (b) Or inject the exported meta-data/user-data/network-config seed files into rootfs-${imageName}.ext4`,
      "#        (/var/lib/cloud/seed/nocloud/) and OMIT '--config node.yaml' from tools/flash.py so it is not overwritten."
    );
  }

  return cmds.join("\n");
}
