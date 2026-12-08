import { describe, expect, it } from "vitest";
import { buildFlashPyCliCommands, buildFlashPyNodeYaml, getNodeYamlUnsupportedSettings } from "../src/config/cli-export";
import { createDefaultConfig, expectedFrigateCliLayoutForRef, validateHeadlessConfig } from "../src/config/schema";
import { buildNoCloudSeed } from "../src/config/seed";
import { validateSshPublicKey } from "../src/config/ssh-key";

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

  it("prevents account lockout when changing username away from pixel without credentials", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.username = "ops";
    cfg.password = "";
    cfg.sshKeysText = "";
    const v = validateHeadlessConfig(cfg);
    expect(v.valid).toBe(false);
    expect(v.errors.some((e) => e.includes("locks the default 'pixel' account"))).toBe(true);
  });

  it("locks factory pixel account when custom username has valid SSH key", () => {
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
    expect(seed["user-data"]).toContain('"passwd -l pixel"');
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
    cfgSha.frigate.enabled = true;
    cfgSha.frigate.pinnedRef = "0123456789abcdef0123456789abcdef01234567";
    cfgSha.frigate.pinnedArchiveSha256 = "c".repeat(64);
    const vSha = validateHeadlessConfig(cfgSha, { frigateSupported: true, selectedReleaseTag: "v0.3.0" });
    expect(vSha.valid).toBe(true);
    expect(vSha.warnings.some((w) => w.includes("commit SHA"))).toBe(true);
  });

  it("reports node.yaml gaps explicitly when wizard options exceed tools/mkconfig.py schema", () => {
    const cfg = createDefaultConfig();
    cfg.customize = true;
    cfg.wifiEnabled = true;
    cfg.wifiSsid = "Wpa3Net";
    cfg.wifiSecurity = "wpa3";
    cfg.wifiPsk = "supersecret123";
    cfg.wifiCountry = "AU";
    const gaps = getNodeYamlUnsupportedSettings(cfg);
    expect(gaps.some((g) => g.includes("WPA3"))).toBe(true);
    expect(gaps.some((g) => g.includes("AU"))).toBe(true);
    const yaml = buildFlashPyNodeYaml(cfg);
    expect(yaml).toContain("# WARNING:");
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
      avbHashFooter: false,
    });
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
      avbHashFooter: false,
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
      avbHashFooter: false,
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
      avbHashFooter: false,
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
      avbHashFooter: true,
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
      avbHashFooter: true,
    });
    expect(customCli).not.toContain("avb_footer.py");
    expect(customCli).toContain("--vbmeta sony-xq-ct72-vbmeta.img");

    const skipCli = buildFlashPyCliCommands({
      device: "pdx223",
      slot: "a",
      customize: false,
      vbmetaMode: "skip",
      includeUserdata: false,
      avbHashFooter: true,
    });
    expect(skipCli).not.toContain("avb_footer.py");
    expect(skipCli).not.toContain("--vbmeta");
  });
});
