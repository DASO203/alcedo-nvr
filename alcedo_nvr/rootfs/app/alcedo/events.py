"""Event lifecycle: trigger -> snapshot -> LLM review -> clip -> export."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Any

from .archive import THUMB_SUFFIX
from .config import AppConfig, CameraConfig
from .export import Exporter
from .llm import LlmReviewer
from .media import (
    Recorder,
    Segment,
    build_clip,
    list_segments,
    scale_jpeg,
    select_segments,
    why_no_clip,
)

_LOGGER = logging.getLogger(__name__)

MAX_EVENT_SECONDS = 300
# on demand (Ring): the stream only starts with the event and needs 5-15 s until the
# first picture. Such events record at least this long FROM THE FIRST PICTURE on ...
ON_DEMAND_MIN_SECONDS = 30
# ... and wait this long for the stream to start at all
ON_DEMAND_START_LIMIT = 60
SERIES_MAX = 10  # pictures per alarm (capture images / both)
SERIES_INTERVAL = 1.0
# a running recorder: wait at most this long for the segment holding the alarm's
# end to be closed (copied streams cut segments at key frames only - a camera with
# rare key frames writes segments much longer than segment_seconds)
CLOSE_WAIT_SECONDS = 120
# an alarm cut off by a restart: finished (video, export) when it is at most this old
RECOVER_SECONDS = 3600
SnapshotFn = Callable[[CameraConfig], Awaitable[bytes]]
Publisher = Callable[[dict[str, Any]], None]


@dataclass(slots=True)
class Event:
    id: str
    camera: str
    trigger: str
    start: float
    last_seen: float
    labels: set[str] = field(default_factory=set)
    end: float | None = None
    state: str = "active"  # active | done
    confirmed: bool | None = None
    verdict: dict[str, Any] | None = None
    snapshot: str | None = None
    clip: str | None = None
    images: list[str] = field(default_factory=list)
    capture: str = "both"
    exported: dict[str, str] = field(default_factory=dict)
    archive: dict[str, list[str]] = field(default_factory=dict)  # target -> files there
    pruned: bool = False  # local copies deleted (kept at the export target)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "camera": self.camera,
            "trigger": self.trigger,
            "labels": sorted(self.labels),
            "start": self.start,
            "end": self.end,
            "state": self.state,
            "confirmed": self.confirmed,
            "verdict": self.verdict,
            "snapshot_path": self.snapshot,
            "clip_path": self.clip,
            "images": self.images,
            "capture": self.capture,
            "exported": self.exported,
            "archive": self.archive,
            "pruned": self.pruned,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Event:
        """The event as saved by as_dict()."""
        start = float(data["start"])
        return cls(
            id=data["id"],
            camera=data["camera"],
            trigger=data.get("trigger") or "",
            start=start,
            last_seen=float(data.get("end") or start),
            labels=set(data.get("labels") or []),
            end=data.get("end"),
            state=data.get("state") or "active",
            confirmed=data.get("confirmed"),
            verdict=data.get("verdict"),
            snapshot=data.get("snapshot_path"),
            clip=data.get("clip_path"),
            images=list(data.get("images") or []),
            capture=data.get("capture") or "both",
            exported=dict(data.get("exported") or {}),
            archive=dict(data.get("archive") or {}),
            pruned=bool(data.get("pruned")),
        )


def in_latest(event: dict[str, Any], cam: CameraConfig | None, rules: dict[str, bool]) -> bool:
    """Whether "Latest events" on the live page shows this event (settings: ``latest``)."""
    confirmed = event.get("confirmed")
    if confirmed is None:
        return rules["reviewing"]
    if not confirmed:
        return rules["dismissed"]
    if not rules["alarms"]:
        return False
    if not rules["as_captured"] or event.get("clip_path"):
        return True
    # no video (yet): fine for Ring (its stream often starts too late) and for
    # cameras that are not set to record any
    if cam is not None and (cam.type == "ring" or cam.record == "off"):
        return True
    capture = cam.capture if cam is not None else event.get("capture", "both")
    if capture == "video":
        return False
    return capture == "images" or event.get("state") == "done"  # both: wait for the video


_UNSAFE_NAME = re.compile(r"[^\w\-]+")
_NOT_PRUNED = "coalesce(json_extract(data, '$.pruned'), 0) = 0"


def file_stem(ts: float, camera_name: str) -> str:
    """Readable file name: local date and time + camera ("2026-12-02_08-27-38_Einfahrt")."""
    stamp = datetime.fromtimestamp(ts).strftime("%Y-%m-%d_%H-%M-%S")
    name = _UNSAFE_NAME.sub("-", camera_name.strip()).strip("-") or "camera"
    return f"{stamp}_{name}"


def unique_path(folder: Path, stem: str, ext: str) -> Path:
    """``folder/stem.ext`` or ``stem_2.ext`` ... if it exists already (blocking)."""
    path, n = folder / f"{stem}{ext}", 2
    while path.exists():
        path, n = folder / f"{stem}_{n}{ext}", n + 1
    return path


def day_of(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).astimezone().strftime("%Y-%m-%d")


class EventStore:
    """Tiny SQLite store (in /data, survives restarts and is part of app backups)."""

    def __init__(self, path: Path) -> None:
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, camera TEXT, start REAL,"
            " data TEXT)"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS ev_start ON events(start)")
        self._db.commit()
        self._lock = asyncio.Lock()

    def close(self) -> None:
        self._db.close()

    async def save(self, event: Event) -> None:
        async with self._lock:
            await asyncio.to_thread(self._save, event)

    def _save(self, event: Event) -> None:
        self._save_dict(event.as_dict())

    def _save_dict(self, data: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO events VALUES (?,?,?,?)",
            (data["id"], data["camera"], data["start"], json.dumps(data)),
        )
        self._db.commit()

    async def save_raw(self, data: dict[str, Any]) -> None:
        """Save an event given as dict (archive updates, imported alarms)."""
        async with self._lock:
            await asyncio.to_thread(self._save_dict, data)

    async def recent(self, limit: int = 50, camera: str | None = None) -> list[dict[str, Any]]:
        def _q() -> list[dict[str, Any]]:
            sql = "SELECT data FROM events"
            args: tuple[Any, ...] = ()
            if camera:
                sql += " WHERE camera = ?"
                args = (camera,)
            sql += " ORDER BY start DESC LIMIT ?"
            return [json.loads(r[0]) for r in self._db.execute(sql, (*args, limit))]

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def get(self, event_id: str) -> dict[str, Any] | None:
        def _q() -> dict[str, Any] | None:
            row = self._db.execute("SELECT data FROM events WHERE id = ?", (event_id,)).fetchone()
            return json.loads(row[0]) if row else None

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def between(self, start: float, end: float) -> list[dict[str, Any]]:
        def _q() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT data FROM events WHERE start >= ? AND start < ? ORDER BY start",
                (start, end),
            )
            return [json.loads(r[0]) for r in rows]

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def older_than(self, ts: float) -> list[dict[str, Any]]:
        def _q() -> list[dict[str, Any]]:
            # alarms whose media is only at the export target have nothing to delete
            rows = self._db.execute(
                f"SELECT data FROM events WHERE start < ? AND {_NOT_PRUNED}",  # noqa: S608 - constant
                (ts,),
            )
            return [json.loads(r[0]) for r in rows]

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def pruned_unretired(self, ts: float) -> list[dict[str, Any]]:
        """Alarms pruned right away whose retention ended, but whose leftovers remain.

        "Only at the export target - right away" deletes the exported files at
        once; the full size picture stays until the end of "Keep recordings".
        These alarms are pruned, so older_than() does not return them.
        """

        def _q() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT data FROM events WHERE start < ? "
                "AND coalesce(json_extract(data, '$.pruned'), 0) = 1 "
                "AND coalesce(json_extract(data, '$.retired'), 0) = 0",
                (ts,),
            )
            return [json.loads(r[0]) for r in rows]

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def with_list_picture(self, ts: float) -> list[dict[str, Any]]:
        """Alarms kept only at the export target that still have a local list picture."""

        def _q() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT data FROM events WHERE start < ? "
                "AND coalesce(json_extract(data, '$.pruned'), 0) = 1 "
                "AND coalesce(json_extract(data, '$.pictures_removed'), 0) = 0 "
                "AND coalesce(json_extract(data, '$.imported'), 0) = 0",
                (ts,),
            )
            return [json.loads(r[0]) for r in rows]

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def local_files(self) -> set[str]:
        """Files of alarms whose media is still local (not yet only at an export target)."""

        def _q() -> set[str]:
            files: set[str] = set()
            rows = self._db.execute(f"SELECT data FROM events WHERE {_NOT_PRUNED}")  # noqa: S608
            for (data,) in rows:
                ev = json.loads(data)
                for path in (ev.get("clip_path"), ev.get("snapshot_path"), *ev.get("images", [])):
                    if path:
                        files.add(str(path))
            return files

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def pcloud_counts(self) -> dict[str, int]:
        """Alarms in pCloud, and alarms that wait for their pCloud upload to finish."""

        def _q() -> dict[str, int]:
            row = self._db.execute(
                "SELECT "
                "coalesce(sum(json_extract(data, '$.archive.pcloud') IS NOT NULL), 0), "
                "coalesce(sum(coalesce(json_extract(data, '$.retire_pending'), 0) = 1), 0) "
                "FROM events"
            ).fetchone()
            return {"in_pcloud": int(row[0]), "waiting": int(row[1])}

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def oldest(self, n: int) -> list[dict[str, Any]]:
        def _q() -> list[dict[str, Any]]:
            rows = self._db.execute(
                f"SELECT data FROM events WHERE {_NOT_PRUNED} ORDER BY start ASC LIMIT ?",  # noqa: S608
                (n,),
            )
            return [json.loads(r[0]) for r in rows]

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def rejected(self) -> list[dict[str, Any]]:
        """Finished alarms the AI said are no alarm (kept by versions before 0.9.25)."""

        def _q() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT data FROM events WHERE json_extract(data, '$.confirmed') = 0 "
                "AND json_extract(data, '$.state') = 'done'"
            )
            return [json.loads(r[0]) for r in rows]

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def unfinished(self) -> list[dict[str, Any]]:
        """Alarms still marked as running (right after a start: cut off by the restart)."""

        def _q() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT data FROM events WHERE json_extract(data, '$.state') = 'active' "
                "ORDER BY start"
            )
            return [json.loads(r[0]) for r in rows]

        async with self._lock:
            return await asyncio.to_thread(_q)

    async def delete(self, event_id: str) -> None:
        def _q() -> None:
            self._db.execute("DELETE FROM events WHERE id = ?", (event_id,))
            self._db.commit()

        async with self._lock:
            await asyncio.to_thread(_q)

    async def stats_since(self, ts: float) -> dict[str, dict[str, int]]:
        def _q() -> dict[str, dict[str, int]]:
            out: dict[str, dict[str, int]] = {}
            for (data,) in self._db.execute("SELECT data FROM events WHERE start >= ?", (ts,)):
                ev = json.loads(data)
                s = out.setdefault(ev["camera"], {"events": 0, "confirmed": 0})
                s["events"] += 1
                s["confirmed"] += 1 if ev.get("confirmed") else 0
            return out

        async with self._lock:
            return await asyncio.to_thread(_q)


def export_files(event: Event) -> list[str]:
    """Files an alarm hands on (local / SFTP / pCloud), depending on the capture mode."""
    files: list[str] = []
    if event.capture != "images" and event.clip:
        files.append(event.clip)
    if event.capture != "video":
        files.extend(event.images)
    if not files and event.snapshot:
        files.append(event.snapshot)  # nothing else was captured
    return files


class EventManager:
    """Creates and finishes events for all cameras."""

    def __init__(
        self,
        cfg: AppConfig,
        store: EventStore,
        reviewer: LlmReviewer,
        exporter: Exporter,
        snapshot: SnapshotFn,
        publish: Publisher,
        recorder_status: Callable[[str, bool], None] | None = None,
        recorder_filter: Callable[[str], str] | None = None,
        archive: Any = None,
    ) -> None:
        self._archive = archive  # keep media only at the export target
        self._cfg = cfg
        self._cams = {c.id: c for c in cfg.cameras}
        self._store = store
        self._reviewer = reviewer
        self._exporter = exporter
        self._snapshot = snapshot
        self._publish = publish
        self._active: dict[str, Event] = {}
        self._open: dict[str, Event] = {}  # not finished yet (also: clip being built)
        self._tasks: set[asyncio.Task] = set()
        self.paused: set[str] = set()
        self.storage = Path(cfg.storage_path)
        self._recorder_status = recorder_status or (lambda _cam, _on: None)
        self._on_demand: dict[str, Recorder] = {}
        self._recorder_filter = recorder_filter or (lambda _cam: "")  # privacy masks

    def active(self, camera_id: str) -> Event | None:
        return self._active.get(camera_id)

    def _first_video(self, camera_id: str, since: float) -> float | None:
        """When the on-demand recorder wrote its first segment for this event (blocking).

        ffmpeg opens a segment only with the first picture, so this is the moment
        the stream really delivers video.
        """
        for segment in list_segments(self.segments_dir(camera_id)):
            if segment.start >= since - 1:
                return segment.start
        return None

    async def _segment_closed(self, camera_id: str, until: float) -> bool:
        """Wait until a segment started after *until* (the one holding it is closed)."""
        await asyncio.sleep(max(0.0, until - time.time()) + 2)
        deadline = time.time() + CLOSE_WAIT_SECONDS
        while True:
            segments = await asyncio.to_thread(list_segments, self.segments_dir(camera_id))
            if segments and segments[-1].start > until:
                return True
            if time.time() >= deadline:
                _LOGGER.info(
                    "Camera %s: the recording segment is still open %d s after the alarm"
                    " - rare key frames? The clip uses it as written so far",
                    camera_id,
                    CLOSE_WAIT_SECONDS,
                )
                return False
            await asyncio.sleep(2)

    def segments_dir(self, camera_id: str) -> Path:
        return self.storage / "segments" / camera_id

    def _spawn(self, coro: Awaitable[Any], name: str) -> None:
        task = asyncio.create_task(coro, name=name)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def trigger(self, camera_id: str, trigger: str, label: str) -> None:
        """Called by every alarm source."""
        cam = self._cams.get(camera_id)
        if cam is None or not cam.enabled or camera_id in self.paused:
            return
        now = time.time()
        event = self._active.get(camera_id)
        if event is not None:
            event.last_seen = now
            if label not in event.labels:
                event.labels.add(label)
                self._publish({"type": "event_update", "event": event.as_dict()})
            return
        stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%S")
        event = Event(
            id=f"{camera_id}-{stamp}-{secrets.token_hex(2)}",
            camera=camera_id,
            trigger=trigger,
            start=now,
            last_seen=now,
            labels={label},
            capture=cam.capture,
        )
        self._active[camera_id] = event
        self._open[event.id] = event
        _LOGGER.info("Event %s started (%s: %s)", event.id, trigger, label)
        if cam.record == "on_demand" and cam.main_url and camera_id not in self._on_demand:
            # e.g. Ring: only stream while something happens (battery, rate limits)
            rec = Recorder(
                camera_id,
                cam.main_url,
                self.segments_dir(camera_id),
                self._cfg.segment_seconds,
                self._recorder_status,
                self._recorder_filter(camera_id),
                on_demand=True,
            )
            rec.start()
            self._on_demand[camera_id] = rec
        await self._store.save(event)
        self._publish({"type": "event_start", "event": event.as_dict()})
        self._spawn(self._review(cam, event), f"review-{event.id}")
        series = None
        if cam.capture in ("images", "both"):
            series = asyncio.create_task(self._series(cam, event), name=f"series-{event.id}")
            self._tasks.add(series)
            series.add_done_callback(self._tasks.discard)
        self._spawn(self._finish(cam, event, series), f"finish-{event.id}")

    def _event_dir(self, event: Event) -> Path:
        return self.storage / "events" / event.camera / day_of(event.start)

    async def _review(self, cam: CameraConfig, event: Event) -> None:
        """Take frames, store the snapshot and ask the LLM."""
        frames: list[bytes] = []
        count = self._reviewer.frames if self._reviewer.enabled else 1
        for index in range(count):
            if index:
                await asyncio.sleep(1.5)
            try:
                frames.append(await self._snapshot(cam))
            except Exception as err:
                _LOGGER.warning("Snapshot for %s failed: %s", event.id, type(err).__name__)
        if frames:
            folder = self._event_dir(event)
            await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
            target = await asyncio.to_thread(
                unique_path, folder, file_stem(event.start, cam.name), ".jpg"
            )
            await asyncio.to_thread(target.write_bytes, frames[0])
            event.snapshot = str(target)
        if self._reviewer.enabled and frames:
            small = [await scale_jpeg(f, self._reviewer.image_width) for f in frames]
            verdict = await self._reviewer.review(cam.name, ", ".join(sorted(event.labels)), small)
            event.verdict = verdict.as_dict()
            event.confirmed = self._reviewer.is_confirmed(verdict)
            if verdict.error:
                # no verdict (AI paused, timed out, unreachable): not "ALARM (0%)"
                _LOGGER.info(
                    "Event %s not reviewed by the AI (%s) - kept as alarm",
                    event.id,
                    verdict.error,
                )
            else:
                _LOGGER.info(
                    "Event %s reviewed in %.1fs: %s (%.0f%%) %s",
                    event.id,
                    verdict.seconds,
                    "ALARM" if event.confirmed else "no alarm",
                    verdict.confidence * 100,
                    verdict.description,
                )
        else:
            event.confirmed = True  # no LLM -> every camera alarm counts
        await self._store.save(event)
        self._publish({"type": "event_verdict", "event": event.as_dict()})

    async def _series(self, cam: CameraConfig, event: Event) -> None:
        """Keep a short picture series while the event is active (max SERIES_MAX)."""
        folder = self._event_dir(event)
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        while len(event.images) < SERIES_MAX:
            started = time.time()
            try:
                data = await self._snapshot(cam)
            except Exception as err:
                _LOGGER.debug("Series picture for %s failed: %s", event.id, type(err).__name__)
            else:
                # every picture carries the time it was taken
                target = await asyncio.to_thread(
                    unique_path, folder, file_stem(started, cam.name), ".jpg"
                )
                await asyncio.to_thread(target.write_bytes, data)
                event.images.append(str(target))
            if self._active.get(cam.id) is not event:
                break  # event over
            await asyncio.sleep(max(0.0, SERIES_INTERVAL - (time.time() - started)))

    async def _finish(
        self, cam: CameraConfig, event: Event, series: asyncio.Task | None = None
    ) -> None:
        """Wait for the event to end, build the clip and export."""
        post = self._cfg.post_seconds
        on_demand_cam = cam.record == "on_demand"
        video_since: float | None = None
        while True:
            await asyncio.sleep(1)
            now = time.time()
            if now - event.start >= MAX_EVENT_SECONDS:
                break
            if on_demand_cam:
                if video_since is None:
                    video_since = await asyncio.to_thread(self._first_video, cam.id, event.start)
                if video_since is None and now - event.start < ON_DEMAND_START_LIMIT:
                    continue  # the stream is still starting
                if video_since is not None and now - video_since < ON_DEMAND_MIN_SECONDS:
                    continue  # at least 30 s of video
            if now - event.last_seen >= post:
                break
        event.end = event.last_seen
        self._active.pop(cam.id, None)
        closed = True
        if on_demand_cam or cam.record == "off":
            await asyncio.sleep(post + self._cfg.segment_seconds + 2)
        else:
            # wait until the segment that contains end+post is closed: a later one began
            closed = await self._segment_closed(cam.id, event.end + post)
        on_demand = self._on_demand.pop(cam.id, None) if cam.id not in self._active else None
        if on_demand is not None:
            await on_demand.stop()  # all segments are complete now
        while event.confirmed is None:  # review still running
            await asyncio.sleep(1)
        if event.confirmed is False and not self._cfg.keep_rejected:
            await self._discard(event, series)
            return
        if cam.record != "off":
            segments = await asyncio.to_thread(list_segments, self.segments_dir(cam.id))
            clip_from = event.start - self._cfg.pre_seconds
            if on_demand_cam:
                # everything the on-demand recorder wrote for this event (it began late)
                clip_to = None
                chosen = await asyncio.to_thread(
                    select_segments, segments, clip_from, time.time(), include_last=True
                )
            else:
                clip_to = event.end + post
                # still running after the wait: use it as it is (fragmented MP4 is
                # readable while written) instead of no video at all
                chosen = await asyncio.to_thread(
                    select_segments, segments, clip_from, clip_to, include_last=not closed
                )
            if not chosen:
                _LOGGER.warning(
                    "Event %s: no video - %s",
                    event.id,
                    why_no_clip(segments, clip_from, clip_to or time.time(), time.time()),
                )
            await self._build_clip(cam, event, chosen, clip_from, clip_to)
        if series is not None:
            await asyncio.wait({series}, timeout=30)
        await self._deliver(event)

    async def _build_clip(
        self,
        cam: CameraConfig,
        event: Event,
        chosen: list[Segment],
        clip_from: float,
        clip_to: float | None,
    ) -> None:
        folder = self._event_dir(event)
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        target = await asyncio.to_thread(
            unique_path, folder, file_stem(event.start, cam.name), ".mp4"
        )
        if await build_clip(chosen, target, clip_from, clip_to):
            event.clip = str(target)

    async def _deliver(self, event: Event) -> None:
        """The alarm is complete: export it, save it and tell everyone."""
        event.state = "done"
        if event.confirmed or not self._cfg.export.only_confirmed:
            files = [Path(p) for p in export_files(event)]
            event.exported = await self._exporter.export(event.camera, day_of(event.start), files)
        if self._archive is not None:
            data = await self._archive.after_export(event.as_dict())
            event.archive, event.pruned = data.get("archive") or {}, bool(data.get("pruned"))
        await self._store.save(event)
        self._open.pop(event.id, None)
        _LOGGER.info("Event %s finished (clip: %s)", event.id, bool(event.clip))
        self._publish({"type": "event_end", "event": event.as_dict()})

    async def _discard(self, event: Event, series: asyncio.Task | None) -> None:
        """The AI said "no alarm" (rain, animals, shadows ...): delete the alarm.

        No clip is built; its pictures and its entry go, so false alarms take no
        space and do not appear in the list or the timeline.
        """
        if series is not None:
            await asyncio.wait({series}, timeout=30)
        for path in (event.snapshot, *event.images):
            if path:
                await asyncio.to_thread(Path(path).unlink, True)
                await asyncio.to_thread(Path(f"{path}{THUMB_SUFFIX}").unlink, True)
        self._open.pop(event.id, None)
        await self._store.delete(event.id)
        event.snapshot, event.images, event.state = None, [], "done"
        _LOGGER.info("Event %s deleted: the AI found no alarm", event.id)
        # "event_end" so Home Assistant ends the active alarm; no files to hand on
        self._publish({"type": "event_end", "event": {**event.as_dict(), "removed": True}})

    async def recover(self) -> None:
        """After a start: finish the alarms the restart (e.g. saved settings) cut off.

        They stayed "active" for good: no video, never exported, and "no alarm"
        ones were not deleted. Call before the cameras can start new alarms.
        """
        for data in await self._store.unfinished():
            if data.get("confirmed") is False and not self._cfg.keep_rejected:
                await self._discard(Event.from_dict(data), None)
                continue
            if data.get("confirmed") is None:
                data["confirmed"] = True  # never reviewed: counts as alarm, as without AI
            cam = self._cams.get(data["camera"])
            if cam is None or time.time() - data["start"] > RECOVER_SECONDS:
                # its recording is gone; a missing export follows with the retention
                await self._store.save_raw({**data, "state": "done"})
                continue
            event = Event.from_dict(data)
            self._open[event.id] = event
            self._spawn(self._finish_cut_off(cam, event), f"recover-{event.id}")

    async def _finish_cut_off(self, cam: CameraConfig, event: Event) -> None:
        """Video from what was recorded before (and after) the restart, then export."""
        if event.end is None:
            event.end = event.last_seen
        if cam.record != "off" and not event.clip:
            clip_from = event.start - self._cfg.pre_seconds
            clip_to = event.end + self._cfg.post_seconds
            if cam.record == "on_demand":  # the stream began late
                clip_to = max(clip_to, event.start + ON_DEMAND_START_LIMIT + ON_DEMAND_MIN_SECONDS)
            await asyncio.sleep(max(0.0, clip_to + self._cfg.segment_seconds + 2 - time.time()))
            segments = await asyncio.to_thread(list_segments, self.segments_dir(cam.id))
            chosen = await asyncio.to_thread(
                select_segments, segments, clip_from, clip_to, include_last=True
            )
            await self._build_clip(cam, event, chosen, clip_from, clip_to)
        await self._deliver(event)

    async def stop(self) -> None:
        for rec in self._on_demand.values():
            await rec.stop()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for event in self._open.values():  # finished by recover() after the restart
            event.state = "active"
            if event.end is None:
                event.end = event.last_seen
            await self._store.save(event)
