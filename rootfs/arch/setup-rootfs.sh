#!/usr/bin/env bash
# Run only in the temporary ALARM chroot. The login password arrives on stdin.
set -euo pipefail
umask 022
user="$1" kver="$2" docker="$3" jobs="$4" topology="$5" label="$8"
read -ra extra_services <<< "$6"
read -ra disabled <<< "$7"
IFS= read -r password
cd /build
shopt -s nullglob
read_list() {
  sed -E 's/#.*//; s/[[:space:]]+$//; /^[[:space:]]*$/d' "$1"
}
mapfile -t packages < <(read_list packages.txt)
if [[ "$docker" == 1 ]]; then packages+=(docker docker-buildx docker-compose); fi
# CheckSpace and the download sandbox cannot inspect a chroot's mount layout.
# Use a temporary configuration and keep package signature checks intact.
sed 's/^CheckSpace/#CheckSpace/' /etc/pacman.conf > pacman.conf
# Live restart hooks require a running systemd manager.
mkdir hooks
ln -s /dev/null hooks/10-openssh-mark-sshd-for-restart.hook
ln -s /dev/null hooks/36-systemd-modules-load.hook
pac() { pacman --hookdir /build/hooks --config /build/pacman.conf --noconfirm --disable-sandbox "$@"; }
pacman-key --init
pacman-key --populate archlinuxarm
# The ALARM tarball ships a generic kernel and a large firmware metapackage.
# Keep only the device's firmware selection and the boot build's module tree.
for pkg in linux-aarch64 linux-firmware; do
  if pacman -Qq "$pkg" >/dev/null 2>&1; then pac -Rns "$pkg"; fi
done
# Retain the upstream GeoIP server as a fallback.
sed -i '1iServer = https://mirrors.dotsrc.org/archlinuxarm/$arch/$repo' /etc/pacman.d/mirrorlist
pac -Syu --needed "${packages[@]}"

recipes=(packages/*/PKGBUILD)
build_deps=()
if (( ${#recipes[@]} )); then build_deps+=(base-devel git meson); fi
if [[ -n "$topology" ]]; then build_deps+=(m4); fi
if (( ${#build_deps[@]} )); then
  pacman -Qq > before-build.txt
  pac -S --needed --asdeps "${build_deps[@]}"
fi
if (( ${#recipes[@]} )); then
  useradd -r -m -d /build/home builder
  mkdir sources
  for recipe in "${recipes[@]}"; do
    dir="${recipe%/*}"
    chown -R builder: "$dir"
    (
      cd "$dir"
      # makepkg verifies each local checksum and checks declared dependencies.
      runuser -u builder -- env MAKEFLAGS="-j$jobs" makepkg --noconfirm
      pac -U ./*.pkg.tar.*
      runuser -u builder -- makepkg --allsource
      cp ./*.src.tar.* /build/sources/
    )
  done
  userdel builder
fi
if [[ -n "$topology" ]]; then
  m4 -I audioreach-topology topology.m4 > topology.conf
  dest="/usr/lib/firmware/$topology"
  install -d "${dest%/*}"
  alsatplg -c topology.conf -o "$dest"
  test -s "$dest"
  chmod 644 "$dest"
  mkdir -p sources
  tar --exclude=.git -caf sources/audioreach-topology.tar.zst topology.m4 audioreach-topology
fi
if (( ${#build_deps[@]} )); then
  # -tt also lists base-devel, which is an optional dependency of pacman. Keep
  # what was there before the build.
  mapfile -t orphans < <(pacman -Qdttq | grep -vxFf before-build.txt)
  if (( ${#orphans[@]} )); then pac -Rns "${orphans[@]}"; fi
fi

tar -C overlay --owner=0 --group=0 -cf - . | tar -C / --keep-directory-symlink -xf -
chmod 755 /usr/local/{bin,sbin}/*
chmod 644 /usr/local/lib/headless_*.py
# Pixel workers and shims, with the modes that the OTA bundle records for them.
for dir in /usr/local/lib/headless-*/; do find "$dir" -type f -exec chmod 755 {} +; done
/usr/local/sbin/pacman-repo-sync --root / --no-keyring
install -d -m700 /etc/NetworkManager/system-connections /var/lib/cloud/seed/nocloud
depmod "$kver"
systemd-sysusers
printf 'LABEL=%s / ext4 rw,noatime 0 1\n' "$label" > /etc/fstab
echo headless-phone > /etc/hostname
printf '127.0.0.1 localhost\n::1 localhost\n127.0.1.1 headless-phone\n' > /etc/hosts
sed -i 's/^hosts:.*/hosts: mymachines mdns_minimal [NOTFOUND=return] resolve [!UNAVAIL=return] files myhostname dns/' /etc/nsswitch.conf
ln -sf /usr/share/zoneinfo/UTC /etc/localtime
sed -i 's/^#en_US.UTF-8/en_US.UTF-8/' /etc/locale.gen
locale-gen
echo LANG=en_US.UTF-8 > /etc/locale.conf

passwd -l root
if id alarm &>/dev/null; then userdel -r alarm; fi
groups=(wheel dialout plugdev kvm audio video render input)
if [[ "$docker" == 1 ]]; then groups+=(docker); fi
for group in "${groups[@]}"; do getent group "$group" >/dev/null || groupadd -r "$group"; done
useradd -m -U -s /bin/bash -G "$(IFS=,; echo "${groups[*]}")" "$user"
printf '%s:%s\n' "$user" "$password" | chpasswd
unset password
printf '%s ALL=(ALL:ALL) NOPASSWD:ALL\n' "$user" > /etc/sudoers.d/90-headless-phone
chmod 440 /etc/sudoers.d/90-headless-phone
# Route top-level ssh_authorized_keys to the existing operator account.
printf 'system_info:\n  default_user:\n    name: "%s"\n    lock_passwd: false\n' "$user" \
  > /etc/cloud/cloud.cfg.d/91-factory-user.cfg

systemctl disable systemd-networkd.service systemd-networkd.socket systemd-networkd-wait-online.service
systemctl mask systemd-backlight@.service
services=(
  NetworkManager.service systemd-resolved.service systemd-timesyncd.service sshd.service
  avahi-daemon.service bluetooth.service cloud-init-local.service cloud-config.service
  cloud-final.service pacman-init.service pacman-repo-sync.service firstboot-setup.service
  mount-vendor.service mark-boot-ok.service usb-role.service charge-limit.service
  brownout-guard.service serial-getty@ttyGS0.service
)
if [[ -f /usr/lib/systemd/system/cloud-init-main.service ]]; then
  services+=(cloud-init-main.service)
elif [[ -f /usr/lib/systemd/system/cloud-init.service ]]; then
  services+=(cloud-init.service)
else
  echo "Missing cloud-init main unit" >&2
  exit 1
fi
if [[ -f /usr/lib/systemd/system/cloud-init-network.service ]]; then services+=(cloud-init-network.service); fi
if [[ "$docker" == 1 ]]; then services+=(containerd.service docker.service); fi
if [[ -f services.txt ]]; then
  mapfile -t listed < <(read_list services.txt)
  services+=("${listed[@]}")
fi
systemctl enable "${services[@]}" "${extra_services[@]}"
for unit in "${disabled[@]}"; do
  if systemctl is-enabled --quiet "$unit"; then systemctl disable "$unit"; fi
done
systemctl set-default multi-user.target
ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf

# Use pacman for the installed set and libalpm's local metadata for machine
# readable build timestamps and licenses, without parsing localized -Qi text.
pacman -Q > installed.txt
python3 - <<'PY' > pacman-manifest.tsv
from pathlib import Path

print("name\tversion\tlicenses\turl\tpkgbase\tbuilddate")
for line in Path("installed.txt").read_text().splitlines():
    name, version = line.split()
    desc = Path("/var/lib/pacman/local") / f"{name}-{version}" / "desc"
    fields = {}
    for block in desc.read_text().strip().split("\n\n"):
        key, *values = block.splitlines()
        fields[key.strip("%")] = " ".join(values)
    print(name, version, fields.get("LICENSE", ""), fields.get("URL", ""),
          fields.get("BASE", name), fields["BUILDDATE"], sep="\t")
PY
gpgconf --homedir /etc/pacman.d/gnupg --kill all
rm -rf /var/log/pacman.log /root/.cache /etc/pacman.d/gnupg /etc/ssh/ssh_host_*
: > /etc/machine-id
