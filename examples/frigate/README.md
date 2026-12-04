# Frigate NVR on a Bare-Metal Pixel 6 / 6 Pro (Tensor Edge TPU + Internal Camera)

Run a complete, self-contained **[Frigate NVR](https://frigate.video/)** on a single `headless-phone` Pixel 6 / 6 Pro — using:

1. **Google Tensor Edge TPU (`/dev/abrolhos`)** as a drop-in Coral TPU replacement via Frigate's built-in `type: zmq` IPC detector (`zmq_ipc.py`) — **no custom Docker image, no privileged container, no `/dev/abrolhos` device passthrough, and no external model downloads**.
2. **The phone's own internal cameras** (50 MP rear wide or 11 MP front) driven through the GS101 hardware ISP (`headless-camera.py`) with zero Android init, hardware-encoded to H.264 on the **Samsung Exynos MFC (`/dev/video7`)** via zero-copy DMA-BUF (`headless-mfc-encode.py`), and published to Frigate's built-in `go2rtc` server over local RTSP.
3. **Optional external LAN RTSP IP cameras** alongside (or instead of) the internal phone camera.

---

## Architecture

```text
+-----------------------------------------------------------------------------+
| Pixel 6 / 6 Pro (Debian 13 arm64, headless-phone)                           |
|                                                                             |
|  [Host: headless-frigate-camera.service]                                    |
|    Internal Camera ISP (/dev/lwis-*)                                        |
|      -> headless-camera.py (1280x720 NV12)                                  |
|      -> headless-mfc-encode.py (/dev/video7 DMA-BUF H.264, ~1.3-2 Mbps)     |
|      -> ffmpeg (-c:v copy, monotonic wall-clock RTSP push)                  |
|            |                                                                |
|            v  rtsp://127.0.0.1:8554/pixel_cam                               |
|  +-----------------------------------------------------------------------+  |
|  | Docker: ghcr.io/blakeblackshear/frigate:stable (unprivileged, stock)  |  |
|  |   go2rtc (RTSP / WebRTC / MSE) -> Frigate detect + record + Web UI    |  |
|  |   Detector: type: zmq (ipc:///run/headless-frigate/zmq_detector)      |  |
|  +---------------------------------+-------------------------------------+  |
|                                    |  ZMQ REQ/REP (320x320 RGB -> 20x6 f32) |
|                                    v                                        |
|  [Host: headless-frigate-tpu.service]                                       |
|    tpu-zmq-bridge.py (auto-strips & compiles /cpu_model.tflite -> .dgc)     |
|      -> headless-tpu.py serve (/dev/abrolhos Google Tensor Edge TPU)        |
|      -> Vectorized NumPy SSD box decode + per-class NMS (<0.2 ms)           |
+-----------------------------------------------------------------------------+
```

### Why this design is clean

- **Stock Frigate image:** Uses upstream `ghcr.io/blakeblackshear/frigate:stable` unmodified without `--privileged`.
- **Zero blob or model redistribution:** On first startup, Frigate transfers its own bundled `/cpu_model.tflite` (320×320 INT8 MobileDet COCO) over the local ZMQ socket to `tpu-zmq-bridge.py`, which strips CPU post-processing and compiles it natively on-device into an Abrolhos `.dgc` binary (~0.71 s one-time compile, cached under `/var/lib/headless-frigate/models/`).
- **Zero Android init or daemons:** Both `headless-tpu.py` and `headless-camera.py` read only from the phone's own read-only `super` and `/vendor` partitions inside private `unshare -m` mount namespaces.

---

## Measured Performance (Pixel 6 Pro / `raven`, 512 GiB UFS)

Measured live on Frigate `0.18.3` with Camera 1 (`1280x720` → Exynos MFC H.264 → `go2rtc` → Frigate `detect` + `record` + `snapshots` + Tensor Edge TPU ZMQ detector):

| Metric | Measured Result |
| --- | --- |
| On-device model compile (`/cpu_model.tflite` → `.dgc`) | **0.71 s** (4.71 MiB cached binary) |
| Raw Tensor Edge TPU inference (`headless-tpu.py infer`, `power_state=7`) | **3.15 ms** (`318 FPS`, `1.24 ms` pure TPU compute) |
| End-to-end `TpuServeClient` burst latency (IPC + TPU + DMA-BUF) | **3.68 ms** (`~272 FPS`) |
| NumPy SSD box decode + per-class NMS | **0.15 ms / frame** |
| Light-load 1-camera 5 FPS latency (TPU auto-suspends between frames) | **~15–23 ms** at **4.5 mW** avg TPU power |
| Exynos MFC H.264 rate-controlled stream (`1280x720`, 2 Mbps target) | **~1.3 Mbps** (`475 KB` per 45 frames) |
| Total SoC ODPM power (Camera ISP + MFC + Frigate + TPU active, display off) | **0.78 W** (`782 mW`), battery temp `28.0 °C` |

---

## Quickstart

Clone or copy `examples/frigate/` onto your `headless-phone` Pixel 6 / 6 Pro and run:

```bash
# Use rear wide camera (default, --camera 0):
sudo bash examples/frigate/setup.sh

# Or use the front camera (--camera 1, useful when the phone lies flat face-up):
sudo bash examples/frigate/setup.sh --camera 1
```

Then open the authenticated Frigate Web UI in a browser on your LAN:

- **HTTPS (authenticated):** `https://<phone-ip>:8971` (the one-time initial `admin` password is printed in `docker logs frigate | grep -A4 'Created a default user'`)

*(Unauthenticated port `5000` is intentionally not published on host interfaces, and `go2rtc` RTSP port `8554` is bound to `127.0.0.1` only for the local camera publisher.)*

### Useful Options

```bash
# External LAN RTSP cameras only (disables bundled pixel_cam and stops any prior camera publisher):
sudo bash examples/frigate/setup.sh --no-camera

# Higher resolution / custom framerate (remember to match detect.width/height in config.yml):
sudo bash examples/frigate/setup.sh --camera 0 --width 1920 --height 1080 --fps 15 --bitrate 4000000

# Check service and detector health:
systemctl status headless-frigate-tpu.service headless-frigate-camera.service
docker exec frigate curl -s http://127.0.0.1:5000/api/stats | python3 -m json.tool
sudo headless-tpu.py status
sudo headless-power-metrics.py --interval 3
```

### Adding External LAN RTSP Cameras

Edit `/var/lib/headless-frigate/config/config.yml` and add entries under `cameras:` (see the commented `front_door` template in [`config.yml`](config.yml)), then restart Frigate:

```bash
sudo docker compose -f /var/lib/headless-frigate/docker-compose.yml restart frigate
```

Because the Google Tensor Edge TPU sustains **~270 FPS** on MobileDet COCO, a single Pixel 6 / 6 Pro can serve object detection for **dozens of 5 FPS camera feeds** simultaneously.

---

## Teardown

Stop Frigate and remove the host systemd units (preserves recorded media and config under `/var/lib/headless-frigate`):

```bash
sudo bash examples/frigate/setup.sh --teardown
```

To also remove ephemeral TPU/camera runtime directories and recorded media:

```bash
sudo headless-camera.py teardown
sudo headless-tpu.py teardown
sudo rm -rf /var/lib/headless-frigate
```
