import { useEffect, useMemo, useRef, useState } from "react";
import { rootfsForDistro, type ReleaseSummary } from "../api/releases";
import {
  buildFlashPyCliCommands,
  buildFlashPyNodeYaml,
  buildKismetPostBootCommand,
  getNodeYamlUnsupportedSettings,
} from "../config/cli-export";
import { validateHeadlessConfig, type HeadlessConfig } from "../config/schema";
import { buildNoCloudSeed } from "../config/seed";
import type { SlotName } from "../fastboot/guardrails";
import {
  DEFAULT_DISTRO,
  DISTRO_LABELS,
  distroSupportsWorkload,
  getDistroMetadata,
  getEffectiveVerificationStatus,
  supportsFrigateInternalCamera,
  supportsFrigatePreset,
  type DeviceProfile,
} from "../types/devices";
import { detectLocalUserdataFormat, findSelectedRelease, type ImageSelectionState } from "../types/image-selection";
import { CopyButton } from "./ui";

function downloadTextFile(filename: string, content: string): void {
  const url = URL.createObjectURL(new Blob([content], { type: "text/plain;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

interface Props {
  open: boolean;
  onClose: () => void;
  device: DeviceProfile;
  config: HeadlessConfig;
  imageSelection: ImageSelectionState;
  releases?: ReleaseSummary[];
  releasesLoading?: boolean;
  targetSlot: SlotName;
  slotConfirmed?: boolean;
  frigateSupported: boolean;
  selectedReleaseTag?: string | null;
}

const SEED_FILES = ["meta-data", "user-data", "network-config"] as const;

export function CliExportDialog({
  open,
  onClose,
  device,
  config,
  imageSelection,
  releases = [],
  releasesLoading = false,
  targetSlot,
  slotConfirmed = false,
  frigateSupported,
  selectedReleaseTag,
}: Props) {
  const ref = useRef<HTMLDialogElement | null>(null);
  const [revealSecrets, setRevealSecrets] = useState(false);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) dialog.showModal();
    if (!open && dialog.open) dialog.close();
  }, [open]);

  const bootOnly = imageSelection.bootOnly;
  const distro = imageSelection.selectedDistro;
  const distroMeta = getDistroMetadata(distro);
  const vbmetaMode = imageSelection.vbmeta.mode;
  const customize = config.customize && !bootOnly;
  const effectiveFrigateSupported = distroSupportsWorkload(distro, "frigate") && frigateSupported && supportsFrigatePreset(device);
  const effectiveKismetSupported = distroSupportsWorkload(distro, "kismet") && device.supportsKismet;
  const frigateInternalCameraSupported = supportsFrigateInternalCamera(device);
  const seedOptions = useMemo(
    () => ({
      deviceCodename: device.codename,
      deviceSoc: device.soc,
      allowedCameraIds: device.cameras.map((c) => c.id),
      frigateSupported: effectiveFrigateSupported,
      frigateInternalCameraSupported,
      kismetSupported: effectiveKismetSupported,
      distro,
      kdeDesktopSupported: device.supportsKdeDesktop,
      supportsChargeLimit: device.supportsChargeLimit,
      selectedReleaseTag,
    }),
    [
      device.codename,
      device.soc,
      device.cameras,
      device.supportsChargeLimit,
      effectiveKismetSupported,
      device.supportsKdeDesktop,
      distro,
      effectiveFrigateSupported,
      frigateInternalCameraSupported,
      selectedReleaseTag,
    ]
  );

  const validation = useMemo(() => validateHeadlessConfig(config, seedOptions), [config, seedOptions]);

  const seed = useMemo(() => {
    if (!open || !customize || !validation.valid) return null;
    try {
      return buildNoCloudSeed(config, {
        ...seedOptions,
        instanceId: "headless-preview0000",
        maskSecrets: !revealSecrets,
      });
    } catch {
      return null;
    }
  }, [open, customize, validation.valid, config, seedOptions, revealSecrets]);

  const nodeYaml = useMemo(
    () =>
      open && customize
        ? buildFlashPyNodeYaml(config, { maskSecrets: !revealSecrets, device, distro, selectedReleaseTag })
        : null,
    [open, customize, config, revealSecrets, device, distro, selectedReleaseTag]
  );
  const gaps = useMemo(
    () => (customize ? getNodeYamlUnsupportedSettings(config, { device, distro, selectedReleaseTag }) : []),
    [customize, config, device, distro, selectedReleaseTag]
  );
  const kismetPostBootCommand = useMemo(
    () =>
      customize && effectiveKismetSupported && config.kismet.enabled && validation.valid
        ? buildKismetPostBootCommand(config, { selectedReleaseTag })
        : null,
    [customize, effectiveKismetSupported, config, validation.valid, selectedReleaseTag]
  );
  const localUnresolvedNoCreds =
    customize &&
    distroMeta.hasLegacyFactoryUser &&
    imageSelection.mode === "local" &&
    !config.password &&
    validation.parsedSshKeys.length === 0;
  const localCliInfo = useMemo(() => {
    if (imageSelection.mode !== "local") return undefined;
    const loc = imageSelection.local;
    const looseBootFiles: Array<{ partition: string; fileName: string }> = [];
    if (!loc.bootBundleFile) {
      if (loc.bootImgFile) looseBootFiles.push({ partition: "boot", fileName: loc.bootImgFile.name });
      if (device.hasInitBoot && loc.initBootImgFile) {
        looseBootFiles.push({ partition: "init_boot", fileName: loc.initBootImgFile.name });
      }
      if (device.hasVendorBoot && loc.vendorBootImgFile) {
        looseBootFiles.push({ partition: "vendor_boot", fileName: loc.vendorBootImgFile.name });
      }
      if (device.hasVendorKernelBoot && loc.vendorKernelBootImgFile) {
        looseBootFiles.push({ partition: "vendor_kernel_boot", fileName: loc.vendorKernelBootImgFile.name });
      }
      if (device.hasDtbo && loc.dtboImgFile) {
        looseBootFiles.push({ partition: "dtbo", fileName: loc.dtboImgFile.name });
      }
    }
    return {
      bootBundleName: loc.bootBundleFile?.name ?? null,
      looseBootFiles,
      userdataFileName: loc.userdataFile?.name ?? null,
      userdataFormat: loc.userdataFile ? detectLocalUserdataFormat(loc.userdataFile) : null,
      vbmetaFileName: imageSelection.vbmeta.mode === "custom" ? (imageSelection.vbmeta.file?.name ?? null) : null,
    };
  }, [imageSelection, device.hasInitBoot, device.hasVendorBoot, device.hasVendorKernelBoot, device.hasDtbo]);

  const customVbmetaFileName =
    imageSelection.vbmeta.mode === "custom" ? (imageSelection.vbmeta.file?.name ?? null) : null;
  const exportNodeYaml = () => buildFlashPyNodeYaml(config, { device, distro, selectedReleaseTag });
  const isNonDefaultDistro = distro !== DEFAULT_DISTRO;
  const experimentalDistroSelection =
    isNonDefaultDistro && getEffectiveVerificationStatus(device, distro) === "experimental";
  const requireExplicitTestSlot =
    (device.preferInactiveSlot || (!device.preferDefaultSlot && isNonDefaultDistro)) && !slotConfirmed;
  const releaseUnavailableMsg = useMemo(() => {
    if (imageSelection.mode !== "release" || bootOnly) return null;
    const rel = findSelectedRelease(releases, device, imageSelection.selectedReleaseTag);
    const bundle = rel?.devices[device.codename] ?? null;
    const distroLabel = DISTRO_LABELS[distro];
    const article = /^[aeiou]/i.test(distroLabel) ? "an" : "a";
    if (rel && bundle?.bootBundle && !rootfsForDistro(bundle, distro)) {
      return isNonDefaultDistro
        ? `Release ${rel.tag} does not include ${article} ${distroLabel} rootfs for ${device.codename}. Build one locally with "rootfs/build.sh --distro ${distro} ${device.codename}" and switch to "Use local image files" to generate flash commands.`
        : `Release ${rel.tag} does not include ${article} ${distroLabel} rootfs for ${device.codename}. Choose boot images only or switch to "Use local image files".`;
    }
    if (isNonDefaultDistro && (!rel || !bundle?.bootBundle || !rootfsForDistro(bundle, distro))) {
      return releasesLoading && releases.length === 0
        ? "Loading release metadata…"
        : `No published GitHub Release includes ${article} ${distroLabel} rootfs for ${device.codename} yet. Build one locally with "rootfs/build.sh --distro ${distro} ${device.codename}" and switch to "Use local image files" to generate flash commands.`;
    }
    return null;
  }, [imageSelection.mode, imageSelection.selectedReleaseTag, releases, releasesLoading, device, bootOnly, distro, isNonDefaultDistro]);
  const keepStockPartitions = [
    ...(device.bootHeaderVersion >= 3 && !device.hasVendorBoot && !device.hasVendorKernelBoot ? ["vendor_boot"] : []),
    ...(!device.hasDtbo ? ["dtbo"] : []),
  ];
  const commands =
    open && !releaseUnavailableMsg
      ? buildFlashPyCliCommands({
          device: device.codename,
          distro,
          slot: requireExplicitTestSlot ? null : targetSlot,
          customize,
          vbmetaMode,
          customVbmetaFileName,
          includeUserdata: !bootOnly,
          keepStockPartitions,
          avbHashFooter: device.avbHashFooter,
          experimentalDistro: experimentalDistroSelection,
          sourceMode: imageSelection.mode,
          local: localCliInfo,
          kismetPostBootCommand,
        })
      : "";

  return (
    <dialog ref={ref} className="sheet m-auto" aria-labelledby="cli-export-title" onClose={onClose}>
      <div className="flex items-center justify-between gap-4 border-b border-line px-5 py-3.5">
        <h2 id="cli-export-title" className="text-base font-semibold">
          Export for CLI
        </h2>
        <button type="button" className="btn btn-secondary btn-sm" onClick={onClose}>
          Close
        </button>
      </div>

      {open && (
        <div className="space-y-6 px-5 py-5">
          <p className="text-sm text-muted">
            Flash from a terminal with <code>tools/flash.py</code> from the repository. Use this in browsers without WebUSB.
          </p>

          {releaseUnavailableMsg ? (
            <p role="alert" className="text-sm text-warn">
              {releaseUnavailableMsg}
            </p>
          ) : (
            <ExportBlock title="Commands" text={commands} />
          )}

          {customize ? (
            validation.valid && nodeYaml ? (
              <>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <p className="text-sm text-muted">
                    {revealSecrets ? "Secrets are shown." : "Passwords are masked below; downloads contain the real values."}
                  </p>
                  <button type="button" className="btn btn-text text-sm" onClick={() => setRevealSecrets((v) => !v)}>
                    {revealSecrets ? "Mask secrets" : "Show secrets"}
                  </button>
                </div>

                {localUnresolvedNoCreds && (
                  <p className="text-sm text-warn">
                    Local image mode assumes a current <code>v0.7.0+</code> rootfs (default user <code>admin</code>). If
                    you are flashing an older local <code>≤ v0.6.0</code> rootfs (default user <code>pixel</code>), add an
                    SSH public key or password before exporting so login works on any image version.
                  </p>
                )}

                <ExportBlock
                  title="node.yaml"
                  text={nodeYaml}
                  copyText={exportNodeYaml}
                  onDownload={() => downloadTextFile("node.yaml", exportNodeYaml())}
                />
                {gaps.length > 0 && (
                  <div className="text-sm text-warn">
                    <p>
                      node.yaml can't express these settings; to use the cloud-init files below instead, inject them into
                      the rootfs and omit <code>--config node.yaml</code> from <code>tools/flash.py</code>:
                    </p>
                    <ul className="mt-1 list-disc pl-5">
                      {gaps.map((g) => (
                        <li key={g}>{g}</li>
                      ))}
                    </ul>
                  </div>
                )}

                {kismetPostBootCommand && (
                  <ExportBlock title="Post-boot Kismet command (run on phone)" text={kismetPostBootCommand} />
                )}

                {seed &&
                  SEED_FILES.map((name) => {
                    const content = seed[name];
                    if (!content) return null;
                    return (
                      <ExportBlock
                        key={name}
                        title={`cloud-init ${name}`}
                        text={content}
                        copyText={() => buildNoCloudSeed(config, { ...seedOptions, maskSecrets: false })[name] ?? ""}
                        onDownload={() => {
                          const real = buildNoCloudSeed(config, { ...seedOptions, maskSecrets: false })[name];
                          if (real) downloadTextFile(name, real);
                        }}
                      />
                    );
                  })}
              </>
            ) : (
              <p className="text-sm text-danger">Fix the first-boot settings to generate node.yaml and the cloud-init seed.</p>
            )
          ) : (
            <p className="text-sm text-muted">
              {bootOnly
                ? "Boot images only: no first-boot configuration is written."
                : "No first-boot settings: the stock image is flashed unchanged, so no node.yaml is needed."}
            </p>
          )}
        </div>
      )}
    </dialog>
  );
}

function ExportBlock({
  title,
  text,
  copyText,
  onDownload,
}: {
  title: string;
  text: string;
  /** Unmasked content for the clipboard when the preview masks secrets. */
  copyText?: () => string;
  onDownload?: () => void;
}) {
  return (
    <section className="min-w-0">
      <div className="mb-2 flex items-center justify-between gap-3">
        <h3 className="font-mono text-[13px] font-semibold">{title}</h3>
        <div className="flex gap-2">
          {onDownload && (
            <button type="button" className="btn btn-secondary btn-sm" onClick={onDownload}>
              Download
            </button>
          )}
          <CopyButton text={copyText ?? text} />
        </div>
      </div>
      <pre className="codeblock max-h-72">{text}</pre>
    </section>
  );
}
