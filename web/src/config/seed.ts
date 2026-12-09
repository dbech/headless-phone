/**
 * Cloud-init NoCloud seed generator matching tools/mkconfig.py semantics plus
 * timezone, Wi-Fi regulatory-domain / WPA3 SAE, numeric charge-limit.conf, and
 * capability-gated non-blocking Frigate NVR first-boot bootstrap.
 */

import {
  DEFAULT_CHARGE_START,
  DEFAULT_CHARGE_STOP,
  FACTORY_USER,
  resolveChargeThresholds,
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

function buildFrigateBootstrapScript(cfg: HeadlessConfig): string {
  const f = cfg.frigate;
  const ref = f.pinnedRef.trim();
  const expectedSha = f.pinnedArchiveSha256.trim().toLowerCase();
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
    "if [[ ! -x /usr/local/bin/tpu-ctl && ! -x /usr/local/bin/headless-tpu.py ]]; then",
    '  echo "[frigate-bootstrap] ERROR: missing tpu-ctl in rootfs" >&2',
    "  exit 1",
    "fi",
    "if [[ ! -x /usr/local/bin/mfc-encode && ! -x /usr/local/bin/headless-mfc-encode.py ]]; then",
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
    'if grep -q "/usr/local/bin/tpu-ctl" "${TMP_DIR}/examples/frigate/setup.sh"; then',
    '  if [[ ! -x /usr/local/bin/tpu-ctl || ! -x /usr/local/bin/mfc-encode ]]; then',
    `    echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' requires renamed CLIs (tpu-ctl, mfc-encode) not present in this rootfs" >&2`,
    "    exit 1",
    "  fi",
    ...(f.cameraMode === "internal"
      ? [
          '  if [[ ! -x /usr/local/bin/camera-ctl ]]; then',
          `    echo "[frigate-bootstrap] ERROR: pinned archive '${ref}' requires /usr/local/bin/camera-ctl not present in this rootfs" >&2`,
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
          '  if [[ ! -x /usr/local/lib/headless-vpu/headless-vpu-worker ]]; then',
          '    echo "[frigate-bootstrap] ERROR: Tensor G5 internal-camera Frigate requires /usr/local/lib/headless-vpu/headless-vpu-worker in this rootfs" >&2',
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
    `bash "\${TMP_DIR}/examples/frigate/setup.sh" ${cameraArgs} --power-state ${f.powerState}`,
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
    "After=network-online.target ssh.service docker.service mount-vendor.service headless-mount-vendor.service",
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

export function buildNoCloudSeed(
  cfg: HeadlessConfig,
  options?: {
    instanceId?: string;
    deviceSoc?: string;
    allowedCameraIds?: string[];
    frigateSupported?: boolean;
    frigateInternalCameraSupported?: boolean;
    supportsChargeLimit?: boolean;
    selectedReleaseTag?: string | null;
    rootfsCliLayout?: "descriptive" | "legacy" | "mixed" | "none";
    maskSecrets?: boolean;
  }
): NoCloudSeedFiles {
  const validation = validateHeadlessConfig(cfg, {
    deviceSoc: options?.deviceSoc,
    allowedCameraIds: options?.allowedCameraIds,
    frigateSupported: options?.frigateSupported,
    frigateInternalCameraSupported: options?.frigateInternalCameraSupported,
    selectedReleaseTag: options?.selectedReleaseTag,
    rootfsCliLayout: options?.rootfsCliLayout,
  });
  if (!validation.valid) {
    throw new Error(`Invalid configuration:\n- ${validation.errors.join("\n- ")}`);
  }

  const mask = Boolean(options?.maskSecrets);
  const hostname = cfg.hostname.trim();
  const timezone = cfg.timezone.trim();
  const username = cfg.username.trim() || FACTORY_USER;
  const instanceId = options?.instanceId ?? generateInstanceId();
  const sshKeys = validation.parsedSshKeys.map((k) => k.raw);
  const lockFactory =
    cfg.disablePasswordAuth && username === FACTORY_USER && !cfg.password && cfg.lockFactoryPassword;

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
  ud.push("    groups: [sudo, dialout, plugdev]");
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

  // Non-deferred write_files (executed in cloud-config.service, before charge-limit.service).
  const writeFiles: Array<{ path: string; permissions: string; owner: string; content: string }> = [];
  const { start, stop } = resolveChargeThresholds(cfg);
  if (options?.supportsChargeLimit !== false && (start !== DEFAULT_CHARGE_START || stop !== DEFAULT_CHARGE_STOP)) {
    writeFiles.push({
      path: "/etc/headless-phone/charge-limit.conf",
      permissions: "0644",
      owner: "root:root",
      content: `CHARGE_START=${start}\nCHARGE_STOP=${stop}\n`,
    });
  }

  if (cfg.frigate.enabled) {
    writeFiles.push({
      path: "/usr/local/sbin/frigate-bootstrap",
      permissions: "0755",
      owner: "root:root",
      content: buildFrigateBootstrapScript(cfg),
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

  const runcmd: string[] = [
    `for g in docker kvm audio video render; do if getent group "$g" >/dev/null; then usermod -aG "$g" ${username}; fi; done`,
  ];
  if (username !== FACTORY_USER || lockFactory) {
    runcmd.push(`passwd -l ${FACTORY_USER}`);
  }
  if (cfg.frigate.enabled) {
    runcmd.push(
      "systemctl daemon-reload && systemctl enable --now --no-block frigate-bootstrap.timer"
    );
  }

  ud.push("runcmd:");
  for (const cmd of runcmd) {
    ud.push(`  - ${yamlScalar(cmd)}`);
  }

  const files: NoCloudSeedFiles = {
    "meta-data": metaData,
    "user-data": ud.join("\n") + "\n",
  };

  // 3. Optional network-config (Netplan v2 -> systemd-networkd + wpa_supplicant).
  const hasWifi = cfg.wifiEnabled && Boolean(cfg.wifiSsid.trim());
  const hasStatic = cfg.staticIpTarget !== "none" && Boolean(cfg.staticIpCidr.trim());

  if (hasWifi || hasStatic) {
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

    if (hasWifi) {
      const ssid = cfg.wifiSsid.trim();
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
