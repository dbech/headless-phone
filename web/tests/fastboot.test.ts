import { execFileSync } from "node:child_process";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { describe, expect, it } from "vitest";
import { sha256Hex, StreamingSha256 } from "../src/crypto/sha256";
import { FastbootProtocolError, WebUsbFastbootClient } from "../src/fastboot/client";
import {
  assertAllowedFlashPartition,
  assertBootBundleDeviceMatch,
  assertSafeFastbootCommand,
  assertValidBootImage,
  assertValidBootImageSet,
  FastbootGuardrailError,
  normalizeFastbootProducts,
  verifyAvbHashFooter,
} from "../src/fastboot/guardrails";
import {
  buildValidatedSlotBoundFlashPlan,
  evaluatePreflight,
  getPreflightBlockingErrorsForSlot,
  predictFallbackHostname,
  runFastbootPreflight,
  validateImageSizesAgainstPartitions,
} from "../src/fastboot/preflight";
import {
  AVB_EMPTY_RELEASE_STRING,
  AVB_EMPTY_VBMETA_SIZE,
  AVB_FLAGS_DISABLE_BOTH,
  AVB_VBMETA_FLAGS_OFFSET,
  createEmptyDisabledVbmeta,
  inspectVbmetaImage,
  patchVbmetaDisableVerityAndVerification,
} from "../src/fastboot/vbmeta";
import {
  DEVICE_CATALOG,
  findDeviceByFastbootProduct,
  getAcceptedFastbootProducts,
  getDeviceProfile,
  KNOWN_DISTROS,
  matchesDeviceProduct,
  type DeviceProfile,
} from "../src/types/devices";
import { parseEnvFile, parseFastbootProducts } from "../scripts/sync-devices.mjs";
import { supportsAutoBootctrlForSelection } from "../src/config/schema";
import { createInitialImageFlowState, imageFlowReducer, imageSelectionProblem } from "../src/types/image-selection";

function roundUp(value: number, align: number): number {
  const rem = value % align;
  return rem === 0 ? value : value + (align - rem);
}

function makeSyntheticBootImg(opts?: {
  headerVersion?: number;
  kernelSize?: number;
  ramdiskSize?: number;
  dtbBytes?: Uint8Array;
}): Uint8Array {
  const headerVersion = opts?.headerVersion ?? 4;
  const kernelSize = opts?.kernelSize ?? 1024;
  const ramdiskSize = opts?.ramdiskSize ?? 512;
  const dtbBytes = headerVersion === 2 ? opts?.dtbBytes : undefined;
  const dtbSize = dtbBytes?.byteLength ?? 0;
  const pageSize = 4096;
  const kPages = kernelSize > 0 ? Math.ceil(kernelSize / pageSize) : 0;
  const rPages = ramdiskSize > 0 ? Math.ceil(ramdiskSize / pageSize) : 0;
  const dPages = dtbSize > 0 ? Math.ceil(dtbSize / pageSize) : 0;
  const total = pageSize * (1 + kPages + rPages + dPages);
  const buf = new Uint8Array(total);
  buf.set(new TextEncoder().encode("ANDROID!"), 0);
  const view = new DataView(buf.buffer);
  if (headerVersion >= 3) {
    view.setUint32(8, kernelSize, true);
    view.setUint32(12, ramdiskSize, true);
    view.setUint32(20, headerVersion === 3 ? 1580 : 1584, true);
    view.setUint32(40, headerVersion, true);
  } else {
    view.setUint32(8, kernelSize, true);
    view.setUint32(16, ramdiskSize, true);
    view.setUint32(36, pageSize, true);
    view.setUint32(40, headerVersion, true);
    if (headerVersion >= 1) {
      view.setUint32(1644, headerVersion === 1 ? 1648 : 1660, true);
    }
    if (headerVersion === 2 && dtbSize > 0) {
      view.setUint32(1648, dtbSize, true);
      view.setBigUint64(1652, 0x01f00000n, true);
    }
  }
  // Fill deterministic non-zero kernel & ramdisk bytes
  buf.fill(0x5a, pageSize, pageSize + kernelSize);
  if (ramdiskSize > 0) {
    buf.fill(0xa5, pageSize * (1 + kPages), pageSize * (1 + kPages) + ramdiskSize);
  }
  if (dtbBytes && dtbSize > 0) {
    buf.set(dtbBytes, pageSize * (1 + kPages + rPages));
  }
  return buf;
}

// Real 72-byte FDT compiled by `dtc -I dts -O dtb` from `/dts-v1/; / {};`
const DTC_MINIMAL_FDT = new Uint8Array([
  0xd0, 0x0d, 0xfe, 0xed, 0x00, 0x00, 0x00, 0x48, 0x00, 0x00, 0x00, 0x38, 0x00, 0x00, 0x00, 0x48,
  0x00, 0x00, 0x00, 0x28, 0x00, 0x00, 0x00, 0x11, 0x00, 0x00, 0x00, 0x10, 0x00, 0x00, 0x00, 0x00,
  0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
  0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00,
  0x00, 0x00, 0x00, 0x02, 0x00, 0x00, 0x00, 0x09,
]);

function hexToBytes(hex: string): Uint8Array {
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i += 1) {
    out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

// Real 376-byte pdx223 base FDT compiled by `dtc -@` with /__symbols__/{firmware,arch_timer,tlmm}.
const DTC_PDX223_BASE_FDT = hexToBytes(
  "d00dfeed00000178000000380000014c00000028000000110000001000000000" +
    "0000002c00000114000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "34353000000000016669726d776172650000000000000003000000040000000b" +
    "00000001000000020000000174696d657200000000000003000000040000000b" +
    "000000020000000200000001736f6340300000000000000170696e6374726c40" +
    "663130303030300000000003000000040000000b000000030000000200000002" +
    "000000015f5f73796d626f6c735f5f00000000030000000a000000132f666972" +
    "6d7761726500000000000003000000070000001c2f74696d6572000000000003" +
    "00000017000000272f736f6340302f70696e6374726c40663130303030300000" +
    "000000020000000200000009636f6d70617469626c65007068616e646c650066" +
    "69726d7761726500617263685f74696d657200746c6d6d00"
);

// Real 279-byte pdx223 overlay FDT compiled by `dtc -@` targeting &tlmm via /__fixups__.
const DTC_PDX223_OVERLAY_FDT = hexToBytes(
  "d00dfeed0000011700000038000000ec00000028000000110000001000000000" +
    "0000002b000000b4000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "3435300000000001667261676d656e744030000000000003000000040000000b" +
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000300000012" +
    "6f6b00000000000200000002000000015f5f6669787570735f5f000000000003" +
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000" +
    "000000020000000200000009636f6d70617469626c6500746172676574006865" +
    "61646c6573732d70686f6e652d6474626f00746c6d6d00"
);

// Real 327-byte pdx223 base FDT with /__symbols__/firmware removed (ABL-unbootable).
const DTC_PDX223_NO_FIRMWARE_FDT = hexToBytes(
  "d00dfeed00000147000000380000012400000028000000110000001000000000" +
    "00000023000000ec000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "34353000000000016669726d7761726500000000000000020000000174696d65" +
    "7200000000000003000000040000000b000000010000000200000001736f6340" +
    "300000000000000170696e6374726c4066313030303030000000000300000004" +
    "0000000b000000020000000200000002000000015f5f73796d626f6c735f5f00" +
    "0000000300000007000000132f74696d6572000000000003000000170000001e" +
    "2f736f6340302f70696e6374726c406631303030303000000000000200000002" +
    "00000009636f6d70617469626c65007068616e646c6500617263685f74696d65" +
    "7200746c6d6d00"
);

// Real 287-byte overlay FDT referencing nonexistent symbol &missing_node.
const DTC_PDX223_BAD_OVERLAY_FDT = hexToBytes(
  "d00dfeed0000011f00000038000000ec00000028000000110000001000000000" +
    "00000033000000b4000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "3435300000000001667261676d656e744030000000000003000000040000000b" +
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000400000012" +
    "626164000000000200000002000000015f5f6669787570735f5f000000000003" +
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000" +
    "000000020000000200000009636f6d70617469626c6500746172676574006865" +
    "61646c6573732d70686f6e652d6474626f006d697373696e675f6e6f646500"
);

// Real 360-byte pdx223 base FDT with phandle deleted from /soc@0/pinctrl@f100000 (fdtoverlay FDT_ERR_NOTFOUND).
const DTC_PDX223_TLMM_NO_PHANDLE_FDT = hexToBytes(
  "d00dfeed00000168000000380000013c00000028000000110000001000000000" +
    "0000002c00000104000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "34353000000000016669726d776172650000000000000003000000040000000b" +
    "00000001000000020000000174696d657200000000000003000000040000000b" +
    "000000020000000200000001736f6340300000000000000170696e6374726c40" +
    "66313030303030000000000200000002000000015f5f73796d626f6c735f5f00" +
    "000000030000000a000000132f6669726d776172650000000000000300000007" +
    "0000001c2f74696d657200000000000300000017000000272f736f6340302f70" +
    "696e6374726c40663130303030300000000000020000000200000009636f6d70" +
    "617469626c65007068616e646c65006669726d7761726500617263685f74696d" +
    "657200746c6d6d00"
);

// Real 356-byte overlay FDT with /__symbols__/dangling = "/fragment@999/__overlay__/absent" (fdtoverlay FDT_ERR_BADOVERLAY).
const DTC_PDX223_BAD_OVL_SYM_FDT = hexToBytes(
  "d00dfeed00000164000000380000013000000028000000110000001000000000" +
    "00000034000000f8000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "3435300000000001667261676d656e744030000000000003000000040000000b" +
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000300000012" +
    "6f6b00000000000200000002000000015f5f6669787570735f5f000000000003" +
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000" +
    "00000002000000015f5f73796d626f6c735f5f0000000003000000210000002b" +
    "2f667261676d656e74403939392f5f5f6f7665726c61795f5f2f616273656e74" +
    "00000000000000020000000200000009636f6d70617469626c65007461726765" +
    "7400686561646c6573732d70686f6e652d6474626f00746c6d6d0064616e676c" +
    "696e6700"
);

// Real 406-byte base FDT where tlmm has phandle=<0> + linux,phandle=<5> (fdt_get_phandle returns 0 -> FDT_ERR_NOTFOUND).
const DTC_PDX223_TLMM_PHANDLE_ZERO_FDT = hexToBytes(
  "d00dfeed00000196000000380000015c00000028000000110000001000000000" +
    "0000003a00000124000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "34353000000000016669726d776172650000000000000003000000040000000b" +
    "00000001000000020000000174696d657200000000000003000000040000000b" +
    "000000020000000200000001736f6340300000000000000170696e6374726c40" +
    "663130303030300000000003000000040000000b000000000000000300000004" +
    "00000013000000050000000200000002000000015f5f73796d626f6c735f5f00" +
    "000000030000000a000000212f6669726d776172650000000000000300000007" +
    "0000002a2f74696d657200000000000300000017000000352f736f6340302f70" +
    "696e6374726c40663130303030300000000000020000000200000009636f6d70" +
    "617469626c65007068616e646c65006c696e75782c7068616e646c6500666972" +
    "6d7761726500617263685f74696d657200746c6d6d00"
);

// Real 349-byte overlay FDT overwriting tlmm's phandle during merge while exporting /__symbols__/s (FDT_ERR_NOTFOUND).
const DTC_PDX223_OVL_OVERWRITE_PHANDLE_SYM_FDT = hexToBytes(
  "d00dfeed0000015d000000380000013c00000028000000110000001000000000" +
    "0000002100000104000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "3435300000000001667261676d656e744030000000000003000000040000000b" +
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000400000012" +
    "00000002000000016368696c6400000000000002000000020000000200000001" +
    "5f5f6669787570735f5f000000000003000000150000001a2f667261676d656e" +
    "7440303a7461726765743a300000000000000002000000015f5f73796d626f6c" +
    "735f5f00000000030000001e0000001f2f667261676d656e7440302f5f5f6f76" +
    "65726c61795f5f2f6368696c64000000000000020000000200000009636f6d70" +
    "617469626c6500746172676574007068616e646c6500746c6d6d007300"
);

// Real 331-byte overlay FDT with /__symbols__/phandle string property (fdtoverlay FDT_ERR_BADPHANDLE).
const DTC_PDX223_OVL_SYM_NAMED_PHANDLE_FDT = hexToBytes(
  "d00dfeed0000014b000000380000012c00000028000000110000001000000000" +
    "0000001f000000f4000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "3435300000000001667261676d656e744030000000000003000000040000000b" +
    "ffffffff000000015f5f6f7665726c61795f5f00000000016368696c64000000" +
    "000000020000000200000002000000015f5f6669787570735f5f000000000003" +
    "00000015000000122f667261676d656e7440303a7461726765743a3000000000" +
    "00000002000000015f5f73796d626f6c735f5f00000000030000001e00000017" +
    "2f667261676d656e7440302f5f5f6f7665726c61795f5f2f6368696c64000000" +
    "000000020000000200000009636f6d70617469626c650074617267657400746c" +
    "6d6d007068616e646c6500"
);

// Real 330-byte overlay FDT whose /__fixups__ mutates /__symbols__/s into invalid non-path bytes (fdtoverlay FDT_ERR_BADVALUE).
const DTC_PDX223_OVL_FIXUP_CORRUPTS_SYM_FDT = hexToBytes(
  "d00dfeed0000014a000000380000012c00000028000000110000001000000000" +
    "0000001e000000f4000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "3435300000000001667261676d656e744030000000000003000000070000000b" +
    "2f736f6340300000000000015f5f6f7665726c61795f5f00000000016368696c" +
    "64000000000000020000000200000002000000015f5f6669787570735f5f0000" +
    "0000000300000011000000172f5f5f73796d626f6c735f5f3a733a3000000000" +
    "00000002000000015f5f73796d626f6c735f5f00000000030000001e0000001c" +
    "2f667261676d656e7440302f5f5f6f7665726c61795f5f2f6368696c64000000" +
    "000000020000000200000009636f6d70617469626c65007461726765742d7061" +
    "746800746c6d6d007300"
);

// Real 416-byte pdx223 base FDT with /device@0/oldchild for libfdt prepend-order verification.
const DTC_PDX223_PREPEND_BASE_FDT = hexToBytes(
  "d00dfeed000001a0000000380000017400000028000000110000001000000000" +
    "0000002c0000013c000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "34353000000000016669726d776172650000000000000003000000040000000b" +
    "00000001000000020000000174696d657200000000000003000000040000000b" +
    "000000020000000200000001736f6340300000000000000170696e6374726c40" +
    "663130303030300000000003000000040000000b000000030000000200000002" +
    "00000001646576696365403000000000000000016f6c646368696c6400000000" +
    "0000000200000002000000015f5f73796d626f6c735f5f00000000030000000a" +
    "000000132f6669726d7761726500000000000003000000070000001c2f74696d" +
    "657200000000000300000017000000272f736f6340302f70696e6374726c4066" +
    "3130303030300000000000020000000200000009636f6d70617469626c650070" +
    "68616e646c65006669726d7761726500617263685f74696d657200746c6d6d00"
);

// Real 318-byte overlay FDT: frag0 inserts device@1 { extra {}; }, frag1 targets /device/extra (fdtoverlay OK).
const DTC_PDX223_PREPEND_OK_OVL_FDT = hexToBytes(
  "d00dfeed0000013e000000380000012000000028000000110000001000000000" +
    "0000001e000000e8000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "3435300000000001667261676d656e744030000000000003000000020000000b" +
    "2f000000000000015f5f6f7665726c61795f5f00000000016465766963654031" +
    "0000000000000001657874726100000000000002000000020000000200000002" +
    "00000001667261676d656e7440310000000000030000000e0000000b2f646576" +
    "6963652f6578747261000000000000015f5f6f7665726c61795f5f0000000003" +
    "00000005000000176f6b61790000000000000002000000020000000200000009" +
    "636f6d70617469626c65007461726765742d706174680073746174757300"
);

// Real 306-byte overlay FDT: frag0 inserts device@1 {}, shadowing device@0/oldchild; frag1 targets /device/oldchild (FDT_ERR_NOTFOUND).
const DTC_PDX223_PREPEND_SHADOW_OVL_FDT = hexToBytes(
  "d00dfeed00000132000000380000011400000028000000110000001000000000" +
    "0000001e000000dc000000000000000000000000000000000000000100000000" +
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38" +
    "3435300000000001667261676d656e744030000000000003000000020000000b" +
    "2f000000000000015f5f6f7665726c61795f5f00000000016465766963654031" +
    "0000000000000002000000020000000200000001667261676d656e7440310000" +
    "00000003000000110000000b2f6465766963652f6f6c646368696c6400000000" +
    "000000015f5f6f7665726c61795f5f000000000300000005000000176f6b6179" +
    "0000000000000002000000020000000200000009636f6d70617469626c650074" +
    "61726765742d706174680073746174757300"
);

// Malformed FDT with valid magic but overlapping mem_rsvmap/struct and no root node (libfdt FDT_ERR_BADSTRUCTURE)
const MALFORMED_OVERLAPPING_FDT = (() => {
  const b = new Uint8Array(64);
  const v = new DataView(b.buffer);
  v.setUint32(0, 0xd00dfeed, false);
  v.setUint32(4, 64, false);
  v.setUint32(8, 40, false);
  v.setUint32(12, 56, false);
  v.setUint32(16, 40, false);
  v.setUint32(20, 17, false);
  v.setUint32(24, 16, false);
  v.setUint32(36, 16, false);
  return b;
})();

function makeSyntheticVendorBootImg(opts?: {
  headerVersion?: number;
  pageSize?: number;
  dtbSize?: number;
  dtbBytes?: Uint8Array;
  corruptDtb?: boolean;
  malformedDtb?: boolean;
  ramdiskTableEntry?: { size: number; offset: number };
}): Uint8Array {
  const headerVersion = opts?.headerVersion ?? 4;
  const pageSize = opts?.pageSize ?? 4096;
  const headerSize = headerVersion === 3 ? 2112 : 2128;
  const hdrPages = Math.ceil(headerSize / pageSize);
  const rdSize = 128;
  const dtbBytes = opts?.dtbBytes ?? (opts?.malformedDtb ? MALFORMED_OVERLAPPING_FDT : DTC_MINIMAL_FDT);
  const dtbSize = opts?.dtbSize ?? dtbBytes.byteLength;
  const rdPages = Math.ceil(rdSize / pageSize);
  const dtbPages = dtbSize > 0 ? Math.ceil(dtbSize / pageSize) : 0;
  const hasTable = headerVersion >= 4 && opts?.ramdiskTableEntry !== undefined;
  const entrySize = 108;
  const tableSize = hasTable ? entrySize : 0;
  const tablePages = hasTable ? Math.ceil(tableSize / pageSize) : 0;
  const total = pageSize * (hdrPages + rdPages + dtbPages + tablePages);
  const buf = new Uint8Array(total);
  buf.set(new TextEncoder().encode("VNDRBOOT"), 0);
  const view = new DataView(buf.buffer);
  view.setUint32(8, headerVersion, true);
  view.setUint32(12, pageSize, true);
  view.setUint32(24, rdSize, true);
  view.setUint32(2096, headerSize, true);
  view.setUint32(2100, dtbSize, true);
  if (hasTable) {
    view.setUint32(2112, tableSize, true);
    view.setUint32(2116, 1, true);
    view.setUint32(2120, entrySize, true);
    const tableOff = pageSize * (hdrPages + rdPages + dtbPages);
    view.setUint32(tableOff, opts!.ramdiskTableEntry!.size, true);
    view.setUint32(tableOff + 4, opts!.ramdiskTableEntry!.offset, true);
    view.setUint32(tableOff + 8, 1, true);
  }
  buf.fill(0x33, pageSize * hdrPages, pageSize * hdrPages + rdSize);
  if (dtbSize > 0) {
    const dtbOff = pageSize * (hdrPages + rdPages);
    if (opts?.corruptDtb) {
      buf.fill(0x44, dtbOff, dtbOff + dtbSize);
    } else {
      buf.set(dtbBytes.subarray(0, Math.min(dtbSize, dtbBytes.byteLength)), dtbOff);
    }
  }
  return buf;
}

function makeSyntheticDtboImg(opts?: {
  entryCount?: number;
  fdtBytes?: Uint8Array;
  corruptFdt?: boolean;
  malformedFdt?: boolean;
}): Uint8Array {
  const headerSize = 32;
  const entrySize = 32;
  const entryCount = opts?.entryCount ?? 1;
  const entriesOffset = 32;
  const payloadOffset = entriesOffset + entryCount * entrySize;
  const fdtBytes = opts?.fdtBytes ?? (opts?.malformedFdt ? MALFORMED_OVERLAPPING_FDT : DTC_MINIMAL_FDT);
  const payloadSize = fdtBytes.byteLength;
  const dtboTotal = payloadOffset + entryCount * payloadSize;
  const buf = new Uint8Array(Math.max(4096, dtboTotal));
  const view = new DataView(buf.buffer);
  view.setUint32(0, 0xd7b7ab1e, false);
  view.setUint32(4, dtboTotal, false);
  view.setUint32(8, headerSize, false);
  view.setUint32(12, entrySize, false);
  view.setUint32(16, entryCount, false);
  view.setUint32(20, entriesOffset, false);
  view.setUint32(24, 4096, false);
  view.setUint32(28, 0, false);
  for (let i = 0; i < entryCount; i += 1) {
    const eOff = entriesOffset + i * entrySize;
    const pOff = payloadOffset + i * payloadSize;
    view.setUint32(eOff, payloadSize, false);
    view.setUint32(eOff + 4, pOff, false);
    if (opts?.corruptFdt) {
      buf.fill(0x77, pOff, pOff + payloadSize);
    } else {
      buf.set(fdtBytes, pOff);
    }
  }
  return buf;
}

function appendAvbHashFooter(
  rawImg: Uint8Array,
  partitionName: string,
  partitionSize: number,
  opts?: { corruptDigest?: boolean; overridePartitionName?: string; saltByte?: number }
): Uint8Array {
  const salt = new Uint8Array(32).fill(opts?.saltByte ?? 0x19);
  const hasher = new StreamingSha256();
  hasher.update(salt);
  hasher.update(rawImg);
  const digestHex = hasher.digestHex();
  const digest = new Uint8Array(32);
  for (let i = 0; i < 32; i += 1) {
    digest[i] = Number.parseInt(digestHex.slice(i * 2, i * 2 + 2), 16);
  }
  if (opts?.corruptDigest) {
    digest[0] = (digest[0]! ^ 0xff) & 0xff;
  }

  const partBytes = new TextEncoder().encode(opts?.overridePartitionName ?? partitionName);
  const algBytes = new TextEncoder().encode("sha256");
  const unpaddedBodyLen = 116 + partBytes.byteLength + salt.byteLength + digest.byteLength;
  const paddedBodyLen = roundUp(unpaddedBodyLen, 8);
  const desc = new Uint8Array(16 + paddedBodyLen);
  const descView = new DataView(desc.buffer);
  descView.setBigUint64(0, 2n, false); // AVB_DESC_TAG_HASH
  descView.setBigUint64(8, BigInt(paddedBodyLen), false);
  descView.setBigUint64(16, BigInt(rawImg.byteLength), false);
  desc.set(algBytes, 24);
  descView.setUint32(56, partBytes.byteLength, false);
  descView.setUint32(60, salt.byteLength, false);
  descView.setUint32(64, digest.byteLength, false);
  descView.setUint32(68, 0, false);
  let off = 16 + 116;
  desc.set(partBytes, off);
  off += partBytes.byteLength;
  desc.set(salt, off);
  off += salt.byteLength;
  desc.set(digest, off);

  const auxSize = roundUp(desc.byteLength, 64);
  const vbmeta = new Uint8Array(256 + auxSize);
  vbmeta.set(new TextEncoder().encode("AVB0"), 0);
  const vbView = new DataView(vbmeta.buffer);
  vbView.setUint32(4, 1, false);
  vbView.setUint32(8, 0, false);
  vbView.setBigUint64(12, 0n, false);
  vbView.setBigUint64(20, BigInt(auxSize), false);
  vbView.setUint32(28, 0, false);
  vbView.setBigUint64(64, BigInt(desc.byteLength), false);
  vbView.setBigUint64(80, BigInt(desc.byteLength), false);
  vbView.setBigUint64(96, 0n, false);
  vbView.setBigUint64(104, BigInt(desc.byteLength), false);
  vbmeta.set(new TextEncoder().encode(AVB_EMPTY_RELEASE_STRING), 128);
  vbmeta.set(desc, 256);

  const vbOffset = roundUp(rawImg.byteLength, 4096);
  const out = new Uint8Array(partitionSize);
  out.set(rawImg, 0);
  out.set(vbmeta, vbOffset);

  const footerOff = partitionSize - 64;
  out.set(new TextEncoder().encode("AVBf"), footerOff);
  const outView = new DataView(out.buffer);
  outView.setUint32(footerOff + 4, 1, false);
  outView.setUint32(footerOff + 8, 0, false);
  outView.setBigUint64(footerOff + 12, BigInt(rawImg.byteLength), false);
  outView.setBigUint64(footerOff + 20, BigInt(vbOffset), false);
  outView.setBigUint64(footerOff + 28, BigInt(vbmeta.byteLength), false);
  return out;
}

function makeFakeVbmeta(size = 4096, flags = 0): Uint8Array {
  const buf = new Uint8Array(size);
  buf.set(new TextEncoder().encode("AVB0"), 0);
  const view = new DataView(buf.buffer);
  view.setUint32(4, 1, false); // avb major 1
  view.setUint32(8, 2, false); // avb minor 2
  view.setBigUint64(12, 512n, false); // auth block size (64-byte aligned)
  view.setBigUint64(20, 1024n, false); // aux block size (64-byte aligned)
  view.setUint32(AVB_VBMETA_FLAGS_OFFSET, flags, false);
  buf.set(new TextEncoder().encode("avbtool 1.2.0"), 128);
  return buf;
}

describe("Fastboot safety guardrails", () => {
  it("allows expected slotted boot + userdata commands", () => {
    for (const cmd of [
      "getvar:product",
      "getvar:slot-successful:b",
      "getvar:partition-size:boot_a",
      "download:00010000",
      "flash:vbmeta_a",
      "flash:vbmeta_b",
      "flash:boot_a",
      "flash:boot_b",
      "flash:init_boot_a",
      "flash:init_boot_b",
      "flash:vendor_boot_a",
      "flash:vendor_boot_b",
      "flash:vendor_kernel_boot_a",
      "flash:vendor_kernel_boot_b",
      "flash:dtbo_a",
      "flash:dtbo_b",
      "flash:userdata",
      "set_active:b",
      "reboot",
      "reboot-bootloader",
    ]) {
      expect(() => assertSafeFastbootCommand(cmd)).not.toThrow();
    }
    expect(() => assertAllowedFlashPartition("vendor_kernel_boot_a")).not.toThrow();
    expect(() => assertAllowedFlashPartition("vendor_kernel_boot_b")).not.toThrow();
  });

  it("hard-blocks dangerous operations, non-slotted partitions, and firmware partitions", () => {
    for (const cmd of [
      "erase:userdata",
      "format:userdata",
      "oem uart enable",
      "flashing unlock",
      "flash:super",
      "flash:metadata",
      "flash:misc",
      "flash:devinfo",
      "flash:bootloader",
      "flash:bootloader_a",
      "flash:radio",
      "flash:persist",
      "flash:efs",
      "flash:vbmeta",
      "flash:vendor_kernel_boot",
      "flash:vendor_kernel_boot_c",
      "set_active:c",
      "download:00000000",
    ]) {
      expect(() => assertSafeFastbootCommand(cmd)).toThrow(FastbootGuardrailError);
    }
    expect(() => assertAllowedFlashPartition("super")).toThrow(FastbootGuardrailError);
    expect(() => assertAllowedFlashPartition("vendor_kernel_boot")).toThrow(FastbootGuardrailError);
  });

  it("validates boot bundle device metadata from boot-manifest.json and build-info.txt", () => {
    expect(() =>
      assertBootBundleDeviceMatch("raven", '{"device":"raven"}', "DEVICE=raven\nKERNEL_BACKEND=grapheneos-6.1\n")
    ).not.toThrow();
    expect(() =>
      assertBootBundleDeviceMatch(
        "pdx223",
        '{"device":"pdx223","fastboot_products":["pdx223","XQ-CT72","XQ-CT54","XQ-CT62"]}',
        "DEVICE=pdx223\nKERNEL_BACKEND=mainline\n",
        "XQ-CT72"
      )
    ).not.toThrow();
    expect(() =>
      assertBootBundleDeviceMatch("pdx223", '{"device":"pdx223","fastboot_products":[]}', undefined)
    ).toThrow(/invalid fastboot_products/);
    expect(() =>
      assertBootBundleDeviceMatch("pdx223", '{"device":"pdx223","fastboot_products":["pdx223","pdx223"]}', undefined)
    ).toThrow(/duplicate fastboot_products/);
    expect(() =>
      assertBootBundleDeviceMatch("pdx223", '{"device":"pdx223","fastboot_products":["pdx223","XQ CT72"]}', undefined)
    ).toThrow(/invalid fastboot_products/);
    expect(() =>
      assertBootBundleDeviceMatch("pdx223", '{"device":"pdx223","fastboot_products":["pdx223",null]}', undefined)
    ).toThrow(/invalid fastboot_products/);
    expect(() =>
      assertBootBundleDeviceMatch(
        "pdx223",
        '{"device":"pdx223","fastboot_products":["pdx223","XQ-CT54"]}',
        undefined,
        "XQ-CT72"
      )
    ).toThrow(/do not match connected device product/);
    expect(() => assertBootBundleDeviceMatch("raven", '{"device":"RAVEN"}', undefined)).toThrow(
      /boot-manifest\.json targets 'RAVEN'/
    );
    expect(() => assertBootBundleDeviceMatch("raven", undefined, undefined)).not.toThrow();
    expect(() => assertBootBundleDeviceMatch("raven", '{"device":"oriole"}', undefined)).toThrow(
      /boot-manifest\.json targets 'oriole'/
    );
    expect(() => assertBootBundleDeviceMatch("raven", undefined, "DEVICE=oriole\n")).toThrow(
      /build-info\.txt targets 'oriole'/
    );
    expect(() => assertBootBundleDeviceMatch("raven", "{not-json", undefined)).toThrow(
      /invalid boot-manifest\.json/
    );
  });
});

describe("AVB0 vbmeta header validation & flag patching", () => {
  it("validates AVB0 bounds and patches offset 120 flags |= 0x03", () => {
    const raw = makeFakeVbmeta(4096, 0);
    const { patched, inspection } = patchVbmetaDisableVerityAndVerification(raw, 65536);
    expect(inspection.valid).toBe(true);
    expect(inspection.originalFlags).toBe(0);
    expect(inspection.patchedFlags).toBe(3);
    expect(inspection.releaseString).toBe("avbtool 1.2.0");
    // Original buffer untouched; patched has 0x03 at big-endian uint32 offset 120 (byte 123)
    expect(raw[123]).toBe(0);
    expect(patched[123]).toBe(3);
    expect(new DataView(patched.buffer).getUint32(AVB_VBMETA_FLAGS_OFFSET, false)).toBe(3);
  });

  it("generates a 4 KiB empty AVB0 vbmeta with flags=0x03 and zero proprietary bytes", () => {
    const bytes = createEmptyDisabledVbmeta();
    const inspection = inspectVbmetaImage(bytes, 65536);
    expect(bytes.byteLength).toBe(AVB_EMPTY_VBMETA_SIZE);
    expect(new TextDecoder("ascii").decode(bytes.subarray(0, 4))).toBe("AVB0");
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    expect(view.getUint32(4, false)).toBe(1);
    expect(view.getUint32(8, false)).toBe(0);
    expect(view.getBigUint64(12, false)).toBe(0n);
    expect(view.getBigUint64(20, false)).toBe(0n);
    expect(view.getUint32(28, false)).toBe(0);
    expect(view.getBigUint64(112, false)).toBe(0n);
    expect(view.getUint32(AVB_VBMETA_FLAGS_OFFSET, false)).toBe(AVB_FLAGS_DISABLE_BOTH);
    expect(view.getUint32(124, false)).toBe(0);
    expect(inspection.valid).toBe(true);
    expect(inspection.avbVersionMajor).toBe(1);
    expect(inspection.avbVersionMinor).toBe(0);
    expect(inspection.algorithmType).toBe(0);
    expect(inspection.originalFlags).toBe(3);
    expect(inspection.patchedFlags).toBe(3);
    expect(AVB_EMPTY_RELEASE_STRING).toBe("headless-phone avb 1.0");
    expect(inspection.releaseString).toBe("headless-phone avb 1.0");
    // Exact release_string bytes at offset 128..150 and byte-for-byte SHA-256 parity with
    // `python3 tools/avb_footer.py make-vbmeta-disabled --output vbmeta.img` (flags=3, 4096 B).
    const relExpected = new TextEncoder().encode("headless-phone avb 1.0");
    expect(Array.from(bytes.subarray(128, 128 + relExpected.byteLength))).toEqual(Array.from(relExpected));
    expect(bytes.subarray(128 + relExpected.byteLength, 176).every((b) => b === 0)).toBe(true);
    expect(sha256Hex(bytes)).toBe("d8b5bf5885106f34223ef4f6977fda7b6c37ce08ca9a152b00771d48821f878d");
    for (let off = 32; off < 120; off += 1) {
      expect(bytes[off]).toBe(0);
    }
    for (let off = 176; off < 256; off += 1) {
      expect(bytes[off]).toBe(0);
    }
    // All padding bytes after the 256-byte header must be zero.
    expect(bytes.subarray(256).every((b) => b === 0)).toBe(true);
    expect(() => inspectVbmetaImage(bytes, 2048)).toThrow(/exceeds/);
  });

  it("rejects non-AVB0, truncated, and oversized vbmeta images", () => {
    expect(() => inspectVbmetaImage(new Uint8Array(4096))).toThrow(/AVB0/);
    const truncated = makeFakeVbmeta(4096);
    // Declare aux block larger than file
    new DataView(truncated.buffer).setBigUint64(20, 8192n, false);
    expect(() => inspectVbmetaImage(truncated)).toThrow(/Truncated/);
    expect(() => inspectVbmetaImage(makeFakeVbmeta(4096), 2048)).toThrow(/exceeds/);
  });
});

interface MockUsbConfig {
  responses: string[];
  shortWriteOnTransfer?: number;
  stallOnIn?: number;
}

function createMockUsbDevice(cfg: MockUsbConfig): { device: USBDevice; sentCommands: string[] } {
  const sentCommands: string[] = [];
  let outCalls = 0;
  let inCalls = 0;
  let respIdx = 0;
  let opened = false;

  const mock = {
    get opened() {
      return opened;
    },
    manufacturerName: "Google",
    productName: "Android Bootloader",
    configuration: { configurationValue: 1 },
    configurations: [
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
    ],
    open: async () => {
      opened = true;
    },
    close: async () => {
      opened = false;
    },
    selectConfiguration: async () => undefined,
    claimInterface: async () => undefined,
    releaseInterface: async () => undefined,
    selectAlternateInterface: async () => undefined,
    transferOut: async (_ep: number, data: BufferSource) => {
      outCalls += 1;
      const bytes =
        data instanceof ArrayBuffer
          ? new Uint8Array(data)
          : new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
      if (bytes.byteLength <= 64) {
        sentCommands.push(new TextDecoder().decode(bytes));
      }
      if (cfg.shortWriteOnTransfer === outCalls) {
        return { status: "ok", bytesWritten: Math.max(0, bytes.byteLength - 1) } as USBOutTransferResult;
      }
      return { status: "ok", bytesWritten: bytes.byteLength } as USBOutTransferResult;
    },
    transferIn: async () => {
      inCalls += 1;
      if (cfg.stallOnIn === inCalls) {
        return { status: "stall", data: new DataView(new ArrayBuffer(0)) } as USBInTransferResult;
      }
      const next = cfg.responses[respIdx++] ?? "OKAY";
      const encoded = new TextEncoder().encode(next);
      return {
        status: "ok",
        data: new DataView(encoded.buffer, encoded.byteOffset, encoded.byteLength),
      } as USBInTransferResult;
    },
  };

  return { device: mock as unknown as USBDevice, sentCommands };
}

describe("WebUSB fastboot protocol client & uncertain-state handling", () => {
  it("executes slot-bound flash plan, verifies current-slot read-back, then reboots", async () => {
    const { device, sentCommands } = createMockUsbDevice({
      responses: [
        "DATA00000008",
        "OKAY",
        "INFOflashing boot_b",
        "OKAY",
        "OKAY", // set_active:b
        "OKAYb", // getvar:current-slot verification
        "OKAY", // reboot
      ],
    });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    await client.executeSlotBoundFlashPlan({
      slot: "b",
      rebootAfter: true,
      steps: [
        {
          partition: "boot_b",
          label: "boot_b",
          totalBytes: 8,
          rawBytes: new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8]),
        },
      ],
    });

    expect(sentCommands).toContain("download:00000008");
    expect(sentCommands).toContain("flash:boot_b");
    expect(sentCommands).toContain("set_active:b");
    expect(sentCommands).toContain("getvar:current-slot");
    expect(sentCommands).toContain("reboot");
    expect(client.sessionState).toBe("disconnected");
  });

  it("transitions to terminal uncertain state on DATA length mismatch or short USB OUT transfer", async () => {
    const { device } = createMockUsbDevice({
      responses: ["DATA00000010"], // wrong length (16 instead of 8)
    });
    const client = new WebUsbFastbootClient();
    expect(client.sessionId).toBe(0);
    await client.connectDevice(device);
    const firstSession = client.sessionId;
    expect(firstSession).toBeGreaterThan(0);

    await expect(client.downloadBuffer(new Uint8Array(8))).rejects.toMatchObject({
      name: "FastbootProtocolError",
      code: "UNCERTAIN",
    } satisfies Partial<FastbootProtocolError>);
    expect(client.sessionState).toBe("uncertain");
    expect(client.sessionId).toBe(0);
    expect(device.opened).toBe(false);

    // Subsequent commands refused while uncertain
    await expect(client.getVar("product")).rejects.toMatchObject({ code: "UNCERTAIN" });

    // Reconnecting allocates a strictly newer session ID
    const { device: device2 } = createMockUsbDevice({ responses: [] });
    await client.connectDevice(device2);
    expect(client.sessionId).toBeGreaterThan(firstSession);
    await client.disconnect();
    expect(client.sessionId).toBe(0);
  });

  it("transitions to uncertain state on short USB transferOut", async () => {
    const { device } = createMockUsbDevice({
      responses: ["OKAYraven"],
      shortWriteOnTransfer: 1,
    });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    await expect(client.getVar("product")).rejects.toMatchObject({ code: "UNCERTAIN" });
    expect(client.sessionState).toBe("uncertain");
  });

  it("transitions to uncertain state if payload iterator throws mid-download", async () => {
    const { device } = createMockUsbDevice({
      responses: ["DATA00000008"],
    });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    async function* failingSlices() {
      yield new Uint8Array([1, 2, 3, 4]);
      throw new Error("worker stream closed");
    }

    await expect(client.downloadStream(8, failingSlices())).rejects.toMatchObject({ code: "UNCERTAIN" });
    expect(client.sessionState).toBe("uncertain");
    expect(device.opened).toBe(false);
  });

  it("rejects empty or max-download-size overflowing payloads before touching USB", async () => {
    const { device, sentCommands } = createMockUsbDevice({ responses: [] });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    await expect(
      client.executeSlotBoundFlashPlan({
        slot: "b",
        rebootAfter: false,
        maxDownloadSize: 16,
        steps: [
          { partition: "boot_b", label: "boot_b", totalBytes: 8, rawBytes: new Uint8Array(8) },
          { partition: "vendor_boot_b", label: "vendor_boot_b", totalBytes: 0, rawBytes: new Uint8Array(0) },
        ],
      })
    ).rejects.toThrow(/empty \(0-byte\)/);
    expect(sentCommands).toEqual([]);

    await expect(
      client.executeSlotBoundFlashPlan({
        slot: "b",
        rebootAfter: false,
        maxDownloadSize: 16,
        steps: [
          { partition: "boot_b", label: "boot_b", totalBytes: 32, rawBytes: new Uint8Array(32) },
        ],
      })
    ).rejects.toThrow(/exceeds max-download-size/);
    expect(sentCommands).toEqual([]);
  });
});

describe("Device catalog sync & multi-product matching (pdx223 / XQ-CT72)", () => {
  it("syncs pdx223 device.env fields and partition limits accurately", () => {
    const pdx223 = getDeviceProfile("pdx223");
    expect(pdx223).toBeDefined();
    expect(pdx223!.name).toBe("Sony Xperia 1 IV");
    expect(pdx223!.soc).toBe("sm8450");
    expect(pdx223!.kernelBackend).toBe("mainline");
    expect(pdx223!.bootHeaderVersion).toBe(4);
    expect(pdx223!.hasInitBoot).toBe(false);
    expect(pdx223!.hasVendorBoot).toBe(true);
    expect(pdx223!.hasDtbo).toBe(true);
    expect(pdx223!.avbHashFooter).toBe(true);
    expect(pdx223!.partitionLimits.boot).toBe(100663296);
    expect(pdx223!.partitionLimits.vendor_boot).toBe(100663296);
    expect(pdx223!.partitionLimits.dtbo).toBe(25165824);
    expect(pdx223!.bootctrlBackend).toBe("gpt-ab");
    expect(pdx223!.allowedBootloaders).toEqual(["8450-0001_X_Boot_SM8450_LA2.0_U_205"]);
    expect(pdx223!.fastbootProducts).toEqual(["pdx223", "XQ-CT72", "XQ-CT54", "XQ-CT62"]);
    expect(pdx223!.supportsFrigate).toBe(false);
    expect(pdx223!.usbVendorId).toBe("0fce");
    expect(pdx223!.verificationStatus).toBe("verified");

    // Default FASTBOOT_PRODUCTS for devices that omit it in device.env
    const raven = getDeviceProfile("raven")!;
    expect(raven.fastbootProducts).toEqual(["raven"]);
    expect(raven.hasVendorBoot).toBe(true);
    expect(raven.hasDtbo).toBe(true);
    expect(raven.avbHashFooter).toBe(false);
    expect(raven.supportsFrigate).toBe(true);

    // Ordering keeps raven first, then verified devices (flame, oriole, pdx223, rango), then experimental (xun)
    expect(DEVICE_CATALOG.devices.map((d) => d.codename)).toEqual(["raven", "flame", "oriole", "pdx223", "rango", "xun"]);
    const flame = getDeviceProfile("flame");
    expect(flame).toBeDefined();
    expect(flame!.bootHeaderVersion).toBe(2);
    expect(flame!.hasVendorBoot).toBe(false);
    expect(flame!.hasDtbo).toBe(true);
    expect(flame!.avbHashFooter).toBe(true);
    expect(flame!.requiredDtbSymbols).toEqual(["tlmm"]);
    expect(flame!.supportsKismet).toBe(true);
    expect(flame!.supportsFrigate).toBe(true);
    expect(flame!.cameras).toEqual([]);

    const xun = getDeviceProfile("xun");
    expect(xun).toBeDefined();
    expect(xun!.name).toBe("Xiaomi Redmi Pad SE");
    expect(xun!.soc).toBe("sm6225");
    expect(xun!.kernelBackend).toBe("mainline");
    expect(xun!.bootHeaderVersion).toBe(4);
    expect(xun!.hasInitBoot).toBe(true);
    // The Xiaomi ABL only boots with the stock vendor_boot and dtbo, so the installer leaves them alone.
    expect(xun!.hasVendorBoot).toBe(false);
    expect(xun!.hasDtbo).toBe(false);
    expect(xun!.avbHashFooter).toBe(false);
    expect(xun!.partitionLimits.boot).toBe(134217728);
    expect(xun!.partitionLimits.init_boot).toBe(8388608);
    expect(xun!.partitionLimits.vendor_boot).toBe(100663296);
    expect(xun!.partitionLimits.dtbo).toBe(25165824);
    expect(xun!.bootctrlBackend).toBe("none");
    expect(xun!.allowedBootloaders).toEqual([]);
    expect(xun!.fastbootProducts).toEqual(["xun"]);
    expect(xun!.supportsFrigate).toBe(false);
    expect(xun!.usbVendorId).toBe("18d1");
    expect(xun!.verificationStatus).toBe("experimental");
    expect(xun!.defaultSlot).toBe("b");
    expect(xun!.preferInactiveSlot).toBe(true);
  });

  it("parses FASTBOOT_PRODUCTS with codename fallback, exact-case dedup, and strict token validation", () => {
    expect(parseFastbootProducts(undefined, "raven")).toEqual(["raven"]);
    expect(parseFastbootProducts("", "oriole")).toEqual(["oriole"]);
    expect(parseFastbootProducts("pdx223 XQ-CT72 XQ-CT54 XQ-CT62", "pdx223")).toEqual([
      "pdx223",
      "XQ-CT72",
      "XQ-CT54",
      "XQ-CT62",
    ]);
    expect(parseFastbootProducts("XQ-CT72, XQ-CT72  pdx223  XQ-CT54", "pdx223")).toEqual([
      "pdx223",
      "XQ-CT72",
      "XQ-CT54",
    ]);
    // Exact case is preserved (matching tools/flash.py)
    expect(parseFastbootProducts("XQ-CT72 xq-ct72", "pdx223")).toEqual(["pdx223", "XQ-CT72", "xq-ct72"]);

    // Rejects null, non-string, empty array items, and malformed tokens
    expect(() => parseFastbootProducts(null, "pdx223")).toThrow();
    expect(() => parseFastbootProducts(42, "pdx223")).toThrow();
    expect(() => parseFastbootProducts([], "pdx223")).toThrow();
    expect(() => parseFastbootProducts(["XQ-CT72", ""], "pdx223")).toThrow();
    expect(() => parseFastbootProducts(["XQ-CT72", null], "pdx223")).toThrow();
    expect(() => parseFastbootProducts("XQ-CT72 bad/token", "pdx223")).toThrow();
    expect(() => parseFastbootProducts(",,,", "pdx223")).toThrow();
    expect(() => parseFastbootProducts("XQ-CT72", "")).toThrow();
    expect(() => normalizeFastbootProducts(["XQ-CT72", "XQ-CT72"], "pdx223", { rejectDuplicates: true })).toThrow(
      FastbootGuardrailError
    );

    const parsed = parseEnvFile(
      'DEVICE_CODENAME="pdx223"\nFASTBOOT_PRODUCTS="pdx223 XQ-CT72"\nBOOT_PARTITION_SIZE="100663296" # 96 MiB\nAVB_HASH_FOOTER="1"\n'
    );
    expect(parsed.FASTBOOT_PRODUCTS).toBe("pdx223 XQ-CT72");
    expect(parsed.BOOT_PARTITION_SIZE).toBe("100663296");
    expect(parsed.AVB_HASH_FOOTER).toBe("1");
  });

  it("matches device fastboot products with exact-case parity to tools/flash.py and rejects wrong-case or unrelated products", () => {
    const pdx223 = getDeviceProfile("pdx223")!;
    const raven = getDeviceProfile("raven")!;

    for (const alias of ["pdx223", "XQ-CT72", "XQ-CT54", "XQ-CT62", "  XQ-CT62 "]) {
      expect(matchesDeviceProduct(alias, pdx223)).toBe(true);
      expect(matchesDeviceProduct(alias, raven)).toBe(false);
    }
    // Wrong-case tokens do NOT match (exact-case allowlist parity with tools/flash.py)
    for (const wrongCase of ["PDX223", "xq-ct72", "xq-ct54", "RAVEN"]) {
      expect(matchesDeviceProduct(wrongCase, pdx223)).toBe(false);
      expect(matchesDeviceProduct(wrongCase, raven)).toBe(false);
    }
    expect(matchesDeviceProduct("raven", pdx223)).toBe(false);
    expect(matchesDeviceProduct("XQ-CT99", pdx223)).toBe(false);
    expect(matchesDeviceProduct("", pdx223)).toBe(false);
    expect(matchesDeviceProduct(null, pdx223)).toBe(false);

    expect(getAcceptedFastbootProducts({ codename: "custom" })).toEqual(["custom"]);
    expect(findDeviceByFastbootProduct("XQ-CT72")?.codename).toBe("pdx223");
    expect(findDeviceByFastbootProduct("XQ-CT54")?.codename).toBe("pdx223");
    expect(findDeviceByFastbootProduct("xq-ct54")).toBeUndefined();
    expect(findDeviceByFastbootProduct("raven")?.codename).toBe("raven");
    expect(findDeviceByFastbootProduct("xun")?.codename).toBe("xun");
    expect(findDeviceByFastbootProduct("unknown-phone")).toBeUndefined();
  });
});

describe("Preflight & anti-rollback evaluation", () => {
  const raven = getDeviceProfile("raven")!;
  const oriole = getDeviceProfile("oriole")!;
  const pdx223 = getDeviceProfile("pdx223")!;
  const xun = getDeviceProfile("xun")!;

  const baseInput = {
    device: raven,
    product: "raven",
    isUserspace: false,
    unlocked: true,
    slotCount: 2,
    currentSlot: "a" as const,
    slots: {
      a: { slot: "a" as const, successful: "yes", unbootable: "no", retryCount: "7" },
      b: { slot: "b" as const, successful: "yes", unbootable: "no", retryCount: "7" },
    },
    versionBootloader: "slider-17.0-15681480",
    versionBaseband: "g5123b",
    usbSessionId: 42,
    maxDownloadSize: 256 * 1024 * 1024,
    partitionSizes: {
      boot_a: 67108864,
      boot_b: 67108864,
      vendor_boot_a: 67108864,
      vendor_boot_b: 67108864,
      dtbo_a: 16777216,
      dtbo_b: 16777216,
      vbmeta_a: 65536,
      vbmeta_b: 65536,
      userdata: 100 * 1024 * 1024 * 1024,
    },
    serialno: "1A2B3C99F0E1",
  };

  it("recommends the verified active slot with no warnings when bootloader matches", () => {
    const matched = evaluatePreflight(baseInput);
    expect(matched.blockingErrors).toEqual([]);
    expect(matched.warnings).toEqual([]);
    expect(matched.deviceCodename).toBe("raven");
    expect(matched.usbSessionId).toBe(42);
    expect(matched.bootloaderAllowlistStatus).toBe("matched");
    expect(matched.recommendedSlot).toBe("a");
    expect(matched.predictedFallbackHostname).toBe("raven-99f0e1");
  });

  it("warns in plain language when active bootloader does not match tested versions", () => {
    const mismatched = evaluatePreflight({
      ...baseInput,
      versionBootloader: "slider-16.0-11111111",
    });
    expect(mismatched.blockingErrors).toEqual([]);
    expect(mismatched.bootloaderAllowlistStatus).toBe("mismatched");
    expect(mismatched.warnings.length).toBe(1);
    expect(mismatched.warnings[0]).toMatch(/slider-16\.0-11111111/);
    expect(mismatched.warnings[0]).not.toMatch(/BOOTCTRL_ALLOW_BOOTLOADERS|update-firmware\.py/);
  });

  it("blocks product mismatch, locked bootloader, and userspace fastbootd", () => {
    const bad = evaluatePreflight({
      ...baseInput,
      product: "oriole",
      unlocked: false,
      isUserspace: true,
    });
    expect(bad.blockingErrors.length).toBe(3);
  });

  it("passes preflight cleanly on verified oriole with allowlisted slider-17.0-15681480 bootloader", () => {
    const report = evaluatePreflight({
      ...baseInput,
      device: oriole,
      product: "oriole",
    });
    expect(report.blockingErrors).toEqual([]);
    expect(report.bootloaderAllowlistStatus).toBe("matched");
    expect(report.warnings).toEqual([]);
    expect(predictFallbackHostname("oriole", "AB-123456")).toBe("oriole-123456");

    const mismatched = evaluatePreflight({
      ...baseInput,
      device: oriole,
      product: "oriole",
      versionBootloader: "slider-17.0-15199431",
    });
    expect(mismatched.blockingErrors).toEqual([]);
    expect(mismatched.bootloaderAllowlistStatus).toBe("mismatched");
    expect(mismatched.warnings.length).toBe(1);
  });

  it("evaluates Xiaomi Redmi Pad SE (xun) as experimental, recommends inactive slot regardless of stock slot, and shows Mi Unlock hint when locked", () => {
    const xunPartitionSizes = {
      ...Object.fromEntries(
        (["a", "b"] as const).flatMap((s) => [
          [`boot_${s}`, xun.partitionLimits.boot],
          [`init_boot_${s}`, xun.partitionLimits.init_boot],
          [`vendor_boot_${s}`, xun.partitionLimits.vendor_boot],
          [`dtbo_${s}`, xun.partitionLimits.dtbo],
          [`vbmeta_${s}`, 65536],
        ])
      ),
      userdata: 110 * 1024 * 1024 * 1024,
    };
    const unlockedSlotAActive = evaluatePreflight({
      ...baseInput,
      device: xun,
      product: "xun",
      currentSlot: "a",
      versionBootloader: "",
      serialno: "XUN00112233",
      partitionSizes: xunPartitionSizes,
    });
    expect(unlockedSlotAActive.blockingErrors).toEqual([]);
    expect(unlockedSlotAActive.recommendedSlot).toBe("b");
    expect(unlockedSlotAActive.bootloaderAllowlistStatus).toBe("unverified_device");
    expect(unlockedSlotAActive.warnings.some((w) => w.includes("experimental profile"))).toBe(true);
    expect(unlockedSlotAActive.predictedFallbackHostname).toBe("xun-112233");

    // When stock Android starts on slot b, xun MUST recommend inactive slot a!
    const unlockedSlotBActive = evaluatePreflight({
      ...baseInput,
      device: xun,
      product: "xun",
      currentSlot: "b",
      versionBootloader: "",
      serialno: "XUN00112233",
      partitionSizes: xunPartitionSizes,
    });
    expect(unlockedSlotBActive.blockingErrors).toEqual([]);
    expect(unlockedSlotBActive.recommendedSlot).toBe("a");

    // After Stage 1 activates test slot b (BOOTCTRL_BACKEND=none -> slot-successful:b=no, stock slot a=yes),
    // reconnecting MUST keep recommending test slot b and MUST NOT flip onto stock slot a!
    const afterStage1OnSlotB = evaluatePreflight({
      ...baseInput,
      device: xun,
      product: "xun",
      currentSlot: "b",
      slots: {
        a: { slot: "a", successful: "yes", unbootable: "no", retryCount: "7" },
        b: { slot: "b", successful: "no", unbootable: "no", retryCount: "6" },
      },
      versionBootloader: "",
      serialno: "XUN00112233",
      partitionSizes: xunPartitionSizes,
    });
    expect(afterStage1OnSlotB.blockingErrors).toEqual([]);
    expect(afterStage1OnSlotB.recommendedSlot).toBe("b");

    // Mirror case: after Stage 1 activates test slot a (stock slot b=yes, test slot a=no), keep slot a!
    const afterStage1OnSlotA = evaluatePreflight({
      ...baseInput,
      device: xun,
      product: "xun",
      currentSlot: "a",
      slots: {
        a: { slot: "a", successful: "no", unbootable: "no", retryCount: "6" },
        b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "7" },
      },
      versionBootloader: "",
      serialno: "XUN00112233",
      partitionSizes: xunPartitionSizes,
    });
    expect(afterStage1OnSlotA.blockingErrors).toEqual([]);
    expect(afterStage1OnSlotA.recommendedSlot).toBe("a");

    for (const currentSlot of ["a", "b"] as const) {
      for (const unknown of ["a", "b"] as const) {
        const report = evaluatePreflight({
          ...baseInput, device: xun, product: "xun", currentSlot, partitionSizes: xunPartitionSizes,
          slots: {
            a: { ...baseInput.slots.a, successful: unknown === "a" ? "unknown" : "no" },
            b: { ...baseInput.slots.b, successful: unknown === "b" ? "unknown" : "no" },
          },
        });
        expect(report.recommendedSlot).toBe(currentSlot === "a" ? "b" : "a");
        expect(report.warnings.join(" ")).toMatch(/slot-successful.*unavailable.*verify.*stock Android/i);
      }
    }

    const lockedReport = evaluatePreflight({
      ...baseInput,
      device: xun,
      product: "xun",
      unlocked: false,
    });
    expect(lockedReport.blockingErrors.some((e) => e.includes("Xiaomi Mi Unlock"))).toBe(true);
  });

  it("accepts Sony Xperia 1 IV product aliases (XQ-CT72 / xq-ct54) and Sony bootloader strings", () => {
    const report = evaluatePreflight({
      ...baseInput,
      device: pdx223,
      product: "XQ-CT72",
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_205",
      serialno: "PDX223TEST01",
      partitionSizes: {
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        vbmeta_a: 65536,
        userdata: 200 * 1024 * 1024 * 1024,
      },
    });
    expect(report.blockingErrors).toEqual([]);
    expect(report.recommendedSlot).toBe("a");

    // Even when stock Android slot b (observed U_206) is active, pdx223 MUST still recommend slot a
    // AND flag active slot b's U_206 bootloader as mismatched (never matching Linux-only XBL IDs).
    const reportSlotBStockU206 = evaluatePreflight({
      ...baseInput,
      device: pdx223,
      product: "XQ-CT72",
      currentSlot: "b",
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_206",
      serialno: "PDX223TEST01",
      partitionSizes: {
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        vbmeta_a: 65536,
        userdata: 200 * 1024 * 1024 * 1024,
      },
    });
    expect(reportSlotBStockU206.blockingErrors).toEqual([]);
    expect(reportSlotBStockU206.recommendedSlot).toBe("a");
    expect(reportSlotBStockU206.bootloaderAllowlistStatus).toBe("mismatched");
    expect(reportSlotBStockU206.warnings).toHaveLength(1);
    expect(reportSlotBStockU206.warnings[0]).toMatch(/Active slot b's bootloader \(8450-0001_X_Boot_SM8450_LA2\.0_U_206\)/);

    // Exact-case bootloader allowlist match: wrong case fails closed to mismatched (parity with Linux headless_bootctrl.py).
    const wrongCaseSonyBl = evaluatePreflight({
      ...baseInput,
      device: pdx223,
      product: "XQ-CT72",
      currentSlot: "a",
      versionBootloader: "8450-0001_x_boot_sm8450_la2.0_u_205",
      serialno: "PDX223TEST01",
      partitionSizes: {
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        vbmeta_a: 65536,
        userdata: 200 * 1024 * 1024 * 1024,
      },
    });
    expect(wrongCaseSonyBl.bootloaderAllowlistStatus).toBe("mismatched");

    // Release-aware automatic bootctrl floor: pdx223 <= v0.6.0 shipped BOOTCTRL_BACKEND="none",
    // boot-only, local, and qualification-release prerelease builds are unverified (null),
    // and v0.7.0+ / v0.8.0+ full releases return true.
    expect(supportsAutoBootctrlForSelection(pdx223, "release", "v0.6.0", false)).toBe(false);
    expect(supportsAutoBootctrlForSelection(pdx223, "release", "v0.7.0-rc.1", false)).toBeNull();
    expect(supportsAutoBootctrlForSelection(pdx223, "release", "v0.7.0", false)).toBe(true);
    expect(supportsAutoBootctrlForSelection(pdx223, "release", "v1.0.0", false)).toBe(true);
    expect(supportsAutoBootctrlForSelection(pdx223, "release", "v0.7.0", true)).toBeNull();
    expect(supportsAutoBootctrlForSelection(pdx223, "local", null, false)).toBeNull();
    expect(supportsAutoBootctrlForSelection(raven, "release", "v0.6.0", false)).toBe(true);
    expect(supportsAutoBootctrlForSelection(oriole, "release", "v0.7.0", false)).toBe(false);
    expect(supportsAutoBootctrlForSelection(oriole, "release", "v0.8.0-rc.1", false)).toBeNull();
    expect(supportsAutoBootctrlForSelection(oriole, "release", "v0.8.0", false)).toBe(true);
    expect(supportsAutoBootctrlForSelection(oriole, "release", "v1.0.0", false)).toBe(true);
    expect(supportsAutoBootctrlForSelection(oriole, "release", "v0.8.0", true)).toBeNull();
    expect(supportsAutoBootctrlForSelection(oriole, "local", null, false)).toBeNull();
    expect(supportsAutoBootctrlForSelection(xun, "release", "v0.8.0", false)).toBe(false);

    // Pixel (raven) continues to recommend the currently active slot (b when active).
    const ravenSlotB = evaluatePreflight({ ...baseInput, currentSlot: "b" });
    expect(ravenSlotB.recommendedSlot).toBe("b");
    expect(report.deviceCodename).toBe("pdx223");
    expect(report.product).toBe("XQ-CT72");
    expect(report.versionBootloader).toBe("8450-0001_X_Boot_SM8450_LA2.0_U_205");
    expect(report.bootloaderAllowlistStatus).toBe("matched");
    expect(report.warnings).toEqual([]);
    expect(report.predictedFallbackHostname).toBe("pdx223-test01");

    // Untested Sony ABL version warns cleanly as mismatched (not unverified_device)
    const untestedSony = evaluatePreflight({
      ...baseInput,
      device: pdx223,
      product: "XQ-CT72",
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_200",
      serialno: "PDX223TEST01",
      partitionSizes: {
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        vbmeta_a: 65536,
        userdata: 200 * 1024 * 1024 * 1024,
      },
    });
    expect(untestedSony.blockingErrors).toEqual([]);
    expect(untestedSony.bootloaderAllowlistStatus).toBe("mismatched");
    expect(untestedSony.warnings).toHaveLength(1);
    expect(untestedSony.warnings[0]).toMatch(/8450-0001_X_Boot_SM8450_LA2\.0_U_200/);
    expect(untestedSony.warnings[0]).not.toMatch(/experimental profile/i);

    // Exact-case product alias XQ-CT54 passes; wrong-case xq-ct54 is rejected (matching tools/flash.py)
    const exactAlias = evaluatePreflight({
      ...baseInput,
      device: pdx223,
      product: "XQ-CT54",
    });
    expect(exactAlias.blockingErrors).toEqual([]);

    const lowerAlias = evaluatePreflight({
      ...baseInput,
      device: pdx223,
      product: "xq-ct54",
    });
    expect(lowerAlias.blockingErrors.length).toBe(1);
    expect(lowerAlias.blockingErrors[0]).toContain("Product mismatch");

    // Foreign product fails with accepted products list and Sony unlock hint when locked
    const mismatch = evaluatePreflight({
      ...baseInput,
      device: pdx223,
      product: "raven",
      unlocked: false,
    });
    expect(mismatch.blockingErrors).toHaveLength(2);
    expect(mismatch.blockingErrors[0]).toContain("XQ-CT72");
    expect(mismatch.blockingErrors[0]).toContain("XQ-CT54");
    expect(mismatch.blockingErrors[0]).toContain("XQ-CT62");
    expect(mismatch.blockingErrors[1]).toContain("fastboot oem unlock");
  });

  it("defaults vbmeta to auto, guards mode switches, and binds custom vbmeta consent to its file", () => {
    const fileA = new File(["vbmeta-a"], "vbmeta-a.img");
    const fileB = new File(["vbmeta-b"], "vbmeta-b.img");
    const bytesA = makeFakeVbmeta();
    const bytesB = makeFakeVbmeta();
    const inspA = inspectVbmetaImage(bytesA);
    const inspB = inspectVbmetaImage(bytesB);

    let state = createInitialImageFlowState();
    expect(state.selection.vbmeta.mode).toBe("auto");

    // Stale set_vbmeta and set_vbmeta_attested are ignored in auto mode
    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: fileA, bytes: bytesA, inspection: inspA, error: null, consented: false },
    });
    expect(state.selection.vbmeta.file).toBeNull();
    state = imageFlowReducer(state, { type: "set_vbmeta_attested", attested: true });
    expect(state.vbmetaAttested).toBe(false);

    // Switch to custom mode: blocks Configure until a valid stock vbmeta.img is selected and consented
    state = imageFlowReducer(state, { type: "set_release_tag", tag: "v0.1.0", onlyIfEmpty: true });
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "custom" });
    expect(imageSelectionProblem(state.selection, raven, [], false)).toMatch(/stock vbmeta\.img/i);

    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: fileA, bytes: bytesA, inspection: inspA, error: null, consented: false },
    });
    state = imageFlowReducer(state, { type: "set_boot_only", bootOnly: true });
    expect(state.selection.selectedReleaseTag).toBe("v0.1.0");
    expect(state.selection.vbmeta.file).toBe(fileA);
    expect(state.selection.bootOnly).toBe(true);
    expect(imageSelectionProblem(state.selection, raven, [], false)).toMatch(/consent/i);

    // Switching back from boot-only clears BOTH sharedUserdataAcked AND experimentalDeviceAcked
    // so a boot-only experimental acknowledgment can never carry over to a userdata write!
    state = imageFlowReducer(state, { type: "set_shared_userdata_acked", acked: true });
    state = imageFlowReducer(state, { type: "set_experimental_device_acked", acked: true });
    state = imageFlowReducer(state, { type: "set_boot_only", bootOnly: false });
    expect(state.sharedUserdataAcked).toBe(false);
    expect(state.experimentalDeviceAcked).toBe(false);

    // Consent for fileA is ignored if fileB is now active
    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: fileB, bytes: bytesB, inspection: inspB, error: null, consented: false },
    });
    state = imageFlowReducer(state, { type: "set_vbmeta_consent", file: fileA, consented: true });
    expect(state.selection.vbmeta.consented).toBe(false);

    // Consent for active fileB succeeds
    state = imageFlowReducer(state, { type: "set_vbmeta_consent", file: fileB, consented: true });
    expect(state.selection.vbmeta.consented).toBe(true);

    // Switching to skip clears custom vbmeta file/consent and allows vbmetaAttested
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "skip" });
    expect(state.selection.vbmeta.file).toBeNull();
    expect(state.selection.vbmeta.bytes).toBeNull();
    expect(state.selection.vbmeta.consented).toBe(false);
    expect(state.vbmetaAttested).toBe(false);
    state = imageFlowReducer(state, { type: "set_vbmeta_attested", attested: true });
    expect(state.vbmetaAttested).toBe(true);

    // Switching devices preserves skip mode while clearing attestation
    state = imageFlowReducer(state, { type: "select_device", releaseTag: "v0.2.0" });
    expect(state.selection.vbmeta.mode).toBe("skip");
    expect(state.vbmetaAttested).toBe(false);

    // Switching devices in custom mode preserves mode while clearing device-specific file/consent
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "custom" });
    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: fileB, bytes: bytesB, inspection: inspB, error: null, consented: false },
    });
    state = imageFlowReducer(state, { type: "set_vbmeta_consent", file: fileB, consented: true });
    state = imageFlowReducer(state, { type: "select_device", releaseTag: "v0.2.0" });
    expect(state.selection.vbmeta.mode).toBe("custom");
    expect(state.selection.vbmeta.file).toBeNull();
    expect(state.selection.vbmeta.consented).toBe(false);

    // Switching back to auto clears vbmetaAttested
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "auto" });
    expect(state.vbmetaAttested).toBe(false);
  });
});

describe("Pre-flash boot image, AVB v1.0 hash footer, live partition presence, and optional-image guardrails", () => {
  const raven = getDeviceProfile("raven")!;
  const pdx223 = getDeviceProfile("pdx223")!;

  const makeSlots = () => ({
    a: { slot: "a" as const, successful: "yes", unbootable: "no", retryCount: "7" },
    b: { slot: "b" as const, successful: "yes", unbootable: "no", retryCount: "7" },
  });

  async function tryBuildAndFlash(
    client: WebUsbFastbootClient,
    params: Parameters<typeof buildValidatedSlotBoundFlashPlan>[0]
  ): Promise<void> {
    const plan = buildValidatedSlotBoundFlashPlan(params);
    await client.executeSlotBoundFlashPlan(plan);
  }

  it("rejects a Pixel raven boot set (valid headers, no AVB hash footer) on connected pdx223 (XQ-CT72) with zero fastboot writes", async () => {
    const ravenBootSet = {
      bootImg: makeSyntheticBootImg({ headerVersion: 4 }),
      vendorBootImg: makeSyntheticVendorBootImg({ headerVersion: 4, pageSize: 2048 }),
      dtboImg: makeSyntheticDtboImg(),
    };

    // First prove the exact same Pixel boot set IS accepted on raven itself
    const ravenPreflight = evaluatePreflight({
      device: raven,
      usbSessionId: 1,
      product: "raven",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "b",
      slots: makeSlots(),
      versionBootloader: "slider-17.0-15681480",
      versionBaseband: "g5123b",
      maxDownloadSize: 256 * 1024 * 1024,
      partitionSizes: {
        vbmeta_b: 65536,
        boot_b: 67108864,
        vendor_boot_b: 67108864,
        dtbo_b: 16777216,
        userdata: 100 * 1024 * 1024 * 1024,
      },
      serialno: "1A2B3C99F0E1",
    });
    const ravenPlan = buildValidatedSlotBoundFlashPlan({
      device: raven,
      preflight: ravenPreflight,
      slot: "b",
      bootImages: ravenBootSet,
      vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
      rebootAfter: false,
    });
    expect(ravenPlan.steps.map((s) => s.partition)).toEqual(["vbmeta_b", "boot_b", "vendor_boot_b", "dtbo_b"]);

    // Now attempt to flash the same Pixel raven boot set onto connected pdx223 (XQ-CT72)
    const { device: mockUsb, sentCommands } = createMockUsbDevice({ responses: [] });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(mockUsb);

    const pdxPreflight = evaluatePreflight({
      device: pdx223,
      usbSessionId: client.sessionId,
      product: "XQ-CT72",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "a",
      slots: makeSlots(),
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_200",
      versionBaseband: "",
      maxDownloadSize: 512 * 1024 * 1024,
      partitionSizes: {
        vbmeta_a: 65536,
        boot_a: 100663296,
        vendor_boot_a: 100663296,
        dtbo_a: 25165824,
        userdata: 200 * 1024 * 1024 * 1024,
      },
      serialno: "PDX223TEST01",
    });

    await expect(
      tryBuildAndFlash(client, {
        device: pdx223,
        preflight: pdxPreflight,
        slot: "a",
        bootImages: ravenBootSet,
        vbmetaStep: { label: "vbmeta_a (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/missing required AVB v1\.0 hash footer/i);

    // Zero fastboot write calls (`download:` / `flash:` / `set_active:`) were issued
    expect(sentCommands).toEqual([]);
  });

  it("validates split-v4 Xiaomi Redmi Pad SE (xun) flash plans and rejects missing init_boot, wrong product, oversized image, and missing AVB footer before USB writes", async () => {
    const xun = getDeviceProfile("xun")!;
    const validXunSet = {
      bootImg: makeSyntheticBootImg({ headerVersion: 4, kernelSize: 4096, ramdiskSize: 0 }),
      initBootImg: makeSyntheticBootImg({ headerVersion: 4, kernelSize: 0, ramdiskSize: 4096 }),
    };

    const { device: mockUsb, sentCommands } = createMockUsbDevice({ responses: [] });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(mockUsb);

    const xunPreflight = evaluatePreflight({
      device: xun,
      usbSessionId: client.sessionId,
      product: "xun",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "a",
      slots: makeSlots(),
      versionBootloader: "",
      versionBaseband: "",
      maxDownloadSize: 256 * 1024 * 1024,
      partitionSizes: {
        vbmeta_b: 65536,
        boot_b: 100663296,
        init_boot_b: 8388608,
        userdata: 110 * 1024 * 1024 * 1024,
      },
      serialno: "XUN00112233",
    });

    // 1. Complete 2-image split-v4 bundle (keeping stock vendor_boot & dtbo) builds a valid slot-bound plan on inactive slot b
    const okPlan = buildValidatedSlotBoundFlashPlan({
      device: xun,
      preflight: xunPreflight,
      slot: "b",
      bootImages: validXunSet,
      vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
      rebootAfter: false,
    });
    expect(okPlan.steps.map((s) => s.partition)).toEqual([
      "vbmeta_b",
      "boot_b",
      "init_boot_b",
    ]);

    // 1b. Unexpected vendor_boot.img or dtbo.img is rejected before any USB write (ABL requires stock vendor_boot & dtbo)
    await expect(
      tryBuildAndFlash(client, {
        device: xun,
        preflight: xunPreflight,
        slot: "b",
        bootImages: {
          ...validXunSet,
          vendorBootImg: makeSyntheticVendorBootImg({
            headerVersion: 4,
            pageSize: 4096,
            dtbBytes: DTC_PDX223_BASE_FDT,
          }),
        },
        vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/Unexpected vendor_boot\.img/i);

    // 2. Missing init_boot.img is rejected before any USB write
    await expect(
      tryBuildAndFlash(client, {
        device: xun,
        preflight: xunPreflight,
        slot: "b",
        bootImages: {
          bootImg: validXunSet.bootImg,
        },
        vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/init_boot/i);

    // 3. Wrong connected product is rejected before any USB write
    const wrongProductPreflight = evaluatePreflight({
      device: xun,
      usbSessionId: client.sessionId,
      product: "raven",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "a",
      slots: makeSlots(),
      versionBootloader: "",
      versionBaseband: "",
      maxDownloadSize: 256 * 1024 * 1024,
      partitionSizes: xunPreflight.partitionSizes,
      serialno: "XUN00112233",
    });
    await expect(
      tryBuildAndFlash(client, {
        device: xun,
        preflight: wrongProductPreflight,
        slot: "b",
        bootImages: validXunSet,
        vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/product|preflight/i);

    // 4. Oversized init_boot image exceeding live partition size is rejected before any USB write
    const tightPreflight = evaluatePreflight({
      device: xun,
      usbSessionId: client.sessionId,
      product: "xun",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "a",
      slots: makeSlots(),
      versionBootloader: "",
      versionBaseband: "",
      maxDownloadSize: 256 * 1024 * 1024,
      partitionSizes: {
        ...xunPreflight.partitionSizes,
        init_boot_b: 4096, // smaller than 8192-byte synthetic init_boot.img
      },
      serialno: "XUN00112233",
    });
    await expect(
      tryBuildAndFlash(client, {
        device: xun,
        preflight: tightPreflight,
        slot: "b",
        bootImages: validXunSet,
        vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/exceeds|partition/i);

    // 5. Missing required AVB v1.0 hash footer (if AVB_HASH_FOOTER=1 is enabled on xun) is rejected before any USB write
    const avbXun: DeviceProfile = { ...xun, avbHashFooter: true };
    await expect(
      tryBuildAndFlash(client, {
        device: avbXun,
        preflight: xunPreflight,
        slot: "b",
        bootImages: validXunSet,
        vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/missing required AVB v1\.0 hash footer/i);

    expect(sentCommands).toEqual([]);
  });

  it("verifies AVB v1.0 hash footers on pdx223 and rejects corrupted SHA-256 digests or mismatched partition names with zero writes", async () => {
    const bootPartSize = 32768;
    const vendorBootPartSize = 32768;
    const dtboPartSize = 16384;

    const rawBoot = makeSyntheticBootImg({ headerVersion: 4 });
    const rawVendorBoot = makeSyntheticVendorBootImg({
      headerVersion: 4,
      pageSize: 4096,
      dtbBytes: DTC_PDX223_BASE_FDT,
    });
    const rawDtbo = makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_OVERLAY_FDT });

    const validBoot = appendAvbHashFooter(rawBoot, "boot", bootPartSize);
    const validVendorBoot = appendAvbHashFooter(rawVendorBoot, "vendor_boot", vendorBootPartSize);
    const validDtbo = appendAvbHashFooter(rawDtbo, "dtbo", dtboPartSize);

    const footerInfo = verifyAvbHashFooter(validBoot, "boot", bootPartSize);
    expect(footerInfo.partitionName).toBe("boot");
    expect(footerInfo.hashAlgorithm).toBe("sha256");
    expect(footerInfo.originalImageSize).toBe(rawBoot.byteLength);

    const { device: mockUsb, sentCommands } = createMockUsbDevice({ responses: [] });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(mockUsb);

    const pdxPreflight = evaluatePreflight({
      device: pdx223,
      usbSessionId: client.sessionId,
      product: "XQ-CT72",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "a",
      slots: makeSlots(),
      versionBootloader: "8450-0001_X_Boot_SM8450_LA2.0_U_200",
      versionBaseband: "",
      maxDownloadSize: 512 * 1024 * 1024,
      partitionSizes: {
        vbmeta_a: 65536,
        boot_a: bootPartSize,
        vendor_boot_a: vendorBootPartSize,
        dtbo_a: dtboPartSize,
        userdata: 200 * 1024 * 1024 * 1024,
      },
      serialno: "PDX223TEST01",
    });

    // Valid AVB-footered set builds cleanly
    const validPlan = buildValidatedSlotBoundFlashPlan({
      device: pdx223,
      preflight: pdxPreflight,
      slot: "a",
      bootImages: { bootImg: validBoot, vendorBootImg: validVendorBoot, dtboImg: validDtbo },
      vbmetaStep: { label: "vbmeta_a (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
      rebootAfter: false,
    });
    expect(validPlan.steps.map((s) => s.partition)).toEqual(["vbmeta_a", "boot_a", "vendor_boot_a", "dtbo_a"]);

    // Corrupted AVB SHA-256 digest in boot.img -> rejected with zero USB writes
    const badDigestBoot = appendAvbHashFooter(rawBoot, "boot", bootPartSize, { corruptDigest: true });
    await expect(
      tryBuildAndFlash(client, {
        device: pdx223,
        preflight: pdxPreflight,
        slot: "a",
        bootImages: { bootImg: badDigestBoot, vendorBootImg: validVendorBoot, dtboImg: validDtbo },
        vbmetaStep: { label: "vbmeta_a (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/SHA-256 mismatch/i);
    expect(sentCommands).toEqual([]);

    // Tampered payload byte after footer creation -> rejected with zero USB writes
    const tamperedVendorBoot = validVendorBoot.slice();
    tamperedVendorBoot[4096] = (tamperedVendorBoot[4096]! ^ 0x01) & 0xff;
    await expect(
      tryBuildAndFlash(client, {
        device: pdx223,
        preflight: pdxPreflight,
        slot: "a",
        bootImages: { bootImg: validBoot, vendorBootImg: tamperedVendorBoot, dtboImg: validDtbo },
        vbmetaStep: { label: "vbmeta_a (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/SHA-256 mismatch/i);
    expect(sentCommands).toEqual([]);

    // Mismatched AVB partition name (e.g. 'boot' footer attached to dtbo) -> rejected with zero USB writes
    const wrongPartDtbo = appendAvbHashFooter(rawDtbo, "dtbo", dtboPartSize, { overridePartitionName: "boot" });
    await expect(
      tryBuildAndFlash(client, {
        device: pdx223,
        preflight: pdxPreflight,
        slot: "a",
        bootImages: { bootImg: validBoot, vendorBootImg: validVendorBoot, dtboImg: wrongPartDtbo },
        vbmetaStep: { label: "vbmeta_a (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/partition mismatch/i);
    expect(sentCommands).toEqual([]);

    // Mismatched AVB footer partition size (image padded for 16 KiB on 32 KiB live partition) -> rejected with zero writes
    const wrongSizeBoot = appendAvbHashFooter(rawBoot, "boot", 24576);
    await expect(
      tryBuildAndFlash(client, {
        device: pdx223,
        preflight: pdxPreflight,
        slot: "a",
        bootImages: { bootImg: wrongSizeBoot, vendorBootImg: validVendorBoot, dtboImg: validDtbo },
        vbmetaStep: { label: "vbmeta_a (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/does not match live partition size/i);
    expect(sentCommands).toEqual([]);

    // Wrong magic / wrong Android boot header version -> rejected
    expect(() =>
      assertValidBootImage("boot", makeSyntheticVendorBootImg({ headerVersion: 4 }), {
        expectedHeaderVersion: 4,
        requireAvbHashFooter: false,
      })
    ).toThrow(/ANDROID!/);
    expect(() =>
      assertValidBootImage("boot", makeSyntheticBootImg({ headerVersion: 3 }), {
        expectedHeaderVersion: 4,
        requireAvbHashFooter: false,
      })
    ).toThrow(/header version is 3, expected 4/);
    expect(() =>
      assertValidBootImage("vendor_boot", makeSyntheticVendorBootImg({ headerVersion: 3 }), {
        expectedHeaderVersion: 4,
        requireAvbHashFooter: false,
      })
    ).toThrow(/header version is 3, expected 4/);
    expect(() =>
      assertValidBootImage("dtbo", new Uint8Array(64), {
        expectedHeaderVersion: 4,
        requireAvbHashFooter: false,
      })
    ).toThrow(/0xd7b7ab1e/);
  });

  it("fails closed when a live partition-size is missing or zero on the device before vbmeta or any partition is written", async () => {
    const { device: mockUsb, sentCommands } = createMockUsbDevice({ responses: [] });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(mockUsb);

    const ravenBootSet = {
      bootImg: makeSyntheticBootImg({ headerVersion: 4 }),
      vendorBootImg: makeSyntheticVendorBootImg({ headerVersion: 4, pageSize: 2048 }),
      dtboImg: makeSyntheticDtboImg(),
    };

    // Missing dtbo_b live partition size: must fail BEFORE vbmeta_b or boot_b is written
    const missingDtboPreflight = evaluatePreflight({
      device: raven,
      usbSessionId: client.sessionId,
      product: "raven",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "b",
      slots: makeSlots(),
      versionBootloader: "slider-17.0-15681480",
      versionBaseband: "g5123b",
      maxDownloadSize: 256 * 1024 * 1024,
      partitionSizes: {
        vbmeta_b: 65536,
        boot_b: 67108864,
        vendor_boot_b: 67108864,
        // dtbo_b intentionally omitted!
        userdata: 100 * 1024 * 1024 * 1024,
      },
      serialno: "1A2B3C99F0E1",
    });

    await expect(
      tryBuildAndFlash(client, {
        device: raven,
        preflight: missingDtboPreflight,
        slot: "b",
        bootImages: ravenBootSet,
        vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/missing live partition-size:dtbo_b/i);
    expect(sentCommands).toEqual([]);

    // Missing vbmeta_b live partition size also fails closed
    const missingVbmetaPreflight = {
      ...missingDtboPreflight,
      partitionSizes: {
        boot_b: 67108864,
        vendor_boot_b: 67108864,
        dtbo_b: 16777216,
      },
    };
    await expect(
      tryBuildAndFlash(client, {
        device: raven,
        preflight: missingVbmetaPreflight,
        slot: "b",
        bootImages: ravenBootSet,
        vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).rejects.toThrow(/missing live partition-size:vbmeta_b/i);
    expect(sentCommands).toEqual([]);

    // validateImageSizesAgainstPartitions itself fails closed on missing or 0-byte live partition sizes
    const sizeErrors = validateImageSizesAgainstPartitions(missingDtboPreflight, "b", [
      { partition: "vbmeta_b", byteLength: 4096 },
      { partition: "dtbo_b", byteLength: 4096 },
    ]);
    expect(sizeErrors).toHaveLength(1);
    expect(sizeErrors[0]).toMatch(/missing live partition-size:dtbo_b/i);
  });

  it("propagates optional boot partitions (hasVendorBoot=false, hasDtbo=false) through validation and flash plan", () => {
    const bootOnlyProfile: DeviceProfile = {
      ...raven,
      codename: "legacy-v2",
      name: "Legacy Header v2 Device",
      fastbootProducts: ["legacy-v2"],
      bootHeaderVersion: 2,
      hasVendorBoot: false,
      hasDtbo: false,
      hasInitBoot: false,
      avbHashFooter: false,
      bootctrlBackend: "none",
      allowedBootloaders: [],
    };
    const v2Boot = makeSyntheticBootImg({ headerVersion: 2 });
    const pf = evaluatePreflight({
      device: bootOnlyProfile,
      usbSessionId: 7,
      product: "legacy-v2",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "a",
      slots: makeSlots(),
      versionBootloader: "bl-1.0",
      versionBaseband: "",
      maxDownloadSize: 128 * 1024 * 1024,
      partitionSizes: {
        vbmeta_a: 65536,
        boot_a: 67108864,
      },
      serialno: "LEG123456",
    });

    const plan = buildValidatedSlotBoundFlashPlan({
      device: bootOnlyProfile,
      preflight: pf,
      slot: "a",
      bootImages: { bootImg: v2Boot },
      vbmetaStep: { label: "vbmeta_a (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
      rebootAfter: false,
    });
    expect(plan.steps.map((s) => s.partition)).toEqual(["vbmeta_a", "boot_a"]);

    // Passing an unexpected vendor_boot.img for a profile with hasVendorBoot=false fails closed
    expect(() =>
      assertValidBootImageSet(bootOnlyProfile, {
        bootImg: v2Boot,
        vendorBootImg: makeSyntheticVendorBootImg({ headerVersion: 4 }),
      })
    ).toThrow(/Unexpected vendor_boot\.img/);

    // Omitting vendor_boot.img for raven (hasVendorBoot=true) fails closed
    expect(() =>
      assertValidBootImageSet(raven, {
        bootImg: makeSyntheticBootImg({ headerVersion: 4 }),
        dtboImg: makeSyntheticDtboImg(),
      })
    ).toThrow(/Missing required vendor_boot\.img/);

    // Header v4 boot.img with ramdisk_size=0 MUST fail closed on pdx223 (hasInitBoot=false), even with valid AVB footers!
    const partSize = 131072;
    const noRamdiskBoot = appendAvbHashFooter(
      makeSyntheticBootImg({ headerVersion: 4, kernelSize: 1024, ramdiskSize: 0 }),
      "boot",
      partSize
    );
    const pdxVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({ headerVersion: 4, dtbBytes: DTC_PDX223_BASE_FDT }),
      "vendor_boot",
      partSize
    );
    const pdxDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_OVERLAY_FDT }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: noRamdiskBoot, vendorBootImg: pdxVendor, dtboImg: pdxDtbo },
        {
          slot: "a",
          livePartitionSizes: { boot_a: partSize, vendor_boot_a: partSize, dtbo_a: partSize },
        }
      )
    ).toThrow(/ramdisk_size is 0.*no init_boot/i);

    // Conversely, a device with hasInitBoot=true accepts kernel-only boot.img + init_boot.img and rejects double-ramdisk boot.img!
    const initBootProfile: DeviceProfile = {
      ...raven,
      codename: "split-initboot",
      fastbootProducts: ["split-initboot"],
      bootHeaderVersion: 4,
      hasInitBoot: true,
      hasVendorBoot: true,
      hasDtbo: false,
      avbHashFooter: false,
    };
    const kernelOnlyBoot = makeSyntheticBootImg({ headerVersion: 4, kernelSize: 1024, ramdiskSize: 0 });
    const validInitBoot = makeSyntheticBootImg({ headerVersion: 4, kernelSize: 0, ramdiskSize: 512 });
    const validVendorBoot = makeSyntheticVendorBootImg({ headerVersion: 4 });
    expect(() =>
      assertValidBootImageSet(initBootProfile, {
        bootImg: kernelOnlyBoot,
        initBootImg: validInitBoot,
        vendorBootImg: validVendorBoot,
      })
    ).not.toThrow();
    expect(() =>
      assertValidBootImageSet(initBootProfile, {
        bootImg: makeSyntheticBootImg({ headerVersion: 4, kernelSize: 1024, ramdiskSize: 512 }),
        initBootImg: validInitBoot,
        vendorBootImg: validVendorBoot,
      })
    ).toThrow(/supplies the generic ramdisk via init_boot/i);

    // pdx223 with empty base DTB (dtb_size=0), corrupt DTB, 0-entry DTBO, or non-FDT DTBO MUST fail closed even with valid AVB footers!
    const goodPdxBoot = appendAvbHashFooter(
      makeSyntheticBootImg({ headerVersion: 4, kernelSize: 1024, ramdiskSize: 512 }),
      "boot",
      partSize
    );
    const emptyDtbVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({ headerVersion: 4, dtbSize: 0 }),
      "vendor_boot",
      partSize
    );
    const corruptDtbVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({ headerVersion: 4, corruptDtb: true }),
      "vendor_boot",
      partSize
    );
    const zeroEntryDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ entryCount: 0 }),
      "dtbo",
      partSize
    );
    const corruptFdtDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ entryCount: 1, corruptFdt: true }),
      "dtbo",
      partSize
    );
    const pdxSizes = { boot_a: partSize, vendor_boot_a: partSize, dtbo_a: partSize };
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: emptyDtbVendor, dtboImg: pdxDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/dtb_size is 0/i);
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: corruptDtbVendor, dtboImg: pdxDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/not a valid FDT/i);
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: zeroEntryDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/entry_count is 0/i);
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: corruptFdtDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/not a valid FDT overlay/i);

    // Malformed FDT with valid header magic but overlapping mem_rsvmap/struct and no root node MUST fail closed!
    const malformedDtbVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({ headerVersion: 4, malformedDtb: true }),
      "vendor_boot",
      partSize
    );
    const malformedDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ entryCount: 1, malformedFdt: true }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: malformedDtbVendor, dtboImg: pdxDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/not a valid FDT/i);
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: malformedDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/not a valid FDT overlay/i);

    // Vendor ramdisk table entry out of bounds (offset 129 + size 1 > 128-byte ramdisk) MUST fail closed even with valid AVB footer!
    const oobFragVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({
        headerVersion: 4,
        ramdiskTableEntry: { size: 1, offset: 129 },
      }),
      "vendor_boot",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: oobFragVendor, dtboImg: pdxDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/vendor ramdisk table entry 0 out of bounds/i);

    // FDT with oversized 0xffffffff property length (signed-32-bit wrap hazard) MUST fail closed!
    const buildCustomFdt = (structWords: number[], stringsBytes: number[]): Uint8Array => {
      const offRsv = 40;
      const offStruct = 56;
      const szStruct = structWords.length * 4;
      const offStrings = offStruct + szStruct;
      const szStrings = stringsBytes.length;
      const total = offStrings + szStrings;
      const b = new Uint8Array(total);
      const v = new DataView(b.buffer);
      v.setUint32(0, 0xd00dfeed, false);
      v.setUint32(4, total, false);
      v.setUint32(8, offStruct, false);
      v.setUint32(12, offStrings, false);
      v.setUint32(16, offRsv, false);
      v.setUint32(20, 17, false);
      v.setUint32(24, 16, false);
      v.setUint32(32, szStrings, false);
      v.setUint32(36, szStruct, false);
      for (let i = 0; i < structWords.length; i += 1) {
        v.setUint32(offStruct + i * 4, structWords[i]!, false);
      }
      b.set(stringsBytes, offStrings);
      return b;
    };

    const wrapPropFdt = buildCustomFdt(
      [
        1, 0, // BEGIN_NODE ""
        3, 0xffffffff, 0, // PROP len=0xffffffff, nameoff=0
        2, // END_NODE
        9, // FDT_END
      ],
      [0x70, 0x00] // "p\0"
    );
    const propAfterChildFdt = buildCustomFdt(
      [
        1, 0, // BEGIN_NODE ""
        1, 0x63000000, // BEGIN_NODE "c"
        2, // END_NODE ("c")
        3, 0, 0, // PROP "p" on root AFTER child node!
        2, // END_NODE ("")
        9, // FDT_END
      ],
      [0x70, 0x00] // "p\0"
    );
    const emptyPropNameFdt = buildCustomFdt([1, 0, 3, 0, 0, 2, 9], [0x00, 0x70, 0x00]);
    const untermPropNameFdt = buildCustomFdt([1, 0, 3, 0, 2, 2, 9], [0x70, 0x00, 0x71, 0x72]);
    for (const badFdt of [wrapPropFdt, propAfterChildFdt, emptyPropNameFdt, untermPropNameFdt]) {
      const dtboBad = new Uint8Array(4096);
      const dv = new DataView(dtboBad.buffer);
      const dtboTot = 64 + badFdt.byteLength;
      dv.setUint32(0, 0xd7b7ab1e, false);
      dv.setUint32(4, dtboTot, false);
      dv.setUint32(8, 32, false);
      dv.setUint32(12, 32, false);
      dv.setUint32(16, 1, false);
      dv.setUint32(20, 32, false);
      dv.setUint32(24, 4096, false);
      dv.setUint32(32, badFdt.byteLength, false);
      dv.setUint32(36, 64, false);
      dtboBad.set(badFdt, 64);
      const dtboAvb = appendAvbHashFooter(dtboBad, "dtbo", partSize);
      expect(() =>
        assertValidBootImageSet(
          pdx223,
          { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: dtboAvb },
          { slot: "a", livePartitionSizes: pdxSizes }
        )
      ).toThrow(/not a valid FDT overlay/i);
    }

    // 560 KB FDT with 4,000 properties sharing a single 512 KB NUL-terminated name must validate in linear time.
    const propCount = 4000;
    const longNameLen = 512 * 1024;
    const heavyWords = new Array<number>(2 + propCount * 3 + 2);
    heavyWords[0] = 1;
    heavyWords[1] = 0;
    for (let i = 0; i < propCount; i += 1) {
      heavyWords[2 + i * 3] = 3;
      heavyWords[2 + i * 3 + 1] = 0;
      heavyWords[2 + i * 3 + 2] = 0;
    }
    heavyWords[2 + propCount * 3] = 2;
    heavyWords[2 + propCount * 3 + 1] = 9;
    const heavyOffRsv = 40;
    const heavyOffStruct = 56;
    const heavySzStruct = heavyWords.length * 4;
    const heavyOffStrings = heavyOffStruct + heavySzStruct;
    const heavySzStrings = longNameLen + 1;
    const heavyTotal = heavyOffStrings + heavySzStrings;
    const heavyFdt = new Uint8Array(heavyTotal);
    const hv = new DataView(heavyFdt.buffer);
    hv.setUint32(0, 0xd00dfeed, false);
    hv.setUint32(4, heavyTotal, false);
    hv.setUint32(8, heavyOffStruct, false);
    hv.setUint32(12, heavyOffStrings, false);
    hv.setUint32(16, heavyOffRsv, false);
    hv.setUint32(20, 17, false);
    hv.setUint32(24, 16, false);
    hv.setUint32(32, heavySzStrings, false);
    hv.setUint32(36, heavySzStruct, false);
    for (let i = 0; i < heavyWords.length; i += 1) {
      hv.setUint32(heavyOffStruct + i * 4, heavyWords[i]!, false);
    }
    heavyFdt.fill(0x61, heavyOffStrings, heavyOffStrings + longNameLen);
    heavyFdt[heavyOffStrings + longNameLen] = 0;

    const heavyPartSize = 1024 * 1024;
    const heavyDtbo = new Uint8Array(Math.ceil((64 + heavyFdt.byteLength) / 4096) * 4096);
    const hdv = new DataView(heavyDtbo.buffer);
    hdv.setUint32(0, 0xd7b7ab1e, false);
    hdv.setUint32(4, 64 + heavyFdt.byteLength, false);
    hdv.setUint32(8, 32, false);
    hdv.setUint32(12, 32, false);
    hdv.setUint32(16, 1, false);
    hdv.setUint32(20, 32, false);
    hdv.setUint32(24, 4096, false);
    hdv.setUint32(32, heavyFdt.byteLength, false);
    hdv.setUint32(36, 64, false);
    heavyDtbo.set(heavyFdt, 64);
    const heavyDtboAvb = appendAvbHashFooter(heavyDtbo, "dtbo", heavyPartSize);
    const tStart = performance.now();
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: heavyDtboAvb },
        { slot: "a", livePartitionSizes: { ...pdxSizes, dtbo_a: heavyPartSize } }
      )
    ).not.toThrow();
    expect(performance.now() - tStart).toBeLessThan(500);

    // pdx223 base DTB missing required /__symbols__/firmware OR unmergeable DTBO overlay MUST fail closed even with valid AVB footers!
    const noFwVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({ headerVersion: 4, dtbBytes: DTC_PDX223_NO_FIRMWARE_FDT }),
      "vendor_boot",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: noFwVendor, dtboImg: pdxDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/missing required \/__symbols__\/firmware/i);

    const badOverlayDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_BAD_OVERLAY_FDT }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: badOverlayDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/unresolved \/__fixups__ symbol 'missing_node'/i);

    // Header v2 Pixel 4 (flame): validates base DTB /__symbols__/tlmm + DTBO mergeability from boot.img + AVB footers
    const flame = getDeviceProfile("flame")!;
    const flameSizes = { boot_b: partSize, dtbo_b: partSize };
    const goodFlameBoot = appendAvbHashFooter(
      makeSyntheticBootImg({ headerVersion: 2, dtbBytes: DTC_PDX223_BASE_FDT }),
      "boot",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        flame,
        { bootImg: goodFlameBoot, dtboImg: pdxDtbo },
        { slot: "b", livePartitionSizes: flameSizes }
      )
    ).not.toThrow();

    const noTlmmFlameBoot = appendAvbHashFooter(
      makeSyntheticBootImg({ headerVersion: 2, dtbBytes: DTC_MINIMAL_FDT }),
      "boot",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        flame,
        { bootImg: noTlmmFlameBoot, dtboImg: pdxDtbo },
        { slot: "b", livePartitionSizes: flameSizes }
      )
    ).toThrow(/missing required \/__symbols__\/tlmm/i);

    const noDtbFlameBoot = appendAvbHashFooter(
      makeSyntheticBootImg({ headerVersion: 2 }),
      "boot",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        flame,
        { bootImg: noDtbFlameBoot, dtboImg: pdxDtbo },
        { slot: "b", livePartitionSizes: flameSizes }
      )
    ).toThrow(/dtb_size=0/i);

    const noPhandleVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({ headerVersion: 4, dtbBytes: DTC_PDX223_TLMM_NO_PHANDLE_FDT }),
      "vendor_boot",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: noPhandleVendor, dtboImg: pdxDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/has no phandle/i);

    const badOvlSymDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_BAD_OVL_SYM_FDT }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: badOvlSymDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/points to missing fragment '\/fragment@999'/i);

    const zeroPhandleVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({ headerVersion: 4, dtbBytes: DTC_PDX223_TLMM_PHANDLE_ZERO_FDT }),
      "vendor_boot",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: zeroPhandleVendor, dtboImg: pdxDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/has no phandle/i);

    const overwritePhandleSymDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_OVL_OVERWRITE_PHANDLE_SYM_FDT }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: overwritePhandleSymDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/does not resolve in base DTB/i);

    const symNamedPhandleDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_OVL_SYM_NAMED_PHANDLE_FDT }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: symNamedPhandleDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/invalid phandle length/i);

    const fixupCorruptsSymDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_OVL_FIXUP_CORRUPTS_SYM_FDT }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: fixupCorruptsSymDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/malformed \/__symbols__ entry/i);

    // FDT_NOP preceding root FDT_BEGIN_NODE violates libfdt and MUST fail closed.
    const nopBeforeRoot = new Uint8Array(76);
    const nv = new DataView(nopBeforeRoot.buffer);
    nv.setUint32(0, 0xd00dfeed, false);
    nv.setUint32(4, 76, false);
    nv.setUint32(8, 56, false);
    nv.setUint32(12, 76, false);
    nv.setUint32(16, 40, false);
    nv.setUint32(20, 17, false);
    nv.setUint32(24, 16, false);
    nv.setUint32(32, 0, false);
    nv.setUint32(36, 20, false);
    nv.setUint32(56, 4, false); // FDT_NOP before root!
    nv.setUint32(60, 1, false);
    nv.setUint32(64, 0, false);
    nv.setUint32(68, 2, false);
    nv.setUint32(72, 9, false);
    const nopDtbo = appendAvbHashFooter(makeSyntheticDtboImg({ fdtBytes: nopBeforeRoot }), "dtbo", partSize);
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: pdxVendor, dtboImg: nopDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/not a valid FDT overlay/i);

    // libfdt fdt_add_subnode prepends new children: inserting device@1 makes /device resolve to device@1.
    const prependVendor = appendAvbHashFooter(
      makeSyntheticVendorBootImg({ headerVersion: 4, dtbBytes: DTC_PDX223_PREPEND_BASE_FDT }),
      "vendor_boot",
      partSize
    );
    const prependOkDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_PREPEND_OK_OVL_FDT }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: prependVendor, dtboImg: prependOkDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).not.toThrow();

    const prependShadowDtbo = appendAvbHashFooter(
      makeSyntheticDtboImg({ fdtBytes: DTC_PDX223_PREPEND_SHADOW_OVL_FDT }),
      "dtbo",
      partSize
    );
    expect(() =>
      assertValidBootImageSet(
        pdx223,
        { bootImg: goodPdxBoot, vendorBootImg: prependVendor, dtboImg: prependShadowDtbo },
        { slot: "a", livePartitionSizes: pdxSizes }
      )
    ).toThrow(/not found in base DTB/i);
  });
});

function createFastbootVarMockDevice(vars: Record<string, string | null>): {
  device: USBDevice;
  queriedVars: string[];
} {
  const queriedVars: string[] = [];
  let pendingResponse = "OKAY";
  let opened = false;

  const mock = {
    get opened() {
      return opened;
    },
    manufacturerName: "Google",
    productName: "Android Bootloader",
    configuration: { configurationValue: 1 },
    configurations: [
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
    ],
    open: async () => {
      opened = true;
    },
    close: async () => {
      opened = false;
    },
    selectConfiguration: async () => undefined,
    claimInterface: async () => undefined,
    releaseInterface: async () => undefined,
    selectAlternateInterface: async () => undefined,
    transferOut: async (_ep: number, data: BufferSource) => {
      const bytes =
        data instanceof ArrayBuffer
          ? new Uint8Array(data)
          : new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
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
  };

  return { device: mock as unknown as USBDevice, queriedVars };
}

describe("5-partition Header v4 (rango) & dynamic partition support", () => {
  const raven = getDeviceProfile("raven")!;
  const oriole = getDeviceProfile("oriole")!;
  const rangoFixture: DeviceProfile = getDeviceProfile("rango") ?? {
    codename: "rango",
    name: "Google Pixel 10 Pro Fold",
    arch: "arm64",
    soc: "lga",
    fastbootProducts: ["rango"],
    kernelBackend: "grapheneos-6.18",
    kleafTarget: "rango",
    bootHeaderVersion: 4,
    hasInitBoot: true,
    hasVendorBoot: true,
    hasVendorKernelBoot: true,
    hasDtbo: true,
    avbHashFooter: false,
    rootfsPartition: "userdata",
    rootfsLabel: "headless-root",
    partitionLimits: {
      boot: 67108864,
      init_boot: 8388608,
      vendor_boot: 67108864,
      vendor_kernel_boot: 67108864,
      dtbo: 16777216,
    },
    bootctrlBackend: "none",
    allowedBootloaders: [],
    verificationStatus: "experimental",
    supportedDistros: ["debian"],
    distroVerificationStatus: Object.fromEntries(KNOWN_DISTROS.map((d) => [d, "experimental"])) as DeviceProfile["distroVerificationStatus"],
    panelVariants: {},
    supportsKdeDesktop: false,
    statusLabel: "Experimental (verified live boot)",
    statusSummary: "Pixel 10 Pro Fold live-boot verified experimental profile.",
    defaultSlot: "b",
    preferDefaultSlot: false,
    supportsChargeLimit: true,
    supportsFrigate: false,
    supportsKismet: true,
    usbVendorId: "18d1",
    usbProductId: "4ee0",
    fastbootInterfaceLabel: "Android Bootloader Interface",
    fastbootEntrySteps: [
      "Power off the phone.",
      "Hold Volume Down + Power until Fastboot Mode appears.",
      "Connect it to this computer with a USB-C data cable.",
    ],
    fastbootReturnHint: "Hold Volume Down while it restarts to get back to Fastboot Mode.",
    cameras: [],
  };

  it("keeps raven and oriole synced as 3-partition GS101 profiles with vendor_kernel_boot disabled", () => {
    for (const dev of [raven, oriole]) {
      expect(dev.soc).toBe("gs101");
      expect(dev.hasInitBoot).toBe(false);
      expect(dev.hasVendorBoot).toBe(true);
      expect(dev.hasVendorKernelBoot).toBe(false);
      expect(dev.hasDtbo).toBe(true);
      expect(dev.partitionLimits.vendor_kernel_boot).toBe(67108864);
      expect(dev.cameras.length).toBeGreaterThan(0);
    }
    expect(raven.verificationStatus).toBe("verified");
    expect(oriole.verificationStatus).toBe("verified");
  });

  it("queries partition-size:vendor_kernel_boot_{a,b} & init_boot_{a,b} for rango and skips disabled partitions", async () => {
    const rangoVars: Record<string, string> = {
      product: "rango",
      "is-userspace": "no",
      unlocked: "yes",
      "slot-count": "2",
      "current-slot": "b",
      "slot-successful:a": "yes",
      "slot-unbootable:a": "no",
      "slot-retry-count:a": "7",
      "slot-successful:b": "yes",
      "slot-unbootable:b": "no",
      "slot-retry-count:b": "7",
      "version-bootloader": "deepspace-17.4-16433848",
      "version-baseband": "g5400",
      serialno: "00000000A1B2C3",
      "max-download-size": "0x10000000",
      "partition-size:boot_a": "0x4000000",
      "partition-size:boot_b": "0x4000000",
      "partition-size:init_boot_a": "0x800000",
      "partition-size:init_boot_b": "0x800000",
      "partition-size:vendor_boot_a": "0x4000000",
      "partition-size:vendor_boot_b": "0x4000000",
      "partition-size:vendor_kernel_boot_a": "0x4000000",
      "partition-size:vendor_kernel_boot_b": "0x4000000",
      "partition-size:dtbo_a": "0x1000000",
      "partition-size:dtbo_b": "0x1000000",
      "partition-size:vbmeta_a": "0x10000",
      "partition-size:vbmeta_b": "0x10000",
      "partition-size:userdata": "0x7d0000000",
    };

    const { device: rangoUsb, queriedVars: rangoQueries } = createFastbootVarMockDevice(rangoVars);
    const client = new WebUsbFastbootClient();
    await client.connectDevice(rangoUsb);
    const report = await runFastbootPreflight(client, rangoFixture);
    await client.disconnect();

    expect(report.blockingErrors).toEqual([]);
    expect(report.bootloaderAllowlistStatus).toBe("matched");
    expect(report.recommendedSlot).toBe("b");
    expect(report.predictedFallbackHostname).toBe("rango-a1b2c3");
    expect(rangoQueries).toContain("partition-size:init_boot_a");
    expect(rangoQueries).toContain("partition-size:init_boot_b");
    expect(rangoQueries).toContain("partition-size:vendor_boot_a");
    expect(rangoQueries).toContain("partition-size:vendor_boot_b");
    expect(rangoQueries).toContain("partition-size:vendor_kernel_boot_a");
    expect(rangoQueries).toContain("partition-size:vendor_kernel_boot_b");
    expect(rangoQueries).toContain("partition-size:dtbo_a");
    expect(rangoQueries).toContain("partition-size:dtbo_b");
    expect(report.partitionSizes.vendor_kernel_boot_b).toBe(67108864);
    expect(report.partitionSizes.init_boot_b).toBe(8388608);

    // Validate 5-partition image sizes against live partition sizes
    expect(
      validateImageSizesAgainstPartitions(report, "b", [
        { partition: "boot_b", byteLength: 32 * 1024 * 1024 },
        { partition: "init_boot_b", byteLength: 4 * 1024 * 1024 },
        { partition: "vendor_boot_b", byteLength: 16 * 1024 * 1024 },
        { partition: "vendor_kernel_boot_b", byteLength: 67108864 },
        { partition: "dtbo_b", byteLength: 8 * 1024 * 1024 },
      ])
    ).toEqual([]);

    const overflow = validateImageSizesAgainstPartitions(report, "b", [
      { partition: "vendor_kernel_boot_b", byteLength: 67108865 },
      { partition: "init_boot_b", byteLength: 8388609 },
    ]);
    expect(overflow).toHaveLength(2);
    expect(overflow[0]).toContain("vendor_kernel_boot_b");
    expect(overflow[1]).toContain("init_boot_b");

    // Missing or zero-size target partition must fail both preflight and size validation before any USB write
    const missingVkbVars: Record<string, string | null> = {
      ...rangoVars,
      "partition-size:vendor_kernel_boot_b": null,
    };
    const { device: missingVkbUsb } = createFastbootVarMockDevice(missingVkbVars);
    await client.connectDevice(missingVkbUsb);
    const missingVkbReport = await runFastbootPreflight(client, rangoFixture);
    await client.disconnect();
    expect(missingVkbReport.partitionSizes.vendor_kernel_boot_b).toBeUndefined();
    expect(missingVkbReport.blockingErrors).toContain(
      "Target partition 'vendor_kernel_boot_b' was not reported by the bootloader (missing or zero size); refusing to flash."
    );
    expect(getPreflightBlockingErrorsForSlot(missingVkbReport, "b")).toContain(
      "Target partition 'vendor_kernel_boot_b' was not reported by the bootloader (missing or zero size); refusing to flash."
    );
    // Slot 'a' still reports all 5 required partitions, so targeting slot 'a' is not blocked by missing slot 'b'
    expect(getPreflightBlockingErrorsForSlot(missingVkbReport, "a")).toEqual([]);
    const missingSizeErrors = validateImageSizesAgainstPartitions(missingVkbReport, "b", [
      { partition: "boot_b", byteLength: 4096 },
      { partition: "vendor_kernel_boot_b", byteLength: 4096 },
    ]);
    expect(missingSizeErrors).toHaveLength(1);
    expect(missingSizeErrors[0]).toMatch(
      /Target partition 'vendor_kernel_boot_b' was not reported by the bootloader.*missing live partition-size:vendor_kernel_boot_b.*refusing to flash/i
    );

    const zeroVkbReport = {
      ...report,
      partitionSizes: { ...report.partitionSizes, vendor_kernel_boot_b: 0 },
    };
    const zeroSizeErrors = validateImageSizesAgainstPartitions(zeroVkbReport, "b", [
      { partition: "vendor_kernel_boot_b", byteLength: 4096 },
    ]);
    expect(zeroSizeErrors).toHaveLength(1);
    expect(zeroSizeErrors[0]).toMatch(
      /Target partition 'vendor_kernel_boot_b' was not reported by the bootloader.*missing live partition-size:vendor_kernel_boot_b.*refusing to flash/i
    );

    // Regression: raven must NOT query init_boot or vendor_kernel_boot
    const { device: ravenUsb, queriedVars: ravenQueries } = createFastbootVarMockDevice({
      ...rangoVars,
      product: "raven",
      "version-bootloader": "slider-17.0-15681480",
    });
    await client.connectDevice(ravenUsb);
    const ravenReport = await runFastbootPreflight(client, raven);
    await client.disconnect();
    expect(ravenReport.blockingErrors).toEqual([]);
    expect(ravenReport.bootloaderAllowlistStatus).toBe("matched");
    expect(ravenQueries).toContain("partition-size:vendor_boot_a");
    expect(ravenQueries).toContain("partition-size:dtbo_a");
    expect(ravenQueries).not.toContain("partition-size:init_boot_a");
    expect(ravenQueries).not.toContain("partition-size:vendor_kernel_boot_a");

    // Device with hasVendorBoot=false and hasDtbo=false must NOT query vendor_boot or dtbo
    const minimalDevice: DeviceProfile = {
      ...rangoFixture,
      codename: "minimal",
      fastbootProducts: ["minimal"],
      hasInitBoot: false,
      hasVendorBoot: false,
      hasVendorKernelBoot: true,
      hasDtbo: false,
    };
    const { device: minUsb, queriedVars: minQueries } = createFastbootVarMockDevice({
      ...rangoVars,
      product: "minimal",
    });
    await client.connectDevice(minUsb);
    await runFastbootPreflight(client, minimalDevice);
    await client.disconnect();
    expect(minQueries).toContain("partition-size:boot_a");
    expect(minQueries).toContain("partition-size:vendor_kernel_boot_a");
    expect(minQueries).not.toContain("partition-size:vendor_boot_a");
    expect(minQueries).not.toContain("partition-size:vendor_boot_b");
    expect(minQueries).not.toContain("partition-size:dtbo_a");
    expect(minQueries).not.toContain("partition-size:dtbo_b");
    expect(minQueries).not.toContain("partition-size:init_boot_a");
  });

  it("enforces required local files dynamically in imageSelectionProblem for rango, raven, and optional-partition profiles", () => {
    const f = (name: string) => new File(["x"], name);

    // 5-partition rango (bootOnly=true to isolate boot image checks)
    let state = createInitialImageFlowState();
    state = imageFlowReducer(state, { type: "set_mode", mode: "local" });
    state = imageFlowReducer(state, { type: "set_boot_only", bootOnly: true });
    state = imageFlowReducer(state, { type: "set_local_file", field: "bootImgFile", file: f("boot.img") });
    state = imageFlowReducer(state, { type: "set_local_file", field: "vendorBootImgFile", file: f("vendor_boot.img") });
    state = imageFlowReducer(state, { type: "set_local_file", field: "dtboImgFile", file: f("dtbo.img") });

    // Complete for raven & oriole (3 partitions), but INCOMPLETE for rango (needs init_boot + vendor_kernel_boot)
    expect(imageSelectionProblem(state.selection, raven, [], false)).toBeNull();
    expect(imageSelectionProblem(state.selection, oriole, [], false)).toBeNull();
    expect(imageSelectionProblem(state.selection, rangoFixture, [], false)).toMatch(/complete set of boot images/i);

    // Adding init_boot alone is still incomplete for rango without vendor_kernel_boot
    state = imageFlowReducer(state, { type: "set_local_file", field: "initBootImgFile", file: f("init_boot.img") });
    expect(imageSelectionProblem(state.selection, rangoFixture, [], false)).toMatch(/complete set of boot images/i);

    // Adding vendor_kernel_boot completes the 5-partition set
    state = imageFlowReducer(state, {
      type: "set_local_file",
      field: "vendorKernelBootImgFile",
      file: f("vendor_kernel_boot.img"),
    });
    expect(imageSelectionProblem(state.selection, rangoFixture, [], false)).toBeNull();

    // Optional vendor_boot / dtbo: device with hasVendorBoot=false & hasDtbo=false only requires boot + vendor_kernel_boot
    const noVendorNoDtbo: DeviceProfile = {
      ...rangoFixture,
      hasInitBoot: false,
      hasVendorBoot: false,
      hasVendorKernelBoot: true,
      hasDtbo: false,
    };
    let minState = createInitialImageFlowState();
    minState = imageFlowReducer(minState, { type: "set_mode", mode: "local" });
    minState = imageFlowReducer(minState, { type: "set_boot_only", bootOnly: true });
    minState = imageFlowReducer(minState, { type: "set_local_file", field: "bootImgFile", file: f("boot.img") });
    expect(imageSelectionProblem(minState.selection, noVendorNoDtbo, [], false)).toMatch(/complete set/i);
    minState = imageFlowReducer(minState, {
      type: "set_local_file",
      field: "vendorKernelBootImgFile",
      file: f("vendor_kernel_boot.img"),
    });
    expect(imageSelectionProblem(minState.selection, noVendorNoDtbo, [], false)).toBeNull();
  });

  it("clears all device-specific local files and custom vbmeta when switching devices (rango -> raven)", () => {
    const f = (name: string) => new File(["x"], name);
    const vbFile = f("rango-vbmeta.img");
    const vbBytes = makeFakeVbmeta();
    const vbInsp = inspectVbmetaImage(vbBytes);

    let state = createInitialImageFlowState();
    state = imageFlowReducer(state, { type: "set_mode", mode: "local" });
    state = imageFlowReducer(state, { type: "set_boot_only", bootOnly: false });
    state = imageFlowReducer(state, { type: "set_local_file", field: "bootBundleFile", file: f("rango-boot.tar.zst") });
    state = imageFlowReducer(state, { type: "set_local_file", field: "bootImgFile", file: f("rango-boot.img") });
    state = imageFlowReducer(state, { type: "set_local_file", field: "initBootImgFile", file: f("rango-init_boot.img") });
    state = imageFlowReducer(state, { type: "set_local_file", field: "vendorBootImgFile", file: f("rango-vendor_boot.img") });
    state = imageFlowReducer(state, {
      type: "set_local_file",
      field: "vendorKernelBootImgFile",
      file: f("rango-vendor_kernel_boot.img"),
    });
    state = imageFlowReducer(state, { type: "set_local_file", field: "dtboImgFile", file: f("rango-dtbo.img") });
    state = imageFlowReducer(state, { type: "set_local_file", field: "userdataFile", file: f("userdata-rango.simg.zst") });
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "custom" });
    state = imageFlowReducer(state, {
      type: "set_vbmeta",
      vbmeta: { file: vbFile, bytes: vbBytes, inspection: vbInsp, error: null, consented: false },
    });
    state = imageFlowReducer(state, { type: "set_vbmeta_consent", file: vbFile, consented: true });
    expect(imageSelectionProblem(state.selection, rangoFixture, [], false)).toBeNull();

    // Switching rango -> raven must wipe all local files and custom vbmeta so wrong-device images cannot flash
    state = imageFlowReducer(state, { type: "select_device", releaseTag: "v0.3.0" });
    expect(state.selection.mode).toBe("local");
    expect(state.selection.local).toEqual({
      bootBundleFile: null,
      bootImgFile: null,
      initBootImgFile: null,
      vendorBootImgFile: null,
      vendorKernelBootImgFile: null,
      dtboImgFile: null,
      userdataFile: null,
    });
    expect(state.selection.vbmeta.mode).toBe("custom");
    expect(state.selection.vbmeta.file).toBeNull();
    expect(state.selection.vbmeta.bytes).toBeNull();
    expect(state.selection.vbmeta.consented).toBe(false);
    expect(imageSelectionProblem(state.selection, raven, [], false)).not.toBeNull();

    // Even in auto vbmeta + bootOnly mode, stale rango boot images are gone and raven blocks until re-selected
    state = imageFlowReducer(state, { type: "set_vbmeta_mode", mode: "auto" });
    state = imageFlowReducer(state, { type: "set_boot_only", bootOnly: true });
    expect(imageSelectionProblem(state.selection, raven, [], false)).toMatch(/complete set of boot images/i);
  });

  it("executes a 5-partition slot-bound flash plan including vendor_kernel_boot_b and init_boot_b", async () => {
    const { device, sentCommands } = createMockUsbDevice({
      responses: [
        // 5 partitions: each does download (DATA + OKAY) + flash (OKAY) = 3 responses per partition
        "DATA00000004", "OKAY", "OKAY",
        "DATA00000004", "OKAY", "OKAY",
        "DATA00000004", "OKAY", "OKAY",
        "DATA00000004", "OKAY", "OKAY",
        "DATA00000004", "OKAY", "OKAY",
        "OKAY", // set_active:b
        "OKAYb", // getvar:current-slot
      ],
    });
    const client = new WebUsbFastbootClient();
    await client.connectDevice(device);

    const payload = new Uint8Array([1, 2, 3, 4]);
    await client.executeSlotBoundFlashPlan({
      slot: "b",
      rebootAfter: false,
      steps: [
        { partition: "boot_b", label: "boot_b", totalBytes: 4, rawBytes: payload },
        { partition: "init_boot_b", label: "init_boot_b", totalBytes: 4, rawBytes: payload },
        { partition: "vendor_boot_b", label: "vendor_boot_b", totalBytes: 4, rawBytes: payload },
        { partition: "vendor_kernel_boot_b", label: "vendor_kernel_boot_b", totalBytes: 4, rawBytes: payload },
        { partition: "dtbo_b", label: "dtbo_b", totalBytes: 4, rawBytes: payload },
      ],
    });

    expect(sentCommands.filter((c) => c.startsWith("flash:"))).toEqual([
      "flash:boot_b",
      "flash:init_boot_b",
      "flash:vendor_boot_b",
      "flash:vendor_kernel_boot_b",
      "flash:dtbo_b",
    ]);
    expect(sentCommands).toContain("set_active:b");
    await client.disconnect();
  });

  it("sync-devices.mjs derives hasVendorBoot, hasVendorKernelBoot, hasDtbo, vendor_kernel_boot limits, and rango metadata", () => {
    const syncScript = pathToFileURL(path.resolve(__dirname, "../scripts/sync-devices.mjs")).href;
    const evalScript = `
      import { DEVICE_METADATA, parseEnvFile, buildDeviceProfile, buildDeviceCatalog } from ${JSON.stringify(syncScript)};
      const rangoEnv = parseEnvFile(\`
        DEVICE_CODENAME="rango"
        DEVICE_NAME="Google Pixel 10 Pro Fold"
        DEVICE_SOC="lga"
        BOOT_HEADER_VERSION="4"
        HAS_INIT_BOOT="1"
        HAS_VENDOR_BOOT="1"
        HAS_VENDOR_KERNEL_BOOT="1"
        HAS_DTBO="1"
        BOOT_PARTITION_SIZE="67108864"
        INIT_BOOT_PARTITION_SIZE="8388608"
        VENDOR_BOOT_PARTITION_SIZE="67108864"
        VENDOR_KERNEL_BOOT_PARTITION_SIZE="134217728"
        DTBO_PARTITION_SIZE="16777216"
        DEVICE_VERIFICATION_STATUS="verified"
      \`);
      const rango = buildDeviceProfile("rango", rangoEnv);
      const catalog = buildDeviceCatalog();
      const catalogRango = catalog.devices.find((d) => d.codename === "rango");
      const fallbackLimits = buildDeviceProfile("rango-default", parseEnvFile(\`
        DEVICE_CODENAME="rango"
        BOOT_HEADER_VERSION="4"
        HAS_VENDOR_KERNEL_BOOT="1"
      \`));
      const v2 = buildDeviceProfile("legacy-v2", parseEnvFile(\`
        DEVICE_CODENAME="legacy-v2"
        BOOT_HEADER_VERSION="2"
        HAS_DTBO="0"
      \`));
      const noVb = buildDeviceProfile("no-vb", parseEnvFile(\`
        DEVICE_CODENAME="no-vb"
        BOOT_HEADER_VERSION="4"
        HAS_VENDOR_BOOT="0"
        HAS_VENDOR_KERNEL_BOOT="1"
        HAS_DTBO="0"
      \`));
      console.log(JSON.stringify({ rangoMeta: DEVICE_METADATA.rango, catalogRango, rango, fallbackLimits, v2, noVb }));
    `;
    const out = execFileSync(process.execPath, ["--input-type=module", "-e", evalScript], { encoding: "utf8" });
    const parsed = JSON.parse(out) as {
      rangoMeta: { verificationStatus?: string; statusLabel: string; cameras: unknown[] };
      catalogRango: DeviceProfile;
      rango: DeviceProfile;
      fallbackLimits: DeviceProfile;
      v2: DeviceProfile;
      noVb: DeviceProfile;
    };

    expect(parsed.rangoMeta.verificationStatus).toBeUndefined();
    expect(parsed.catalogRango.verificationStatus).toBe("verified");
    expect(parsed.rangoMeta.statusLabel).toBe("Verified live");
    expect(parsed.rangoMeta.cameras.length).toBeGreaterThanOrEqual(8);

    expect(parsed.rango.hasInitBoot).toBe(true);
    expect(parsed.rango.hasVendorBoot).toBe(true);
    expect(parsed.rango.hasVendorKernelBoot).toBe(true);
    expect(parsed.rango.hasDtbo).toBe(true);
    expect(parsed.rango.partitionLimits.vendor_kernel_boot).toBe(134217728);
    expect(parsed.rango.cameras.length).toBeGreaterThanOrEqual(8);

    expect(parsed.fallbackLimits.hasVendorBoot).toBe(true);
    expect(parsed.fallbackLimits.hasVendorKernelBoot).toBe(true);
    expect(parsed.fallbackLimits.hasDtbo).toBe(true);
    expect(parsed.fallbackLimits.partitionLimits.vendor_kernel_boot).toBe(67108864);

    expect(parsed.v2.hasVendorBoot).toBe(false);
    expect(parsed.v2.hasVendorKernelBoot).toBe(false);
    expect(parsed.v2.hasDtbo).toBe(false);

    expect(parsed.noVb.hasVendorBoot).toBe(false);
    expect(parsed.noVb.hasVendorKernelBoot).toBe(true);
    expect(parsed.noVb.hasDtbo).toBe(false);
  });

  it("sync-devices.mjs enforces the hardware-verification gate and rejects unverified or non-A/B promotions", () => {
    const syncScript = pathToFileURL(path.resolve(__dirname, "../scripts/sync-devices.mjs")).href;
    const evalScript = `
      import fs from "node:fs";
      import os from "node:os";
      import path from "node:path";
      import { DEVICE_METADATA, parseEnvFile, buildDeviceProfile, validateHardwareVerificationRecord } from ${JSON.stringify(syncScript)};

      const results = {};
      // 1. DEVICE_METADATA never hardcodes verificationStatus
      results.hardcodedMetaKeys = Object.entries(DEVICE_METADATA)
        .filter(([, meta]) => "verificationStatus" in meta)
        .map(([k]) => k);

      // 2. Strict env parser rejects shell injection / export / whitespace after '=' / literal-only flag expansion
      const badEnvCases = [
        'export DEVICE_CODENAME="bad"\\n',
        'FOO=bar evil_cmd\\n',
        'FOO= evil_cmd\\n',
        'FOO= "bar"\\n',
        'FOO=bar>out\\n',
        'FOO=#notcomment\\n',
        'REQUIRED_DTB_SYMBOLS=firmware\\u00a0\\n',
        'FOO=bar\\u00a0#notcomment\\n',
        'FOO="bar"\\u00a0\\n',
        'FOO="a\\\\"#evil"\\n',
        'AVB_HASH_FOOTER="\${AVB_HASH_FOOTER:-1}"\\n',
        'FASTBOOT_PRODUCTS="\${FASTBOOT_PRODUCTS:-fake}"\\n',
        'REQUIRED_DTB_SYMBOLS="\${SYMS:-firmware}"\\n',
        'REQUIRED_DTB_SYMBOLS="firmware $$"\\n',
        'FOO="$?"\\n',
        'FOO="\${0:-label}"\\n',
        'FOO=\${1:-label}\\n',
        'KERNEL_BACKEND="\${PORT_BACKEND:-grapheneos-6.1}"\\n',
        'DEVICE_CODENAME="\${DEV:-raven}"\\n',
      ];
      results.strictBadCasesRejected = badEnvCases.every((snippet) => {
        try {
          parseEnvFile(snippet, {}, { strict: true });
          return false;
        } catch {
          return true;
        }
      });

      // 3. Verified device without hardware-verification.json is blocked
      const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "hp-sync-gate-"));
      try {
        const devDir = path.join(tmp, "devices", "fake");
        fs.mkdirSync(devDir, { recursive: true });
        const envParsed = parseEnvFile(
          'DEVICE_CODENAME="fake"\\nDEVICE_NAME="Fake"\\nKERNEL_BACKEND="mainline"\\nMAINLINE_KERNEL_COMMIT="v7.3.8"\\nBOOT_HEADER_VERSION="4"\\nDEVICE_VERIFICATION_STATUS="verified"\\nBOOTCTRL_BACKEND="none"\\n',
          {},
          { strict: true },
        );
        try {
          buildDeviceProfile("fake", envParsed, { devDir, enforceGate: true, repoRoot: tmp });
          results.missingRecordBlocked = false;
        } catch (e) {
          results.missingRecordBlocked = /hardware-verification\\.json/i.test(e.message);
        }

        // 4. Experimental device with BOOTCTRL_BACKEND=devinfo is blocked
        const expEnv = parseEnvFile(
          'DEVICE_CODENAME="fake"\\nDEVICE_NAME="Fake"\\nKERNEL_BACKEND="mainline"\\nBOOT_HEADER_VERSION="4"\\nDEVICE_VERIFICATION_STATUS="experimental"\\nBOOTCTRL_BACKEND="devinfo"\\n',
          {},
          { strict: true },
        );
        try {
          buildDeviceProfile("fake", expEnv, { devDir, enforceGate: true, repoRoot: tmp });
          results.experimentalBootctrlBlocked = false;
        } catch (e) {
          results.experimentalBootctrlBlocked = /BOOTCTRL_BACKEND="none"/i.test(e.message);
        }

        // 4b. Invalid, comma-separated, or NBSP REQUIRED_DTB_SYMBOLS tokens are blocked
        results.badDtbSymbolBlocked = [
          "firmware bad/sym",
          "firmware,arch_timer",
          "firmware\\u00a0arch_timer",
          "\\u00a0firmware",
        ].every((badVal) => {
          const badSymEnv = parseEnvFile(
            'DEVICE_CODENAME="fake"\\nDEVICE_NAME="Fake"\\nKERNEL_BACKEND="mainline"\\nBOOT_HEADER_VERSION="4"\\nDEVICE_VERIFICATION_STATUS="experimental"\\nREQUIRED_DTB_SYMBOLS="' +
              badVal +
              '"\\n',
            {},
            { strict: true },
          );
          try {
            buildDeviceProfile("fake", badSymEnv, { devDir, enforceGate: true, repoRoot: tmp });
            return false;
          } catch (e) {
            return /REQUIRED_DTB_SYMBOLS/i.test(e.message);
          }
        });

        // 5. Stage 7 OTA/WebUSB, cross-slot default, and avb_hash_footer mismatches are rejected
        const stage7Errors = validateHardwareVerificationRecord(
          {
            schema_version: 1,
            device: "fake",
            verified_on_real_hardware: true,
            verified_date: "2026-12-01",
            verified_by: "test",
            hardware_units: "Fake unit",
            kernel_backend: "mainline",
            kernel_commit: "v7.3.8",
            kernel_release: "7.3.8",
            is_ab_device: true,
            boot_header_version: 4,
            has_init_boot: false,
            has_vendor_boot: true,
            has_vendor_kernel_boot: false,
            has_dtbo: true,
            avb_hash_footer: true,
            bootctrl_backend: "devinfo",
            bootctrl_allow_slot_switch: false,
            fastboot_product: "fake",
            bootloader_versions: ["bl-1"],
            required_checks: {
              bootloader_unlocked: true,
              stage1_initramfs_boot: true,
              debian_cold_boot_ssh: true,
              networking_verified: true,
              usb_recovery_console: true,
              docker_verified: true,
              ab_bootctrl_verified: true,
              same_slot_ota_verified: false,
              webusb_install_verified: false,
              cross_slot_ota_verified: false,
            },
            notes: "Synthetic Stage 7 check test",
          },
          {
            codename: "fake",
            fastbootProducts: ["fake"],
            kernelBackend: "mainline",
            expectedKernelCommit: "v7.3.8",
            bootHeaderVersion: 4,
            hasInitBoot: false,
            hasVendorBoot: true,
            hasVendorKernelBoot: false,
            hasDtbo: true,
            avbHashFooter: false,
            bootctrlBackend: "devinfo",
            bootctrlAllowSlotSwitch: true,
            allowedBootloaders: ["bl-1"],
            isAb: true,
          },
        );
        results.stage7Blocked =
          stage7Errors.some((e) => /avb_hash_footer/.test(e)) &&
          stage7Errors.some((e) => /bootctrl_allow_slot_switch/.test(e)) &&
          stage7Errors.some((e) => /same_slot_ota_verified/.test(e)) &&
          stage7Errors.some((e) => /webusb_install_verified/.test(e)) &&
          stage7Errors.some((e) => /cross_slot_ota_verified/.test(e));

        // 6. Non-A/B device cannot be promoted to verified on WebUSB
        const nonAbErrors = validateHardwareVerificationRecord(
          {
            schema_version: 1,
            device: "fake",
            verified_on_real_hardware: true,
            verified_date: "2026-12-01",
            verified_by: "test",
            hardware_units: "Fake unit",
            kernel_backend: "mainline",
            kernel_commit: "v7.3.8",
            kernel_release: "7.3.8",
            is_ab_device: false,
            boot_header_version: 2,
            has_init_boot: false,
            has_vendor_boot: false,
            has_vendor_kernel_boot: false,
            has_dtbo: false,
            avb_hash_footer: false,
            bootctrl_backend: "none",
            bootctrl_allow_slot_switch: false,
            fastboot_product: "fake",
            bootloader_versions: ["bl-1"],
            required_checks: {
              bootloader_unlocked: true,
              stage1_initramfs_boot: true,
              debian_cold_boot_ssh: true,
              networking_verified: true,
              usb_recovery_console: true,
              docker_verified: true,
              ab_bootctrl_verified: false,
              same_slot_ota_verified: true,
              webusb_install_verified: false,
              cross_slot_ota_verified: false,
            },
            notes: "Synthetic non-A/B test",
          },
          {
            codename: "fake",
            fastbootProducts: ["fake"],
            kernelBackend: "mainline",
            expectedKernelCommit: "v7.3.8",
            bootHeaderVersion: 2,
            hasInitBoot: false,
            hasVendorBoot: false,
            hasVendorKernelBoot: false,
            hasDtbo: false,
            avbHashFooter: false,
            bootctrlBackend: "none",
            bootctrlAllowSlotSwitch: false,
            allowedBootloaders: [],
            isAb: false,
          },
        );
        results.nonAbBlocked = nonAbErrors.some((e) => /non-A\\/B/i.test(e));

        // 7. raven is no longer grandfathered: all Stage 7 checks are enforced
        const ravenStage7Errors = validateHardwareVerificationRecord(
          {
            schema_version: 1,
            device: "raven",
            verified_on_real_hardware: true,
            verified_date: "2026-12-10",
            verified_by: "test",
            hardware_units: "Test unit",
            kernel_backend: "grapheneos-6.1",
            kernel_commit: "0f4cb276261d7a272c2e96b5c3b2cd98241ea76d",
            kernel_release: "6.1.193+ LTS",
            is_ab_device: true,
            boot_header_version: 4,
            has_init_boot: false,
            has_vendor_boot: true,
            has_vendor_kernel_boot: false,
            has_dtbo: true,
            avb_hash_footer: false,
            bootctrl_backend: "devinfo",
            bootctrl_allow_slot_switch: true,
            fastboot_product: "raven",
            bootloader_versions: ["slider-17.0-15681480"],
            required_checks: {
              bootloader_unlocked: true,
              stage1_initramfs_boot: true,
              debian_cold_boot_ssh: true,
              networking_verified: true,
              usb_recovery_console: true,
              docker_verified: true,
              ab_bootctrl_verified: true,
              same_slot_ota_verified: false,
              webusb_install_verified: false,
              cross_slot_ota_verified: false,
            },
            notes: "Synthetic raven ungrandfathered check",
          },
          {
            codename: "raven",
            fastbootProducts: ["raven"],
            kernelBackend: "grapheneos-6.1",
            expectedKernelCommit: "0f4cb276261d7a272c2e96b5c3b2cd98241ea76d",
            bootHeaderVersion: 4,
            hasInitBoot: false,
            hasVendorBoot: true,
            hasVendorKernelBoot: false,
            hasDtbo: true,
            avbHashFooter: false,
            bootctrlBackend: "devinfo",
            bootctrlAllowSlotSwitch: true,
            allowedBootloaders: ["slider-17.0-15681480"],
            isAb: true,
          },
        );
        results.ravenStage7Blocked =
          ravenStage7Errors.some((e) => /same_slot_ota_verified/.test(e)) &&
          ravenStage7Errors.some((e) => /webusb_install_verified/.test(e)) &&
          ravenStage7Errors.some((e) => /cross_slot_ota_verified/.test(e));

        // 8. Exact-case bootloader matching & abl_sha256 validation
        const caseDriftErrors = validateHardwareVerificationRecord(
          {
            schema_version: 1,
            device: "pdx223",
            verified_on_real_hardware: true,
            verified_date: "2026-12-18",
            verified_by: "test",
            hardware_units: "Test unit",
            kernel_backend: "mainline",
            kernel_commit: "v7.3.8",
            kernel_release: "7.3.8",
            is_ab_device: true,
            boot_header_version: 4,
            has_init_boot: false,
            has_vendor_boot: true,
            has_vendor_kernel_boot: false,
            has_dtbo: true,
            avb_hash_footer: true,
            bootctrl_backend: "gpt-ab",
            bootctrl_allow_slot_switch: false,
            fastboot_product: "XQ-CT72",
            bootloader_versions: ["8450-0001_x_boot_sm8450_la2.0_u_205"],
            abl_sha256: ["a".repeat(64)],
            xbl_sha256: ["c".repeat(64)],
            required_checks: {
              bootloader_unlocked: true,
              stage1_initramfs_boot: true,
              debian_cold_boot_ssh: true,
              networking_verified: true,
              usb_recovery_console: true,
              docker_verified: true,
              ab_bootctrl_verified: true,
              same_slot_ota_verified: true,
              webusb_install_verified: true,
              cross_slot_ota_verified: false,
            },
            notes: "Synthetic case-drift + abl_sha256/xbl_sha256 mismatch check",
          },
          {
            codename: "pdx223",
            fastbootProducts: ["pdx223", "XQ-CT72"],
            kernelBackend: "mainline",
            expectedKernelCommit: "v7.3.8",
            bootHeaderVersion: 4,
            hasInitBoot: false,
            hasVendorBoot: true,
            hasVendorKernelBoot: false,
            hasDtbo: true,
            avbHashFooter: true,
            bootctrlBackend: "gpt-ab",
            bootctrlAllowSlotSwitch: false,
            allowedBootloaders: ["8450-0001_X_Boot_SM8450_LA2.0_U_205"],
            allowedAblSha256: ["b".repeat(64)],
            allowedXblSha256: ["d".repeat(64)],
            isAb: true,
          },
        );
        const nullAblErrors = validateHardwareVerificationRecord(
          {
            schema_version: 1,
            device: "pdx223",
            verified_on_real_hardware: true,
            verified_date: "2026-12-18",
            verified_by: "test",
            hardware_units: "Test unit",
            kernel_backend: "mainline",
            kernel_commit: "v7.3.8",
            kernel_release: "7.3.8",
            is_ab_device: true,
            boot_header_version: 4,
            has_init_boot: false,
            has_vendor_boot: true,
            has_vendor_kernel_boot: false,
            has_dtbo: true,
            avb_hash_footer: true,
            bootctrl_backend: "gpt-ab",
            bootctrl_allow_slot_switch: false,
            fastboot_product: "XQ-CT72",
            bootloader_versions: ["8450-0001_X_Boot_SM8450_LA2.0_U_205"],
            abl_sha256: null,
            xbl_sha256: null,
            required_checks: {
              bootloader_unlocked: true,
              stage1_initramfs_boot: true,
              debian_cold_boot_ssh: true,
              networking_verified: true,
              usb_recovery_console: true,
              docker_verified: true,
              ab_bootctrl_verified: true,
              same_slot_ota_verified: true,
              webusb_install_verified: true,
              cross_slot_ota_verified: false,
            },
            notes: "Synthetic abl_sha256/xbl_sha256 null rejection check",
          },
          {
            codename: "pdx223",
            fastbootProducts: ["pdx223", "XQ-CT72"],
            kernelBackend: "mainline",
            expectedKernelCommit: "v7.3.8",
            bootHeaderVersion: 4,
            hasInitBoot: false,
            hasVendorBoot: true,
            hasVendorKernelBoot: false,
            hasDtbo: true,
            avbHashFooter: true,
            bootctrlBackend: "gpt-ab",
            bootctrlAllowSlotSwitch: false,
            allowedBootloaders: ["8450-0001_X_Boot_SM8450_LA2.0_U_205"],
            allowedAblSha256: [],
            allowedXblSha256: [],
            isAb: true,
          },
        );
        const unpairedErrors = validateHardwareVerificationRecord(
          {
            schema_version: 1,
            device: "pdx223",
            verified_on_real_hardware: true,
            verified_date: "2026-12-18",
            verified_by: "test",
            hardware_units: "Test unit",
            kernel_backend: "mainline",
            kernel_commit: "v7.3.8",
            kernel_release: "7.3.8",
            is_ab_device: true,
            boot_header_version: 4,
            has_init_boot: false,
            has_vendor_boot: true,
            has_vendor_kernel_boot: false,
            has_dtbo: true,
            avb_hash_footer: true,
            bootctrl_backend: "gpt-ab",
            bootctrl_allow_slot_switch: false,
            fastboot_product: "XQ-CT72",
            bootloader_versions: ["8450-0001_X_Boot_SM8450_LA2.0_U_205"],
            abl_sha256: ["a".repeat(64)],
            required_checks: {
              bootloader_unlocked: true,
              stage1_initramfs_boot: true,
              debian_cold_boot_ssh: true,
              networking_verified: true,
              usb_recovery_console: true,
              docker_verified: true,
              ab_bootctrl_verified: true,
              same_slot_ota_verified: true,
              webusb_install_verified: true,
              cross_slot_ota_verified: false,
            },
            notes: "Synthetic unpaired abl_sha256 without xbl_sha256 rejection check",
          },
          {
            codename: "pdx223",
            fastbootProducts: ["pdx223", "XQ-CT72"],
            kernelBackend: "mainline",
            expectedKernelCommit: "v7.3.8",
            bootHeaderVersion: 4,
            hasInitBoot: false,
            hasVendorBoot: true,
            hasVendorKernelBoot: false,
            hasDtbo: true,
            avbHashFooter: true,
            bootctrlBackend: "gpt-ab",
            bootctrlAllowSlotSwitch: false,
            allowedBootloaders: ["8450-0001_X_Boot_SM8450_LA2.0_U_205"],
            allowedAblSha256: ["a".repeat(64)],
            allowedXblSha256: [],
            isAb: true,
          },
        );
        const pdxWebUsbBlocked = validateHardwareVerificationRecord(
          {
            schema_version: 1,
            device: "pdx223",
            verified_on_real_hardware: true,
            verified_date: "2026-12-18",
            verified_by: "test",
            hardware_units: "Test unit",
            kernel_backend: "mainline",
            kernel_commit: "v7.3.8",
            kernel_release: "7.3.8",
            is_ab_device: true,
            boot_header_version: 4,
            has_init_boot: false,
            has_vendor_boot: true,
            has_vendor_kernel_boot: false,
            has_dtbo: true,
            avb_hash_footer: true,
            bootctrl_backend: "gpt-ab",
            bootctrl_allow_slot_switch: false,
            fastboot_product: "XQ-CT72",
            bootloader_versions: ["8450-0001_X_Boot_SM8450_LA2.0_U_205"],
            abl_sha256: ["a".repeat(64)],
            xbl_sha256: ["b".repeat(64)],
            required_checks: {
              bootloader_unlocked: true,
              stage1_initramfs_boot: true,
              debian_cold_boot_ssh: true,
              networking_verified: true,
              usb_recovery_console: true,
              docker_verified: true,
              ab_bootctrl_verified: true,
              same_slot_ota_verified: true,
              webusb_install_verified: false,
              cross_slot_ota_verified: false,
            },
            notes: "Synthetic pdx223 ungrandfathered webusb check",
          },
          {
            codename: "pdx223",
            fastbootProducts: ["pdx223", "XQ-CT72"],
            kernelBackend: "mainline",
            expectedKernelCommit: "v7.3.8",
            bootHeaderVersion: 4,
            hasInitBoot: false,
            hasVendorBoot: true,
            hasVendorKernelBoot: false,
            hasDtbo: true,
            avbHashFooter: true,
            bootctrlBackend: "gpt-ab",
            bootctrlAllowSlotSwitch: false,
            allowedBootloaders: ["8450-0001_X_Boot_SM8450_LA2.0_U_205"],
            allowedAblSha256: ["a".repeat(64)],
            allowedXblSha256: ["b".repeat(64)],
            isAb: true,
          },
        );
        results.caseAndAblDriftBlocked =
          caseDriftErrors.some((e) => /BOOTCTRL_ALLOW_BOOTLOADERS must exactly match/.test(e)) &&
          caseDriftErrors.some((e) => /BOOTCTRL_ALLOW_ABL_SHA256 must exactly match/.test(e)) &&
          caseDriftErrors.some((e) => /BOOTCTRL_ALLOW_XBL_SHA256 must exactly match/.test(e)) &&
          nullAblErrors.some((e) => /abl_sha256 must be an array/.test(e)) &&
          nullAblErrors.some((e) => /xbl_sha256 must be an array/.test(e)) &&
          unpairedErrors.some((e) => /same number of paired entries/.test(e)) &&
          pdxWebUsbBlocked.some((e) => /webusb_install_verified/.test(e));
      } finally {
        fs.rmSync(tmp, { recursive: true, force: true });
      }
      console.log(JSON.stringify(results));
    `;
    const out = execFileSync(process.execPath, ["--input-type=module", "-e", evalScript], { encoding: "utf8" });
    const parsed = JSON.parse(out) as {
      hardcodedMetaKeys: string[];
      strictBadCasesRejected: boolean;
      missingRecordBlocked: boolean;
      experimentalBootctrlBlocked: boolean;
      badDtbSymbolBlocked: boolean;
      stage7Blocked: boolean;
      nonAbBlocked: boolean;
      ravenStage7Blocked: boolean;
      caseAndAblDriftBlocked: boolean;
    };
    expect(parsed.hardcodedMetaKeys).toEqual([]);
    expect(parsed.strictBadCasesRejected).toBe(true);
    expect(parsed.missingRecordBlocked).toBe(true);
    expect(parsed.experimentalBootctrlBlocked).toBe(true);
    expect(parsed.badDtbSymbolBlocked).toBe(true);
    expect(parsed.stage7Blocked).toBe(true);
    expect(parsed.nonAbBlocked).toBe(true);
    expect(parsed.ravenStage7Blocked).toBe(true);
    expect(parsed.caseAndAblDriftBlocked).toBe(true);
  });

  it("validates 5-partition rango boot set through buildValidatedSlotBoundFlashPlan (dtb in vendor_kernel_boot, none in vendor_boot)", () => {
    const rangoBootSet = {
      bootImg: makeSyntheticBootImg({ headerVersion: 4, kernelSize: 1024, ramdiskSize: 0 }),
      initBootImg: makeSyntheticBootImg({ headerVersion: 4, kernelSize: 0, ramdiskSize: 512 }),
      vendorBootImg: makeSyntheticVendorBootImg({ headerVersion: 4, pageSize: 2048, dtbSize: 0 }),
      vendorKernelBootImg: makeSyntheticVendorBootImg({ headerVersion: 4, pageSize: 2048 }),
      dtboImg: makeSyntheticDtboImg(),
    };
    const pf = evaluatePreflight({
      device: rangoFixture,
      usbSessionId: 9,
      product: "rango",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "b",
      slots: {
        a: { slot: "a", successful: "yes", unbootable: "no", retryCount: "7" },
        b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "7" },
      },
      versionBootloader: "rango-1.0",
      versionBaseband: "g5400",
      maxDownloadSize: 256 * 1024 * 1024,
      partitionSizes: {
        vbmeta_b: 65536,
        boot_b: 67108864,
        init_boot_b: 8388608,
        vendor_boot_b: 67108864,
        vendor_kernel_boot_b: 67108864,
        dtbo_b: 16777216,
      },
      serialno: "00000000A1B2C3",
    });
    const plan = buildValidatedSlotBoundFlashPlan({
      device: rangoFixture,
      preflight: pf,
      slot: "b",
      bootImages: rangoBootSet,
      vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
      rebootAfter: false,
    });
    expect(plan.steps.map((s) => s.partition)).toEqual([
      "vbmeta_b",
      "boot_b",
      "init_boot_b",
      "vendor_boot_b",
      "vendor_kernel_boot_b",
      "dtbo_b",
    ]);

    // Missing DTB inside vendor_kernel_boot must fail closed
    expect(() =>
      assertValidBootImageSet(rangoFixture, {
        ...rangoBootSet,
        vendorKernelBootImg: makeSyntheticVendorBootImg({ headerVersion: 4, pageSize: 2048, dtbSize: 0 }),
      })
    ).toThrow(/vendor_kernel_boot.*dtb_size is 0/i);
  });

  it("validates verified Header v2 flame profile, gpt-ab allowlist, and AVB-footed boot+dtbo flash plan", () => {
    const flame = getDeviceProfile("flame")!;
    expect(flame.verificationStatus).toBe("verified");
    expect(flame.bootHeaderVersion).toBe(2);
    expect(flame.hasVendorBoot).toBe(false);
    expect(flame.hasInitBoot).toBe(false);
    expect(flame.hasVendorKernelBoot).toBe(false);
    expect(flame.hasDtbo).toBe(true);
    expect(flame.avbHashFooter).toBe(true);
    expect(flame.bootctrlBackend).toBe("gpt-ab");
    expect(flame.allowedBootloaders).toEqual(["c2f2-0.5-8906123"]);
    expect(flame.requiredDtbSymbols).toEqual(["tlmm"]);
    expect(flame.supportsChargeLimit).toBe(false);
    expect(flame.supportsKismet).toBe(true);
    expect(flame.supportsFrigate).toBe(true);
    expect(flame.cameras).toEqual([]);

    const pfVerified = evaluatePreflight({
      device: flame,
      usbSessionId: 10,
      product: "flame",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "b",
      slots: {
        a: { slot: "a", successful: "yes", unbootable: "no", retryCount: "3" },
        b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "3" },
      },
      versionBootloader: "c2f2-0.5-8906123",
      versionBaseband: "g8150-00126-220420-B-8477556",
      maxDownloadSize: 268435456,
      partitionSizes: {
        vbmeta_b: 65536,
        boot_b: 65536,
        dtbo_b: 32768,
        userdata: 110 * 1024 * 1024 * 1024,
      },
      serialno: "00000000FLAME1",
    });
    expect(pfVerified.blockingErrors).toEqual([]);
    expect(pfVerified.bootloaderAllowlistStatus).toBe("matched");

    const pfUntested = evaluatePreflight({
      device: flame,
      usbSessionId: 11,
      product: "flame",
      isUserspace: false,
      unlocked: true,
      slotCount: 2,
      currentSlot: "b",
      slots: {
        a: { slot: "a", successful: "yes", unbootable: "no", retryCount: "3" },
        b: { slot: "b", successful: "yes", unbootable: "no", retryCount: "3" },
      },
      versionBootloader: "c2f2-0.5-9999999",
      versionBaseband: "",
      maxDownloadSize: 268435456,
      partitionSizes: {
        vbmeta_b: 65536,
        boot_b: 67108864,
        dtbo_b: 8388608,
      },
      serialno: "00000000FLAME1",
    });
    expect(pfUntested.bootloaderAllowlistStatus).toBe("mismatched");

    const flameBootSet = {
      bootImg: appendAvbHashFooter(
        makeSyntheticBootImg({ headerVersion: 2, kernelSize: 1024, ramdiskSize: 512, dtbBytes: DTC_PDX223_BASE_FDT }),
        "boot",
        65536
      ),
      dtboImg: appendAvbHashFooter(makeSyntheticDtboImg({ entryCount: 2 }), "dtbo", 32768),
    };
    const plan = buildValidatedSlotBoundFlashPlan({
      device: flame,
      preflight: pfVerified,
      slot: "b",
      bootImages: flameBootSet,
      vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
      rebootAfter: false,
    });
    expect(plan.steps.map((s) => s.partition)).toEqual(["vbmeta_b", "boot_b", "dtbo_b"]);

    // Missing required FDT symbol (`tlmm`) in Header v2 boot.img DTB must fail closed
    expect(() =>
      buildValidatedSlotBoundFlashPlan({
        device: flame,
        preflight: pfVerified,
        slot: "b",
        bootImages: {
          ...flameBootSet,
          bootImg: appendAvbHashFooter(
            makeSyntheticBootImg({ headerVersion: 2, kernelSize: 1024, ramdiskSize: 512, dtbBytes: DTC_MINIMAL_FDT }),
            "boot",
            65536
          ),
        },
        vbmetaStep: { label: "vbmeta_b (AVB disabled)", rawBytes: createEmptyDisabledVbmeta() },
        rebootAfter: false,
      })
    ).toThrow(/tlmm/i);
  });
});
