import type { ComponentProps, SetStateAction } from "react";
import type { ConfigValidationResult, HeadlessConfig } from "../config/schema";
import { DISTRO_LABELS } from "../types/devices";
import { FirstBootSettings } from "./FirstBootSettings";
import { ImageSource } from "./ImageSource";
import { StepTitle } from "./ui";

type ImageSourceProps = ComponentProps<typeof ImageSource>;

interface Props extends ImageSourceProps {
  config: HeadlessConfig;
  onConfigChange: (next: SetStateAction<HeadlessConfig>) => void;
  validation: ConfigValidationResult;
  frigateBlockedTag: string | null;
  selectedReleaseTag?: string | null;
  /** Why Continue is disabled, or null when ready. */
  blocker: string | null;
  onOpenCliExport: () => void;
  onContinue: () => void;
}

export function ConfigureStep({
  config,
  onConfigChange,
  validation,
  frigateBlockedTag,
  selectedReleaseTag,
  blocker,
  onOpenCliExport,
  onContinue,
  ...imageProps
}: Props) {
  return (
    <div className="space-y-8">
      <StepTitle title="Configure">
        {imageProps.selection.bootOnly
          ? "Update boot images and keep your existing operating system."
          : `Install ${DISTRO_LABELS[imageProps.selection.selectedDistro]} from this browser.`}
      </StepTitle>

      <ImageSource {...imageProps} />

      {imageProps.selection.bootOnly ? (
        <section className="border-t border-line pt-6">
          <h2 className="text-base font-semibold">First boot</h2>
          <p className="mt-2 text-sm text-muted">
            Boot images only: the existing userdata and its configuration are kept as they are.
          </p>
        </section>
      ) : (
        <FirstBootSettings
          device={imageProps.device}
          distro={imageProps.selection.selectedDistro}
          config={config}
          onChange={onConfigChange}
          validation={validation}
          frigateBlockedTag={frigateBlockedTag}
          selectedReleaseTag={selectedReleaseTag}
          releases={imageProps.releases}
        />
      )}

      <div className="border-t border-line pt-6">
        <div className="flex flex-col-reverse gap-3 sm:flex-row sm:items-center sm:justify-end">
          <button type="button" className="btn btn-secondary" onClick={onOpenCliExport}>
            Export for CLI
          </button>
          <button type="button" className="btn btn-primary" disabled={blocker !== null} onClick={onContinue}>
            Continue to Connect
          </button>
        </div>
        {blocker && <p className="mt-3 text-right text-sm text-faint">{blocker}</p>}
      </div>
    </div>
  );
}
