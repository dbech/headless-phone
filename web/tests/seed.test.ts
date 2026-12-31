import { spawnSync } from "node:child_process";
import { describe, expect, it } from "vitest";
import {
  buildFlashPyCliCommands,
  buildFlashPyNodeYaml,
  buildKismetPostBootCommand,
  getNodeYamlUnsupportedSettings,
} from "../src/config/cli-export";
import {
  createDefaultConfig,
  expectedFrigateCliLayoutForRef,
  isKnownKismetIncompatibleRef,
  supportsFlameFrigateForRef,
  validateHeadlessConfig,
} from "../src/config/schema";
import { buildNoCloudSeed } from "../src/config/seed";
import { validateSshPublicKey } from "../src/config/ssh-key";
import { getDeviceProfile, supportsFrigateInternalCamera, supportsFrigatePreset } from "../src/types/devices";

/**
 * Pure-Node parser for the cloud-init `write_files:` block emitted by buildNoCloudSeed(),
 * avoiding any external PyYAML runtime dependency in the web test suite.
 */
function extractWriteFiles(userData: string): Map<string, string> {
  const lines = userData.replace(/\r\n/g, "\n").split("\n");
  const out = new Map<string, string>();
  let inWriteFiles = false;
  let currentPath: string | null = null;
  let inContent = false;
  let buf: string[] = [];

  const flush = () => {
    if (currentPath !== null) {
      out.set(currentPath, buf.join("\n") + "\n");
    }
    currentPath = null;
    inContent = false;
    buf = [];
  };

  for (const line of lines) {
    if (!inWriteFiles) {
      if (line === "write_files:") inWriteFiles = true;
      continue;
    }
    if (line.length > 0 && !line.startsWith(" ")) {
      flush();
      break;
    }
    const pathMatch = /^  - path: ("(?:[^"\\]|\\.)*")$/.exec(line);
    if (pathMatch) {
      flush();
      currentPath = JSON.parse(pathMatch[1]!) as string;
      continue;
    }
    if (currentPath !== null && line === "    content: |") {
      inContent = true;
      continue;
    }
    if (inContent) {
      if (line === "") {
        buf.push("");
      } else if (line.startsWith("      ")) {
        buf.push(line.slice(6));
      } else {
        inContent = false;
      }
    }
  }
  flush();
  return out;
}

// Synthesize a structurally valid RFC 4253 ssh-ed25519 wire blob:
// uint32(11) + "ssh-ed25519" + uint32(32) + 32 bytes key material
function makeValidEd25519Key(comment = "test@host"): string {
  const typeBytes = new TextEncoder().encode("ssh-ed25519");
  const keyBytes = new Uint8Array(32).fill(0x42);
  const total = 4 + typeBytes.byteLength + 4 + keyBytes.byteLength;
  const buf = new Uint8Array(total);
  const view = new DataView(buf.buffer);
  view.setUint32(0, typeBytes.byteLength, false);
  buf.set(typeBytes, 4);
  view.setUint32(4 + typeBytes.byteLength, keyBytes.byteLength, false);
  buf.set(keyBytes, 8 + typeBytes.byteLength);
  const b64 = Buffer.from(buf).toString("base64");
  return `ssh-ed25519 ${b64} ${comment}`;
}

const VALID_ED25519 = makeValidEd25519Key();

describe("Arch first boot", () => {
  const nm = "/etc/NetworkManager/system-connections/";
  const client = {
    ...createDefaultConfig(), customize: true, wifiEnabled: true, wifiSsid: "Test network", wifiPsk: "x".repeat(12),
  };
  const arch = { distro: "arch" } as const;

  it("blocks WPA3-only clients on xun by codename or SoC without blocking hotspots or other boards", () => {
    const cfg = { ...client, wifiSecurity: "wpa3" as const };
    for (const device of [{ deviceCodename: "xun" }, { deviceSoc: "SM6225" }]) {
      for (const distro of ["debian", "arch"] as const) {
        const options = { ...device, distro };
        expect(() => buildNoCloudSeed(cfg, options)).toThrow(/WCN3990.*802\.11w.*WPA3-only.*transition or Open/);
        expect(validateHeadlessConfig({ ...cfg, wifiMode: "ap" }, options).valid).toBe(true);
        expect(validateHeadlessConfig(client, options).valid).toBe(true);
        expect(validateHeadlessConfig({ ...cfg, wifiSecurity: "open" }, options).valid).toBe(true);
      }
    }
    expect(validateHeadlessConfig(cfg, { deviceSoc: "gs101" }).valid).toBe(true);
  });

  it("requires a usable local Plasma login unless autologin is enabled", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.sshKeysText = VALID_ED25519;
    cfg.kdeDesktop = { enabled: true, autologin: false, pinnedRef: "v1.0.0", pinnedArchiveSha256: "a".repeat(64) };
    const options = { ...arch, kdeDesktopSupported: true, imageFactoryUser: "admin" };
    expect(validateHeadlessConfig(cfg, options).valid).toBe(true);
    expect(() => buildNoCloudSeed({ ...cfg, password: "   " }, options)).toThrow(/local password/);
    expect(validateHeadlessConfig({ ...cfg, disablePasswordAuth: true, lockFactoryPassword: false }, options).valid).toBe(true);
    expect(() => buildNoCloudSeed({ ...cfg, disablePasswordAuth: true }, options)).toThrow(/local password.*KDE Plasma/);
    expect(() => buildNoCloudSeed(cfg, { ...options, imageFactoryUser: null })).toThrow(/local password/);
    cfg.username = "operator";
    expect(() => buildNoCloudSeed(cfg, options)).toThrow(/local password/);
    expect(() => buildNoCloudSeed({ ...cfg, password: "   " }, options)).toThrow(/local password/);
    cfg.kdeDesktop.autologin = true;
    expect(validateHeadlessConfig(cfg, options).valid).toBe(true);
  });

  it("writes only private NetworkManager keyfiles, preserves PMF defaults and masks secrets", () => {
    const seed = buildNoCloudSeed(client, arch);
    const data = seed["user-data"];
    expect(seed["network-config"]).toBe("config: disabled\n");
    expect(data).toContain("groups: [wheel, dialout, plugdev, kvm, audio, video, render, input]");
    expect(data).toContain("for g in wheel dialout plugdev docker kvm audio video render input");
    expect(data).toContain("nmcli connection reload 2>/dev/null || true");
    expect(data).toContain("nmcli --wait 0 connection up id headless-wifi");
    expect(data).toMatch(/sshd\.service.*ssh\.service/);
    expect(data).toContain('headless-wifi.nmconnection"\n    permissions: "0600"');
    const wifi = extractWriteFiles(data).get(nm + "headless-wifi.nmconnection")!;
    expect(wifi).toContain("id=headless-wifi\ntype=wifi\ninterface-name=wlan0\nautoconnect=true\nautoconnect-priority=10");
    expect(wifi).toContain("mode=infrastructure\nssid=Test network");
    expect(wifi).toContain("[wifi-security]\nkey-mgmt=wpa-psk\npsk=" + client.wifiPsk);
    expect(wifi).not.toContain("pmf=");
    expect(wifi).toContain("[ipv4]\nmethod=auto\n\n[ipv6]\nmethod=auto");
    expect(buildNoCloudSeed(client, { ...arch, maskSecrets: true })["user-data"]).not.toContain(client.wifiPsk);
    const sae = buildNoCloudSeed({
      ...client, wifiSsid: "é", wifiSecurity: "wpa3", staticIpTarget: "wifi", staticIpCidr: "192.0.2.2/24",
    }, arch)["user-data"];
    expect(sae).toContain("ssid=195;169;");
    expect(sae).toMatch(/key-mgmt=sae\s+pmf=3/);
    expect(sae).toMatch(/method=manual\s+address1=192\.0\.2\.2\/24/);
    const padded = { ...client, wifiSsid: " Lab " };
    expect(extractWriteFiles(buildNoCloudSeed(padded, arch)["user-data"]).get(nm + "headless-wifi.nmconnection"))
      .toContain("ssid=32;76;97;98;32;");
    expect(buildFlashPyNodeYaml(padded, arch)).toContain('wifi_ssid: " Lab "');
    expect(buildNoCloudSeed({ ...client, wifiSecurity: "open" }, arch)["user-data"]).not.toContain("wifi-security");
    expect(buildNoCloudSeed({ ...client, wifiEnabled: false }, arch)["user-data"]).not.toContain("nmcli");
  });

  it("separates the shared Wi-Fi AP from static wired Ethernet and exports Arch CLI paths", () => {
    const cfg = {
      ...client, wifiMode: "ap" as const, wifiApIpCidr: "192.0.2.1/24", staticIpTarget: "wired" as const,
      staticIpCidr: "198.51.100.2/24", gateway: "198.51.100.1", dnsServers: "203.0.113.1",
    };
    const data = buildNoCloudSeed(cfg, arch)["user-data"];
    const files = extractWriteFiles(data);
    expect(files.size).toBe(2);
    expect(data).not.toMatch(/networkd|headless-wifi-ap\.service|\.network"|wpa_supplicant/);
    const ap = files.get(nm + "headless-wifi-ap.nmconnection")!;
    expect(ap).toContain("mode=ap\nband=bg");
    expect(ap).toContain("method=shared\naddress1=192.0.2.1/24\n\n[ipv6]\nmethod=disabled");
    const wired = files.get(nm + "headless-wired.nmconnection")!;
    expect(wired).toContain("autoconnect-priority=100");
    expect(wired).toContain("interface-name=en*;eth*;");
    expect(wired).toContain("method=manual\naddress1=198.51.100.2/24,198.51.100.1\ndns=203.0.113.1;");
    expect(buildNoCloudSeed({ ...cfg, wifiApBand: "5ghz", wifiCountry: "AU" }, arch)["user-data"]).toContain("band=a");
    expect(buildFlashPyNodeYaml(cfg, arch)).toContain("distro: arch");
    const commands = buildFlashPyCliCommands({ ...arch, device: "xun", slot: "b", customize: true, includeUserdata: true });
    expect(commands).toContain("--distro arch");
    const bootOnly = buildFlashPyCliCommands({ ...arch, device: "xun", slot: "b", customize: false, includeUserdata: false });
    expect(bootOnly).not.toContain("--distro");
    expect(commands).toContain("headless-phone-boot-xun.tar.zst");
    expect(commands).toContain("simg2img userdata-xun-arch.simg rootfs-xun-arch.ext4");
  });

  it("gates Plasma on the OS, device and pin, and verifies the archive before running setup", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.username = "operator";
    cfg.sshKeysText = VALID_ED25519;
    cfg.password = "fixture";
    cfg.kdeDesktop.enabled = true;
    const allowed = { ...arch, kdeDesktopSupported: true };
    expect(() => buildNoCloudSeed(cfg, allowed)).toThrow(/pinned release/);
    cfg.kdeDesktop.pinnedRef = "a".repeat(40);
    expect(() => buildNoCloudSeed(cfg, allowed)).toThrow(/verified SHA-256/);
    cfg.kdeDesktop.pinnedArchiveSha256 = "b".repeat(64);
    expect(() => buildNoCloudSeed(cfg, arch)).toThrow(/desktop support/);
    expect(() => buildNoCloudSeed(cfg, { ...allowed, distro: "debian" })).toThrow(/Arch Linux ARM/);
    for (const autologin of [false, true]) {
      cfg.kdeDesktop.autologin = autologin;
      const data = buildNoCloudSeed(cfg, allowed)["user-data"];
      const files = extractWriteFiles(data);
      const script = files.get("/usr/local/sbin/kde-desktop-bootstrap")!;
      expect(script).toContain(cfg.kdeDesktop.pinnedArchiveSha256);
      expect(script).toContain("sha256sum -c -");
      expect(script.indexOf("sha256sum")).toBeLessThan(script.indexOf("tar -xzf"));
      expect(script).toContain('bash "${TMP_DIR}/examples/kde-desktop/setup.sh" --user operator ' +
        (autologin ? "--autologin" : "--no-autologin"));
      expect(script.indexOf('touch "$STAMP"')).toBeGreaterThan(script.indexOf("setup.sh"));
      // BUG233: KDE bootstrap waits up to 120s for DNS/HTTPS reachability and serializes via flock
      const setupInvoke = 'bash "${TMP_DIR}/examples/kde-desktop/setup.sh"';
      expect(script).toContain("https://github.com");
      expect(script.indexOf("flock -w 600 9")).toBeGreaterThan(script.indexOf("sha256sum -c -"));
      expect(script.indexOf("flock -w 600 9")).toBeLessThan(script.indexOf(setupInvoke));
      expect(script.lastIndexOf("flock -u 9")).toBeGreaterThan(script.indexOf(setupInvoke));
      expect(script).toContain("systemctl disable kde-desktop-bootstrap.timer");
      if (process.platform !== "win32") {
        expect(spawnSync("bash", ["-n"], { input: script }).status).toBe(0);
      }
      expect(files.get("/etc/systemd/system/kde-desktop-bootstrap.service")).toContain("ssh.service sshd.service");
      expect(files.get("/etc/systemd/system/kde-desktop-bootstrap.timer")).toContain("!/var/lib/headless-phone/kde-desktop-bootstrap-done");
      expect(data).toContain("enable --now --no-block kde-desktop-bootstrap.timer");
    }
  });
});

describe("SSH key wire-format validation", () => {
  it("accepts a structurally valid ssh-ed25519 key", () => {
    const res = validateSshPublicKey(VALID_ED25519);
    expect(res.ok).toBe(true);
    if (res.ok) {
      expect(res.key.keyType).toBe("ssh-ed25519");
      expect(res.key.comment).toBe("test@host");
    }
  });

  it("rejects mismatched wire key-type inside Base64 payload", () => {
    // Declare ssh-rsa but supply an ssh-ed25519 wire blob
    const b64 = VALID_ED25519.split(" ")[1]!;
    const res = validateSshPublicKey(`ssh-rsa ${b64} bad@host`);
    expect(res.ok).toBe(false);
    if (!res.ok) {
      expect(res.error).toContain("mismatch");
    }
  });

  it("rejects random garbage Base64 that passes naive regexes", () => {
    const fakeB64 = Buffer.from("not-a-valid-ssh-key-payload-at-all").toString("base64");
    const res = validateSshPublicKey(`ssh-ed25519 ${fakeB64} fake@host`);
    expect(res.ok).toBe(false);
  });

  it("validates ECDSA curve identifier and SEC1 uncompressed 0x04 point length strictly", () => {
    const buildEcdsa = (type: string, curve: string, pointFirstByte: number, pointLen: number) => {
      const t = new TextEncoder().encode(type);
      const c = new TextEncoder().encode(curve);
      const p = new Uint8Array(pointLen).fill(0x11);
      p[0] = pointFirstByte;
      const buf = new Uint8Array(4 + t.length + 4 + c.length + 4 + p.length);
      const v = new DataView(buf.buffer);
      let off = 0;
      v.setUint32(off, t.length, false); off += 4; buf.set(t, off); off += t.length;
      v.setUint32(off, c.length, false); off += 4; buf.set(c, off); off += c.length;
      v.setUint32(off, p.length, false); off += 4; buf.set(p, off);
      return `${type} ${Buffer.from(buf).toString("base64")} ecdsa@host`;
    };
    expect(validateSshPublicKey(buildEcdsa("ecdsa-sha2-nistp256", "nistp256", 0x04, 65)).ok).toBe(true);
    expect(validateSshPublicKey(buildEcdsa("ecdsa-sha2-nistp256", "nistp384", 0x04, 65)).ok).toBe(false);
    expect(validateSshPublicKey(buildEcdsa("ecdsa-sha2-nistp256", "nistp256", 0x02, 65)).ok).toBe(false);
    expect(validateSshPublicKey(buildEcdsa("ecdsa-sha2-nistp256", "nistp256", 0x04, 64)).ok).toBe(false);
  });
});

describe("cloud-init NoCloud seed generation (tools/mkconfig.py parity + extensions)", () => {
  it("keeps ssh_pwauth: true by default and omits network-config when no network overrides set", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.hostname = "raven-lab";
    cfg.timezone = "Australia/Perth";

    const seed = buildNoCloudSeed(cfg, { instanceId: "headless-test01" });
    expect(seed["meta-data"]).toContain('instance-id: "headless-test01"');
    expect(seed["meta-data"]).toContain('local-hostname: "raven-lab"');
    expect(seed["user-data"]).toContain("ssh_pwauth: true");
    expect(seed["user-data"]).toContain('hostname: "raven-lab"');
    expect(seed["user-data"]).toContain('timezone: "Australia/Perth"');
    expect(seed["network-config"]).toBeUndefined();
  });

  it("rejects disablePasswordAuth without a decoded-valid SSH key", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.disablePasswordAuth = true;
    const v = validateHeadlessConfig(cfg);
    expect(v.valid).toBe(false);
    expect(() => buildNoCloudSeed(cfg)).toThrow(/SSH public key/i);
  });

  it("rejects username root because sshd enforces PermitRootLogin no", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.username = "root";
    cfg.sshKeysText = VALID_ED25519;
    const v = validateHeadlessConfig(cfg);
    expect(v.valid).toBe(false);
    expect(v.errors.some((e) => e.includes("PermitRootLogin no"))).toBe(true);
  });

  it("prevents account lockout when changing username away from factory user without credentials", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.username = "ops";
    cfg.password = "";
    cfg.sshKeysText = "";
    const v = validateHeadlessConfig(cfg);
    expect(v.valid).toBe(false);
    expect(v.errors.some((e) => e.includes("locks the default 'admin' account"))).toBe(true);

    // Explicit `pixel` without credentials on an unresolved/local image must also be rejected (prevents locking admin on v0.7.0+)
    const localPixelCfg = createDefaultConfig();
    localPixelCfg.customize = true;
    localPixelCfg.username = "pixel";
    expect(validateHeadlessConfig(localPixelCfg).valid).toBe(false);

    // Blank username on a legacy <= v0.6.0 release inherits `pixel` cleanly (hostname-only works without lockout)
    const legacyBlankCfg = createDefaultConfig();
    legacyBlankCfg.customize = true;
    legacyBlankCfg.hostname = "pdx223-node1";
    expect(validateHeadlessConfig(legacyBlankCfg, { selectedReleaseTag: "v0.6.0" }).valid).toBe(true);
    const legacyBlankSeed = buildNoCloudSeed(legacyBlankCfg, {
      selectedReleaseTag: "v0.6.0",
      instanceId: "headless-leg00",
    });
    expect(legacyBlankSeed["user-data"]).toContain('name: "pixel"');
    expect(buildFlashPyNodeYaml(legacyBlankCfg, { selectedReleaseTag: "v0.6.0" })).toContain('user: "pixel"');

    // Explicit `admin` on a legacy <= v0.6.0 release without credentials fails closed; with SSH key it creates `admin` and locks `pixel`
    const legacyAdminCfg = createDefaultConfig();
    legacyAdminCfg.customize = true;
    legacyAdminCfg.hostname = "pdx223-node1";
    legacyAdminCfg.username = "admin";
    const vLegacy = validateHeadlessConfig(legacyAdminCfg, { selectedReleaseTag: "v0.6.0" });
    expect(vLegacy.valid).toBe(false);
    expect(vLegacy.errors.some((e) => e.includes("default 'pixel' account"))).toBe(true);

    legacyAdminCfg.sshKeysText = VALID_ED25519;
    expect(validateHeadlessConfig(legacyAdminCfg, { selectedReleaseTag: "v0.6.0" }).valid).toBe(true);
    const legacySeed = buildNoCloudSeed(legacyAdminCfg, { selectedReleaseTag: "v0.6.0", instanceId: "headless-leg01" });
    expect(legacySeed["user-data"]).toContain('name: "admin"');
    expect(legacySeed["user-data"]).toContain("bootcmd:");
    expect(legacySeed["user-data"]).toContain("/etc/headless-phone/factory-user");
    expect(buildFlashPyNodeYaml(legacyAdminCfg, { selectedReleaseTag: "v0.6.0" })).toContain('user: "admin"');
  });

  it("locks factory admin account when custom username has valid SSH key", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.username = "ops";
    cfg.sshKeysText = VALID_ED25519;
    cfg.disablePasswordAuth = true;

    const seed = buildNoCloudSeed(cfg, { instanceId: "headless-test02" });
    expect(seed["user-data"]).toContain('name: "ops"');
    expect(seed["user-data"]).toContain("groups: [sudo, dialout, plugdev]");
    expect(seed["user-data"]).toContain("ssh_pwauth: false");
    expect(seed["user-data"]).toContain(
      '"for g in docker kvm audio video render; do if getent group \\"$g\\" >/dev/null; then usermod -aG \\"$g\\" ops; fi; done"'
    );
    expect(seed["user-data"]).toContain("bootcmd:");
    expect(seed["user-data"]).toContain("/etc/headless-phone/factory-user");
    expect(seed["user-data"]).toContain('fusers=\\"admin pixel\\"');
    expect(seed["user-data"]).toContain('passwd -l \\"$fuser\\"');
    expect(seed["user-data"]).toContain("00-headless-factory-lock-fail.conf");
  });

  it("renders Netplan v2 with single-adapter static IP, route metrics, country code, and WPA3 SAE", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.wifiEnabled = true;
    cfg.wifiSsid = "LabWiFi";
    cfg.wifiSecurity = "wpa3";
    cfg.wifiPsk = "supersecret123";
    cfg.wifiCountry = "AU";
    cfg.staticIpTarget = "wired";
    cfg.wiredMatchGlob = "en*";
    cfg.staticIpCidr = "192.168.88.50/24";
    cfg.gateway = "192.168.88.1";
    cfg.dnsServers = "1.1.1.1, 9.9.9.9";

    const seed = buildNoCloudSeed(cfg, { instanceId: "headless-test03" });
    const nc = seed["network-config"]!;
    expect(nc).toContain("version: 2");
    expect(nc).toContain("renderer: networkd");
    expect(nc).toContain('addresses: ["192.168.88.50/24"]');
    // wired-en gets static IP; wired-eth stays DHCP (single-adapter static scoping)
    expect(nc).toMatch(/wired-en:[\s\S]*dhcp4: false[\s\S]*wired-eth:[\s\S]*dhcp4: true/);
    expect(nc).toContain("metric: 100");
    expect(nc).toContain("route-metric: 600");
    expect(nc).toContain('regulatory-domain: "AU"');
    expect(nc).toContain('key-management: "sae"');
    expect(nc).toContain('password: "supersecret123"');
  });

  it("writes numeric charge-limit.conf with defer: false for non-default thresholds", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.chargePreset = "balanced"; // 60/80
    cfg.chargeStart = 60;
    cfg.chargeStop = 80;

    const seed = buildNoCloudSeed(cfg, { instanceId: "headless-test04" });
    expect(seed["user-data"]).toContain('path: "/etc/headless-phone/charge-limit.conf"');
    expect(seed["user-data"]).toContain("defer: false");
    expect(seed["user-data"]).toContain("CHARGE_START=60");
    expect(seed["user-data"]).toContain("CHARGE_STOP=80");

    // Devices without hardware charge-limit support (e.g. pdx223) never emit charge-limit.conf or runcmd writes
    const seedUnsupported = buildNoCloudSeed(cfg, {
      instanceId: "headless-test04b",
      supportsChargeLimit: false,
    });
    expect(seedUnsupported["user-data"]).not.toContain("charge-limit.conf");
    expect(seedUnsupported["user-data"]).not.toContain("CHARGE_START=");

    const nodeYamlUnsupported = buildFlashPyNodeYaml(cfg, { supportsChargeLimit: false });
    expect(nodeYamlUnsupported).not.toContain("charge-limit.conf");
    expect(nodeYamlUnsupported).not.toContain("CHARGE_START=");
  });

  it("gates Frigate bootstrap on rootfs support and emits SHA-256 verified non-blocking timer", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.sshKeysText = VALID_ED25519;
    cfg.frigate.enabled = true;
    cfg.frigate.cameras = "ultrawide,telephoto";
    cfg.frigate.pinnedRef = "v0.2.0";
    cfg.frigate.pinnedArchiveSha256 = "a".repeat(64);

    // Rejected when frigateSupported is false (e.g. v0.1.0)
    expect(() => buildNoCloudSeed(cfg, { frigateSupported: false })).toThrow(/does not include/i);

    // Succeeds when supported
    const seed = buildNoCloudSeed(cfg, { frigateSupported: true, selectedReleaseTag: "v0.2.0", instanceId: "headless-test05" });
    expect(seed["user-data"]).toContain("/etc/systemd/system/frigate-bootstrap.timer");
    expect(seed["user-data"]).toContain("Type=simple");
    expect(seed["user-data"]).toContain("EXPECTED_SHA256=");
    expect(seed["user-data"]).toContain("--cameras ultrawide,telephoto --width 1600 --height 1200 --fps 10 --bitrate 3000000");
    expect(seed["user-data"]).toContain('grep -q "/usr/local/bin/tpu-ctl"');
    expect(seed["user-data"]).toContain("test -S /run/headless-frigate/zmq_detector");
    expect(seed["user-data"]).toContain("systemctl is-active --quiet frigate-camera.service");
    expect(seed["user-data"]).toContain("http://127.0.0.1:5000/api/version");
    expect(seed["user-data"]).toContain("systemctl enable --now --no-block frigate-bootstrap.timer");

    // Rejects mismatched CLI era between selected rootfs release and pinned Frigate archive
    expect(expectedFrigateCliLayoutForRef("v0.2.0")).toBe("legacy");
    expect(expectedFrigateCliLayoutForRef("v0.3.0")).toBe("descriptive");
    expect(expectedFrigateCliLayoutForRef("a".repeat(40))).toBeNull();
    expect(() =>
      buildNoCloudSeed(cfg, { frigateSupported: true, selectedReleaseTag: "v0.3.0" })
    ).toThrow(/incompatible/i);
    expect(() =>
      buildNoCloudSeed(cfg, { frigateSupported: true, rootfsCliLayout: "descriptive" })
    ).toThrow(/incompatible/i);

    const cfgV3 = createDefaultConfig();
    cfgV3.customize = true;
    cfgV3.sshKeysText = VALID_ED25519;
    cfgV3.frigate.enabled = true;
    cfgV3.frigate.pinnedRef = "v0.3.0";
    cfgV3.frigate.pinnedArchiveSha256 = "b".repeat(64);
    expect(() =>
      buildNoCloudSeed(cfgV3, { frigateSupported: true, selectedReleaseTag: "v0.2.0" })
    ).toThrow(/incompatible/i);
    expect(() =>
      buildNoCloudSeed(cfgV3, { frigateSupported: true, rootfsCliLayout: "legacy" })
    ).toThrow(/incompatible/i);
    expect(validateHeadlessConfig(cfgV3, { frigateSupported: true, selectedReleaseTag: "v0.3.0" }).valid).toBe(true);

    // Raw 40-char commit SHA emits an explicit compatibility warning
    const cfgSha = createDefaultConfig();
    cfgSha.customize = true;
    cfgSha.sshKeysText = VALID_ED25519;
    cfgSha.frigate.enabled = true;
    cfgSha.frigate.pinnedRef = "0123456789abcdef0123456789abcdef01234567";
    cfgSha.frigate.pinnedArchiveSha256 = "c".repeat(64);
    const vSha = validateHeadlessConfig(cfgSha, { frigateSupported: true, selectedReleaseTag: "v0.3.0" });
    expect(vSha.valid).toBe(true);
    expect(vSha.warnings.some((w) => w.includes("commit SHA"))).toBe(true);
  });

  it("validates and emits SHA-256-verified non-blocking Kismet bootstrap over Wi-Fi/LAN and loopback modes", () => {
    expect(isKnownKismetIncompatibleRef("v0.1.0")).toBe(true);
    expect(isKnownKismetIncompatibleRef("v0.2.0")).toBe(true);
    expect(isKnownKismetIncompatibleRef("v0.3.0")).toBe(true);
    expect(isKnownKismetIncompatibleRef("v0.4.0")).toBe(true);
    expect(isKnownKismetIncompatibleRef("v0.4.1")).toBe(false);
    expect(isKnownKismetIncompatibleRef("v0.5.0")).toBe(false);
    expect(isKnownKismetIncompatibleRef("0123456789abcdef0123456789abcdef01234567")).toBe(false);

    const cfg = createDefaultConfig();
    expect(cfg.kismet.webAccess).toBe("loopback");
    cfg.customize = true;
    cfg.username = "ops";
    cfg.sshKeysText = VALID_ED25519;
    cfg.wifiEnabled = true;
    cfg.wifiSsid = "FieldLab";
    cfg.wifiPsk = "supersecret123";
    cfg.kismet.enabled = true;
    cfg.kismet.wifiScan = true;
    cfg.kismet.enableBluetooth = true;
    cfg.kismet.pinnedRef = "v0.5.0";
    cfg.kismet.pinnedArchiveSha256 = "d".repeat(64);

    // Rejected when device does not support Kismet, tag predates examples/kismet/, or username collides with kismet daemon
    expect(() => buildNoCloudSeed(cfg, { kismetSupported: false })).toThrow(/does not support/i);
    const cfgOld = { ...cfg, kismet: { ...cfg.kismet, pinnedRef: "v0.4.0" } };
    expect(() => buildNoCloudSeed(cfgOld, { kismetSupported: true })).toThrow(/predates examples\/kismet/i);
    const cfgKismetUser = { ...cfg, username: "kismet" };
    expect(validateHeadlessConfig(cfgKismetUser, { kismetSupported: true }).valid).toBe(false);
    expect(() => buildKismetPostBootCommand(cfgKismetUser)).toThrow(/Invalid operator username/i);

    // Default loopback + Wi-Fi scan + Bluetooth mode emits no plaintext HTTP warning
    const vDefault = validateHeadlessConfig(cfg, { kismetSupported: true });
    expect(vDefault.valid).toBe(true);
    expect(vDefault.warnings.some((w) => w.includes("plaintext HTTP"))).toBe(false);

    // Explicit LAN mode warns about plaintext HTTP and binds 0.0.0.0
    const cfgLan = { ...cfg, kismet: { ...cfg.kismet, webAccess: "lan" as const } };
    const vLan = validateHeadlessConfig(cfgLan, { kismetSupported: true });
    expect(vLan.valid).toBe(true);
    expect(vLan.warnings.some((w) => w.includes("plaintext HTTP"))).toBe(true);

    const seed = buildNoCloudSeed(cfgLan, { kismetSupported: true, instanceId: "headless-kismet01" });
    expect(seed["user-data"]).toContain("/usr/local/sbin/kismet-bootstrap");
    expect(seed["user-data"]).toContain("/etc/systemd/system/kismet-bootstrap.service");
    expect(seed["user-data"]).toContain("/etc/systemd/system/kismet-bootstrap.timer");
    expect(seed["user-data"]).toContain("flock -w 600 9");
    expect(seed["user-data"]).toContain("flock -u 9");
    expect(seed["user-data"]).toContain("EXPECTED_SHA256=");
    expect(seed["user-data"]).toContain("examples/kismet/setup.sh");
    expect(seed["user-data"]).toContain(
      'HEADLESS_OPERATOR_USER=ops bash "${TMP_DIR}/examples/kismet/setup.sh" --user kismet --bind-address 0.0.0.0 --wifi-scan --enable-bluetooth --force-config'
    );
    expect(seed["user-data"]).toContain("chmod 0700 /var/lib/headless-kismet/.kismet");
    expect(seed["user-data"]).toContain("usermod -aG kismet ops");
    expect(seed["user-data"]).not.toContain("--portable");
    expect(seed["user-data"]).not.toContain("--ap-mode");
    expect(seed["user-data"]).toContain('verify_local_listener_pid("0.0.0.0", 2501, int(sys.argv[1]), exact_bind=True)');
    expect(seed["user-data"]).toContain("trap cleanup_kismet_bootstrap EXIT");
    expect(seed["user-data"]).toContain(
      "for u in kismet-companion.service kismet-wifi-scan.service kismet-gnss.service kismet.service kismet-ap.service; do"
    );
    expect(seed["user-data"]).toContain('systemctl stop "$u" 2>/dev/null || true');
    expect(seed["user-data"]).toContain('systemctl disable "$u" 2>/dev/null || true');
    expect(seed["user-data"]).toContain('rm -rf "${TMP_DIR}" 2>/dev/null || true');
    expect(seed["user-data"]).toContain("http://127.0.0.1:2501/system/status.json");
    expect(seed["user-data"]).toContain("kismet_config.py check-token");
    expect(seed["user-data"]).toContain("wifi-scan-bridge.py --iface wlan0");
    expect(seed["user-data"]).toContain("wifi-scan-bridge.py --iface wlan0 --kismet-url http://127.0.0.1:2501 --token-file /etc/headless-kismet/scanreport.key --once;");
    expect(seed["user-data"]).not.toContain("--require-submit");
    expect(seed["user-data"]).toContain("systemctl is-active --quiet kismet.service");
    expect(seed["user-data"]).toContain("systemctl is-active --quiet kismet-wifi-scan.service");
    expect(seed["user-data"]).toContain("systemctl daemon-reload && systemctl enable --now --no-block kismet-bootstrap.timer");
    expect(seed["network-config"]).toContain('"FieldLab"');

    // Verify shared lock is acquired AFTER archive download/SHA-256 verification and released BEFORE health checks
    const filesLan = extractWriteFiles(seed["user-data"]);
    const kismetScript = filesLan.get("/usr/local/sbin/kismet-bootstrap")!;
    expect(kismetScript).toBeTruthy();
    expect(kismetScript.indexOf("sha256sum")).toBeLessThan(kismetScript.indexOf("flock -w 600 9"));
    expect(kismetScript.indexOf("flock -w 600 9")).toBeLessThan(kismetScript.indexOf('bash "${TMP_DIR}/examples/kismet/setup.sh"'));
    expect(kismetScript.indexOf('bash "${TMP_DIR}/examples/kismet/setup.sh"')).toBeLessThan(kismetScript.lastIndexOf("flock -u 9"));
    expect(kismetScript.lastIndexOf("flock -u 9")).toBeLessThan(kismetScript.indexOf("verify_local_listener_pid"));

    // Post-boot CLI command is self-contained, verifies pinned ref + SHA-256, preserves all flags, and passes bash -n
    const postBootCmd = buildKismetPostBootCommand(cfgLan);
    expect(postBootCmd).toContain("https://github.com/dbech/headless-phone/archive/v0.5.0.tar.gz");
    expect(postBootCmd).toContain("d".repeat(64));
    expect(postBootCmd).toContain("sha256sum -c -");
    expect(postBootCmd).toContain(
      'sudo env HEADLESS_OPERATOR_USER=ops bash "$TMP_DIR/examples/kismet/setup.sh" --user kismet --bind-address 0.0.0.0 --wifi-scan --enable-bluetooth --force-config'
    );
    expect(postBootCmd).toContain(
      `sudo sh -c 'if [ -d /var/lib/headless-kismet/.kismet ] && [ ! -L /var/lib/headless-kismet/.kismet ]; then chmod 0700 /var/lib/headless-kismet/.kismet; fi'`
    );
    expect(postBootCmd).toContain("sudo usermod -aG kismet ops");
    if (process.platform !== "win32") {
      const postRes = spawnSync("bash", ["-n"], { input: postBootCmd, encoding: "utf8" });
      expect(postRes.status, postRes.stderr).toBe(0);
    }
    const cliWithKismet = buildFlashPyCliCommands({
      device: "pdx223",
      slot: "a",
      customize: true,
      vbmetaMode: "auto",
      includeUserdata: true,
      kismetPostBootCommand: postBootCmd,
    });
    expect(cliWithKismet).toContain(postBootCmd);
    expect(cliWithKismet).toContain("OMIT '--config node.yaml'");

    // Loopback-only mode checks exact_bind=True on 127.0.0.1 and omits --wifi-scan + wifi-scan health checks
    const cfgLoop = createDefaultConfig();
    cfgLoop.customize = true;
    cfgLoop.kismet.enabled = true;
    cfgLoop.kismet.webAccess = "loopback";
    cfgLoop.kismet.wifiScan = false;
    cfgLoop.kismet.enableBluetooth = false;
    cfgLoop.kismet.pinnedRef = "0123456789abcdef0123456789abcdef01234567";
    cfgLoop.kismet.pinnedArchiveSha256 = "e".repeat(64);
    const vLoop = validateHeadlessConfig(cfgLoop, { kismetSupported: true });
    expect(vLoop.valid).toBe(true);
    expect(vLoop.warnings.some((w) => w.includes("external USB-C"))).toBe(true);
    const seedLoop = buildNoCloudSeed(cfgLoop, { kismetSupported: true, instanceId: "headless-kismet02" });
    expect(seedLoop["user-data"]).toContain(
      'HEADLESS_OPERATOR_USER=admin bash "${TMP_DIR}/examples/kismet/setup.sh" --user kismet --bind-address 127.0.0.1 --no-bluetooth --force-config'
    );
    expect(seedLoop["user-data"]).toContain(
      'verify_local_listener_pid("127.0.0.1", 2501, int(sys.argv[1]), exact_bind=True)'
    );
    expect(seedLoop["user-data"]).not.toContain("kismet-wifi-scan.service");
    expect(seedLoop["user-data"]).not.toContain("wifi-scan-bridge.py");

    // Enabling both Frigate and Kismet enables both timers and serializes setup.sh via bounded flock
    const cfgBoth = createDefaultConfig();
    cfgBoth.customize = true;
    cfgBoth.sshKeysText = VALID_ED25519;
    cfgBoth.frigate.enabled = true;
    cfgBoth.frigate.pinnedRef = "v0.3.0";
    cfgBoth.frigate.pinnedArchiveSha256 = "a".repeat(64);
    cfgBoth.kismet.enabled = true;
    cfgBoth.kismet.pinnedRef = "v0.5.0";
    cfgBoth.kismet.pinnedArchiveSha256 = "b".repeat(64);
    const seedBoth = buildNoCloudSeed(cfgBoth, {
      frigateSupported: true,
      kismetSupported: true,
      selectedReleaseTag: "v0.3.0",
      instanceId: "headless-both01",
    });
    expect(seedBoth["user-data"]).toContain(
      "systemctl daemon-reload && systemctl enable --now --no-block frigate-bootstrap.timer kismet-bootstrap.timer"
    );
    expect(getNodeYamlUnsupportedSettings(cfgBoth).some((g) => g.includes("Kismet"))).toBe(true);

    // Pure-Node extraction + `bash -n` syntax verification for both bootstrap scripts (zero PyYAML dependency)
    const bothFiles = extractWriteFiles(seedBoth["user-data"]);
    const frigateScript = bothFiles.get("/usr/local/sbin/frigate-bootstrap");
    const kismetBothScript = bothFiles.get("/usr/local/sbin/kismet-bootstrap");
    expect(frigateScript).toBeTruthy();
    expect(kismetBothScript).toBeTruthy();
    expect(frigateScript!.indexOf("sha256sum")).toBeLessThan(frigateScript!.indexOf("flock -w 600 9"));
    expect(frigateScript!.indexOf('bash "${TMP_DIR}/examples/frigate/setup.sh"')).toBeLessThan(frigateScript!.lastIndexOf("flock -u 9"));
    expect(frigateScript!.lastIndexOf("flock -u 9")).toBeLessThan(frigateScript!.indexOf("FRIGATE_READY=0"));
    if (process.platform !== "win32") {
      for (const [scriptPath, content] of [
        ["/usr/local/sbin/frigate-bootstrap", frigateScript!],
        ["/usr/local/sbin/kismet-bootstrap", kismetBothScript!],
      ]) {
        const res = spawnSync("bash", ["-n"], { input: content, encoding: "utf8" });
        expect(res.status, `${scriptPath}: ${res.stderr}`).toBe(0);
      }
    }
  });

  it("reports node.yaml gaps explicitly when wizard options exceed tools/mkconfig.py schema", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.wifiEnabled = true;
    cfg.wifiSsid = "Wpa3Net";
    cfg.wifiSecurity = "wpa3";
    cfg.wifiPsk = "supersecret123";
    cfg.wifiCountry = "AU";
    cfg.staticIpTarget = "wifi";
    cfg.staticIpCidr = "192.168.1.50/24";
    // WPA3 + country are now natively expressed in node.yaml; Wi-Fi static IP remains a documented gap
    const gaps = getNodeYamlUnsupportedSettings(cfg);
    expect(gaps.some((g) => g.includes("Static IPv4 on Wi-Fi"))).toBe(true);
    expect(gaps.some((g) => g.includes("WPA3"))).toBe(false);
    expect(gaps.some((g) => g.includes("AU"))).toBe(false);
    const yaml = buildFlashPyNodeYaml(cfg);
    expect(yaml).toContain("# WARNING:");
    expect(yaml).toContain('wifi_security: "wpa3"');
    expect(yaml).toContain('wifi_country: "AU"');
  });

  it("generates Wi-Fi AP mode cloud-init seed, validates AP fields, and stays in parity with tools/mkconfig.py", () => {
    // 1. Default AP mode (WPA2/WPA3 transition, 2.4 GHz ch 6, 10.42.0.1/24)
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.hostname = "raven-ap";
    cfg.wifiEnabled = true;
    cfg.wifiMode = "ap";
    cfg.wifiSsid = "RavenHotspot";
    cfg.wifiSecurity = "wpa2";
    cfg.wifiPsk = "super#secret!123";
    cfg.wifiCountry = "US";

    const v = validateHeadlessConfig(cfg);
    expect(v.valid).toBe(true);
    expect(v.warnings).toEqual([]);

    const seed = buildNoCloudSeed(cfg, { instanceId: "headless-ap01" });
    const ud = seed["user-data"];
    const nc = seed["network-config"]!;

    expect(ud).toContain('path: "/etc/headless-phone/wifi-ap-wpa.conf"');
    expect(ud).toContain('permissions: "0600"');
    expect(ud).toContain("ap_scan=2");
    expect(ud).toContain("p2p_disabled=1");
    expect(ud).toContain("country=US");
    expect(ud).toContain("sae_pwe=2");
    expect(ud).toContain('ssid="RavenHotspot"');
    expect(ud).toContain("mode=2");
    expect(ud).toContain("frequency=2437");
    expect(ud).toContain("key_mgmt=WPA-PSK SAE");
    expect(ud).toContain("ieee80211w=1");
    expect(ud).toContain('psk="super#secret!123"');

    expect(ud).toContain('path: "/etc/systemd/network/05-headless-wifi-ap.network"');
    expect(ud).toContain("RequiredForOnline=no");
    expect(ud).toContain("Address=10.42.0.1/24");
    expect(ud).toContain("DHCPServer=yes");
    expect(ud).toContain("ConfigureWithoutCarrier=yes");
    expect(ud).toContain("KeepConfiguration=static");
    expect(ud).toContain("PoolOffset=10");
    expect(ud).toContain("PoolSize=100");
    expect(ud).toContain("EmitDNS=no");
    expect(ud).toContain("EmitRouter=no");

    expect(ud).toContain('path: "/etc/systemd/system/headless-wifi-ap.service"');
    expect(ud).toContain("Conflicts=wpa_supplicant@wlan0.service wpa_supplicant-nl80211@wlan0.service");
    expect(ud).toContain("ExecStartPre=-/usr/sbin/iw reg set US");
    expect(ud).toContain("ExecStart=/usr/sbin/wpa_supplicant -c /etc/headless-phone/wifi-ap-wpa.conf -D nl80211 -i wlan0");
    expect(ud).toContain("systemctl enable --now --no-block headless-wifi-ap.service");

    // network-config keeps explicit ethernets: (so cloud-init skips fallback auto-DHCP on wlan0) and omits wifis:
    expect(nc).toContain("version: 2");
    expect(nc).toContain("ethernets:");
    expect(nc).not.toContain("wifis:");
    expect(nc).not.toContain("wlan0:");

    // Masking secrets hides AP passphrase in both cloud-init preview and node.yaml
    const maskedSeed = buildNoCloudSeed(cfg, { instanceId: "headless-ap01", maskSecrets: true });
    expect(maskedSeed["user-data"]).toContain('psk="••••••••"');
    expect(maskedSeed["user-data"]).not.toContain("super#secret");

    const maskedYaml = buildFlashPyNodeYaml(cfg, { maskSecrets: true });
    expect(maskedYaml).toContain('wifi_mode: "ap"');
    expect(maskedYaml).toContain('wifi_psk: "••••••••"');
    expect(maskedYaml).not.toContain("super#secret");

    // 2. WPA3-only + 5 GHz requires a 2-letter country code; once provided, emits 5180 MHz + hex SSID + custom /28 + wired static IP
    const cfg5g = createDefaultConfig();
    cfg5g.customize = true;
    cfg5g.wifiEnabled = true;
    cfg5g.wifiMode = "ap";
    cfg5g.wifiSsid = 'Lab "AP" #5G';
    cfg5g.wifiSecurity = "wpa3";
    cfg5g.wifiPsk = "wpa3passphrase";
    cfg5g.wifiApBand = "5ghz";
    cfg5g.wifiApIpCidr = "192.168.4.1/28";
    cfg5g.staticIpTarget = "wired";
    cfg5g.staticIpCidr = "192.168.1.60/24";

    const v5gNoCountry = validateHeadlessConfig(cfg5g);
    expect(v5gNoCountry.valid).toBe(false);
    expect(v5gNoCountry.errors.some((e) => e.includes("Country code") && e.includes("5 GHz"))).toBe(true);

    cfg5g.wifiCountry = "US";
    const v5g = validateHeadlessConfig(cfg5g);
    expect(v5g.valid).toBe(true);

    const seed5g = buildNoCloudSeed(cfg5g, { instanceId: "headless-ap02" });
    const expectedHex = Buffer.from('Lab "AP" #5G', "utf8").toString("hex");
    expect(seed5g["user-data"]).toContain(`ssid=${expectedHex}`);
    expect(seed5g["user-data"]).toContain("frequency=5180");
    expect(seed5g["user-data"]).toContain("key_mgmt=SAE");
    expect(seed5g["user-data"]).toContain("ieee80211w=2");
    expect(seed5g["user-data"]).toContain("Address=192.168.4.1/28");
    expect(seed5g["user-data"]).not.toContain("PoolOffset=");
    expect(seed5g["network-config"]).toContain('addresses: ["192.168.1.60/24"]');
    expect(seed5g["network-config"]).not.toContain("wifis:");

    // 3. Open AP omits psk and uses key_mgmt=NONE
    const cfgOpen = createDefaultConfig();
    cfgOpen.customize = true;
    cfgOpen.wifiEnabled = true;
    cfgOpen.wifiMode = "ap";
    cfgOpen.wifiSsid = "OpenLabAP";
    cfgOpen.wifiSecurity = "open";
    const seedOpen = buildNoCloudSeed(cfgOpen, { instanceId: "headless-ap03" });
    expect(seedOpen["user-data"]).toContain("key_mgmt=NONE");
    expect(seedOpen["user-data"]).not.toContain("psk=");

    // 4. AP validation edge cases
    const badQuote = { ...cfg, wifiPsk: 'bad"pass123' };
    expect(validateHeadlessConfig(badQuote).valid).toBe(false);
    expect(validateHeadlessConfig(badQuote).errors.some((e) => e.includes("double quotes"))).toBe(true);

    const badBackslash = { ...cfg, wifiPsk: "bad\\pass123" };
    expect(validateHeadlessConfig(badBackslash).valid).toBe(false);
    expect(validateHeadlessConfig(badBackslash).errors.some((e) => e.includes("backslashes"))).toBe(true);

    const badNetAddr = { ...cfg, wifiApIpCidr: "10.42.0.0/24" };
    expect(validateHeadlessConfig(badNetAddr).valid).toBe(false);

    const badBcast = { ...cfg, wifiApIpCidr: "10.42.0.255/24" };
    expect(validateHeadlessConfig(badBcast).valid).toBe(false);

    const badPrefix = { ...cfg, wifiApIpCidr: "10.42.0.1/30" };
    expect(validateHeadlessConfig(badPrefix).valid).toBe(false);

    const badLoopback = { ...cfg, wifiApIpCidr: "127.0.0.1/24" };
    expect(validateHeadlessConfig(badLoopback).valid).toBe(false);

    const badLeadingZero = { ...cfg, wifiApIpCidr: "010.042.000.001/24" };
    expect(validateHeadlessConfig(badLeadingZero).valid).toBe(false);

    const badLeadingZeroPrefix = { ...cfg, wifiApIpCidr: "10.42.0.1/08" };
    expect(validateHeadlessConfig(badLeadingZeroPrefix).valid).toBe(false);

    const badStaticWifi = { ...cfg, staticIpTarget: "wifi" as const, staticIpCidr: "192.168.4.1/24" };
    expect(validateHeadlessConfig(badStaticWifi).valid).toBe(false);
    expect(validateHeadlessConfig(badStaticWifi).errors.some((e) => e.includes("client mode"))).toBe(true);

    // 5. Exported node.yaml for AP mode is directly consumable by tools/mkconfig.py and parses cleanly as YAML
    const apNodeYaml = buildFlashPyNodeYaml(cfg);
    expect(getNodeYamlUnsupportedSettings(cfg)).toEqual([]);
    const pyCheck = spawnSync(
      process.platform === "win32" ? "wsl" : "python3",
      [
        ...(process.platform === "win32" ? ["--", "python3"] : []),
        "-B",
        "-c",
        [
          "import sys, yaml",
          "sys.path.insert(0, '../tools')",
          "import mkconfig",
          "cfg = yaml.safe_load(sys.stdin.read())",
          "files = mkconfig.build_seed(cfg)",
          "ud = yaml.safe_load(files['user-data'])",
          "nc = yaml.safe_load(files['network-config'])",
          "paths = [f['path'] for f in ud['write_files']]",
          "assert '/etc/headless-phone/wifi-ap-wpa.conf' in paths",
          "assert '/etc/systemd/network/05-headless-wifi-ap.network' in paths",
          "assert '/etc/systemd/system/headless-wifi-ap.service' in paths",
          "assert 'wifis' not in nc and 'ethernets' in nc",
        ].join("\n"),
      ],
      { input: apNodeYaml, encoding: "utf8" }
    );
    expect(pyCheck.status, `mkconfig parity failed:\nstdout:\n${pyCheck.stdout}\nstderr:\n${pyCheck.stderr}`).toBe(0);
  });

  it("generates CLI companion commands with simg2img conversion and all 3 vbmeta modes on raven", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.hostname = "raven-1";
    const yaml = buildFlashPyNodeYaml(cfg);
    expect(yaml).toContain('hostname: "raven-1"');

    // auto mode generates unsigned disabled vbmeta.img via tools/avb_footer.py
    const autoCli = buildFlashPyCliCommands({
      device: "raven",
      slot: "b",
      customize: true,
      vbmetaMode: "auto",
      includeUserdata: true,
    });
    expect(autoCli).toContain("set -euo pipefail");
    expect(autoCli).toContain('BOOT_DIR="$(mktemp -d "./boot-raven-XXXXXX")"\ntar --zstd -xf headless-phone-boot-raven.tar.zst -C "$BOOT_DIR"/');
    expect(autoCli).not.toContain('BOOT_DIR="$(mktemp -d "./boot-raven-XXXXXX")" &&');
    expect(autoCli).not.toContain("rm -rf");
    expect(autoCli).toContain('--boot-dir "$BOOT_DIR"');
    expect(autoCli).toContain("zstd -d userdata-raven.simg.zst");
    expect(autoCli).toContain("simg2img userdata-raven.simg rootfs-raven.ext4");
    expect(autoCli).toContain("python3 tools/avb_footer.py make-vbmeta-disabled --output vbmeta.img");
    expect(autoCli).toContain("--device raven");
    expect(autoCli).toContain("--userdata rootfs-raven.ext4");
    expect(autoCli).toContain("--config node.yaml");
    expect(autoCli).toContain("--vbmeta vbmeta.img");

    // custom mode uses placeholder or selected file name without regenerating an empty vbmeta.img
    const customFallback = buildFlashPyCliCommands({
      device: "raven",
      slot: "b",
      customize: true,
      vbmetaMode: "custom",
      includeUserdata: true,
    });
    expect(customFallback).not.toContain("avb_footer.py");
    expect(customFallback).toContain("--vbmeta path/to/stock-vbmeta.img");

    const customNamed = buildFlashPyCliCommands({
      device: "raven",
      slot: "b",
      customize: false,
      vbmetaMode: "custom",
      customVbmetaFileName: "grapheneos-raven vbmeta.img",
      includeUserdata: true,
    });
    expect(customNamed).not.toContain("avb_footer.py");
    expect(customNamed).toContain("--vbmeta 'grapheneos-raven vbmeta.img'");

    // skip mode omits both avb_footer.py and --vbmeta
    const skipCli = buildFlashPyCliCommands({
      device: "raven",
      slot: "b",
      customize: false,
      vbmetaMode: "skip",
      includeUserdata: false,
    });
    expect(skipCli).not.toContain("avb_footer.py");
    expect(skipCli).not.toContain("--vbmeta");
  });

  it("generates pdx223 CLI commands across auto, custom, and skip vbmeta modes", () => {
    const autoCli = buildFlashPyCliCommands({
      device: "pdx223",
      slot: "a",
      customize: false,
      vbmetaMode: "auto",
      includeUserdata: true,
    });
    expect(autoCli).toContain("headless-phone-boot-pdx223.tar.zst");
    expect(autoCli).toContain("zstd -d userdata-pdx223.simg.zst");
    expect(autoCli).toContain("python3 tools/avb_footer.py make-vbmeta-disabled --output vbmeta.img");
    expect(autoCli).toContain("--device pdx223");
    expect(autoCli).toContain("--slot a");
    expect(autoCli).toContain("--vbmeta vbmeta.img");
    expect(autoCli).toContain("--userdata userdata-pdx223.simg");

    const customCli = buildFlashPyCliCommands({
      device: "pdx223",
      slot: "a",
      customize: false,
      vbmetaMode: "custom",
      customVbmetaFileName: "sony-xq-ct72-vbmeta.img",
      includeUserdata: true,
    });
    expect(customCli).not.toContain("avb_footer.py");
    expect(customCli).toContain("--vbmeta sony-xq-ct72-vbmeta.img");

    const skipCli = buildFlashPyCliCommands({
      device: "pdx223",
      slot: "a",
      customize: false,
      vbmetaMode: "skip",
      includeUserdata: false,
    });
    expect(skipCli).not.toContain("avb_footer.py");
    expect(skipCli).not.toContain("--vbmeta");
  });

  it("generates local-mode CLI commands with exact filenames, fail-closed awk SHA256SUMS check, and 5-partition staging", () => {
    // Release mode with custom vbmeta reflects the selected filename
    const releaseCustomVbmeta = buildFlashPyCliCommands({
      device: "rango",
      slot: "b",
      customize: false,
      vbmetaMode: "custom",
      includeUserdata: true,
      customVbmetaFileName: "my stock vbmeta.img",
    });
    expect(releaseCustomVbmeta).toContain("--vbmeta 'my stock vbmeta.img'");
    expect(releaseCustomVbmeta).not.toContain("path/to/stock-vbmeta.img");

    // Local boot bundle + local .simg.zst + custom vbmeta reflects exact local filenames
    const localBundleCli = buildFlashPyCliCommands({
      device: "rango",
      slot: "b",
      customize: true,
      vbmetaMode: "custom",
      includeUserdata: true,
      sourceMode: "local",
      local: {
        bootBundleName: "my rango boot.tar.zst",
        userdataFileName: "my-rango-rootfs.simg.zst",
        userdataFormat: "simg.zst",
        vbmetaFileName: "stock-rango-vbmeta.img",
      },
    });
    expect(localBundleCli).toContain("set -euo pipefail");
    expect(localBundleCli).not.toContain("rm -rf");
    expect(localBundleCli).toContain(
      'BOOT_DIR="$(mktemp -d "./boot-rango-XXXXXX")"\ntar --zstd -xf \'my rango boot.tar.zst\' -C "$BOOT_DIR"/'
    );
    expect(localBundleCli).not.toContain('BOOT_DIR="$(mktemp -d "./boot-rango-XXXXXX")" &&');
    expect(localBundleCli).toContain("if [ -e SHA256SUMS.txt ]; then");
    expect(localBundleCli).toContain("WARNING: local boot bundle is missing SHA256SUMS.txt");
    expect(localBundleCli).toContain('--boot-dir "$BOOT_DIR"');
    expect(localBundleCli).toContain(
      `TARGET_FILE="$f" awk '{ sub(/\\r$/, ""); h=substr($0, 1, 64); s=substr($0, 65, 2); n=substr($0, 67); f=ENVIRON["TARGET_FILE"]; if (length(h) == 64 && h ~ /^[0-9a-fA-F]+$/ && (s == "  " || s == " *") && (n == f || n == "./" f)) ok=1 } END { exit !ok }' SHA256SUMS.txt || { echo "ERROR: missing SHA-256 digest for $f in SHA256SUMS.txt" >&2; exit 1; }`
    );
    expect(localBundleCli).toContain("sha256sum -c SHA256SUMS.txt");
    expect(localBundleCli).toContain("zstd -d my-rango-rootfs.simg.zst");
    expect(localBundleCli).toContain("simg2img my-rango-rootfs.simg rootfs-rango.ext4");
    expect(localBundleCli).toContain("--vbmeta stock-rango-vbmeta.img");
    expect(localBundleCli).not.toContain("headless-phone-boot-rango.tar.zst");
    expect(localBundleCli).not.toContain("userdata-rango.simg.zst");

    // Local loose 5-partition images + raw .ext4 userdata stages all 5 images and skips zstd/simg2img
    const localLooseCli = buildFlashPyCliCommands({
      device: "rango",
      slot: "a",
      customize: true,
      vbmetaMode: "skip",
      includeUserdata: true,
      sourceMode: "local",
      local: {
        bootBundleName: null,
        looseBootFiles: [
          { partition: "boot", fileName: "custom-boot.img" },
          { partition: "init_boot", fileName: "custom-init_boot.img" },
          { partition: "vendor_boot", fileName: "custom-vendor_boot.img" },
          { partition: "vendor_kernel_boot", fileName: "custom-vkb.img" },
          { partition: "dtbo", fileName: "custom-dtbo.img" },
        ],
        userdataFileName: "custom-rootfs.ext4",
        userdataFormat: "ext4",
      },
    });
    expect(localLooseCli).not.toContain("rm -rf");
    expect(localLooseCli).toContain('BOOT_DIR="$(mktemp -d "./boot-rango-XXXXXX")"');
    expect(localLooseCli).toContain('cp custom-boot.img "$BOOT_DIR/boot.img"');
    expect(localLooseCli).toContain('cp custom-init_boot.img "$BOOT_DIR/init_boot.img"');
    expect(localLooseCli).toContain('cp custom-vkb.img "$BOOT_DIR/vendor_kernel_boot.img"');
    expect(localLooseCli).toContain('--boot-dir "$BOOT_DIR"');
    expect(localLooseCli).toContain("--userdata custom-rootfs.ext4");
    expect(localLooseCli).toContain("--config node.yaml");
    expect(localLooseCli).not.toContain("zstd -d");
    expect(localLooseCli).not.toContain("simg2img");
    expect(localLooseCli).not.toContain("--vbmeta");

    // Local .simg without customize passes directly without simg2img
    const localSimgStockCli = buildFlashPyCliCommands({
      device: "rango",
      slot: "b",
      customize: false,
      vbmetaMode: "skip",
      includeUserdata: true,
      sourceMode: "local",
      local: {
        bootBundleName: "local-boot.tar.zst",
        userdataFileName: "local-userdata.simg",
        userdataFormat: "simg",
      },
    });
    expect(localSimgStockCli).toContain("--userdata local-userdata.simg");
    expect(localSimgStockCli).not.toContain("simg2img");
    expect(localSimgStockCli).not.toContain("zstd -d");
  });

  it("enables Pixel Tensor Frigate preset on raven/oriole/rango and gates non-Pixel (sm8450) and no-camera devices cleanly", () => {
    const raven = getDeviceProfile("raven")!;
    const flame = getDeviceProfile("flame")!;
    const oriole = getDeviceProfile("oriole")!;
    const rango = getDeviceProfile("rango")!;
    const nonPixelDev = { soc: "sm8450", cameras: [] as Array<{ id: string; label: string; dual: boolean }> };
    const gs101NoCams = { soc: "gs101", cameras: [] as Array<{ id: string; label: string; dual: boolean }> };

    expect(supportsFrigatePreset(raven)).toBe(true);
    expect(supportsFrigateInternalCamera(raven)).toBe(true);
    expect(supportsFrigatePreset(flame)).toBe(true);
    expect(supportsFrigateInternalCamera(flame)).toBe(false);
    expect(supportsFrigatePreset(oriole)).toBe(true);
    expect(supportsFrigateInternalCamera(oriole)).toBe(true);
    expect(supportsFrigatePreset(rango)).toBe(true);
    expect(supportsFrigateInternalCamera(rango)).toBe(true);
    expect(supportsFrigatePreset(nonPixelDev)).toBe(false);
    expect(supportsFrigateInternalCamera(nonPixelDev)).toBe(false);
    expect(supportsFrigatePreset(gs101NoCams)).toBe(true);
    expect(supportsFrigateInternalCamera(gs101NoCams)).toBe(false);

    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.hostname = "pdx-lab";
    cfg.sshKeysText = VALID_ED25519;
    cfg.frigate.enabled = true;
    cfg.frigate.cameraMode = "internal";
    cfg.frigate.cameras = "";
    cfg.frigate.pinnedRef = "v0.3.0";
    cfg.frigate.pinnedArchiveSha256 = "d".repeat(64);

    // Non-Pixel device (sm8450) refuses Frigate in validation and seed generation
    const vNonPixel = validateHeadlessConfig(cfg, {
      deviceSoc: nonPixelDev.soc,
      allowedCameraIds: [],
      frigateSupported: false,
      frigateInternalCameraSupported: false,
    });
    expect(vNonPixel.valid).toBe(false);
    expect(vNonPixel.errors.some((e) => e.includes("Pixel Tensor"))).toBe(true);
    expect(() =>
      buildNoCloudSeed(cfg, {
        deviceSoc: nonPixelDev.soc,
        allowedCameraIds: [],
        frigateSupported: false,
        frigateInternalCameraSupported: false,
      })
    ).toThrow(/Pixel Tensor/);

    // CLI export reports Pixel Tensor unavailability rather than telling sm8450 users to run Pixel setup.sh
    const nonPixelGaps = getNodeYamlUnsupportedSettings(cfg, { device: nonPixelDev });
    expect(nonPixelGaps.some((g) => g.includes("Pixel Tensor") && g.includes("sm8450"))).toBe(true);
    expect(nonPixelGaps.some((g) => g.includes("examples/frigate/setup.sh"))).toBe(false);
    const nonPixelYaml = buildFlashPyNodeYaml(cfg, { device: nonPixelDev });
    expect(nonPixelYaml).toContain('hostname: "pdx-lab"');
    expect(nonPixelYaml).toContain("Pixel Tensor");

    // Rango (Tensor G5) rejects v0.3.0 archive pins/releases (predating WAVE6/Buenos backend)
    // and accepts v0.4.0+ with foldable front camera aliases
    const rangoCfgV3 = {
      ...cfg,
      frigate: { ...cfg.frigate, cameras: "front_outer", pinnedRef: "v0.3.0" },
    };
    const vRangoV3 = validateHeadlessConfig(rangoCfgV3, {
      deviceSoc: rango.soc,
      allowedCameraIds: rango.cameras.map((c) => c.id),
      frigateSupported: true,
      frigateInternalCameraSupported: true,
      selectedReleaseTag: "v0.3.0",
    });
    expect(vRangoV3.valid).toBe(false);
    expect(vRangoV3.errors.some((e) => e.includes("WAVE6 VPU"))).toBe(true);

    const rangoCfg = {
      ...cfg,
      frigate: { ...cfg.frigate, cameras: "front_outer", pinnedRef: "v0.4.0" },
    };
    expect(
      validateHeadlessConfig(rangoCfg, {
        deviceSoc: rango.soc,
        allowedCameraIds: rango.cameras.map((c) => c.id),
        frigateSupported: true,
        frigateInternalCameraSupported: true,
        selectedReleaseTag: "v0.4.0",
      }).valid
    ).toBe(true);

    const rangoSeed = buildNoCloudSeed(rangoCfg, {
      deviceSoc: rango.soc,
      allowedCameraIds: rango.cameras.map((c) => c.id),
      frigateSupported: true,
      frigateInternalCameraSupported: true,
      selectedReleaseTag: "v0.4.0",
      instanceId: "headless-rango01",
    });
    expect(rangoSeed["user-data"]).toContain("headless-vpu-worker");
    expect(rangoSeed["user-data"]).toContain("type:[[:space:]]*zmq([[:space:]]|$)");
    expect(rangoSeed["user-data"]).toContain("test -S /run/headless-frigate/zmq_detector");

    // GS101 without curated cameras rejects internal mode, allows external-only
    const vGs101Internal = validateHeadlessConfig(cfg, {
      deviceSoc: "gs101",
      allowedCameraIds: [],
      frigateSupported: true,
      frigateInternalCameraSupported: false,
    });
    expect(vGs101Internal.valid).toBe(false);
    expect(vGs101Internal.errors.some((e) => e.includes("Internal phone cameras"))).toBe(true);

    const noCamGaps = getNodeYamlUnsupportedSettings(cfg, { device: gs101NoCams });
    expect(noCamGaps.some((g) => g.includes("internal-camera preset is unavailable"))).toBe(true);

    const extCfg = {
      ...cfg,
      frigate: { ...cfg.frigate, cameraMode: "external-only" as const },
    };
    const vGs101Ext = validateHeadlessConfig(extCfg, {
      deviceSoc: "gs101",
      allowedCameraIds: [],
      frigateSupported: true,
      frigateInternalCameraSupported: false,
    });
    expect(vGs101Ext.valid).toBe(true);

    // Pixel 4 (flame / sm8150) enables external-RTSP Frigate (Venus 5.4 + CPU), rejects < v0.6.0 (incl. v0.6.0-rc.1) and internal cameras
    expect(supportsFlameFrigateForRef("v0.1.0")).toBe(false);
    expect(supportsFlameFrigateForRef("v0.5.0")).toBe(false);
    expect(supportsFlameFrigateForRef("v0.5.1")).toBe(false);
    expect(supportsFlameFrigateForRef("v0.6.0-rc.1")).toBe(false);
    expect(supportsFlameFrigateForRef("v0.6.0")).toBe(true);
    expect(supportsFlameFrigateForRef("v0.6.0+build1")).toBe(true);
    expect(supportsFlameFrigateForRef("v0.6.1-rc.1")).toBe(true);
    expect(supportsFlameFrigateForRef("v1.0.0")).toBe(true);
    expect(supportsFlameFrigateForRef("v0.6")).toBeNull();
    expect(supportsFlameFrigateForRef("v00.6.0")).toBeNull();
    expect(supportsFlameFrigateForRef("v0.6.0+build..1")).toBeNull();
    expect(supportsFlameFrigateForRef("0123456789abcdef0123456789abcdef01234567")).toBeNull();

    const flameInternalCfg = {
      ...cfg,
      frigate: { ...cfg.frigate, cameraMode: "internal" as const, pinnedRef: "v0.6.0" },
    };
    const vFlameInternal = validateHeadlessConfig(flameInternalCfg, {
      deviceSoc: flame.soc,
      allowedCameraIds: [],
      frigateSupported: true,
      frigateInternalCameraSupported: false,
    });
    expect(vFlameInternal.valid).toBe(false);
    expect(vFlameInternal.errors.some((e) => e.includes("Internal phone cameras"))).toBe(true);

    const flameOldCfg = {
      ...cfg,
      frigate: { ...cfg.frigate, cameraMode: "external-only" as const, pinnedRef: "v0.5.0" },
    };
    const vFlameOld = validateHeadlessConfig(flameOldCfg, {
      deviceSoc: flame.soc,
      allowedCameraIds: [],
      frigateSupported: true,
      frigateInternalCameraSupported: false,
      selectedReleaseTag: "v0.6.0",
    });
    expect(vFlameOld.valid).toBe(false);
    expect(vFlameOld.errors.some((e) => e.includes("Qualcomm Venus 5.4"))).toBe(true);

    const flameExtCfg = {
      ...cfg,
      frigate: { ...cfg.frigate, cameraMode: "external-only" as const, pinnedRef: "v0.6.0" },
    };
    const vFlameOldRel = validateHeadlessConfig(flameExtCfg, {
      deviceSoc: flame.soc,
      allowedCameraIds: [],
      frigateSupported: true,
      frigateInternalCameraSupported: false,
      selectedReleaseTag: "v0.5.0",
    });
    expect(vFlameOldRel.valid).toBe(false);
    expect(vFlameOldRel.errors.some((e) => e.includes("predates Pixel 4 (flame)"))).toBe(true);

    const flameSeed = buildNoCloudSeed(flameExtCfg, {
      deviceSoc: flame.soc,
      allowedCameraIds: [],
      frigateSupported: true,
      frigateInternalCameraSupported: false,
      selectedReleaseTag: "v0.6.0",
      instanceId: "headless-flame01",
    });
    const flameFiles = extractWriteFiles(flameSeed["user-data"]);
    const flameFrigateScript = flameFiles.get("/usr/local/sbin/frigate-bootstrap");
    expect(flameFrigateScript).toBeTruthy();
    expect(flameFrigateScript).toContain("docker compose version");
    expect(flameFrigateScript).toContain('grep -q -- "--hwaccel"');
    expect(flameFrigateScript).toContain('bash "${TMP_DIR}/examples/frigate/setup.sh" --no-camera');
    expect(flameFrigateScript).not.toContain("/usr/local/bin/tpu-ctl");
    expect(flameFrigateScript).not.toContain("--power-state");
    expect(flameFrigateScript).not.toContain("frigate-tpu.service");
    expect(flameFrigateScript).toContain("http://127.0.0.1:5000/api/version");
    if (process.platform !== "win32") {
      const res = spawnSync("bash", ["-n"], { input: flameFrigateScript!, encoding: "utf8" });
      expect(res.status, res.stderr).toBe(0);
    }
    expect(
      getNodeYamlUnsupportedSettings(flameExtCfg, { device: flame }).some((g) =>
        g.includes("examples/frigate/setup.sh")
      )
    ).toBe(true);

    const flameShaCfg = {
      ...flameExtCfg,
      frigate: { ...flameExtCfg.frigate, pinnedRef: "0123456789abcdef0123456789abcdef01234567" },
    };
    const vFlameSha = validateHeadlessConfig(flameShaCfg, {
      deviceSoc: flame.soc,
      allowedCameraIds: [],
      frigateSupported: true,
      frigateInternalCameraSupported: false,
    });
    expect(vFlameSha.valid).toBe(true);
    expect(vFlameSha.warnings.some((w) => w.includes("Qualcomm Venus 5.4"))).toBe(true);

    // Raven & oriole Frigate internal camera config remains valid and unchanged
    const ravenCfg = {
      ...cfg,
      frigate: { ...cfg.frigate, cameras: "ultrawide,telephoto" },
    };
    expect(
      validateHeadlessConfig(ravenCfg, {
        deviceSoc: raven.soc,
        allowedCameraIds: raven.cameras.map((c) => c.id),
        frigateSupported: true,
        frigateInternalCameraSupported: true,
      }).valid
    ).toBe(true);
    expect(
      getNodeYamlUnsupportedSettings(ravenCfg, { device: raven }).some((g) =>
        g.includes("examples/frigate/setup.sh")
      )
    ).toBe(true);
  });

  it("executes generated CLI archive scripts safely in bash (mktemp abort, legacy archive warning, and full-filename checksum coverage)", () => {
    const relScript = buildFlashPyCliCommands({
      device: "rango",
      slot: "b",
      customize: false,
      vbmetaMode: "skip",
      includeUserdata: false,
      sourceMode: "release",
    });
    const locScript = buildFlashPyCliCommands({
      device: "raven",
      slot: "b",
      customize: false,
      vbmetaMode: "skip",
      includeUserdata: false,
      sourceMode: "local",
      local: { bootBundleName: "boot.tar.zst" },
    });

    const relB64 = Buffer.from(relScript, "utf8").toString("base64");
    const locB64 = Buffer.from(locScript, "utf8").toString("base64");

    const harness = [
      "set -euo pipefail",
      'TMP="$(mktemp -d)"',
      'trap \'rm -rf "$TMP"\' EXIT',
      `echo '${relB64}' | base64 -d > "$TMP/rel.sh"`,
      `echo '${locB64}' | base64 -d > "$TMP/loc.sh"`,
      'bash -n "$TMP/rel.sh"',
      'bash -n "$TMP/loc.sh"',
      'mkdir -p "$TMP/bin" "$TMP/fake_flash/tools"',
      'cat > "$TMP/fake_flash/tools/flash.py" <<\'PY\'',
      "import pathlib, sys",
      'pathlib.Path("FLASH_CALLED").write_text(" ".join(sys.argv[1:]))',
      "PY",
      'cat > "$TMP/bin/mktemp" <<\'SH\'',
      "#!/bin/sh",
      'echo "mktemp: simulated failure" >&2',
      "exit 1",
      "SH",
      'chmod +x "$TMP/bin/mktemp"',
      // 1. Release mktemp failure must abort before flash.py
      'mkdir -p "$TMP/rel" && cp -r "$TMP/fake_flash/tools" "$TMP/rel/tools" && echo BOOT > "$TMP/rel/headless-phone-boot-rango.tar.zst" && (cd "$TMP/rel" && sha256sum headless-phone-boot-rango.tar.zst > SHA256SUMS.txt)',
      'if (cd "$TMP/rel" && PATH="$TMP/bin:$PATH" bash "$TMP/rel.sh") >/dev/null 2>&1; then echo "FAIL:rel_mktemp" >&2; exit 1; fi',
      '[ ! -e "$TMP/rel/FLASH_CALLED" ] || { echo "FAIL:rel_flash_called" >&2; exit 1; }',
      // 2. Local mktemp failure must abort before flash.py
      'mkdir -p "$TMP/loc_mk" && cp -r "$TMP/fake_flash/tools" "$TMP/loc_mk/tools"',
      'if (cd "$TMP/loc_mk" && PATH="$TMP/bin:$PATH" bash "$TMP/loc.sh") >/dev/null 2>&1; then echo "FAIL:loc_mktemp" >&2; exit 1; fi',
      '[ ! -e "$TMP/loc_mk/FLASH_CALLED" ] || { echo "FAIL:loc_flash_called" >&2; exit 1; }',
      // 3. Legacy archive without SHA256SUMS.txt warns and invokes flash.py
      'mkdir -p "$TMP/b_leg" "$TMP/loc_leg" && echo BOOT > "$TMP/b_leg/boot.img"',
      'tar --zstd -cf "$TMP/loc_leg/boot.tar.zst" -C "$TMP/b_leg" .',
      'cp -r "$TMP/fake_flash/tools" "$TMP/loc_leg/tools"',
      '(cd "$TMP/loc_leg" && bash "$TMP/loc.sh") >/dev/null 2>"$TMP/loc_leg.err"',
      'grep -q "WARNING: local boot bundle is missing SHA256SUMS.txt" "$TMP/loc_leg.err"',
      '[ -e "$TMP/loc_leg/FLASH_CALLED" ]',
      // 4. S14 regression: valid digest for "vendor_boot.img backup" MUST NOT satisfy coverage for "vendor_boot.img"
      'mkdir -p "$TMP/b_sp" "$TMP/loc_sp"',
      'echo BOOT > "$TMP/b_sp/boot.img"',
      'echo VBOOT > "$TMP/b_sp/vendor_boot.img"',
      'echo BACKUP > "$TMP/b_sp/vendor_boot.img backup"',
      '(cd "$TMP/b_sp" && sha256sum boot.img "vendor_boot.img backup" > SHA256SUMS.txt)',
      'tar --zstd -cf "$TMP/loc_sp/boot.tar.zst" -C "$TMP/b_sp" .',
      'cp -r "$TMP/fake_flash/tools" "$TMP/loc_sp/tools"',
      'if (cd "$TMP/loc_sp" && bash "$TMP/loc.sh") >/dev/null 2>"$TMP/loc_sp.err"; then echo "FAIL:space_bypass" >&2; exit 1; fi',
      'grep -q "ERROR: missing SHA-256 digest for vendor_boot.img in SHA256SUMS.txt" "$TMP/loc_sp.err"',
      '[ ! -e "$TMP/loc_sp/FLASH_CALLED" ]',
      // 5. Complete valid SHA256SUMS.txt (including binary * prefix and ./ prefix) passes and calls flash.py
      'mkdir -p "$TMP/b_ok" "$TMP/loc_ok"',
      'echo BOOT > "$TMP/b_ok/boot.img"',
      'echo VBOOT > "$TMP/b_ok/vendor_boot.img"',
      '(cd "$TMP/b_ok" && sha256sum boot.img ./vendor_boot.img > SHA256SUMS.txt)',
      'tar --zstd -cf "$TMP/loc_ok/boot.tar.zst" -C "$TMP/b_ok" .',
      'cp -r "$TMP/fake_flash/tools" "$TMP/loc_ok/tools"',
      '(cd "$TMP/loc_ok" && bash "$TMP/loc.sh") >/dev/null 2>"$TMP/loc_ok.err"',
      'grep -q -- "--boot-dir ./boot-raven-" "$TMP/loc_ok/FLASH_CALLED"',
    ].join("\n");

    const run =
      process.platform === "win32"
        ? spawnSync("wsl", ["bash", "-s"], { input: harness, encoding: "utf8" })
        : spawnSync("bash", ["-s"], { input: harness, encoding: "utf8" });

    expect(run.status, `bash harness failed:\nstdout:\n${run.stdout}\nstderr:\n${run.stderr}`).toBe(0);
  });

  it("validates and emits t3os-bootstrap seed on both Debian and Arch", () => {
    const pinSha = "a".repeat(64);
    for (const distro of ["debian", "arch"] as const) {
      const bad = createDefaultConfig();
      bad.customize = true;
      bad.t3os.enabled = true;
      const badRes = validateHeadlessConfig(bad, { distro });
      expect(badRes.valid).toBe(false);
      expect(badRes.errors.some((e) => e.includes("t3os recipe bootstrap"))).toBe(true);

      const oldTag = createDefaultConfig();
      oldTag.customize = true;
      oldTag.t3os = {
        enabled: true,
        includeDesktop: true,
        enableFirewall: true,
        installTailscale: true,
        pinnedRef: "v0.8.0",
        pinnedArchiveSha256: pinSha,
      };
      const oldRes = validateHeadlessConfig(oldTag, { distro });
      expect(oldRes.valid).toBe(false);
      expect(oldRes.errors.some((e) => e.includes("predates examples/t3os/"))).toBe(true);
      expect(oldRes.warnings.some((w) => w.includes("factory default password"))).toBe(true);

      const cfg = createDefaultConfig();
      cfg.customize = true;
      cfg.username = "ops";
      cfg.password = "hunter2pw";
      cfg.t3os = {
        enabled: true,
        includeDesktop: distro === "debian",
        enableFirewall: true,
        installTailscale: distro === "arch",
        pinnedRef: "v0.9.0",
        pinnedArchiveSha256: pinSha,
      };
      const seed = buildNoCloudSeed(cfg, { distro, selectedReleaseTag: "v0.9.0" });
      expect(seed["user-data"]).toContain("/usr/local/sbin/t3os-bootstrap");
      expect(seed["user-data"]).toContain("/etc/systemd/system/t3os-bootstrap.timer");
      expect(seed["user-data"]).toContain("systemctl enable --now --no-block t3os-bootstrap.timer");
      expect(seed["user-data"]).toContain("flock -w 600 9");
      expect(seed["user-data"]).toContain("StandardOutput=append:/var/log/t3os-bootstrap.log");
      expect(seed["user-data"]).toContain("examples/t3os/setup.sh");
      expect(seed["user-data"]).toContain("--user ops");
      if (distro === "debian") {
        expect(seed["user-data"]).not.toContain("--skip-desktop");
        expect(seed["user-data"]).toContain("--skip-tailscale");
      } else {
        expect(seed["user-data"]).toContain("--skip-desktop");
        expect(seed["user-data"]).not.toContain("--skip-tailscale");
      }
    }
  });
});
