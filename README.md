# onvif-ptz-proxy

A lightweight multi-camera ONVIF PTZ compatibility & **Frigate autotracking emulation** proxy.

## Why?

Many budget PTZ cameras (Cam720 / Jooan / NVT `JA-K12` / Netsee) and popular PTZ cameras like **Reolink** (`P830`, `RLC-823A`, `E1 Outdoor`, `TrackMix`) fail to work properly with Frigate's ONVIF PTZ controller or autotracking for two common reasons:

1. **Strict / broken ONVIF XML parsers (`ActionNotSupported`):**
   Python's `zeep` (used by Frigate's `onvif-zeep-async`) sends generic namespace prefixes like `ns0:GetCapabilities` and WS-Addressing `<wsa:*>` headers. Embedded camera ONVIF stacks reject `ns0:` with `400 ActionNotSupported` even though standard ONVIF prefixes (`tds:`, `trt:`, `tptz:`, `tt:`) work fine.
2. **Missing Frigate autotracking capabilities:**
   Frigate's PTZ autotracker strictly requires:
   - `RelativeMove` in **`TranslationSpaceFov`** (`pt-r-fov`)
   - `GetServiceCapabilities` returning **`MoveStatus="true"`**
   - `GetStatus` accurately reporting `PanTilt=MOVING` during moves and `IDLE` once stopped

`onvif-ptz-proxy` sits between Frigate and your cameras (~20 MB RAM, ~0% idle CPU) and handles both transparently:
- **XML Normalization (`normalize_xml: true`):** Rewrites `ns0:`/`ns1:` prefixes to standard ONVIF prefixes, strips `<wsa:*>` headers, and rewrites `XAddr` URLs back through the proxy.
- **Autotracking Emulation (`emulate_autotracking: true`):** Advertises `TranslationSpaceFov` and `MoveStatus="true"`, translates Frigate's FOV `RelativeMove(x, y)` calls into timed `ContinuousMove` + `Stop` commands, and reports accurate `MOVING`/`IDLE` state in `GetStatus`.
- **Virtual Home Preset (`emulate_home_preset: true`):** For budget cameras that reject ONVIF `SetPreset`/`SetHomePosition`, exposes a virtual `home` preset, tracks cumulative pan/tilt movement offsets from home, and executes the inverse `ContinuousMove` on `GotoPreset("home")`. Re-zero the virtual home anytime via `POST http://<proxy-ip>:8080/reset-home/<camera>`.

---

## Configuration (`config.yaml`)

Copy [`config.example.yaml`](config.example.yaml) to `/config/config.yaml`:

```yaml
advertise_host: "192.168.1.143"
health_port: 8080

cameras:
  - name: garage
    enabled: true
    target_host: "192.168.4.187"
    target_port: 8899
    listen_port: 8899
    username: "admin"
    password: "your_password"
    normalize_xml: true
    emulate_autotracking: false

  - name: pool_ptz
    enabled: true
    target_host: "192.168.4.14"
    target_port: 8000
    listen_port: 8900
    username: "camera"
    password: "your_password"
    normalize_xml: false
    emulate_autotracking: true
    pan_fov_seconds: 1.2
    tilt_fov_seconds: 0.8
    pan_speed: 0.5
    tilt_speed: 0.5
    settle_seconds: 0.15
    preset_move_seconds: 2.5
```

Then point Frigate's `onvif:` block at the proxy IP and the camera's `listen_port`:

```yaml
cameras:
  garage:
    onvif:
      host: 192.168.1.143
      port: 8899
      user: admin
      password: your_password
```

---

## Enabling & Calibrating Autotracking Emulation

1. **Save a real `home` preset on the camera** (via the camera's app, `reostream`, or ONVIF `SetPreset`) — required so Frigate can return to home without mechanical drift.
2. Set `emulate_autotracking: true` for that camera in `config.yaml` and restart `onvif-ptz-proxy`.
3. Tune `pan_fov_seconds` and `tilt_fov_seconds`:
   - `pan_fov_seconds` = how many seconds of `ContinuousMove` at `pan_speed` sweeps **one full horizontal screen width** (FOV).
   - `tilt_fov_seconds` = how many seconds at `tilt_speed` sweeps **one full vertical screen height** (FOV).
   - Start with `pan_fov_seconds: 1.2`, `tilt_fov_seconds: 0.8`, `pan_speed: 0.5`. If the camera overshoots a person, lower the seconds; if it undershoots, raise them.
   - If the camera pans/tilts the opposite direction, set `invert_pan: true` or `invert_tilt: true`.
4. Enable `autotracking` in Frigate with `calibrate_on_startup: true`, `zooming: disabled`, and `return_preset: home`.

> **Note on emulated autotracking physics:** Timed `ContinuousMove` works best on smooth-motor PTZs (like Reolink) and reasonably well on budget stepper PTZs (like Cam720), though cheap stepper motors have more start/stop inertia (~150–300 ms) and often ignore speed magnitude. Saving a real `home` preset on the camera is essential to prevent long-term drift.

---

## Unraid Installation

Download [`unraid/onvif-ptz-proxy.xml`](unraid/onvif-ptz-proxy.xml) into `/boot/config/plugins/dockerMan/templates-user/my-onvif-ptz-proxy.xml`, create `/mnt/cache/appdata/onvif-ptz-proxy/config.yaml`, and add the container from Unraid's **Docker → Add Container** template list.

Check live status anytime at `http://<proxy-ip>:8080/status`.
