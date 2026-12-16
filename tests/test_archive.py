"""Keep alarms only at the export target, play them from there, find older ones."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "alcedo_nvr/rootfs/app"))

from alcedo import archive as archive_mod
from alcedo.archive import Archive, group_files, parse_name, parse_range
from alcedo.config import parse_options
from alcedo.events import EventStore


def _cfg(tmp_path: Path, **extra):
    opts = {
        "cameras": [{"name": "Einfahrt", "type": "generic", "rtsp_main": "rtsp://x/1"}],
        "storage_path": str(tmp_path / "rec"),
        "export_local": True,
        "export_local_path": str(tmp_path / "export"),
        "export_delete_local": True,
        **extra,
    }
    return parse_options(opts, [], {})


def _event(tmp_path: Path, name: str = "2026-12-02_08-27-38_Einfahrt") -> dict:
    folder = tmp_path / "rec/events/einfahrt/2026-12-02"
    folder.mkdir(parents=True, exist_ok=True)
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (1280, 720), (80, 80, 80)).save(buf, "JPEG")
    (folder / f"{name}.mp4").write_bytes(b"video" * 1000)
    (folder / f"{name}.jpg").write_bytes(buf.getvalue())
    return {
        "id": "einfahrt-1-ab12",
        "camera": "einfahrt",
        "start": 1764660458.0,
        "confirmed": True,
        "capture": "video",
        "clip_path": str(folder / f"{name}.mp4"),
        "snapshot_path": str(folder / f"{name}.jpg"),
        "images": [],
        "exported": {"local": "ok"},
    }


def test_names_and_ranges():
    start, camera, ext = parse_name("2026-12-02_08-27-38_Einfahrt_2.jpg")
    assert camera == "Einfahrt" and ext == "jpg"
    assert start == datetime(2026, 12, 2, 8, 27, 38).timestamp()
    assert parse_name("notes.txt") is None
    assert parse_range("bytes=0-99", 1000) == (0, 99)
    assert parse_range("bytes=900-", 1000) == (900, 999)
    assert parse_range("bytes=-100", 1000) == (900, 999)
    assert parse_range("bytes=2000-", 1000) is None and parse_range(None, 1000) is None


def test_group_files_into_alarms():
    listing = {
        "local": [
            "2026-12-02_08-27-38_Einfahrt.mp4",
            "2026-12-02_08-27-38_Einfahrt.jpg",
            "2026-12-02_08-27-40_Einfahrt.jpg",
            "2026-12-02_09-00-00_Einfahrt.mp4",
            "2026-12-02_09-00-00_Garten-hinten.jpg",
            "readme.txt",
        ],
        "pcloud": ["/alcedo/2026-12-02_08-27-38_Einfahrt.mp4"],
    }
    groups = group_files(listing)
    assert len(groups) == 3
    first = next(g for g in groups if g["clip"] == "2026-12-02_08-27-38_Einfahrt.mp4")
    assert len(first["images"]) == 2
    assert first["at"]["pcloud"] == ["/alcedo/2026-12-02_08-27-38_Einfahrt.mp4"]


def test_deleted_locally_once_everywhere(tmp_path, monkeypatch):
    """Only when every export target has the files - pCloud reports later."""
    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")

    async def run():
        store = EventStore(tmp_path / "events.db")
        arch = Archive(_cfg(tmp_path), store, lambda m: None, lambda: {"einfahrt": "Einfahrt"})
        arch.set_pcloud_mode("confirmed")
        event = await arch.after_export(_event(tmp_path))
        await store.save_raw(event)
        clip = Path(event["clip_path"])
        assert clip.exists() and not event.get("pruned")  # pCloud not reported yet
        event = await arch.uploaded(event["id"], "pcloud", ["/alcedo/x.mp4"])
        assert event["pruned"] and not clip.exists()
        assert Path(event["snapshot_path"]).exists()  # not exported: stays
        assert Path(event["snapshot_path"] + archive_mod.THUMB_SUFFIX).exists()
        # retention: the alarm stays (only at the export target now) and is not listed again
        assert await arch.retire(await store.get(event["id"]))
        assert await store.get(event["id"]) is not None
        assert await store.older_than(9e12) == []
        store.close()

    asyncio.run(run())


def test_without_the_option_nothing_is_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")

    async def run():
        store = EventStore(tmp_path / "events.db")
        cfg = _cfg(tmp_path, export_delete_local=False)
        arch = Archive(cfg, store, lambda m: None, lambda: {})
        event = await arch.after_export(_event(tmp_path))
        assert event["archive"] == {"local": ["2026-12-02_08-27-38_Einfahrt.mp4"]}
        assert not event.get("pruned") and Path(event["clip_path"]).exists()
        store.close()

    asyncio.run(run())


def test_played_from_the_export_folder_with_seeking(tmp_path, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")
    export = tmp_path / "export"
    export.mkdir()
    (export / "2026-12-02_08-27-38_Einfahrt.mp4").write_bytes(bytes(range(256)) * 4)

    async def run():
        arch = Archive(_cfg(tmp_path), None, lambda m: None, lambda: {})
        event = {"archive": {"local": ["2026-12-02_08-27-38_Einfahrt.mp4"]}}

        async def handler(request):
            return await arch.respond(request, event, "/gone/2026-12-02_08-27-38_Einfahrt.mp4")

        app = web.Application()
        app.router.add_get("/clip", handler)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/clip", headers={"Range": "bytes=256-511"})
            return resp.status, await resp.read()

    status, body = asyncio.run(run())
    assert status == 206 and body == bytes(range(256))


def test_older_alarms_come_back(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")
    export = tmp_path / "export"
    export.mkdir()
    for name in ("2026-12-02_08-27-38_Einfahrt.mp4", "2026-12-02_08-27-38_Einfahrt.jpg"):
        (export / name).write_bytes(b"x")

    async def run():
        store = EventStore(tmp_path / "events.db")
        arch = Archive(_cfg(tmp_path), store, lambda m: None, lambda: {"einfahrt": "Einfahrt"})
        assert await arch.import_older() == 1
        assert await arch.import_older() == 0  # known now
        events = await store.recent(10)
        store.close()
        return events

    (event,) = asyncio.run(run())
    assert event["camera"] == "einfahrt" and event["pruned"] and event["imported"]
    assert event["clip_path"].endswith("2026-12-02_08-27-38_Einfahrt.mp4")
    assert event["archive"]["local"] == [
        "2026-12-02_08-27-38_Einfahrt.mp4",
        "2026-12-02_08-27-38_Einfahrt.jpg",
    ]


def test_keep_recordings_then_only_at_the_export_target(tmp_path, monkeypatch):
    """Within "Keep recordings" local; afterwards exported (if missing) and played from there."""
    from alcedo.export import Exporter

    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")

    async def run():
        store = EventStore(tmp_path / "events.db")
        cfg = _cfg(tmp_path, export_delete_local=False)
        arch = Archive(cfg, store, lambda m: None, lambda: {}, Exporter(cfg.export))
        event = _event(tmp_path)
        event["exported"] = {}  # export was switched on later / failed back then
        await store.save_raw(event)
        assert await arch.retire(event)  # exported now, then only kept there
        kept = await store.get(event["id"])
        assert kept["pruned"] and kept["archive"]["local"] == ["2026-12-02_08-27-38_Einfahrt.mp4"]
        assert (tmp_path / "export/2026-12-02_08-27-38_Einfahrt.mp4").exists()
        assert not Path(event["clip_path"]).exists()
        store.close()

    asyncio.run(run())


def test_retention_waits_for_pcloud_and_keeps_failed_exports(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")
    sent = []

    class Failing:
        async def export(self, camera, day, files):
            return {"local": "PermissionError: read-only"}

    async def run():
        store = EventStore(tmp_path / "events.db")
        cfg = _cfg(tmp_path, export_delete_local=False)
        arch = Archive(cfg, store, sent.append, lambda: {}, Failing())
        arch.set_pcloud_mode("confirmed")
        event = _event(tmp_path)
        event["exported"] = {}
        await store.save_raw(event)
        assert await arch.retire(event)  # handled: not deleted
        kept = await store.get(event["id"])
        assert not kept.get("pruned") and Path(event["clip_path"]).exists()
        assert sent and sent[0]["type"] == "archive_upload"  # pCloud asked from the integration
        assert await arch.retire(kept)  # tried a moment ago: nothing new
        assert len(sent) == 1
        # disk full: an alarm that is nowhere else is deleted as before
        assert not await arch.retire(kept, force=True)
        store.close()

    asyncio.run(run())


def test_pruned_right_away_loses_its_big_picture_after_the_retention(tmp_path, monkeypatch):
    """ "Only at the export target - right away": the full size picture went never (bug)."""
    import os
    import time

    from alcedo.storage import Retention

    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")

    async def run():
        store = EventStore(tmp_path / "events.db")
        cfg = _cfg(tmp_path, retention_days=1)
        arch = Archive(cfg, store, lambda m: None, lambda: {})
        event = await arch.after_export(_event(tmp_path))  # exported -> pruned at once
        await store.save_raw(event)
        snapshot = Path(event["snapshot_path"])
        assert event["pruned"] and snapshot.exists()
        retention = Retention(cfg, store)
        retention.archive = arch
        await retention.run_once()  # the alarm is from 2025: retention over
        assert not snapshot.exists()  # full size picture gone ...
        assert Path(f"{snapshot}{archive_mod.THUMB_SUFFIX}").exists()  # ... the list picture stays
        kept = await store.get(event["id"])
        assert kept["retired"] and await store.pruned_unretired(9e12) == []
        # the alarm's day folder holds only the small picture - not removed
        day = snapshot.parent
        assert day.is_dir()
        # a camera that was removed: its recordings go after the retention, its folder too
        old_cam = tmp_path / "rec/segments/old_camera"
        old_cam.mkdir(parents=True)
        for name in ("20261201T100000Z.mp4", "20261201T100010Z.mp4"):
            (old_cam / name).write_bytes(b"x")
        # an empty day folder of the configured camera
        empty = tmp_path / "rec/events/einfahrt/2026-11-30"
        empty.mkdir(parents=True)
        os.utime(empty, (time.time() - 3 * 86400, time.time() - 3 * 86400))
        await retention.run_once()
        assert not old_cam.exists() and not empty.exists()
        store.close()

    asyncio.run(run())
