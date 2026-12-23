# Redmi Pad SE 8 GB encoder session test in RAM

[At `905459c`](https://github.com/dbech/headless-phone/pull/31#issuecomment-7997493758), sto0ka repeated a pixel-exact decode, waited 16 seconds, opened and closed the encoder and saw the codec suspend again. [The earlier restart](https://github.com/dbech/headless-phone/pull/31#issuecomment-7996604623) remains unexplained.

This test goes one step further. The first `VIDIOC_REQBUFS` on OUTPUT makes Iris submit a firmware OPEN and select H.264. CAPTURE uses the same session. The probe then closes the device before allocating DMA-BUFs, queuing buffers or starting either encoder stream.

**One optional temporary boot only. A hang or restart is possible.** Skip this test if live host capture or safe recovery is unavailable. Stop at the first missing prerequisite, fault, unexpected clock warning, timeout or loss of the live log. Do not flash, change slots, swap firmware, unbind, reload or retry. A userspace timeout cannot recover a stalled kernel.

## Update the module on the host

Use `test/xun-iris` and the disposable build tree from the last test. Only the Iris module changed in the kernel. The previous Xiaomi ABL patch moved from 0015 to 0017 unchanged. For a tree already patched at `905459c`, apply only 0015 and 0016 once. Set `KERNEL_SRC_DIR` to that source tree and `KBUILD` to its existing configured output directory. From the repo root, with the same cross-toolchain and environment as before, run the following in Bash.

```bash
(
  set -euo pipefail
  : "${KERNEL_SRC_DIR:?}" "${KBUILD:?}"
  patches=("$PWD"/devices/xun/patches/001[56]-media-iris-*.patch)
  test "${#patches[@]}" -eq 2
  cat "${patches[@]}" | git -C "$KERNEL_SRC_DIR" apply --check
  cat "${patches[@]}" | git -C "$KERNEL_SRC_DIR" apply
  make -C "$KERNEL_SRC_DIR" O="$KBUILD" ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- \
    -j1 M=drivers/media/platform/qcom/iris MO="$KBUILD/iris-test" modules
  ko="$KBUILD/iris-test/qcom-iris.ko"
  modinfo -F vermagic "$ko"
  grep -aFq 'CLOSE reply flags=' "$ko"
)
```

If rebuilding from the clean pinned kernel instead, use the normal `CI_JOBS=1 kernel/build.sh xun` with all 17 patches. Use only a matching kernel, DTB and modules. Confirm the module release matches the Image and the new module contains `CLOSE reply flags=`. Use the matching `qcom-iris.ko` in a freshly unpacked Debian directory with its module index updated. Keep the 300 MHz ceiling, the previous manual-load settings and the same directory-based initramfs. Do not install anything into the normal system.

Copy this branch’s `rootfs/overlay/usr/local/bin/mfc-encode` to `/usr/local/bin/mfc-encode` in the disposable Debian directory only (mode 0755). Confirm its `--help` lists `--stop-after` and `reqbufs` before loading Iris. Keep the matching `mfc-decode`.

Reuse the original `reference.h264` and `reference.nv12` in a private scratch directory. To regenerate them on the host, run this in an empty directory.

```sh
umask 077
ffmpeg -v error -f lavfi -i testsrc2=size=640x384:rate=30 -frames:v 30 \
  -pix_fmt yuv420p -c:v libx264 -threads 1 -profile:v baseline \
  -x264-params bframes=0:keyint=30 -f h264 reference.h264
ffmpeg -v error -xerror -i reference.h264 -pix_fmt nv12 -f rawvideo reference.nv12
wc -c reference.nv12
```

## Capture the boot live

Use the same shimmed `fastboot boot` setup. Stream the kernel log and both output streams to the host over the same USB network link. Keep the host acknowledgements before module load, decode and encoder setup. Run each step only after confirming the previous log reached the host. Keep logging through the final idle samples. The commands below assume the private scratch directory on the tablet. Skip the background filter if already following the same events from a second terminal.

```sh
sudo -v
sudo -n dmesg --follow | grep --line-buffered -Ei 'iris|5a00000.video-codec|gcc_video_venus|gpll11|smmu.*fault|watchdog|panic|oops|BUG:|WARNING:|timed out' &
fw=/lib/firmware/updates/qcom/venus-6.0/venus.mbn
test -s "$fw" && readlink -f "$fw"
ls -l /dev/dma_heap/system
grep -w qcom_iris /proc/modules
```

Confirm that `mount-vendor` succeeded, the link resolves to the same stock Gen2 firmware, the heap exists and Iris is absent from the loaded modules. Only then load it once.

```sh
sudo modprobe qcom_iris
sudo udevadm settle
grep -H '^qcom-iris-' /sys/class/video4linux/video*/name
```

Confirm that the host received the new `xun-iris` open lines and `Gen2 firmware acknowledged SYS_INIT` from udev. Stop if either is missing. Resolve exactly one device per name without opening anything.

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

## Decode once and observe idle

Check that both node paths printed. Decode into a new temporary directory in RAM and compare the output to the software reference.

```sh
scratch=$(mktemp -d /dev/shm/iris.XXXXXXXX)
sudo timeout -k 5s 30s mfc-decode --device "$dec" --codec h264 --json \
  -o "$scratch/decoded.nv12" reference.h264 &&
  sudo cmp reference.nv12 "$scratch/decoded.nv12" && echo 'pixel match'
```

Require `iris_driver`, 30 frames at 640×384, 11,059,200 bytes and `pixel match`. Require a successful `decoder CLOSE reply` (bit 0 set and neither error bit, 0x4 or 0x8, set) with no driver errors. Observe the codec for at least 15 seconds with no video node open. Leave `power/control` alone.

```sh
power="/sys/class/video4linux/$(basename "$enc")/device/power"
cat "$power/control"
for i in $(seq 1 15)
do
  sleep 1
  printf 'idle %s  ' "$i"
  cut -d' ' -f1 /proc/uptime
  cat "$power/runtime_status"
done
```

## Request the encoder queues once and close

Proceed only after the host has saved the clean decode and idle trace, including `suspend done` and several consecutive `suspended` samples at the end. Skip the previous bare open. Use exactly this stop point, with no input or output file.

```sh
(
  set -eu
  test "$(cat "$power/control")" = auto
  test "$(cat "$power/runtime_status")" = suspended
  sudo timeout -k 5s 15s /usr/local/bin/mfc-encode --device "$enc" \
    --raw-nv12 --codec h264 --width 640 --height 384 --fps 30 --stop-after reqbufs
  for i in 1 2 3 4 5
  do
    sleep 1
    printf 'after close %s  ' "$i"
    cat "$power/runtime_status"
  done
)
```

Stop here even on success. Return to the normal system as before. Share the commit, decoder JSON, comparison result, idle states, exit status and filtered live trace including stderr. Keep full logs, firmware, media and personal identifiers private.

- The CLI flushes a timestamp before each ioctl and prints its result. An optional control can return `EINVAL`. Keep those lines. Both `ok VIDIOC_REQBUFS` counts must be positive. No encoder `DMA_HEAP_IOCTL_ALLOC`, `VIDIOC_QBUF` or `VIDIOC_STREAMON` should appear.
- Look for `encoder OPEN submitted`, `codec submitted`, `encoder CLOSE begin` and `encoder CLOSE reply flags=`. Report any `OPEN reply` too. Check the same success and error bits on replies as for decoder close. A submission alone cannot confirm a firmware reply.
- Require `ok video close`, `probe complete reqbufs`, exit 0, another `suspend done` and a final `suspended` state. A clean CLI exit alone cannot rule out a kernel timeout. If interrupted, report the last host-visible marker. A lost tail is possible.
