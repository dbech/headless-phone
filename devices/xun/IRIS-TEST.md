# Redmi Pad SE 8 GB Iris results

**Do not run hardware encoding on this tablet.** It can freeze and reset the system. The updated Iris module on this test branch registers only the decoder on `xiaomi,xun`. Automatic loading remains disabled. Older modules can expose the encoder to other applications even if `mfc-encode` has been updated.

The updated `mfc-encode` refuses all encode and diagnostic requests on `xun`. If the device tree is unreadable, the CLI refuses Iris encoding and leaves other drivers available. `mfc-decode` rejects an explicitly selected Iris encoder.

## Last hardware test

[sto0ka’s final report](https://github.com/dbech/headless-phone/pull/31#issuecomment-8000107876) used the boot image, Iris module and `mfc-decode` from `79307d4` with `mfc-encode` from `89dc345`. All three steps ran on one RAM boot without flashing.

| Operation | Result |
| --- | --- |
| H.264 decode | All 30 frames matched the software reference byte for byte on the fifth boot that decoded the clip. |
| Empty encoder queues | OPEN, START and STOP on ports 1 and 2, and CLOSE all returned `flags=0x1`. The probe exited successfully and the codec suspended. |
| H.264 encode, 640×384 | Both ports started. The first OUTPUT buffer was queued successfully. No encoded output arrived. The tablet froze and reset, with USB dropping about six seconds after the final log line. |

## What the trace establishes

The host saw a successful `VIDIOC_QBUF OUTPUT` for index 0, followed by `EAGAIN` on a nonblocking `VIDIOC_DQBUF OUTPUT`. That response means no completed buffer was available at that instant. A successful queue call does not establish that firmware consumed the frame.

No SMMU fault, Iris error or panic reached the host. The persistent log was empty. The cause of the freeze is unknown. The [earlier restart](https://github.com/dbech/headless-phone/pull/31#issuecomment-7996604623) may be related, but its log ended before the encoder launch marker.

A separate teardown risk remains if firmware fails both STOP and CLOSE. The driver can release user DMA mappings before firmware shutdown. The final trace shows neither failure. Keep the encoder disabled while both issues remain unresolved.
