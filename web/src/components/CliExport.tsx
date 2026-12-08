import { useEffect, useMemo, useRef, useState } from "react";
import { buildFlashPyCliCommands, buildFlashPyNodeYaml, getNodeYamlUnsupportedSettings } from "../config/cli-export";
import { validateHeadlessConfig, type HeadlessConfig } from "../config/schema";
import { buildNoCloudSeed } from "../config/seed";
import type { SlotName } from "../fastboot/guardrails";
import type { DeviceProfile } from "../types/devices";
import type { VbmetaMode } from "../types/image-selection";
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
  bootOnly: boolean;
  vbmetaMode: VbmetaMode;
  customVbmetaFileName?: string | null;
  targetSlot: SlotName;
  frigateSupported: boolean;
  selectedReleaseTag?: string | null;
}

const SEED_FILES = ["meta-data", "user-data", "network-config"] as const;

export function CliExportDialog({
  open,
  onClose,
  device,
  config,
  bootOnly,
  vbmetaMode,
  customVbmetaFileName,
  targetSlot,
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

  const customize = config.customize && !bootOnly;
  const validation = useMemo(
    () =>
      validateHeadlessConfig(config, {
        allowedCameraIds: device.cameras.map((c) => c.id),
        frigateSupported,
        selectedReleaseTag,
      }),
    [config, device.cameras, frigateSupported, selectedReleaseTag]
  );

  const seed = useMemo(() => {
    if (!open || !customize || !validation.valid) return null;
    try {
      return buildNoCloudSeed(config, {
        instanceId: "headless-preview0000",
        frigateSupported,
        supportsChargeLimit: device.supportsChargeLimit,
        selectedReleaseTag,
        maskSecrets: !revealSecrets,
      });
    } catch {
      return null;
    }
  }, [open, customize, validation.valid, config, frigateSupported, device.supportsChargeLimit, selectedReleaseTag, revealSecrets]);

  const nodeYaml = useMemo(
    () =>
      open && customize
        ? buildFlashPyNodeYaml(config, {
            maskSecrets: !revealSecrets,
            supportsChargeLimit: device.supportsChargeLimit,
          })
        : null,
    [open, customize, config, revealSecrets, device.supportsChargeLimit]
  );
  const gaps = useMemo(() => (customize ? getNodeYamlUnsupportedSettings(config) : []), [customize, config]);
  const commands = open
    ? buildFlashPyCliCommands({
        device: device.codename,
        slot: targetSlot,
        customize,
        vbmetaMode,
        customVbmetaFileName,
        includeUserdata: !bootOnly,
        avbHashFooter: device.avbHashFooter,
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

          <ExportBlock title="Commands" text={commands} />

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

                <ExportBlock
                  title="node.yaml"
                  text={nodeYaml}
                  copyText={() =>
                    buildFlashPyNodeYaml(config, { supportsChargeLimit: device.supportsChargeLimit })
                  }
                  onDownload={() =>
                    downloadTextFile(
                      "node.yaml",
                      buildFlashPyNodeYaml(config, { supportsChargeLimit: device.supportsChargeLimit })
                    )
                  }
                />
                {gaps.length > 0 && (
                  <div className="text-sm text-warn">
                    <p>node.yaml can't express these settings; inject the cloud-init files below instead:</p>
                    <ul className="mt-1 list-disc pl-5">
                      {gaps.map((g) => (
                        <li key={g}>{g}</li>
                      ))}
                    </ul>
                  </div>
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
                        copyText={() =>
                          buildNoCloudSeed(config, {
                            frigateSupported,
                            supportsChargeLimit: device.supportsChargeLimit,
                            maskSecrets: false,
                          })[name] ?? ""
                        }
                        onDownload={() => {
                          const real = buildNoCloudSeed(config, {
                            frigateSupported,
                            supportsChargeLimit: device.supportsChargeLimit,
                            maskSecrets: false,
                          })[name];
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
