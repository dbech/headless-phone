import { rootfsForDistro, type ReleaseSummary } from "../api/releases";
import type { VbmetaInspection } from "../fastboot/vbmeta";
import { DEFAULT_DISTRO, DISTRO_LABELS, type Distro, type DeviceProfile } from "./devices";

export type ImageSourceMode = "release" | "local";

export interface LocalImageSelection {
  bootBundleFile: File | null;
  bootImgFile: File | null;
  initBootImgFile: File | null;
  vendorBootImgFile: File | null;
  vendorKernelBootImgFile: File | null;
  dtboImgFile: File | null;
  userdataFile: File | null;
}

export type VbmetaMode = "auto" | "custom" | "skip";

export interface VbmetaSelection {
  mode: VbmetaMode;
  file: File | null;
  bytes: Uint8Array | null;
  inspection: VbmetaInspection | null;
  error: string | null;
  consented: boolean;
}

export interface ImageSelectionState {
  mode: ImageSourceMode;
  selectedDistro: Distro;
  selectedReleaseTag: string;
  bootOnly: boolean;
  local: LocalImageSelection;
  vbmeta: VbmetaSelection;
}

export function createEmptyVbmetaSelection(mode: VbmetaMode = "auto"): VbmetaSelection {
  return { mode, file: null, bytes: null, inspection: null, error: null, consented: false };
}

export function createEmptyLocalSelection(): LocalImageSelection {
  return {
    bootBundleFile: null,
    bootImgFile: null,
    initBootImgFile: null,
    vendorBootImgFile: null,
    vendorKernelBootImgFile: null,
    dtboImgFile: null,
    userdataFile: null,
  };
}

export function createInitialImageSelection(): ImageSelectionState {
  return {
    mode: "release",
    selectedDistro: DEFAULT_DISTRO,
    selectedReleaseTag: "",
    bootOnly: false,
    local: createEmptyLocalSelection(),
    vbmeta: createEmptyVbmetaSelection(),
  };
}

export interface ImageFlowState {
  selection: ImageSelectionState;
  sharedUserdataAcked: boolean;
  experimentalDeviceAcked: boolean;
  vbmetaAttested: boolean;
}

export type ImageFlowAction =
  | { type: "set_distro"; distro: Distro }
  | { type: "set_mode"; mode: ImageSourceMode }
  | { type: "set_release_tag"; tag: string; onlyIfEmpty?: boolean }
  | { type: "set_boot_only"; bootOnly: boolean }
  | { type: "set_local_file"; field: keyof LocalImageSelection; file: File | null }
  | { type: "set_vbmeta_mode"; mode: VbmetaMode }
  | { type: "set_vbmeta"; vbmeta: Omit<VbmetaSelection, "mode"> }
  | { type: "set_vbmeta_consent"; file: File; consented: boolean }
  | { type: "set_shared_userdata_acked"; acked: boolean }
  | { type: "set_experimental_device_acked"; acked: boolean }
  | { type: "set_vbmeta_attested"; attested: boolean }
  | { type: "reset_acks" }
  | { type: "select_device"; releaseTag: string; distro?: Distro }
  | { type: "reset_all"; releaseTag: string };

export function createInitialImageFlowState(): ImageFlowState {
  return {
    selection: createInitialImageSelection(),
    sharedUserdataAcked: false,
    experimentalDeviceAcked: false,
    vbmetaAttested: false,
  };
}

export function imageFlowReducer(state: ImageFlowState, action: ImageFlowAction): ImageFlowState {
  switch (action.type) {
    case "set_distro":
      return {
        ...state,
        selection: { ...state.selection, selectedDistro: action.distro },
        experimentalDeviceAcked: false,
        sharedUserdataAcked: false,
        vbmetaAttested: false,
      };
    case "set_mode":
      return { ...state, selection: { ...state.selection, mode: action.mode } };
    case "set_release_tag":
      if (action.onlyIfEmpty && state.selection.selectedReleaseTag) return state;
      return { ...state, selection: { ...state.selection, selectedReleaseTag: action.tag } };
    case "set_boot_only":
      return {
        ...state,
        selection: { ...state.selection, bootOnly: action.bootOnly },
        sharedUserdataAcked: state.selection.bootOnly && !action.bootOnly ? false : state.sharedUserdataAcked,
        experimentalDeviceAcked:
          state.selection.bootOnly !== action.bootOnly ? false : state.experimentalDeviceAcked,
      };
    case "set_local_file":
      return {
        ...state,
        selection: {
          ...state.selection,
          local: { ...state.selection.local, [action.field]: action.file },
        },
      };
    case "set_vbmeta_mode":
      if (action.mode === state.selection.vbmeta.mode) return state;
      return {
        ...state,
        selection: { ...state.selection, vbmeta: createEmptyVbmetaSelection(action.mode) },
        vbmetaAttested: false,
      };
    case "set_vbmeta": {
      if (state.selection.vbmeta.mode !== "custom") return state;
      return {
        ...state,
        selection: { ...state.selection, vbmeta: { ...action.vbmeta, mode: "custom" } },
        vbmetaAttested: false,
      };
    }
    case "set_vbmeta_consent": {
      const cur = state.selection.vbmeta;
      if (cur.mode !== "custom" || cur.file !== action.file || !cur.bytes || !cur.inspection) return state;
      return {
        ...state,
        selection: { ...state.selection, vbmeta: { ...cur, consented: action.consented } },
        vbmetaAttested: false,
      };
    }
    case "set_shared_userdata_acked":
      return { ...state, sharedUserdataAcked: action.acked };
    case "set_experimental_device_acked":
      return { ...state, experimentalDeviceAcked: action.acked };
    case "set_vbmeta_attested":
      if (action.attested && state.selection.vbmeta.mode !== "skip") return state;
      return { ...state, vbmetaAttested: action.attested };
    case "reset_acks":
      return { ...state, sharedUserdataAcked: false, experimentalDeviceAcked: false, vbmetaAttested: false };
    case "select_device":
      return {
        selection: {
          ...state.selection,
          selectedReleaseTag: action.releaseTag,
          selectedDistro: action.distro ?? DEFAULT_DISTRO,
          local: createEmptyLocalSelection(),
          vbmeta: createEmptyVbmetaSelection(state.selection.vbmeta.mode),
        },
        sharedUserdataAcked: false,
        experimentalDeviceAcked: false,
        vbmetaAttested: false,
      };
    case "reset_all":
      return {
        selection: { ...createInitialImageSelection(), selectedReleaseTag: action.releaseTag },
        sharedUserdataAcked: false,
        experimentalDeviceAcked: false,
        vbmetaAttested: false,
      };
  }
}

export function detectLocalUserdataFormat(file: File): "simg.zst" | "simg" | "ext4" | null {
  const lower = file.name.toLowerCase();
  if (lower.endsWith(".simg.zst")) return "simg.zst";
  if (lower.endsWith(".simg")) return "simg";
  if (lower.endsWith(".ext4") || lower.endsWith(".img")) return "ext4";
  return null;
}

export function releasesForDevice(releases: ReleaseSummary[], device: DeviceProfile): ReleaseSummary[] {
  return releases.filter((r) => Boolean(r.devices[device.codename]?.bootBundle));
}

export function findSelectedRelease(
  releases: ReleaseSummary[],
  device: DeviceProfile,
  tag: string
): ReleaseSummary | null {
  const list = releasesForDevice(releases, device);
  return list.find((r) => r.tag === tag) ?? list[0] ?? null;
}

/** Why the current image selection cannot be flashed yet, or null when it is complete. */
export function imageSelectionProblem(
  selection: ImageSelectionState,
  device: DeviceProfile,
  releases: ReleaseSummary[],
  releasesLoading: boolean
): string | null {
  if (!device.supportedDistros.includes(selection.selectedDistro)) {
    return `${DISTRO_LABELS[selection.selectedDistro]} is unavailable for ${device.codename}.`;
  }
  if (selection.vbmeta.mode === "custom") {
    if (!selection.vbmeta.file) return "Select a stock vbmeta.img in Image options, or switch Verified Boot to Automatic.";
    if (selection.vbmeta.error) return "The selected vbmeta.img is not valid.";
    if (!selection.vbmeta.inspection) return "Reading vbmeta.img…";
    if (!selection.vbmeta.consented) return "Confirm the vbmeta.img consent in Image options.";
  }

  if (selection.mode === "release") {
    const release = findSelectedRelease(releases, device, selection.selectedReleaseTag);
    const bundle = release?.devices[device.codename] ?? null;
    if (!release || !bundle?.bootBundle) {
      return releasesLoading ? "Loading releases…" : `No published release for ${device.codename}. Use local image files.`;
    }
    if (!selection.bootOnly && !rootfsForDistro(bundle, selection.selectedDistro)) {
      return `Release ${release.tag} has no rootfs for ${device.codename} (${DISTRO_LABELS[selection.selectedDistro]}). Choose boot images only or local files.`;
    }
    return null;
  }

  const local = selection.local;
  const hasBoot =
    Boolean(local.bootBundleFile) ||
    (Boolean(local.bootImgFile) &&
      (!device.hasInitBoot || Boolean(local.initBootImgFile)) &&
      (!device.hasVendorBoot || Boolean(local.vendorBootImgFile)) &&
      (!device.hasVendorKernelBoot || Boolean(local.vendorKernelBootImgFile)) &&
      (!device.hasDtbo || Boolean(local.dtboImgFile)));
  if (!hasBoot) return "Select a boot bundle or the complete set of boot images.";
  if (!selection.bootOnly) {
    if (!local.userdataFile) return "Select a rootfs image, or choose boot images only.";
    if (!detectLocalUserdataFormat(local.userdataFile)) return "Rootfs image must be .simg.zst, .simg or .ext4.";
  }
  return null;
}
