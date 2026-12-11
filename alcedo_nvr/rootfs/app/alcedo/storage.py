"""Retention: keeps the disk from filling up.

* Event-only cameras keep just a short ring buffer of segments (pre-roll).
* Continuous cameras keep segments for ``retention_days``.
* Events (snapshot + clip) are kept for ``retention_days``.
* ``max_storage_percent`` is Alcedo's own share of the disk. Only when Alcedo's
  data is above it, the oldest recordings and then the oldest events are removed
  (at most EVENTS_PER_RUN events per run). The export folder is never touched.
* When the disk is about to run full because of *other* data (backups, other
  apps, an update), only the short pre-roll buffers are freed - events are
  never deleted for someone else's data. (Before 0.9.6 the fill level of the
  whole disk counted, and Alcedo could delete all its events.)
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import shutil
import time
from typing import Any

from .archive import THUMB_SUFFIX
from .config import AppConfig
from .events import MAX_EVENT_SECONDS, EventStore
from .media import Segment, list_segments

_LOGGER = logging.getLogger(__name__)
INTERVAL = 300
MIN_FREE = 2 * 1024**3  # bytes: below this the disk is about to run full
EVENTS_PER_RUN = 20  # disk pressure removes at most this many events per run (5 min)


def expired_segments(segments: list[Segment], keep_seconds: float, now: float) -> list[Segment]:
    """Segments older than *keep_seconds*; the newest segment is always kept."""
    return [s for s in segments[:-1] if now - s.start > keep_seconds]


def disk_percent(path: str) -> float:
    usage = shutil.disk_usage(path)
    return usage.used / usage.total * 100


def folder_bytes(path: Path, skip: Path | None = None) -> int:
    """Size of everything below *path* (without *skip*, e.g. the export folder)."""
    total = 0
    stack = [path]
    skip_s = str(skip) if skip else None
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.path != skip_s:
                        stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


class Retention:
    def __init__(self, cfg: AppConfig, store: EventStore) -> None:
        self._cfg = cfg
        self._store = store
        self._task: asyncio.Task | None = None
        self.last_run: float | None = None
        self.deleted_segments = 0
        self.deleted_events = 0
        self.archive: Any = None  # Archive: alarms kept at the export target stay listed
        self.own_bytes: int | None = None  # Alcedo's data (shown in the web UI)
        self.disk_total: int | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="retention")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                _LOGGER.exception("Retention run failed")
            await asyncio.sleep(INTERVAL)

    def _buffer_seconds(self) -> float:
        c = self._cfg
        return c.pre_seconds + c.post_seconds + MAX_EVENT_SECONDS + 3 * c.segment_seconds + 60

    async def run_once(self) -> None:
        cfg, now = self._cfg, time.time()
        storage = Path(cfg.storage_path)
        keep_events = cfg.retention_days * 86400
        for cam in cfg.cameras:
            keep = keep_events if cam.record == "continuous" else self._buffer_seconds()
            segments = await asyncio.to_thread(list_segments, storage / "segments" / cam.id)
            for seg in expired_segments(segments, keep, now):
                await asyncio.to_thread(seg.path.unlink, True)
                self.deleted_segments += 1
        for folder, max_age in (
            (storage / "timelapse", 2 * 86400),
            (storage / "timelapse" / "parts", keep_events),
        ):
            if folder.is_dir():
                for file in await asyncio.to_thread(lambda f=folder: list(f.glob("*.mp4"))):
                    if now - file.stat().st_mtime > max_age:
                        await asyncio.to_thread(file.unlink, True)
        tmp = storage / "tmp"  # timeline playback clips
        if tmp.is_dir():
            for clip in await asyncio.to_thread(lambda: list(tmp.glob("*.mp4"))):
                if now - clip.stat().st_mtime > 3600:
                    await asyncio.to_thread(clip.unlink, True)
        for event in await self._store.older_than(now - keep_events):
            await self._delete_event(event)
        if storage.exists():
            await self._disk_pressure(storage)
        self.last_run = now

    async def _disk_pressure(self, storage: Path) -> None:
        """Free space - but only Alcedo's own data, and only as much as needed."""
        cfg = self._cfg
        export = Path(cfg.export.local_path)
        own = await asyncio.to_thread(folder_bytes, storage, export)
        usage = await asyncio.to_thread(shutil.disk_usage, str(storage))
        self.own_bytes, self.disk_total = own, usage.total
        limit = usage.total * cfg.max_storage_percent / 100
        over_share = own - limit  # Alcedo itself uses more than its share
        short = MIN_FREE - usage.free  # the disk is about to run full
        need = max(over_share, short, 0)
        if need <= 0:
            return
        freed = await self._free_segments(storage, need)
        if over_share > freed:
            events = await self._store.oldest(EVENTS_PER_RUN)
            for event in events:
                await self._delete_event(event, force=True)
            if events:
                _LOGGER.info(
                    "Alcedo uses %.1f GB, more than its share (%s%% of the disk): "
                    "removed the %d oldest events",
                    own / 1e9,
                    cfg.max_storage_percent,
                    len(events),
                )
        elif short > freed:
            _LOGGER.warning(
                "The disk is almost full (%.1f GB free), mostly not by Alcedo (%.1f GB) - "
                "no events are deleted. Free space in Home Assistant (e.g. old backups).",
                usage.free / 1e9,
                own / 1e9,
            )

    async def _free_segments(self, storage: Path, need: float) -> int:
        """Remove the oldest recording segments (never the newest of a camera)."""
        segments: list[Segment] = []
        for cam in self._cfg.cameras:
            found = await asyncio.to_thread(list_segments, storage / "segments" / cam.id)
            segments.extend(found[:-1])
        segments.sort()
        freed, removed = 0, 0
        for seg in segments:
            if freed >= need:
                break
            try:
                size = seg.path.stat().st_size
            except OSError:
                continue
            await asyncio.to_thread(seg.path.unlink, True)
            freed += size
            removed += 1
            self.deleted_segments += 1
        if removed:
            _LOGGER.info(
                "Disk pressure: removed %d oldest segments (%.1f GB)", removed, freed / 1e9
            )
        return freed

    async def _delete_event(self, event: dict, force: bool = False) -> None:
        if self.archive is not None and await self.archive.retire(event, force):
            # the media is at an export target: only the local files go, the alarm stays
            self.deleted_events += 1
            return
        paths = [event.get("clip_path"), event.get("snapshot_path"), *event.get("images", [])]
        for path in paths:
            if path:
                await asyncio.to_thread(Path(path).unlink, True)
                await asyncio.to_thread(Path(f"{path}{THUMB_SUFFIX}").unlink, True)
        await self._store.delete(event["id"])
        self.deleted_events += 1
