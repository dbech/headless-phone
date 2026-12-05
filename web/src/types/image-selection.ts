import type { ReleaseSummary } from "../api/releases";
import type { VbmetaInspection } from "../fastboot/vbmeta";
import type { DeviceProfile } from "./devices";

export type ImageSourceMode = "release" | "local";

export interface LocalImageSelection {
  bootBundleFile: File | null;
  bootImgFile: File | null;
  vendorBootImgFile: File | null;
  dtboImgFile: File | null;
  initBootImgFile: File | null;
  userdataFile: File | null;
}

export interface VbmetaSelection {
  file: File | null;
  bytes: Uint8Array | null;
  inspection: VbmetaInspection | null;
  error: string | null;
  consented: boolean;
}

export interface ImageSelectionState {
  mode: ImageSourceMode;
  selectedReleaseTag: string;
  bootOnly: boolean;
  local: LocalImageSelection;
  vbmeta: VbmetaSelection;
}

export function createEmptyVbmetaSelection(): VbmetaSelection {
  return { file: null, bytes: null, inspection: null, error: null, consented: false };
}

export function createInitialImageSelection(): ImageSelectionState {
  return {
    mode: "release",
    selectedReleaseTag: "",
    bootOnly: false,
    local: {
      bootBundleFile: null,
      bootImgFile: null,
      vendorBootImgFile: null,
      dtboImgFile: null,
      initBootImgFile: null,
      userdataFile: null,
    },
    vbmeta: createEmptyVbmetaSelection(),
  };
}

export interface ImageFlowState {
  selection: ImageSelectionState;
  sharedUserdataAcked: boolean;
  vbmetaAttested: boolean;
}

export type ImageFlowAction =
  | { type: "set_mode"; mode: ImageSourceMode }
  | { type: "set_release_tag"; tag: string; onlyIfEmpty?: boolean }
  | { type: "set_boot_only"; bootOnly: boolean }
  | { type: "set_local_file"; field: keyof LocalImageSelection; file: File | null }
  | { type: "set_vbmeta"; vbmeta: VbmetaSelection }
  | { type: "set_vbmeta_consent"; file: File; consented: boolean }
  | { type: "set_shared_userdata_acked"; acked: boolean }
  | { type: "set_vbmeta_attested"; attested: boolean }
  | { type: "reset_acks" }
  | { type: "select_device"; releaseTag: string }
  | { type: "reset_all"; releaseTag: string };

export function createInitialImageFlowState(): ImageFlowState {
  return {
    selection: createInitialImageSelection(),
    sharedUserdataAcked: false,
    vbmetaAttested: false,
  };
}

function hasConsentedVbmeta(vb: VbmetaSelection): boolean {
  return Boolean(vb.bytes && vb.consented);
}

export function imageFlowReducer(state: ImageFlowState, action: ImageFlowAction): ImageFlowState {
  switch (action.type) {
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
      };
    case "set_local_file":
      return {
        ...state,
        selection: {
          ...state.selection,
          local: { ...state.selection.local, [action.field]: action.file },
        },
      };
    case "set_vbmeta": {
      const hadConsented = hasConsentedVbmeta(state.selection.vbmeta);
      const nowConsented = hasConsentedVbmeta(action.vbmeta);
      return {
        ...state,
        selection: { ...state.selection, vbmeta: action.vbmeta },
        vbmetaAttested: hadConsented && !nowConsented ? false : state.vbmetaAttested,
      };
    }
    case "set_vbmeta_consent": {
      const cur = state.selection.vbmeta;
      if (cur.file !== action.file || !cur.bytes || !cur.inspection) return state;
      const nextVb = { ...cur, consented: action.consented };
      return {
        ...state,
        selection: { ...state.selection, vbmeta: nextVb },
        vbmetaAttested: hasConsentedVbmeta(cur) && !hasConsentedVbmeta(nextVb) ? false : state.vbmetaAttested,
      };
    }
    case "set_shared_userdata_acked":
      return { ...state, sharedUserdataAcked: action.acked };
    case "set_vbmeta_attested":
      return { ...state, vbmetaAttested: action.attested };
    case "reset_acks":
      return { ...state, sharedUserdataAcked: false, vbmetaAttested: false };
    case "select_device":
      return {
        selection: {
          ...state.selection,
          selectedReleaseTag: action.releaseTag,
          vbmeta: createEmptyVbmetaSelection(),
        },
        sharedUserdataAcked: false,
        vbmetaAttested: false,
      };
    case "reset_all":
      return {
        selection: { ...createInitialImageSelection(), selectedReleaseTag: action.releaseTag },
        sharedUserdataAcked: false,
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
  if (selection.vbmeta.file) {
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
    if (!selection.bootOnly && !bundle.rootfs) {
      return `Release ${release.tag} has no rootfs for ${device.codename}. Choose boot images only or local files.`;
    }
    return null;
  }

  const local = selection.local;
  const hasBoot =
    Boolean(local.bootBundleFile) ||
    (Boolean(local.bootImgFile) &&
      Boolean(local.vendorBootImgFile) &&
      Boolean(local.dtboImgFile) &&
      (!device.hasInitBoot || Boolean(local.initBootImgFile)));
  if (!hasBoot) return "Select a boot bundle or the complete set of boot images.";
  if (!selection.bootOnly) {
    if (!local.userdataFile) return "Select a rootfs image, or choose boot images only.";
    if (!detectLocalUserdataFormat(local.userdataFile)) return "Rootfs image must be .simg.zst, .simg or .ext4.";
  }
  return null;
}
