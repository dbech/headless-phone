#!/usr/bin/env bash
# Home CICD entry point for headless-phone.
# Runs static self-checks, builds the GrapheneOS 6.1 kernel + matched Header v4
# boot images for CI_DEVICE, audits every requested Kconfig option in
# kernel/headless.fragment against the resolved .config, and stages summary/test
# reports + the flashable boot bundle under out/ci/.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "${REPO_ROOT}"

DEVICE="${CI_DEVICE:-raven}"
MODE="${CI_MODE:-custom}"
SHELL_MODE="${CI_SHELL:-1}"
LTO_MODE="${CI_LTO:-thin}"

CI_OUT="${CI_OUT:-${REPO_ROOT}/out/ci}"
LOG_DIR="${CI_OUT}/logs"
BUILD_OUT="${CI_OUT}/builds"
DEV_OUT="${REPO_ROOT}/out/${DEVICE}"
BUILD_WORKDIR="/tmp/headless-build"
BUNDLE_STAGE="/tmp/headless-bundle"

# Always reclaim the ~35 GiB Kleaf scratch tree before pod exit (success or failure)
# so podGC-retained pods on ci-k3s never accumulate tens of GiB of container overlay disk.
cleanup_ci_scratch() {
  rm -rf "${BUILD_WORKDIR}" "${BUNDLE_STAGE}"
}
trap cleanup_ci_scratch EXIT

mkdir -p "${LOG_DIR}" "${BUILD_OUT}"

echo "=== headless-phone CI run ==="
echo "  device : ${DEVICE}"
echo "  mode   : ${MODE}"
echo "  shell  : ${SHELL_MODE}"
echo "  lto    : ${LTO_MODE}"
echo "  commit : $(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
df -h /tmp /workspace || true

# ---------------------------------------------------------------------------
# 1. Fast static & unit checks
# ---------------------------------------------------------------------------
echo "--- Step 1: static checks ---"
for f in \
  kernel/build.sh \
  initramfs/build.sh \
  ci/run.sh \
  rootfs/build.sh \
  rootfs/overlay/usr/local/sbin/headless-firstboot.sh \
  rootfs/overlay/usr/local/sbin/headless-usb-role.sh \
  rootfs/overlay/usr/local/sbin/headless-charge-limit.sh; do
  bash -n "${f}"
done
sh -n initramfs/init
for env_file in devices/*/device.env; do
  bash -c 'set -euo pipefail; source "$1"' _ "${env_file}"
  bash -c 'set -euo pipefail; source "$1"; source "$2"' _ kernel/VERSIONS.env "${env_file}"
done
python3 -m py_compile \
  kernel/merge_fragment.py \
  tools/triage.py \
  tools/mkconfig.py \
  tools/flash.py \
  tools/update-firmware.py \
  rootfs/overlay/usr/local/sbin/headless-mark-boot-ok.py \
  rootfs/overlay/usr/local/sbin/headless-mount-vendor.py \
  rootfs/overlay/usr/local/sbin/headless-display-off.py \
  rootfs/overlay/usr/local/sbin/headless-power-metrics.py \
  tests/test_mount_vendor.py \
  tests/test_mark_boot_ok.py \
  tests/test_mkconfig.py \
  tests/test_display_off.py \
  tests/test_power_metrics.py \
  tests/test_update_firmware.py
python3 -m unittest discover -s tests -p 'test_*.py' -v

PYTHONPATH="${REPO_ROOT}" python3 - <<'PY'
from kernel.merge_fragment import merge_defconfig

base = """CONFIG_NAMESPACES=y
# CONFIG_PID_NS is not set
# CONFIG_FHANDLE is not set
CONFIG_USB_RTL8152=m
"""
frag = """CONFIG_PID_NS=y
CONFIG_USER_NS=y
CONFIG_FHANDLE=y
"""
merged, replaced, added = merge_defconfig(base, frag)
assert replaced == 2, f"expected 2 replaced, got {replaced}"
assert added == 1, f"expected 1 added, got {added}"
assert "CONFIG_PID_NS=y" in merged
assert "# CONFIG_PID_NS is not set" not in merged
assert "CONFIG_FHANDLE=y" in merged
assert "CONFIG_USER_NS=y" in merged
print("merge_fragment self-test OK")
PY

# ---------------------------------------------------------------------------
# 2. Build kernel + modules + DTBs + DTBO via Kleaf
# ---------------------------------------------------------------------------
echo "--- Step 2: kernel/build.sh ${DEVICE} ---"
BUILD_MODE="${MODE}" \
LTO_MODE="${LTO_MODE}" \
OUT_DIR="${DEV_OUT}" \
BUILD_WORKDIR="${BUILD_WORKDIR}" \
  bash kernel/build.sh "${DEVICE}" 2>&1 | tee "${LOG_DIR}/kernel-build.log"

# Reclaim ~35 GiB Kleaf scratch immediately once dist artifacts are staged under DEV_OUT.
rm -rf "${BUILD_WORKDIR}"

# ---------------------------------------------------------------------------
# 3. Package matched Header v4 boot set (boot.img, vendor_boot.img, dtbo.img)
# ---------------------------------------------------------------------------
echo "--- Step 3: initramfs/build.sh ${DEVICE} ---"
OUT_DIR="${DEV_OUT}" \
SHELL_MODE="${SHELL_MODE}" \
  bash initramfs/build.sh "${DEVICE}" 2>&1 | tee "${LOG_DIR}/initramfs-build.log"

# ---------------------------------------------------------------------------
# 4. Audit EVERY symbol in kernel/headless.fragment against resolved .config
# ---------------------------------------------------------------------------
KCFG="${DEV_OUT}/kernel/kernel.config"
KCFG_STATUS="skipped (baseline)"
if [[ "${MODE}" == "custom" ]]; then
  if [[ ! -f "${KCFG}" ]]; then
    echo "ERROR: resolved kernel.config missing in custom mode" >&2
    exit 1
  fi
  echo "--- Step 4: auditing all kernel/headless.fragment symbols against resolved .config ---"
  KCFG_COUNT="$(python3 - "${REPO_ROOT}/kernel/headless.fragment" "${KCFG}" <<'PY'
import pathlib, re, sys

frag = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
cfg_lines = pathlib.Path(sys.argv[2]).read_text(encoding="utf-8").splitlines()
actual: dict[str, str] = {}
for line in cfg_lines:
    m = re.match(r"^(CONFIG_[A-Za-z0-9_]+)=(.*)$", line)
    if m:
        actual[m.group(1)] = m.group(2)
    elif (m := re.match(r"^# (CONFIG_[A-Za-z0-9_]+) is not set$", line)):
        actual[m.group(1)] = "n"

mismatches = []
checked = 0
for raw in frag.splitlines():
    s = raw.strip()
    if not s or s.startswith("#"):
        continue
    m = re.match(r"^(CONFIG_[A-Za-z0-9_]+)=(.*)$", s)
    if not m:
        continue
    sym, want = m.group(1), m.group(2)
    checked += 1
    got = actual.get(sym, "<absent>")
    if got != want:
        mismatches.append(f"{sym}: want={want}, got={got}")

if mismatches:
    print("ERROR: Kconfig mismatches in resolved .config:", file=sys.stderr)
    for item in mismatches:
        print(f"  - {item}", file=sys.stderr)
    sys.exit(1)

print(checked)
PY
  )"
  KCFG_STATUS="PASS (${KCFG_COUNT}/${KCFG_COUNT} fragment symbols exact match)"
  echo "  ${KCFG_STATUS}"
fi

# ---------------------------------------------------------------------------
# 5. Stage release bundle + summary & test table for GitHub Check output
# ---------------------------------------------------------------------------
echo "--- Disk usage after build ---"
df -h /tmp /workspace || true

rm -rf "${BUNDLE_STAGE}"
mkdir -p "${BUNDLE_STAGE}"
cp -a "${DEV_OUT}/boot/." "${BUNDLE_STAGE}/"
cp -a "${DEV_OUT}/kernel/build-info.txt" "${BUNDLE_STAGE}/"
if [[ -f "${KCFG}" ]]; then cp -a "${KCFG}" "${BUNDLE_STAGE}/"; fi
if [[ -f "${DEV_OUT}/kernel/check-config.txt" ]]; then
  cp -a "${DEV_OUT}/kernel/check-config.txt" "${BUNDLE_STAGE}/"
  cp -a "${DEV_OUT}/kernel/check-config.txt" "${LOG_DIR}/"
fi
if [[ -f "${DEV_OUT}/boot/bootimg-headers.txt" ]]; then
  cp -a "${DEV_OUT}/boot/bootimg-headers.txt" "${LOG_DIR}/"
fi

(cd "${BUNDLE_STAGE}" && sha256sum * > SHA256SUMS.txt)
tar --zstd -cf "${BUILD_OUT}/headless-phone-boot.tar.zst" -C "${BUNDLE_STAGE}" .

BOOT_SZ="$(stat -c%s "${DEV_OUT}/boot/boot.img")"
VBOOT_SZ="$(stat -c%s "${DEV_OUT}/boot/vendor_boot.img")"
DTBO_SZ="$(stat -c%s "${DEV_OUT}/boot/dtbo.img")"
BUNDLE_SZ="$(stat -c%s "${BUILD_OUT}/headless-phone-boot.tar.zst")"

# shellcheck source=/dev/null
source "${DEV_OUT}/kernel/build-info.txt"

cat > "${CI_OUT}/summary.md" <<EOF
Built **headless-phone** Phase 1 matched boot set for \`${DEVICE}\` (\`${MODE}\`, \`shell=${SHELL_MODE}\`, \`lto=${LTO_MODE}\`).

- Kernel source: \`kernel_pixel_6.1@${KERNEL_PIXEL_SHA:0:12}\` + \`kernel_common-6.1@${KERNEL_COMMON_SHA:0:12}\`
- Signed modules: \`${MODULE_COUNT}\` (signature verified on every \`.ko\`)
- Peak scratch footprint: \`${SCRATCH_MIB:-0} MiB\`
- Kconfig audit: ${KCFG_STATUS}
- Artifact: \`headless-phone-boot.tar.zst\` (${BUNDLE_SZ} bytes)
EOF

cat > "${CI_OUT}/tests.md" <<EOF
| Check | Result | Details |
|---|---|---|
| Static & unit checks | PASS | \`bash -n\`, \`sh -n\`, \`py_compile\`, \`merge_fragment\` |
| Kleaf kernel build (\`${KLEAF_TARGET}\`) | PASS | ${MODULE_COUNT} signed \`.ko\` modules, ${SCRATCH_MIB:-0} MiB scratch |
| Header v4 boot images | PASS | \`boot.img\` ${BOOT_SZ} B, \`vendor_boot.img\` ${VBOOT_SZ} B, \`dtbo.img\` ${DTBO_SZ} B |
| Fragment Kconfig audit | ${KCFG_STATUS} | Exact match on all \`kernel/headless.fragment\` symbols |
EOF

echo "=== CI run complete ==="
cat "${CI_OUT}/summary.md"
