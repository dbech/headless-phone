/**
 * Cloud-init NoCloud seed generator matching tools/mkconfig.py semantics plus
 * timezone, Wi-Fi regulatory-domain / WPA3 SAE, numeric charge-limit.conf, and
 * capability-gated Frigate, Kismet and KDE Plasma first-boot bootstraps.
 */

import { DEFAULT_DISTRO, getDistroMetadata, isTensorFrigateSoc, type Distro } from "../types/devices";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import {
  buildKismetSetupArgs,
  DEFAULT_CHARGE_START,
  DEFAULT_CHARGE_STOP,
  expectedFactoryUserForRelease,
  FACTORY_USER,
  isPossibleFactoryUser,
  LEGACY_FACTORY_USER,
  WIFI_AP_BAND_CONFIG,
  parseApIpv4Cidr,
  resolveChargeThresholds,
  resolveTargetUsername,
  validateHeadlessConfig,
  type HeadlessConfig,
} from "./schema";

export interface NoCloudSeedFiles {
  "meta-data": string;
  "user-data": string;
  "network-config"?: string;
}

function yamlScalar(val: string): string {
  return JSON.stringify(val);
}

function generateInstanceId(): string {
  const bytes = new Uint8Array(6);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `headless-${hex}`;
}

function indentBlock(text: string, spaces: number): string {
  const pad = " ".repeat(spaces);
  return text
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((line) => (line.length > 0 ? `${pad}${line}` : ""))
    .join("\n");
}

function buildFrigateBootstrapScript(cfg: HeadlessConfig, deviceSoc?: string): string {
  const f = cfg.frigate;
  const ref = f.pinnedRef.trim();
  const expectedSha = f.pinnedArchiveSha256.trim().toLowerCase();
  const isTensor = !deviceSoc || isTensorFrigateSoc(deviceSoc);

  if (!isTensor) {
    return [
      "#!/usr/bin/env bash",
      "# Non-blocking first-boot bootstrap for the optional Frigate NVR example (external RTSP).",
      "# Pulls upstream MIT ghcr.io/blakeblackshear/frigate:stable on-device after SSH is up.",
      "set -euo pipefail",
      "",
      'STAMP="/var/lib/headless-phone/frigate-bootstrap-done"',
      'if [[ -f "${STAMP}" ]]; then exit 0; fi',
      "",
      "# Bounded wait for DNS + HTTPS reachability (max 120s) without blocking multi-user.target.",
      "READY=0",
      "for _ in $(seq 1 24); do",
      '  if curl -fsSIL --connect-timeout 5 --max-time 10 "https://github.com" >/dev/null 2>&1; then',
      "    READY=1",
      "    break",
      "  fi",
      "  sleep 5",
      "done",
      'if [[ "${READY}" != "1" ]]; then',
      '  echo "[frigate-bootstrap] network unreachable after 120s; will retry on next boot" >&2',
      "  exit 1",
      "fi",
      "",
      "# Verify Docker Compose exists before downloading anything.",
      "if ! docker compose version >/dev/null 2>&1; then",
      '  echo "[frigate-bootstrap] ERROR: docker compose plugin not available" >&2',
      "  exit 1",
      "fi",
      "",
      'TMP_DIR="$(mktemp -d /tmp/headless-frigate-src-XXXXXX)"',
      'trap \'rm -rf "${TMP_DIR}"\' EXIT',
      `ARCHIVE_URL="https://github.com/dbech/headless-phone/archive/${ref}.tar.gz"`,
      `EXPECTED_SHA256="${expectedSha}"`,
      "",
      'curl -fsSL --retry 3 --connect-timeout 10 --max-time 120 "${ARCHIVE_URL}" -o "${TMP_DIR}/repo.tar.gz"',
      'GOT_SHA256="$(sha256sum "${TMP_DIR}/repo.tar.gz" | awk \'{print $1}\')"',
      'if [[ "${GOT_SHA256}" != "${EXPECTED_SHA256}" ]]; then',
      '  echo "[frigate-bootstrap] ERROR: SHA-256 mismatch (got ${GOT_SHA256}, want ${EXPECTED_SHA256})" >&2',
      "  exit 1",
      "fi",
      "",
      'tar -xzf "${TMP_DIR}/repo.tar.gz" -C "${TMP_DIR}" --strip-components=1',
      'if [[ ! -f "${TMP_DIR}/examples/frigate/setup.sh" ]]; then',
      `  echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' does not contain examples/frigate/setup.sh" >&2`,
      "  exit 1",
      "fi",
      'if ! grep -q -- "--hwaccel" "${TMP_DIR}/examples/frigate/setup.sh"; then',
      `  echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' predates Qualcomm Venus 5.4 (--hwaccel auto) Frigate support" >&2`,
      "  exit 1",
      "fi",
      "# Serialize package/systemd mutations across optional bootstrap jobs with a bounded lock wait.",
      "exec 9>/run/headless-phone-bootstrap.lock",
      "if ! flock -w 600 9; then",
      '  echo "[frigate-bootstrap] ERROR: timed out waiting for bootstrap lock; will retry on next boot" >&2',
      "  exit 1",
      "fi",
      'if [[ -f "${STAMP}" ]]; then',
      "  flock -u 9",
      "  exec 9>&-",
      "  exit 0",
      "fi",
      "# setup.sh defaults to --hwaccel auto (enables Qualcomm Venus h264_v4l2m2m when present) and stays idempotent on retry.",
      'bash "${TMP_DIR}/examples/frigate/setup.sh" --no-camera',
      "flock -u 9",
      "exec 9>&-",
      "",
      "# Health-check Frigate HTTP readiness.",
      "FRIGATE_READY=0",
      "for _ in $(seq 1 30); do",
      '  if docker exec frigate curl -fsS --max-time 3 http://127.0.0.1:5000/api/version >/dev/null 2>&1; then',
      "    FRIGATE_READY=1",
      "    break",
      "  fi",
      "  sleep 2",
      "done",
      'if [[ "${FRIGATE_READY}" != "1" ]]; then',
      '  echo "[frigate-bootstrap] ERROR: Frigate HTTP API did not become ready within 60s" >&2',
      "  exit 1",
      "fi",
      "mkdir -p /var/lib/headless-phone",
      'touch "${STAMP}"',
      "systemctl disable frigate-bootstrap.timer 2>/dev/null || true",
      'echo "[frigate-bootstrap] completed and verified"',
    ].join("\n") + "\n";
  }

  const cameraArgs =
    f.cameraMode === "external-only"
      ? "--no-camera"
      : `--cameras ${f.cameras} --width ${f.width} --height ${f.height} --fps ${f.fps} --bitrate ${f.bitrate}`;

  return [
    "#!/usr/bin/env bash",
    "# Non-blocking first-boot bootstrap for the optional Frigate NVR example.",
    "# Pulls upstream MIT ghcr.io/blakeblackshear/frigate:stable on-device after SSH is up.",
    "set -euo pipefail",
    "",
    'STAMP="/var/lib/headless-phone/frigate-bootstrap-done"',
    'if [[ -f "${STAMP}" ]]; then exit 0; fi',
    "",
    "# Bounded wait for DNS + HTTPS reachability (max 120s) without blocking multi-user.target.",
    "READY=0",
    "for _ in $(seq 1 24); do",
    '  if curl -fsSIL --connect-timeout 5 --max-time 10 "https://github.com" >/dev/null 2>&1; then',
    "    READY=1",
    "    break",
    "  fi",
    "  sleep 5",
    "done",
    'if [[ "${READY}" != "1" ]]; then',
    '  echo "[frigate-bootstrap] network unreachable after 120s; will retry on next boot" >&2',
    "  exit 1",
    "fi",
    "",
    "# Verify required rootfs accelerators + Docker Compose exist before downloading anything.",
    "if [[ ! -x /usr/bin/tpu-ctl && ! -x /usr/local/bin/tpu-ctl && ! -x /usr/local/bin/headless-tpu.py ]]; then",
    '  echo "[frigate-bootstrap] ERROR: missing tpu-ctl in rootfs" >&2',
    "  exit 1",
    "fi",
    "if [[ ! -x /usr/bin/mfc-encode && ! -x /usr/local/bin/mfc-encode && ! -x /usr/local/bin/headless-mfc-encode.py ]]; then",
    '  echo "[frigate-bootstrap] ERROR: missing mfc-encode in rootfs" >&2',
    "  exit 1",
    "fi",
    "if ! docker compose version >/dev/null 2>&1; then",
    '  echo "[frigate-bootstrap] ERROR: docker compose plugin not available" >&2',
    "  exit 1",
    "fi",
    "",
    'TMP_DIR="$(mktemp -d /tmp/headless-frigate-src-XXXXXX)"',
    'trap \'rm -rf "${TMP_DIR}"\' EXIT',
    `ARCHIVE_URL="https://github.com/dbech/headless-phone/archive/${ref}.tar.gz"`,
    `EXPECTED_SHA256="${expectedSha}"`,
    "",
    'curl -fsSL --retry 3 --connect-timeout 10 --max-time 120 "${ARCHIVE_URL}" -o "${TMP_DIR}/repo.tar.gz"',
    'GOT_SHA256="$(sha256sum "${TMP_DIR}/repo.tar.gz" | awk \'{print $1}\')"',
    'if [[ "${GOT_SHA256}" != "${EXPECTED_SHA256}" ]]; then',
    '  echo "[frigate-bootstrap] ERROR: SHA-256 mismatch (got ${GOT_SHA256}, want ${EXPECTED_SHA256})" >&2',
    "  exit 1",
    "fi",
    "",
    'tar -xzf "${TMP_DIR}/repo.tar.gz" -C "${TMP_DIR}" --strip-components=1',
    "# Verify pinned archive's setup.sh CLI naming matches the flashed rootfs before executing it.",
    'if grep -q "/usr/local/bin/tpu-ctl" "${TMP_DIR}/examples/frigate/setup.sh" || grep -q "tpu-ctl" "${TMP_DIR}/examples/frigate/setup.sh"; then',
    '  if [[ ( ! -x /usr/bin/tpu-ctl && ! -x /usr/local/bin/tpu-ctl ) || ( ! -x /usr/bin/mfc-encode && ! -x /usr/local/bin/mfc-encode ) ]]; then',
    `    echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' requires renamed CLIs (tpu-ctl, mfc-encode) not present in this rootfs" >&2`,
    "    exit 1",
    "  fi",
    ...(f.cameraMode === "internal"
      ? [
          '  if [[ ! -x /usr/bin/camera-ctl && ! -x /usr/local/bin/camera-ctl ]]; then',
          `    echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' requires camera-ctl not present in this rootfs" >&2`,
          "    exit 1",
          "  fi",
        ]
      : []),
    'elif grep -q "/usr/local/bin/headless-tpu.py" "${TMP_DIR}/examples/frigate/setup.sh"; then',
    '  if [[ ! -x /usr/local/bin/headless-tpu.py || ! -x /usr/local/bin/headless-mfc-encode.py ]]; then',
    `    echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' requires legacy v0.2.x CLIs (headless-tpu.py, headless-mfc-encode.py) not present in this rootfs" >&2`,
    "    exit 1",
    "  fi",
    ...(f.cameraMode === "internal"
      ? [
          '  if [[ ! -x /usr/local/bin/headless-camera.py ]]; then',
          `    echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' requires /usr/local/bin/headless-camera.py not present in this rootfs" >&2`,
          "    exit 1",
          "  fi",
        ]
      : []),
    "fi",
    "# On Tensor G5 (rango / WAVE6 VPU), verify both the rootfs and pinned archive include the rango backend.",
    'if [[ -c /dev/vpu && ! -c /dev/video7 ]]; then',
    ...(f.cameraMode === "internal"
      ? [
          '  if [[ ! -x /usr/lib/headless-phone/vpu/headless-vpu-worker && ! -x /usr/local/lib/headless-vpu/headless-vpu-worker ]]; then',
          '    echo "[frigate-bootstrap] ERROR: Tensor G5 internal-camera Frigate requires headless-vpu-worker in this rootfs" >&2',
          "    exit 1",
          "  fi",
          '  if ! grep -q "headless-vpu-worker" "${TMP_DIR}/examples/frigate/setup.sh"; then',
          `    echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' predates Tensor G5 WAVE6 VPU internal-camera Frigate support" >&2`,
          "    exit 1",
          "  fi",
        ]
      : []),
    '  if [[ -c /dev/edgetpu-soc || -c /dev/buenos ]] && ! grep -q "/dev/edgetpu-soc" "${TMP_DIR}/examples/frigate/setup.sh"; then',
    `    echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' predates Tensor G5 Buenos Edge TPU Frigate support" >&2`,
    "    exit 1",
    "  fi",
    "fi",
    "# Serialize package/systemd mutations across optional bootstrap jobs with a bounded lock wait.",
    "exec 9>/run/headless-phone-bootstrap.lock",
    "if ! flock -w 600 9; then",
    '  echo "[frigate-bootstrap] ERROR: timed out waiting for bootstrap lock; will retry on next boot" >&2',
    "  exit 1",
    "fi",
    'if [[ -f "${STAMP}" ]]; then',
    "  flock -u 9",
    "  exec 9>&-",
    "  exit 0",
    "fi",
    `bash "\${TMP_DIR}/examples/frigate/setup.sh" ${cameraArgs} --power-state ${f.powerState}`,
    "flock -u 9",
    "exec 9>&-",
    "",
    "# Health-check the detector actually selected by setup.sh, optional internal camera publisher, and Frigate HTTP readiness.",
    'if [[ -f /var/lib/headless-frigate/config/config.yml ]] && grep -Eq "^[[:space:]]+type:[[:space:]]*zmq([[:space:]]|$)" /var/lib/headless-frigate/config/config.yml; then',
    "  systemctl is-active --quiet frigate-tpu.service || systemctl is-active --quiet headless-frigate-tpu.service",
    '  test -S /run/headless-frigate/zmq_detector',
    "fi",
    ...(f.cameraMode === "internal"
      ? ["systemctl is-active --quiet frigate-camera.service || systemctl is-active --quiet headless-frigate-camera.service"]
      : []),
    "FRIGATE_READY=0",
    "for _ in $(seq 1 30); do",
    '  if docker exec frigate curl -fsS --max-time 3 http://127.0.0.1:5000/api/version >/dev/null 2>&1; then',
    "    FRIGATE_READY=1",
    "    break",
    "  fi",
    "  sleep 2",
    "done",
    'if [[ "${FRIGATE_READY}" != "1" ]]; then',
    '  echo "[frigate-bootstrap] ERROR: Frigate HTTP API did not become ready within 60s" >&2',
    "  exit 1",
    "fi",
    "mkdir -p /var/lib/headless-phone",
    'touch "${STAMP}"',
    "systemctl disable frigate-bootstrap.timer 2>/dev/null || true",
    'echo "[frigate-bootstrap] completed and verified"',
  ].join("\n") + "\n";
}

function buildFrigateServiceUnit(): string {
  return [
    "[Unit]",
    "Description=Optional headless-phone Frigate NVR example first-boot setup",
    "After=network-online.target ssh.service sshd.service docker.service mount-vendor.service headless-mount-vendor.service",
    "Wants=network-online.target",
    "ConditionPathExists=!/var/lib/headless-phone/frigate-bootstrap-done",
    "",
    "[Service]",
    "Type=simple",
    "ExecStart=/usr/local/sbin/frigate-bootstrap",
    "StandardOutput=append:/var/log/frigate-bootstrap.log",
    "StandardError=inherit",
    "Restart=no",
  ].join("\n") + "\n";
}

function formatWpaSupplicantSsid(ssid: string): string {
  // Use plain double-quoted ASCII when safe; otherwise encode exact UTF-8 bytes as unquoted hex
  // so quotes, backslashes, '#', and non-ASCII characters can never break or inject wpa_supplicant.conf.
  if (/^[A-Za-z0-9 ._:@+-]+$/.test(ssid)) {
    return `"${ssid}"`;
  }
  const bytes = new TextEncoder().encode(ssid);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function buildWifiApWpaConfig(cfg: HeadlessConfig, mask: boolean): string {
  const ssid = cfg.wifiSsid.trim();
  const cc = cfg.wifiCountry.trim().toUpperCase();
  const band = WIFI_AP_BAND_CONFIG[cfg.wifiApBand];
  const lines = [
    "# Managed by headless-phone first-boot cloud-init seed (Wi-Fi Access Point mode).",
    "ctrl_interface=DIR=/run/wpa_supplicant GROUP=netdev",
    "ap_scan=2",
    "p2p_disabled=1",
  ];
  if (cc) {
    lines.push(`country=${cc}`);
  }
  if (cfg.wifiSecurity !== "open") {
    lines.push("sae_pwe=2");
  }
  lines.push("network={");
  lines.push(`    ssid=${formatWpaSupplicantSsid(ssid)}`);
  lines.push("    mode=2");
  lines.push(`    frequency=${band.frequency}`);
  if (cfg.wifiSecurity === "open") {
    lines.push("    key_mgmt=NONE");
  } else if (cfg.wifiSecurity === "wpa3") {
    lines.push("    proto=RSN");
    lines.push("    key_mgmt=SAE");
    lines.push("    pairwise=CCMP");
    lines.push("    ieee80211w=2");
    lines.push(`    psk="${mask ? "••••••••" : cfg.wifiPsk}"`);
  } else {
    lines.push("    proto=RSN");
    lines.push("    key_mgmt=WPA-PSK SAE");
    lines.push("    pairwise=CCMP");
    lines.push("    ieee80211w=1");
    lines.push(`    psk="${mask ? "••••••••" : cfg.wifiPsk}"`);
  }
  lines.push("}");
  return lines.join("\n") + "\n";
}

function buildWifiApNetworkUnit(cfg: HeadlessConfig): string {
  const parsed = parseApIpv4Cidr(cfg.wifiApIpCidr);
  if (!parsed.ok) {
    throw new Error(parsed.error);
  }
  const { cidr, poolOffset, poolSize } = parsed.value;
  const lines = [
    "# Managed by headless-phone first-boot cloud-init seed (Wi-Fi Access Point mode).",
    "[Match]",
    "Name=wlan0",
    "",
    "[Link]",
    "RequiredForOnline=no",
    "",
    "[Network]",
    `Address=${cidr}`,
    "DHCPServer=yes",
    "ConfigureWithoutCarrier=yes",
    "KeepConfiguration=static",
    "MulticastDNS=no",
    "",
    "[DHCPServer]",
  ];
  if (poolOffset !== null && poolSize !== null) {
    lines.push(`PoolOffset=${poolOffset}`);
    lines.push(`PoolSize=${poolSize}`);
  }
  lines.push("EmitDNS=no", "EmitRouter=no", "DefaultLeaseTimeSec=12h");
  return lines.join("\n") + "\n";
}

function buildWifiApServiceUnit(country: string): string {
  const cc = country.trim().toUpperCase();
  const lines = [
    "[Unit]",
    "Description=Headless-phone Wi-Fi Access Point (wlan0)",
    "After=mount-vendor.service headless-mount-vendor.service sys-subsystem-net-devices-wlan0.device systemd-networkd.service",
    "Wants=sys-subsystem-net-devices-wlan0.device systemd-networkd.service",
    "Conflicts=wpa_supplicant@wlan0.service wpa_supplicant-nl80211@wlan0.service",
    "Before=network-online.target",
    "",
    "[Service]",
    "Type=simple",
    "ExecStartPre=-/usr/sbin/rfkill unblock wifi",
  ];
  if (cc) {
    lines.push(`ExecStartPre=-/usr/sbin/iw reg set ${cc}`);
  }
  lines.push(
    `ExecStartPre=/bin/sh -c 'for _ in $(seq 1 30); do [ -d /sys/class/net/wlan0 ] && exit 0; sleep 0.5; done; echo "[headless-wifi-ap] wlan0 not found" >&2; exit 1'`,
    "ExecStartPre=-/bin/rm -f /run/wpa_supplicant/wlan0",
    "ExecStart=/usr/sbin/wpa_supplicant -c /etc/headless-phone/wifi-ap-wpa.conf -D nl80211 -i wlan0",
    "ExecReload=/bin/kill -HUP $MAINPID",
    "Restart=on-failure",
    "RestartSec=3",
    "",
    "[Install]",
    "WantedBy=multi-user.target"
  );
  return lines.join("\n") + "\n";
}

function buildFrigateTimerUnit(): string {
  return [
    "[Unit]",
    "Description=Deferred non-blocking trigger for frigate-bootstrap.service",
    "ConditionPathExists=!/var/lib/headless-phone/frigate-bootstrap-done",
    "",
    "[Timer]",
    "OnBootSec=10s",
    "AccuracySec=2s",
    "Unit=frigate-bootstrap.service",
    "",
    "[Install]",
    "WantedBy=timers.target",
  ].join("\n") + "\n";
}

function buildKismetBootstrapScript(cfg: HeadlessConfig, knownFactoryUser: string | null = null): string {
  const k = cfg.kismet;
  const ref = k.pinnedRef.trim();
  const expectedSha = k.pinnedArchiveSha256.trim().toLowerCase();
  const expectedBind = k.webAccess === "lan" ? "0.0.0.0" : "127.0.0.1";
  const setupArgs = buildKismetSetupArgs(cfg).join(" ");
  const operatorUser = resolveTargetUsername(cfg.username, knownFactoryUser);
  if (!/^[a-z_][a-z0-9_-]{0,31}$/.test(operatorUser) || operatorUser === "root" || operatorUser === "kismet") {
    throw new Error(`Invalid operator username for Kismet bootstrap: '${operatorUser}'`);
  }

  return [
    "#!/usr/bin/env bash",
    "# Non-blocking first-boot bootstrap for the optional Kismet RF Observer & WIDS example.",
    "# Installs upstream GPL-2.0 Kismet from official Debian APT on-device after SSH is up.",
    "set -euo pipefail",
    "",
    'STAMP="/var/lib/headless-phone/kismet-bootstrap-done"',
    'if [[ -f "${STAMP}" ]]; then exit 0; fi',
    "",
    "# Bounded wait for DNS + HTTPS reachability (max 120s) without blocking multi-user.target.",
    "READY=0",
    "for _ in $(seq 1 24); do",
    '  if curl -fsSIL --connect-timeout 5 --max-time 10 "https://github.com" >/dev/null 2>&1; then',
    "    READY=1",
    "    break",
    "  fi",
    "  sleep 5",
    "done",
    'if [[ "${READY}" != "1" ]]; then',
    '  echo "[kismet-bootstrap] network unreachable after 120s; will retry on next boot" >&2',
    "  exit 1",
    "fi",
    "",
    'TMP_DIR="$(mktemp -d /tmp/headless-kismet-src-XXXXXX)"',
    'KISMET_SETUP_RAN="0"',
    'KISMET_BOOTSTRAP_VERIFIED="0"',
    "cleanup_kismet_bootstrap() {",
    '  if [[ "${KISMET_SETUP_RAN}" == "1" && "${KISMET_BOOTSTRAP_VERIFIED}" != "1" ]]; then',
    k.wifiScan
      ? "    for u in kismet-companion.service kismet-wifi-scan.service kismet-gnss.service kismet.service kismet-ap.service; do"
      : "    for u in kismet-companion.service kismet-gnss.service kismet.service kismet-ap.service; do",
    '      systemctl stop "$u" 2>/dev/null || true',
    '      systemctl disable "$u" 2>/dev/null || true',
    "    done",
    "  fi",
    '  rm -rf "${TMP_DIR}" 2>/dev/null || true',
    "}",
    "trap cleanup_kismet_bootstrap EXIT",
    `ARCHIVE_URL="https://github.com/dbech/headless-phone/archive/${ref}.tar.gz"`,
    `EXPECTED_SHA256="${expectedSha}"`,
    "",
    'curl -fsSL --retry 3 --connect-timeout 10 --max-time 120 "${ARCHIVE_URL}" -o "${TMP_DIR}/repo.tar.gz"',
    'GOT_SHA256="$(sha256sum "${TMP_DIR}/repo.tar.gz" | awk \'{print $1}\')"',
    'if [[ "${GOT_SHA256}" != "${EXPECTED_SHA256}" ]]; then',
    '  echo "[kismet-bootstrap] ERROR: SHA-256 mismatch (got ${GOT_SHA256}, want ${EXPECTED_SHA256})" >&2',
    "  exit 1",
    "fi",
    "",
    'tar -xzf "${TMP_DIR}/repo.tar.gz" -C "${TMP_DIR}" --strip-components=1',
    'if [[ ! -f "${TMP_DIR}/examples/kismet/setup.sh" ]]; then',
    `  echo "[kismet-bootstrap] ERROR: pinned archive '${ref}' does not contain examples/kismet/setup.sh" >&2`,
    "  exit 1",
    "fi",
    "# Serialize APT/systemd mutations across optional bootstrap jobs with a bounded lock wait.",
    "exec 9>/run/headless-phone-bootstrap.lock",
    "if ! flock -w 600 9; then",
    '  echo "[kismet-bootstrap] ERROR: timed out waiting for bootstrap lock; will retry on next boot" >&2',
    "  exit 1",
    "fi",
    'if [[ -f "${STAMP}" ]]; then',
    "  flock -u 9",
    "  exec 9>&-",
    "  exit 0",
    "fi",
    "# Legacy v0.5.0/v0.6.0 setup.sh lacks the sudo check and calls useradd without -g; enforce both upfront.",
    "if id kismet >/dev/null 2>&1 && id -nG kismet 2>/dev/null | grep -qw sudo; then",
    `  echo "[kismet-bootstrap] ERROR: refusing to run kismet.service as sudo-privileged account 'kismet'" >&2`,
    "  exit 1",
    "fi",
    "if ! id kismet >/dev/null 2>&1 && getent group kismet >/dev/null 2>&1; then",
    "  useradd --system --home-dir /var/lib/headless-kismet --shell /usr/sbin/nologin -g kismet kismet",
    "fi",
    'KISMET_SETUP_RAN="1"',
    `HEADLESS_OPERATOR_USER=${operatorUser} bash "\${TMP_DIR}/examples/kismet/setup.sh" ${setupArgs}`,
    "# Ensure legacy pinned archives (v0.5.0/v0.6.0) also tighten .kismet and grant operator log access.",
    "if [[ -d /var/lib/headless-kismet/.kismet && ! -L /var/lib/headless-kismet/.kismet ]]; then",
    "  chmod 0700 /var/lib/headless-kismet/.kismet",
    "fi",
    `if id ${operatorUser} >/dev/null 2>&1 && getent group kismet >/dev/null 2>&1; then`,
    `  usermod -aG kismet ${operatorUser}`,
    "fi",
    "flock -u 9",
    "exec 9>&-",
    "",
    "# Health-check Kismet PID ownership of the exact bind address on port 2501, API response, and optional Wi-Fi scan submission before marking done.",
    "KISMET_READY=0",
    'KISMET_PID="0"',
    "for _ in $(seq 1 30); do",
    "  if ! systemctl is-active --quiet kismet.service; then",
    '    echo "[kismet-bootstrap] ERROR: kismet.service is not active" >&2',
    "    exit 1",
    "  fi",
    '  KISMET_PID="$(systemctl show -p MainPID --value kismet.service 2>/dev/null || echo 0)"',
    `  if [[ "\${KISMET_PID}" =~ ^[1-9][0-9]*$ ]] && python3 -c 'import sys; sys.path.insert(0, "/usr/local/lib/headless-kismet"); import kismet_config as k; sys.exit(0 if k.verify_local_listener_pid("${expectedBind}", 2501, int(sys.argv[1]), exact_bind=True) else 1)' "\${KISMET_PID}"; then`,
    '    HTTP_CODE="$(curl -sS --connect-timeout 3 --max-time 5 -o /dev/null -w \'%{http_code}\' "http://127.0.0.1:2501/system/status.json" || true)"',
    '    if [[ "${HTTP_CODE}" == "200" || "${HTTP_CODE}" == "401" ]]; then',
    "      KISMET_READY=1",
    "      break",
    "    fi",
    "  fi",
    "  sleep 2",
    "done",
    'if [[ "${KISMET_READY}" != "1" ]]; then',
    `  echo "[kismet-bootstrap] ERROR: Kismet (MainPID=\${KISMET_PID}) did not own and serve ${expectedBind}:2501 within 60s" >&2`,
    "  exit 1",
    "fi",
    ...(k.wifiScan
      ? [
          "systemctl is-active --quiet kismet-wifi-scan.service",
          'python3 /usr/local/lib/headless-kismet/kismet_config.py check-token --kismet-url http://127.0.0.1:2501 --token-file /etc/headless-kismet/scanreport.key --role scanreport --expect-pid "${KISMET_PID}" --timeout 15',
          "SCAN_OK=0",
          "for _ in $(seq 1 3); do",
          "  if python3 /usr/local/lib/headless-kismet/wifi-scan-bridge.py --iface wlan0 --kismet-url http://127.0.0.1:2501 --token-file /etc/headless-kismet/scanreport.key --once; then",
          "    SCAN_OK=1",
          "    break",
          "  fi",
          "  sleep 3",
          "done",
          'if [[ "${SCAN_OK}" != "1" ]]; then',
          '  echo "[kismet-bootstrap] ERROR: internal wlan0 scan submission to Kismet failed" >&2',
          "  exit 1",
          "fi",
          "systemctl is-active --quiet kismet-wifi-scan.service",
        ]
      : []),
    "systemctl is-active --quiet kismet.service",
    'KISMET_BOOTSTRAP_VERIFIED="1"',
    "mkdir -p /var/lib/headless-phone",
    'touch "${STAMP}"',
    "systemctl disable kismet-bootstrap.timer 2>/dev/null || true",
    'echo "[kismet-bootstrap] completed and verified"',
  ].join("\n") + "\n";
}

function buildKismetServiceUnit(): string {
  return [
    "[Unit]",
    "Description=Optional headless-phone Kismet RF Observer & WIDS example first-boot setup",
    "After=network-online.target ssh.service sshd.service mount-vendor.service headless-mount-vendor.service",
    "Wants=network-online.target",
    "ConditionPathExists=!/var/lib/headless-phone/kismet-bootstrap-done",
    "",
    "[Service]",
    "Type=simple",
    "ExecStart=/usr/local/sbin/kismet-bootstrap",
    "StandardOutput=append:/var/log/kismet-bootstrap.log",
    "StandardError=inherit",
    "Restart=no",
  ].join("\n") + "\n";
}

function buildEarlyFactoryLockCmd(username: string, forceLockFactory: boolean, instanceId: string): string {
  const instToken = bytesToHex(sha256(new TextEncoder().encode(instanceId))).slice(0, 32);
  const lockClause = forceLockFactory
    ? 'if id "$fuser" >/dev/null 2>&1; then passwd -l "$fuser" || { fail_closed; exit 1; }; fi'
    : `if [ "$fuser" != "${username}" ]; then if id "$fuser" >/dev/null 2>&1; then passwd -l "$fuser" || { fail_closed; exit 1; }; fi; fi`;
  return (
    "set -euf; " +
    "STAMP=/var/lib/headless-phone/factory-lock-instance; " +
    `[ "$(cat "$STAMP" 2>/dev/null || true)" = "${instToken}" ] && exit 0; ` +
    "fail_closed() { " +
    "install -d -m 0755 /etc/ssh/sshd_config.d; " +
    'printf "%s\\n" "# Fail-closed: factory account lock failed" "PasswordAuthentication no" ' +
    "> /etc/ssh/sshd_config.d/00-headless-factory-lock-fail.conf; " +
    "chmod 0644 /etc/ssh/sshd_config.d/00-headless-factory-lock-fail.conf; " +
    "}; " +
    `fusers="${FACTORY_USER} ${LEGACY_FACTORY_USER}"; ` +
    'if [ -r /etc/headless-phone/factory-user ]; then ' +
    'cand=$(tr -d "[:space:]" < /etc/headless-phone/factory-user); ' +
    '[ -n "$cand" ] && fusers="$cand"; ' +
    "fi; " +
    "for fuser in $fusers; do " +
    'if ! printf "%s" "$fuser" | grep -Eq "^[a-z_][a-z0-9_-]{0,31}$"; then fail_closed; exit 1; fi; ' +
    `${lockClause}; ` +
    "done; " +
    "rm -f /etc/ssh/sshd_config.d/00-headless-factory-lock-fail.conf; " +
    "install -d -m 0755 /var/lib/headless-phone; " +
    `printf "%s\\n" "${instToken}" > "$STAMP"`
  );
}

function buildKismetTimerUnit(): string {
  return [
    "[Unit]",
    "Description=Deferred non-blocking trigger for kismet-bootstrap.service",
    "ConditionPathExists=!/var/lib/headless-phone/kismet-bootstrap-done",
    "",
    "[Timer]",
    "OnBootSec=10s",
    "AccuracySec=2s",
    "Unit=kismet-bootstrap.service",
    "",
    "[Install]",
    "WantedBy=timers.target",
  ].join("\n") + "\n";
}

// GKeyFile interprets backslash escapes and strips leading whitespace.
function keyfileString(value: string): string {
  return value.replace(/\\/g, "\\\\").replace(/^ /, "\\s").replace(/ $/, "\\s");
}

function buildNetworkManagerProfile(cfg: HeadlessConfig, wifi: boolean, dns: string[], mask: boolean) {
  const ap = wifi && cfg.wifiMode === "ap";
  const id = wifi ? (ap ? "headless-wifi-ap" : "headless-wifi") : "headless-wired";
  const lines = [
    "# Managed by headless-phone first-boot cloud-init seed.",
    "",
    "[connection]",
    `id=${id}`,
    wifi ? "type=wifi" : "type=ethernet",
    ...(wifi ? ["interface-name=wlan0"] : []),
    "autoconnect=true",
    `autoconnect-priority=${ap ? 20 : wifi ? 10 : 100}`,
  ];
  if (wifi) {
    const ssid = ap ? cfg.wifiSsid.trim() : cfg.wifiSsid;
    // Match mkconfig.py's unambiguous ASCII subset. Encode other SSIDs as UTF-8 bytes.
    const encoded = /^(?=.*[A-Za-z])[A-Za-z0-9._:@+-](?:[A-Za-z0-9 ._:@+-]*[A-Za-z0-9._:@+-])?$/.test(ssid)
      ? ssid
      : Array.from(new TextEncoder().encode(ssid)).join(";") + ";";
    lines.push("", "[wifi]", ap ? "mode=ap" : "mode=infrastructure");
    if (ap) lines.push(`band=${cfg.wifiApBand === "5ghz" ? "a" : "bg"}`);
    lines.push(`ssid=${encoded}`);
    if (cfg.wifiSecurity !== "open") {
      lines.push("", "[wifi-security]");
      if (cfg.wifiSecurity === "wpa3") {
        lines.push("key-mgmt=sae", "pmf=3");
      } else {
        lines.push("key-mgmt=wpa-psk"); // Preserve device-specific PMF defaults.
        if (ap) lines.push("proto=rsn;", "pairwise=ccmp;", "group=ccmp;");
      }
      lines.push(`psk=${mask ? "••••••••" : keyfileString(cfg.wifiPsk)}`);
    }
  }
  if (!wifi) lines.push("", "[match]", "interface-name=en*;eth*;");
  lines.push("", "[ipv4]");
  if (ap) {
    const parsed = parseApIpv4Cidr(cfg.wifiApIpCidr);
    if (!parsed.ok) throw new Error(parsed.error);
    lines.push("method=shared", `address1=${parsed.value.cidr}`);
  } else if (!wifi || cfg.staticIpTarget === "wifi") {
    const gateway = cfg.gateway.trim();
    lines.push("method=manual", `address1=${cfg.staticIpCidr.trim()}${gateway ? "," + gateway : ""}`);
    if (dns.length) lines.push(`dns=${dns.join(";")};`);
  } else {
    lines.push("method=auto");
  }
  lines.push("", "[ipv6]", ap ? "method=disabled" : "method=auto");
  return {
    path: `/etc/NetworkManager/system-connections/${id}.nmconnection`,
    permissions: "0600",
    owner: "root:root",
    content: lines.join("\n") + "\n",
  };
}

function buildKdeDesktopBootstrap(preset: HeadlessConfig["kdeDesktop"], user: string) {
  const name = "kde-desktop-bootstrap";
  const stamp = `/var/lib/headless-phone/${name}-done`;
  const script = [
    "#!/bin/bash",
    "set -euo pipefail",
    `STAMP="${stamp}"`,
    '[[ ! -e "$STAMP" ]] || exit 0',
    'TMP_DIR="$(mktemp -d)"',
    "trap 'rm -rf -- \"$TMP_DIR\"' EXIT",
    `ARCHIVE_URL="https://github.com/dbech/headless-phone/archive/${preset.pinnedRef.trim()}.tar.gz"`,
    `EXPECTED_SHA256="${preset.pinnedArchiveSha256.trim().toLowerCase()}"`,
    'curl -fsSL --retry 3 --connect-timeout 10 --max-time 120 "$ARCHIVE_URL" -o "$TMP_DIR/repo.tar.gz"',
    'echo "$EXPECTED_SHA256  $TMP_DIR/repo.tar.gz" | sha256sum -c -',
    'tar -xzf "$TMP_DIR/repo.tar.gz" -C "$TMP_DIR" --strip-components=1',
    "# Serialize package-manager/systemd mutations across optional bootstrap jobs.",
    "exec 9>/run/headless-phone-bootstrap.lock",
    "if ! flock -w 600 9; then",
    '  echo "[kde-desktop-bootstrap] ERROR: timed out waiting for bootstrap lock; will retry on next boot" >&2',
    "  exit 1",
    "fi",
    'if [[ -e "$STAMP" ]]; then',
    "  flock -u 9",
    "  exec 9>&-",
    "  exit 0",
    "fi",
    `bash "\${TMP_DIR}/examples/kde-desktop/setup.sh" --user ${user} ${preset.autologin ? "--autologin" : "--no-autologin"}`,
    "install -d -m 0755 /var/lib/headless-phone",
    'touch "$STAMP"',
    "flock -u 9",
    "exec 9>&-",
  ];
  const unit = ["[Unit]", "Description=Install KDE Plasma desktop example", `ConditionPathExists=!${stamp}`];
  const service = [
    ...unit,
    "Wants=network-online.target",
    "After=network-online.target ssh.service sshd.service",
    "",
    "[Service]",
    "Type=oneshot",
    `ExecStart=/usr/local/sbin/${name}`,
  ];
  const timer = [...unit, "", "[Timer]", "OnBootSec=10s", `Unit=${name}.service`, "", "[Install]", "WantedBy=timers.target"];
  const file = (path: string, lines: string[], permissions = "0644") =>
    ({ path, owner: "root:root", permissions, content: lines.join("\n") + "\n" });
  return [
    file(`/usr/local/sbin/${name}`, script, "0755"),
    file(`/etc/systemd/system/${name}.service`, service),
    file(`/etc/systemd/system/${name}.timer`, timer),
  ];
}

function buildT3osBootstrap(preset: HeadlessConfig["t3os"], user: string) {
  const name = "t3os-bootstrap";
  const stamp = `/var/lib/headless-phone/${name}-done`;
  const ref = preset.pinnedRef.trim();
  const expectedSha = preset.pinnedArchiveSha256.trim().toLowerCase();
  const flags = [`--user`, user];
  if (!preset.includeDesktop) flags.push("--skip-desktop");
  if (!preset.enableFirewall) flags.push("--skip-firewall");
  if (!preset.installTailscale) flags.push("--skip-tailscale");
  const script = [
    "#!/usr/bin/env bash",
    "set -euo pipefail",
    `STAMP="${stamp}"`,
    'if [[ -f "${STAMP}" ]]; then exit 0; fi',
    "",
    "# Bounded wait for DNS + HTTPS reachability (max 120s) without blocking multi-user.target.",
    "READY=0",
    "for _ in $(seq 1 24); do",
    '  if curl -fsSIL --connect-timeout 5 --max-time 10 "https://github.com" >/dev/null 2>&1; then',
    "    READY=1",
    "    break",
    "  fi",
    "  sleep 5",
    "done",
    'if [[ "${READY}" != "1" ]]; then',
    '  echo "[t3os-bootstrap] network unreachable after 120s; will retry on next boot" >&2',
    "  exit 1",
    "fi",
    "",
    'TMP_DIR="$(mktemp -d /tmp/headless-t3os-src-XXXXXX)"',
    'trap \'rm -rf -- "${TMP_DIR}" 2>/dev/null || true\' EXIT',
    `ARCHIVE_URL="https://github.com/dbech/headless-phone/archive/${ref}.tar.gz"`,
    `EXPECTED_SHA256="${expectedSha}"`,
    'curl -fsSL --retry 3 --connect-timeout 10 --max-time 120 "${ARCHIVE_URL}" -o "${TMP_DIR}/repo.tar.gz"',
    'GOT_SHA256="$(sha256sum "${TMP_DIR}/repo.tar.gz" | awk \'{print $1}\')"',
    'if [[ "${GOT_SHA256}" != "${EXPECTED_SHA256}" ]]; then',
    '  echo "[t3os-bootstrap] ERROR: SHA-256 mismatch (got ${GOT_SHA256}, want ${EXPECTED_SHA256})" >&2',
    "  exit 1",
    "fi",
    'tar -xzf "${TMP_DIR}/repo.tar.gz" -C "${TMP_DIR}" --strip-components=1',
    'if [[ ! -f "${TMP_DIR}/examples/t3os/setup.sh" ]]; then',
    `  echo "[t3os-bootstrap] ERROR: pinned archive '${ref}' does not contain examples/t3os/setup.sh" >&2`,
    "  exit 1",
    "fi",
    "",
    "# Serialize package-manager/systemd mutations across optional bootstrap jobs.",
    "exec 9>/run/headless-phone-bootstrap.lock",
    "if ! flock -w 600 9; then",
    '  echo "[t3os-bootstrap] ERROR: timed out waiting for bootstrap lock; will retry on next boot" >&2',
    "  exit 1",
    "fi",
    'if [[ -f "${STAMP}" ]]; then',
    "  flock -u 9",
    "  exec 9>&-",
    "  exit 0",
    "fi",
    `bash "\${TMP_DIR}/examples/t3os/setup.sh" ${flags.join(" ")}`,
    "install -d -m 0755 /var/lib/headless-phone",
    'touch "${STAMP}"',
    `systemctl disable ${name}.timer 2>/dev/null || true`,
    "flock -u 9",
    "exec 9>&-",
  ];
  const unit = ["[Unit]", "Description=Install unofficial t3os agent-host recipe", `ConditionPathExists=!${stamp}`];
  const service = [
    ...unit,
    "Wants=network-online.target",
    "After=network-online.target ssh.service sshd.service",
    "",
    "[Service]",
    "Type=oneshot",
    `ExecStart=/usr/local/sbin/${name}`,
    "StandardOutput=append:/var/log/t3os-bootstrap.log",
    "StandardError=inherit",
  ];
  const timer = [...unit, "", "[Timer]", "OnBootSec=15s", `Unit=${name}.service`, "", "[Install]", "WantedBy=timers.target"];
  const file = (path: string, lines: string[], permissions = "0644") =>
    ({ path, owner: "root:root", permissions, content: lines.join("\n") + "\n" });
  return [
    file(`/usr/local/sbin/${name}`, script, "0755"),
    file(`/etc/systemd/system/${name}.service`, service),
    file(`/etc/systemd/system/${name}.timer`, timer),
  ];
}

export function buildNoCloudSeed(
  cfg: HeadlessConfig,
  options?: {
    instanceId?: string;
    deviceCodename?: string;
    deviceSoc?: string;
    allowedCameraIds?: string[];
    frigateSupported?: boolean;
    frigateInternalCameraSupported?: boolean;
    kismetSupported?: boolean;
    distro?: Distro;
    kdeDesktopSupported?: boolean;
    supportsChargeLimit?: boolean;
    selectedReleaseTag?: string | null;
    imageFactoryUser?: string | null;
    rootfsCliLayout?: "descriptive" | "legacy" | "mixed" | "none";
    maskSecrets?: boolean;
  }
): NoCloudSeedFiles {
  const validation = validateHeadlessConfig(cfg, {
    deviceCodename: options?.deviceCodename,
    deviceSoc: options?.deviceSoc,
    allowedCameraIds: options?.allowedCameraIds,
    frigateSupported: options?.frigateSupported,
    frigateInternalCameraSupported: options?.frigateInternalCameraSupported,
    kismetSupported: options?.kismetSupported,
    distro: options?.distro,
    kdeDesktopSupported: options?.kdeDesktopSupported,
    selectedReleaseTag: options?.selectedReleaseTag,
    imageFactoryUser: options?.imageFactoryUser,
    rootfsCliLayout: options?.rootfsCliLayout,
  });
  if (!validation.valid) {
    throw new Error(`Invalid configuration:\n- ${validation.errors.join("\n- ")}`);
  }

  const mask = Boolean(options?.maskSecrets);
  const hostname = cfg.hostname.trim();
  const timezone = cfg.timezone.trim();
  const knownFactoryUser =
    options?.imageFactoryUser?.trim() ||
    (options?.selectedReleaseTag ? expectedFactoryUserForRelease(options.selectedReleaseTag) : null);
  const username = resolveTargetUsername(cfg.username, knownFactoryUser);
  const instanceId = options?.instanceId ?? generateInstanceId();
  const sshKeys = validation.parsedSshKeys.map((k) => k.raw);
  const lockFactory =
    cfg.disablePasswordAuth && isPossibleFactoryUser(username, knownFactoryUser) && !cfg.password && cfg.lockFactoryPassword;

  // 1. meta-data
  const metaLines = [`instance-id: ${yamlScalar(instanceId)}`];
  if (hostname) {
    metaLines.push(`local-hostname: ${yamlScalar(hostname)}`);
  }
  const metaData = metaLines.join("\n") + "\n";

  // 2. user-data (#cloud-config)
  const ud: string[] = ["#cloud-config"];
  if (hostname) {
    ud.push(`hostname: ${yamlScalar(hostname)}`);
    ud.push("manage_etc_hosts: true");
  }
  if (timezone) {
    ud.push(`timezone: ${yamlScalar(timezone)}`);
  }

  ud.push(`ssh_pwauth: ${cfg.disablePasswordAuth ? "false" : "true"}`);
  ud.push("users:");
  ud.push(`  - name: ${yamlScalar(username)}`);
  const effectiveDistro: Distro = options?.distro ?? DEFAULT_DISTRO;
  const distroMeta = getDistroMetadata(effectiveDistro);
  const usesNetworkManager = distroMeta.networkBackend === "networkmanager";
  // Docker is optional on custom builds. Add its group below only when installed, like mkconfig.py.
  ud.push(`    groups: [${distroMeta.userGroups.join(", ")}]`);
  ud.push("    shell: /bin/bash");
  ud.push("    sudo: ALL=(ALL) NOPASSWD:ALL");
  ud.push(`    lock_passwd: ${lockFactory ? "true" : "false"}`);
  if (sshKeys.length > 0) {
    ud.push("    ssh_authorized_keys:");
    for (const key of sshKeys) {
      ud.push(`      - ${yamlScalar(key)}`);
    }
  }

  if (cfg.password) {
    ud.push("chpasswd:");
    ud.push("  expire: false");
    ud.push("  users:");
    ud.push(`    - name: ${yamlScalar(username)}`);
    ud.push(`      password: ${yamlScalar(mask ? "••••••••" : cfg.password)}`);
    ud.push("      type: text");
  }

  // Lock the image's actual factory account early in cloud-init bootcmd (before ssh.service starts)
  // whenever replacing the factory user, explicitly locking it, or configuring explicit credentials
  // (which protects legacy `pixel` and custom DEFAULT_USER builds too).
  const effectiveFactoryUser = knownFactoryUser ?? FACTORY_USER;
  if (
    username !== effectiveFactoryUser ||
    lockFactory ||
    Boolean(cfg.password) ||
    sshKeys.length > 0
  ) {
    ud.push("bootcmd:");
    ud.push(`  - ${yamlScalar(buildEarlyFactoryLockCmd(username, lockFactory, instanceId))}`);
  }

  // Non-deferred write_files (executed in cloud-config.service, before charge-limit.service).
  const writeFiles: Array<{ path: string; permissions: string; owner: string; content: string }> = [];
  const hasWifi = cfg.wifiEnabled && Boolean(cfg.wifiMode === "ap" ? cfg.wifiSsid.trim() : cfg.wifiSsid);
  const hasWifiClient = hasWifi && cfg.wifiMode === "client";
  const hasWifiAp = hasWifi && cfg.wifiMode === "ap";

  const { start, stop } = resolveChargeThresholds(cfg);
  if (options?.supportsChargeLimit !== false && (start !== DEFAULT_CHARGE_START || stop !== DEFAULT_CHARGE_STOP)) {
    writeFiles.push({
      path: "/etc/headless-phone/charge-limit.conf",
      permissions: "0644",
      owner: "root:root",
      content: `CHARGE_START=${start}\nCHARGE_STOP=${stop}\n`,
    });
  }

  const nmProfiles: string[] = [];
  const country = hasWifi ? cfg.wifiCountry.trim().toUpperCase() : "";
  if (usesNetworkManager) {
    if (cfg.staticIpTarget === "wired") {
      writeFiles.push(buildNetworkManagerProfile(cfg, false, validation.parsedDns, mask));
      nmProfiles.push("headless-wired");
    }
    if (hasWifi) {
      writeFiles.push(buildNetworkManagerProfile(cfg, true, validation.parsedDns, mask));
      nmProfiles.push(hasWifiAp ? "headless-wifi-ap" : "headless-wifi");
    }
    if (country) {
      writeFiles.push({
        path: "/etc/modprobe.d/90-headless-regdom.conf",
        owner: "root:root",
        permissions: "0644",
        content: `options cfg80211 ieee80211_regdom=${country}\n`,
      });
    }
  } else if (hasWifiAp) {
    writeFiles.push({
      path: "/etc/headless-phone/wifi-ap-wpa.conf",
      permissions: "0600",
      owner: "root:root",
      content: buildWifiApWpaConfig(cfg, mask),
    });
    writeFiles.push({
      path: "/etc/systemd/network/05-headless-wifi-ap.network",
      permissions: "0644",
      owner: "root:root",
      content: buildWifiApNetworkUnit(cfg),
    });
    writeFiles.push({
      path: "/etc/systemd/system/headless-wifi-ap.service",
      permissions: "0644",
      owner: "root:root",
      content: buildWifiApServiceUnit(cfg.wifiCountry),
    });
  }

  if (cfg.frigate.enabled) {
    writeFiles.push({
      path: "/usr/local/sbin/frigate-bootstrap",
      permissions: "0755",
      owner: "root:root",
      content: buildFrigateBootstrapScript(cfg, options?.deviceSoc),
    });
    writeFiles.push({
      path: "/etc/systemd/system/frigate-bootstrap.service",
      permissions: "0644",
      owner: "root:root",
      content: buildFrigateServiceUnit(),
    });
    writeFiles.push({
      path: "/etc/systemd/system/frigate-bootstrap.timer",
      permissions: "0644",
      owner: "root:root",
      content: buildFrigateTimerUnit(),
    });
  }

  if (cfg.kismet.enabled) {
    writeFiles.push({
      path: "/usr/local/sbin/kismet-bootstrap",
      permissions: "0755",
      owner: "root:root",
      content: buildKismetBootstrapScript(cfg, knownFactoryUser),
    });
    writeFiles.push({
      path: "/etc/systemd/system/kismet-bootstrap.service",
      permissions: "0644",
      owner: "root:root",
      content: buildKismetServiceUnit(),
    });
    writeFiles.push({
      path: "/etc/systemd/system/kismet-bootstrap.timer",
      permissions: "0644",
      owner: "root:root",
      content: buildKismetTimerUnit(),
    });
  }

  if (cfg.kdeDesktop.enabled) writeFiles.push(...buildKdeDesktopBootstrap(cfg.kdeDesktop, username));
  if (cfg.t3os.enabled) writeFiles.push(...buildT3osBootstrap(cfg.t3os, username));

  if (writeFiles.length > 0) {
    ud.push("write_files:");
    for (const wf of writeFiles) {
      ud.push(`  - path: ${yamlScalar(wf.path)}`);
      ud.push(`    permissions: ${yamlScalar(wf.permissions)}`);
      ud.push(`    owner: ${yamlScalar(wf.owner)}`);
      ud.push("    defer: false");
      ud.push("    content: |");
      ud.push(indentBlock(wf.content.replace(/\n$/, ""), 6));
    }
  }

  const groups = distroMeta.optionalGroups.join(" ");
  const runcmd: string[] = [];
  if (groups) {
    runcmd.push(`for g in ${groups}; do if getent group "$g" >/dev/null; then usermod -aG "$g" ${username}; fi; done`);
  }
  if (usesNetworkManager) {
    if (hasWifi) runcmd.push("rfkill unblock wifi 2>/dev/null || true");
    if (country) runcmd.push(`iw reg set ${country} 2>/dev/null || true`);
    if (nmProfiles.length) {
      runcmd.push("nmcli connection reload 2>/dev/null || true");
      for (const name of nmProfiles) runcmd.push(`nmcli --wait 0 connection up id ${name} 2>/dev/null || true`);
    }
  } else if (hasWifiAp) {
    runcmd.push(
      "systemctl daemon-reload && (networkctl reload 2>/dev/null || true) && (networkctl reconfigure wlan0 2>/dev/null || true) && systemctl enable --now --no-block headless-wifi-ap.service"
    );
  }
  if (distroMeta.sshService !== "ssh.service") {
    runcmd.push(
      `systemctl try-reload-or-restart ${distroMeta.sshService} 2>/dev/null || systemctl try-reload-or-restart ssh.service 2>/dev/null || true`
    );
  }
  const enabledTimers: string[] = [];
  if (cfg.frigate.enabled) enabledTimers.push("frigate-bootstrap.timer");
  if (cfg.kismet.enabled) enabledTimers.push("kismet-bootstrap.timer");
  if (cfg.kdeDesktop.enabled) enabledTimers.push("kde-desktop-bootstrap.timer");
  if (cfg.t3os.enabled) enabledTimers.push("t3os-bootstrap.timer");
  if (enabledTimers.length > 0) {
    runcmd.push(`systemctl daemon-reload && systemctl enable --now --no-block ${enabledTimers.join(" ")}`);
  }

  if (runcmd.length > 0) {
    ud.push("runcmd:");
    for (const cmd of runcmd) {
      ud.push(`  - ${yamlScalar(cmd)}`);
    }
  }

  const files: NoCloudSeedFiles = {
    "meta-data": metaData,
    "user-data": ud.join("\n") + "\n",
  };

  // 3. Optional network-config (Netplan v2 -> systemd-networkd + wpa_supplicant).
  // In Wi-Fi AP mode we still emit explicit ethernets: stanzas (without wifis: wlan0:)
  // so cloud-init never falls back to generating an auto-DHCP profile on wlan0/dummy0.
  const hasStatic = cfg.staticIpTarget !== "none" && Boolean(cfg.staticIpCidr.trim());

  if (usesNetworkManager) {
    // Stop cloud-init from creating a competing auto-DHCP connection.
    if (nmProfiles.length) files["network-config"] = "config: disabled\n";
  } else if (hasWifiClient || hasWifiAp || hasStatic) {
    const nc: string[] = ["version: 2", "renderer: networkd", "ethernets:"];
    const wiredStanzas: Array<{ name: string; pattern: "en*" | "eth*" }> = [
      { name: "wired-en", pattern: "en*" },
      { name: "wired-eth", pattern: "eth*" },
    ];

    for (const stanza of wiredStanzas) {
      const applyStaticHere = hasStatic && cfg.staticIpTarget === "wired" && cfg.wiredMatchGlob === stanza.pattern;
      nc.push(`  ${stanza.name}:`);
      nc.push("    match:");
      nc.push(`      name: ${yamlScalar(stanza.pattern)}`);
      nc.push("    optional: true");
      if (applyStaticHere) {
        nc.push("    dhcp4: false");
        nc.push(`    addresses: [${yamlScalar(cfg.staticIpCidr.trim())}]`);
        if (cfg.gateway.trim()) {
          nc.push("    routes:");
          nc.push("      - to: default");
          nc.push(`        via: ${yamlScalar(cfg.gateway.trim())}`);
          nc.push("        metric: 100");
        }
        if (validation.parsedDns.length > 0) {
          nc.push("    nameservers:");
          nc.push(
            "      addresses: [" + validation.parsedDns.map((d) => yamlScalar(d)).join(", ") + "]"
          );
        }
      } else {
        nc.push("    dhcp4: true");
        nc.push("    dhcp4-overrides:");
        nc.push("      route-metric: 100");
      }
    }

    if (hasWifiClient) {
      const ssid = cfg.wifiSsid;
      const cc = cfg.wifiCountry.trim().toUpperCase();
      const staticWifi = hasStatic && cfg.staticIpTarget === "wifi";

      nc.push("wifis:");
      nc.push("  wlan0:");
      if (cc) {
        nc.push(`    regulatory-domain: ${yamlScalar(cc)}`);
      }
      nc.push("    optional: true");
      if (staticWifi) {
        nc.push("    dhcp4: false");
        nc.push(`    addresses: [${yamlScalar(cfg.staticIpCidr.trim())}]`);
        if (cfg.gateway.trim()) {
          nc.push("    routes:");
          nc.push("      - to: default");
          nc.push(`        via: ${yamlScalar(cfg.gateway.trim())}`);
          nc.push("        metric: 600");
        }
        if (validation.parsedDns.length > 0) {
          nc.push("    nameservers:");
          nc.push(
            "      addresses: [" + validation.parsedDns.map((d) => yamlScalar(d)).join(", ") + "]"
          );
        }
      } else {
        nc.push("    dhcp4: true");
        nc.push("    dhcp4-overrides:");
        nc.push("      route-metric: 600");
      }

      nc.push("    access-points:");
      nc.push(`      ${yamlScalar(ssid)}:`);
      if (cfg.wifiSecurity === "open") {
        nc.push("        {}");
      } else if (cfg.wifiSecurity === "wpa3") {
        nc.push("        auth:");
        nc.push('          key-management: "sae"');
        nc.push(`          password: ${yamlScalar(mask ? "••••••••" : cfg.wifiPsk)}`);
      } else {
        nc.push(`        password: ${yamlScalar(mask ? "••••••••" : cfg.wifiPsk)}`);
      }
    }

    files["network-config"] = nc.join("\n") + "\n";
  }

  return files;
}
