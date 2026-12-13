# Frigate NVR on `headless-phone` (Pixel GS101 / Tensor G5 TPU + Internal Cameras, or Mainline External RTSP + Venus HW Decode)

Run a complete, self-contained **[Frigate NVR](https://frigate.video/)** on `headless-phone` — on **Pixel 6 / 6 Pro (GS101)** and **Pixel 10 Pro Fold (`rango` / Tensor G5)** with hardware Tensor Edge TPU + 1–2 internal cameras + hardware H.264 encoding, and on **mainline Qualcomm devices such as Google Pixel 4 (`flame`) and Sony Xperia 1 IV (`pdx223`)** running external LAN RTSP cameras with multi-core CPU or ONNX detection (plus automatic **Qualcomm Venus 5.4 `h264_v4l2m2m` hardware video decode** on `flame`):

> **Device compatibility note (GS101 vs. Pixel 10 Pro Fold `rango` vs. Pixel 4 `flame` & Xperia 1 IV `pdx223`):**
> - **Pixel 6 / 6 Pro (GS101, `raven` / `oriole`):** Full internal-camera + TPU turnkey support using `camera-ctl` ISP capture, Samsung Exynos MFC H.264 (`/dev/video7`), and Abrolhos Edge TPU (`tpu-ctl`, `/dev/abrolhos`).
> - **Pixel 10 Pro Fold (`rango` / Tensor G5 `lga`):** Full internal-camera + TPU turnkey support using `camera-ctl` Dublin ISP capture (all 5 lenses: `wide`, `ultrawide`, `telephoto`, `front_outer` `1.5`, `front_inner` `1.6`, plus concurrent 2-lens pairs), **Chips&Media WAVE6 VPU H.264 (`/dev/vpu`, `mfc-encode`, 77+ FPS 720p streaming with repeated SPS/PPS on every IDR)**, and **Buenos Edge TPU (`tpu-ctl`, `/dev/edgetpu-soc`, 280+ FPS `tpu-ctl serve` worker throughput)** — as well as `--no-camera` for external LAN RTSP cameras.
> - **Google Pixel 4 (`flame` / SM8150 mainline):** `setup.sh` auto-detects `--no-camera` + multi-core CPU (`--detector cpu`, live-verified ~45 ms inference on 4 Snapdragon 855 threads) **and** automatically passes the **Qualcomm Venus 5.4 hardware V4L2 M2M decoder** (`/dev/qcom-venus-decoder` → `/dev/video10` via a dedicated `/var/lib/headless-frigate/docker-compose.hwaccel.yml` override file so operator `docker-compose.override.yml` files are never overwritten, `--hwaccel v4l2m2m-h264`, with `--hwaccel v4l2m2m-hevc` or `--hwaccel none` available) into the unprivileged Frigate container.
> - **Sony Xperia 1 IV (`pdx223` / SM8450 mainline):** `setup.sh` auto-detects the missing Pixel accelerators and configures `--no-camera` with multi-core CPU (`--detector cpu`) or ONNX (`--detector onnx`) detection.

1. **Pixel GS101 & Tensor G5 — Google Tensor Edge TPU (`/dev/abrolhos` or `/dev/edgetpu-soc`)** as a drop-in Coral TPU replacement via Frigate's built-in `type: zmq` IPC detector (`zmq_ipc.py`) — **no custom Docker image, no privileged container, no TPU device passthrough, and no external model downloads**.
2. **Pixel GS101 & Tensor G5 — Up to 2 simultaneous internal phone cameras** driven inside a single `CameraProvider` process (`camera-ctl`, zero Android init), each hardware-encoded to H.264 on **Samsung Exynos MFC (`/dev/video7`)** or **Chips&Media WAVE6 VPU (`/dev/vpu`)** (`mfc-encode`), and published to Frigate's built-in `go2rtc` server over loopback RTSP.
3. **Any `headless-phone` device (including Sony Xperia 1 IV / `pdx223`) — External LAN RTSP IP cameras** using Frigate's built-in multi-core TFLite CPU detector (`--detector cpu`, auto-selected when no Tensor Edge TPU is present, using Frigate's bundled `/cpu_model.tflite` with zero extra downloads) or ONNX (`--detector onnx`).

---

## Available Internal Sensors & Hardware Concurrency

The Pixel 6 Pro (`raven`) exposes 4 physical image sensors through the GS101 Google Camera HAL (`sudo camera-ctl list-cameras`):

| Alias | HAL Spec | Sensor | Lens / Facing | Max Resolution |
| --- | --- | --- | --- | --- |
| `wide` | `0.2` | Samsung GN1 (50 MP) | Rear wide (`6.81 mm`) | `4080×3072` |
| `ultrawide` | `0.3` | Sony IMX386 (12 MP) | Rear ultrawide (`2.35 mm`) | `4032×3016` |
| `telephoto` / `tele` | `0.4` | Sony IMX586 (48 MP) | Rear 4× periscope (`19.00 mm`) | `4000×3000` |
| `rear` | `0` | Rear logical multi-cam | Rear (auto-select) | `4080×3072` |
| `front` | `1` | Sony IMX663 (11 MP) | Front (`2.74 mm`) | `3264×2448` |

**GS101 ISP concurrency limit:** The hardware ISP supports **up to 2 simultaneous active sensors** inside a single `CameraProvider` process (attempting 3+ sensors is rejected by the HAL, and two separate OS processes cannot share `/dev/lwis-*` — enforced by `/run/headless-camera/.hw.lock`). Every 2-camera combination below is verified live on GS101 (originally at `1280×720`; full-sensor 4:3 `1600×1200 @ 10 fps` with H.264 High+CABAC and decoupled `960×720` detection is now the default):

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
|  [Host: frigate-camera.service]                                    |
|    Internal Camera ISP (/dev/lwis-*) — 1 CameraProvider, 1-2 sensors        |
|      -> camera-ctl stream-multi (1600x1200 NV12 @ 10fps per pipe)           |
|      -> 1-2x mfc-encode (/dev/video7 DMA-BUF H.264 High+CABAC)              |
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
|  [Host: frigate-tpu.service]                                       |
|    tpu-zmq-bridge.py (auto-compiles SSD or INT8 YOLO .tflite -> .dgc)       |
|      -> tpu-ctl serve (/dev/abrolhos Google Tensor Edge TPU)        |
|      -> Vectorized NumPy SSD / YOLO box decode + per-class NMS (<0.5 ms)    |
+-----------------------------------------------------------------------------+
```

### Why this design is clean

- **Stock Frigate image:** Uses upstream `ghcr.io/blakeblackshear/frigate:stable` unmodified without `--privileged`.
- **Zero blob or model redistribution:** On first startup, Frigate transfers its own bundled `/cpu_model.tflite` (320×320 INT8 MobileDet COCO) over the local ZMQ socket to `tpu-zmq-bridge.py`, which strips CPU post-processing and compiles it natively on-device into an Abrolhos `.dgc` binary (~0.71 s one-time compile, cached under `/var/lib/headless-frigate/models/`).
- **Zero Android init or daemons:** Both `tpu-ctl` and `camera-ctl` read only from the phone's own read-only `super` and `/vendor` partitions inside private `unshare -m` mount namespaces.

---

## Measured Performance (Pixel 6 Pro / `raven`, 512 GiB UFS)

Measured live on Frigate `0.18.3` with stock `/cpu_model.tflite` compiled on-device to `/dev/abrolhos` in short indoor `1280×720` benchmark runs (power from ODPM, battery/ambient temperature baseline; see below for sustained 24/7 dual-stream SoC thermals):

| Metric | Measured Result |
| --- | --- |
| On-device model compile (`/cpu_model.tflite` → `.dgc`) | **0.71 s** (4.71 MiB cached binary) |
| Raw Tensor Edge TPU inference (`tpu-ctl infer`, `power_state=7`) | **3.15 ms** (`318 FPS`, `1.24 ms` pure TPU compute) |
| End-to-end `TpuServeClient` burst latency (IPC + TPU + DMA-BUF) | **3.68 ms** (`~272 FPS`) |
| NumPy SSD box decode + per-class NMS | **0.15 ms / frame** |
| Single camera (`front` 720p → MFC → Frigate + TPU @ 5 FPS) | **0.78 W** (`782 mW`) total SoC ODPM, `4.5 mW` TPU, `28.0 °C` |
| Dual cameras (`ultrawide` `0.3` + `telephoto` `0.4` 720p → 2× MFC → Frigate + TPU) | **1.30 W** (`1305 mW`) total SoC ODPM, `4.5 mW` TPU, `14.6 ms` detect, `0.0` skipped FPS, `34.1 °C` |

### Default 4:3 Capture, Decoupled Detection & Thermal Trade-offs

By default, `setup.sh` captures and encodes at full-sensor 4:3 **`1600×1200 @ 10 fps`** (**`3 Mbps`**, `gop = 20`, H.264 High Profile + CABAC + 8×8 DCT, leaving B-frames disabled for low-latency WebRTC/MSE) and decouples Frigate's `detect` stream to exact-4:3 **`960×720 @ 5 fps`** (`--detect-width` / `--detect-height`). Live view and recordings keep the full `1600×1200` sensor frame (+56% pixels vs `1280×960`, with no 16:9 vertical crop), while decoupled detection cuts `frigate.process` CPU ~35–40% and keeps snapshots and object crops crisp. Compared to higher-rate dual-stream configs (`15 fps` / full-frame detection at ~91–93 °C), this drops sustained dual-stream Pixel 6 Pro SoC junction temperatures to ~77–79 °C.

When custom capture dimensions are passed without `--detect-width` / `--detect-height`, `setup.sh` auto-derives an even aspect-preserving detect size (matching capture dimensions if `<= 960` wide, or scaling width to `960` otherwise).

| Mode (Dual-Stream) | Capture / Record | Default Detect | Notes & Thermal Trade-off |
| --- | --- | --- | --- |
| Cool / low-bandwidth | `1280×960 @ 10 fps` | `960×720` | Lowest ISP + MFC load and coolest operation while keeping full 4:3 vertical FOV. |
| **Default sweet spot** | **`1600×1200 @ 10 fps`** (`3 Mbps`) | **`960×720`** | +56% pixels vs `1280×960`; sustained dual-stream Pixel 6 Pro SoC ~77–79 °C (down from ~91–93 °C at higher capture/detect loads). |
| Smoother motion | `1600×1200 @ 12 fps` | `960×720` | Same 4:3 detail with 20% higher cadence (`gop = 24`) and modestly warmer sustained thermals. |
| High-detail inspection | `2048×1536 @ 10 fps` | `960×720` | Highest detail for distant subjects; substantially warmer in dual-stream mode — best for single-camera setups or active/heatsink cooling. |

> **Upgrading from older `1280×720` installs:** Re-running `setup.sh` preserves an existing `/var/lib/headless-frigate/config/config.yml` unless `--force-config` is passed. When upgrading to the 4:3 defaults, pass `--force-config` (or manually update `detect.width: 960` / `detect.height: 720` in `config.yml`) so detection frames match the 4:3 stream instead of stretching to 16:9.
>
> **Frigate 0.18 Live Dashboard note:** Frigate 0.18 snaps 4:3 camera tiles into 16:9 boxes on the Live Dashboard (addressed upstream in [`blakeblackshear/frigate#23153`](https://github.com/blakeblackshear/frigate/issues/23153) for post-0.18 releases). Single-camera live views, snapshots, and recordings render the full native 4:3 frame without cropping.

---

## Quickstart

Clone or copy `examples/frigate/` onto your `headless-phone` Pixel 6 / 6 Pro and pick whichever camera(s) you want:

```bash
# Inspect your phone's logical and physical lenses first (optional):
sudo camera-ctl setup
sudo camera-ctl list-cameras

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
# Custom resolution / detect resolution / framerate / bitrate per stream (--force-config updates existing config.yml):
sudo bash examples/frigate/setup.sh --cameras ultrawide,telephoto \
  --width 1600 --height 1200 --detect-width 960 --detect-height 720 \
  --fps 10 --bitrate 3000000 --force-config

# Check service and detector health:
systemctl status frigate-tpu.service frigate-camera.service
docker exec frigate curl -s http://127.0.0.1:5000/api/stats | python3 -m json.tool
sudo tpu-ctl status
sudo power-metrics --interval 3
```

### Non-Pixel / Sony Xperia 1 IV (`pdx223`) External RTSP NVR

On non-GS101 devices without a Google Tensor Edge TPU or GS101 internal camera HAL (such as the 8-core Snapdragon 8 Gen 1 Sony Xperia 1 IV / `pdx223`), `setup.sh` automatically detects the missing GS101 accelerators, skips `tpu-ctl`/`camera-ctl`/`mfc-encode` and host systemd bridges, enables `--no-camera` mode, and configures Frigate's built-in multi-core TFLite CPU detector (`type: cpu`, bundled `/cpu_model.tflite`, zero extra model downloads):

```bash
# Single external LAN RTSP camera (auto-selects CPU detector with 4 threads):
sudo bash examples/frigate/setup.sh --no-camera \
  --rtsp-camera front=rtsp://user:pass@192.168.1.50:554/stream1

# Multiple external RTSP cameras with tuned CPU thread count (e.g. 6 threads on 8-core SM8450):
sudo bash examples/frigate/setup.sh --no-camera \
  --cpu-threads 6 \
  --rtsp-camera front=rtsp://user:pass@192.168.1.50:554/stream1 \
  --rtsp-camera backyard=rtsp://user:pass@192.168.1.51:554/stream1

# Or use Frigate's ONNX detector plugin with an ONNX model already placed under
# /var/lib/headless-frigate/config/model_cache/ (mounted at /config/model_cache/ inside the container):
sudo bash examples/frigate/setup.sh --no-camera --detector onnx \
  --onnx-model-path /config/model_cache/yolov9-t-320.onnx \
  --onnx-model-type yolo-generic --onnx-width 320 --onnx-height 320 \
  --rtsp-camera front=rtsp://user:pass@192.168.1.50:554/stream1

# Running --detector onnx WITHOUT --onnx-model-path (and without an existing active model.path)
# renders a template config.yml with a commented model: block and skips `docker compose up -d`
# so Frigate does not crash-loop before you place your ONNX model:
sudo bash examples/frigate/setup.sh --no-camera --detector onnx \
  --rtsp-camera front=rtsp://user:pass@192.168.1.50:554/stream1
```

When `--detector onnx` stops in template mode, place your ONNX model under `/var/lib/headless-frigate/config/model_cache/` (container path `/config/model_cache/<model>.onnx`; or mount `/var/lib/headless-frigate/models/` if storing models there), uncomment the `model:` block in `/var/lib/headless-frigate/config/config.yml`, and run `sudo docker compose -f /var/lib/headless-frigate/docker-compose.yml up -d` — or re-run `setup.sh` with `--detector onnx --onnx-model-path /config/model_cache/<model>.onnx --force-config`.

Re-run with `--force-config` whenever you add or change `--rtsp-camera`, `--detector`, `--cpu-threads`, or `--onnx-*` flags on an existing installation. To keep RTSP credentials private on the host, `setup.sh` restricts `/var/lib/headless-frigate/config` to `0700` and `/var/lib/headless-frigate/config/config.yml` to `0600`.

### Adding External LAN RTSP Cameras

You can pass `--rtsp-camera NAME=rtsp://...` (repeatable) directly to `setup.sh`, or edit `/var/lib/headless-frigate/config/config.yml` and add entries under `cameras:` (see the commented `front_door` template in [`config.yml`](config.yml)), then restart Frigate:

```bash
sudo docker compose -f /var/lib/headless-frigate/docker-compose.yml restart frigate
```

Because the Google Tensor Edge TPU sustains **~270–300 FPS** on MobileDet COCO and INT8 YOLOv9-s, a single Pixel 6 / 6 Pro can serve object detection for **dozens of 5 FPS camera feeds** simultaneously.

### Using Custom INT8 YOLO Models (YOLOv9 / YOLOv8 / YOLO11)

`tpu-zmq-bridge.py` automatically inspects uploaded `.tflite` models with `tpu-ctl inspect` and supports both Frigate's bundled SSD MobileDet and **uncompiled full-INT8 YOLO** models — compiling them natively to Abrolhos `.dgc`, caching them under `/var/lib/headless-frigate/models/`, and hot-swapping cleanly when you change `model.path` in `config.yml` (no `frigate-tpu.service` restart needed unless `--model` is pinned).

Supported INT8 YOLO output layouts (with automatic `uint8` ↔ `int8` input quantization conversion and automatic logit-vs-probability class score detection):

- **Split direct-distance heads (`split_dist`):** 2 or 3 tensors — `[1, N, 4]` grid-unit LTRB distances (scaled by anchor strides `8, 16, 32`) + `[1, N, C]` class logits/probs (+ optional `[1, N, 1]` auxiliary tensor; multiplied as objectness when named `*obj*`, otherwise ignored), e.g., EdgeTPU-friendly `yolov9-s-relu6` / `DualDDetectSlim`.
- **Split DFL heads (`split_dfl`):** 2 or 3 tensors — `[1, N, 64]` 16-bin DFL + `[1, N, C]` classes (+ optional `[1, N, 1]` objectness/auxiliary tensor).
- **6-tensor multi-scale NHWC heads (`split_6t`):** 3 stride scales (`8, 16, 32`) with separate `[1, H, W, 4|64]` box and `[1, H, W, C]` class heads.
- **Single-tensor Ultralytics exports (`single`):** anchor-free pre-NMS `[1, 4+C, N]` or `[1, N, 4+C]` (`cx, cy, w, h` + class scores). *(End-to-end NMS exports like `[1, 300, 6]` and anchor-based YOLOv5 exports are rejected.)*

> **Important:** Provide an **uncompiled** full-INT8 `.tflite` model, **not** a USB Coral `*_edgetpu.tflite` file. Coral-compiled models wrap the graph in `edgetpu-custom-op`, which cannot compile for Google Tensor Abrolhos (and `tpu-zmq-bridge.py` rejects them with an explicit error). You can inspect any `.tflite` before deploying with `tpu-ctl inspect /path/to/model.tflite`.

To switch Frigate to a custom INT8 YOLO model (verified live on Pixel 6 Pro with 320×320 INT8 `yolov9-s-relu6`: **2.1 s** compile, **1.40 ms** pure TPU / **3.38 ms** wall / **~296 FPS**, and **~12.8 ms** Frigate end-to-end — faster than MobileDet with dramatically fewer foliage/shadow false positives):

1. Copy your uncompiled INT8 `.tflite` and matching label file into `/var/lib/headless-frigate/config/models/` (which is mounted at `/config/models/` inside the Frigate container).
2. Point `model:` in `/var/lib/headless-frigate/config/config.yml` at them and restart Frigate:

```yaml
model:
  path: /config/models/yolov9-s-relu6_320_int8.tflite
  width: 320
  height: 320
  labelmap_path: /config/models/labels.txt
```

```bash
sudo docker compose -f /var/lib/headless-frigate/docker-compose.yml restart frigate
```

Frigate transfers the new `.tflite` over the local ZMQ socket on startup, `frigate-tpu.service` compiles and loads it automatically, and subsequent restarts load straight from cache.

*(Cache note: Frigate's ZMQ model handshake keys cached models by filename under `/var/lib/headless-frigate/models/`. If you retrain and overwrite a `.tflite` in place with the same filename, rename it with a new version suffix — recommended — or delete the matching `/var/lib/headless-frigate/models/<stem>.*` files before restarting Frigate so the new weights are uploaded and compiled.)*

---

## Teardown

Stop Frigate and remove the host systemd units (preserves recorded media and config under `/var/lib/headless-frigate`):

```bash
sudo bash examples/frigate/setup.sh --teardown
```

To also remove ephemeral TPU/camera runtime directories and recorded media:

```bash
sudo camera-ctl teardown
sudo tpu-ctl teardown
sudo rm -rf /var/lib/headless-frigate
```
