#!/usr/bin/env bash
# Build the headless-phone Debian arm64 btop .deb package reproducibly from
# SHA-256-verified upstream btop sources + packages/btop/src/btop_pixel.hpp +
# packages/btop/patches/.
#
# Supports both native aarch64 builds (e.g. ubuntu-24.04-arm CI or Debian trixie arm64)
# and x86_64 -> aarch64 cross-compilation (when aarch64-linux-gnu-g++[-14] is installed).
#
# Usage:
#   packages/btop/build-deb.sh [out_dir]
#
# Environment variables:
#   CXX             Explicit C++23 compiler targeting aarch64 (default: auto-detect GCC 14+)
#   TARBALL_CACHE   Optional directory to cache the verified upstream tarball
#   JOBS            Parallel make jobs (default: nproc)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PKG_DIR="${REPO_ROOT}/packages/btop"
OUT_DIR="${1:-${REPO_ROOT}/out/packages/btop}"

# shellcheck source=/dev/null
source "${PKG_DIR}/VERSIONS.env"

export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-${BTOP_SOURCE_DATE_EPOCH}}"
export TZ="UTC"
export LC_ALL="C"

HOST_ARCH="$(uname -m)"
JOBS="${JOBS:-$(nproc 2>/dev/null || echo 4)}"

# Pick an aarch64 C++23 compiler (btop v1.4.8 requires GCC 14+ for std::ranges::to).
pick_cxx() {
  if [[ -n "${CXX:-}" ]]; then
    echo "${CXX}"
    return 0
  fi
  local candidates=()
  if [[ "${HOST_ARCH}" == "aarch64" || "${HOST_ARCH}" == "arm64" ]]; then
    candidates=(g++-14 g++-15 g++)
  else
    candidates=(aarch64-linux-gnu-g++-14 aarch64-linux-gnu-g++-15 aarch64-linux-gnu-g++)
  fi
  local c ver_major
  for c in "${candidates[@]}"; do
    if command -v "${c}" >/dev/null 2>&1; then
      ver_major="$("${c}" -dumpversion | cut -d. -f1)"
      if [[ "${ver_major}" =~ ^[0-9]+$ && "${ver_major}" -ge 14 ]]; then
        echo "${c}"
        return 0
      fi
    fi
  done
  echo "ERROR: could not find an aarch64 GCC 14+ C++23 compiler (checked: ${candidates[*]})." >&2
  echo "Install g++-14 (on arm64) or g++-14-aarch64-linux-gnu (on x86_64), or set CXX." >&2
  exit 1
}

CXX_BIN="$(pick_cxx)"
CXX_TRIPLE="$("${CXX_BIN}" -dumpmachine)"
if [[ "${CXX_TRIPLE}" != aarch64-* && "${CXX_TRIPLE}" != arm64-* ]]; then
  echo "ERROR: compiler '${CXX_BIN}' targets '${CXX_TRIPLE}', expected aarch64-*" >&2
  exit 1
fi
echo "=== Building btop ${BTOP_DEB_VERSION} (arm64) with ${CXX_BIN} (${CXX_TRIPLE}), SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH} ==="

WORK_DIR="$(mktemp -d /tmp/headless-btop-build-XXXXXX)"
trap 'rm -rf "${WORK_DIR}"' EXIT

TARBALL_NAME="btop-${BTOP_UPSTREAM_VERSION}.tar.gz"
if [[ -n "${TARBALL_CACHE:-}" ]]; then
  mkdir -p "${TARBALL_CACHE}"
  TARBALL_PATH="${TARBALL_CACHE}/${TARBALL_NAME}"
else
  TARBALL_PATH="${WORK_DIR}/${TARBALL_NAME}"
fi

if [[ ! -f "${TARBALL_PATH}" ]]; then
  echo "Downloading ${BTOP_UPSTREAM_TARBALL_URL}..."
  curl -fsSL --retry 3 "${BTOP_UPSTREAM_TARBALL_URL}" -o "${TARBALL_PATH}.tmp"
  mv -f "${TARBALL_PATH}.tmp" "${TARBALL_PATH}"
fi

GOT_SHA="$(sha256sum "${TARBALL_PATH}" | awk '{print $1}')"
if [[ "${GOT_SHA}" != "${BTOP_UPSTREAM_TARBALL_SHA256}" ]]; then
  echo "ERROR: upstream btop tarball SHA-256 mismatch!" >&2
  echo "  got : ${GOT_SHA}" >&2
  echo "  want: ${BTOP_UPSTREAM_TARBALL_SHA256}" >&2
  exit 1
fi
echo "Verified upstream tarball SHA-256: ${GOT_SHA}"

tar -xzf "${TARBALL_PATH}" -C "${WORK_DIR}"
SRC_DIR="${WORK_DIR}/btop-${BTOP_UPSTREAM_VERSION}"
if [[ ! -d "${SRC_DIR}" ]]; then
  echo "ERROR: expected source directory ${SRC_DIR} after extraction" >&2
  exit 1
fi

# Install Pixel hardware telemetry header and apply patches strictly with zero fuzz.
install -m 0644 "${PKG_DIR}/src/btop_pixel.hpp" "${SRC_DIR}/src/linux/btop_pixel.hpp"

shopt -s nullglob
PATCHES=("${PKG_DIR}/patches/"*.patch)
shopt -u nullglob
if [[ "${#PATCHES[@]}" -eq 0 ]]; then
  echo "ERROR: no patches found under ${PKG_DIR}/patches/" >&2
  exit 1
fi
for p in "${PATCHES[@]}"; do
  echo "Applying patch: $(basename "${p}")"
  patch -d "${SRC_DIR}" -p1 --fuzz=0 --batch --forward < "${p}"
done

# Compile arm64 btop reproducibly with GPU_SUPPORT=true.
echo "Compiling btop (jobs=${JOBS})..."
make -C "${SRC_DIR}" -j"${JOBS}" \
  PLATFORM=Linux \
  ARCH=aarch64 \
  CXX="${CXX_BIN}" \
  GPU_SUPPORT=true \
  INTEL_GPU_SUPPORT=false \
  STATIC=false \
  STRIP=true \
  LTO="" \
  ADDFLAGS="-ffile-prefix-map=${WORK_DIR}=/build -Wl,--build-id=none"

BTOP_BIN="${SRC_DIR}/bin/btop"
if [[ ! -x "${BTOP_BIN}" ]]; then
  echo "ERROR: built binary missing at ${BTOP_BIN}" >&2
  exit 1
fi

# Verify ELF architecture and inspect dynamic dependencies / symbol version floors.
BIN_FILE_INFO="$(file "${BTOP_BIN}")"
echo "Built binary: ${BIN_FILE_INFO}"
grep -q "ARM aarch64" <<<"${BIN_FILE_INFO}"

READELF_BIN=""
if command -v readelf >/dev/null 2>&1; then
  READELF_BIN="readelf"
elif command -v aarch64-linux-gnu-readelf >/dev/null 2>&1; then
  READELF_BIN="aarch64-linux-gnu-readelf"
else
  echo "ERROR: readelf not found (install binutils)" >&2
  exit 1
fi

echo "--- Dynamic dependencies ---"
"${READELF_BIN}" -d "${BTOP_BIN}" | grep '(NEEDED)' || true

# Compute accurate Debian runtime Depends from actual ELF symbol versions (and dpkg-shlibdeps on native arm64).
SHLIB_DEPS=""
if [[ "${HOST_ARCH}" == "aarch64" || "${HOST_ARCH}" == "arm64" ]] && command -v dpkg-shlibdeps >/dev/null 2>&1; then
  SHLIB_WORK="${WORK_DIR}/shlibs"
  mkdir -p "${SHLIB_WORK}/debian"
  cat > "${SHLIB_WORK}/debian/control" <<'EOF'
Source: btop
Section: utils
Priority: optional
Maintainer: headless-phone <apt@headless-phone.funnyhat.club>

Package: btop
Architecture: arm64
Description: btop
EOF
  (cd "${SHLIB_WORK}" && dpkg-shlibdeps -O "${BTOP_BIN}" > shlibs.out) || true
  if [[ -s "${SHLIB_WORK}/shlibs.out" ]]; then
    SHLIB_DEPS="$(sed -n 's/^shlibs:Depends=//p' "${SHLIB_WORK}/shlibs.out" | head -n 1)"
  fi
fi

DEPENDS_LINE="$(python3 - "${READELF_BIN}" "${BTOP_BIN}" "${SHLIB_DEPS}" <<'PY'
import re, subprocess, sys

readelf_bin, bin_path, shlib_deps = sys.argv[1], sys.argv[2], sys.argv[3]
ver_out = subprocess.check_output([readelf_bin, "-V", bin_path], text=True, stderr=subprocess.DEVNULL)

def parse_ver_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))

# Official GCC libstdc++ ABI version -> minimum Debian libstdc++6 version mapping
GLIBCXX_MAP = {
    (3, 4, 29): "11",
    (3, 4, 30): "12",
    (3, 4, 31): "13.1",
    (3, 4, 32): "13.2",
    (3, 4, 33): "14",
    (3, 4, 34): "15",
}

max_glibc = (2, 34)
for m in re.finditer(r"GLIBC_(\d+\.\d+(?:\.\d+)?)", ver_out):
    t = parse_ver_tuple(m.group(1))
    if t > max_glibc:
        max_glibc = t

max_glibcxx = (3, 4, 31)
for m in re.finditer(r"GLIBCXX_(\d+\.\d+\.\d+)", ver_out):
    t = parse_ver_tuple(m.group(1))
    if t > max_glibcxx:
        max_glibcxx = t

min_libstdcxx = GLIBCXX_MAP.get(max_glibcxx)
if min_libstdcxx is None:
    if max_glibcxx > (3, 4, 34):
        raise SystemExit(f"ERROR: unmapped newer GLIBCXX version {max_glibcxx}; update GLIBCXX_MAP in build-deb.sh")
    min_libstdcxx = "13.2"

min_glibc_str = ".".join(str(x) for x in max_glibc)
floors = {
    "libc6": min_glibc_str,
    "libgcc-s1": "3.0",
    "libstdc++6": min_libstdcxx,
}

# Merge with dpkg-shlibdeps output when available, keeping the stricter version floor for each package.
deps: dict[str, str] = {}
if shlib_deps.strip():
    for item in shlib_deps.split(","):
        item = item.strip()
        if not item:
            continue
        m = re.match(r"^([a-z0-9+.-]+)\s*\(>=\s*([^)]+)\)$", item)
        if m:
            deps[m.group(1)] = m.group(2).strip()
        else:
            deps[item] = ""

for pkg, floor_ver in floors.items():
    cur = deps.get(pkg)
    if cur is None or not cur:
        deps[pkg] = floor_ver
    else:
        if parse_ver_tuple(floor_ver) > parse_ver_tuple(cur):
            deps[pkg] = floor_ver

rendered = []
for pkg in sorted(deps):
    v = deps[pkg]
    rendered.append(f"{pkg} (>= {v})" if v else pkg)
print(", ".join(rendered))
PY
)"
echo "Computed Depends: ${DEPENDS_LINE}"

# Assemble Debian arm64 package tree.
DEB_ROOT="${WORK_DIR}/pkg"
install -d -m 0755 \
  "${DEB_ROOT}/DEBIAN" \
  "${DEB_ROOT}/usr/bin" \
  "${DEB_ROOT}/usr/share/btop/themes" \
  "${DEB_ROOT}/usr/share/applications" \
  "${DEB_ROOT}/usr/share/doc/btop"

install -m 0755 "${BTOP_BIN}" "${DEB_ROOT}/usr/bin/btop"
install -m 0644 "${SRC_DIR}/themes/"*.theme "${DEB_ROOT}/usr/share/btop/themes/"
install -m 0644 "${SRC_DIR}/btop.desktop" "${DEB_ROOT}/usr/share/applications/btop.desktop"
install -m 0644 "${SRC_DIR}/README.md" "${DEB_ROOT}/usr/share/doc/btop/README.md"

# Generate strictly DEP-5 compliant /usr/share/doc/btop/copyright (including bundled {fmt} MIT attribution).
python3 - "${SRC_DIR}/LICENSE" "${DEB_ROOT}/usr/share/doc/btop/copyright" "${BTOP_UPSTREAM_TAG}" "${BTOP_UPSTREAM_COMMIT}" <<'PY'
import pathlib, sys

license_text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").strip("\r\n").splitlines()
out_path = pathlib.Path(sys.argv[2])
tag, commit = sys.argv[3], sys.argv[4]

def dep5_body(lines: list[str]) -> str:
    return "\n".join((" " + ln if ln.strip() else " .") for ln in lines)

fmt_mit = [
    "Permission is hereby granted, free of charge, to any person obtaining a copy",
    "of this software and associated documentation files (the \"Software\"), to deal",
    "in the Software without restriction, including without limitation the rights",
    "to use, copy, modify, merge, publish, distribute, sublicense, and/or sell",
    "copies of the Software, and to permit persons to whom the Software is",
    "furnished to do so, subject to the following conditions:",
    "",
    "The above copyright notice and this permission notice shall be included in",
    "all copies or substantial portions of the Software.",
    "",
    "THE SOFTWARE IS PROVIDED \"AS IS\", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR",
    "IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,",
    "FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE",
    "AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER",
    "LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,",
    "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE",
    "SOFTWARE.",
]

doc = f"""Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: btop
Upstream-Contact: Aristocratos <jakob@qvantnet.com>
Source: https://github.com/aristocratos/btop (tag {tag}, commit {commit})
Comment: Patched by headless-phone (https://github.com/dbech/headless-phone) with
 ARM64 smartphone hardware telemetry support (Device-Tree SoC detection, USB-PD
 battery reporting, Google Tensor Mali GPU, Edge TPU, ODPM power rails, and
 cluster thermal zones).

Files: *
Copyright: 2021-2026 Aristocratos <jakob@qvantnet.com>
License: Apache-2.0

Files: include/fmt/*
Copyright: 2012-present Victor Zverovich and {{fmt}} contributors
License: MIT

Files: src/linux/btop_pixel.hpp
Copyright: 2026 headless-phone contributors
License: Apache-2.0

License: Apache-2.0
 On Debian systems, the complete text of the Apache License, Version 2.0
 can be found in /usr/share/common-licenses/Apache-2.0.
 .
{dep5_body(license_text)}

License: MIT
{dep5_body(fmt_mit)}
"""
out_path.write_text(doc, encoding="utf-8", newline="\n")
PY
chmod 0644 "${DEB_ROOT}/usr/share/doc/btop/copyright"

# Compute filesystem-independent Installed-Size (in KiB) and DEBIAN/md5sums.
INSTALLED_KB="$(du -sk --apparent-size --exclude=DEBIAN "${DEB_ROOT}" | awk '{print $1}')"
(
  cd "${DEB_ROOT}"
  find usr -type f -printf '%p\0' | LC_ALL=C sort -z | xargs -0 md5sum > DEBIAN/md5sums
)
chmod 0644 "${DEB_ROOT}/DEBIAN/md5sums"

cat > "${DEB_ROOT}/DEBIAN/control" <<EOF
Package: btop
Source: btop
Version: ${BTOP_DEB_VERSION}
Architecture: arm64
Maintainer: headless-phone <apt@headless-phone.funnyhat.club>
Installed-Size: ${INSTALLED_KB}
Depends: ${DEPENDS_LINE}
Section: utils
Priority: optional
Homepage: https://github.com/dbech/headless-phone
Description: Modern and colorful command line resource monitor (headless-phone)
 Resource monitor that shows usage and stats for processor, memory, disks,
 network, and processes.
 .
 Packaged by headless-phone from upstream btop ${BTOP_UPSTREAM_VERSION} with
 GPU_SUPPORT enabled on arm64 and smartphone hardware telemetry: Device-Tree
 SoC identification (Google Tensor & Qualcomm Snapdragon), USB-PD battery
 reporting, and native Google Tensor / Pixel accelerators (ARM Mali GPU,
 Tensor Edge TPU, S2MPG10/S2MPG11 ODPM power rails, and cluster thermals).
EOF
chmod 0644 "${DEB_ROOT}/DEBIAN/control"

# Clamp all timestamps to SOURCE_DATE_EPOCH for reproducible .deb archives.
find "${DEB_ROOT}" -exec touch -h -d "@${SOURCE_DATE_EPOCH}" {} +

mkdir -p "${OUT_DIR}"
DEB_NAME="btop_${BTOP_DEB_VERSION}_arm64.deb"
DEB_PATH="${OUT_DIR}/${DEB_NAME}"
dpkg-deb --root-owner-group --uniform-compression --build "${DEB_ROOT}" "${DEB_PATH}"

(
  cd "${OUT_DIR}"
  LC_ALL=C sha256sum "${DEB_NAME}" > SHA256SUMS.txt
)

echo "=== Package built successfully ==="
dpkg-deb --info "${DEB_PATH}"
ls -lh "${DEB_PATH}"
cat "${OUT_DIR}/SHA256SUMS.txt"
