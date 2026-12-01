FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

# Core tools for GrapheneOS Kleaf kernel builds (including sign-file.c via gcc/binutils/libssl-dev),
# Android boot image packaging (mkbootimg, lz4, cpio, depmod), and Phase 2 rootless
# Debian arm64 rootfs builds (mmdebstrap, qemu-user-static, fakeroot, e2fsprogs, img2simg).
RUN apt-get update -qq && apt-get install -y --no-install-recommends \
      ca-certificates curl git git-lfs python3 python3-yaml \
      gcc binutils libc6-dev libssl-dev \
      lz4 cpio kmod e2fsprogs android-sdk-libsparse-utils \
      mmdebstrap qemu-user-static fakeroot dosfstools mtools \
      rsync xz-utils zstd bc bison flex perl file unzip \
    && rm -rf /var/lib/apt/lists/*

# Fetch GPG-verified arm64 static BusyBox from Ubuntu Ports (noble) for the initramfs.
RUN set -eu; \
    dpkg --add-architecture arm64; \
    printf '%s\n' \
      'Types: deb' \
      'URIs: http://ports.ubuntu.com/ubuntu-ports' \
      'Suites: noble noble-updates' \
      'Components: main universe' \
      'Architectures: arm64' \
      'Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg' \
      > /etc/apt/sources.list.d/ubuntu-ports-arm64.sources; \
    grep -q '^Architectures:' /etc/apt/sources.list.d/ubuntu.sources \
      || sed -i '/^Types:/a Architectures: amd64' /etc/apt/sources.list.d/ubuntu.sources; \
    apt-get update -qq; \
    mkdir -p /tmp/bb /opt/headless-phone/arm64; \
    cd /tmp/bb; \
    apt-get download busybox-static:arm64; \
    dpkg-deb -x busybox-static_*_arm64.deb /tmp/bb/extract; \
    if [ -x /tmp/bb/extract/usr/bin/busybox ]; then \
      cp /tmp/bb/extract/usr/bin/busybox /opt/headless-phone/arm64/busybox; \
    else \
      cp /tmp/bb/extract/bin/busybox /opt/headless-phone/arm64/busybox; \
    fi; \
    chmod 0755 /opt/headless-phone/arm64/busybox; \
    file /opt/headless-phone/arm64/busybox | grep -q "ARM aarch64"; \
    cd /; \
    rm -rf /tmp/bb /var/lib/apt/lists/*

# Pin Docker's official kernel config checker (moby/moby) for CI Kconfig verification.
ARG MOBY_CHECK_CONFIG_COMMIT=01573380f945924cd2b4d99330fb233bc5117bb8
RUN curl -fsSL --retry 3 \
      "https://raw.githubusercontent.com/moby/moby/${MOBY_CHECK_CONFIG_COMMIT}/contrib/check-config.sh" \
      -o /opt/headless-phone/check-config.sh \
    && chmod 0755 /opt/headless-phone/check-config.sh

# Home CICD isolation.py enforces runAsUser=10001 / runAsGroup=10001.
RUN useradd --create-home --uid 10001 ci \
    && chown -R ci:ci /home/ci
USER ci
ENV HOME=/home/ci
WORKDIR /workspace/repo
CMD ["bash", "ci/run.sh"]
