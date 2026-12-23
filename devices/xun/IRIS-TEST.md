# Redmi Pad SE 8 GB RAM test after decoder idle

On [the previous boot](https://github.com/dbech/headless-phone/pull/31#issuecomment-7996604623), all 30 frames matched the reference, then the tablet restarted near the planned encoder launch. We do not know if the command ran. This test checks idle and wake separately. A bare encoder open resumes the shared core and initializes host controls. Firmware session setup only starts when the driver gets a buffer request.

**One temporary boot only. A hang or restart is possible.** Skip this test if live host capture or a safe recovery is unavailable. Stop at the first missing prerequisite, fault, unexpected clock warning, timeout or loss of the live log. Do not flash, change slots, swap firmware, unbind, reload, retry or run `mfc-encode` on this boot. A userspace timeout cannot recover a stalled kernel.

## Update the module on the host

Use `test/xun-iris` and the disposable build tree from the last test. Only the Iris module changed in the kernel. The previous Xiaomi ABL patch moved from 0012 to 0015 unchanged. For a tree already patched at `9058807`, apply only the three new patches once. Set `KERNEL_SRC_DIR` to that source tree and `KBUILD` to its existing configured output directory. From the repo root, with the same cross-toolchain and environment as before, run the following in Bash.

```bash
(
  set -euo pipefail
  : "${KERNEL_SRC_DIR:?}" "${KBUILD:?}"
  patches=("$PWD"/devices/xun/patches/001[234]-media-iris-*.patch)
  test "${#patches[@]}" -eq 3
  cat "${patches[@]}" | git -C "$KERNEL_SRC_DIR" apply --check
  cat "${patches[@]}" | git -C "$KERNEL_SRC_DIR" apply
  make -C "$KERNEL_SRC_DIR" O="$KBUILD" ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- \
    -j1 M=drivers/media/platform/qcom/iris MO="$KBUILD/iris-test" modules
  ko="$KBUILD/iris-test/qcom-iris.ko"
  modinfo -F vermagic "$ko"
  grep -aFq 'xun-iris resume done' "$ko"
)
```

If rebuilding from the clean pinned kernel instead, use the normal `CI_JOBS=1 kernel/build.sh xun` with all 15 patches. Use only a matching kernel, DTB and modules. Confirm the module release matches the Image and the new module contains `xun-iris resume done`. Use the matching `qcom-iris.ko` in a freshly unpacked Debian directory with its module index updated. Keep the 300 MHz ceiling, the previous manual-load settings and the same directory-based initramfs. Do not install anything into the normal system.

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

Use the previous shimmed `fastboot boot` setup. Record the terminal **on the host** so an abrupt restart cannot erase the entire trace. Use the existing USB serial or SSH session with terminal logging. Run the commands below interactively in the scratch directory. With SSH, a second terminal can follow the kernel log. With a single serial terminal, start the filter in the background as shown. Keep the terminal open through the final idle check.

```sh
sudo -v
sudo -n dmesg --follow | grep --line-buffered -Ei 'iris|5a00000.video-codec|gcc_video_venus|gpll11|smmu.*fault|watchdog|panic|oops' &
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

Require `iris_driver`, 30 frames at 640×384, 11,059,200 bytes and `pixel match`. Observe the codec for at least 15 seconds with no video node open. Leave `power/control` alone.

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

## Open once and stop

Proceed only if the log is still live and clean, `control` is `auto`, the driver logged `suspend done` after decode and the device stayed suspended through the last several samples. Stop if the encoder name or state has changed. This probe makes **no ioctls**.

```sh
sudo timeout -k 5s 15s python3 -u - "$enc" <<'PY'
from pathlib import Path
import os, sys, time

node = Path(sys.argv[1])
entry = Path('/sys/class/video4linux') / node.name
power = entry / 'device/power'

def mark(label):
    print(f'{time.monotonic():.6f} {label}', flush=True)

if (node.parent != Path('/dev') or not node.is_char_device() or
        (entry / 'name').read_text().strip() != 'qcom-iris-encoder' or
        (power / 'control').read_text().strip() != 'auto' or
        (power / 'runtime_status').read_text().strip() != 'suspended'):
    sys.exit('Stop: expected the suspended Iris encoder')

mark('before open')
fd = os.open(node, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
try:
    mark('open returned')
finally:
    os.close(fd)
mark('close returned')
for _ in range(5):
    time.sleep(1)
    mark((power / 'runtime_status').read_text().strip())
PY
```

Stop here even on success. Look for `resume done`, both return markers, another `suspend done` and a final `suspended` state. Return to the normal system as before. Share the commit, decoder JSON, comparison result, idle states and filtered trace around the attempt. If interrupted, report the last host-visible marker. A lost tail is possible. Keep full logs, firmware, media and personal identifiers private.
