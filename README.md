<div align="center">

<img src="alcedo_nvr/icon.png" width="96" alt="">

# Alcedo NVR

**Lean local NVR for Home Assistant – with a local AI that reviews every alarm.**

🇬🇧 English · [🇩🇪 Deutsch](README.de.md)

</div>

Alcedo (Latin for *kingfisher*) records **Reolink**, **INSTAR**, **Ring** (via RTSP) and any **RTSP** camera, lets a **local vision language model** decide whether an alarm is real, and exports confirmed alarms **locally**, via **SFTP/FTPS/FTP** or to **pCloud** through [pCloud Sync](https://github.com/DASO203/pcloud-sync-unofficial).

It runs as a Home Assistant **app** (formerly add-on) on the same machine – no extra VM.

| Repository | What | Install |
|---|---|---|
| **alcedo-nvr** (this) | the app: recording, detection, AI, export, web UI with timeline | Settings → Apps → add repository |
| **alcedo-nvr** → *Alcedo AI* | optional built-in local AI (installed by Alcedo itself when chosen in the AI guide) | – |
| [alcedo-nvr-integration](https://github.com/DASO203/alcedo-nvr-integration) | the integration: entities, events, media browser, pCloud hand-over | Marketplace |

## Screenshots

<p align="center"><img src="docs/images/live.jpg" alt="Live view"><br>Live view</p>

<table>
<tr><td width="50%" align="center" valign="top"><img src="docs/images/event.jpg" alt="Alarm with video and AI description"><br>Alarm with video and AI description</td><td width="50%" align="center" valign="top"><img src="docs/images/events.jpg" alt="All alarms"><br>All alarms</td></tr>
<tr><td width="50%" align="center" valign="top"><img src="docs/images/camera-settings.jpg" alt="Settings per camera"><br>Settings per camera</td><td width="50%" align="center" valign="top"><img src="docs/images/privacy-zones.jpg" alt="Privacy zones"><br>Privacy zones</td></tr>
<tr><td width="50%" align="center" valign="top"><img src="docs/images/storage-export.jpg" alt="Storage and export"><br>Storage and export</td><td width="50%" align="center" valign="top"><img src="docs/images/latest-events.jpg" alt="Choose what the live page shows"><br>Choose what the live page shows</td></tr>
</table>

<p align="center"><img src="docs/images/timeline.jpg" alt="Timeline of all cameras"><br>Timeline of all cameras</p>

<p align="center"><img src="docs/images/mobile.jpg" width="260" alt="On the phone"><br>On the phone</p>

More pictures of the dashboard, timeline card and media browser: [alcedo-nvr-integration](https://github.com/DASO203/alcedo-nvr-integration#screenshots).

<sub>The interface is the real one (app 0.9.28, integration 0.9.7), with demo data and [public domain photos](docs/images/CREDITS.md) as camera pictures.</sub>

## Highlights

- 📷 **Takes over cameras that already exist in Home Assistant** (Reolink integration, Generic camera / RTSP, ring-mqtt) – no second setup
- 🎥 Recording without re-encoding (`-c copy`): events with pre-roll, continuous, **on demand** (Ring / battery cameras) or off
- 🚨 Alarm sources: Reolink on-camera AI & motion, INSTAR alarm server, lightweight own motion detection, any HA sensor via `alcedo_nvr.trigger`
- 🧠 Local AI review with your rules in plain language (Ollama or OpenAI-compatible local servers)
- 🕒 **Timeline of all cameras** – in the app and as **dashboard card** (24 h / 3 d / 7 d), click to play
- ⏩ **Timelapse** of all alarms in a period with captions (camera, time, AI description)
- 📤 Export: local folder, SFTP (host key pinning / TOFU), FTPS, FTP
- 🧹 Retention by days **and** max. disk usage
- 🔐 Token-protected API, UI only via Home Assistant Ingress, passwords redacted from logs, no cloud, no telemetry

## Install

1. **Settings → Apps → App store → ⋮ → Repositories** → add `https://github.com/DASO203/alcedo-nvr`
2. Install **Alcedo NVR**, configure cameras, start
3. Install the [Alcedo NVR integration](https://github.com/DASO203/alcedo-nvr-integration) from the Marketplace – the app is discovered automatically

Full documentation: [alcedo_nvr/DOCS.md](alcedo_nvr/DOCS.md)

## License

MIT. Not affiliated with Reolink, INSTAR, Ring, Ollama or pCloud.
