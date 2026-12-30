import { useEffect, useRef, useState, type ReactNode, type SetStateAction } from "react";
import { fetchArchiveSha256, isKnownFrigateIncompatibleTag, rootfsForDistro, type ReleaseSummary } from "../api/releases";
import { parseSshKeysBlock } from "../config/ssh-key";
import {
  CHARGE_PRESET_VALUES,
  DEFAULT_WIFI_AP_IP_CIDR,
  expectedFactoryUserForRelease,
  FACTORY_USER,
  isPossibleFactoryUser,
  isXun,
  LEGACY_FACTORY_USER,
  PINNED_REF_RE,
  SHA256_HEX_RE,
  WIFI_AP_BAND_CONFIG,
  isKnownKismetIncompatibleRef,
  isKnownT3osIncompatibleRef,
  resolveChargeThresholds,
  resolveTargetUsername,
  supportsFlameFrigateForRef,
  supportsRangoFrigateForRef,
  type ChargeLimitPreset,
  type ConfigValidationResult,
  type HeadlessConfig,
  type KismetWebAccessMode,
  type WifiApBand,
  type WifiMode,
} from "../config/schema";
import {
  DEFAULT_DISTRO,
  DISTRO_LABELS,
  distroSupportsWorkload,
  getDistroMetadata,
  supportsFrigateInternalCamera,
  supportsFrigatePreset,
  type DeviceProfile,
  type Distro,
} from "../types/devices";
import { Check, Disclosure, Field, PasswordInput, Section, Switch } from "./ui";

/**
 * The form has no "customise" switch: first-boot seeding is enabled as soon as any setting differs from the
 * stock image defaults, so an untouched form still flashes the pristine rootfs (wired DHCP, default factory login).
 */
export function withDerivedCustomize(
  cfg: HeadlessConfig,
  defaults: HeadlessConfig,
  knownFactoryUser: string | null = null
): HeadlessConfig {
  const effectiveFactoryUser = knownFactoryUser ?? FACTORY_USER;
  const trimmedUser = cfg.username.trim();
  const customize =
    cfg.hostname.trim() !== "" ||
    (trimmedUser !== "" && trimmedUser !== effectiveFactoryUser) ||
    cfg.password !== "" ||
    cfg.sshKeysText.trim() !== "" ||
    cfg.disablePasswordAuth ||
    cfg.wifiEnabled ||
    cfg.staticIpTarget !== "none" ||
    cfg.timezone.trim() !== defaults.timezone ||
    cfg.chargePreset !== defaults.chargePreset ||
    cfg.frigate.enabled ||
    cfg.kismet.enabled ||
    cfg.t3os.enabled ||
    cfg.kdeDesktop.enabled;
  return cfg.customize === customize ? cfg : { ...cfg, customize };
}

interface Props {
  device: DeviceProfile;
  distro?: Distro;
  config: HeadlessConfig;
  onChange: (next: SetStateAction<HeadlessConfig>) => void;
  validation: ConfigValidationResult;
  frigateBlockedTag: string | null;
  selectedReleaseTag?: string | null;
  releases?: ReleaseSummary[];
}

function isCompatibleFrigateTag(tag: string, deviceSoc: string): boolean {
  if (!PINNED_REF_RE.test(tag) || isKnownFrigateIncompatibleTag(tag)) return false;
  const soc = deviceSoc.toLowerCase();
  if (soc === "sm8150" && supportsFlameFrigateForRef(tag) === false) return false;
  if (soc === "lga" && supportsRangoFrigateForRef(tag) === false) return false;
  return true;
}

export function FirstBootSettings({
  device,
  distro = DEFAULT_DISTRO,
  config,
  onChange,
  validation,
  frigateBlockedTag,
  selectedReleaseTag,
  releases = [],
}: Props) {
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;
  const distroMeta = getDistroMetadata(distro);

  const set = <K extends keyof HeadlessConfig>(key: K, value: HeadlessConfig[K]) =>
    onChange((cur) => ({ ...cur, [key]: value }));
  const setFrigate = (patch: Partial<HeadlessConfig["frigate"]>) =>
    onChange((cur) => ({ ...cur, frigate: { ...cur.frigate, ...patch } }));
  const setKismet = (patch: Partial<HeadlessConfig["kismet"]>) =>
    onChange((cur) => ({ ...cur, kismet: { ...cur.kismet, ...patch } }));
  const setKde = (patch: Partial<HeadlessConfig["kdeDesktop"]>) =>
    onChangeRef.current((cur) => ({ ...cur, kdeDesktop: { ...cur.kdeDesktop, ...patch } }));
  const setT3os = (patch: Partial<HeadlessConfig["t3os"]>) =>
    onChangeRef.current((cur) => ({ ...cur, t3os: { ...cur.t3os, ...patch } }));
  const [kdeResolving, setKdeResolving] = useState(false);
  const [t3osResolving, setT3osResolving] = useState(false);
  const defaultKdeRef = selectedReleaseTag ??
    releases.find((r) => rootfsForDistro(r.devices[device.codename] ?? null, distro) && PINNED_REF_RE.test(r.tag))?.tag ?? "";
  const defaultT3osRef =
    selectedReleaseTag && PINNED_REF_RE.test(selectedReleaseTag) && !isKnownT3osIncompatibleRef(selectedReleaseTag)
      ? selectedReleaseTag
      : (releases.find((r) => PINNED_REF_RE.test(r.tag) && !isKnownT3osIncompatibleRef(r.tag))?.tag ?? "");
  const t3osRefPlaceholder =
    selectedReleaseTag && !isKnownT3osIncompatibleRef(selectedReleaseTag) ? selectedReleaseTag : "v0.9.0";
  const kismetRefPlaceholder =
    selectedReleaseTag && !isKnownKismetIncompatibleRef(selectedReleaseTag) ? selectedReleaseTag : "v0.5.0";

  const [frigateResolving, setFrigateResolving] = useState(false);
  const [kismetResolving, setKismetResolving] = useState(false);

  const defaultFrigateRef =
    selectedReleaseTag && isCompatibleFrigateTag(selectedReleaseTag, device.soc)
      ? selectedReleaseTag
      : (releases.find((r) => isCompatibleFrigateTag(r.tag, device.soc))?.tag ?? "");
  const defaultKismetRef =
    selectedReleaseTag && PINNED_REF_RE.test(selectedReleaseTag) && !isKnownKismetIncompatibleRef(selectedReleaseTag)
      ? selectedReleaseTag
      : (releases.find((r) => PINNED_REF_RE.test(r.tag) && !isKnownKismetIncompatibleRef(r.tag))?.tag ?? "");

  const ssh = parseSshKeysBlock(config.sshKeysText);
  const keyCount = ssh.validKeys.length;
  const otherErrors = config.customize
    ? validation.errors.filter((e) => {
        if (e.startsWith("SSH key error")) return false;
        if (frigateResolving && e.startsWith("Frigate example bootstrap requires a verified SHA-256")) return false;
        if (kdeResolving && e.startsWith("KDE Plasma requires a verified SHA-256")) return false;
        if (t3osResolving && e.startsWith("t3os recipe bootstrap requires a verified SHA-256")) return false;
        if (kismetResolving && e.startsWith("Kismet example bootstrap requires a verified SHA-256")) return false;
        return true;
      })
    : [];

  const xun = isXun(device.codename, device.soc);
  const wpa3Unavailable = xun && config.wifiMode === "client";
  const handleWifiMode = (mode: WifiMode) => {
    onChange((cur) => ({
      ...cur,
      wifiMode: mode,
      wifiSecurity: xun && mode === "client" && cur.wifiSecurity === "wpa3" ? "wpa2" : cur.wifiSecurity,
      ...(mode === "ap" && cur.staticIpTarget === "wifi" ? { staticIpTarget: "none" } : {}),
    }));
  };

  const handleChargePreset = (preset: ChargeLimitPreset) => {
    if (preset === "custom") {
      onChange((cur) => ({ ...cur, chargePreset: "custom" }));
    } else {
      const vals = CHARGE_PRESET_VALUES[preset];
      onChange((cur) => ({ ...cur, chargePreset: preset, chargeStart: vals.start, chargeStop: vals.stop }));
    }
  };
  const thresholds = resolveChargeThresholds(config);
  const socLower = device.soc.toLowerCase();
  const isFlame = socLower === "sm8150";
  const isLga = socLower === "lga";
  const deviceSupportsFrigate = supportsFrigatePreset(device);
  const deviceSupportsInternalCameras = supportsFrigateInternalCamera(device);
  const frigateDistroUnsupported = !distroSupportsWorkload(distro, "frigate");
  const frigateUnavailable = frigateDistroUnsupported || Boolean(frigateBlockedTag) || !deviceSupportsFrigate;
  const kismetDistroUnsupported = !distroSupportsWorkload(distro, "kismet");
  const kismetAvailable = !kismetDistroUnsupported && device.supportsKismet;
  const kdeDesktopAvailable = distroSupportsWorkload(distro, "kde-desktop") && device.supportsKdeDesktop;
  const knownFactoryUser = selectedReleaseTag ? expectedFactoryUserForRelease(selectedReleaseTag) : null;
  const targetUser = resolveTargetUsername(config.username, knownFactoryUser);

  return (
    <Section title="First boot">
      <p className="-mt-2 mb-5 text-sm text-muted">
        {xun ? (
          <>
            Set up Wi-Fi here or use the USB serial console after boot. The stock login is{" "}
            <code>{knownFactoryUser ?? FACTORY_USER}</code> / <code>headless</code>.
          </>
        ) : knownFactoryUser === LEGACY_FACTORY_USER ? (
          <>
            Leave these empty to boot the stock {selectedReleaseTag} image: wired Ethernet with DHCP, login{" "}
            <code>{LEGACY_FACTORY_USER}</code> / <code>headless</code> (default renamed to <code>{FACTORY_USER}</code> in
            newer releases). Settings are written into the image in your browser.
          </>
        ) : knownFactoryUser === FACTORY_USER ? (
          <>
            Leave these empty to boot the stock image: wired Ethernet with DHCP, login <code>{FACTORY_USER}</code> /{" "}
            <code>headless</code>. Settings are written into the image in your browser.
          </>
        ) : (
          <>
            Leave these empty to boot the stock image: wired Ethernet with DHCP, login <code>{FACTORY_USER}</code> /{" "}
            <code>headless</code> (or <code>{LEGACY_FACTORY_USER}</code> on older ≤ v0.6.0 images). Settings are written
            into the image in your browser.
          </>
        )}
      </p>

      <div className="space-y-5">
        <div className="grid gap-5 sm:grid-cols-2">
          <Field
            id="cfg-hostname"
            label="Hostname"
            hint={
              <>
                Blank: <code>{device.codename}-&lt;serial&gt;</code>
              </>
            }
          >
            <input
              id="cfg-hostname"
              className="input font-mono"
              spellCheck={false}
              autoCapitalize="none"
              autoCorrect="off"
              placeholder={`${device.codename}-node1`}
              value={config.hostname}
              onChange={(e) => set("hostname", e.target.value)}
            />
          </Field>
          <Field
            id="cfg-user"
            label="Username"
            hint={
              config.username.trim() && knownFactoryUser && targetUser !== knownFactoryUser
                ? `The ${knownFactoryUser} account will be locked.`
                : config.username.trim() && !knownFactoryUser && targetUser !== FACTORY_USER
                  ? "The default factory account will be locked."
                  : undefined
            }
          >
            <input
              id="cfg-user"
              className="input font-mono"
              spellCheck={false}
              autoCapitalize="none"
              autoCorrect="off"
              placeholder={knownFactoryUser ?? FACTORY_USER}
              value={config.username}
              onChange={(e) => set("username", e.target.value)}
            />
          </Field>
        </div>

        <Field
          id="cfg-ssh-keys"
          label="SSH public key"
          error={ssh.errors.length > 0 ? ssh.errors.join(" ") : undefined}
          hint={
            keyCount > 0 ? (
              <span className="text-ok">
                {keyCount} valid key{keyCount === 1 ? "" : "s"}
              </span>
            ) : (
              "One key per line, e.g. the contents of ~/.ssh/id_ed25519.pub"
            )
          }
        >
          <textarea
            id="cfg-ssh-keys"
            rows={3}
            className="input break-all"
            spellCheck={false}
            placeholder="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA… you@laptop"
            aria-invalid={ssh.errors.length > 0}
            value={config.sshKeysText}
            onChange={(e) => set("sshKeysText", e.target.value)}
          />
        </Field>

        <div className="space-y-4">
          <Switch
            checked={config.wifiEnabled}
            onChange={(v) => set("wifiEnabled", v)}
            description={config.wifiEnabled ? undefined : xun ? "Off: use the USB serial console." : "Off: wired Ethernet with DHCP."}
          >
            Wi-Fi
          </Switch>
          {config.wifiEnabled && (
            <div className="grid gap-5 sm:grid-cols-2">
              <Field
                id="cfg-wifi-mode"
                label="Mode"
                hint={
                  config.wifiMode === "ap"
                    ? "Broadcasts a Wi-Fi hotspot with a built-in DHCP server."
                    : "Joins an existing Wi-Fi network."
                }
              >
                <select
                  id="cfg-wifi-mode"
                  className="input"
                  value={config.wifiMode}
                  onChange={(e) => handleWifiMode(e.target.value as WifiMode)}
                >
                  <option value="client">Client (join network)</option>
                  <option value="ap">Access point (hotspot)</option>
                </select>
              </Field>
              <Field id="cfg-ssid" label="Network name (SSID)">
                <input
                  id="cfg-ssid"
                  className="input"
                  spellCheck={false}
                  placeholder={config.wifiMode === "ap" ? `${device.codename}-ap` : undefined}
                  value={config.wifiSsid}
                  onChange={(e) => set("wifiSsid", e.target.value)}
                />
              </Field>
              <Field
                id="cfg-wifi-sec"
                label="Security"
                hint={wpa3Unavailable ? "WCN3990 cannot receive traffic with the protected management frames required by WPA3 only." : undefined}
              >
                <select
                  id="cfg-wifi-sec"
                  className="input"
                  value={config.wifiSecurity}
                  onChange={(e) => set("wifiSecurity", e.target.value as HeadlessConfig["wifiSecurity"])}
                >
                  <option value="wpa2">WPA2 / WPA3 transition</option>
                  <option value="wpa3" disabled={wpa3Unavailable}>WPA3 only</option>
                  <option value="open">Open</option>
                </select>
              </Field>
              {config.wifiSecurity !== "open" && (
                <Field
                  id="cfg-psk"
                  label="Passphrase"
                  hint={config.wifiMode === "ap" ? '8–63 ASCII characters (no double quotes ").' : undefined}
                >
                  <PasswordInput
                    id="cfg-psk"
                    labelName="Wi-Fi passphrase"
                    placeholder="8–63 characters"
                    value={config.wifiPsk}
                    onChange={(v) => set("wifiPsk", v)}
                  />
                </Field>
              )}
              <Field
                id="cfg-cc"
                label="Country"
                hint={
                  config.wifiMode === "ap" && config.wifiApBand === "5ghz"
                    ? "Required for 5 GHz AP (2-letter code, e.g. US, AU, DE)."
                    : "Two-letter code, e.g. US, AU, DE"
                }
              >
                <input
                  id="cfg-cc"
                  className="input font-mono uppercase placeholder:normal-case"
                  maxLength={2}
                  spellCheck={false}
                  placeholder={config.wifiMode === "ap" && config.wifiApBand === "5ghz" ? "Required (e.g. US)" : "Optional"}
                  value={config.wifiCountry}
                  onChange={(e) => set("wifiCountry", e.target.value.toUpperCase())}
                />
              </Field>
              {config.wifiMode === "ap" && (
                <>
                  <Field id="cfg-wifi-band" label="Band">
                    <select
                      id="cfg-wifi-band"
                      className="input"
                      value={config.wifiApBand}
                      onChange={(e) => set("wifiApBand", e.target.value as WifiApBand)}
                    >
                      {(Object.keys(WIFI_AP_BAND_CONFIG) as WifiApBand[]).map((b) => (
                        <option key={b} value={b}>
                          {distroMeta.apBandShowsChannel ? WIFI_AP_BAND_CONFIG[b].label : (b === "5ghz" ? "5 GHz" : "2.4 GHz")}
                        </option>
                      ))}
                    </select>
                  </Field>
                  <Field
                    id="cfg-wifi-ap-cidr"
                    label="AP IPv4 address"
                    hint={`Blank: ${DEFAULT_WIFI_AP_IP_CIDR} (DHCP hands out client IPs automatically).`}
                  >
                    <input
                      id="cfg-wifi-ap-cidr"
                      className="input font-mono"
                      spellCheck={false}
                      placeholder={DEFAULT_WIFI_AP_IP_CIDR}
                      value={config.wifiApIpCidr}
                      onChange={(e) => set("wifiApIpCidr", e.target.value)}
                    />
                  </Field>
                </>
              )}
            </div>
          )}
        </div>

        <Disclosure summary="More options">
          <div className="space-y-6 border-l border-line pl-4 sm:pl-5">
            <Group title="Locale">
              <Field id="cfg-tz" label="Timezone" className="sm:max-w-xs">
                <input
                  id="cfg-tz"
                  className="input font-mono"
                  spellCheck={false}
                  placeholder="UTC"
                  value={config.timezone}
                  onChange={(e) => set("timezone", e.target.value)}
                />
              </Field>
            </Group>

            <Group title="SSH">
              <Field id="cfg-pass" label="Password" hint="Blank keeps the default (headless) or key-only login." className="sm:max-w-xs">
                <PasswordInput
                  id="cfg-pass"
                  labelName="SSH password"
                  value={config.password}
                  onChange={(v) => set("password", v)}
                />
              </Field>
              <Check
                checked={config.disablePasswordAuth}
                disabled={keyCount === 0 && !config.disablePasswordAuth}
                onChange={(v) => set("disablePasswordAuth", v)}
                description={keyCount === 0 ? "Add an SSH public key first." : undefined}
              >
                Disable SSH password login
              </Check>
              {config.disablePasswordAuth && isPossibleFactoryUser(targetUser, knownFactoryUser) && !config.password && (
                <Check
                  checked={config.lockFactoryPassword}
                  onChange={(v) => set("lockFactoryPassword", v)}
                  description="Also stops the default password working on the USB serial console."
                >
                  Lock the factory <code>{knownFactoryUser ?? targetUser}</code> password
                </Check>
              )}
            </Group>

            <Group title="Static IPv4">
              <div className="grid gap-5 sm:grid-cols-2">
                <Field
                  id="cfg-static-target"
                  label="Address"
                  hint={
                    config.wifiEnabled && config.wifiMode === "ap"
                      ? "Static Ethernet IP can be used alongside Wi-Fi AP mode."
                      : undefined
                  }
                >
                  <select
                    id="cfg-static-target"
                    className="input"
                    value={config.staticIpTarget}
                    onChange={(e) => set("staticIpTarget", e.target.value as HeadlessConfig["staticIpTarget"])}
                  >
                    <option value="none">DHCP</option>
                    <option value="wired">Static on Ethernet</option>
                    <option value="wifi" disabled={!config.wifiEnabled || config.wifiMode === "ap"}>
                      Static on Wi-Fi
                    </option>
                  </select>
                </Field>
                {distroMeta.networkBackend === "netplan" && config.staticIpTarget === "wired" && (
                  <Field id="cfg-wired-glob" label="Interface">
                    <select
                      id="cfg-wired-glob"
                      className="input font-mono"
                      value={config.wiredMatchGlob}
                      onChange={(e) => set("wiredMatchGlob", e.target.value as "en*" | "eth*")}
                    >
                      <option value="en*">en*</option>
                      <option value="eth*">eth*</option>
                    </select>
                  </Field>
                )}
              </div>
              {config.staticIpTarget !== "none" && (
                <div className="grid gap-5 sm:grid-cols-3">
                  <Field id="cfg-cidr" label="Address / prefix">
                    <input
                      id="cfg-cidr"
                      className="input font-mono"
                      spellCheck={false}
                      placeholder="192.168.1.50/24"
                      value={config.staticIpCidr}
                      onChange={(e) => set("staticIpCidr", e.target.value)}
                    />
                  </Field>
                  <Field id="cfg-gw" label="Gateway">
                    <input
                      id="cfg-gw"
                      className="input font-mono"
                      spellCheck={false}
                      placeholder="192.168.1.1"
                      value={config.gateway}
                      onChange={(e) => set("gateway", e.target.value)}
                    />
                  </Field>
                  <Field id="cfg-dns" label="DNS">
                    <input
                      id="cfg-dns"
                      className="input font-mono"
                      spellCheck={false}
                      placeholder="1.1.1.1, 9.9.9.9"
                      value={config.dnsServers}
                      onChange={(e) => set("dnsServers", e.target.value)}
                    />
                  </Field>
                </div>
              )}
            </Group>

            {device.supportsChargeLimit && (
              <Group title="Battery">
                <Field
                  id="cfg-charge"
                  label="Charge limit"
                  hint="Keeps the battery healthy while the phone stays plugged in."
                  className="sm:max-w-xs"
                >
                  <select
                    id="cfg-charge"
                    className="input"
                    value={config.chargePreset}
                    onChange={(e) => handleChargePreset(e.target.value as ChargeLimitPreset)}
                  >
                    {(Object.keys(CHARGE_PRESET_VALUES) as Array<Exclude<ChargeLimitPreset, "custom">>).map((p) => (
                      <option key={p} value={p}>
                        {CHARGE_PRESET_VALUES[p].start}–{CHARGE_PRESET_VALUES[p].stop}%
                        {p === "server-safe" ? " (default)" : ""}
                      </option>
                    ))}
                    <option value="custom">Custom</option>
                  </select>
                </Field>
                {config.chargePreset === "custom" && (
                  <div className="grid max-w-sm grid-cols-2 gap-5">
                    <Field id="cfg-cstart" label="Start at %">
                      <input
                        id="cfg-cstart"
                        type="number"
                        min={20}
                        max={99}
                        className="input font-mono"
                        value={thresholds.start}
                        onChange={(e) => set("chargeStart", Number.parseInt(e.target.value, 10) || 20)}
                      />
                    </Field>
                    <Field id="cfg-cstop" label="Stop at %">
                      <input
                        id="cfg-cstop"
                        type="number"
                        min={21}
                        max={100}
                        className="input font-mono"
                        value={thresholds.stop}
                        onChange={(e) => set("chargeStop", Number.parseInt(e.target.value, 10) || 70)}
                      />
                    </Field>
                  </div>
                )}
              </Group>
            )}

            <Group title="Recipes">
              <p className="text-sm text-muted">Docker is preinstalled. Pick an optional recipe to deploy on first boot.</p>
              {kdeDesktopAvailable && (
                <>
                  <Switch
                    checked={config.kdeDesktop.enabled}
                    onChange={(enabled) => setKde({ enabled })}
                    description={`Optional tablet or desktop setup for ${DISTRO_LABELS[distro]}. Installs Plasma in the background on first boot and requires internet access.`}
                  >
                    KDE Plasma desktop (example)
                  </Switch>
                  {config.kdeDesktop.enabled && (
                    <div className="space-y-4">
                      <Check checked={config.kdeDesktop.autologin} onChange={(autologin) => setKde({ autologin })}>
                        Sign in to Plasma automatically as {targetUser}. Anyone with physical access can use this account.
                      </Check>
                      {!config.password.trim() && !config.kdeDesktop.autologin && (
                        <p className="text-sm text-muted">
                          Plasma needs a local password for manual sign-in. SSH keys cannot unlock the screen.
                        </p>
                      )}
                      <WorkloadArchivePin
                        idPrefix="cfg-kde"
                        pinnedRef={config.kdeDesktop.pinnedRef}
                        pinnedArchiveSha256={config.kdeDesktop.pinnedArchiveSha256}
                        manualPin={Boolean(config.kdeDesktop.manualPin)}
                        defaultRef={defaultKdeRef}
                        refPlaceholder={defaultKdeRef || "Tag or commit SHA"}
                        refHint="Release tag or 40-character commit SHA containing examples/kde-desktop/setup.sh."
                        onUpdate={setKde}
                        onResolvingChange={setKdeResolving}
                      />
                    </div>
                  )}
                </>
              )}
              <Switch
                checked={!frigateUnavailable && config.frigate.enabled}
                disabled={frigateUnavailable}
                onChange={(enabled) =>
                  setFrigate({
                    enabled,
                    ...(enabled && !deviceSupportsInternalCameras ? { cameraMode: "external-only" } : {}),
                  })
                }
                description={
                  frigateDistroUnsupported ? (
                    <>
                      Currently Debian-only (<code>examples/frigate/setup.sh</code> uses APT). Docker is preinstalled on{" "}
                      {DISTRO_LABELS[distro]} if you want to run Frigate manually.
                    </>
                  ) : !deviceSupportsFrigate ? (
                    <>
                      Unavailable on {device.name} ({device.codename}) — <code>{device.soc}</code>: the Frigate NVR
                      preset requires a supported Pixel Tensor Edge TPU or Pixel 4 (Qualcomm Venus 5.4) profile. Docker is
                      still preinstalled for your own containers.
                    </>
                  ) : frigateBlockedTag ? (
                    isFlame ? (
                      <>
                        Unavailable on {frigateBlockedTag}: this release predates Pixel 4 (flame) external-RTSP +
                        Qualcomm Venus 5.4 Frigate support. Choose v0.6.0 or later, or a current local build.
                      </>
                    ) : isLga ? (
                      <>
                        Unavailable on {frigateBlockedTag}: this release predates Tensor G5 (rango) Frigate support.
                        Choose v0.4.0 or later, or a current local build.
                      </>
                    ) : (
                      <>
                        Unavailable on {frigateBlockedTag}: this release predates the Frigate example and the camera, TPU
                        and encoder helpers it needs. Choose v0.2.0 or later, or a current local build.
                      </>
                    )
                  ) : isFlame ? (
                    "Pulls the upstream Frigate container on first boot for external RTSP cameras (multi-core CPU detection + automatic Qualcomm Venus 5.4 H.264 hardware decode)."
                  ) : (
                    "Pulls the upstream Frigate container on first boot, after SSH is up."
                  )
                }
              >
                Set up Frigate NVR
              </Switch>
              <p className="text-[13px] text-faint">
                Frigate is a third-party MIT-licensed project, not affiliated with headless-phone. No Frigate binaries are
                redistributed here.
              </p>
              {!frigateUnavailable && config.frigate.enabled && (
                <div className="space-y-4">
                  <div className="grid gap-5 sm:grid-cols-2">
                    <Field
                      id="cfg-frig-mode"
                      label="Cameras"
                      hint={
                        !deviceSupportsInternalCameras
                          ? isFlame
                            ? "External RTSP cameras only — Pixel 4 uses Qualcomm Venus 5.4 H.264 hardware decode + multi-core CPU detection."
                            : "No verified internal phone camera presets for this device yet."
                          : undefined
                      }
                    >
                      <select
                        id="cfg-frig-mode"
                        className="input"
                        value={deviceSupportsInternalCameras ? config.frigate.cameraMode : "external-only"}
                        onChange={(e) => setFrigate({ cameraMode: e.target.value as "internal" | "external-only" })}
                      >
                        {deviceSupportsInternalCameras && <option value="internal">Phone cameras</option>}
                        <option value="external-only">External RTSP only</option>
                      </select>
                    </Field>
                    {deviceSupportsInternalCameras && config.frigate.cameraMode === "internal" && (
                      <Field id="cfg-frig-cams" label="Lenses">
                        <select
                          id="cfg-frig-cams"
                          className="input"
                          value={config.frigate.cameras}
                          onChange={(e) => setFrigate({ cameras: e.target.value })}
                        >
                          {device.cameras.map((cam) => (
                            <option key={cam.id} value={cam.id}>
                              {cam.label}
                            </option>
                          ))}
                        </select>
                      </Field>
                    )}
                  </div>
                  <WorkloadArchivePin
                    idPrefix="cfg-frig"
                    pinnedRef={config.frigate.pinnedRef}
                    pinnedArchiveSha256={config.frigate.pinnedArchiveSha256}
                    manualPin={Boolean(config.frigate.manualPin)}
                    defaultRef={defaultFrigateRef}
                    refPlaceholder={
                      isFlame
                        ? selectedReleaseTag && supportsFlameFrigateForRef(selectedReleaseTag) !== false
                          ? selectedReleaseTag
                          : "v0.6.0"
                        : selectedReleaseTag || (isLga ? "v0.4.0" : "v0.3.0")
                    }
                    refHint={
                      isFlame
                        ? "Pixel 4 (flame) Frigate support requires v0.6.0+ or a matching 40-char commit SHA."
                        : isLga
                          ? "Tensor G5 (rango) Frigate support requires v0.4.0+ or a matching commit SHA."
                          : "Must match the selected rootfs release series (v0.2.x vs v0.3.0+)."
                    }
                    onUpdate={(patch) => {
                      onChangeRef.current((cur) => ({ ...cur, frigate: { ...cur.frigate, ...patch } }));
                    }}
                    onResolvingChange={setFrigateResolving}
                  />
                </div>
              )}

              <div className="space-y-4 border-t border-line pt-4">
                <Switch
                  checked={kismetAvailable && config.kismet.enabled}
                  disabled={!kismetAvailable}
                  onChange={(enabled) => setKismet({ enabled })}
                  description={
                    kismetDistroUnsupported ? (
                      <>
                        Currently Debian-only (<code>examples/kismet/setup.sh</code> installs from the Debian Kismet APT
                        repository).
                      </>
                    ) : !device.supportsKismet ? (
                      <>Unavailable on {device.name} ({device.codename}).</>
                    ) : (
                      "Installs upstream Kismet over your Wi-Fi or Ethernet connection on first boot, after SSH is up. Passive observation and defensive WIDS only (no packet capture)."
                    )
                  }
                >
                  Set up Kismet RF Observer &amp; WIDS
                </Switch>
                <p className="text-[13px] text-faint">
                  Kismet is a third-party GPL-2.0 project, not affiliated with headless-phone. No Kismet binaries are
                  redistributed here.
                </p>
                {kismetAvailable && config.kismet.enabled && (
                  <div className="space-y-4">
                    <Field
                      id="cfg-kismet-access"
                      label="Web UI access"
                      hint={
                        config.kismet.webAccess === "lan"
                          ? "Pre-provisions a random login in /etc/headless-kismet/admin.creds; serves plaintext HTTP on port 2501 (trusted networks only)."
                          : "Recommended: binds 127.0.0.1:2501 only so credentials stay encrypted over SSH port forwarding."
                      }
                      className="sm:max-w-sm"
                    >
                      <select
                        id="cfg-kismet-access"
                        className="input"
                        value={config.kismet.webAccess}
                        onChange={(e) => setKismet({ webAccess: e.target.value as KismetWebAccessMode })}
                      >
                        <option value="loopback">Localhost only (127.0.0.1:2501, SSH tunnel — recommended)</option>
                        <option value="lan">Wi-Fi / LAN (0.0.0.0:2501, plaintext HTTP + generated login)</option>
                      </select>
                    </Field>
                    <Check
                      checked={config.kismet.wifiScan}
                      onChange={(wifiScan) => setKismet({ wifiScan })}
                      description="Scans nearby Wi-Fi APs on internal wlan0 while staying connected to your Wi-Fi network."
                    >
                      Scan nearby Wi-Fi APs (internal <code>wlan0</code>)
                    </Check>
                    <Check
                      checked={config.kismet.enableBluetooth}
                      onChange={(enableBluetooth) => setKismet({ enableBluetooth })}
                      description="Opt in to active Linux HCI Bluetooth / BLE discovery on onboard hci0."
                    >
                      Enable Bluetooth / BLE discovery (<code>hci0</code>)
                    </Check>
                    <WorkloadArchivePin
                      idPrefix="cfg-kismet"
                      pinnedRef={config.kismet.pinnedRef}
                      pinnedArchiveSha256={config.kismet.pinnedArchiveSha256}
                      manualPin={Boolean(config.kismet.manualPin)}
                      defaultRef={defaultKismetRef}
                      refPlaceholder={kismetRefPlaceholder}
                      refHint="Release tag (>= v0.5.0) or 40-char commit SHA with examples/kismet/setup.sh."
                      onUpdate={(patch) => {
                        onChangeRef.current((cur) => ({ ...cur, kismet: { ...cur.kismet, ...patch } }));
                      }}
                      onResolvingChange={setKismetResolving}
                    />
                  </div>
                )}
              </div>

              <div className="space-y-4 border-t border-line pt-4">
                <Switch
                  checked={config.t3os.enabled}
                  onChange={(enabled) => setT3os({ enabled })}
                  description="Installs isolated virtual X11 agent screens (Xvnc/Openbox + desktop MCP), nftables firewall, Tailscale, and native arm64 T3 Code, Claude Code, and Codex on first boot (Debian 13 & Arch Linux ARM)."
                >
                  Set up t3os Agent Host (unofficial arm64 port)
                </Switch>
                <p className="text-[13px] text-faint">
                  Unofficial community arm64 port of pingdotgg/t3os (MIT), not affiliated with or endorsed by T3 Tools
                  Inc. Agent binaries are downloaded directly from their makers on first boot.
                </p>
                {config.t3os.enabled && (
                  <div className="space-y-4">
                    <Check
                      checked={config.t3os.includeDesktop}
                      onChange={(includeDesktop) => setT3os({ includeDesktop })}
                      description="Per-session Xvnc + Openbox displays, Chrome/Chromium, and desktop MCP server (RAM-capped for phone hardware)."
                    >
                      Install isolated virtual agent screens
                    </Check>
                    <Check
                      checked={config.t3os.enableFirewall}
                      onChange={(enableFirewall) => setT3os({ enableFirewall })}
                      description="Blocks unsolicited internet traffic while allowing LAN, tailnet, and usb0 (when USB gadget networking is configured)."
                    >
                      Enable nftables firewall (<code>t3os-firewall</code>)
                    </Check>
                    <Check
                      checked={config.t3os.installTailscale}
                      onChange={(installTailscale) => setT3os({ installTailscale })}
                      description="Installs Tailscale and grants the operator user access to tailscale serve."
                    >
                      Install Tailscale
                    </Check>
                    <WorkloadArchivePin
                      idPrefix="cfg-t3os"
                      pinnedRef={config.t3os.pinnedRef}
                      pinnedArchiveSha256={config.t3os.pinnedArchiveSha256}
                      manualPin={Boolean(config.t3os.manualPin)}
                      defaultRef={defaultT3osRef}
                      refPlaceholder={t3osRefPlaceholder}
                      refHint="Release tag (>= v0.9.0) or 40-char commit SHA containing examples/t3os/setup.sh."
                      onUpdate={setT3os}
                      onResolvingChange={setT3osResolving}
                    />
                  </div>
                )}
              </div>
            </Group>
          </div>
        </Disclosure>

        {otherErrors.length > 0 && (
          <ul role="alert" className="space-y-1 text-sm text-danger">
            {otherErrors.map((e) => (
              <li key={e}>{e}</li>
            ))}
          </ul>
        )}
        {config.customize && validation.warnings.length > 0 && (
          <ul className="space-y-1 text-sm text-warn">
            {validation.warnings.map((w) => (
              <li key={w}>{w}</li>
            ))}
          </ul>
        )}
      </div>
    </Section>
  );
}

interface WorkloadArchivePinProps {
  idPrefix: string;
  pinnedRef: string;
  pinnedArchiveSha256: string;
  manualPin: boolean;
  defaultRef: string;
  refPlaceholder: string;
  refHint: string;
  onUpdate: (patch: { pinnedRef?: string; pinnedArchiveSha256?: string; manualPin?: boolean }) => void;
  onResolvingChange: (resolving: boolean) => void;
}

function WorkloadArchivePin({
  idPrefix,
  pinnedRef,
  pinnedArchiveSha256,
  manualPin,
  defaultRef,
  refPlaceholder,
  refHint,
  onUpdate,
  onResolvingChange,
}: WorkloadArchivePinProps) {
  const onUpdateRef = useRef(onUpdate);
  onUpdateRef.current = onUpdate;
  const onResolvingChangeRef = useRef(onResolvingChange);
  onResolvingChangeRef.current = onResolvingChange;

  const pinnedRefLatest = useRef(pinnedRef);
  pinnedRefLatest.current = pinnedRef;

  const [resolving, setResolving] = useState(false);
  const [resolveError, setResolveError] = useState<string | null>(null);
  const [retryToken, setRetryToken] = useState(0);
  const [manualExpanded, setManualExpanded] = useState(false);

  const cleanRef = pinnedRef.trim();
  const cleanSha = pinnedArchiveSha256.trim();
  const hasValidPin = PINNED_REF_RE.test(cleanRef) && SHA256_HEX_RE.test(cleanSha);

  // Auto-populate pinnedRef from the active or latest compatible GitHub release until the user edits it manually.
  // Because `manualPin` lives in config, this survives Step 0 -> Step 1 -> Step 0 remounts and never snaps back
  // when the user clears the input field.
  useEffect(() => {
    if (!defaultRef || manualPin) return;
    if (cleanRef !== defaultRef) {
      onUpdateRef.current({ pinnedRef: defaultRef, pinnedArchiveSha256: "" });
    }
  }, [defaultRef, cleanRef, manualPin]);

  // Automatically resolve the source archive SHA-256 for any valid tag or 40-char commit SHA when SHA is empty.
  useEffect(() => {
    if (!PINNED_REF_RE.test(cleanRef) || cleanSha !== "") {
      setResolving(false);
      onResolvingChangeRef.current(false);
      if (cleanSha !== "") setResolveError(null);
      return;
    }

    let cancelled = false;
    setResolving(true);
    setResolveError(null);
    onResolvingChangeRef.current(true);

    // Debounce manual typing slightly so we don't fire partial tag lookups mid-keystroke.
    const delayMs = manualPin ? 300 : 0;
    const timer = setTimeout(() => {
      void fetchArchiveSha256(cleanRef)
        .then((res) => {
          if (cancelled || pinnedRefLatest.current.trim() !== cleanRef) return;
          setResolveError(null);
          onUpdateRef.current({ pinnedArchiveSha256: res.sha256 });
        })
        .catch((err) => {
          if (cancelled) return;
          setResolveError(err instanceof Error ? err.message : String(err));
          setManualExpanded(true);
        })
        .finally(() => {
          if (!cancelled) {
            setResolving(false);
            onResolvingChangeRef.current(false);
          }
        });
    }, delayMs);

    return () => {
      cancelled = true;
      clearTimeout(timer);
      onResolvingChangeRef.current(false);
    };
  }, [cleanRef, cleanSha, manualPin, retryToken]);

  const showManualFields = manualExpanded || (!hasValidPin && !resolving);

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        {resolving ? (
          <p className="text-[13px] text-muted">
            Resolving source archive SHA-256 for <code className="font-mono">{cleanRef}</code>…
          </p>
        ) : hasValidPin ? (
          <p className="text-[13px] text-ok">
            Source archive pinned: <code className="font-mono">{cleanRef}</code>{" "}
            <span className="text-faint">
              (SHA-256 <code className="font-mono">{cleanSha.slice(0, 12)}…</code>)
            </span>
          </p>
        ) : resolveError ? (
          <div className="flex flex-wrap items-center gap-3 text-[13px] text-danger">
            <span>{resolveError}</span>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => setRetryToken((t) => t + 1)}
            >
              Retry
            </button>
          </div>
        ) : (
          <span />
        )}
        {hasValidPin && (
          <button
            type="button"
            className="btn btn-text text-[13px]"
            aria-expanded={showManualFields}
            onClick={() => setManualExpanded((v) => !v)}
          >
            {showManualFields ? "Hide archive pin" : "Customize tag/SHA"}
          </button>
        )}
      </div>

      {showManualFields && (
        <div className="grid gap-5 pt-1 sm:grid-cols-2">
          <Field id={`${idPrefix}-ref`} label="Pinned tag or commit" hint={refHint}>
            <input
              id={`${idPrefix}-ref`}
              className="input font-mono"
              spellCheck={false}
              placeholder={refPlaceholder}
              value={pinnedRef}
              onChange={(e) => {
                setManualExpanded(true);
                setResolveError(null);
                onUpdate({ pinnedRef: e.target.value, pinnedArchiveSha256: "", manualPin: true });
              }}
            />
          </Field>
          <Field id={`${idPrefix}-sha`} label="Source archive SHA-256">
            <input
              id={`${idPrefix}-sha`}
              className="input font-mono"
              spellCheck={false}
              placeholder="64 hex characters (auto-resolved)"
              value={pinnedArchiveSha256}
              onChange={(e) => {
                setManualExpanded(true);
                setResolveError(null);
                onUpdate({ pinnedArchiveSha256: e.target.value, manualPin: true });
              }}
            />
          </Field>
        </div>
      )}
    </div>
  );
}

function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <fieldset className="min-w-0 space-y-4">
      <legend className="mb-3 text-[13px] font-semibold tracking-wide text-faint uppercase">{title}</legend>
      {children}
    </fieldset>
  );
}
