# Redmi Pad SE 8 GB encoder test with empty queues

> **Paused.** [sto0ka has finished testing on this tablet](https://github.com/dbech/headless-phone/pull/31#issuecomment-7999276663). The `streamon-empty` probe was never run. No further boots are requested. Hardware encoding remains unverified.

[At `79307d4`](https://github.com/dbech/headless-phone/pull/31#issuecomment-7998837341), sto0ka repeated the byte-exact decode and 16 seconds of idle. The encoder firmware acknowledged OPEN, START and STOP on CAPTURE (port 1), and CLOSE. The codec suspended again. OUTPUT never started and no frame was submitted. [The earlier restart](https://github.com/dbech/headless-phone/pull/31#issuecomment-7996604623) remains unexplained.

The proposed test would start **both encoder ports with empty queues**. Iris requests queue slots and uses internal firmware buffers. The CLI leaves all slots empty, so firmware gets no user DMA-BUF mappings. The pinned kernel allows both queues to start without any queued buffers. Even a successful run would only confirm the port transitions.

The older `streamon-output` probe would send four prequeued CAPTURE buffers to firmware. If both STOP and CLOSE fail, the driver can release those user mappings before firmware shutdown. Keep that probe and any frame submission on hold until the driver handles this case.

<details>
<summary>Archived procedure for the unrun probe at <code>e2b72e4</code></summary>

**One optional temporary boot only. A hang or restart is possible.** Skip this test if live host capture or safe recovery is unavailable. Stop at the first missing prerequisite, fault, unexpected clock warning, timeout or loss of the live log. Do not flash, change slots, swap firmware, unbind, reload or retry. A userspace timeout cannot recover a stalled kernel. If CLOSE fails, this build blocks new sessions and holds internal DMA buffers until firmware shutdown succeeds. Return to the normal system without reopening the device.

## Update the CLI only

Reuse the same kernel, DTB, boot image, manually loaded `qcom-iris.ko`, `mfc-decode` and directory-based initramfs as the successful `79307d4` boot. No patch or rebuild is needed. Keep the 300 MHz ceiling and the same read-only stock firmware.

Copy this commit’s `rootfs/overlay/usr/local/bin/mfc-encode` to `/usr/local/bin/mfc-encode` in the freshly unpacked disposable Debian directory (mode 0755). Leave the normal system untouched. Before loading Iris, confirm `/usr/local/bin/mfc-encode --help` lists `streamon-empty`. Stop if the new option is missing.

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

## Start and stop both ports once

Proceed only after the host has saved the clean decode and idle trace, including `suspend done` and several consecutive `suspended` samples at the end. Skip the earlier probes. Run this command once with no input or output file. It starts CAPTURE (bitstream, port 1) then OUTPUT (raw input, port 2), stops them in reverse order and closes the device.

```sh
(
  set -eu
  test "$(cat "$power/control")" = auto
  test "$(cat "$power/runtime_status")" = suspended
  sudo timeout -k 5s 15s /usr/local/bin/mfc-encode --device "$enc" \
    --raw-nv12 --codec h264 --width 640 --height 384 --fps 30 --stop-after streamon-empty
  for i in 1 2 3 4 5
  do
    sleep 1
    printf 'after close %s  ' "$i"
    cat "$power/runtime_status"
  done
)
```

Stop here even on success. Return to the normal system as before. Share the commit, decoder JSON, comparison result, idle states, exit status and filtered live trace including stderr. Keep full logs, firmware, media and personal identifiers private.

For the encoder step, check the following in the host log. Kernel and CLI timestamps come from different clocks. START is asynchronous, so STOP can begin before the START reply arrives.

- Expect the same two optional `EINVAL` results for GOP closure (`0x9909cc`) and H.264 8×8 transform (`0x990a63`). Keep these lines in the trace.
- Expect four slots on each queue from `VIDIOC_REQBUFS`. The encoder trace should contain no heap open, `DMA_HEAP_IOCTL_ALLOC`, `VIDIOC_QBUF`, `VIDIOC_DQBUF` or `VIDIOC_ENCODER_CMD`.
- Check for successful `VIDIOC_STREAMON` on CAPTURE then OUTPUT, `reached streamon-empty`, successful `VIDIOC_STREAMOFF` on OUTPUT then CAPTURE and `ok video close`.
- Require successful firmware replies for OPEN, START on both ports, STOP on both ports and CLOSE. Look for `flags=0x1` and no driver errors. Check the port numbers on the START and STOP lines. An ioctl result alone cannot confirm a firmware reply. Report missing or unexpected markers without retrying.
- Require `probe complete streamon-empty`, exit 0, another `suspend done` and a final `suspended` state. If interrupted, report the last host-visible marker. A lost tail is possible.

</details>
