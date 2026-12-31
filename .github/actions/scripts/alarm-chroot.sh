#!/usr/bin/env bash
# Shared Arch Linux ARM tarball GPG fetch (pinned fingerprint) and unshare bind-mount chroot runner.
set -euo pipefail

ALARM_PINNED_FPR="68B3537F39A313B3E574D06777193F152BDBE6A6"
cmd="${1:-}"; shift || true

case "${cmd}" in
  fetch)
    cache_dir="$1"; force="${2:-}"
    alarm_key="${PWD}/rootfs/arch/keys/alarm-builder.asc"
    gpg_tmp="$(mktemp -d /tmp/alarm-gpg-verify-XXXXXX)"; trap 'rm -rf "${gpg_tmp}"' EXIT; chmod 0700 "${gpg_tmp}"
    key_colons="$(gpg --homedir "${gpg_tmp}" --batch --with-colons --show-keys "${alarm_key}")"
    pub_count="$(awk -F: '/^pub:/{n++} END{print n+0}' <<<"${key_colons}")"
    alarm_fpr="$(awk -F: '/^pub:/{p=1} /^fpr:/ && p {print $10; p=0}' <<<"${key_colons}")"
    if [[ "${pub_count}" != "1" || "${alarm_fpr}" != "${ALARM_PINNED_FPR}" ]]; then
      echo "ERROR: unexpected ALARM signing key (count=${pub_count}, fpr=${alarm_fpr})" >&2; exit 1
    fi
    mkdir -p "${cache_dir}"
    alarm_tar="${cache_dir}/ArchLinuxARM-aarch64-latest.tar.gz" alarm_sig="${cache_dir}/ArchLinuxARM-aarch64-latest.tar.gz.sig"
    if [[ "${force}" == "--force" || ! -f "${alarm_tar}" || ! -f "${alarm_sig}" ]]; then
      alarm_url="${ALARM_URL:-https://mirrors.dotsrc.org/archlinuxarm/os/ArchLinuxARM-aarch64-latest.tar.gz}"
      curl -fsSL --retry 3 -o "${alarm_sig}.tmp" "${alarm_url}.sig"
      curl -fsSL --retry 3 -o "${alarm_tar}.tmp" "${alarm_url}"
      mv -f "${alarm_sig}.tmp" "${alarm_sig}"; mv -f "${alarm_tar}.tmp" "${alarm_tar}"
    fi
    gpg --batch --dearmor < "${alarm_key}" > "${gpg_tmp}/alarm.gpg"
    gpgv --keyring "${gpg_tmp}/alarm.gpg" "${alarm_sig}" "${alarm_tar}"
    ;;
  chroot)
    root_dir="$1"; shift
    sudo unshare --mount --pid --fork --kill-child bash -euo pipefail -c '
      root="$1"; shift
      mount -t proc proc "$root/proc"
      mount -t tmpfs -o mode=0755 tmpfs "$root/dev"
      for dev in null zero random urandom tty full; do touch "$root/dev/$dev"; mount --bind "/dev/$dev" "$root/dev/$dev"; done
      mkdir -p "$root/dev/pts" "$root/dev/shm"
      mount -t devpts -o newinstance,ptmxmode=0666,mode=0620 devpts "$root/dev/pts"
      mount -t tmpfs tmpfs "$root/dev/shm"
      ln -s pts/ptmx "$root/dev/ptmx"; ln -s /proc/self/fd "$root/dev/fd"
      ln -s /proc/self/fd/0 "$root/dev/stdin"; ln -s /proc/self/fd/1 "$root/dev/stdout"; ln -s /proc/self/fd/2 "$root/dev/stderr"
      mount -t tmpfs tmpfs "$root/tmp"; mount -t tmpfs tmpfs "$root/run"
      exec chroot "$root" /usr/bin/env -i HOME=/root PATH=/usr/local/sbin:/usr/local/bin:/usr/bin TERM=dumb LANG=C.UTF-8 "$@"
    ' _ "${root_dir}" "$@"
    ;;
  *) echo "Usage: $0 {fetch <cache_dir> [--force]|chroot <root_dir> <cmd...>}" >&2; exit 2 ;;
esac
