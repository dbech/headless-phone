import type { NoCloudSeedFiles } from "../config/seed";
import type { SparseIngestStats } from "../storage/sparse-store";
import type { DevicePartitionLimits, Distro } from "../types/devices";
import type { RootfsCapabilities } from "../wasm/ext4-seed";

export interface BootBundleResult {
  bootImg: Uint8Array;
  initBootImg?: Uint8Array;
  vendorBootImg?: Uint8Array;
  vendorKernelBootImg?: Uint8Array;
  dtboImg?: Uint8Array;
  buildInfoText?: string;
  kernelRelease?: string;
  outerSha256?: string;
  outerVerified?: boolean;
  innerVerified: boolean;
  innerSha256: Record<string, string>;
}

export interface ResparsePieceMeta {
  index: number;
  totalPieces: number;
  encodedByteSize: number;
}

export interface UserdataPrepareResult {
  stats: SparseIngestStats;
  capabilities: RootfsCapabilities;
  outerSha256: string;
  outerVerified: boolean;
  seedInjected: boolean;
  devicePkgsInjected: boolean;
  pieces: ResparsePieceMeta[];
}

export type DevicePkgsSource =
  | { kind: "url"; url: string; expectedSize?: number; expectedSha256?: string }
  | { kind: "file"; file: File; expectedSha256?: string };

export type WorkerRequest =
  | { id: number; type: "sweep_stale" }
  | {
      id: number;
      type: "prepare_boot_bundle";
      source:
        | { kind: "url"; url: string; expectedSize?: number; expectedSha256?: string }
        | { kind: "file"; file: File; expectedSha256?: string };
      expectedDevice?: string;
      connectedProduct?: string;
      partitionLimits: DevicePartitionLimits;
      requireInitBoot: boolean;
      requireVendorBoot: boolean;
      requireVendorKernelBoot: boolean;
      requireDtbo: boolean;
    }
  | {
      id: number;
      type: "prepare_userdata";
      source:
        | { kind: "url"; url: string; format: "simg.zst"; expectedSize?: number; expectedSha256?: string }
        | { kind: "file"; file: File; format: "simg.zst" | "simg" | "ext4"; expectedSha256?: string };
      maxLogicalBytes: number;
      maxDownloadSize: number;
      expectedDevice?: string;
      expectedDistro: Distro;
      expectedKernelRelease?: string;
      devicePkgsSource?: DevicePkgsSource;
      seedFiles?: NoCloudSeedFiles;
      seedAccountCheck?: { username: string; hasCredentials: boolean };
      requireFrigateCaps?: { internalCamera: boolean; pinnedRef?: string; deviceSoc?: string };
    }
  | {
      id: number;
      type: "open_piece_stream";
      pieceIndex: number;
      sliceBytes: number;
    }
  | {
      id: number;
      type: "next_piece_slice";
    }
  | { id: number; type: "cleanup" };

export type WorkerProgressEvent = {
  type: "progress";
  requestId: number;
  stage: "downloading" | "verifying" | "extracting" | "decompressing" | "injecting" | "planning";
  loadedBytes: number;
  totalBytes: number;
  detail: string;
};

export type WorkerResponse =
  | WorkerProgressEvent
  | { id: number; type: "ok"; payload: unknown }
  | { id: number; type: "error"; message: string };
