import type { Mock } from "vitest";

export interface MockUsbDeviceOptions {
  configurations?: USBConfiguration[];
  open?: () => Promise<void>;
  close?: () => Promise<void>;
  selectConfiguration?: (configurationValue: number) => Promise<void>;
  claimInterface?: (interfaceNumber: number) => Promise<void>;
  releaseInterface?: (interfaceNumber: number) => Promise<void>;
  selectAlternateInterface?: (interfaceNumber: number, alternateSetting: number) => Promise<void>;
  transferOut?: (endpointNumber: number, data: BufferSource) => Promise<USBOutTransferResult>;
  transferIn?: (endpointNumber: number, length: number) => Promise<USBInTransferResult>;
}

const DEFAULT_FASTBOOT_CONFIGURATIONS = [
  {
    configurationValue: 1,
    interfaces: [
      {
        interfaceNumber: 0,
        alternates: [
          {
            alternateSetting: 0,
            interfaceClass: 0xff,
            interfaceSubclass: 0x42,
            interfaceProtocol: 0x03,
            endpoints: [
              { direction: "in", type: "bulk", endpointNumber: 1 },
              { direction: "out", type: "bulk", endpointNumber: 2 },
            ],
          },
        ],
      },
    ],
  },
] as unknown as USBConfiguration[];

function bufferSourceToBytes(data: BufferSource): Uint8Array {
  return data instanceof ArrayBuffer
    ? new Uint8Array(data)
    : new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
}

export function createBaseMockUsbDevice(opts: MockUsbDeviceOptions = {}): USBDevice {
  let opened = false;
  const mock = {
    get opened() {
      return opened;
    },
    manufacturerName: "Google",
    productName: "Android Bootloader",
    configuration: { configurationValue: 1 },
    configurations: opts.configurations ?? DEFAULT_FASTBOOT_CONFIGURATIONS,
    open:
      opts.open ??
      (async () => {
        opened = true;
      }),
    close:
      opts.close ??
      (async () => {
        opened = false;
      }),
    selectConfiguration: opts.selectConfiguration ?? (async () => undefined),
    claimInterface: opts.claimInterface ?? (async () => undefined),
    releaseInterface: opts.releaseInterface ?? (async () => undefined),
    selectAlternateInterface: opts.selectAlternateInterface ?? (async () => undefined),
    transferOut:
      opts.transferOut ??
      (async (_ep: number, data: BufferSource) =>
        ({ status: "ok", bytesWritten: bufferSourceToBytes(data).byteLength }) as USBOutTransferResult),
    transferIn:
      opts.transferIn ??
      (async () => {
        const encoded = new TextEncoder().encode("OKAY");
        return {
          status: "ok",
          data: new DataView(encoded.buffer, encoded.byteOffset, encoded.byteLength),
        } as USBInTransferResult;
      }),
  };
  return mock as unknown as USBDevice;
}

export interface MockUsbConfig {
  responses: string[];
  shortWriteOnTransfer?: number;
}

export function createMockUsbDevice(cfg: MockUsbConfig): { device: USBDevice; sentCommands: string[] } {
  const sentCommands: string[] = [];
  let outCalls = 0;
  let respIdx = 0;

  const device = createBaseMockUsbDevice({
    transferOut: async (_ep, data) => {
      outCalls += 1;
      const bytes = bufferSourceToBytes(data);
      if (bytes.byteLength <= 64) {
        sentCommands.push(new TextDecoder().decode(bytes));
      }
      if (cfg.shortWriteOnTransfer === outCalls) {
        return { status: "ok", bytesWritten: Math.max(0, bytes.byteLength - 1) } as USBOutTransferResult;
      }
      return { status: "ok", bytesWritten: bytes.byteLength } as USBOutTransferResult;
    },
    transferIn: async () => {
      const next = cfg.responses[respIdx++] ?? "OKAY";
      const encoded = new TextEncoder().encode(next);
      return {
        status: "ok",
        data: new DataView(encoded.buffer, encoded.byteOffset, encoded.byteLength),
      } as USBInTransferResult;
    },
  });

  return { device, sentCommands };
}

export function createFastbootVarMockDevice(vars: Record<string, string | null>): {
  device: USBDevice;
  queriedVars: string[];
} {
  const queriedVars: string[] = [];
  let pendingResponse = "OKAY";

  const device = createBaseMockUsbDevice({
    transferOut: async (_ep, data) => {
      const bytes = bufferSourceToBytes(data);
      const cmd = new TextDecoder().decode(bytes);
      if (cmd.startsWith("getvar:")) {
        const name = cmd.slice("getvar:".length);
        queriedVars.push(name);
        const val = vars[name];
        pendingResponse = val === undefined || val === null ? `FAILunknown var ${name}` : `OKAY${val}`;
      } else {
        pendingResponse = "OKAY";
      }
      return { status: "ok", bytesWritten: bytes.byteLength } as USBOutTransferResult;
    },
    transferIn: async () => {
      const encoded = new TextEncoder().encode(pendingResponse);
      return {
        status: "ok",
        data: new DataView(encoded.buffer, encoded.byteOffset, encoded.byteLength),
      } as USBInTransferResult;
    },
  });

  return { device, queriedVars };
}

export type SpyTransferOut = Mock<(endpointNumber: number, data: BufferSource) => Promise<USBOutTransferResult>>;
