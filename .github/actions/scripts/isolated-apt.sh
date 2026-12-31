#!/usr/bin/env bash
# Shared isolated temporary apt-get sandbox, staged APT policy verifier, and ephemeral GPG key helper.
set -euo pipefail

cmd="${1:-}"; shift || true

init_sandbox() {
  local root="$1" arch="" with_prefs="false"; shift
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --arch) arch="$2"; shift 2 ;;
      --with-preferences) with_prefs="true"; shift ;;
      *) echo "ERROR: unknown init argument: $1" >&2; exit 2 ;;
    esac
  done
  mkdir -p "${root}"/{etc/apt/{apt.conf.d,keyrings,preferences.d,sources.list.d},state/lists/partial,cache/archives/partial,log}
  : > "${root}/etc/apt/apt.conf"; : > "${root}/status"
  {
    [[ -z "${arch}" ]] || printf 'APT::Architecture "%s";\nAPT::Architectures { "%s"; };\n' "${arch}" "${arch}"
    cat <<EOF
Acquire::Retries "3";
Acquire::Languages "none";
Dir::Etc "${root}/etc/apt";
Dir::Etc::main "${root}/etc/apt/apt.conf";
Dir::Etc::parts "${root}/etc/apt/apt.conf.d";
Dir::Etc::sourcelist "/dev/null";
Dir::Etc::sourceparts "${root}/etc/apt/sources.list.d";
Dir::State "${root}/state";
Dir::State::status "${root}/status";
Dir::Cache "${root}/cache";
Dir::Log "${root}/log";
EOF
    [[ "${with_prefs}" != "true" ]] || printf 'Dir::Etc::preferences "/dev/null";\nDir::Etc::preferencesparts "%s/etc/apt/preferences.d";\n' "${root}"
  } > "${root}/apt.conf"
}

verify_repo() {
  local repo_dir="" pub_key="" btop_ver="" renew_probe="false" no_pin_pkg="" check_pkgs=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --repo-dir) repo_dir="$2"; shift 2 ;;
      --pub-key) pub_key="$2"; shift 2 ;;
      --btop-version) btop_ver="$2"; shift 2 ;;
      --renew-probe) renew_probe="true"; shift ;;
      --check-pkg) check_pkgs+=("$2"); shift 2 ;;
      --check-no-pin-leak) no_pin_pkg="$2"; shift 2 ;;
      *) echo "ERROR: unknown verify-repo argument: $1" >&2; exit 2 ;;
    esac
  done
  [[ -d "${repo_dir}" && -f "${pub_key}" ]]
  local test_apt; test_apt="$(mktemp -d /tmp/apt-verify-sandbox-XXXXXX)"
  trap 'rm -rf "${test_apt}"' RETURN
  init_sandbox "${test_apt}" --arch arm64 --with-preferences
  install -m 0644 "${pub_key}" "${test_apt}/etc/apt/keyrings/headless-phone.asc"
  cp "${PWD}/rootfs/overlay/etc/headless-phone/apt/90-headless-phone" "${test_apt}/etc/apt/preferences.d/90-headless-phone"
  cat > "${test_apt}/etc/apt/sources.list.d/repos.sources" <<EOF
Types: deb
URIs: https://deb.debian.org/debian
Suites: trixie
Components: main
Architectures: arm64
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb
URIs: file://${repo_dir}
Suites: trixie
Components: main
Architectures: arm64
Signed-By: ${test_apt}/etc/apt/keyrings/headless-phone.asc
EOF

  APT_CONFIG="${test_apt}/apt.conf" apt-get update -qq
  local policy verify_ver="${btop_ver}"
  policy="$(APT_CONFIG="${test_apt}/apt.conf" apt-cache policy btop)"
  echo "${policy}"
  if [[ "${renew_probe}" == "true" ]]; then
    verify_ver="$(awk '/^Package: btop$/{in_b=1; next} /^$/{in_b=0} in_b && /^Version: /{print $2}' \
      "${repo_dir}/dists/trixie/main/binary-arm64/Packages" | sort -V | tail -n 1)"
  fi
  test -n "${verify_ver}"
  grep -Fq "Candidate: ${verify_ver}" <<<"${policy}"
  grep -Fq "${verify_ver} 900" <<<"${policy}"
  grep -Fq "file:${repo_dir}" <<<"${policy}"

  local spec p_pol
  for spec in "${check_pkgs[@]}"; do
    p_pol="$(APT_CONFIG="${test_apt}/apt.conf" apt-cache policy "${spec%%=*}")"
    echo "${p_pol}"
    grep -Fq "Candidate: ${spec#*=}" <<<"${p_pol}"
  done
  if [[ -n "${no_pin_pkg}" ]]; then
    local other_pol; other_pol="$(APT_CONFIG="${test_apt}/apt.conf" apt-cache policy "${no_pin_pkg}")"
    grep -Eq "^[[:space:]]+500 https://deb\.debian\.org/debian" <<<"${other_pol}"
    if grep -Eq '[[:space:]]900$' <<<"${other_pol}"; then
      echo "ERROR: APT pin leaked to unrelated package ${no_pin_pkg}" >&2; exit 1
    fi
  fi
}

gen_ephemeral_gpg() {
  local gpg_dir="$1" pub_key_out="$2" real_name="$3" email="$4"
  mkdir -p "${gpg_dir}"; chmod 0700 "${gpg_dir}"
  gpg --homedir "${gpg_dir}" --batch --gen-key >/dev/null 2>&1 <<BATCH
%no-protection
Key-Type: RSA
Key-Length: 2048
Key-Usage: sign
Name-Real: ${real_name}
Name-Email: ${email}
Expire-Date: 0
%commit
BATCH
  local fpr; fpr="$(gpg --homedir "${gpg_dir}" --list-secret-keys --with-colons | awk -F: '$1 == "fpr" {print $10; exit}')"
  test -n "${fpr}"
  gpg --homedir "${gpg_dir}" --batch --armor --export "${fpr}" > "${pub_key_out}"
  printf '%s\n' "${fpr}"
}

case "${cmd}" in
  init) init_sandbox "$@" ;;
  verify-repo) verify_repo "$@" ;;
  gen-ephemeral-gpg) gen_ephemeral_gpg "$@" ;;
  *) echo "Usage: $0 {init|verify-repo|gen-ephemeral-gpg} ..." >&2; exit 2 ;;
esac
