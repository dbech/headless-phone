#!/bin/bash
# Runs as root inside the Arch root (see build.sh); reads "user:password" from stdin.
#   setup-rootfs.sh DESKTOP USER KERNEL_RELEASE TIMEZONE "PACKAGES..."
set -euo pipefail
DESKTOP="$1" USER_NAME="$2" KVER="$3" TIMEZONE="$4"
read -ra PACKAGES <<< "$5"
IFS= read -r LOGIN
cd /build

# --- packages (the sandbox and the space check do not work in a chroot) ---
sed -i 's/^CheckSpace/#CheckSpace/; s/^#\?ParallelDownloads.*/ParallelDownloads = 10/' /etc/pacman.conf
pac() { pacman --noconfirm --disable-sandbox "$@"; }
# downloaded packages are kept, so another try continues where the last one stopped
pac_download() { pac --disable-download-timeout "$@" || pac --disable-download-timeout "$@" || pac --disable-download-timeout "$@"; }
pacman-key --init
pacman-key --populate archlinuxarm
# this image has its own kernel, in the boot partition
pac -Rdd linux-aarch64 || true
pac_download -Syu --needed "${PACKAGES[@]}" busybox
pac_download -S --needed --asdeps base-devel git meson

# --- what Arch Linux ARM does not package ---
useradd -r -m -d /build/home builder
chown -R builder: /build/qcom-userspace
runuser -u builder -- bash -c 'cd /build/qcom-userspace && makepkg --nodeps'
pac -U /build/qcom-userspace/headless-qcom-userspace-*.pkg.tar.*
userdel builder

# sound/SM6225-Xun.m4 is staged from devices/xun/sound/ by build.sh
m4 -I audioreach-topology sound/SM6225-Xun.m4 > topology.conf
install -d /usr/lib/firmware/qcom/sm4250
# It warns about the codec DMA ports, which the kernel provides.
alsatplg -c topology.conf -o /usr/lib/firmware/qcom/sm4250/SM6225-Xun-tplg.bin || true
test -s /usr/lib/firmware/qcom/sm4250/SM6225-Xun-tplg.bin

mapfile -t orphans < <(pacman -Qdtq || true)
[[ ${#orphans[@]} -eq 0 ]] || pac -Rns "${orphans[@]}"

# --- files ---
tar -C overlay -cf - --owner=0 --group=0 . | tar -C / --keep-directory-symlink -xf -
depmod "${KVER}"
systemd-sysusers
echo "PARTLABEL=userdata / ext4 rw,noatime,x-systemd.growfs 0 1" > /etc/fstab
echo xun > /etc/hostname
printf '127.0.0.1 localhost\n::1 localhost\n127.0.1.1 xun\n' > /etc/hosts
ln -sf "/usr/share/zoneinfo/${TIMEZONE}" /etc/localtime
test -e /etc/localtime
sed -i 's/^#en_US.UTF-8/en_US.UTF-8/' /etc/locale.gen
locale-gen
echo LANG=en_US.UTF-8 > /etc/locale.conf
sed -i 's/^hosts:.*/hosts: mymachines mdns_minimal [NOTFOUND=return] resolve [!UNAVAIL=return] files myhostname dns/' /etc/nsswitch.conf
sed -i 's/^#CheckSpace/CheckSpace/' /etc/pacman.conf

# --- users ---
passwd -l root
if id alarm &>/dev/null; then userdel -r alarm; fi
useradd -m -G wheel,video,render,input,audio "${USER_NAME}"
chpasswd <<< "${LOGIN}"
echo '%wheel ALL=(ALL:ALL) ALL' > /etc/sudoers.d/wheel
chmod 440 /etc/sudoers.d/wheel
if [[ -f authorized_keys ]]; then
  install -d -m 700 -o "${USER_NAME}" -g "${USER_NAME}" "/home/${USER_NAME}/.ssh"
  install -m 600 -o "${USER_NAME}" -g "${USER_NAME}" authorized_keys "/home/${USER_NAME}/.ssh/authorized_keys"
fi

# --- services ---
systemctl disable systemd-networkd.service systemd-networkd.socket systemd-networkd-wait-online.service 2>/dev/null || true
systemctl enable pacman-init mount-vendor xun-firmware xun-usb hexagonrpcd@rootpd hexagonrpcd@sensorspd rmtfs tqftpserv \
  NetworkManager bluetooth sshd avahi-daemon systemd-resolved systemd-timesyncd serial-getty@ttyGS0
if [[ "${DESKTOP}" == "kde" ]]; then
  mkdir -p /etc/sddm.conf.d
  printf '[Autologin]\nUser=%s\nSession=plasma\n\n[General]\nDisplayServer=wayland\nInputMethod=\n' "${USER_NAME}" \
    > /etc/sddm.conf.d/10-xun.conf
  systemctl enable sddm
  systemctl set-default graphical.target
else
  systemctl set-default multi-user.target
fi

# --- nothing personal and nothing shared between tablets ---
rm -rf /var/log/pacman.log /root/.cache /etc/pacman.d/gnupg /etc/ssh/ssh_host_*
: > /etc/machine-id
