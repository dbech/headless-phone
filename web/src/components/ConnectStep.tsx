import { useEffect, useState, type ReactNode } from "react";
import { autoBootctrlMinReleaseLabel } from "../config/schema";
import { describeWebUsbError, type WebUsbFastbootClient } from "../fastboot/client";
import type { SlotName } from "../fastboot/guardrails";
import { getPreflightBlockingErrorsForSlot, runFastbootPreflight, type PreflightReport } from "../fastboot/preflight";
import {
  DEFAULT_DISTRO,
  DISTRO_LABELS,
  getEffectiveVerificationStatus,
  isExperimentalDistroInstall,
  matchesDeviceProduct,
  type DeviceProfile,
  type Distro,
} from "../types/devices";
import type { BrowserEnvironment } from "./Environment";
import { Check, Disclosure, Notice, StepTitle, cx } from "./ui";

interface Props {
  device: DeviceProfile;
  env: BrowserEnvironment;
  webUsbSupported: boolean;
  client: WebUsbFastbootClient;
  preflight: PreflightReport | null;
  targetSlot: SlotName;
  includeUserdata: boolean;
  isSwitchingSlot: boolean;
  needsBootloaderGate: boolean;
  needsVbmetaGate: boolean;
  needsExperimentalGate: boolean;
  distro?: Distro;
  autoBootctrlSupport?: boolean | null;
  selectedReleaseTag?: string | null;
  gatesSatisfied: boolean;
  bootloaderRiskAcked: boolean;
  vbmetaAttested: boolean;
  sharedUserdataAcked: boolean;
  experimentalDeviceAcked: boolean;
  onBusyChange: (busy: boolean) => void;
  onBeginPreflight: () => number;
  onCommitPreflight: (epoch: number, expectedCodename: string, report: PreflightReport) => boolean;
  onInvalidatePreflight: () => void;
  onTargetSlotChange: (slot: SlotName) => void;
  onBootloaderRiskAckedChange: (val: boolean) => void;
  onVbmetaAttestedChange: (val: boolean) => void;
  onSharedUserdataAckedChange: (val: boolean) => void;
  onExperimentalDeviceAckedChange: (val: boolean) => void;
  onOpenCliExport: () => void;
  onBack: () => void;
  onNext: () => void;
}

export function ConnectStep({
  device,
  env,
  webUsbSupported,
  client,
  preflight,
  targetSlot,
  includeUserdata,
  isSwitchingSlot,
  needsBootloaderGate,
  needsVbmetaGate,
  needsExperimentalGate,
  distro = DEFAULT_DISTRO,
  autoBootctrlSupport,
  selectedReleaseTag,
  gatesSatisfied,
  bootloaderRiskAcked,
  vbmetaAttested,
  sharedUserdataAcked,
  experimentalDeviceAcked,
  onBusyChange,
  onBeginPreflight,
  onCommitPreflight,
  onInvalidatePreflight,
  onTargetSlotChange,
  onBootloaderRiskAckedChange,
  onVbmetaAttestedChange,
  onSharedUserdataAckedChange,
  onExperimentalDeviceAckedChange,
  onOpenCliExport,
  onBack,
  onNext,
}: Props) {
  const [busy, setBusy] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const setConnectBusy = (next: boolean) => {
    setBusy(next);
    onBusyChange(next);
  };

  useEffect(() => {
    return () => {
      onBusyChange(false);
    };
  }, [onBusyChange]);

  const handleConnect = async () => {
    const epoch = onBeginPreflight();
    const targetCodename = device.codename;
    setConnectBusy(true);
    setErrorMsg(null);
    setStatusMsg("Waiting for you to pick the phone…");
    try {
      await client.requestAndConnect();
      setStatusMsg("Running read-only checks…");
      const report = await runFastbootPreflight(client, device, distro, !includeUserdata);
      const committed = onCommitPreflight(epoch, targetCodename, report);
      if (committed) {
        setStatusMsg(null);
      }
    } catch (err) {
      setErrorMsg(describeWebUsbError(err));
      setStatusMsg(null);
    } finally {
      setConnectBusy(false);
    }
  };

  const handleRebootToBootloader = async () => {
    setConnectBusy(true);
    setErrorMsg(null);
    try {
      await client.rebootBootloader();
      onInvalidatePreflight();
      setStatusMsg("Restarting into the bootloader. Wait about 5 seconds, then connect again.");
    } catch (err) {
      setErrorMsg(describeWebUsbError(err));
    } finally {
      setConnectBusy(false);
    }
  };

  const handleDisconnect = async () => {
    await client.disconnect();
    onInvalidatePreflight();
    setStatusMsg(null);
    setErrorMsg(null);
  };

  const connectLabel = preflight ? "Reconnect" : "Connect phone";
  const productMatched = preflight !== null && matchesDeviceProduct(preflight.product, device);
  const slotBlockingErrors = preflight ? getPreflightBlockingErrorsForSlot(preflight, targetSlot) : [];
  const hint = gatesSatisfied
    ? null
    : !preflight
      ? "Connect the phone to continue."
      : slotBlockingErrors.length > 0
        ? "Resolve the problems above to continue."
        : "Tick every confirmation to continue.";

  return (
    <div className="space-y-8">
      <StepTitle title="Connect" />

      <section className="space-y-4">
        <ol className="list-decimal space-y-1.5 pl-5 marker:text-faint">
          {device.fastbootEntrySteps.map((step) => (
            <li key={step}>{step}</li>
          ))}
        </ol>
        <p className="text-sm text-faint">The bootloader must be unlocked.</p>

        <Disclosure summary="USB driver help">
          <div className="space-y-4 text-sm text-muted">
            <DriverNote title="Windows" detected={env.os === "windows"}>
              {device.usbVendorId === "0fce" ? (
                <>
                  Install the Sony Xperia USB driver, or use Zadig to bind WinUSB to{" "}
                  <code>{device.fastbootInterfaceLabel}</code> (<code>{device.usbVendorId}:{device.usbProductId}</code>
                  ). Close <code>adb</code>, <code>fastboot</code> and Android Studio so they don't hold the device.
                </>
              ) : (
                <>
                  Install the Google USB Driver, or use Zadig to bind WinUSB to{" "}
                  <code>{device.fastbootInterfaceLabel}</code> (<code>{device.usbVendorId}:{device.usbProductId}</code>
                  ). Close <code>adb</code>, <code>fastboot</code> and Android Studio so they don't hold the device.
                </>
              )}
            </DriverNote>
            <DriverNote title="Linux" detected={env.os === "linux"}>
              Allow your user to access your phone's USB vendor ID, then reload udev and replug the phone:
              <pre className="codeblock mt-2">
                {`SUBSYSTEM=="usb", ATTR{idVendor}=="${device.usbVendorId}", MODE="0666", GROUP="plugdev"`}
              </pre>
            </DriverNote>
            <DriverNote title="macOS" detected={env.os === "macos"}>
              No driver needed.
            </DriverNote>
          </div>
        </Disclosure>

        <div className="flex flex-wrap items-center gap-3 pt-2">
          <button
            type="button"
            className={cx("btn", preflight ? "btn-secondary" : "btn-primary")}
            disabled={!webUsbSupported || busy}
            onClick={() => void handleConnect()}
          >
            {busy ? "Connecting…" : connectLabel}
          </button>
          {preflight && (
            <button type="button" className="btn btn-text" disabled={busy} onClick={() => void handleDisconnect()}>
              Disconnect
            </button>
          )}
        </div>

        {!webUsbSupported && (
          <p className="text-sm text-muted">
            This browser can't use WebUSB.{" "}
            <button type="button" className="btn btn-text" onClick={onOpenCliExport}>
              Export for CLI
            </button>{" "}
            instead.
          </p>
        )}
        {statusMsg && (
          <p role="status" className="text-sm text-muted">
            {statusMsg}
          </p>
        )}
        {errorMsg && (
          <Notice tone="danger" role="alert" title="Couldn't connect">
            {errorMsg}
          </Notice>
        )}
      </section>

      {preflight && (
        <>
          <section className="border-t border-line pt-6">
            <h2 className="mb-3 text-base font-semibold">Phone</h2>
            <dl className="kv">
              <dt>Model</dt>
              <dd className="font-mono">{preflight.product || "unknown"}</dd>
              <dt>Serial</dt>
              <dd className="font-mono">{preflight.serialno || "unknown"}</dd>
              <dt>Current slot</dt>
              <dd className="font-mono">{preflight.currentSlot ?? "unknown"}</dd>
              <dt>Install to slot</dt>
              <dd>
                <div role="radiogroup" aria-label="Target slot" className="flex flex-wrap gap-x-5 gap-y-1">
                  {(["a", "b"] as const).map((slot) => (
                    <label key={slot} className="inline-flex cursor-pointer items-center gap-2">
                      <input
                        type="radio"
                        name="target-slot"
                        checked={targetSlot === slot}
                        onChange={() => onTargetSlotChange(slot)}
                      />
                      <span className="font-mono">{slot}</span>
                      {preflight.recommendedSlot === slot && (
                        <>
                          {" "}
                          <span className="text-faint">recommended</span>
                        </>
                      )}
                    </label>
                  ))}
                </div>
              </dd>
              <dt>Bootloader</dt>
              <dd className="font-mono">{preflight.versionBootloader || "unknown"}</dd>
              <dt>Unlocked</dt>
              <dd>{preflight.unlocked ? "Yes" : "No"}</dd>
            </dl>
          </section>

          <section className="border-t border-line pt-6">
            <h2 className="mb-3 text-base font-semibold">Checks</h2>
            <ul className="space-y-2 text-sm">
              <CheckRow status={productMatched ? "pass" : "fail"}>
                Phone is a {device.name} (
                {productMatched && preflight.product.trim() !== device.codename
                  ? `${device.codename} · ${preflight.product.trim()}`
                  : device.codename}
                )
              </CheckRow>
              <CheckRow status={preflight.unlocked ? "pass" : "fail"}>Bootloader is unlocked</CheckRow>
              <CheckRow status={preflight.isUserspace ? "fail" : "pass"}>
                {preflight.isUserspace ? "Phone is in fastbootd, not the bootloader" : "Phone is in bootloader fastboot mode"}
              </CheckRow>
              <CheckRow
                status={
                  preflight.bootloaderAllowlistStatus === "matched" && !isSwitchingSlot ? "pass" : "warn"
                }
              >
                {preflight.bootloaderAllowlistStatus === "matched"
                  ? isSwitchingSlot
                    ? `Active slot ${preflight.currentSlot ?? "?"} bootloader (${preflight.versionBootloader}) is supported, but target slot ${targetSlot}'s bootloader couldn't be checked in fastboot`
                    : preflight.currentSlot
                      ? `Bootloader on slot ${preflight.currentSlot} is supported (${preflight.versionBootloader})`
                      : `Bootloader version is supported (${preflight.versionBootloader})`
                  : preflight.bootloaderAllowlistStatus === "mismatched"
                    ? isSwitchingSlot
                      ? `Bootloader on active slot ${preflight.currentSlot ?? "?"} (${preflight.versionBootloader || "unknown"}) is untested, and target slot ${targetSlot}'s bootloader couldn't be checked`
                      : `Bootloader on active slot ${preflight.currentSlot ?? "?"} (${preflight.versionBootloader || "unknown"}) is untested`
                    : device.verificationStatus === "verified"
                      ? `Bootloader on slot ${preflight.currentSlot ?? "?"} (${preflight.versionBootloader || "unknown"}) — automatic boot-success marking not enabled yet`
                      : "Experimental device — no verified bootloader list"}
              </CheckRow>
            </ul>

            {device.bootctrlBackend === "devinfo" &&
              autoBootctrlSupport !== false &&
              (preflight.bootloaderAllowlistStatus === "matched" ||
                isSwitchingSlot ||
                !preflight.versionBootloader.trim()) && (
                <div className="mt-4">
                  <Notice tone="warn" title="Keep both A/B bootloader slots aligned">
                    {isSwitchingSlot ? (
                      <>
                        Fastboot only reports the active slot ({preflight.currentSlot ?? "?"}:{" "}
                        <code>{preflight.versionBootloader.trim() || "unknown"}</code>), not target slot{" "}
                        <code>{targetSlot}</code>. If target slot <code>{targetSlot}</code> carries an allowlisted
                        bootloader, automatic <code>devinfo</code> boot-success marking will advance one-way
                        anti-rollback counters on first boot, which can leave an older bootloader on slot{" "}
                        <code>{preflight.currentSlot ?? "?"}</code> unbootable. Align both slots first (for example
                        with <code>tools/update-firmware.py</code>) if they differ.
                      </>
                    ) : !preflight.versionBootloader.trim() ? (
                      <>
                        Fastboot did not report the active slot ({preflight.currentSlot ?? targetSlot}) bootloader
                        version. If Linux boots on an allowlisted bootloader, automatic <code>devinfo</code>{" "}
                        boot-success marking will advance one-way anti-rollback counters on the next boot, which can
                        leave the inactive slot unbootable if it still has an older bootloader. Align both slots first
                        (for example with <code>tools/update-firmware.py</code>) if they differ.
                      </>
                    ) : (
                      <>
                        Fastboot only reports the active slot ({preflight.currentSlot ?? targetSlot}:{" "}
                        <code>{preflight.versionBootloader}</code>). Automatic <code>devinfo</code> boot-success
                        marking advances one-way anti-rollback counters on the next boot, which can leave the inactive
                        slot unbootable if it still has an older bootloader. Align both slots first (for example with{" "}
                        <code>tools/update-firmware.py</code>) if they differ.
                      </>
                    )}
                  </Notice>
                </div>
              )}

            {slotBlockingErrors.length > 0 && (
              <div role="alert" className="mt-4 space-y-2 text-sm text-danger">
                {slotBlockingErrors.map((e) => (
                  <p key={e}>{e}</p>
                ))}
                {preflight.isUserspace && (
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    disabled={busy}
                    onClick={() => void handleRebootToBootloader()}
                  >
                    Restart into bootloader
                  </button>
                )}
              </div>
            )}
            {preflight.warnings.length > 0 && (
              <div className="mt-4 space-y-2 text-sm text-warn">
                {preflight.warnings.map((w) => (
                  <p key={w}>{w}</p>
                ))}
              </div>
            )}
          </section>

          {(needsBootloaderGate || needsVbmetaGate || needsExperimentalGate || includeUserdata) && (
            <section className="border-t border-line pt-6">
              <h2 className="mb-4 text-base font-semibold">Confirm</h2>
              <div className="space-y-4">
                {needsBootloaderGate && (
                  <Check checked={bootloaderRiskAcked} onChange={onBootloaderRiskAckedChange}>
                    {device.preferDefaultSlot && targetSlot !== device.defaultSlot ? (
                      <>
                        Slot <code>{targetSlot}</code> is kept as the stock Android fallback on {device.name} (
                        <code>{device.codename}</code>).
                        {isSwitchingSlot ? (
                          <>
                            {" "}
                            Slot <code>{targetSlot}</code> also isn't the currently active slot (slot{" "}
                            <code>{preflight.currentSlot}</code> is active), so slot <code>{targetSlot}</code>'s
                            bootloader couldn't be checked in fastboot
                            {preflight.bootloaderAllowlistStatus === "mismatched" ? (
                              <>
                                {" "}
                                (and active slot <code>{preflight.currentSlot}</code>'s bootloader{" "}
                                <code>{preflight.versionBootloader || "unknown"}</code> is untested)
                              </>
                            ) : null}
                            .
                          </>
                        ) : preflight.bootloaderAllowlistStatus === "mismatched" ? (
                          <>
                            {" "}
                            Active slot <code>{targetSlot}</code>'s bootloader (
                            <code>{preflight.versionBootloader || "unknown"}</code>) is also untested, so automatic
                            boot-success marking won't run and the phone may fail to boot or roll back after a few
                            reboots.
                          </>
                        ) : null}{" "}
                        Select slot <code>{device.defaultSlot}</code> to keep stock Android intact, or continue anyway
                        to intentionally overwrite slot <code>{targetSlot}</code>.
                      </>
                    ) : device.preferInactiveSlot && preflight.currentSlot !== null ? (
                      targetSlot !== preflight.recommendedSlot ? (
                        <>
                          Slot <code>{targetSlot}</code> (
                          <code>slot-successful:{targetSlot}={preflight.slots[targetSlot].successful}</code>) is not the
                          recommended target slot for {device.name} (<code>{device.codename}</code>) and may hold your
                          stock Android fallback. Select slot <code>{preflight.recommendedSlot}</code> (
                          <code>
                            slot-successful:{preflight.recommendedSlot}=
                            {preflight.slots[preflight.recommendedSlot].successful}
                          </code>
                          ) unless you intentionally want to overwrite slot <code>{targetSlot}</code>.
                        </>
                      ) : isSwitchingSlot ? (
                        <>
                          Confirm flashing inactive slot <code>{targetSlot}</code> (
                          <code>slot-successful:{targetSlot}={preflight.slots[targetSlot].successful}</code>) and
                          activating it after flashing. Active slot <code>{preflight.currentSlot}</code> (
                          <code>
                            slot-successful:{preflight.currentSlot}={preflight.slots[preflight.currentSlot].successful}
                          </code>
                          ) boot images will remain untouched. Verify slot <code>{targetSlot}</code> is your chosen test
                          slot, not your stock fallback.
                        </>
                      ) : (
                        <>
                          Confirm flashing active slot <code>{targetSlot}</code> (
                          <code>slot-successful:{targetSlot}={preflight.slots[targetSlot].successful}</code>; other slot{" "}
                          <code>{targetSlot === "a" ? "b" : "a"}</code> is{" "}
                          <code>
                            slot-successful:{targetSlot === "a" ? "b" : "a"}=
                            {preflight.slots[targetSlot === "a" ? "b" : "a"].successful}
                          </code>
                          ). Verify slot <code>{targetSlot}</code> is your chosen test slot so your stock Android
                          fallback slot stays intact.
                        </>
                      )
                    ) : device.preferDefaultSlot && isSwitchingSlot ? (
                      <>
                        Slot <code>{targetSlot}</code> isn't the currently active slot (slot{" "}
                        <code>{preflight.currentSlot}</code> is active), so slot <code>{targetSlot}</code>'s bootloader
                        couldn't be checked in fastboot
                        {preflight.bootloaderAllowlistStatus === "mismatched" ? (
                          <>
                            {" "}
                            (and active slot <code>{preflight.currentSlot}</code>'s bootloader{" "}
                            <code>{preflight.versionBootloader || "unknown"}</code> is untested)
                          </>
                        ) : null}
                        . Installing to slot <code>{targetSlot}</code> preserves slot{" "}
                        <code>{preflight.currentSlot}</code> as a stock fallback and activates slot{" "}
                        <code>{targetSlot}</code> after flashing.
                      </>
                    ) : isSwitchingSlot && preflight.bootloaderAllowlistStatus === "mismatched" ? (
                      <>
                        Slot <code>{targetSlot}</code> isn't the active slot (its bootloader couldn't be checked and it
                        may fail to boot) and the active bootloader (
                        <code>{preflight.versionBootloader || "unknown"}</code>) is untested. Keep slot{" "}
                        <code>{preflight.currentSlot}</code> selected if you're unsure, or continue anyway.
                      </>
                    ) : isSwitchingSlot ? (
                      <>
                        Slot <code>{targetSlot}</code> isn't the active slot, so its bootloader couldn't be checked and
                        it may fail to boot. Keep slot <code>{preflight.currentSlot}</code> selected if you're unsure,
                        or continue anyway.
                      </>
                    ) : (
                      <>
                        Continue with untested bootloader (<code>{preflight.versionBootloader || "unknown"}</code>);
                        the phone may fail to boot or roll back after a few reboots.
                      </>
                    )}
                  </Check>
                )}
                {needsVbmetaGate && (
                  <Check checked={vbmetaAttested} onChange={onVbmetaAttestedChange}>
                    AVB verification is already disabled on slot <code>{targetSlot}</code> (for example from a previous{" "}
                    <code>headless-phone</code> install). For a first install over stock Android
                    {device.soc === "gs101" || device.soc === "lga" ? "/GrapheneOS" : ""}, go back and set Verified Boot to Automatic under Image
                    options.
                    {device.avbHashFooter
                      ? " Boot images for this device also require AVB hash footers (included in headless-phone builds)."
                      : ""}
                  </Check>
                )}
                {needsExperimentalGate && (
                  <Check checked={experimentalDeviceAcked} onChange={onExperimentalDeviceAckedChange}>
                    {isExperimentalDistroInstall(device, distro, !includeUserdata) && device.verificationStatus === "verified" ? (
                      <>
                        {DISTRO_LABELS[distro]} is experimental on {device.name} (<code>{device.codename}</code>) and
                        ships with automatic boot-success marking disabled (<code>BOOTCTRL_BACKEND=none</code>). Reboots
                        will count down slot retries until marked successful manually. I accept the risks of installing
                        an unverified OS.
                      </>
                    ) : !includeUserdata && distro !== DEFAULT_DISTRO && getEffectiveVerificationStatus(device, distro) === "experimental" && device.verificationStatus === "verified" ? (
                      <>
                        Boot-only updates only the shared boot images on {device.name} (<code>{device.codename}</code>)
                        and keeps the existing rootfs in place. {DISTRO_LABELS[distro]} is experimental on this device
                        and ships with <code>BOOTCTRL_BACKEND=none</code>; if the installed rootfs is{" "}
                        {DISTRO_LABELS[distro]}, reboots will count down slot retries until marked successful manually.
                      </>
                    ) : (
                      <>
                        {getEffectiveVerificationStatus(device, distro) === "experimental" && (
                          <span>{DISTRO_LABELS[distro]} is experimental on {device.name}. I accept the risks of installing an unverified OS. </span>
                        )}
                        {device.verificationStatus === "experimental"
                          ? includeUserdata
                            ? `${device.name} (${device.codename}) is an unverified experimental profile without automatic boot-success marking. Confirm you have already verified a non-destructive Stage 1 (boot-only) boot on this device before writing shared userdata, and note that reboots will count down slot retries until marked successful manually.`
                            : `${device.name} (${device.codename}) is an experimental profile without automatic boot-success marking; reboots will count down slot retries until marked successful manually.`
                          : autoBootctrlSupport === true ? null
                          : device.bootctrlBackend === "none"
                            ? `${device.name} (${device.codename}) does not mark A/B slot success automatically yet; reboots will count down slot retries until marked successful manually.`
                            : autoBootctrlSupport === false
                              ? `Release ${selectedReleaseTag ?? "selected"} predates automatic ${device.bootctrlBackend} boot-success marking on ${device.name} (${device.codename}); reboots will count down slot retries until you ${device.bootctrlBackend === "devinfo" ? "reflash a newer release or align both A/B bootloaders and adopt the verified devinfo bootctrl.conf" : `upgrade or enable ${device.bootctrlBackend}`}.`
                              : !includeUserdata
                                ? `Boot-only installs on ${device.name} (${device.codename}) keep the existing rootfs in place; automatic ${device.bootctrlBackend} boot-success marking only runs if that rootfs is ${autoBootctrlMinReleaseLabel(device.codename) ?? "v0.7.0+"} (older rootfs builds count down slot retries).`
                                : selectedReleaseTag
                                  ? `Release ${selectedReleaseTag} could not be verified as ${autoBootctrlMinReleaseLabel(device.codename) ?? "v0.7.0+"} for automatic ${device.bootctrlBackend} boot-success marking on ${device.name} (${device.codename}); older rootfs builds count down slot retries.`
                                  : `Local image installs on ${device.name} (${device.codename}) only mark A/B slot success automatically if the rootfs is ${autoBootctrlMinReleaseLabel(device.codename) ?? "v0.7.0+"} (older rootfs builds count down slot retries).`}
                      </>
                    )}
                  </Check>
                )}
                {includeUserdata && (
                  <Check checked={sharedUserdataAcked} onChange={onSharedUserdataAckedChange}>
                    Installing erases all data on the phone (<code>userdata</code>). Android won't boot again until you
                    restore a stock factory image.
                  </Check>
                )}
              </div>
            </section>
          )}
        </>
      )}

      <div className="border-t border-line pt-6">
        <div className="flex items-center justify-between gap-3">
          <button type="button" className="btn btn-secondary" disabled={busy} onClick={onBack}>
            Back
          </button>
          <button type="button" className="btn btn-primary" disabled={!gatesSatisfied || busy} onClick={onNext}>
            Continue to Install
          </button>
        </div>
        {hint && <p className="mt-3 text-right text-sm text-faint">{hint}</p>}
      </div>
    </div>
  );
}

function DriverNote({ title, detected, children }: { title: string; detected?: boolean; children: ReactNode }) {
  return (
    <div>
      <p className="font-medium text-fg">
        {title}
        {detected && <span className="ml-2 font-normal text-faint">(this computer)</span>}
      </p>
      <div className="mt-1">{children}</div>
    </div>
  );
}

const CHECK_MARK = { pass: "✓", warn: "!", fail: "✕" } as const;
const CHECK_COLOR = { pass: "text-ok", warn: "text-warn", fail: "text-danger" } as const;
const CHECK_LABEL = { pass: "Pass", warn: "Warning", fail: "Fail" } as const;

function CheckRow({ status, children }: { status: "pass" | "warn" | "fail"; children: ReactNode }) {
  return (
    <li className="flex items-start gap-3">
      <span role="img" className={cx("w-4 shrink-0 text-center font-semibold", CHECK_COLOR[status])} aria-label={CHECK_LABEL[status]}>
        {CHECK_MARK[status]}
      </span>
      <span className={cx("min-w-0", status === "fail" && "text-danger")}>{children}</span>
    </li>
  );
}
