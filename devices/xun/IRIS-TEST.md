# Redmi Pad SE 8 GB RAM-only H.264 test

The [first open on the diagnostic kernel](https://github.com/dbech/headless-phone/pull/31#issuecomment-7995806857) confirmed that Gen2 firmware starts. This test uses the same stock firmware and a 300 MHz ceiling. It checks the decoder and encoder independently, with an idle interval between them.

Use **one temporary boot**. A hang or reboot is possible. Stop at the first error, unexpected clock warning, fault or timeout. Do not flash, change slots, replace firmware, unbind, reload the module or retry a failed session.

## Prepare on the host

Use a disposable build directory and a clean checkout of `test/xun-iris`. The normal builder applies all 12 patches to the pinned kernel. Remove any local kernel source override and leave the earlier diagnostic scripts and modules out. Reapply only the local initramfs change for the Debian directory on `userdata`.

```sh
unset KERNEL_SRC_DIR
CI_JOBS=1 BUILD_MODE=custom kernel/build.sh xun
initramfs/build.sh xun
rootfs/build.sh xun
```

Use the new Image, DTB, shim and matching modules in the same temporary boot setup as before. Unpack Debian into a **fresh directory**. If reusing an existing rootfs archive, update the following in that directory before booting.

- Replace the module tree with the matching one and regenerate its dependency index. The kernel needs `CONFIG_VIDEO_QCOM_IRIS=m` and `CONFIG_DMABUF_HEAPS_SYSTEM=y` with Venus disabled.
- Copy this branch’s `mfc-decode` and `mfc-encode` to `/usr/local/bin/` with mode 0755.
- Match [device.env](device.env). In `/etc/headless-phone/vendor.conf`, remove `venus_core` from `VENDOR_MODULES` and leave Iris out. In `/etc/modprobe.d/90-headless-vendor-fw.conf`, replace `blacklist venus_core` with `blacklist qcom_iris`. This prevents automatic loading before the staging check.

Generate two inputs in an empty host directory. The second is a software decode of the first so the encoder test has known input even if the hardware decoder produces incorrect pixels.

```sh
umask 077
ffmpeg -v error -f lavfi -i testsrc2=size=640x384:rate=30 -frames:v 30 \
  -pix_fmt yuv420p -c:v libx264 -threads 1 -profile:v baseline \
  -x264-params bframes=0:keyint=30 -f h264 reference.h264
ffmpeg -v error -xerror -i reference.h264 -pix_fmt nv12 -f rawvideo reference.nv12
wc -c reference.nv12
```

Expect 11,059,200 bytes. Copy both files to a private scratch directory in the temporary Debian root. Use the same shimmed `fastboot boot` procedure as the diagnostic run.

## Check the tablet

In that scratch directory, confirm `mount-vendor` succeeded and the resolved path is the same stock Gen2 file as before. Check that the DMA heap exists and that `qcom_iris` is absent from the loaded modules. Check the log before proceeding.

```sh
umask 077
fw=/lib/firmware/updates/qcom/venus-6.0/venus.mbn
test -s "$fw" && readlink -f "$fw"
ls -l /dev/dma_heap/system
grep -w qcom_iris /proc/modules
codec_log() {
  sudo dmesg | grep -Ei 'iris|5a00000.video-codec|gcc_video_venus|gpll11|smmu.*fault'
}
codec_log
```

Load Iris once. On this build, udev may open the nodes before the CLIs. The driver shares startup across opens. Look for `Gen2 firmware acknowledged SYS_INIT` on first open.

```sh
sudo modprobe qcom_iris
sudo udevadm settle
codec_log
grep -H '^qcom-iris-' /sys/class/video4linux/video*/name
```

Resolve exactly one node per name. Stop if either lookup fails.

```sh
iris_node() {
  python3 - "$1" <<'PY'
from pathlib import Path
import sys
node, = [p.parent.name for p in Path('/sys/class/video4linux').glob('video*/name')
         if p.read_text().strip() == 'qcom-iris-' + sys.argv[1]]
print('/dev/' + node)
PY
}
dec=$(iris_node decoder)
enc=$(iris_node encoder)
printf '%s\n' "$dec" "$enc"
```

Decode the reference stream.

```sh
sudo timeout -k 5s 30s mfc-decode --device "$dec" --codec h264 --json \
  -o decoded.nv12 reference.h264
wc -c decoded.nv12
codec_log
```

Continue only if the log is clean, `driver` is `iris_driver`, `decoded_frames` is 30 and the output is 11,059,200 bytes at 640×384. Leave the codec idle for at least five seconds to allow runtime suspend. Check the power state, then run the encoder with its own node.

```sh
cat "/sys/class/video4linux/$(basename "$enc")/device/power/runtime_status"
sudo timeout -k 5s 30s mfc-encode --device "$enc" --raw-nv12 \
  -i reference.nv12 --width 640 --height 384 --fps 30 --codec h264 -o encoded.h264
codec_log
cat /sys/class/remoteproc/remoteproc*/state
```

## Verify on the host

Copy `decoded.nv12` and `encoded.h264` back to the directory containing the reference files. Verify the raw pixels, then independently count and decode the encoded frames.

```sh
cmp reference.nv12 decoded.nv12
ffprobe -v error -count_frames -select_streams v:0 \
  -show_entries stream=codec_name,width,height,nb_read_frames -of default=nw=1 encoded.h264
ffmpeg -v error -xerror -i encoded.h264 -f null -
```

Report the branch commit, decoder JSON, byte count, `cmp` result, idle state, encoder summary, `ffprobe` output and any errors. Expect matching pixels, H.264 at 640×384, 30 frames and a clean software decode. Include only the filtered kernel lines and remote processor states. On failure, share the first failing step and its error instead. Keep the firmware, media and full logs private.
