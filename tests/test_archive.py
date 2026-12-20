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
        recent = _event(tmp_path)
        recent["start"] = time.time() - 2 * 86400  # 2 days old: retention (1 day) over
        event = await arch.after_export(recent)  # exported -> pruned at once
        await store.save_raw(event)
        snapshot = Path(event["snapshot_path"])
        thumb = Path(f"{snapshot}{archive_mod.THUMB_SUFFIX}")
        assert event["pruned"] and snapshot.exists()
        retention = Retention(cfg, store)
        retention.archive = arch
        await retention.run_once()
        assert not snapshot.exists()  # full size picture gone ...
        assert thumb.exists()  # ... the list picture stays (7 days)
        kept = await store.get(event["id"])
        assert kept["retired"] and await store.pruned_unretired(9e12) == []
        assert kept["snapshot_path"]  # still shown in the list
        # 8 days later: the list picture goes too, the alarm stays (played from the target)
        kept["start"] = time.time() - 8 * 86400
        await store.save_raw(kept)
        await retention.run_once()
        assert not thumb.exists()
        kept = await store.get(event["id"])
        assert kept is not None and kept["pictures_removed"] and kept["snapshot_path"] is None
        assert await store.with_list_picture(9e12) == []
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


def test_list_picture_stays_as_long_as_keep_recordings(tmp_path, monkeypatch):
    """Keep recordings 30 days: the list picture is not removed after 7 days."""
    import time

    from alcedo.storage import Retention

    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")

    async def run():
        store = EventStore(tmp_path / "events.db")
        cfg = _cfg(tmp_path, retention_days=30)
        arch = Archive(cfg, store, lambda m: None, lambda: {})
        recent = _event(tmp_path)
        recent["start"] = time.time() - 10 * 86400
        event = await arch.after_export(recent)
        await store.save_raw(event)
        retention = Retention(cfg, store)
        retention.archive = arch
        await retention.run_once()
        snapshot = Path(event["snapshot_path"])
        assert snapshot.exists()  # within "Keep recordings": the picture stays
        assert Path(f"{snapshot}{archive_mod.THUMB_SUFFIX}").exists()
        store.close()

    asyncio.run(run())


def test_old_files_go_by_their_date(tmp_path, monkeypatch):
    """Files older than "Keep recordings" go by their date - also those no alarm knows."""
    import os
    import time

    from alcedo.storage import Retention

    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")
    old = time.time() - 10 * 86400

    def file(rel: str, mtime: float = old) -> Path:
        path = tmp_path / "rec" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 100)
        os.utime(path, (mtime, mtime))
        return path

    async def run():
        store = EventStore(tmp_path / "events.db")
        cfg = _cfg(
            tmp_path,
            retention_days=7,
            export_local=False,
            export_local_path=str(tmp_path / "rec/export"),
        )
        orphan = file("events/einfahrt/2026-12-01/2026-12-01_10-00-00_Einfahrt.jpg")
        part = file("events/einfahrt/2026-12-01/2026-12-01_10-00-00_Einfahrt.part.mp4")
        odd = file("segments/einfahrt/recording-old.mp4")
        lapse = file("timelapse/parts/x.txt")
        fresh = file("events/einfahrt/2026-12-16/new.jpg", time.time())
        exported = file("export/2026-12-01_10-00-00_Einfahrt.mp4")
        # an alarm still kept locally (e.g. waiting for its pCloud upload): stays
        waiting = file("events/einfahrt/2026-12-02/2026-12-02_08-00-00_Einfahrt.mp4")
        await store.save_raw(
            {"id": "w", "camera": "einfahrt", "start": time.time(), "clip_path": str(waiting)}
        )
        retention = Retention(cfg, store)
        await retention.run_once()
        assert not orphan.exists() and not part.exists() and not odd.exists()
        assert not lapse.exists() and not orphan.parent.exists()  # empty old day folder too
        assert fresh.exists() and exported.exists() and waiting.exists()
        assert (tmp_path / "rec/segments/einfahrt").is_dir()  # a camera's folder stays
        store.close()

    asyncio.run(run())


def test_pcloud_sync_watching_the_recording_folder():
    """The web UI shows which of Alcedo's folders pCloud Sync uploads as well."""
    from alcedo.archive import watched_storage

    sync = {
        "remote_folder": "/HomeAssistant/Sync",
        "watch": [
            {"local": "/media", "remote": "media"},
            {"local": "/media/frigate", "remote": "frigate"},  # not Alcedo's
            {"local": "/media/alcedo/export", "remote": "alcedo"},  # the hand-over folder
        ],
        "exclude": ["*.tmp", "segments"],
    }
    found = watched_storage("/media/alcedo", sync)
    assert [w["local"] for w in found] == ["/media"]
    folders = {f["name"]: f for f in found[0]["folders"]}
    assert folders["events"] == {
        "name": "events",
        "remote": "/HomeAssistant/Sync/media/alcedo/events",
        "excluded": False,
    }
    assert folders["segments"]["excluded"]
    # "alcedo" in the exclude patterns leaves all of them out
    sync["exclude"] = ["alcedo"]
    assert all(f["excluded"] for f in watched_storage("/media/alcedo", sync)[0]["folders"])
    # watching the recording folder itself
    sync = {"remote_folder": "/", "watch": [{"local": "/media/alcedo", "remote": "nvr"}]}
    folders = {f["name"]: f for f in watched_storage("/media/alcedo", sync)[0]["folders"]}
    assert folders["segments"]["remote"] == "/nvr/segments" and not folders["segments"]["excluded"]


def test_pcloud_status_and_counts(tmp_path, monkeypatch):
    """The integration's report is kept; the store counts alarms in pCloud and waiting."""
    monkeypatch.setattr(archive_mod, "STATE_FILE", tmp_path / "archive.json")

    async def run():
        store = EventStore(tmp_path / "events.db")
        arch = Archive(_cfg(tmp_path), store, lambda m: None, lambda: {})
        assert arch.pcloud_status is None
        arch.set_pcloud_mode(
            "all", True, {"installed": True, "folder": "/HomeAssistant/Sync/alcedo"}
        )
        assert arch.pcloud_status["folder"] == "/HomeAssistant/Sync/alcedo"
        assert arch.pcloud_status["reported"] > 0
        again = Archive(_cfg(tmp_path), store, lambda m: None, lambda: {})  # after a restart
        assert again.pcloud_status["installed"] and again.pcloud_mode == "all"
        await store.save_raw({"id": "a", "camera": "c", "start": 1, "archive": {"pcloud": ["/x"]}})
        await store.save_raw({"id": "b", "camera": "c", "start": 2, "retire_pending": True})
        await store.save_raw({"id": "c", "camera": "c", "start": 3})
        assert await store.pcloud_counts() == {"in_pcloud": 1, "waiting": 1}
        store.close()

    asyncio.run(run())
