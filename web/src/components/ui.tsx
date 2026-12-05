import { useEffect, useRef, useState, type ReactNode } from "react";
import { formatBytes } from "../api/releases";

/** Small presentational primitives. No flashing or config logic lives here. */

export function cx(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(" ");
}

export function StepTitle({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <header>
      <h1 className="text-[22px] leading-tight font-semibold tracking-tight">{title}</h1>
      {children && <p className="mt-1.5 text-muted">{children}</p>}
    </header>
  );
}

export function Section({ title, children, aside }: { title: string; children: ReactNode; aside?: ReactNode }) {
  return (
    <section className="border-t border-line pt-6">
      <div className="mb-4 flex items-baseline justify-between gap-4">
        <h2 className="text-base font-semibold">{title}</h2>
        {aside}
      </div>
      {children}
    </section>
  );
}

interface FieldProps {
  id: string;
  label: ReactNode;
  hint?: ReactNode;
  error?: ReactNode;
  children: ReactNode;
  className?: string;
}

export function Field({ id, label, hint, error, children, className }: FieldProps) {
  return (
    <div className={cx("min-w-0", className)}>
      <label htmlFor={id} className="label">
        {label}
      </label>
      {children}
      {error ? <p className="hint text-danger!">{error}</p> : hint ? <p className="hint">{hint}</p> : null}
    </div>
  );
}

interface PasswordInputProps {
  id: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  labelName: string;
}

export function PasswordInput({ id, value, onChange, placeholder, labelName }: PasswordInputProps) {
  const [visible, setVisible] = useState(false);

  return (
    <div className="relative">
      <input
        id={id}
        type={visible ? "text" : "password"}
        autoComplete="new-password"
        spellCheck={false}
        autoCapitalize="none"
        autoCorrect="off"
        className="input input-password pr-14"
        placeholder={placeholder}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
      <button
        type="button"
        className="absolute top-1/2 right-2.5 -translate-y-1/2 cursor-pointer rounded px-1.5 py-0.5 text-xs font-medium text-muted hover:text-fg"
        aria-label={visible ? `Hide ${labelName}` : `Show ${labelName}`}
        onClick={() => setVisible((v) => !v)}
      >
        {visible ? "Hide" : "Show"}
      </button>
    </div>
  );
}

interface CheckProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  children: ReactNode;
  description?: ReactNode;
}

export function Check({ checked, onChange, disabled, children, description }: CheckProps) {
  return (
    <label className="check">
      <input type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
      <span className="min-w-0">
        {children}
        {description && <span className="mt-0.5 block text-[13px] text-faint">{description}</span>}
      </span>
    </label>
  );
}

export function Switch({ checked, onChange, disabled, children, description }: CheckProps) {
  return (
    <label className={cx("flex items-start justify-between gap-4", disabled ? "cursor-not-allowed" : "cursor-pointer")}>
      <span className="min-w-0 text-sm">
        <span className={cx("font-medium", disabled && "text-faint")}>{children}</span>
        {description && <span className="mt-0.5 block text-[13px] text-faint">{description}</span>}
      </span>
      <input
        type="checkbox"
        role="switch"
        className="switch"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
    </label>
  );
}

export function Notice({
  tone,
  title,
  children,
  role,
}: {
  tone: "warn" | "danger";
  title?: ReactNode;
  children?: ReactNode;
  role?: "alert" | "status";
}) {
  return (
    <div role={role} className={cx("notice", tone === "warn" ? "notice-warn" : "notice-danger")}>
      {title && <p className={cx("font-semibold", tone === "warn" ? "text-warn" : "text-danger")}>{title}</p>}
      {children && <div className={cx("text-muted", Boolean(title) && "mt-1")}>{children}</div>}
    </div>
  );
}

export function Disclosure({
  summary,
  children,
  defaultOpen,
  className,
}: {
  summary: ReactNode;
  children: ReactNode;
  defaultOpen?: boolean;
  className?: string;
}) {
  return (
    <details className={cx("disclosure", className)} open={defaultOpen}>
      <summary>{summary}</summary>
      <div className="mt-4">{children}</div>
    </details>
  );
}

export function CopyButton({ text, label = "Copy" }: { text: string | (() => string); label?: string }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current);
  }, []);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(typeof text === "function" ? text() : text);
      setCopied(true);
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  };

  return (
    <button type="button" className="btn btn-secondary btn-sm" onClick={() => void copy()}>
      {copied ? "Copied" : label}
    </button>
  );
}

export function FileInput({
  id,
  label,
  accept,
  file,
  onFile,
  hint,
  error,
}: {
  id: string;
  label: ReactNode;
  accept: string;
  file: File | null;
  onFile: (file: File | null) => void;
  hint?: ReactNode;
  error?: ReactNode;
}) {
  return (
    <div className="min-w-0">
      <label htmlFor={id} className="label">
        {label}
      </label>
      {file ? (
        <div className="flex min-h-9 min-w-0 items-center gap-3 text-sm">
          <span id={id} className="min-w-0 truncate font-mono text-[13px]" title={file.name}>
            {file.name}
          </span>
          <span className="shrink-0 text-faint">{formatBytes(file.size)}</span>
          <button type="button" className="btn btn-text ml-auto shrink-0 text-sm" onClick={() => onFile(null)}>
            Remove
          </button>
        </div>
      ) : (
        <input
          id={id}
          type="file"
          accept={accept}
          className="block w-full min-w-0 text-sm text-muted file:mr-3 file:cursor-pointer file:rounded-md file:border file:border-solid file:border-line-strong file:bg-canvas file:px-3 file:py-1.5 file:text-sm file:font-medium file:text-fg hover:file:bg-subtle"
          onChange={(e) => onFile(e.target.files?.[0] ?? null)}
        />
      )}
      {error ? <p className="hint text-danger!">{error}</p> : hint ? <p className="hint">{hint}</p> : null}
    </div>
  );
}
