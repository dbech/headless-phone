import { useEffect, useRef } from "react";
import { formatBytes, rootfsForDistro, type ReleaseSummary } from "../api/releases";
import { autoBootctrlMinReleaseLabel, supportsAutoBootctrlForSelection } from "../config/schema";
import { inspectVbmetaImage } from "../fastboot/vbmeta";
import { DEVICE_CATALOG, DISTRO_LABELS, getEffectiveVerificationStatus, isExperimentalDistroInstall, type DeviceProfile, type Distro } from "../types/devices";
import {
  detectLocalUserdataFormat,
  findSelectedRelease,
  releasesForDevice,
  type ImageFlowAction,
  type ImageSelectionState,
  type LocalImageSelection,
  type VbmetaMode,
} from "../types/image-selection";
import { Check, Disclosure, Field, FileInput, Section, Switch } from "./ui";

interface Props {
  device: DeviceProfile;
  onSelectDevice: (device: DeviceProfile) => void;
  showExperimental: boolean;
  onShowExperimentalChange: (show: boolean) => void;
  releases: ReleaseSummary[];
  releasesLoading: boolean;
  releasesError: string | null;
  onRetryReleases: () => void;
  selection: ImageSelectionState;
  onDispatchImage: (action: ImageFlowAction) => void;
}

export function ImageSource({
  device,
  onSelectDevice,
  showExperimental,
  onShowExperimentalChange,
  releases,
  releasesLoading,
  releasesError,
  onRetryReleases,
  selection,
  onDispatchImage,
}: Props) {
  const visibleDevices = DEVICE_CATALOG.devices.filter(
    (d) => d.verificationStatus === "verified" || showExperimental || d.codename === device.codename
  );
  const deviceReleases = releasesForDevice(releases, device);
  const release = findSelectedRelease(releases, device, selection.selectedReleaseTag);
  const autoBootctrlSupport = supportsAutoBootctrlForSelection(
    device,
    selection.mode,
    release?.tag ?? null,
    selection.bootOnly,
    selection.selectedDistro
  );
  const bundle = release?.devices[device.codename] ?? null;
  const rootfs = rootfsForDistro(bundle, selection.selectedDistro);
  const experimentalOs = getEffectiveVerificationStatus(device, selection.selectedDistro) === "experimental";
  const experimentalDistroRootfs = isExperimentalDistroInstall(device, selection.selectedDistro, selection.bootOnly);

  return (
    <Section title="Phone and image">
      <div className="grid gap-5 sm:grid-cols-2">
        <Field id="device" label="Phone">
          {visibleDevices.length > 1 ? (
            <select
              id="device"
              className="input"
              value={device.codename}
              onChange={(e) => {
                const next = DEVICE_CATALOG.devices.find((d) => d.codename === e.target.value);
                if (next) onSelectDevice(next);
              }}
            >
              {visibleDevices.map((d) => (
                <option key={d.codename} value={d.codename}>
                  {d.name} ({d.codename}){d.verificationStatus === "experimental" ? " — experimental" : ""}
                </option>
              ))}
            </select>
          ) : (
            <p id="device" className="flex min-h-9 items-center">
              <span>{device.name}</span>
              <span className="ml-2 font-mono text-[13px] text-faint">{device.codename}</span>
            </p>
          )}
        </Field>

        {device.supportedDistros.length > 1 && (
          <Field id="distro" label="Operating system">
            <select
              id="distro"
              className="input"
              value={selection.selectedDistro}
              onChange={(e) => onDispatchImage({ type: "set_distro", distro: e.target.value as Distro })}
            >
              {device.supportedDistros.map((distro) => (
                <option key={distro} value={distro}>
                  {DISTRO_LABELS[distro]}{getEffectiveVerificationStatus(device, distro) === "experimental" ? " — experimental" : ""}
                </option>
              ))}
            </select>
          </Field>
        )}

        <Field id="release" label="Release">
          {selection.mode === "local" ? (
            <p id="release" className="flex min-h-9 items-center text-muted">
              Local image files
            </p>
          ) : deviceReleases.length > 0 && release ? (
            <select
              id="release"
              className="input"
              value={release.tag}
              onChange={(e) => onDispatchImage({ type: "set_release_tag", tag: e.target.value })}
            >
              {deviceReleases.map((r, idx) => (
                <option key={r.tag} value={r.tag}>
                  {r.tag}
                  {idx === 0 ? " (latest)" : ""}
                  {r.prerelease ? " — pre-release" : ""}
                </option>
              ))}
            </select>
          ) : (
            <div id="release" className="flex min-h-9 items-center gap-3 text-sm text-muted">
              {releasesLoading ? (
                "Loading releases…"
              ) : releasesError ? (
                <>
                  <span className="text-danger">Couldn't load releases.</span>
                  <button type="button" className="btn btn-secondary btn-sm" onClick={onRetryReleases}>
                    Retry
                  </button>
                </>
              ) : (
                `No releases for ${device.codename} yet.`
              )}
            </div>
          )}
        </Field>
      </div>

      {experimentalOs && device.verificationStatus === "verified" && (
        <p className="mt-3 text-sm text-warn">
          {experimentalDistroRootfs ? (
            <>
              {DISTRO_LABELS[selection.selectedDistro]} is experimental on {device.name}. This OS has not been verified on hardware yet and ships with automatic boot-success marking disabled (<code>BOOTCTRL_BACKEND=none</code>).
            </>
          ) : (
            <>
              Boot-only updates only the shared boot images on {device.name} and keeps your existing rootfs in place. {DISTRO_LABELS[selection.selectedDistro]} is experimental on this device.
            </>
          )}
        </p>
      )}
      {!(experimentalOs && device.verificationStatus === "verified") &&
        (device.verificationStatus === "experimental" ||
          device.bootctrlBackend === "none" ||
          autoBootctrlSupport === false ||
          (autoBootctrlSupport === null && (selection.bootOnly || selection.mode === "local" || Boolean(release)))) && (
        <p className="mt-3 text-sm text-warn">
          {device.verificationStatus === "experimental" || device.bootctrlBackend === "none"
            ? device.statusSummary
            : autoBootctrlSupport === false
              ? `Release ${release?.tag ?? "selected"} predates automatic ${device.bootctrlBackend} boot-success marking on ${device.name} (${device.codename}); reboots will count down slot retries until you ${device.bootctrlBackend === "devinfo" ? "reflash a newer release or align both A/B bootloaders and adopt the verified devinfo bootctrl.conf" : `upgrade or enable ${device.bootctrlBackend}`}.`
              : selection.bootOnly
                ? `Boot-only installs on ${device.name} (${device.codename}) keep the existing rootfs in place and only mark A/B slot success automatically if that rootfs is ${autoBootctrlMinReleaseLabel(device.codename) ?? "v0.7.0+"} (older rootfs installs keep BOOTCTRL_BACKEND=none and count down slot retries).`
                : selection.mode === "local"
                  ? `Local image installs on ${device.name} (${device.codename}) only mark A/B slot success automatically if the rootfs is ${autoBootctrlMinReleaseLabel(device.codename) ?? "v0.7.0+"} (older rootfs installs keep BOOTCTRL_BACKEND=none and count down slot retries).`
                  : `Release ${release?.tag ?? "selected"} could not be verified as ${autoBootctrlMinReleaseLabel(device.codename) ?? "v0.7.0+"} for automatic ${device.bootctrlBackend} boot-success marking on ${device.name} (${device.codename}); older rootfs builds keep BOOTCTRL_BACKEND=none and count down slot retries.`}
        </p>
      )}

      {selection.mode === "release" && bundle?.bootBundle && (
        <ul className="mt-3 space-y-0.5 text-[13px] text-faint">
          <li>
            <span className="font-mono">{bundle.bootBundle.name}</span> · {formatBytes(bundle.bootBundle.size)}
          </li>
          {!selection.bootOnly &&
            (rootfs ? (
              <li>
                <span className="font-mono">{rootfs.name}</span> · {formatBytes(rootfs.size)}
              </li>
            ) : (
              <li className="text-warn">This release has no rootfs image for {device.codename} ({DISTRO_LABELS[selection.selectedDistro]}).</li>
            ))}
          {!release?.checksums && <li className="text-danger">SHA256SUMS.txt is missing; this release can't be verified.</li>}
        </ul>
      )}

      <Disclosure summary="Image options" className="mt-5">
        <ImageOptions
          device={device}
          selection={selection}
          onDispatchImage={onDispatchImage}
          showExperimental={showExperimental}
          onShowExperimentalChange={onShowExperimentalChange}
        />
      </Disclosure>
    </Section>
  );
}

function ImageOptions({
  device,
  selection,
  onDispatchImage,
  showExperimental,
  onShowExperimentalChange,
}: {
  device: DeviceProfile;
  selection: ImageSelectionState;
  onDispatchImage: (action: ImageFlowAction) => void;
  showExperimental: boolean;
  onShowExperimentalChange: (show: boolean) => void;
}) {
  const vbmetaReadSeqRef = useRef(0);
  const activeDeviceRef = useRef(device.codename);
  activeDeviceRef.current = device.codename;
  const vb = selection.vbmeta;
  const activeVbmetaModeRef = useRef<VbmetaMode>(vb.mode);
  activeVbmetaModeRef.current = vb.mode;

  useEffect(() => {
    vbmetaReadSeqRef.current += 1;
    return () => {
      vbmetaReadSeqRef.current += 1;
    };
  }, [device.codename, vb.mode]);

  const setLocalFile = (field: keyof LocalImageSelection, file: File | null) =>
    onDispatchImage({ type: "set_local_file", field, file });

  const handleVbmetaFile = async (file: File | null) => {
    const readSeq = ++vbmetaReadSeqRef.current;
    const expectedCodename = device.codename;
    if (!file) {
      onDispatchImage({
        type: "set_vbmeta",
        vbmeta: { file: null, bytes: null, inspection: null, error: null, consented: false },
      });
      return;
    }
    onDispatchImage({
      type: "set_vbmeta",
      vbmeta: { file, bytes: null, inspection: null, error: null, consented: false },
    });
    try {
      const bytes = new Uint8Array(await file.arrayBuffer());
      if (
        vbmetaReadSeqRef.current !== readSeq ||
        activeDeviceRef.current !== expectedCodename ||
        activeVbmetaModeRef.current !== "custom"
      ) {
        return;
      }
      const inspection = inspectVbmetaImage(bytes);
      onDispatchImage({
        type: "set_vbmeta",
        vbmeta: { file, bytes, inspection, error: null, consented: false },
      });
    } catch (err) {
      if (
        vbmetaReadSeqRef.current !== readSeq ||
        activeDeviceRef.current !== expectedCodename ||
        activeVbmetaModeRef.current !== "custom"
      ) {
        return;
      }
      onDispatchImage({
        type: "set_vbmeta",
        vbmeta: {
          file,
          bytes: null,
          inspection: null,
          error: err instanceof Error ? err.message : String(err),
          consented: false,
        },
      });
    }
  };

  const looseBootFields: Array<[keyof LocalImageSelection, string]> = [
    ["bootImgFile", "boot.img"],
    ...(device.hasInitBoot ? ([["initBootImgFile", "init_boot.img"]] as Array<[keyof LocalImageSelection, string]>) : []),
    ...(device.hasVendorBoot
      ? ([["vendorBootImgFile", "vendor_boot.img"]] as Array<[keyof LocalImageSelection, string]>)
      : []),
    ...(device.hasVendorKernelBoot
      ? ([["vendorKernelBootImgFile", "vendor_kernel_boot.img"]] as Array<[keyof LocalImageSelection, string]>)
      : []),
    ...(device.hasDtbo ? ([["dtboImgFile", "dtbo.img"]] as Array<[keyof LocalImageSelection, string]>) : []),
  ];

  const userdataFormat = selection.local.userdataFile ? detectLocalUserdataFormat(selection.local.userdataFile) : null;

  return (
    <div className="space-y-5 border-l border-line pl-4 sm:pl-5">
      <Check
        checked={selection.bootOnly}
        onChange={(bootOnly) => onDispatchImage({ type: "set_boot_only", bootOnly })}
        description="Updates the kernel and initramfs on a phone that already runs headless-phone."
      >
        Boot images only (keep existing userdata)
      </Check>

      <div className="space-y-4">
        <Switch
          checked={selection.mode === "local"}
          onChange={(local) => onDispatchImage({ type: "set_mode", mode: local ? "local" : "release" })}
          description={
            <>
              Your own <code>out/{device.codename}/</code> build. Files are read locally and never uploaded.
            </>
          }
        >
          Use local image files
        </Switch>

        {selection.mode === "local" && (
          <div className="space-y-4">
            <FileInput
              id="local-boot-bundle"
              label={
                <>
                  Boot bundle <span className="font-normal text-faint">(headless-phone-boot-{device.codename}.tar.zst)</span>
                </>
              }
              accept=".zst,.tar.zst"
              file={selection.local.bootBundleFile}
              onFile={(f) => setLocalFile("bootBundleFile", f)}
            />

            {!selection.local.bootBundleFile && (
              <Disclosure summary="Or select individual partition images">
                <div className="grid gap-4 sm:grid-cols-2">
                  {looseBootFields.map(([field, name]) => (
                    <FileInput
                      key={field}
                      id={`local-${field}`}
                      label={<code>{name}</code>}
                      accept=".img"
                      file={selection.local[field]}
                      onFile={(f) => setLocalFile(field, f)}
                    />
                  ))}
                </div>
              </Disclosure>
            )}

            {!selection.bootOnly && (
              <FileInput
                id="local-userdata"
                label={
                  <>
                    Rootfs image <span className="font-normal text-faint">(.simg.zst, .simg or .ext4)</span>
                  </>
                }
                accept=".zst,.simg,.ext4,.img"
                file={selection.local.userdataFile}
                onFile={(f) => setLocalFile("userdataFile", f)}
                error={
                  selection.local.userdataFile && !userdataFormat
                    ? "Unrecognised extension. Use .simg.zst, .simg or .ext4."
                    : undefined
                }
              />
            )}
          </div>
        )}
      </div>

      <div className="space-y-3">
        <Field
          id="vbmeta-mode"
          label="Verified Boot (vbmeta)"
          hint={
            vb.mode === "auto"
              ? device.avbHashFooter
                ? "Generates a 4 KiB AVB0 header (flags=3) in your browser to disable verity and verification on the target slot (required on first flash over stock firmware). No stock vbmeta.img needed."
                : "Generates a minimal AVB0 header in your browser to disable verity and verification on the target slot. No stock vbmeta.img needed."
              : vb.mode === "custom"
                ? device.soc === "gs101" || device.soc === "lga"
                  ? "Patches a matching stock or GrapheneOS vbmeta.img in your browser to disable verity and verification on the target slot."
                  : "Patches a matching stock vbmeta.img in your browser to disable verity and verification on the target slot."
                : "Leaves vbmeta on the target slot untouched. Only use this if AVB is already disabled on that slot."
          }
        >
          <select
            id="vbmeta-mode"
            className="input"
            value={vb.mode}
            onChange={(e) => {
              vbmetaReadSeqRef.current += 1;
              onDispatchImage({ type: "set_vbmeta_mode", mode: e.target.value as VbmetaMode });
            }}
          >
            <option value="auto">Automatic — disable AVB on target slot (recommended)</option>
            <option value="custom">Use a stock vbmeta.img file</option>
            <option value="skip">Don't modify vbmeta (already disabled)</option>
          </select>
        </Field>

        {vb.mode === "custom" && (
          <>
            <FileInput
              id="vbmeta"
              label={
                <>
                  Stock <code>vbmeta.img</code>
                </>
              }
              accept=".img"
              file={vb.file}
              onFile={(f) => void handleVbmetaFile(f)}
              error={vb.error ? `Rejected: ${vb.error}` : undefined}
            />
            {vb.inspection && vb.file && (
              <>
                <p className="font-mono text-[13px] text-muted">
                  AVB0 v{vb.inspection.avbVersionMajor}.{vb.inspection.avbVersionMinor} · {formatBytes(vb.inspection.fileSize)}{" "}
                  · flags 0x{vb.inspection.originalFlags.toString(16)} → 0x{vb.inspection.patchedFlags.toString(16)}
                  {vb.inspection.releaseString ? ` · ${vb.inspection.releaseString}` : ""}
                </p>
                <Check
                  checked={vb.consented}
                  onChange={(consented) => {
                    if (vb.file) onDispatchImage({ type: "set_vbmeta_consent", file: vb.file, consented });
                  }}
                >
                  This <code>vbmeta.img</code> matches the stock firmware on this phone, and I consent to disabling AVB
                  verity and verification on the target slot.
                </Check>
              </>
            )}
          </>
        )}
      </div>

      <Check
        checked={showExperimental}
        onChange={onShowExperimentalChange}
        description="Unverified device profiles. Only use these if you know how to recover the phone."
      >
        Show experimental devices
      </Check>
    </div>
  );
}
