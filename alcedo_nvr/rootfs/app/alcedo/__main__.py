"""Alcedo NVR app entry point: wires everything together."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
import json
import logging
from pathlib import Path
import secrets
import signal
import socket
import time
from typing import Any

import aiohttp

from . import __version__
from .api import Api
from .builtin_ai import BuiltinAI
from .config import OPTIONS_FILE, AppConfig, CameraConfig, load_options, redact
from .events import EventManager, EventStore
from .export import Exporter
from .live import LiveStreams
from .llm import LlmReviewer
from .managed import ManagedCameras
from .masks import Mask, drawbox_filter, mask_jpeg
from .media import (
    Recorder,
    build_clip,
    grab_frame,
    list_segments,
    recording_ranges,
    select_segments,
)
from .motion import MotionDetector
from .offers import Offers
from .ollama import PullJobs
from .probe import ProbeError, probe_camera
from .ptz import OrientationTracker, PtzController, controller_for
from .settings import Settings
from .sources import ReolinkPoller, fetch_snapshot
from .storage import Retention, disk_percent
from .supervisor import supervisor_token
from .timelapse import TimelapseBuilder

_LOGGER = logging.getLogger("alcedo")
DATA = Path("/data")
SNAPSHOT_FRESH = 5  # s: RTSP-only cameras refresh the cached image after this
SNAPSHOT_MAX_AGE = 120  # s: older cached images are not used


class RedactingFilter(logging.Filter):
    """Never let a camera password reach the log."""

    def __init__(self, cfg: AppConfig) -> None:
        super().__init__()
        self._cfg = cfg

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage(), self._cfg)
        record.args = ()
        return True


def load_api_key() -> str:
    """Random API key, created once, readable only by the app."""
    path = DATA / "api_key"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    key = secrets.token_urlsafe(32)
    path.write_text(key, encoding="utf-8")
    path.chmod(0o600)
    return key


class AlcedoApp:
    def __init__(
        self,
        cfg: AppConfig,
        managed: ManagedCameras | None = None,
        settings: Settings | None = None,
        pulls: PullJobs | None = None,
        offers: Offers | None = None,
        builtin: BuiltinAI | None = None,
    ) -> None:
        self.cfg = cfg
        self.managed = managed or ManagedCameras()
        self.settings = settings or Settings()
        self.pulls = pulls or PullJobs()  # survives camera restarts
        self.offers = offers or Offers()  # cameras found in Home Assistant
        self.builtin = builtin or BuiltinAI()  # the "Alcedo AI" companion app
        self.order: list[str] = self.settings.load()["order"]  # display order
        self.live = LiveStreams()
        self.ptz: dict[str, PtzController] = {}
        self.trackers: dict[str, OrientationTracker] = {}
        self._recorders: dict[str, Recorder] = {}
        self._motion: dict[str, MotionDetector] = {}
        self._switching: set[asyncio.Task] = set()
        self.reload_requested = asyncio.Event()
        self._reload_timer: asyncio.TimerHandle | None = None
        self.cameras: dict[str, CameraConfig] = {c.id: c for c in cfg.cameras}
        self.api_key = load_api_key()
        self.hostname = socket.gethostname()
        self.session = aiohttp.ClientSession()
        self.store = EventStore(DATA / "events.db")
        self.reviewer = LlmReviewer(self.session, cfg.llm)
        self.exporter = Exporter(cfg.export)
        self.api = Api(self)
        self.events = EventManager(
            cfg,
            self.store,
            self.reviewer,
            self.exporter,
            self.snapshot,
            self.api.publish,
            self._recorder_status,
            self._recording_filter,
        )
        self.retention = Retention(cfg, self.store)
        self.timelapse = TimelapseBuilder(cfg, self.store)
        self.recording: dict[str, bool] = {}
        self.last_images: dict[str, bytes] = {}
        self._image_at: dict[str, float] = {}  # when last_images was taken
        self._grabs: dict[str, asyncio.Task[bytes]] = {}  # running RTSP frame grabs
        self.picture_errors: dict[str, str] = {}  # last snapshot error per camera
        self._workers: list[Any] = []
        self._llm_watch: asyncio.Task | None = None
        self.started = time.time()

    async def snapshot(self, cam: CameraConfig, masked: bool = True) -> bytes:
        """Current image of a camera.

        Ring (via ring-mqtt): opening the live stream interrupts Ring's own
        motion detection and drains batteries. Without a snapshot_url the
        stream is therefore only used while an event is active; otherwise the
        last image is returned.
        """
        if cam.battery_saving and not cam.snapshot_url and self.events.active(cam.id) is None:
            if cam.id in self.last_images:
                return self.last_images[cam.id]
            raise LookupError("Ring: no image until the first event (stream stays closed)")
        if not masked:
            return await fetch_snapshot(self.session, cam, grab_frame)  # mask editor only
        if cam.snapshot_url or cam.type in ("reolink", "instar"):
            return await self._take_snapshot(cam)  # fast HTTP snapshot
        # only RTSP: grabbing a frame takes seconds (Ring: the stream has to start).
        # Home Assistant asks every 10 s and gives up after 10 s, so answer from the
        # cache and refresh it in the background (stale-while-revalidate).
        age = time.time() - self._image_at.get(cam.id, 0)
        if cam.id in self.last_images and age < SNAPSHOT_MAX_AGE:
            if age > SNAPSHOT_FRESH:
                self._grab(cam)
            return self.last_images[cam.id]
        return await asyncio.shield(self._grab(cam))

    def _grab(self, cam: CameraConfig) -> asyncio.Task[bytes]:
        """One frame grab per camera at a time (shared by all callers)."""
        task = self._grabs.get(cam.id)
        if task is None or task.done():
            task = asyncio.create_task(self._take_snapshot(cam), name=f"snapshot-{cam.id}")
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # no warnings
            self._grabs[cam.id] = task
        return task

    async def _take_snapshot(self, cam: CameraConfig) -> bytes:
        try:
            data = await fetch_snapshot(self.session, cam, grab_frame)
        except Exception as err:
            # shown on the camera tile: why there is no picture
            self.picture_errors[cam.id] = str(err) or type(err).__name__
            raise
        self.picture_errors.pop(cam.id, None)
        masks = self.active_masks(cam.id)
        if masks:
            data = await mask_jpeg(data, masks)
        self.last_images[cam.id] = data
        self._image_at[cam.id] = time.time()
        return data

    def sorted_cameras(self) -> list[CameraConfig]:
        """Cameras in the order the user arranged them (new cameras at the end)."""
        rank = {cam_id: i for i, cam_id in enumerate(self.order)}
        cams = list(self.cfg.cameras)
        return sorted(cams, key=lambda c: (rank.get(c.id, len(rank)), cams.index(c)))

    def active_masks(self, cam_id: str) -> tuple[Mask, ...]:
        tracker = self.trackers.get(cam_id)
        return tracker.active if tracker else ()

    def _recording_filter(self, cam_id: str) -> str:
        cam = self.cameras.get(cam_id)
        if cam is None or not cam.mask_recordings:
            return ""
        return drawbox_filter(self.active_masks(cam_id))

    def _recorder(self, cam: CameraConfig) -> Recorder:
        return Recorder(
            cam.id,
            cam.main_url,
            self.events.segments_dir(cam.id),
            self.cfg.segment_seconds,
            self._recorder_status,
            self._recording_filter(cam.id),
        )

    def _motion_detector(self, cam: CameraConfig) -> MotionDetector:
        return MotionDetector(
            cam.id,
            cam.sub_url,
            cam.motion_sensitivity,
            self.events.trigger,
            drawbox_filter(self.active_masks(cam.id)),
        )

    def _masks_changed(self, cam_id: str, _masks: tuple[Mask, ...]) -> None:
        """The camera turned: restart recorder / motion detection with the new masks."""
        task = asyncio.create_task(self._switch_masks(cam_id), name=f"masks-{cam_id}")
        self._switching.add(task)
        task.add_done_callback(self._switching.discard)
        self.api.publish({"type": "camera_update", "camera": cam_id, "masks": True})

    async def _switch_masks(self, cam_id: str) -> None:
        cam = self.cameras[cam_id]
        if cam_id in self._recorders and cam.mask_recordings:
            await self._recorders[cam_id].stop()
            self._recorders[cam_id] = self._recorder(cam)
            self._recorders[cam_id].start()
        if cam_id in self._motion:
            await self._motion[cam_id].stop()
            self._motion[cam_id] = self._motion_detector(cam)
            self._motion[cam_id].start()

    def request_reload(self, delay: float = 2.0) -> None:
        """Restart all camera workers with the new camera list (after the reply was sent).

        Debounced: several changes in a row (one "Save" may send more than one
        request) cause a single restart after the last one.
        """
        if self._reload_timer is not None:
            self._reload_timer.cancel()
        self._reload_timer = asyncio.get_running_loop().call_later(delay, self.reload_requested.set)

    def _recorder_status(self, cam_id: str, running: bool) -> None:
        if self.recording.get(cam_id) != running:
            self.recording[cam_id] = running
            self.api.publish({"type": "camera_update", "camera": cam_id, "recording": running})

    async def timeline(
        self, day: str | None, start: float | None = None, end: float | None = None
    ) -> dict[str, Any]:
        """All cameras for one local day (or a start/end range up to 31 days)."""
        if start is None or end is None:
            try:
                base = datetime.strptime(day, "%Y-%m-%d") if day else datetime.now()
            except ValueError as err:
                raise ValueError("day must be YYYY-MM-DD") from err
            start = base.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            end = start + 86400
        if not 0 < end - start <= 31 * 86400:
            raise ValueError("range must be between 0 and 31 days")
        events = await self.store.between(start, end)
        cams = []
        for cam in self.sorted_cameras():
            segments = await asyncio.to_thread(list_segments, self.events.segments_dir(cam.id))
            cams.append(
                {
                    "id": cam.id,
                    "name": cam.name,
                    "record": cam.record,
                    "recordings": recording_ranges(segments, self.cfg.segment_seconds, start, end),
                    "events": [
                        {
                            "id": e["id"],
                            "start": e["start"],
                            "end": e.get("end") or e["start"],
                            "confirmed": e.get("confirmed"),
                            "labels": e.get("labels", []),
                            "description": (e.get("verdict") or {}).get("description"),
                            "has_clip": bool(e.get("clip_path")),
                            "images": len(e.get("images") or []),
                        }
                        for e in events
                        if e["camera"] == cam.id
                    ],
                }
            )
        return {
            "day": datetime.fromtimestamp(start).strftime("%Y-%m-%d"),
            "start": start,
            "end": end,
            "cameras": cams,
        }

    async def recording_clip(self, cam: CameraConfig, start: float, duration: int) -> Path:
        """Build (or reuse) a clip of the recording at an arbitrary time (timeline playback)."""
        duration = max(10, min(600, duration))
        target = Path(self.cfg.storage_path) / "tmp" / f"{cam.id}-{int(start)}-{duration}.mp4"
        if await asyncio.to_thread(target.exists):
            return target
        segments = await asyncio.to_thread(list_segments, self.events.segments_dir(cam.id))
        chosen = select_segments(segments, start, start + duration)
        if not await build_clip(chosen, target):
            raise FileNotFoundError("no recording at this time")
        return target

    async def info(self) -> dict[str, Any]:
        today = time.time() - (time.time() % 86400)
        stats = await self.store.stats_since(today)
        storage = Path(self.cfg.storage_path)
        cams = []
        for cam in self.sorted_cameras():
            poller = next(
                (w for w in self._workers if isinstance(w, ReolinkPoller) and w._cam.id == cam.id),
                None,
            )
            active = self.events.active(cam.id)
            tracker = self.trackers.get(cam.id)
            pos = tracker.position if tracker else None
            cams.append(
                {
                    **cam.public_dict(),
                    "recording": self.recording.get(cam.id, False),
                    "online": poller.online
                    if poller
                    else (self.recording.get(cam.id) if cam.record != "off" else None),
                    "detection": cam.id not in self.events.paused,
                    "active_event": active.as_dict() if active else None,
                    "today": stats.get(cam.id, {"events": 0, "confirmed": 0}),
                    "ptz_controller": cam.id in self.ptz,
                    "masks_active": [m.id for m in self.active_masks(cam.id)],
                    "orientation": None
                    if pos is None
                    else {"pan": pos.pan, "tilt": pos.tilt, "zoom": pos.zoom, "preset": pos.preset},
                    "live": not cam.battery_saving or active is not None,
                    "picture_error": self.picture_errors.get(cam.id),
                }
            )
        return {
            "version": __version__,
            "uptime": int(time.time() - self.started),
            "cameras": cams,
            "storage": {
                "path": str(storage),
                "used_percent": round(disk_percent(str(storage)), 1) if storage.exists() else None,
                "max_percent": self.cfg.max_storage_percent,
                "retention_days": self.cfg.retention_days,
            },
            "llm": {
                "enabled": self.reviewer.enabled,
                "model": self.cfg.llm.model if self.reviewer.enabled else None,
                "configured": bool(self.cfg.llm.url and self.cfg.llm.model),
                "reviews": self.reviewer.reviews,
                "last_error": self.reviewer.last_error,
                "state": self.reviewer.state,
                "detail": self.reviewer.state_detail,
            },
            "export": {
                "local": self.cfg.export.local,
                "local_path": self.cfg.export.local_path,
                "remote": self.cfg.export.protocol if self.cfg.export.remote else None,
                "only_confirmed": self.cfg.export.only_confirmed,
                "last_error": self.exporter.last_error,
            },
        }

    async def start(self) -> None:
        Path(self.cfg.storage_path).mkdir(parents=True, exist_ok=True)
        await self.api.start()
        for cam in self.cfg.cameras:
            if not cam.enabled:
                continue
            if not cam.main_url:
                _LOGGER.error("Camera %s: no stream URL (set host or rtsp_main)", cam.name)
                continue
            controller = controller_for(self.session, cam, cam.ptz)
            if controller is not None:
                self.ptz[cam.id] = controller
            tracker = OrientationTracker(cam, controller, self._masks_changed)
            self.trackers[cam.id] = tracker
            if tracker.needs_polling:
                # know the orientation before recording starts
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(tracker.refresh(), 6)
            tracker.start()
            if cam.record in ("events", "continuous"):
                rec = self._recorder(cam)
                rec.start()
                self._recorders[cam.id] = rec
            if cam.type == "reolink" and cam.uses_camera_events and cam.host:
                poller = ReolinkPoller(self.session, cam, self.events.trigger)
                poller.start()
                self._workers.append(poller)
            if cam.uses_motion and cam.sub_url:
                det = self._motion_detector(cam)
                det.start()
                self._motion[cam.id] = det
            _LOGGER.info(
                "Camera %s (%s): capture=%s record=%s detect=%s objects=%s",
                cam.name,
                cam.type,
                cam.capture,
                cam.record,
                cam.detect,
                ",".join(cam.objects),
            )
        self.retention.start()
        self._llm_watch = asyncio.create_task(self._watch_llm(), name="llm-watch")
        await self._announce()

    async def _watch_llm(self) -> None:
        """Check the AI server regularly: the web UI shows whether it really works."""
        while True:
            before = self.reviewer.state
            await self.reviewer.probe()
            if self.reviewer.state != before:
                self.api.publish({"type": "llm", "state": self.reviewer.state})
            await asyncio.sleep(15 if self.reviewer.state in ("loading", "checking") else 60)

    async def _announce(self) -> None:
        """Tell Home Assistant (via Supervisor discovery) where the API is."""
        token = supervisor_token()
        if not token:
            return
        try:
            async with self.session.post(
                "http://supervisor/discovery",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "service": "alcedo_nvr",
                    "config": {"host": self.hostname, "port": 8765, "api_key": self.api_key},
                },
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                _LOGGER.info("Discovery sent to Home Assistant (status %s)", resp.status)
        except (TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.warning("Discovery failed: %s", err)

    async def stop(self) -> None:
        if self._llm_watch is not None:
            self._llm_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._llm_watch
        for task in list(self._switching):
            await asyncio.gather(task, return_exceptions=True)
        for tracker in self.trackers.values():
            await tracker.stop()
        for worker in [*self._workers, *self._recorders.values(), *self._motion.values()]:
            await worker.stop()
        await self.events.stop()
        await self.timelapse.stop()
        await self.retention.stop()
        await self.api.stop()
        await self.session.close()
        self.store.close()


async def recognise_option_cameras(settings: Settings) -> None:
    """Cameras in the app options without a type: find out what they are (once).

    Only cameras with a host and no RTSP address need this; the result is kept
    in /data/settings.json (per name and host) so later starts are instant.
    """
    try:
        options = json.loads(OPTIONS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    known = settings.load()["detected"]
    todo = [
        c
        for c in options.get("cameras", [])
        if not c.get("type")
        and not c.get("rtsp_main")
        and c.get("host")
        and (known.get(c.get("name", ""), {}).get("host") != str(c["host"]).strip())
    ]
    if not todo:
        return
    async with aiohttp.ClientSession() as session:

        async def _one(cam: dict[str, Any]) -> None:
            name, host = cam["name"], str(cam["host"]).strip()
            try:
                result = await asyncio.wait_for(
                    probe_camera(session, host, cam.get("username", ""), cam.get("password", "")),
                    90,
                )
            except (TimeoutError, ProbeError) as err:
                _LOGGER.warning("Camera %s could not be recognised: %s", name, err or "timeout")
                return
            if not result.get("ok"):
                _LOGGER.warning(
                    "Camera %s could not be recognised (%s) - add its rtsp_main address",
                    name,
                    result.get("reason"),
                )
                return
            found = {
                k: v
                for k, v in result["camera"].items()
                if k in ("rtsp_main", "rtsp_sub", "use_https")
            }
            await asyncio.to_thread(
                settings.set_detected, name, {**found, "type": result["type"], "host": host}
            )
            _LOGGER.info(
                "Camera %s recognised: %s %s", name, result["type"], result.get("model", "")
            )

        await asyncio.gather(*(_one(c) for c in todo))


async def main() -> None:
    settings = Settings()
    pulls = PullJobs()
    offers = Offers()
    builtin = BuiltinAI()
    await recognise_option_cameras(settings)
    cfg = load_options(managed=ManagedCameras().load(), settings=settings.load())
    level = getattr(logging, cfg.log_level.upper(), logging.INFO)
    handler = logging.StreamHandler()
    handler.addFilter(RedactingFilter(cfg))
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=level, handlers=[handler])
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    managed = ManagedCameras()
    while True:
        _LOGGER.info("Alcedo NVR %s starting with %d camera(s)", __version__, len(cfg.cameras))
        app = AlcedoApp(cfg, managed, settings, pulls, offers, builtin)
        await app.start()
        stopping = asyncio.ensure_future(stop.wait())
        reloading = asyncio.ensure_future(app.reload_requested.wait())
        await asyncio.wait({stopping, reloading}, return_when=asyncio.FIRST_COMPLETED)
        stopping.cancel()
        reloading.cancel()
        await app.stop()
        if stop.is_set():
            _LOGGER.info("Stopped")
            return
        _LOGGER.info("Settings changed, restarting the cameras")
        await recognise_option_cameras(settings)
        cfg = load_options(managed=managed.load(), settings=settings.load())
        handler.filters.clear()
        handler.addFilter(RedactingFilter(cfg))


if __name__ == "__main__":
    asyncio.run(main())
