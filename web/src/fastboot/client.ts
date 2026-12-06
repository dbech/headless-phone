/**
 * WebUSB Android Fastboot protocol client for headless-phone.
 *
 * Implements the AOSP fastboot USB bulk protocol (interface 0xff/0x42/0x03) with:
 *   - Fail-closed command & partition guardrails (assertSafeFastbootCommand)
 *   - Strict DATA<hex8> echo verification & USB transfer status/byte-count checks
 *   - 1 MiB bulk transfer slicing for reliable Windows WinUSB / macOS / Linux USB throughput
 *   - Terminal `uncertain` session fault state on any timeout or mid-command USB error
 *   - Slot-bound flash execution: activates slot ONLY after all writes succeed, and
 *     verifies getvar:current-slot == targetSlot before optional reboot.
 */

import {
  assertAllowedFlashPartition,
  assertSafeFastbootCommand,
  assertValidSlot,
  type SlotName,
} from "./guardrails";

export const FASTBOOT_USB_FILTERS: USBDeviceFilter[] = [
  { classCode: 0xff, subclassCode: 0x42, protocolCode: 0x03 },
];

export const USB_BULK_SLICE_BYTES = 1024 * 1024; // 1 MiB per transferOut
const RESPONSE_MAX_BYTES = 4096;
const DEFAULT_CMD_TIMEOUT_MS = 30_000;
const DEFAULT_FLASH_TIMEOUT_MS = 180_000;

export type FastbootSessionState = "disconnected" | "connected" | "uncertain";

export interface FastbootLogEntry {
  timestamp: string;
  level: "info" | "warn" | "error" | "ok";
  message: string;
}

export type FastbootVarResult =
  | { status: "ok"; value: string }
  | { status: "unsupported" | "fail"; reason: string };

const UNSUPPORTED_VAR_RE = /^\s*$|not\s*found|unknown|unsupported|not\s*supported|invalid\s*argument/i;

export class FastbootProtocolError extends Error {
  readonly code: "FAIL" | "TIMEOUT" | "USB_IO" | "UNCERTAIN" | "PROTOCOL";
  constructor(
    code: "FAIL" | "TIMEOUT" | "USB_IO" | "UNCERTAIN" | "PROTOCOL",
    message: string
  ) {
    super(message);
    this.name = "FastbootProtocolError";
    this.code = code;
  }
}

export interface FastbootProgress {
  sentBytes: number;
  totalBytes: number;
}

export interface FlashStepSpec {
  partition: string;
  label: string;
  totalBytes: number;
  /** Either raw bytes for small boot/vbmeta images, or multi-piece sparse stream provider. */
  rawBytes?: Uint8Array;
  sparsePieces?: Array<{
    index: number;
    totalPieces: number;
    encodedByteSize: number;
    getSlices: () => AsyncIterable<Uint8Array> | Iterable<Uint8Array>;
  }>;
}

export interface SlotBoundFlashPlan {
  slot: SlotName;
  steps: FlashStepSpec[];
  rebootAfter: boolean;
  maxDownloadSize?: number;
}

export function describeWebUsbError(err: unknown): string {
  if (err instanceof DOMException) {
    if (err.name === "NotFoundError") {
      return "No fastboot device was selected in the browser USB picker.";
    }
    if (err.name === "SecurityError") {
      return "USB permission denied. On Linux, install udev rules for your phone's USB vendor ID (18d1 for Google Pixel, 22b8 for Motorola); on Windows, bind WinUSB via the vendor driver or Zadig.";
    }
    if (err.name === "NetworkError") {
      return "Failed to claim the USB interface. Close any other program using the phone (native fastboot, adb, Android Studio) or install WinUSB / the vendor USB driver on Windows.";
    }
    if (err.name === "InvalidStateError") {
      return "USB device was disconnected or reset. Reconnect the cable and click Connect Device again.";
    }
  }
  return err instanceof Error ? err.message : String(err);
}

function withTimeout<T>(promise: Promise<T>, timeoutMs: number, label: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  return new Promise<T>((resolve, reject) => {
    timer = setTimeout(() => {
      reject(
        new FastbootProtocolError(
          "TIMEOUT",
          `Timed out after ${Math.round(timeoutMs / 1000)}s waiting for ${label}`
        )
      );
    }, timeoutMs);
    promise.then(
      (val) => {
        if (timer !== undefined) clearTimeout(timer);
        resolve(val);
      },
      (err) => {
        if (timer !== undefined) clearTimeout(timer);
        reject(err);
      }
    );
  });
}

function findFastbootInterface(device: USBDevice): {
  configurationValue: number;
  interfaceNumber: number;
  alternateSetting: number;
  epIn: number;
  epOut: number;
} {
  for (const config of device.configurations) {
    for (const iface of config.interfaces) {
      for (const alt of iface.alternates) {
        if (
          alt.interfaceClass === 0xff &&
          alt.interfaceSubclass === 0x42 &&
          alt.interfaceProtocol === 0x03
        ) {
          const epIn = alt.endpoints.find((e) => e.direction === "in" && e.type === "bulk");
          const epOut = alt.endpoints.find((e) => e.direction === "out" && e.type === "bulk");
          if (epIn && epOut) {
            return {
              configurationValue: config.configurationValue,
              interfaceNumber: iface.interfaceNumber,
              alternateSetting: alt.alternateSetting,
              epIn: epIn.endpointNumber,
              epOut: epOut.endpointNumber,
            };
          }
        }
      }
    }
  }
  throw new FastbootProtocolError(
    "PROTOCOL",
    "Connected USB device does not expose a Fastboot bulk interface (0xff/0x42/0x03). Ensure the phone is in bootloader fastboot mode."
  );
}

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: false });

export class WebUsbFastbootClient {
  private device: USBDevice | null = null;
  private interfaceNumber = -1;
  private epIn = -1;
  private epOut = -1;
  private state: FastbootSessionState = "disconnected";
  private activeSessionId = 0;
  private nextSessionId = 1;
  private readonly onLog?: (entry: FastbootLogEntry) => void;

  constructor(options?: { onLog?: (entry: FastbootLogEntry) => void }) {
    this.onLog = options?.onLog;
  }

  get sessionState(): FastbootSessionState {
    return this.state;
  }

  get sessionId(): number {
    return this.activeSessionId;
  }

  get usbDevice(): USBDevice | null {
    return this.device;
  }

  private log(level: FastbootLogEntry["level"], message: string): void {
    this.onLog?.({
      timestamp: new Date().toISOString().slice(11, 19),
      level,
      message,
    });
  }

  static isSupported(): boolean {
    return typeof navigator !== "undefined" && "usb" in navigator && typeof navigator.usb?.requestDevice === "function";
  }

  async requestAndConnect(): Promise<USBDevice> {
    if (!WebUsbFastbootClient.isSupported()) {
      throw new FastbootProtocolError(
        "PROTOCOL",
        "WebUSB is unavailable in this browser. Use a Chromium-based browser (Chrome, Edge, Brave) over HTTPS or localhost."
      );
    }
    const dev = await navigator.usb.requestDevice({ filters: FASTBOOT_USB_FILTERS });
    await this.connectDevice(dev);
    return dev;
  }

  async connectDevice(device: USBDevice): Promise<void> {
    if (this.device && this.device !== device) {
      await this.disconnect().catch(() => undefined);
    }
    const match = findFastbootInterface(device);
    try {
      if (!device.opened) {
        await device.open();
      }
      if (!device.configuration || device.configuration.configurationValue !== match.configurationValue) {
        await device.selectConfiguration(match.configurationValue);
      }
      await device.claimInterface(match.interfaceNumber);
      if (match.alternateSetting !== 0) {
        await device.selectAlternateInterface(match.interfaceNumber, match.alternateSetting);
      }
    } catch (err) {
      await device.close().catch(() => undefined);
      throw new FastbootProtocolError("USB_IO", describeWebUsbError(err));
    }

    this.device = device;
    this.interfaceNumber = match.interfaceNumber;
    this.epIn = match.epIn;
    this.epOut = match.epOut;
    this.state = "connected";
    this.activeSessionId = this.nextSessionId++;
    this.log(
      "ok",
      `Connected WebUSB fastboot device (${device.manufacturerName ?? "Unknown"} ${device.productName ?? "Fastboot"})`
    );
  }

  async disconnect(): Promise<void> {
    const dev = this.device;
    const iface = this.interfaceNumber;
    this.device = null;
    this.interfaceNumber = -1;
    this.epIn = -1;
    this.epOut = -1;
    this.state = "disconnected";
    this.activeSessionId = 0;
    if (!dev) return;
    try {
      if (dev.opened) {
        if (iface >= 0) {
          await dev.releaseInterface(iface).catch(() => undefined);
        }
        await dev.close().catch(() => undefined);
      }
    } catch {
      // Ignore close cleanup errors
    }
  }

  private async enterUncertainState(reason: string): Promise<never> {
    this.state = "uncertain";
    this.activeSessionId = 0;
    this.log(
      "error",
      `Session entered UNCERTAIN state (${reason}). Closing USB handle — reconnect and re-run preflight before retrying.`
    );
    const dev = this.device;
    const iface = this.interfaceNumber;
    this.device = null;
    this.interfaceNumber = -1;
    this.epIn = -1;
    this.epOut = -1;
    if (dev?.opened) {
      if (iface >= 0) {
        await dev.releaseInterface(iface).catch(() => undefined);
      }
      await dev.close().catch(() => undefined);
    }
    throw new FastbootProtocolError(
      "UNCERTAIN",
      `Fastboot USB transfer failed in an uncertain state: ${reason}. Reconnect the device and re-verify state before retrying.`
    );
  }

  private assertReady(): USBDevice {
    if (this.state === "uncertain") {
      throw new FastbootProtocolError(
        "UNCERTAIN",
        "Previous USB transfer ended in an uncertain state. Reconnect the device and re-run preflight."
      );
    }
    if (this.state !== "connected" || !this.device || !this.device.opened) {
      throw new FastbootProtocolError("USB_IO", "Fastboot device is not connected.");
    }
    return this.device;
  }

  private async transferOutChecked(data: Uint8Array, timeoutMs: number, label: string): Promise<void> {
    const dev = this.assertReady();
    let res: USBOutTransferResult;
    try {
      // Pass a clean copy-free BufferSource slice matching exact byte bounds
      const payload =
        data.byteOffset === 0 && data.byteLength === data.buffer.byteLength
          ? (data as BufferSource)
          : (data.subarray(0, data.byteLength) as BufferSource);
      res = await withTimeout(dev.transferOut(this.epOut, payload), timeoutMs, label);
    } catch (err) {
      await this.enterUncertainState(err instanceof Error ? err.message : String(err));
      throw err; // unreachable
    }
    if (res.status !== "ok") {
      await this.enterUncertainState(`USB OUT status '${res.status}' during ${label}`);
    }
    if (res.bytesWritten !== data.byteLength) {
      await this.enterUncertainState(
        `Short USB OUT transfer during ${label}: wrote ${res.bytesWritten} of ${data.byteLength} bytes`
      );
    }
  }

  private async readResponse(
    timeoutMs: number,
    label: string,
    expectData = false
  ): Promise<{ status: "OKAY" | "DATA"; payload: string; infoLines: string[] }> {
    const dev = this.assertReady();
    const infoLines: string[] = [];
    const textChunks: string[] = [];

    while (true) {
      let res: USBInTransferResult;
      try {
        res = await withTimeout(dev.transferIn(this.epIn, RESPONSE_MAX_BYTES), timeoutMs, label);
      } catch (err) {
        await this.enterUncertainState(err instanceof Error ? err.message : String(err));
        throw err; // unreachable
      }

      if (res.status !== "ok" || !res.data || res.data.byteLength < 4) {
        await this.enterUncertainState(
          `Invalid USB IN response (status=${res.status}, bytes=${res.data?.byteLength ?? 0}) during ${label}`
        );
      }

      const raw = new Uint8Array(res.data!.buffer, res.data!.byteOffset, res.data!.byteLength);
      const tag = decoder.decode(raw.subarray(0, 4));
      const body = decoder.decode(raw.subarray(4));

      if (tag === "INFO") {
        infoLines.push(body);
        this.log("info", `(bootloader) ${body}`);
        continue;
      }
      if (tag === "TEXT") {
        textChunks.push(body);
        continue;
      }
      if (tag === "FAIL") {
        throw new FastbootProtocolError("FAIL", `Bootloader rejected ${label}: ${body || "unknown error"}`);
      }
      if (tag === "OKAY") {
        if (expectData) {
          throw new FastbootProtocolError(
            "PROTOCOL",
            `Expected DATA response for ${label}, but received OKAY${body}`
          );
        }
        return {
          status: "OKAY",
          payload: textChunks.length > 0 ? textChunks.join("") + body : body,
          infoLines,
        };
      }
      if (tag === "DATA") {
        if (!expectData) {
          throw new FastbootProtocolError(
            "PROTOCOL",
            `Unexpected DATA${body} response for ${label}`
          );
        }
        return { status: "DATA", payload: body, infoLines };
      }

      await this.enterUncertainState(`Unknown fastboot response prefix '${tag}' during ${label}`);
    }
  }

  async runCommand(command: string, timeoutMs = DEFAULT_CMD_TIMEOUT_MS): Promise<string> {
    assertSafeFastbootCommand(command);
    this.assertReady();
    await this.transferOutChecked(encoder.encode(command), timeoutMs, `command '${command}'`);
    const resp = await this.readResponse(timeoutMs, `command '${command}'`, false);
    return resp.payload;
  }

  async getVarDetailed(name: string): Promise<FastbootVarResult> {
    try {
      const val = await this.runCommand(`getvar:${name}`);
      return { status: "ok", value: val.trim() };
    } catch (err) {
      if (err instanceof FastbootProtocolError && err.code === "FAIL") {
        // Extract raw bootloader reason after "Fastboot FAIL (...): "
        const colonIdx = err.message.indexOf("): ");
        const reason = colonIdx >= 0 ? err.message.slice(colonIdx + 3).trim() : err.message.trim();
        return {
          status: UNSUPPORTED_VAR_RE.test(reason) ? "unsupported" : "fail",
          reason,
        };
      }
      throw err;
    }
  }

  async getVar(name: string): Promise<string | null> {
    const res = await this.getVarDetailed(name);
    return res.status === "ok" ? res.value : null;
  }

  async downloadStream(
    totalBytes: number,
    slices: AsyncIterable<Uint8Array> | Iterable<Uint8Array>,
    onProgress?: (p: FastbootProgress) => void
  ): Promise<void> {
    if (!Number.isInteger(totalBytes) || totalBytes <= 0 || totalBytes > 0xffffffff) {
      throw new FastbootProtocolError("PROTOCOL", `Invalid download size: ${totalBytes}`);
    }
    const hexSize = totalBytes.toString(16).padStart(8, "0");
    const cmd = `download:${hexSize}`;
    assertSafeFastbootCommand(cmd);

    await this.transferOutChecked(encoder.encode(cmd), DEFAULT_CMD_TIMEOUT_MS, cmd);
    const dataResp = await this.readResponse(DEFAULT_CMD_TIMEOUT_MS, cmd, true);
    const echoedSize = Number.parseInt(dataResp.payload.trim(), 16);
    if (!Number.isSafeInteger(echoedSize) || echoedSize !== totalBytes) {
      await this.enterUncertainState(
        `Bootloader DATA size mismatch: requested 0x${hexSize} (${totalBytes}), got DATA${dataResp.payload}`
      );
    }

    let sent = 0;
    try {
      for await (const chunk of slices) {
        let off = 0;
        while (off < chunk.byteLength) {
          const take = Math.min(USB_BULK_SLICE_BYTES, chunk.byteLength - off);
          const slice = chunk.subarray(off, off + take);
          await this.transferOutChecked(slice, DEFAULT_CMD_TIMEOUT_MS, `download payload (${sent}/${totalBytes})`);
          sent += take;
          off += take;
          onProgress?.({ sentBytes: sent, totalBytes });
        }
      }
    } catch (err) {
      if (err instanceof FastbootProtocolError && err.code === "UNCERTAIN") {
        throw err;
      }
      await this.enterUncertainState(
        `Payload stream aborted mid-download (${sent}/${totalBytes} bytes sent): ${
          err instanceof Error ? err.message : String(err)
        }`
      );
    }

    if (sent !== totalBytes) {
      await this.enterUncertainState(
        `Download stream length mismatch: sent ${sent} bytes, promised ${totalBytes} bytes`
      );
    }

    await this.readResponse(DEFAULT_FLASH_TIMEOUT_MS, `download completion (${totalBytes} B)`, false);
  }

  async downloadBuffer(data: Uint8Array, onProgress?: (p: FastbootProgress) => void): Promise<void> {
    await this.downloadStream(data.byteLength, [data], onProgress);
  }

  async flashRawPartition(
    partition: string,
    data: Uint8Array,
    onProgress?: (p: FastbootProgress) => void
  ): Promise<void> {
    assertAllowedFlashPartition(partition);
    this.log("info", `Downloading ${partition} (${data.byteLength} bytes)...`);
    await this.downloadBuffer(data, onProgress);
    this.log("info", `Flashing ${partition}...`);
    await this.runCommand(`flash:${partition}`, DEFAULT_FLASH_TIMEOUT_MS);
    this.log("ok", `Flashed ${partition}`);
  }

  async setActiveSlot(slot: SlotName): Promise<void> {
    assertValidSlot(slot);
    this.log("info", `Activating slot ${slot}...`);
    await this.runCommand(`set_active:${slot}`);
    const verifiedRaw = await this.getVar("current-slot");
    const verified = verifiedRaw?.replace(/^_/, "").toLowerCase();
    if (verified !== slot) {
      throw new FastbootProtocolError(
        "PROTOCOL",
        `Slot activation verification failed: requested '${slot}', bootloader reports current-slot='${verifiedRaw ?? "<missing>"}'`
      );
    }
    this.log("ok", `Verified active slot is '${verified}'`);
  }

  async reboot(): Promise<void> {
    this.log("info", "Rebooting device into headless-phone...");
    await this.runCommand("reboot");
    await this.disconnect();
  }

  async rebootBootloader(): Promise<void> {
    this.log("info", "Rebooting into bootloader...");
    await this.runCommand("reboot-bootloader");
    await this.disconnect();
  }

  /**
   * Execute a validated slot-bound flash plan:
   *   1. Flash every partition in order (including multi-piece resparse userdata)
   *   2. Activate target slot ONLY after every partition write returns OKAY
   *   3. Verify getvar:current-slot === plan.slot before optional reboot
   */
  async executeSlotBoundFlashPlan(
    plan: SlotBoundFlashPlan,
    callbacks?: {
      onStepStart?: (stepIndex: number, step: FlashStepSpec) => void;
      onStepProgress?: (stepIndex: number, sentBytes: number, totalBytes: number, detail: string) => void;
      onStepComplete?: (stepIndex: number, step: FlashStepSpec) => void;
      onPhaseChange?: (phase: "flashing" | "activating" | "rebooting" | "done") => void;
    }
  ): Promise<void> {
    assertValidSlot(plan.slot);
    if (plan.steps.length === 0) {
      throw new FastbootProtocolError("PROTOCOL", "Refusing empty flash plan");
    }

    // Pre-validate every partition target and payload bounds before writing a single byte.
    for (const step of plan.steps) {
      assertAllowedFlashPartition(step.partition);
      if (step.partition !== "userdata" && !step.partition.endsWith(`_${plan.slot}`)) {
        throw new FastbootProtocolError(
          "PROTOCOL",
          `Flash plan partition '${step.partition}' does not match target slot '${plan.slot}'`
        );
      }
      if (step.rawBytes) {
        if (step.rawBytes.byteLength === 0) {
          throw new FastbootProtocolError("PROTOCOL", `Refusing empty (0-byte) payload for '${step.partition}'`);
        }
        if (step.rawBytes.byteLength !== step.totalBytes) {
          throw new FastbootProtocolError(
            "PROTOCOL",
            `Payload size mismatch for '${step.partition}' (${step.rawBytes.byteLength} vs ${step.totalBytes})`
          );
        }
        if (plan.maxDownloadSize !== undefined && step.rawBytes.byteLength > plan.maxDownloadSize) {
          throw new FastbootProtocolError(
            "PROTOCOL",
            `Raw payload for '${step.partition}' (${step.rawBytes.byteLength} B) exceeds max-download-size (${plan.maxDownloadSize} B)`
          );
        }
      } else if (step.sparsePieces && step.sparsePieces.length > 0) {
        for (const piece of step.sparsePieces) {
          if (piece.encodedByteSize <= 0) {
            throw new FastbootProtocolError(
              "PROTOCOL",
              `Refusing empty sparse piece ${piece.index + 1} for '${step.partition}'`
            );
          }
          if (plan.maxDownloadSize !== undefined && piece.encodedByteSize > plan.maxDownloadSize) {
            throw new FastbootProtocolError(
              "PROTOCOL",
              `Sparse piece ${piece.index + 1} for '${step.partition}' (${piece.encodedByteSize} B) exceeds max-download-size (${plan.maxDownloadSize} B)`
            );
          }
        }
      } else {
        throw new FastbootProtocolError("PROTOCOL", `Flash step '${step.partition}' has no payload`);
      }
    }

    callbacks?.onPhaseChange?.("flashing");

    for (let i = 0; i < plan.steps.length; i += 1) {
      const step = plan.steps[i]!;
      callbacks?.onStepStart?.(i, step);

      if (step.rawBytes) {
        await this.flashRawPartition(step.partition, step.rawBytes, (p) => {
          callbacks?.onStepProgress?.(i, p.sentBytes, p.totalBytes, `Transferring ${step.partition}`);
        });
      } else if (step.sparsePieces) {
        const totalEncoded = step.sparsePieces.reduce((sum, p) => sum + p.encodedByteSize, 0);
        let cumulativeBefore = 0;

        for (const piece of step.sparsePieces) {
          const pieceLabel = `Chunk ${piece.index + 1}/${piece.totalPieces}`;
          this.log(
            "info",
            `Downloading ${step.partition} ${pieceLabel} (${piece.encodedByteSize} bytes)...`
          );
          await this.downloadStream(piece.encodedByteSize, piece.getSlices(), (p) => {
            callbacks?.onStepProgress?.(
              i,
              cumulativeBefore + p.sentBytes,
              totalEncoded,
              `${pieceLabel} — transferring`
            );
          });
          callbacks?.onStepProgress?.(
            i,
            cumulativeBefore + piece.encodedByteSize,
            totalEncoded,
            `${pieceLabel} — writing to flash`
          );
          this.log("info", `Flashing ${step.partition} ${pieceLabel}...`);
          await this.runCommand(`flash:${step.partition}`, DEFAULT_FLASH_TIMEOUT_MS);
          cumulativeBefore += piece.encodedByteSize;
        }
        this.log("ok", `Flashed ${step.partition} (${step.sparsePieces.length} sparse chunk(s))`);
      }

      callbacks?.onStepComplete?.(i, step);
    }

    callbacks?.onPhaseChange?.("activating");
    await this.setActiveSlot(plan.slot);

    if (plan.rebootAfter) {
      callbacks?.onPhaseChange?.("rebooting");
      await this.reboot();
    }

    callbacks?.onPhaseChange?.("done");
  }
}
