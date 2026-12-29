# Changelog

## 0.9.28 - 2026-12-29

- **Choose what "Latest events" shows** (gear next to *Latest events* on the live page, or *Settings → Live page*): alarms, alarms still being reviewed, and what the AI rejected. New default: **alarms only**.
- **Latest events follow the camera's setting**: an alarm of a camera set to video appears there once its video is ready, not with just a picture before; alarms without a video are only listed under *Events*. Ring alarms are still shown with just a picture. Can be switched off in the same place.
- **Fix: alarms cut off by a restart were never finished.** Every restart of the cameras (e.g. after saving settings) left running alarms without a video, not exported, and "No alarm" or "Reviewing" stayed in the list. They are now finished after the restart: the video is built from what was recorded, and alarms the AI rejected are deleted. Alarms left over by older versions are cleaned up at the first start; their recordings are gone, so they stay without a video.

## 0.9.27 - 2026-12-28

- **Current Ollama models in the AI guide**: the recommended downloads are now `qwen3.5:4b` (most systems), `qwen3.5:9b` (most reliable, 16 GB RAM or a graphics card), `qwen3.5:2b` (small computers) and `gemma4:e4b` (alternative from Google) instead of Qwen2.5-VL and Gemma 3. The default model of new installations is `qwen3.5:4b`. Models already in use stay as they are.
- **Ollama: thinking models answer at once** - Qwen3.5 and Gemma 4 no longer "think" before their verdict (faster, and the answer no longer runs out of room). An older Ollama that does not know the switch gets the request without it.
- The recommended downloads in the guide were described in German; they are in English now like the rest of the web UI.

## 0.9.26 - 2026-12-28

- **AI guide: Qwen3.5 9B** (needs Alcedo AI 0.5.0) - the most reliable built-in model, recommended for computers with 8 cores and 16 GB RAM (6.6 GB download, about 8 GB RAM in use, about twice as slow as Qwen3.5 4B).
- Moondream 2 and Qwen2.5-VL 3B are marked **Outdated** in the model choice; they stay available for installations that use them.

## 0.9.25 - 2026-12-28

- **Only real alarms are kept.** Alarms the local AI says are no alarm (rain, animals, shadows, headlights ...) are deleted as soon as its verdict is in: no clip is built, the pictures go, and they no longer appear in the event list or the timeline. On a rainy night that saved a lot of disk space. Alarms the AI could not review (paused, timed out, unreachable) still count as alarms and stay. Rejected alarms kept by older versions are deleted at the next storage check (within 5 minutes); copies already at an export target stay there.
- New option **Keep alarms the AI rejected** (*Settings → Export of alarms*, `keep_rejected`, off by default) for the old behaviour.

## 0.9.24 - 2026-12-20

- **pCloud in the web UI** (*Settings → pCloud*, needs the Alcedo NVR integration 0.9.7): whether uploads are on and work, **what** goes to pCloud (confirmed or all alarms), **where** (the full pCloud folder), what happens to the copy on this disk, the number of uploads, the last upload and the last error, and how many alarms are in pCloud or wait for their upload.
- **Warning when pCloud Sync uploads the recording folder as well**: if one of its watch folders contains Alcedo's folder (e.g. all of `/media`), the web UI lists which folders go where in pCloud - the short buffer before alarms and a second copy of the alarms - and which exclude pattern leaves them out. It also warns if pCloud Sync would delete Alcedo's files after its upload.
- Each alarm says whether it is in pCloud (and in which folder) or waits for its upload.
- **Link Home Assistant sensors to a camera** (camera → *Settings → Alarms from Home Assistant*, needs the Alcedo NVR integration 0.9.7): any motion sensor, doorbell, person / vehicle detection or event entity of any integration (Ring, ring-mqtt, Reolink, Zigbee, templates ...) starts the camera's alarms - e.g. a motion sensor in the garden for a camera without its own alarms. Sensors linked automatically (same device) are listed too.
- **Alcedo's motion detection on the stream can be switched off** per camera: then only the linked sensors (and the camera's own alarms) start alarms.
- **A Ring stream from ring-mqtt added as a normal camera** is recognised: Ring's motion and doorbell sensors start its alarms, and the camera settings explain why it should be added as a Ring camera (as a normal camera the stream stays open all the time, which pauses Ring's own motion detection - odd or missing alarms).

## 0.9.23 - 2026-12-17

- **Old files go by their date, not their name.** The retention only deleted what it recognised: recording segments by the time in their name and the files an alarm in the database lists. Everything else stayed for good - pictures and clips of an alarm interrupted by a restart, leftovers (`.part.mp4`) of a clip being built, files from before the event database was reset, files with other names. They counted towards Alcedo's share of the disk, so "disk full" kept cutting the newest continuous recordings instead. Now every file below the storage folder that was last changed before "Keep recordings" is deleted (alarm folder: 7 days at least, for the list pictures), and empty folders with it. Untouched: the export folder and the files of alarms still kept locally (e.g. waiting for their pCloud upload). The log says how many files went and from which folder.

## 0.9.22 - 2026-12-16

- **The small list pictures go after 7 days**: alarms kept only at the export target kept a small local picture (480 px) for the event list for good. It is now deleted 7 days after the alarm - or at the end of "Keep recordings" if that is longer. The alarm stays in the list and is still played from the export target, just without a picture of its own (like older alarms found at the export target).

## 0.9.21 - 2026-12-16

- **Fix: with "Only at the export target - right away" the alarm pictures were never deleted.** The video went as soon as it reached the export target, but the full size alarm picture should follow at the end of "Keep recordings" - Alcedo no longer looked at these alarms, so their pictures (several hundred kB each) stayed for good. They are now deleted after "Keep recordings"; existing ones go with the first retention run after the update. Only the small list picture (480 px) stays, so the alarm can still be found and played from the export target.
- **Recordings of removed or renamed cameras are deleted** after "Keep recordings" (they were never touched again), and count for "disk full" as well. Empty day folders are removed.
- The log says when an alarm stays local after "Keep recordings" because an export target does not have it yet (e.g. a pCloud upload is missing), and no longer writes "Exported ... to" without a target.

## 0.9.20 - 2026-12-16

- **Choose the model of Alcedo AI** (needs Alcedo AI 0.4): the AI guide (*Settings → Local AI review → Alcedo AI*) lists Qwen3.5 0.8B, Moondream 2, Qwen3.5 2B, Qwen2.5-VL 3B and Qwen3.5 4B with download size, memory in use and speed. It shows this computer's cores and memory and marks the model **recommended for it** (up to 2 cores or under 6 GB RAM: Qwen3.5 0.8B; from 8 cores and 12 GB: Qwen3.5 4B; otherwise Qwen3.5 2B); models that need more memory than the computer has are marked. While a newly chosen model downloads, alarms are kept without an AI verdict.
- **Uninstall models**: installed models show their size on disk and can be uninstalled in the guide (not the one in use).

## 0.9.19 - 2026-12-15

- **Fix: a recorder that hangs is restarted.** After a camera restarted (seen with an INSTAR at its daily restart), the new recorder kept the connection open but received no pictures and wrote nothing - for half an hour no alarm of this camera got a video ("no video - ... ended before the alarm"). ffmpeg's own timeout only fires when no data arrives at all. Alcedo now watches every recorder: one that wrote nothing for a minute (Ring: two, its stream starts slowly) is restarted, and the log says so.
- The log no longer calls an alarm the AI did not review "reviewed in 0.0s: ALARM (0%)" - it says "not reviewed by the AI (reason) - kept as alarm".

## 0.9.18 - 2026-12-13

- **Fix: alarms of continuously recording cameras (e.g. INSTAR, Reolink) got no video, only their picture.** The clip was put together a fixed time after the alarm - but a copied camera stream can only start a new recording segment at a key frame, so with a camera that sends key frames rarely the segment holding the alarm was still open and was left out. Alcedo now waits until that segment is closed (up to 2 minutes), and recordings write their data every 2 seconds instead of only at key frames - a running segment can be used as written so far when it does not close in time.
- Recording segments without pictures (a stream that stopped right away) are left out - one of them made the whole clip fail ("Invalid data found", seen with Ring).
- An alarm without video now says why in the log ("Event ...: no video - ..."): no recording at all, a gap in the recording, or segments without pictures.

## 0.9.17 - 2026-12-12

- **Clips start at the alarm**: a clip was put together from whole recording segments (10 s each) and so began up to a segment before the alarm's pre-roll - the video showed an earlier moment than its picture (e.g. picture 4:51, video from 4:49). Clips are now cut to *pre-roll ... post-roll* (without re-encoding: the cut lands on the key frame just before, a second or two of lead at most). Recordings played from the timeline are cut the same way.
- **Recording test in "Check stream"**: after the stream opened, Alcedo records 15 seconds like the recorder (copied, nothing decoded) and reports pictures received, lost packets and the bitrate. Blocky, smeared recordings while the camera's own app looks fine almost always mean the stream does not arrive completely - the camera app switches to a smaller stream on a weak connection, a recording does not. The test then says what helps (cable, repeater, lower main stream bitrate).
- The privacy-zone scene check decodes key frames only (a fraction of the CPU on small machines).

## 0.9.16 - 2026-12-11

- **"Keep recordings" decides where an alarm is played from**:
  - Within the days set there, alarms stay here and are played locally (as they are exported right away when an export is set up - an off-site copy at once).
  - Afterwards they are **only kept at the export target** and played from there. An alarm not at every export target yet - the export was switched on later, an upload failed, the integration was away - is **exported then** (pCloud: the integration uploads it, needs integration 0.9.6). Until every target has it, it stays local and Alcedo tries again every 3 hours.
  - Without an export target alarms are deleted after these days, as before. When the disk is full, alarms that are at an export target lose their local copy at once, the others are deleted.
  - The switch "Only at the export target - right away" (formerly "Keep alarms only at the export target") deletes the local copy as soon as everything arrived, without waiting for the end of "Keep recordings".
- Continuous recordings (24/7) are not exported - they are deleted after "Keep recordings" as before.

## 0.9.15 - 2026-12-11

- **Fix: clips no longer start with a different scene.** A recording segment was taken to last until the next one began. After a gap - a recorder restart, a privacy zone switching on or off, and on a Ring after every recording on demand - the segment *before* the gap was thought to reach up to the alarm and was put at the start of its clip: the video showed a scene from minutes or hours earlier. Alcedo now uses the moment each segment was last written to: a segment that ended before the alarm stays out. If the stream did not start in time, the alarm keeps its pictures instead of an unrelated clip. (In existing clips the wrong part stays - new alarms are right.)
- An alarm without a video says so in its detail view, and a video that cannot be loaded shows why (e.g. which export targets were tried).
- Alarms kept in pCloud also play when pCloud Sync uploads the export folder itself (watch folder) - needs the Alcedo NVR integration 0.9.5.

## 0.9.14 - 2026-12-11

- **Ring: a current picture on the dashboard**:
  - Alcedo now reads *when* ring-mqtt took its snapshot. A snapshot older than 30 seconds is not current: a mains powered Ring then gives one picture from its stream instead (go2rtc, about 3 s) - at most every 20 seconds and only while the dashboard is open. Before, the tile kept showing ring-mqtt's last snapshot, however old.
  - ring-mqtt's snapshot settings (mode *Interval* / *All*, every 10 s) are checked every 10 minutes instead of once per start - a ring-mqtt restart or a change in the Ring app no longer leaves the camera on motion snapshots only.
  - **Power supply** setting for Ring cameras (camera › Settings): *Auto* (ring-mqtt: a battery sensor means battery), *Mains* or *Battery*. Battery cameras are never woken for a picture - they show the snapshot of the last motion.
  - The camera settings show what ring-mqtt reports: age and kind of the last snapshot, snapshot mode and interval, power supply, battery level and Wi-Fi signal.
- Every tile says how old its picture is when it is older than 90 seconds ("Picture from 5 min ago").

## 0.9.13 - 2026-12-10

- **Keep alarms only at the export target** (Storage & export, new switch; off by default): once all videos and pictures of an alarm arrived at *every* export target - the export folder, the server (SFTP / FTPS / FTP / WebDAV) and pCloud (uploaded by the Alcedo NVR integration 0.9.4, which reports each finished upload) - Alcedo deletes its local copies. A small picture for the event list stays. Nothing is deleted while an upload failed or is still running.
- **Every alarm stays watchable**: alarms whose media is at an export target are no longer removed by the retention time - only their local files are. They stay in the event list and the timeline and are **played from the export target**: from the export folder, from the server (seeking in videos included) or from pCloud (through the integration, which asks pCloud for a temporary link - it never reaches the browser). Marked with ☁️.
- **Older alarms come back**: Alcedo looks at the export targets every 6 hours (and on *Find older alarms at the export target*): alarms it had deleted already return to the event list, recognised by their file names, and are played from there.
- The storage settings show what the integration uploads to pCloud, and point out the double copy when the export folder is used next to pCloud uploads.

## 0.9.12 - 2026-12-10

- **Dashboard pictures at once - on every machine**:
  - **Pictures survive a restart**: Alcedo keeps the last picture of every camera on disk (at most once a minute per camera). After a restart or an update the dashboard shows pictures immediately instead of waiting for every camera; a picture older than an hour waits up to 3 seconds for a new one, then the kept one is shown.
  - **The browser remembers too**: a small copy of each tile picture (about 15 kB per camera) and the camera list stay in the browser. Opening Alcedo draws the tiles with these pictures right away - before the app or a camera answered - and swaps in the current pictures as they arrive.
  - **Scaling and privacy zones without ffmpeg**: tiles, AI pictures and privacy zones on pictures are now made inside the app (Pillow, which decodes a JPEG directly at a fraction of its size) instead of starting an ffmpeg process per picture - from about a second to a few milliseconds on small machines. ffmpeg remains the fallback.
  - **A tile never waits for its new copy**: while the copy of a new picture is made, the previous one is answered (at most 1 s wait).
  - **Event cards load small pictures**: the cards below the cameras loaded every alarm picture in full size (several MB for 12 cards), which held up the camera pictures. They now get a 480 px copy, made once, kept next to the picture (removed with the event) and cached by the browser.
  - The web UI is sent compressed (about 140 kB -> 30 kB) - faster through Home Assistant and on mobile.

## 0.9.11 - 2026-12-09

- **Recordings come first, the AI takes what is left**: on smaller machines the local AI used every processor core at the same priority as the recordings. During an alarm both ran at once - the AI ran out of time and the recordings lost frames (blurred, broken blocks). Alcedo AI 0.3.0 now runs at a lower priority and keeps one core free; Alcedo NVR sends it smaller pictures (640 px, light reviews 448 px).
- **Too slow for the AI: reviews pause instead of blocking the CPU**: if even a light review (one small picture) runs out of time, Alcedo pauses AI reviews for an hour and keeps the alarms. The AI chip turns red ("AI too slow") and explains what to do - on a small machine (2 cores, e.g. AMD E2 / Celeron thin clients) the recordings need the processor more than the AI.
- **Weak processors (2 cores or fewer)**: Ring recordings are encoded with a lighter x264 preset ("superfast") so the encoder keeps up in real time instead of losing pictures.
- **Privacy zones bound to an orientation no longer wander along when the camera turns**: many PTZ cameras (several Reolink models, INSTAR) do not report where they point. Turned in the camera's app, by auto tracking or via Alcedo, the zone stayed on the same spot of the picture and covered something else. Now:
  - **Alcedo recognises the view by its picture**: it keeps a tiny grey picture (64x36, without the zones) of the scene each bound zone belongs to and compares the sub stream with it once a second (negligible CPU). Turned away for a few seconds, the zone switches off; back at the scene, it switches on. Day, night and IR hardly matter.
  - The scene is taken when you save the zone ("Only at this orientation") and whenever Alcedo moves the camera to the zone's preset. **Existing zones: open the privacy zones once with the camera at the right orientation and save** (or move to the preset via Alcedo).
  - "Only at this orientation" now also works for cameras that report nothing at all (bound to "this view").
  - Turned via Alcedo's arrows, the camera is known to be away from its preset at once; the log says once when a camera does not report its position.
- **Ring recordings sharper**: encoded with higher quality (CRF 21 instead of 23) at 1280x720.
- **Dashboard: still pictures only, no Still / Live switch any more**: a live stream per tile cost a video decoder and a JPEG encoder per camera and per open browser, which slowed recordings down on small machines. Cameras with a fast picture (Reolink, INSTAR, snapshot URL) now get a new picture every 3 seconds - almost live, at a fraction of the cost; other cameras every 10 seconds. Live video: open a camera, or the live wall.

## 0.9.10 - 2026-12-09

- **AI reviews on slower computers no longer run into the time limit**:
  - Reviews now run one after the other, and the time limit counts only the review itself - not the wait behind other alarms (a local AI works on one request at a time anyway; several alarms at once used to time out while waiting).
  - Alcedo AI always gets at least 5 minutes per review.
  - If a review needs half of the time limit or runs out of it, Alcedo switches to *light reviews*: one smaller picture (512 px instead of 2 pictures at 768 px) - about a third of the work. A review that ran out of time is repeated at once as a light review, so the alarm still gets a verdict. After 10 fast light reviews in a row Alcedo goes back to the full review.
  - The AI chip at the top shows how long the last review took and whether light reviews are on; a time-out now says "no answer within … s".

## 0.9.9 - 2026-12-08

- **Cameras from Home Assistant without handing over logins in advance**: the Alcedo NVR integration (0.9.3) now offers Home Assistant cameras with name, kind and address only. When you pick one in *Add camera*, the integration hands it over with its login just then - if a camera's stream has no login, Home Assistant asks for it (Settings → Devices & services). Needs integration 0.9.3; older integrations keep working as before.
- Reolink cameras taken over from Home Assistant: the app finds out by itself whether the camera's web API speaks HTTPS or HTTP.
- **Ring clips: 30 seconds of video from the first picture on**: a Ring stream (ring-mqtt) needs about 15 seconds until its first picture - so far these seconds counted towards the 30 seconds of an alarm, and a clip had only ~15 s of video. Alcedo now keeps recording until the stream delivered at least 30 seconds of pictures (it waits up to 60 s for the stream to start).
- "Check stream" and single pictures no longer print ffmpeg's harmless *image sequence pattern* warning.

## 0.9.8 - 2026-12-08

- **Ring: live view and recordings survive resolution changes**: Ring streams (ring-mqtt) start small and switch to a higher resolution while streaming, and send frames irregularly. Since the Ring recordings are re-encoded (0.9.4), such a change stopped the encoder - no video, a black live view. Ring live view and recordings now always come in a fixed size (1280x720, picture fitted in) at a constant 15 frames per second: smooth clips, and a size change cannot stop them. Tested in CI with a stream that changes its resolution every few seconds.
- **Ring picture every 10 seconds without opening the stream**: for mains powered Ring cameras Alcedo sets ring-mqtt's snapshot mode to take a picture every 10 seconds (through Ring's cloud - the stream stays closed, so Ring's own motion detection keeps working). Battery cameras are left alone. Still pictures in the web UI refresh every 10 seconds (before 15).
- When you open a Ring camera, the view switches to the live stream (it starts within a few seconds).

## 0.9.7 - 2026-12-08

- **WebDAV upload**: besides SFTP, FTPS and FTP, alarms can now be uploaded by WebDAV - Nextcloud, Synology, QNAP, many web hosts. In *Settings → Storage & export* (and the Configuration tab) choose *WebDAV*; the server can be a host name or a full address such as `https://cloud.example.com/remote.php/dav/files/me`. The target folder is created by itself. New option *Check the server certificate* (FTPS and WebDAV) for a NAS with a self-signed certificate.
- **"Check stream" for every camera** (camera settings): opens the camera's stream once, like a recording, and shows whether a picture arrives, the video format and - if it fails - the reason and ffmpeg's output to copy. Error messages no longer end in a meaningless last line (e.g. "No picture: 1"): the last line that explains something is shown, and the log gets ffmpeg's last lines.

## 0.9.6 - 2026-12-08

- **Events could be deleted for no reason**: the storage limit (*max_storage_percent*) looked at how full the whole Home Assistant disk is. When other data filled it above the limit (backups, other apps, the new image during an app update), Alcedo deleted its recordings and then its events - possibly all of them, because deleting them could not bring the disk below the limit. The limit is now Alcedo's own share of the disk: only when Alcedo's own data is above it, the oldest recordings and then the oldest events go (at most 20 per run). If the disk runs full because of other data, Alcedo only frees its short pre-roll buffers and writes a warning - events are never deleted for that. The *Storage* chip shows Alcedo's own share (hover for the whole disk).
- **Automatic tests with real video streams**: every change now runs the app against test cameras in CI - a normal camera, a still camera and a Ring-like camera with a key frame only every 20 seconds. Checked: still pictures, live view, Alcedo's motion detection, alarm clips (every frame decoded), picture series, the Ring on-demand recording and the export.

## 0.9.5 - 2026-12-08

- **Ring: video, live view and picture series work again**: 0.9.4 let ffmpeg look at a stream for only 1 second before starting. ffmpeg needs a key frame to know the picture size, and Ring sends them rarely - so Ring recordings, the live view and the pictures of an event failed (only Home Assistant's snapshot was left). Streams are probed normally again; the re-encoded Ring recordings from 0.9.4 stay.
- **"Bad Gateway" when adding cameras (and other changes)**: after every change the app stopped its whole web server while the cameras restarted - every request in that moment got a 502 from Home Assistant. The web server now keeps running; only the cameras restart, and a change made during a restart is not lost.
- **Storage & export in the web UI** (*Settings → Storage & export*): retention, disk limit, seconds before / after an alarm, recording folder, export to a folder (e.g. a NAS share in /media or /share), upload by SFTP, FTPS or FTP (server, port, user, password, folder, host key) - with a *Test export* button. These are the app's own options: a change in the web UI appears in the app's *Configuration* tab and the other way round. The AI settings of the web UI are kept there as well now.
- **Changes to the app options apply at once**: the Supervisor writes them to the app only when it starts - removing a camera from the app options (or the new settings above) only took effect after an app restart. Alcedo now writes them itself right away.

## 0.9.4 - 2026-12-07

- **Ring recordings without frozen, smeared pictures**: Ring streams (ring-mqtt) have very few key frames. The recording copied the video and dropped damaged packets - after a single loss, the still parts of the picture froze while moving parts smeared over them until the next key frame. Ring recordings are now re-encoded: every segment starts with a key frame and errors are concealed.
- **Ring recordings, live view and pictures start earlier**: ffmpeg examined every stream for up to 5 seconds before it started; 1 second is enough.
- **Hide camera suggestions**: "Not wanted" in the banner ("… cameras found in Home Assistant") or next to each camera in *Add camera* hides a suggestion for good. Hidden cameras stay available under *Add camera → Not wanted* and can be suggested again.
- **Simpler camera settings**: *Who detects alarms?* is gone - Alcedo uses one standard per camera type and the settings say how alarms are noticed: Reolink by its own person / vehicle / animal detection (and its Home Assistant sensors), Ring by Ring's motion detection and doorbell, all other cameras by Alcedo's own motion detection (plus camera alarms and Home Assistant sensors, if any). The local AI then checks every alarm. *On demand* recording is no longer offered - Ring uses it by itself.
- **No more "Wired" switch for Ring**: the live view of every Ring camera opens when you open the camera; the camera overview shows Ring's snapshot every 10 seconds (its stream stays closed). Whether a Ring camera runs on battery is now recognised from its battery sensor in Home Assistant (a frame from the stream is only taken for mains powered cameras without a snapshot).

## 0.9.3 - 2026-12-06

- **Still pictures flickered** (*Still* mode of the dashboard): since 0.9.0 the tiles decoded their pictures asynchronously - Chrome then painted the tile empty for a moment on every picture change until the new one was decoded (reproduced: in 19 of 43 paints during a change the tile was empty). New pictures are now fully decoded before they are swapped in - the change happens in one paint, never empty (0 of 19 after the fix).
- **Faster first picture**: the small dashboard copy of every picture is prepared right when the picture is taken, so opening Alcedo does not wait for the downscaling.

## 0.9.2 - 2026-12-06

- **Camera pictures flickered on the dashboard**: the whole camera grid was rebuilt whenever an event started or ended or the event counter changed - every tile started black again and live streams reconnected. Since Ring and Reolink sensors start many more events (integration 0.9.x) this happened all the time. Tiles are now updated in place (alarm frame, badges, counters); the picture and the live stream stay untouched. Rebuilt tiles start with the camera's last picture.
- **Ring recorded nothing**: the stream only starts with the event and needs 5-15 seconds, but a single Ring motion event ended after 10 seconds and the clip only took recordings from that window - so it stayed empty. On-demand events now last at least 30 seconds and their clip contains everything that was recorded for them.
- **INSTAR recorded nothing** unless the camera's alarm server pointed to Alcedo: INSTAR cameras now use Alcedo's own motion detection on the stream as well (detection *Both*), also when *Camera* was set before.
- **One standard set-up for every camera**: Reolink - its AI events and the Reolink sensors in Home Assistant; INSTAR and other RTSP cameras - Alcedo's motion detection (plus the camera's alarm server and its Home Assistant sensors, if any); Ring - Ring's motion and doorbell (ring-mqtt or the Ring integration) with on-demand recording.

## 0.9.1 - 2026-12-04

- **Camera pictures flickered on the dashboard**: in *Still* mode every tile simply got a new picture address every 15 seconds. When one request failed or was slow (e.g. while the cameras restart after a settings change), the browser showed an empty tile until the next refresh. New pictures are now loaded in the background and only swapped in once they arrived - a failed request keeps the current picture.

## 0.9.0 - 2026-12-04

- **Ring: events from Ring's own motion detection.** With the Alcedo NVR integration 0.9.0, the motion and doorbell sensors of a Ring camera start the Alcedo event: Alcedo opens the stream, records the event and lets the AI review it. Ring cameras never stream permanently any more - an open stream pauses Ring's own motion detection. Recording is *on demand* and detection *Camera* (Ring) for all Ring cameras, also wired ones.
- **Ring picture every 10 seconds without opening the stream**: the tile shows ring-mqtt's snapshot from Home Assistant (refreshed every 10 s; set ring-mqtt's snapshot mode to *Interval* / 10 s for wired cameras). Wired cameras without such a snapshot fall back to one frame from the stream every 10 s. The live view (RTSP) opens only when you open it - on battery only during events. The app now asks for access to the Home Assistant API for this.
- **Faster dashboard**: pictures come from the cache at once and are refreshed in the background (before, a tile waited until the camera answered - seconds for RTSP and Ring cameras). The tiles load a smaller copy of the picture, Alcedo takes a first picture of every camera right after the start, the picture cache survives the camera restarts after a settings change, and the camera tiles appear before the event list is loaded. Pictures for events and the AI review are always taken new.

## 0.8.8 - 2026-12-03

- **The AI chip at the top shows what the AI really does**: before, it showed the model name as soon as AI review was configured - even when the AI server was not running yet. Alcedo now checks the AI server every minute: *AI qwen…* (green) = ready, *AI starting …* (orange, with download progress) = the model is still being downloaded or loaded, *AI not reachable* / *AI: model missing* (red) = reviews cannot work. Hover over the chip for details.

## 0.8.7 - 2026-12-03

- **Alcedo AI: "Another job is running"**: when Home Assistant is still busy with Alcedo AI (installing, updating or starting it - e.g. after a restart), Alcedo now waits for it (up to 15 minutes) instead of failing. The AI guide says so.
- **Alcedo AI is updated**: an older installed Alcedo AI (0.1.0 built its engine itself) is updated to the current version before it is started; the guide offers *Update Alcedo AI*.

## 0.8.6 - 2026-12-03

- **Why a camera shows no picture**: instead of a black tile, Alcedo now shows the reason on the picture - e.g. *401 Unauthorized* (the stream needs a user name and password), *no picture within 40 s* or a connection error. This applies to the still pictures and to the live view, and the reason is also in the app log.
- **Ring (wired) live view**: ring-mqtt only starts a Ring stream when someone asks for it, which can take more than 15 seconds. Alcedo gave up after 15 seconds and asked again - so the stream was never ready. Alcedo now waits up to 40 seconds for the first picture.
- **Alcedo AI setup errors are explained**: the AI guide shows the reason and the last lines of the Alcedo AI log when the installation or the AI engine fails (e.g. not enough memory). An install request that ends early is no longer reported as a failure while Home Assistant is still installing.
- Needs **Alcedo AI 0.2.0**: it no longer builds the AI engine on your system (which took long and could fail on small systems), but uses the prebuilt engine.

## 0.8.5 - 2026-12-03

- **Access to Home Assistant's Supervisor**: the base image starts the app through s6-overlay, which may not pass the Supervisor token on to Alcedo. Then Alcedo could not install *Alcedo AI*, not remove cameras from its app options and not announce itself to Home Assistant. The token is now also read from s6's copy of the environment.
- **Alcedo AI without Supervisor access**: the AI guide always offers *Alcedo AI*. If Alcedo may not install it, the guide asks to install the app *Alcedo AI* and continues by itself as soon as it runs (Alcedo finds it in the network).
- **Removing cameras from the app options** always works now: if Alcedo may not change its app options, it stops using the camera instead.

## 0.8.4 - 2026-12-03

- **"Saving failed: Bad Gateway"** when switching a Ring camera to *Wired* (or saving other camera settings): every change restarts the cameras and, for a moment, the app's web server. One *Save* sent several requests, and the later ones hit that restart. Now one *Save* needs fewer requests, several changes in a row cause only one restart, and the web UI repeats requests that hit a restart instead of failing.
- The same for **removing cameras**: the web UI waits for the restart instead of reporting *Bad Gateway*, and a camera that is already gone counts as removed. If Alcedo cannot change its app options, it now says why.

## 0.8.3 - 2026-12-03

- **Old web UI stuck in the browser**: browsers could keep showing a web UI from before 0.8.1 (e.g. without *Arrange* and without *Alcedo AI* in the AI guide), even after updates. The app now opens its UI under a new address (`index.html`), so the old copy is no longer used. The page is never cached and reloads itself when the app was updated in the meantime.

## 0.8.2 - 2026-12-03

- The version in the web UI was stuck at 0.3.0 - it now shows the real version (a test keeps it in sync).
- **Alcedo AI (built-in)** was not reachable: the AI guide jumped straight to the Ollama search because the default Ollama address counts as "configured". The guide now always starts with the choice of the AI, and the built-in AI is preselected while AI review is off.
- Cameras from the app configuration (set up with older versions) can now be **removed** in the web UI too - Alcedo updates its own app options. Then add them again with *Add camera* to get all settings in the web UI.
- **Wired Ring: picture at any time.** Cameras with only an RTSP stream (Ring via ring-mqtt) now answer snapshot requests from a cached picture that is refreshed in the background every few seconds. Before, Home Assistant gave up because starting the Ring stream takes longer than it waits - so the dashboard showed no picture. Streams also get more time to start (20 s).
- Wired Ring cameras from older app options that still had on-demand recording / no detection now switch to normal recording and Alcedo's own motion detection when *Wired* is on.

## 0.8.1 - 2026-12-02

- **Arrange cameras**: *Arrange* on the live page - drag the tiles (or use the arrows on phones), *Done* saves. The order is used everywhere Alcedo lists cameras, also in the timeline card in Home Assistant.
- **Wired Ring cameras**: switch on *Wired (always on)* in the camera settings - live picture at any time (also when the dashboard is opened), Alcedo's own motion detection and normal recording instead of battery saving.
- The web UI is no longer cached by the browser (after an update the new UI shows up right away) and shows the app version in the top bar.
- "Alcedo AI (built-in)" is only hidden outside Home Assistant, not when its status cannot be read.

## 0.8.0 - 2026-12-02

- **Alcedo AI (built-in)**: the AI guide offers a local AI without installing Ollama or anything else. One click installs, configures and starts the new **Alcedo AI** companion app from the same repository (llama.cpp + the vision model Qwen2.5-VL 3B, needs 8 GB RAM), with progress for installation, model download and loading. Then rules, test and save as usual.
- **Readable file names and one export folder**: clips and pictures are named by local date, time and camera (`2026-12-02_08-27-38_Einfahrt.mp4`, every picture of a series with the time it was taken). The export (local folder, SFTP, FTP) puts all files of all cameras into one folder without sub folders - ready to be synced away, e.g. as pCloud Sync watch folder.
- The app now uses the Supervisor role `manager` (needed to install and start the companion app). This also makes the Ollama search through the installed apps work.

## 0.7.4 - 2026-12-01

- **Live view fixed in the web UI**: the picture comes over a WebSocket now (one JPEG per message). Home Assistant's ingress drops the boundary of an MJPEG stream, so the live view stayed black. Until the first live frame arrives the current still picture is shown. The MJPEG endpoint stays for the integration.
- ffmpeg errors of the live view are logged (they were silently dropped).
- *Connection for the integration* (Settings) explains when the values are needed.

## 0.7.3 - 2026-12-01

- **Connection to Home Assistant repairs itself**: when the integration uses an old API key (e.g. after the app was reinstalled) or does not connect, Alcedo announces itself to Home Assistant again and the integration updates host and key by itself.
- "Add camera" explains what is going on instead of waiting forever: old key (fixing itself), or not connected yet - with a button that opens the Alcedo NVR integration setup in Home Assistant.
- Requests with a wrong API key are logged as a warning.

## 0.7.2 - 2026-12-01

- **Camera type no longer needed in the app options**: name plus host and login, or an RTSP address, is enough. Alcedo recognises Reolink, INSTAR, Ring and other RTSP cameras by itself (from the RTSP address, or by asking the camera once at start - the result is kept in `/data/settings.json`). `type` stays optional for the rare case the recognition guesses wrong.
- "Add camera" says when the Alcedo NVR integration is too old to list the Home Assistant cameras.

## 0.7.1 - 2026-12-01

- "Add camera" no longer points to Home Assistant menus: while the connection to Home Assistant is being established, the guide waits and shows the cameras as soon as they arrive.
- Wording for cameras from the app configuration without menu paths.

## 0.7.0 - 2026-12-01

- **Cameras from Home Assistant right in the web UI**: the "Add camera" guide lists the cameras Home Assistant knows (Reolink integration, Generic camera, ring-mqtt, ...) - tick them, choose what an alarm keeps, done. The live page shows "N cameras found in Home Assistant". The list comes from the Alcedo NVR integration (0.7.0); opening the guide asks it for a fresh scan. New API: `POST /api/cameras/offers` (integration), `GET /api/cameras/offers`, `POST /api/cameras/offers/add`. Logins stay inside the app and are never sent to the browser.
- **The web UI is now English** (dates in en-GB format). The AI guide defaults to English rule presets and descriptions; new installs default `llm_language` to `en`.
- Ring cameras taken over together with others keep on-demand recording and alarms from Home Assistant.

## 0.6.0 - 2026-12-01

- **New web UI** in the Alcedo design: dark night-water background with the colours of the kingfisher logo (blue, turquoise, orange), the Alcedo logo, iOS-like large titles, sheets and - on phones - a tab bar at the bottom.
- **Live view**: MJPEG live picture per camera (`GET /api/cameras/{id}/live.mjpeg`), live tiles, **full screen** and a **live wall** with all cameras. Ring cameras stay closed outside events (battery).
- **Pan / tilt / zoom** (`GET/POST /api/cameras/{id}/ptz`): Reolink (move, zoom, presets, position via `GetPtzCurPos`) and INSTAR (move, presets 1-8; switch on per camera). Press and hold the arrows in the live view.
- **Privacy masks that depend on the camera orientation**: draw zones in the web UI and bind them to the current orientation (pan/tilt/zoom or preset) or apply them always. Unlike masks built into cameras they do not move with the camera. Masks apply to live view, snapshots, picture series, AI frames, motion detection and - optionally - recordings (re-encoded while a mask applies). While the orientation is unknown you choose: black out or not.
- **AI guide** for Ollama: finds the server (Home Assistant apps, the HA host, last address), lists models that understand pictures, downloads recommended models with progress, tests with a live picture and saves. Settings from the web UI are stored in `/data/settings.json` and override the app options.
- `GET /api/cameras/{id}/stream` refuses cameras with privacy masks (the raw stream would show what is masked).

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
