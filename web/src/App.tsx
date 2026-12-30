import { useCallback, useEffect, useMemo, useReducer, useRef, useState, type SetStateAction } from "react";
import { fetchReleases, isKnownFrigateIncompatibleTag, type ReleaseSummary } from "./api/releases";
import { CliExportDialog } from "./components/CliExport";
import { ConfigureStep } from "./components/ConfigureStep";
import { ConnectStep } from "./components/ConnectStep";
import { EnvironmentNotice, canFlashInBrowser, useBrowserEnvironment } from "./components/Environment";
import { withDerivedCustomize } from "./components/FirstBootSettings";
import { Footer } from "./components/Footer";
import { InstallStep, type FlashOutcomeSummary } from "./components/InstallStep";
import { StepIndicator } from "./components/StepIndicator";
import {
  createDefaultConfig,
  expectedFactoryUserForRelease,
  isXun,
  supportsAutoBootctrlForSelection,
  supportsFlameFrigateForRef,
  supportsRangoFrigateForRef,
  validateHeadlessConfig,
  type HeadlessConfig,
} from "./config/schema";
import { WebUsbFastbootClient, type FastbootLogEntry } from "./fastboot/client";
import type { SlotName } from "./fastboot/guardrails";
import { evaluatePreflight, getPreflightBlockingErrorsForSlot, type PreflightReport } from "./fastboot/preflight";
import {
  DEVICE_CATALOG,
  DOCS_URL,
  distroSupportsWorkload,
  getEffectiveVerificationStatus,
  matchesDeviceProduct,
  supportsFrigateInternalCamera,
  supportsFrigatePreset,
  type DeviceProfile,
} from "./types/devices";
import {
  createInitialImageFlowState,
  findSelectedRelease,
  imageFlowReducer,
  imageSelectionProblem,
} from "./types/image-selection";
import { ImagePipelineClient } from "./workers/client";

const DEFAULT_DEVICE: DeviceProfile =
  DEVICE_CATALOG.devices.find((d) => d.verificationStatus === "verified") ?? DEVICE_CATALOG.devices[0]!;

export function App() {
  const env = useBrowserEnvironment();
  const webUsbSupported = canFlashInBrowser(env);

  const [step, setStep] = useState(0);
  const [formKey, setFormKey] = useState(0);
  const [cliExportOpen, setCliExportOpen] = useState(false);

  const [selectedDevice, setSelectedDevice] = useState<DeviceProfile>(DEFAULT_DEVICE);
  const selectedDeviceRef = useRef<DeviceProfile>(DEFAULT_DEVICE);
  selectedDeviceRef.current = selectedDevice;
  const [showExperimental, setShowExperimental] = useState(false);
  const [releases, setReleases] = useState<ReleaseSummary[]>([]);
  const [releasesLoading, setReleasesLoading] = useState(false);
  const [releasesError, setReleasesError] = useState<string | null>(null);

  const [imageFlow, dispatchImage] = useReducer(imageFlowReducer, undefined, createInitialImageFlowState);
  const { selection: imageSelection, sharedUserdataAcked, experimentalDeviceAcked, vbmetaAttested } = imageFlow;
  const configDefaults = useMemo(createDefaultConfig, []);
  const [config, setConfig] = useState<HeadlessConfig>(createDefaultConfig);

  const [preflight, setPreflight] = useState<PreflightReport | null>(null);
  const preflightRef = useRef<PreflightReport | null>(null);
  preflightRef.current = preflight;
  const preflightEpochRef = useRef(0);
  const [isConnecting, setIsConnecting] = useState(false);
  const [targetSlot, setTargetSlot] = useState<SlotName>(DEFAULT_DEVICE.defaultSlot);
  const [bootloaderRiskAcked, setBootloaderRiskAcked] = useState(false);

  const [logs, setLogs] = useState<FastbootLogEntry[]>([]);
  const [flashOutcome, setFlashOutcome] = useState<FlashOutcomeSummary | null>(null);
  const [isFlashing, setIsFlashing] = useState(false);

  const appendLog = useCallback((entry: FastbootLogEntry) => {
    setLogs((prev) => [...prev.slice(-299), entry]);
  }, []);

  const fastbootClient = useMemo(() => new WebUsbFastbootClient({ onLog: appendLog }), [appendLog]);

  const selectedReleaseTag =
    imageSelection.mode === "release"
      ? (findSelectedRelease(releases, selectedDevice, imageSelection.selectedReleaseTag)?.tag ?? null)
      : null;
  const knownFactoryUser = selectedReleaseTag ? expectedFactoryUserForRelease(selectedReleaseTag) : null;

  // ── Safety gates ──────────────────────────────────────────────────────────
  const distro = imageSelection.selectedDistro;
  const effectiveVerificationStatus = getEffectiveVerificationStatus(selectedDevice, distro);
  const customVbmetaReady =
    imageSelection.vbmeta.mode !== "custom" || Boolean(imageSelection.vbmeta.bytes && imageSelection.vbmeta.consented);
  const needsVbmetaGate = imageSelection.vbmeta.mode === "skip";
  const isSwitchingSlot =
    preflight !== null && preflight.currentSlot !== null && targetSlot !== preflight.currentSlot;
  const isNonDefaultSlot =
    selectedDevice.preferDefaultSlot && targetSlot !== selectedDevice.defaultSlot;
  const isInactiveSlotDeviceCheck =
    Boolean(selectedDevice.preferInactiveSlot) &&
    preflight !== null &&
    preflight.currentSlot !== null;
  const isBootloaderMismatched =
    preflight !== null && preflight.bootloaderAllowlistStatus === "mismatched";
  const needsBootloaderGate =
    isSwitchingSlot || isBootloaderMismatched || isNonDefaultSlot || isInactiveSlotDeviceCheck;
  const autoBootctrlSupport = supportsAutoBootctrlForSelection(
    selectedDevice,
    imageSelection.mode,
    selectedReleaseTag,
    imageSelection.bootOnly,
    distro
  );
  const needsExperimentalGate =
    effectiveVerificationStatus === "experimental" ||
    autoBootctrlSupport !== true;
  const includeUserdata = !imageSelection.bootOnly;
  const preflightMatchesSession =
    preflight !== null &&
    preflight.deviceCodename === selectedDevice.codename &&
    preflight.distro === distro &&
    preflight.bootOnly === imageSelection.bootOnly &&
    matchesDeviceProduct(preflight.product, selectedDevice) &&
    preflight.usbSessionId > 0 &&
    preflight.usbSessionId === fastbootClient.sessionId &&
    fastbootClient.sessionState === "connected";
  const targetSlotBlockingErrors = preflight ? getPreflightBlockingErrorsForSlot(preflight, targetSlot) : [];
  const preflightGatesSatisfied =
    preflightMatchesSession &&
    targetSlotBlockingErrors.length === 0 &&
    customVbmetaReady &&
    (!needsBootloaderGate || bootloaderRiskAcked) &&
    (!needsVbmetaGate || vbmetaAttested) &&
    (!includeUserdata || sharedUserdataAcked) &&
    (!needsExperimentalGate || experimentalDeviceAcked);
  const frigateBlockedTag =
    selectedReleaseTag &&
    (isKnownFrigateIncompatibleTag(selectedReleaseTag) ||
      (selectedDevice.soc.toLowerCase() === "lga" && supportsRangoFrigateForRef(selectedReleaseTag) === false) ||
      (selectedDevice.soc.toLowerCase() === "sm8150" && supportsFlameFrigateForRef(selectedReleaseTag) === false))
      ? selectedReleaseTag
      : null;
  const deviceSupportsFrigate = supportsFrigatePreset(selectedDevice);
  const deviceSupportsInternalCameras = supportsFrigateInternalCamera(selectedDevice);
  const frigateSupported = distroSupportsWorkload(distro, "frigate") && deviceSupportsFrigate && !frigateBlockedTag;
  const kismetSupported = distroSupportsWorkload(distro, "kismet") && selectedDevice.supportsKismet;
  const kdeDesktopSupported = distroSupportsWorkload(distro, "kde-desktop") && selectedDevice.supportsKdeDesktop;

  const validation = useMemo(
    () =>
      validateHeadlessConfig(config, {
        deviceCodename: selectedDevice.codename,
        deviceSoc: selectedDevice.soc,
        allowedCameraIds: selectedDevice.cameras.map((c) => c.id),
        frigateSupported,
        frigateInternalCameraSupported: deviceSupportsInternalCameras,
        kismetSupported,
        distro,
        kdeDesktopSupported,
        selectedReleaseTag,
      }),
    [config, selectedDevice, frigateSupported, deviceSupportsInternalCameras, kismetSupported, distro, kdeDesktopSupported, selectedReleaseTag]
  );

  const configureBlocker =
    imageSelectionProblem(imageSelection, selectedDevice, releases, releasesLoading) ??
    (!imageSelection.bootOnly && config.customize && !validation.valid ? "Fix the first-boot settings above." : null);

  const workerRef = useRef<ImagePipelineClient | null>(null);
  const getWorkerClient = useCallback((): ImagePipelineClient => {
    if (!workerRef.current) workerRef.current = new ImagePipelineClient();
    return workerRef.current;
  }, []);

  const abortWorkerClient = useCallback(() => {
    if (workerRef.current) {
      workerRef.current.abortAndTerminate("Cancelled by user");
      workerRef.current = null;
    }
  }, []);

  const sweepScratch = useCallback(async () => {
    if (!env.opfsSupported) return;
    await getWorkerClient()
      .sweepStaleScratch()
      .catch(() => undefined);
  }, [env.opfsSupported, getWorkerClient]);

  // Sweep stale OPFS scratch files from prior crashed sessions on startup.
  useEffect(() => {
    if (!env.opfsSupported) return;
    const wc = getWorkerClient();
    wc.sweepStaleScratch().catch(() => undefined);
    return () => {
      wc.cleanup().catch(() => undefined);
      wc.terminate();
      workerRef.current = null;
    };
  }, [env.opfsSupported, getWorkerClient]);

  const loadReleases = useCallback(async () => {
    setReleasesLoading(true);
    setReleasesError(null);
    try {
      const data = await fetchReleases();
      setReleases(data.releases);
      const latest = data.releases.find((r) => Boolean(r.devices[selectedDeviceRef.current.codename]?.bootBundle));
      if (latest) {
        dispatchImage({ type: "set_release_tag", tag: latest.tag, onlyIfEmpty: true });
      }
    } catch (err) {
      setReleasesError(err instanceof Error ? err.message : String(err));
    } finally {
      setReleasesLoading(false);
    }
  }, [selectedDevice.codename]);

  useEffect(() => {
    void loadReleases();
  }, [loadReleases]);

  // Reset the boot-success/experimental acknowledgement whenever OS, image source, or release changes
  // so an acknowledgement for a different OS, release, or mode never carries over.
  useEffect(() => {
    dispatchImage({ type: "set_experimental_device_acked", acked: false });
  }, [selectedDevice.codename, imageSelection.selectedDistro, imageSelection.mode, selectedReleaseTag, imageSelection.bootOnly]);

  // Re-evaluate any existing preflight report (or reset target slot when offline) whenever
  // OS or boot-only mode changes so slot selection and bootctrl warnings never leak across modes.
  const prevDistroRef = useRef(distro);
  const prevBootOnlyRef = useRef(imageSelection.bootOnly);
  useEffect(() => {
    if (prevDistroRef.current !== distro || prevBootOnlyRef.current !== imageSelection.bootOnly) {
      const distroChanged = prevDistroRef.current !== distro;
      prevDistroRef.current = distro;
      prevBootOnlyRef.current = imageSelection.bootOnly;
      setBootloaderRiskAcked(false);
      const prev = preflightRef.current;
      if (!prev || prev.deviceCodename !== selectedDeviceRef.current.codename) {
        setPreflight(null);
        setTargetSlot(selectedDeviceRef.current.defaultSlot);
      } else {
        const reevaluated = evaluatePreflight({
          device: selectedDeviceRef.current,
          distro,
          bootOnly: imageSelection.bootOnly,
          usbSessionId: prev.usbSessionId,
          product: prev.product,
          isUserspace: prev.isUserspace,
          unlocked: prev.unlocked,
          slotCount: prev.slotCount,
          currentSlot: prev.currentSlot,
          slots: prev.slots,
          versionBootloader: prev.versionBootloader,
          versionBaseband: prev.versionBaseband,
          maxDownloadSize: prev.maxDownloadSize,
          partitionSizes: prev.partitionSizes,
          serialno: prev.serialno,
        });
        setPreflight(reevaluated);
        if (distroChanged) {
          setTargetSlot(reevaluated.recommendedSlot);
        }
      }
    }
  }, [distro, imageSelection.bootOnly]);

  // Re-derive customize when the selected release's factory user changes (e.g. v0.6.0 pixel vs v0.7.0 admin).
  useEffect(() => {
    setConfig((prev) => withDerivedCustomize(prev, configDefaults, knownFactoryUser));
  }, [configDefaults, knownFactoryUser]);

  // Turn optional workloads off whenever an incompatible device or release is selected,
  // and clamp internal camera mode when a GS101 device profile has no verified camera presets.
  useEffect(() => {
    const disableFrigate = !frigateSupported && config.frigate.enabled;
    const clampCamera =
      frigateSupported &&
      !deviceSupportsInternalCameras &&
      config.frigate.enabled &&
      config.frigate.cameraMode === "internal";
    const disableKismet = !kismetSupported && config.kismet.enabled;
    const disableKde = !kdeDesktopSupported && config.kdeDesktop.enabled;
    if (disableFrigate || clampCamera || disableKismet || disableKde) {
      setConfig((prev) =>
        withDerivedCustomize(
          {
            ...prev,
            frigate: disableFrigate
              ? { ...prev.frigate, enabled: false }
              : clampCamera
                ? { ...prev.frigate, cameraMode: "external-only" }
                : prev.frigate,
            kdeDesktop: disableKde ? { ...prev.kdeDesktop, enabled: false } : prev.kdeDesktop,
            kismet: disableKismet ? { ...prev.kismet, enabled: false } : prev.kismet,
          },
          configDefaults,
          knownFactoryUser
        )
      );
    }
  }, [
    frigateSupported,
    deviceSupportsInternalCameras,
    kismetSupported,
    config.frigate.enabled,
    config.frigate.cameraMode,
    config.kismet.enabled,
    kdeDesktopSupported,
    config.kdeDesktop.enabled,
    configDefaults,
    knownFactoryUser,
  ]);

  const invalidatePreflight = useCallback(() => {
    preflightEpochRef.current += 1;
    setPreflight(null);
    setBootloaderRiskAcked(false);
    dispatchImage({ type: "reset_acks" });
  }, []);

  const beginPreflightAttempt = useCallback((): number => {
    preflightEpochRef.current += 1;
    setPreflight(null);
    setBootloaderRiskAcked(false);
    dispatchImage({ type: "reset_acks" });
    return preflightEpochRef.current;
  }, []);

  const commitPreflightAttempt = useCallback(
    (epoch: number, expectedCodename: string, report: PreflightReport): boolean => {
      if (
        epoch !== preflightEpochRef.current ||
        selectedDeviceRef.current.codename !== expectedCodename ||
        report.deviceCodename !== expectedCodename ||
        fastbootClient.sessionState !== "connected" ||
        fastbootClient.sessionId !== report.usbSessionId
      ) {
        return false;
      }
      setPreflight(report);
      setTargetSlot(report.recommendedSlot);
      return true;
    },
    [fastbootClient]
  );

  const handleSelectDevice = (dev: DeviceProfile) => {
    if (dev.codename === selectedDevice.codename) return;
    setSelectedDevice(dev);
    invalidatePreflight();
    setTargetSlot(dev.defaultSlot);
    const devFrigateOk = supportsFrigatePreset(dev);
    const devInternalCamOk = supportsFrigateInternalCamera(dev);
    setConfig((prev) =>
      withDerivedCustomize(
        {
          ...prev,
          wifiSecurity: isXun(dev.codename, dev.soc) && prev.wifiMode === "client" && prev.wifiSecurity === "wpa3"
            ? "wpa2" : prev.wifiSecurity,
          ...(dev.supportsChargeLimit
            ? {}
            : {
                chargePreset: configDefaults.chargePreset,
                chargeStart: configDefaults.chargeStart,
                chargeStop: configDefaults.chargeStop,
              }),
          frigate: {
            ...prev.frigate,
            enabled: devFrigateOk ? prev.frigate.enabled : false,
            cameraMode: !devInternalCamOk
              ? "external-only"
              : prev.frigate.enabled
                ? prev.frigate.cameraMode
                : "internal",
            cameras: dev.cameras[0]?.id ?? "",
          },
          kismet: {
            ...prev.kismet,
            enabled: dev.supportsKismet ? prev.kismet.enabled : false,
          },
        },
        configDefaults,
        knownFactoryUser
      )
    );
    const latest = releases.find((r) => Boolean(r.devices[dev.codename]?.bootBundle));
    dispatchImage({
      type: "select_device",
      releaseTag: latest?.tag ?? "",
      distro: dev.supportedDistros.includes(distro) ? distro : dev.supportedDistros[0]!,
    });
  };

  const handleShowExperimental = (show: boolean) => {
    setShowExperimental(show);
    if (!show && selectedDevice.verificationStatus !== "verified") handleSelectDevice(DEFAULT_DEVICE);
  };

  const handleTargetSlotChange = (slot: SlotName) => {
    if (slot !== targetSlot) {
      dispatchImage({ type: "set_vbmeta_attested", attested: false });
      setBootloaderRiskAcked(false);
    }
    setTargetSlot(slot);
  };

  const handleConfigChange = useCallback(
    (next: SetStateAction<HeadlessConfig>) => {
      setConfig((prev) => {
        const resolved = typeof next === "function" ? next(prev) : next;
        return withDerivedCustomize(resolved, configDefaults, knownFactoryUser);
      });
    },
    [configDefaults, knownFactoryUser]
  );

  const goToStep = (next: number) => {
    if (isFlashing || isConnecting) return;
    setStep(next);
  };

  const handleReset = async () => {
    invalidatePreflight();
    await fastbootClient.disconnect();
    await workerRef.current?.cleanup().catch(() => undefined);
    setFlashOutcome(null);
    setLogs([]);
    setIsFlashing(false);
    setIsConnecting(false);
    setConfig(createDefaultConfig());
    const latest = releases.find((r) => Boolean(r.devices[selectedDevice.codename]?.bootBundle));
    dispatchImage({ type: "reset_all", releaseTag: latest?.tag ?? "" });
    setTargetSlot(selectedDevice.defaultSlot);
    setFormKey((k) => k + 1);
    setStep(0);
  };

  return (
    <div className="mx-auto flex min-h-screen w-full max-w-[700px] flex-col px-4 sm:px-6">
      <header className="flex items-center justify-between py-5">
        <span className="font-mono text-[15px] font-semibold tracking-tight">headless-phone</span>
        <nav aria-label="External links" className="flex items-center gap-4">
          <a href={DOCS_URL} target="_blank" rel="noreferrer" className="text-sm text-muted no-underline hover:text-fg">
            Docs
          </a>
          <a href={DEVICE_CATALOG.repoUrl} target="_blank" rel="noreferrer" className="text-sm text-muted no-underline hover:text-fg">
            GitHub
          </a>
        </nav>
      </header>

      <main className="flex-1 space-y-8 pt-4">
        <EnvironmentNotice env={env} onOpenCliExport={() => setCliExportOpen(true)} />

        <StepIndicator
          current={step}
          locked={isFlashing || isConnecting || flashOutcome !== null}
          flashing={isFlashing}
          onSelect={goToStep}
        />

        <div key={`${formKey}-${step}`}>
          {step === 0 && (
            <ConfigureStep
              device={selectedDevice}
              onSelectDevice={handleSelectDevice}
              showExperimental={showExperimental}
              onShowExperimentalChange={handleShowExperimental}
              releases={releases}
              releasesLoading={releasesLoading}
              releasesError={releasesError}
              onRetryReleases={() => void loadReleases()}
              selection={imageSelection}
              onDispatchImage={dispatchImage}
              config={config}
              onConfigChange={handleConfigChange}
              validation={validation}
              frigateBlockedTag={frigateBlockedTag}
              selectedReleaseTag={selectedReleaseTag}
              blocker={configureBlocker}
              onOpenCliExport={() => setCliExportOpen(true)}
              onContinue={() => goToStep(1)}
            />
          )}

          {step === 1 && (
            <ConnectStep
              device={selectedDevice}
              env={env}
              webUsbSupported={webUsbSupported}
              client={fastbootClient}
              preflight={preflight}
              targetSlot={targetSlot}
              includeUserdata={includeUserdata}
              isSwitchingSlot={isSwitchingSlot}
              needsBootloaderGate={needsBootloaderGate}
              needsVbmetaGate={needsVbmetaGate}
              needsExperimentalGate={needsExperimentalGate}
              distro={distro}
              autoBootctrlSupport={autoBootctrlSupport}
              selectedReleaseTag={selectedReleaseTag}
              gatesSatisfied={preflightGatesSatisfied}
              bootloaderRiskAcked={bootloaderRiskAcked}
              vbmetaAttested={vbmetaAttested}
              sharedUserdataAcked={sharedUserdataAcked}
              experimentalDeviceAcked={experimentalDeviceAcked}
              onBusyChange={setIsConnecting}
              onBeginPreflight={beginPreflightAttempt}
              onCommitPreflight={commitPreflightAttempt}
              onInvalidatePreflight={invalidatePreflight}
              onTargetSlotChange={handleTargetSlotChange}
              onBootloaderRiskAckedChange={setBootloaderRiskAcked}
              onVbmetaAttestedChange={(attested) => dispatchImage({ type: "set_vbmeta_attested", attested })}
              onSharedUserdataAckedChange={(acked) => dispatchImage({ type: "set_shared_userdata_acked", acked })}
              onExperimentalDeviceAckedChange={(acked) =>
                dispatchImage({ type: "set_experimental_device_acked", acked })
              }
              onOpenCliExport={() => setCliExportOpen(true)}
              onBack={() => goToStep(0)}
              onNext={() => {
                if (preflightGatesSatisfied) goToStep(2);
              }}
            />
          )}

          {step === 2 && (
            <InstallStep
              device={selectedDevice}
              releases={releases}
              imageSelection={imageSelection}
              config={config}
              preflight={preflight}
              preflightGatesSatisfied={preflightGatesSatisfied}
              targetSlot={targetSlot}
              client={fastbootClient}
              workerClient={getWorkerClient}
              onAbortWorker={abortWorkerClient}
              onSweepScratch={sweepScratch}
              logs={logs}
              outcome={flashOutcome}
              onFlashingChange={setIsFlashing}
              onAppendLog={appendLog}
              onUncertainDisconnect={invalidatePreflight}
              onComplete={(outcome) => {
                setIsFlashing(false);
                setFlashOutcome(outcome);
              }}
              onBack={() => goToStep(1)}
              onReset={() => void handleReset()}
            />
          )}
        </div>
      </main>

      <Footer />

      <CliExportDialog
        open={cliExportOpen}
        onClose={() => setCliExportOpen(false)}
        device={selectedDevice}
        config={config}
        imageSelection={imageSelection}
        releases={releases}
        releasesLoading={releasesLoading}
        targetSlot={targetSlot}
        slotConfirmed={preflightMatchesSession && targetSlotBlockingErrors.length === 0}
        frigateSupported={frigateSupported}
        selectedReleaseTag={selectedReleaseTag}
      />
    </div>
  );
}

export default App;
