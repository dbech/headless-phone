import { useEffect, useState } from "react";
import { formatBytes } from "../api/releases";
import { WebUsbFastbootClient } from "../fastboot/client";
import { Notice } from "./ui";

export interface BrowserEnvironment {
  webUsbSupported: boolean;
  secureContext: boolean;
  opfsSupported: boolean;
  quotaBytes: number | null;
  usageBytes: number | null;
  os: "windows" | "linux" | "macos" | "other";
}

/** Rootfs staging needs roughly 730–850 MiB of OPFS scratch space. */
const LOW_QUOTA_BYTES = 1024 * 1024 * 1024;

function detectOs(): BrowserEnvironment["os"] {
  if (typeof navigator === "undefined") return "other";
  const ua = navigator.userAgent.toLowerCase();
  if (ua.includes("windows")) return "windows";
  if (ua.includes("mac os") || ua.includes("macintosh")) return "macos";
  if (ua.includes("linux")) return "linux";
  return "other";
}

export function useBrowserEnvironment(): BrowserEnvironment {
  const [env, setEnv] = useState<BrowserEnvironment>(() => ({
    webUsbSupported: WebUsbFastbootClient.isSupported(),
    secureContext: typeof window !== "undefined" ? window.isSecureContext : true,
    opfsSupported:
      typeof navigator !== "undefined" &&
      Boolean(navigator.storage && typeof navigator.storage.getDirectory === "function"),
    quotaBytes: null,
    usageBytes: null,
    os: detectOs(),
  }));

  useEffect(() => {
    let active = true;
    navigator.storage
      ?.estimate?.()
      .then((est) => {
        if (!active) return;
        setEnv((prev) => ({
          ...prev,
          quotaBytes: typeof est.quota === "number" ? est.quota : null,
          usageBytes: typeof est.usage === "number" ? est.usage : null,
        }));
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, []);

  return env;
}

export function canFlashInBrowser(env: BrowserEnvironment): boolean {
  return env.webUsbSupported && env.secureContext;
}

/** Renders nothing unless something will actually stop or endanger an install. */
export function EnvironmentNotice({ env, onOpenCliExport }: { env: BrowserEnvironment; onOpenCliExport: () => void }) {
  const freeBytes =
    env.quotaBytes !== null && env.usageBytes !== null ? Math.max(0, env.quotaBytes - env.usageBytes) : null;
  const lowQuota = freeBytes !== null && freeBytes < LOW_QUOTA_BYTES;

  if (!canFlashInBrowser(env)) {
    return (
      <Notice
        tone="warn"
        role="alert"
        title={env.secureContext ? "This browser can't flash over USB" : "Open this page over HTTPS"}
      >
        <p>
          {env.secureContext
            ? "WebUSB needs Chrome, Edge or another Chromium browser. You can still configure the phone here and flash it with the command-line tool."
            : "Browsers only allow WebUSB on https:// or localhost. You can still configure the phone here and flash it with the command-line tool."}
        </p>
        <button type="button" className="btn btn-text mt-2" onClick={onOpenCliExport}>
          Open CLI export
        </button>
      </Notice>
    );
  }

  if (!env.opfsSupported || lowQuota) {
    return (
      <Notice tone="warn" role="alert" title="Not enough browser storage">
        {env.opfsSupported
          ? `About ${formatBytes(freeBytes ?? 0)} is free. A full install stages ~850 MiB in browser storage; leave private browsing or free up disk space first.`
          : "This browser doesn't expose the Origin Private File System, which a full install needs to stage the rootfs. Use a current Chromium browser outside private browsing."}
      </Notice>
    );
  }

  return null;
}
