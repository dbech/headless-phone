# Frigate NVR on a Bare-Metal Pixel 6 / 6 Pro (Tensor Edge TPU + Internal Cameras)

Run a complete, self-contained **[Frigate NVR](https://frigate.video/)** on a single `headless-phone` Pixel 6 / 6 Pro — using:

1. **Google Tensor Edge TPU (`/dev/abrolhos`)** as a drop-in Coral TPU replacement via Frigate's built-in `type: zmq` IPC detector (`zmq_ipc.py`) — **no custom Docker image, no privileged container, no `/dev/abrolhos` device passthrough, and no external model downloads**.
2. **Up to 2 simultaneous internal phone cameras** driven inside a single `CameraProvider` process (`headless-camera.py`, zero Android init), each hardware-encoded to H.264 on its own **Samsung Exynos MFC (`/dev/video7`)** DMA-BUF context (`headless-mfc-encode.py`), and published to Frigate's built-in `go2rtc` server over loopback RTSP.
3. **Optional external LAN RTSP IP cameras** alongside (or instead of) the internal phone cameras.

---

## Available Internal Sensors & Hardware Concurrency

The Pixel 6 Pro (`raven`) exposes 4 physical image sensors through the GS101 Google Camera HAL (`sudo headless-camera.py list-cameras`):

| Alias | HAL Spec | Sensor | Lens / Facing | Max Resolution |
| --- | --- | --- | --- | --- |
| `wide` | `0.2` | Samsung GN1 (50 MP) | Rear wide (`6.81 mm`) | `4080×3072` |
| `ultrawide` | `0.3` | Sony IMX386 (12 MP) | Rear ultrawide (`2.35 mm`) | `4032×3016` |
| `telephoto` / `tele` | `0.4` | Sony IMX586 (48 MP) | Rear 4× periscope (`19.00 mm`) | `4000×3000` |
| `rear` | `0` | Rear logical multi-cam | Rear (auto-select) | `4080×3072` |
| `front` | `1` | Sony IMX663 (11 MP) | Front (`2.74 mm`) | `3264×2448` |

**GS101 ISP concurrency limit:** The hardware ISP supports **up to 2 simultaneous active sensors** inside a single `CameraProvider` process (attempting 3+ sensors is rejected by the HAL, and two separate OS processes cannot share `/dev/lwis-*` — enforced by `/run/headless-camera/.hw.lock`). Every 2-camera combination below is verified live at `1280×720`:

- **Rear Ultrawide + Rear 4× Telephoto:** `--cameras ultrawide,telephoto` (`0.3` + `0.4` — wide room/yard overview + zoomed 4× close-up from the same mounted side)
- **Rear + Front:** `--cameras rear,front` (`0` + `1` — both sides of the phone simultaneously; also works on Pixel 6 `oriole`)
- **Rear Wide + Rear Ultrawide:** `--cameras wide,ultrawide` (`0.2` + `0.3`)
- **Rear Wide + Rear 4× Telephoto:** `--cameras wide,telephoto` (`0.2` + `0.4`)
- **Any single lens:** `--cameras ultrawide`, `--cameras front`, `--cameras 0.4`, etc.
- **External LAN RTSP only:** `--no-camera`

*(Note: when running Rear + Front concurrently, the GS101 HAL requires logical camera IDs `0` and `1` rather than a physical rear sub-ID like `0.3` + `1`.)*

---

## Architecture

```text
+-----------------------------------------------------------------------------+
| Pixel 6 / 6 Pro (Debian 13 arm64, headless-phone)                           |
|                                                                             |
|  [Host: headless-frigate-camera.service]                                    |
|    Internal Camera ISP (/dev/lwis-*) — 1 CameraProvider, 1-2 sensors        |
|      -> headless-camera.py stream-multi (1280x720 NV12 per stream pipe)     |
|      -> 1-2x headless-mfc-encode.py (/dev/video7 DMA-BUF H.264)             |
|      -> 1-2x ffmpeg (-c:v copy, monotonic wall-clock RTSP push)             |
|            |                                                                |
|            v  rtsp://127.0.0.1:8554/<camera_name> (loopback only)           |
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

Measured live on Frigate `0.18.3` with stock `/cpu_model.tflite` compiled on-device to `/dev/abrolhos` and `1280×720` Exynos MFC H.264 streams:

| Metric | Measured Result |
| --- | --- |
| On-device model compile (`/cpu_model.tflite` → `.dgc`) | **0.71 s** (4.71 MiB cached binary) |
| Raw Tensor Edge TPU inference (`headless-tpu.py infer`, `power_state=7`) | **3.15 ms** (`318 FPS`, `1.24 ms` pure TPU compute) |
| End-to-end `TpuServeClient` burst latency (IPC + TPU + DMA-BUF) | **3.68 ms** (`~272 FPS`) |
| NumPy SSD box decode + per-class NMS | **0.15 ms / frame** |
| Single camera (`front` 720p → MFC → Frigate + TPU @ 5 FPS) | **0.78 W** (`782 mW`) total SoC ODPM, `4.5 mW` TPU, `28.0 °C` |
| Dual cameras (`ultrawide` `0.3` + `telephoto` `0.4` 720p → 2× MFC → Frigate + TPU) | **1.30 W** (`1305 mW`) total SoC ODPM, `4.5 mW` TPU, `14.6 ms` detect, `0.0` skipped FPS, `34.1 °C` |

---

## Quickstart

Clone or copy `examples/frigate/` onto your `headless-phone` Pixel 6 / 6 Pro and pick whichever camera(s) you want:

```bash
# Inspect your phone's logical and physical lenses first (optional):
sudo headless-camera.py setup
sudo headless-camera.py list-cameras

# Dual rear lenses: Ultrawide (0.3) + 4x Telephoto (0.4)
sudo bash examples/frigate/setup.sh --cameras ultrawide,telephoto

# Or Rear + Front simultaneously:
sudo bash examples/frigate/setup.sh --cameras rear,front

# Or custom Frigate camera names:
sudo bash examples/frigate/setup.sh --cameras yard=ultrawide,gate=telephoto

# Or external LAN RTSP cameras only (no internal camera):
sudo bash examples/frigate/setup.sh --no-camera
```

To switch cameras later (for example from `ultrawide,telephoto` to `rear,front`), re-run with `--force-config`:

```bash
sudo bash examples/frigate/setup.sh --cameras rear,front --force-config
```

Then open the authenticated Frigate Web UI in a browser on your LAN:

- **HTTPS (authenticated):** `https://<phone-ip>:8971` (the one-time initial `admin` password is printed in `docker logs frigate | grep -A4 'Created a default user'`)

*(Unauthenticated port `5000` is intentionally not published on host interfaces, and `go2rtc` RTSP port `8554` is bound to `127.0.0.1` only for the local camera publisher.)*

### Useful Options

```bash
# Custom resolution / framerate / bitrate per stream:
sudo bash examples/frigate/setup.sh --cameras ultrawide,telephoto --width 1280 --height 720 --fps 15 --bitrate 2000000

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
