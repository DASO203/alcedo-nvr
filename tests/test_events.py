"""Event lifecycle test with fake camera and fake LLM (no ffmpeg needed)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).parents[1] / "alcedo_nvr" / "rootfs" / "app"))

from alcedo import events as events_mod
from alcedo.config import parse_options
from alcedo.events import EventManager, EventStore
from alcedo.export import Exporter
from alcedo.llm import Verdict

JPEG = b"\xff\xd8fakejpeg\xff\xd9"


class FakeReviewer:
    def __init__(self, alarm: bool) -> None:
        self.alarm = alarm
        self.enabled = True
        self.calls = 0
        self.frames = 2
        self.image_width = 768

    async def review(self, camera, trigger, images):
        self.calls += 1
        return Verdict(
            alarm=self.alarm,
            confidence=0.9,
            objects=["person"],
            description="Person am Tor",
            model="fake",
            seconds=0.1,
        )

    def is_confirmed(self, verdict):
        return verdict.alarm


async def _run(tmp: Path, alarm: bool, **extra):
    opts = {
        "cameras": [{"name": "Tor", "type": "generic", "rtsp_main": "rtsp://x", "record": "off"}],
        "storage_path": str(tmp / "store"),
        "post_seconds": 2,
        "segment_seconds": 2,
        "llm_enabled": True,
        "llm_url": "http://x",
        "llm_model": "m",
        "llm_frames": 2,
        "export_local": True,
        "export_local_path": str(tmp / "export"),
        "export_only_confirmed": True,
        **extra,
    }
    cfg = parse_options(opts)
    store = EventStore(tmp / "events.db")
    published = []

    async def snapshot(cam):
        return JPEG

    async def no_scale(data, width=768):
        return data

    events_mod.scale_jpeg = no_scale
    reviewer = FakeReviewer(alarm)
    mgr = EventManager(cfg, store, reviewer, Exporter(cfg.export), snapshot, published.append)
    await mgr.trigger("tor", "motion", "motion")
    await asyncio.sleep(0.5)
    await mgr.trigger("tor", "motion", "person")  # same event, new label
    for _ in range(40):
        await asyncio.sleep(0.5)
        if any(m["type"] == "event_end" for m in published):
            break
    rows = await store.recent()
    return rows, published, reviewer


def test_confirmed_event_is_exported(tmp_path: Path):
    rows, published, reviewer = asyncio.run(_run(tmp_path, alarm=True))
    assert len(rows) == 1
    ev = rows[0]
    assert ev["confirmed"] is True and ev["state"] == "done"
    assert ev["labels"] == ["motion", "person"]
    assert ev["verdict"]["description"] == "Person am Tor"
    assert ev["exported"] == {"local": "ok"}
    export = tmp_path / "export"
    assert not [p for p in export.iterdir() if p.is_dir()]  # one folder, no sub folders
    exported = sorted(export.glob("*.jpg"))
    # capture "both" (default): picture series instead of a single snapshot
    assert len(exported) == len(ev["images"]) >= 1
    # readable names: local date + time + camera
    import re

    assert all(
        re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_Tor(_\d+)?\.jpg", f.name)
        for f in exported
    )
    assert all(f.read_bytes() == JPEG for f in exported)
    assert ev["capture"] == "both"
    assert reviewer.calls == 1
    types = [m["type"] for m in published]
    assert types[0] == "event_start" and "event_verdict" in types and types[-1] == "event_end"


def test_rejected_event_is_deleted(tmp_path: Path):
    rows, published, _ = asyncio.run(_run(tmp_path, alarm=False))
    assert rows == []  # not in the list or the timeline
    assert not list((tmp_path / "store").rglob("*.jpg"))  # no pictures left
    assert not list((tmp_path / "store").rglob("*.mp4"))
    assert not (tmp_path / "export").exists()
    end = published[-1]
    assert end["type"] == "event_end" and end["event"]["removed"] is True


def test_rejected_event_is_kept_but_not_exported(tmp_path: Path):
    rows, _, _ = asyncio.run(_run(tmp_path, alarm=False, keep_rejected=True))
    assert rows[0]["confirmed"] is False
    assert rows[0]["exported"] == {}
    assert not (tmp_path / "export").exists()


def test_export_files_by_capture_mode():
    from alcedo.events import Event, export_files

    def ev(capture, clip="c.mp4", images=("1.jpg", "2.jpg"), snap="s.jpg"):
        return Event(
            id="x",
            camera="c",
            trigger="t",
            start=0,
            last_seen=0,
            capture=capture,
            clip=clip,
            images=list(images),
            snapshot=snap,
        )

    assert export_files(ev("video")) == ["c.mp4"]
    assert export_files(ev("images")) == ["1.jpg", "2.jpg"]
    assert export_files(ev("both")) == ["c.mp4", "1.jpg", "2.jpg"]
    # nothing captured -> at least the snapshot
    assert export_files(ev("video", clip=None)) == ["s.jpg"]
    assert export_files(ev("images", images=())) == ["s.jpg"]


def test_on_demand_clip_although_the_stream_starts_late(tmp_path: Path, monkeypatch):
    """Ring: one motion event, the stream needs seconds - the clip must not be empty."""
    import time

    from alcedo.media import Segment

    monkeypatch.setattr(events_mod, "ON_DEMAND_MIN_SECONDS", 3)
    started = {}

    class FakeRecorder:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            started["at"] = time.time()

        async def stop(self):
            started["stopped"] = True

    clips = []

    def segments(_folder):
        t = started["at"]  # first segments only after the 2 s post time (stream starting)
        return [Segment(t + 2.5, tmp_path / "a.mp4"), Segment(t + 3.5, tmp_path / "b.mp4")]

    async def build(chosen, target, start=None, end=None):
        clips.append([s.path.name for s in chosen])
        return True

    monkeypatch.setattr(events_mod, "Recorder", FakeRecorder)
    monkeypatch.setattr(events_mod, "list_segments", segments)
    monkeypatch.setattr(events_mod, "build_clip", build)

    async def run():
        opts = {
            "cameras": [
                {"name": "Klingel", "type": "ring", "rtsp_main": "rtsp://ring:8554/a_live"}
            ],
            "storage_path": str(tmp_path / "store"),
            "post_seconds": 2,
            "segment_seconds": 1,
            "export_local": False,  # do not write into /media of the test machine
        }
        cfg = parse_options(opts)
        assert cfg.cameras[0].record == "on_demand"
        published = []

        async def snapshot(cam):
            return JPEG

        reviewer = FakeReviewer(True)
        reviewer.enabled = False
        mgr = EventManager(
            cfg,
            EventStore(tmp_path / "e.db"),
            reviewer,
            Exporter(cfg.export),
            snapshot,
            published.append,
        )
        await mgr.trigger("klingel", "webhook", "motion")  # a single trigger (Ring event)
        for _ in range(40):
            await asyncio.sleep(0.5)
            if any(m["type"] == "event_end" for m in published):
                break
        end = next(m for m in published if m["type"] == "event_end")["event"]
        assert end["end"] - end["start"] < 0.5  # the motion itself was short
        return published

    asyncio.run(run())
    assert started.get("stopped") and clips == [["a.mp4", "b.mp4"]]


def test_on_demand_counts_from_the_first_picture(tmp_path: Path, monkeypatch):
    """Ring needs ~15 s until the first picture: 30 s of video count from there."""
    from alcedo.media import Segment

    found = [Segment(95.0, tmp_path / "old.mp4"), Segment(115.0, tmp_path / "a.mp4")]
    monkeypatch.setattr(events_mod, "list_segments", lambda _folder: found)
    manager = events_mod.EventManager.__new__(events_mod.EventManager)
    manager.storage = tmp_path
    assert manager._first_video("klingel", 100.0) == 115.0
    assert manager._first_video("klingel", 120.0) is None


def test_clip_waits_for_long_segments(tmp_path: Path, monkeypatch):
    """A copied stream with rare key frames: the clip waits until its segment is closed."""
    from alcedo.media import Segment

    calls = {"n": 0}

    def segments(_folder):
        calls["n"] += 1
        now = time.time()
        # the segment holding the alarm closes only on the 3rd look
        base = [Segment(now - 100, tmp_path / "a.mp4"), Segment(now - 40, tmp_path / "b.mp4")]
        return base + ([Segment(now + 1, tmp_path / "c.mp4")] if calls["n"] >= 3 else [])

    clips = []

    async def build(chosen, target, start=None, end=None):
        clips.append([s.path.name for s in chosen])
        return True

    async def fast_sleep(_s):
        await real_sleep(0)

    real_sleep = asyncio.sleep
    monkeypatch.setattr(events_mod, "list_segments", segments)
    monkeypatch.setattr(events_mod, "build_clip", build)

    async def run():
        cfg = parse_options(
            {
                "cameras": [{"name": "Hof", "rtsp_main": "rtsp://cam/main"}],
                "storage_path": str(tmp_path / "store"),
                "post_seconds": 1,
                "pre_seconds": 1,
                "export_local": False,
            }
        )
        reviewer = FakeReviewer(True)
        reviewer.enabled = False

        async def snapshot(cam):
            return JPEG

        mgr = EventManager(
            cfg, EventStore(tmp_path / "e.db"), reviewer, Exporter(cfg.export), snapshot, print
        )
        cam = cfg.cameras[0]
        monkeypatch.setattr(events_mod.asyncio, "sleep", fast_sleep)
        assert await mgr._segment_closed(cam.id, time.time() - 30)
        assert calls["n"] == 3

    asyncio.run(run())
