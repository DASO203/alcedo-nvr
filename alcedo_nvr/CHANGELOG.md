# Changelog

## 0.5.0 - 2026-12-01

- **What an alarm keeps - per camera** (`capture`): *video* (clip with pre-roll), *images* (picture series: up to 10 pictures, one per second while the alarm lasts - no recorder runs, saves storage and CPU) or *both* (default). Exports (local / SFTP / FTP) follow the choice. New API `GET /api/events/{id}/images/{n}.jpg`; events carry `images` and `capture`.
- **New web UI** in a dark glass design: overview with live tiles, timeline, event browser with clip player and picture gallery, camera management.
- **Camera guide in the web UI**: add a camera with name, address and login - the app recognises Reolink (incl. recorders), INSTAR and RTSP cameras - then choose video / pictures / both, recording, detection and objects. Cameras added this way or from Home Assistant can be edited (`PATCH /api/cameras/{id}`) and removed in the UI.
- Behaviour change: with the default *both* an alarm now keeps a picture series instead of a single snapshot (also in exports).

## 0.4.0 - 2026-12-01

- **Camera recognition** for the guided "add a camera" of the integration: new API `POST /api/cameras/probe` (`address`, `username`, `password`). Recognises Reolink cameras and recorders (model, channels, H.264 / H.265 stream path) and INSTAR cameras via their HTTP API, otherwise tries common RTSP paths (Tapo, Hikvision, Dahua, ...) with ffprobe. Reports a missing RTSP stream (e.g. RTSP switched off in Reolink cameras), a wrong login or an unreachable camera. Only the given host is contacted; passwords are never logged.

## 0.3.0 - 2026-11-25

- **Cameras from Home Assistant**: new API `GET/POST /api/cameras`, `DELETE /api/cameras/{id}`. The integration takes over cameras from the Reolink integration, Generic camera, ring-mqtt and other RTSP cameras without entering them again. Stored in `/data/cameras.json`; the cameras restart internally when the list changes.
- Camera ids transliterate umlauts ("Haustür" → `haustuer`)

## 0.2.0 - 2026-11-25

- **Timelapse** of all events in a period (24 h, week, ...): clips sped up with captions (camera, time, AI description), cached per event, rendered with low CPU priority
- Timeline API for arbitrary ranges (up to 31 days), used by the new dashboard card of the integration
- **Ring**: the live stream is only opened during an event (opening it interrupts Ring's motion detection and drains batteries); otherwise the last image is shown
- Fixed: timelapse captions containing "%"

## 0.1.0 - 2026-11-25

- First release: recording without re-encoding (events / continuous / on demand / off)
- Reolink AI & motion polling, INSTAR alarm server hook, own motion detection, generic webhook
- Ring cameras via RTSP (ring-mqtt) with on-demand recording
- Local AI alarm review (Ollama / OpenAI-compatible)
- Export: local folder, SFTP, FTPS, FTP
- Retention by days and disk usage
- Web UI with events and timeline of all cameras
- Supervisor discovery for the Alcedo NVR integration
