import { Fragment } from "react";
import { cx } from "./ui";

export const STEPS = ["Configure", "Connect", "Install"] as const;

interface Props {
  current: number;
  /** Earlier steps can be revisited unless navigation is locked (flashing, or install finished). */
  locked: boolean;
  flashing: boolean;
  onSelect: (step: number) => void;
}

export function StepIndicator({ current, locked, flashing, onSelect }: Props) {
  return (
    <nav aria-label="Progress" className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm">
      <ol className="flex min-w-0 items-center gap-3">
        {STEPS.map((label, idx) => {
          const isCurrent = idx === current;
          const canGoBack = idx < current && !locked;
          const text = (
            <>
              <span className="tabular-nums">{idx + 1}.</span> {label}
            </>
          );
          return (
            <Fragment key={label}>
              {idx > 0 && <li aria-hidden="true" className="h-px w-5 bg-line-strong sm:w-8" />}
              <li>
                {canGoBack ? (
                  <button type="button" className="cursor-pointer text-muted hover:text-fg" onClick={() => onSelect(idx)}>
                    {text}
                  </button>
                ) : (
                  <span
                    aria-current={isCurrent ? "step" : undefined}
                    className={cx(isCurrent ? "font-semibold text-fg" : idx < current ? "text-muted" : "text-faint")}
                  >
                    {text}
                  </span>
                )}
              </li>
            </Fragment>
          );
        })}
      </ol>
      {flashing && (
        <span role="status" className="ml-auto text-[13px] text-muted">
          Flashing in progress
        </span>
      )}
    </nav>
  );
}
