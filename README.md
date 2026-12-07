# onvif-ptz-proxy

<p align="center">
  <img src="unraid/icon.png" alt="onvif-ptz-proxy icon" width="128" height="128">
</p>

A lightweight multi-camera ONVIF PTZ compatibility & **Frigate autotracking emulation** proxy (~20 MB RAM, ~0% idle CPU).

- **Container Registry (GHCR):** [`ghcr.io/jakezp/onvif-ptz-proxy`](https://github.com/jakezp/onvif-ptz-proxy/pkgs/container/onvif-ptz-proxy) (`linux/amd64` & `linux/arm64`)
- **Docker Images:** `ghcr.io/jakezp/onvif-ptz-proxy:latest` or pinned releases like `ghcr.io/jakezp/onvif-ptz-proxy:1.0.0`

---

## Why?

Many budget PTZ cameras (Cam720 / Jooan / NVT `JA-K12` / Netsee) and popular PTZ cameras like **Reolink** (`P830`, `RLC-823A`, `E1 Outdoor`, `TrackMix`) fail to work with Frigate's ONVIF PTZ controller or autotracking for three common reasons:

1. **Strict / broken ONVIF XML parsers (`ActionNotSupported`):**
   Python's `zeep` (used by Frigate's `onvif-zeep-async`) sends generic namespace prefixes like `ns0:GetCapabilities` and WS-Addressing `<wsa:*>` headers. Embedded camera ONVIF stacks reject `ns0:` with `400 ActionNotSupported` even though standard ONVIF prefixes (`tds:`, `trt:`, `tptz:`, `tt:`) work fine.
2. **Missing Frigate autotracking capabilities:**
   Frigate's PTZ autotracker strictly requires:
   - `RelativeMove` in **`TranslationSpaceFov`** (`pt-r-fov`)
   - `GetServiceCapabilities` returning **`MoveStatus="true"`**
   - `GetStatus` returning `Position.PanTilt` and accurately reporting `PanTilt=MOVING` during moves and `IDLE` once stopped
3. **Missing ONVIF preset support (`SetPreset` / `SetHomePosition` rejected):**
   Budget PTZ firmware often returns `ActionNotSupported` for ONVIF presets, preventing Frigate from returning to `home` after tracking ends.

`onvif-ptz-proxy` sits between Frigate and your cameras and handles all three transparently:
- **XML Normalization (`normalize_xml: true`):** Rewrites `ns0:`/`ns1:` prefixes to standard ONVIF prefixes, strips `<wsa:*>` headers, and rewrites `XAddr` URLs back through the proxy.
- **Autotracking Emulation (`emulate_autotracking: true`):** Advertises `TranslationSpaceFov` (in strict ONVIF XSD order), `MoveStatus="true"`, and `Position.PanTilt`, translates Frigate's FOV `RelativeMove(x, y)` calls into timed `ContinuousMove` + `Stop` commands (automatically splitting diagonal moves into single-axis pan-then-tilt steps via `sequential_axes: true`, since Reolink and Cam720/NVT firmware silently ignore diagonal `ContinuousMove`), compensates for motor startup inertia (`motor_deadband_seconds`), and reports accurate `MOVING`/`IDLE` state in `GetStatus`.
- **Virtual Home Preset (`emulate_home_preset: true`):** For cameras that reject ONVIF `SetPreset`/`SetHomePosition`, exposes a virtual `home` preset, tracks cumulative pan/tilt offsets from home, and executes the inverse `ContinuousMove` on `GotoPreset("home")`. Re-zero the virtual home anytime via `POST http://<proxy-ip>:8080/reset-home/<camera>`.

---

## Configuration (`config.yaml`)

Copy [`config.example.yaml`](config.example.yaml) to `/config/config.yaml`:

```yaml
advertise_host: "192.168.1.50"
health_port: 8080

cameras:
  # Example 1: Budget PTZ (NVT JA-K12 / Cam720 / Jooan)
  # Fixes zeep ns0: XML rejection + emulates autotracking & virtual 'home' preset
  - name: driveway_ptz
    enabled: true
    target_host: "192.168.1.101"
    target_port: 8899
    listen_port: 8899
    username: "admin"
    password: "your_camera_password"
    normalize_xml: true
    emulate_autotracking: true
    emulate_home_preset: true
    pan_fov_seconds: 1.4
    tilt_fov_seconds: 0.9
    pan_speed: 0.5
    tilt_speed: 0.5
    settle_seconds: 0.2
    preset_move_seconds: 2.5

  # Example 2: Reolink PTZ (e.g. P830 / RLC-823A / E1 Outdoor)
  # Uses camera's real hardware 'home' preset + emulates FOV RelativeMove & MoveStatus
  - name: backyard_ptz
    enabled: true
    target_host: "192.168.1.102"
    target_port: 8000
    listen_port: 8900
    username: "camera"
    password: "your_reolink_password"
    normalize_xml: false
    emulate_autotracking: true
    emulate_home_preset: false
    pan_fov_seconds: 1.2
    tilt_fov_seconds: 0.8
    pan_speed: 0.5
    tilt_speed: 0.5
    settle_seconds: 0.15
    preset_move_seconds: 2.5
```

Then point Frigate's `onvif:` block at the proxy IP and each camera's `listen_port`:

```yaml
cameras:
  driveway_ptz:
    onvif:
      host: 192.168.1.50
      port: 8899
      user: admin
      password: your_camera_password
      autotracking:
        enabled: true
        calibrate_on_startup: false
        zooming: disabled
        track:
          - person
        required_zones:
          - driveway_zone
        return_preset: home
        timeout: 20
        movement_weights: 0, 1, 0.2, 0.2, 1.15, 0

  backyard_ptz:
    onvif:
      host: 192.168.1.50
      port: 8900
      user: camera
      password: your_reolink_password
      autotracking:
        enabled: true
        calibrate_on_startup: true
        zooming: disabled
        track:
          - person
        required_zones:
          - backyard_zone
        return_preset: home
        timeout: 20
```

---

## Installation

Pre-built multi-arch Docker images (`linux/amd64`, `linux/arm64`) are published on GitHub Container Registry:
**[github.com/jakezp/onvif-ptz-proxy/pkgs/container/onvif-ptz-proxy](https://github.com/jakezp/onvif-ptz-proxy/pkgs/container/onvif-ptz-proxy)**

### Docker Compose (Recommended for non-Unraid)

```yaml
services:
  onvif-ptz-proxy:
    image: ghcr.io/jakezp/onvif-ptz-proxy:latest
    container_name: onvif-ptz-proxy
    restart: unless-stopped
    ports:
      - "8080:8080" # JSON status & /reset-home endpoint
      - "8899:8899" # Camera 1 ONVIF proxy port
      - "8900:8900" # Camera 2 ONVIF proxy port
    environment:
      TZ: UTC
      CONFIG_PATH: /config/config.yaml
      LOG_LEVEL: INFO
    volumes:
      - ./config:/config:rw
```

> Make sure `advertise_host` in `config.yaml` is set to the Docker host IP (or container IP if using `macvlan` / `network_mode: host`) that Frigate uses to reach the proxy.

### Docker CLI

```bash
docker run -d \
  --name onvif-ptz-proxy \
  --restart unless-stopped \
  -p 8080:8080 \
  -p 8899:8899 \
  -p 8900:8900 \
  -e CONFIG_PATH=/config/config.yaml \
  -e LOG_LEVEL=INFO \
  -v /path/to/onvif-ptz-proxy:/config:rw \
  ghcr.io/jakezp/onvif-ptz-proxy:latest
```

### Unraid

1. Download [`unraid/onvif-ptz-proxy.xml`](unraid/onvif-ptz-proxy.xml) into `/boot/config/plugins/dockerMan/templates-user/my-onvif-ptz-proxy.xml`.
2. Create `/mnt/user/appdata/onvif-ptz-proxy/config.yaml` based on [`config.example.yaml`](config.example.yaml).
3. Add the container from Unraid's **Docker → Add Container** template list and configure your `br0` IP or port mappings.

---

## Enabling & Tuning Autotracking Emulation

1. **Home preset:**
   - **Cameras with ONVIF presets (e.g. Reolink):** Save a real `home` preset on the camera (via the camera app or ONVIF `SetPreset`) and set `emulate_home_preset: false`. You can run Frigate's `calibrate_on_startup: true` once to auto-generate `movement_weights`, then switch it to `false` so restarts stay fast.
   - **Cameras without ONVIF presets (e.g. Cam720 / NVT JA-K12):** Point the camera at your desired home view, set `emulate_home_preset: true`, keep `calibrate_on_startup: false` in Frigate (so 30 calibration steps don't introduce stepper drift), and seed `movement_weights` (e.g. `0, 1, 0.2, 0.2, 1.15, 0`).
2. **Tune Half-FOV timing & stream-latency settle (`pan_fov_seconds`, `tilt_fov_seconds`, `settle_seconds`):**
   - In ONVIF `TranslationSpaceFov`, Frigate sends `pan = ((cx / W) - 0.5) * 2`, so **`x = 1.0` equals HALF a screen width** (center → edge = `50%` FOV), and `y = 1.0` equals **HALF a screen height**.
   - `pan_fov_seconds` = seconds of `ContinuousMove` at `pan_speed` to sweep **half** a horizontal screen width (`50% W`). Slightly under-shooting is smoother than overshooting.
   - `tilt_fov_seconds` = seconds to sweep **half** a vertical screen height (`50% H`). Set `tilt_fov_seconds: 0.0` on close-range/indoor cameras for smooth **pan-only** tracking (prevents tilting down toward feet).
   - **`settle_seconds` is critical:** Set it slightly higher than the camera's RTSP → Frigate video latency (typically `1.0`–`1.3s`). If `settle_seconds` is too short, Frigate sees stale pre-move frames and oscillates wildly.
   - If pan or tilt moves the opposite direction, set `invert_pan: true` or `invert_tilt: true`.

---

## Health, Status & Virtual Home API

- **Check status & live stats:**
  ```bash
  curl http://192.168.1.50:8080/status
  ```
- **Re-zero virtual home offset** (after manually nudging a camera with `emulate_home_preset: true`):
  ```bash
  curl -X POST http://192.168.1.50:8080/reset-home/driveway_ptz
  ```

---

## License

MIT
