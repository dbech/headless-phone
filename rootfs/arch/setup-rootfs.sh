#!/usr/bin/env bash
# Run only in the temporary ALARM chroot. The login password arrives on stdin.
set -euo pipefail
umask 022
user="$1" kver="$2" docker="$3" jobs="$4" topology="$5" device="$6" label="$8"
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
mkdir -p hooks built-pkgs
ln -s /dev/null hooks/10-openssh-mark-sshd-for-restart.hook
ln -s /dev/null hooks/36-systemd-modules-load.hook
pac() { pacman --hookdir /build/hooks --config /build/pacman.conf --noconfirm --disable-sandbox "$@"; }
pacman-key --init
pacman-key --populate archlinuxarm
# The ALARM tarball ships a generic kernel and a large firmware metapackage.
# Keep only the device's firmware selection and our versioned kernel package.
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
  mkdir -p sources
  for recipe in "${recipes[@]}"; do
    dir="${recipe%/*}"
    chown -R builder: "$dir"
    (
      cd "$dir"
      # makepkg verifies each local checksum and checks declared dependencies.
      runuser -u builder -- env MAKEFLAGS="-j$jobs" makepkg --noconfirm
      pac -U ./*.pkg.tar.*
      for built in ./headless-btop-*.pkg.tar.*; do
        cp -a "$built" /build/built-pkgs/
      done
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

prebuilt_btop=(prebuilt-btop/*.pkg.tar.*)
if (( ${#prebuilt_btop[@]} )); then
  pac -U "${prebuilt_btop[@]}"
  cp -a "${prebuilt_btop[@]}" /build/built-pkgs/
fi

# Install image-identity files (not owned by any package so upgrades preserve them).
install -d -m 0755 /etc/headless-phone
install -m 0644 /build/identity/distro /etc/headless-phone/distro
install -m 0644 /build/identity/factory-user /etc/headless-phone/factory-user

# Install native headless-phone system, device, and versioned+metapackage kernel packages.
headless_pkgs=(headless-pkgs/*.pkg.tar.*)
(( ${#headless_pkgs[@]} >= 4 )) || { echo "ERROR: expected native headless-phone packages in /build/headless-pkgs" >&2; exit 1; }
HEADLESS_SKIP_BOOT_FLASH=1 HEADLESS_SKIP_KEYRING_POPULATE=1 pac -U "${headless_pkgs[@]}"

# Verify native package installation and FHS layout.
pac -Qq headless-phone-system "headless-phone-device-${device}" "headless-phone-kernel-${device}" >/dev/null
test -f "/usr/lib/modules/${kver}/modules.order" || { echo "ERROR: missing /usr/lib/modules/${kver}/modules.order" >&2; exit 1; }
test -f "/usr/lib/modules/${kver}/modules.dep" || { echo "ERROR: missing /usr/lib/modules/${kver}/modules.dep" >&2; exit 1; }
test -x /usr/bin/boot-ctl || { echo "ERROR: missing /usr/bin/boot-ctl" >&2; exit 1; }
test -f /etc/pacman.d/headless-phone.conf || { echo "ERROR: missing /etc/pacman.d/headless-phone.conf" >&2; exit 1; }
grep -Fq 'Include = /etc/pacman.d/headless-phone.conf' /etc/pacman.conf || { echo "ERROR: /etc/pacman.conf missing headless-phone include" >&2; exit 1; }
test ! -e /usr/bin/os-upgrade && test ! -e /usr/local/sbin/os-upgrade || { echo "ERROR: unexpected os-upgrade" >&2; exit 1; }
test ! -e /usr/bin/pacman-repo-sync && test ! -e /usr/local/sbin/pacman-repo-sync || { echo "ERROR: unexpected pacman-repo-sync" >&2; exit 1; }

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
  cloud-final.service pacman-init.service firstboot-setup.service mount-vendor.service
  mark-boot-ok.service usb-role.service charge-limit.service brownout-guard.service
  serial-getty@ttyGS0.service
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
systemctl enable "${services[@]}"
for unit in "${disabled[@]}"; do
  if systemctl is-enabled --quiet "$unit"; then systemctl disable "$unit"; fi
done
systemctl set-default multi-user.target
ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf

# Use pacman for the installed set and libalpm's local/sync metadata for machine
# readable build timestamps, licenses, repo, and arch, without parsing localized -Qi text.
pac -Q > installed.txt
python3 - <<'PY' > pacman-manifest.tsv
from pathlib import Path
import tarfile

repo_by_pkg = {}
for repo in ("core", "extra", "alarm", "aur"):
    db = Path("/var/lib/pacman/sync") / f"{repo}.db"
    if not db.is_file():
        continue
    with tarfile.open(db, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile() or not member.name.endswith("/desc"):
                continue
            handle = tf.extractfile(member)
            if handle is None:
                continue
            sfields = {}
            for block in handle.read().decode("utf-8", errors="replace").strip().split("\n\n"):
                lines = block.splitlines()
                if lines:
                    sfields[lines[0].strip("%")] = lines[1:]
            sname = sfields.get("NAME", [""])[0]
            sver = sfields.get("VERSION", [""])[0]
            if sname and (sname, sver) not in repo_by_pkg:
                repo_by_pkg[(sname, sver)] = repo

local_sources = set()
src_dir = Path("/build/sources")
if src_dir.is_dir():
    for item in src_dir.iterdir():
        if item.is_file():
            local_sources.add(item.name)

print("name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch")
for line in Path("installed.txt").read_text(encoding="utf-8").splitlines():
    name, version = line.split()
    desc = Path("/var/lib/pacman/local") / f"{name}-{version}" / "desc"
    fields = {}
    for block in desc.read_text(encoding="utf-8", errors="replace").strip().split("\n\n"):
        lines = block.splitlines()
        if lines:
            fields[lines[0].strip("%")] = lines[1:]
    pkgbase = fields.get("BASE", [name])[0] or name
    licenses = "; ".join(v.strip() for v in fields.get("LICENSE", []) if v.strip())
    url = fields.get("URL", [""])[0].strip()
    builddate = fields["BUILDDATE"][0].strip()
    arch = fields.get("ARCH", [""])[0].strip()
    if any(s.startswith(f"{pkgbase}-{version}.src.tar.") for s in local_sources):
        repo = "local"
    elif name.startswith("headless-phone-") or pkgbase.startswith("headless-phone-") or name == "headless-btop" or pkgbase == "headless-btop":
        repo = "headless-phone"
    else:
        repo = repo_by_pkg.get((name, version), "")
    print(name, version, licenses, url, pkgbase, builddate, repo, arch, sep="\t")
PY
gpgconf --homedir /etc/pacman.d/gnupg --kill all
rm -rf /var/log/pacman.log /root/.cache /etc/pacman.d/gnupg /etc/ssh/ssh_host_*
: > /etc/machine-id
