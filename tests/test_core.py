"""Unit tests for the pure logic of the Alcedo NVR app."""

from __future__ import annotations

from pathlib import Path
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "alcedo_nvr" / "rootfs" / "app"))

from alcedo.config import parse_objects, parse_options, redact, slugify
from alcedo.export import remote_dir
from alcedo.llm import parse_verdict
from alcedo.media import Segment, ffmpeg_redacted, segment_start, select_segments
from alcedo.motion import HEIGHT, WIDTH, MotionAnalyzer, thresholds
from alcedo.sources import instar_label, parse_reolink_state
from alcedo.storage import expired_segments

OPTIONS = {
    "cameras": [
        {
            "name": "Einfahrt",
            "type": "reolink",
            "host": "192.168.1.20",
            "username": "admin",
            "password": "p@ss/w:rd",
        },
        {
            "name": "Garten",
            "type": "instar",
            "host": "192.168.1.21",
            "username": "admin",
            "password": "instar",
            "objects": "person, animal, bogus",
        },
        {"name": "Garten", "type": "generic", "rtsp_main": "rtsp://x/main"},
    ],
    "remote_password": "ftp-secret",
}


def test_parse_options_and_urls():
    cfg = parse_options(OPTIONS)
    reo, ins, gen = cfg.cameras
    assert [c.id for c in cfg.cameras] == ["einfahrt", "garten", "garten_2"]
    assert reo.main_url == "rtsp://admin:p%40ss%2Fw%3Ard@192.168.1.20:554/h264Preview_01_main"
    assert reo.sub_url.endswith("/h264Preview_01_sub")
    assert reo.use_https and reo.http_base == "https://192.168.1.20"
    assert reo.uses_camera_events and not reo.uses_motion
    assert ins.main_url.endswith("@192.168.1.21:554/11") and ins.sub_url.endswith(":554/12")
    assert ins.objects == ("person", "animal")
    assert not ins.use_https
    assert gen.detect == "both" and gen.sub_url == "rtsp://x/main"  # standard: own motion
    assert "password" not in reo.public_dict()


def test_slugify_and_objects():
    assert slugify(" Einfahrt Nord! ") == "einfahrt_nord"
    assert slugify("###") == "camera"
    assert slugify("Haustür Süd") == "haustuer_sued"
    assert parse_objects("") == ("person", "vehicle")
    assert parse_objects("motion,person person") == ("motion", "person")


def test_redact():
    cfg = parse_options(OPTIONS)
    text = "rtsp://admin:p%40ss%2Fw%3Ard@h p@ss/w:rd ftp-secret instar"
    out = redact(text, cfg)
    assert "p@ss" not in out and "p%40ss" not in out and "ftp-secret" not in out
    assert "instar" not in out
    assert ffmpeg_redacted(["-i", "rtsp://u:pw@host/x"]) == "-i rtsp://***@host/x"


def test_reolink_state():
    reply = [
        {
            "cmd": "GetAiState",
            "code": 0,
            "value": {
                "people": {"alarm_state": 1, "support": 1},
                "vehicle": {"alarm_state": 0, "support": 1},
                "dog_cat": {"alarm_state": 1, "support": 1},
            },
        },
        {"cmd": "GetMdState", "code": 0, "value": {"state": 1}},
    ]
    assert parse_reolink_state(reply) == {"person", "animal", "motion"}
    assert parse_reolink_state([{"cmd": "GetAiState", "code": 1}]) == set()
    assert parse_reolink_state({"error": 1}) == set()


def test_instar_label():
    assert instar_label("1") == "motion"
    assert instar_label("12") == "person"
    assert instar_label(None) == "alarm"
    assert instar_label("99") == "alarm"


def test_segments():
    p = Path("/s/20261125T101500Z.mp4")
    assert segment_start(p) == 1795601700.0
    assert segment_start(Path("/s/garbage.mp4")) is None
    segs = [Segment(t, Path(f"{t}.mp4")) for t in (0, 10, 20, 30, 40)]
    # event 12..25 -> segments starting 10 and 20 (40 is still running)
    assert [s.start for s in select_segments(segs, 12, 25)] == [10, 20]
    assert [s.start for s in select_segments(segs, 0, 100)] == [0, 10, 20, 30]
    assert [s.start for s in expired_segments(segs, 15, now=45)] == [0, 10, 20]


def test_motion_analyzer():
    low_delta, low_area = thresholds(1)
    high_delta, high_area = thresholds(100)
    assert low_delta > high_delta and low_area > high_area
    m = MotionAnalyzer(50)
    still = np.full((HEIGHT, WIDTH), 100, np.uint8)
    assert m.feed(still) == 0.0
    assert not m.is_motion(m.feed(still))
    moved = still.copy()
    moved[20:60, 40:100] = 200  # a "person" appears
    assert m.is_motion(m.feed(moved))
    # whole image brighter (light switched on) is ignored
    m2 = MotionAnalyzer(50)
    m2.feed(still)
    assert m2.feed(np.full((HEIGHT, WIDTH), 180, np.uint8)) == 0.0


def test_parse_verdict():
    v = parse_verdict(
        'Sure! {"alarm": "true", "confidence": 1.7, "objects": "person",'
        ' "description": "Eine Person am Tor."}'
    )
    assert v == {
        "alarm": True,
        "confidence": 1.0,
        "objects": ["person"],
        "description": "Eine Person am Tor.",
    }
    assert parse_verdict('{"alarm": false, "confidence": "x"}')["confidence"] == 0.0
    with pytest.raises(ValueError):
        parse_verdict("no json here")


def test_remote_dir():
    assert remote_dir("/alcedo") == "/alcedo"
    assert remote_dir("../../etc/x") == "/etc/x"
    assert remote_dir("") == "/"


def test_ring_defaults_and_on_demand_segments():
    from alcedo.media import recording_ranges

    cfg = parse_options(
        {
            "cameras": [
                {"name": "Ring Tür", "type": "ring", "rtsp_main": "rtsp://ring-mqtt:8554/abc_live"}
            ]
        }
    )
    ring = cfg.cameras[0]
    assert ring.record == "on_demand" and ring.detect == "camera"  # Ring motion via HA
    assert not ring.uses_motion  # no own motion detection on the stream
    assert ring.main_url == ring.sub_url == "rtsp://ring-mqtt:8554/abc_live"
    segs = [Segment(t, Path(f"{t}.mp4")) for t in (0, 10, 20)]
    # recorder stopped -> the last segment is complete and included
    assert [s.start for s in select_segments(segs, 0, 25, include_last=True)] == [0, 10, 20]
    # timeline: two recordings with a gap
    segs = [Segment(t, Path(f"{t}.mp4")) for t in (0, 10, 20, 100, 110)]
    assert recording_ranges(segs, 10, 0, 1000) == [(0, 30), (100, 120)]
    assert recording_ranges(segs, 10, 15, 105) == [(15, 30), (100, 105)]


def test_timelapse_helpers():
    from alcedo.timelapse import caption, job_key

    assert job_key(0, 100, ["b", "a"], True, "clips", 4) == job_key(
        0, 100, ["a", "b"], True, "clips", 4
    )
    assert job_key(0, 100, ["a"], True, "clips", 4) != job_key(0, 100, ["a"], False, "clips", 4)
    text = caption("Einfahrt", 1795601700, ["person"], None)
    assert text.startswith("Einfahrt  ·  ") and text.endswith("person")
    assert len(caption("x", 0, [], "y" * 200)) == 90


def test_version_matches_config_yaml():
    """The web UI shows __version__ - it must follow config.yaml."""
    import re

    from alcedo import __version__

    yaml = (Path(__file__).parents[1] / "alcedo_nvr" / "config.yaml").read_text(encoding="utf-8")
    assert re.search(r'^version: "([^"]+)"', yaml, re.M)[1] == __version__


def test_remove_option_camera():
    import asyncio

    from alcedo.builtin_ai import BuiltinAI, SupervisorError

    calls = []
    opts = {"cameras": [{"name": "Hof"}, {"name": "Garten"}], "retention_days": 7}

    class Fake(BuiltinAI):
        async def _call(self, method, path, body=None, timeout=30):
            calls.append((method, path, body))
            return {"options": opts} if method == "GET" else {}

    ai = Fake()
    asyncio.run(ai.remove_option_camera("Hof"))
    assert calls[-1] == (
        "POST",
        "/addons/self/options",
        {"options": {"cameras": [{"name": "Garten"}], "retention_days": 7}},
    )
    with pytest.raises(SupervisorError):
        asyncio.run(ai.remove_option_camera("Nope"))


def test_supervisor_token_from_s6_environment(tmp_path, monkeypatch):
    """s6-overlay may not pass the environment on - the token is read from its copy."""
    from alcedo import supervisor

    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.delenv("HASSIO_TOKEN", raising=False)
    monkeypatch.setattr(supervisor, "ENV_DIRS", (tmp_path,))
    assert supervisor.supervisor_token() == ""
    (tmp_path / "SUPERVISOR_TOKEN").write_text("abc\n", encoding="utf-8")
    assert supervisor.supervisor_token() == "abc"
    monkeypatch.setenv("SUPERVISOR_TOKEN", "env")
    assert supervisor.supervisor_token() == "env"


def test_alcedo_ai_direct_url(monkeypatch):
    from alcedo import builtin_ai

    monkeypatch.setattr(builtin_ai.socket, "gethostname", lambda: "a1b2c3d4-alcedo-nvr")
    assert builtin_ai.direct_url() == "http://a1b2c3d4-alcedo-ai:8080"
    monkeypatch.setattr(builtin_ai.socket, "gethostname", lambda: "my-pc")
    assert builtin_ai.direct_url() is None


def test_alcedo_ai_install_survives_dropped_request(monkeypatch):
    """The Supervisor keeps installing when the long install request times out."""
    import asyncio

    from alcedo import builtin_ai

    store = {"installed": False}
    calls = []

    class Fake(builtin_ai.BuiltinAI):
        async def _call(self, method, path, body=None, timeout=30):
            calls.append((method, path))
            if path.endswith("/install"):
                raise builtin_ai.SupervisorError(f"{path}: TimeoutError")
            if path.startswith("/store/addons/"):
                done, store["installed"] = store["installed"], True  # done on the 2nd look
                return {"installed": done}
            return {}

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(builtin_ai.asyncio, "sleep", no_sleep)
    asyncio.run(Fake()._install("abc_alcedo_ai"))
    assert calls.count(("GET", "/store/addons/abc_alcedo_ai")) == 2

    class Refused(Fake):
        async def _call(self, method, path, body=None, timeout=30):
            if path.endswith("/install"):
                raise builtin_ai.SupervisorError(f"{path}: build failed")
            return {"installed": False}

    with pytest.raises(builtin_ai.SupervisorError, match="build failed"):
        asyncio.run(Refused()._install("abc_alcedo_ai"))
    assert "Supervisor" in builtin_ai.explain("x: An unknown error occurred")


def test_alcedo_ai_status_explains_stopped_app(monkeypatch):
    import asyncio

    from alcedo import builtin_ai

    monkeypatch.setattr(builtin_ai, "supervisor_token", lambda: "t")

    class Fake(builtin_ai.BuiltinAI):
        async def _call(self, method, path, body=None, timeout=30):
            if path == "/addons/self/info":
                return {"slug": "abc_alcedo_nvr"}
            if path.startswith("/store/"):
                return {"installed": True, "version": "0.2.0"}
            return {"state": "stopped", "options": {"model": "auto"}}

        async def logs(self, slug, lines=12):
            return "AI engine stopped: out of memory"

    st = asyncio.run(Fake().status())
    assert st["slug"] == "abc_alcedo_ai" and st["state"] == "stopped"
    assert st["problem"] == "Alcedo AI is stopped." and "out of memory" in st["log"]


def test_alcedo_ai_waits_while_supervisor_busy_and_updates(monkeypatch):
    """'Another job is running': wait instead of failing; an old version is updated."""
    import asyncio

    from alcedo import builtin_ai

    monkeypatch.setattr(builtin_ai, "supervisor_token", lambda: "t")
    calls, busy = [], {"n": 2}

    class Fake(builtin_ai.BuiltinAI):
        async def _call(self, method, path, body=None, timeout=30):
            calls.append((method, path))
            if path == "/addons/self/info":
                return {"slug": "abc_alcedo_nvr"}
            if path == "/store/addons/abc_alcedo_ai":
                return {"installed": True, "update_available": True, "version_latest": "0.2.0"}
            if path.endswith("/update") and busy["n"]:
                busy["n"] -= 1
                raise builtin_ai.SupervisorError(
                    f"{path}: Another job is running for job group container_app_abc_alcedo_ai"
                )
            return {"state": "stopped", "options": {}}

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(builtin_ai.asyncio, "sleep", no_sleep)
    ai = Fake()
    asyncio.run(ai._run("qwen35_2b"))
    assert ai.job == {"state": "idle", "size": "qwen35_2b"}
    assert calls.count(("POST", "/store/addons/abc_alcedo_ai/update")) == 3
    assert ("POST", "/addons/abc_alcedo_ai/start") in calls


def test_llm_probe_states():
    """The AI chip shows what the AI server really does, not only that AI is configured."""
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from alcedo.config import LlmConfig
    from alcedo.llm import LlmReviewer

    reply = {"status": 503, "body": {"status": "downloading", "completed": 1, "total": 4}}

    async def models(_):
        return web.json_response(reply["body"], status=reply["status"])

    async def run() -> list[tuple[str, str]]:
        app = web.Application()
        app.router.add_get("/v1/models", models)
        server = TestServer(app)
        await server.start_server()
        import aiohttp

        out = []
        async with aiohttp.ClientSession() as session:
            url = str(server.make_url(""))
            cfg = LlmConfig(True, "openai", url, "alcedo-ai", "en", "", 3, 0.6, 60)
            rev = LlmReviewer(session, cfg)
            out.append((await rev.probe(), rev.state_detail))
            reply.update(status=200, body={"data": [{"id": "other"}]})
            out.append((await rev.probe(), rev.state_detail))
            reply.update(body={"data": [{"id": "alcedo-ai"}]})
            out.append((await rev.probe(), rev.state_detail))
            await server.close()
            out.append((await rev.probe(), ""))
        return out

    states = asyncio.run(run())
    assert states[0] == ("loading", "downloading the model (25 %)")
    assert states[1][0] == "model_missing" and states[2] == ("ready", "")
    assert states[3][0] == "unreachable"


def test_instar_uses_own_motion_detection_by_default():
    """INSTAR only reports alarms with an alarm server set up - Alcedo's motion always works."""
    from alcedo.config import parse_options

    cams = parse_options(
        {
            "cameras": [
                {"name": "Garten", "type": "instar", "host": "192.168.1.40"},
                {"name": "Hof", "type": "instar", "host": "192.168.1.41", "detect": "camera"},
                {"name": "Aus", "type": "instar", "host": "192.168.1.42", "detect": "off"},
            ]
        }
    ).cameras
    assert [c.detect for c in cams] == ["both", "both", "off"]
    assert cams[0].uses_motion and cams[0].uses_camera_events and cams[0].record == "events"


def test_app_options_from_the_web_ui(tmp_path, monkeypatch):
    """Changes go to the Supervisor (Configuration tab) and to options.json at once."""
    import asyncio
    import json

    from alcedo import builtin_ai
    from alcedo.app_options import AppOptions, public, validate_changes

    path = tmp_path / "options.json"
    stored = {
        "cameras": [{"name": "Hof"}, {"name": "Tor"}],
        "export_local": True,
        "remote_password": "geheim",
        "retention_days": 7,
    }
    path.write_text(json.dumps(stored), encoding="utf-8")
    monkeypatch.setattr(builtin_ai, "supervisor_token", lambda: "t")
    posted = []

    class Supervisor(builtin_ai.BuiltinAI):
        async def _call(self, method, path_, body=None, timeout=30):
            if method == "POST":
                posted.append(body["options"])
                return {}
            return {"options": posted[-1] if posted else stored}

    opts = AppOptions(Supervisor(), path)
    assert public(opts.read())["remote_password_set"] and "remote_password" not in public(stored)
    changes = validate_changes(
        {
            "retention_days": "14",
            "export_remote": True,
            "remote_protocol": "sftp",
            "remote_host": "nas.local",
            "remote_password": "",
            "export_local_path": "/share/nas/alcedo",
        }
    )
    assert "remote_password" not in changes  # empty = keep the stored one
    asyncio.run(opts.update(changes))
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk == posted[-1] and on_disk["retention_days"] == 14
    assert on_disk["remote_password"] == "geheim" and on_disk["remote_host"] == "nas.local"
    asyncio.run(opts.remove_camera("Hof"))
    assert [c["name"] for c in json.loads(path.read_text(encoding="utf-8"))["cameras"]] == ["Tor"]
    for bad in (
        {"export_local_path": "/etc"},
        {"retention_days": 0},
        {"storage_path": "/media/../x"},
        {"remote_protocol": "http"},
        {"cameras": []},
        {"export_local": "yes"},
    ):
        with pytest.raises(ValueError):
            validate_changes(bad)


def test_export_target_check(tmp_path):
    import asyncio

    from alcedo.config import parse_options
    from alcedo.export import Exporter

    cfg = parse_options(
        {
            "cameras": [],
            "export_local": True,
            "export_local_path": str(tmp_path / "x"),
            "export_remote": True,
            "remote_host": "",
        }
    ).export
    results = asyncio.run(Exporter(cfg).test())
    assert results["local"] == "ok" and (tmp_path / "x").is_dir()
    assert results["sftp"] == "no server address"


def test_disk_pressure_never_deletes_events_for_other_data(tmp_path, monkeypatch):
    """A disk full of *other* data (backups, an update) must not cost Alcedo its events."""
    import asyncio
    from collections import namedtuple

    from alcedo import storage as storage_mod
    from alcedo.config import parse_options

    store_dir = tmp_path / "store"
    (store_dir / "events").mkdir(parents=True)
    (store_dir / "events" / "clip.mp4").write_bytes(b"x" * 1000)  # Alcedo: 1 kB
    cfg = parse_options({"cameras": [], "storage_path": str(store_dir), "max_storage_percent": 85})
    Usage = namedtuple("Usage", "total used free")
    deleted = []

    class Store:
        async def rejected(self):
            return []

        async def older_than(self, ts):
            return []

        async def oldest(self, n):
            return [{"id": f"e{i}", "images": []} for i in range(n)]

        async def local_files(self):
            return set()

        async def delete(self, event_id):
            deleted.append(event_id)

    ret = storage_mod.Retention(cfg, Store())
    # disk 99 % full - by other data
    monkeypatch.setattr(
        storage_mod.shutil, "disk_usage", lambda p: Usage(10**12, 99 * 10**10, 10**8)
    )
    asyncio.run(ret.run_once())
    assert deleted == [] and ret.own_bytes == 1000
    # Alcedo itself above its share: the oldest events go, at most 20 per run
    monkeypatch.setattr(storage_mod, "folder_bytes", lambda p, skip=None: 9 * 10**11)
    asyncio.run(ret.run_once())
    assert len(deleted) == storage_mod.EVENTS_PER_RUN


def test_webdav_export(tmp_path):
    """WebDAV: folders are created step by step (MKCOL), files uploaded (PUT)."""
    import asyncio
    import base64

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from alcedo.config import parse_options
    from alcedo.export import Exporter

    folders, stored, calls = set(), {}, []
    good = "Basic " + base64.b64encode(b"nas:pw").decode()

    async def handler(request):
        calls.append(request.method)
        if request.headers.get("Authorization") != good:
            return web.Response(status=401)
        path = request.path.rstrip("/")
        if request.method == "MKCOL":
            if path in folders:
                return web.Response(status=405)
            folders.add(path)
            return web.Response(status=201)
        if request.method == "PROPFIND":
            return web.Response(status=207 if path in folders else 404)
        if request.method == "PUT":
            stored[request.path] = await request.read()
            return web.Response(status=201)
        return web.Response(status=400)

    clip = tmp_path / "2026-12-08_08-53-57_Front door.mp4"
    clip.write_bytes(b"video")

    async def run():
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        server = TestServer(app)
        await server.start_server()
        base = {
            "cameras": [],
            "export_local": False,
            "export_remote": True,
            "remote_protocol": "webdav",
            "remote_host": str(server.make_url("/dav")),
            "remote_username": "nas",
            "remote_password": "pw",
            "remote_path": "/cams/alcedo",
        }
        exporter = Exporter(parse_options(base).export)
        assert await exporter.test() == {"webdav": "ok"}
        assert await exporter.export("tor", "2026-12-08", [clip]) == {"webdav": "ok"}
        wrong = Exporter(parse_options({**base, "remote_password": "x"}).export)
        result = (await wrong.test())["webdav"]
        await server.close()
        return result

    wrong = asyncio.run(run())
    assert folders == {"/dav/cams", "/dav/cams/alcedo"}
    assert stored == {"/dav/cams/alcedo/2026-12-08_08-53-57_Front door.mp4": b"video"}
    assert "user name and password" in wrong
    host_only = parse_options(
        {
            "cameras": [],
            "remote_protocol": "webdav",
            "remote_host": "nas.local",
            "remote_port": 5006,
        }
    ).export
    assert Exporter(host_only).webdav_base() == "https://nas.local:5006"


def test_slow_ai_gets_light_reviews(monkeypatch):
    """A review that runs out of time is repeated with one smaller picture - and stays light."""
    import asyncio
    import json

    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from alcedo.config import LlmConfig
    import alcedo.llm as llm_mod
    from alcedo.llm import LlmReviewer

    async def small(data, width=768):
        return b"small"

    monkeypatch.setattr(llm_mod, "scale_jpeg", small)
    seen = []
    answer = {"alarm": True, "confidence": 0.9, "objects": ["person"], "description": "A person"}

    async def chat(request):
        body = await request.json()
        pictures = len(body["messages"][0]["content"]) - 1
        seen.append(pictures)
        if pictures > 1:
            await asyncio.sleep(3)  # too slow with two pictures
        return web.json_response({"choices": [{"message": {"content": json.dumps(answer)}}]})

    async def run():
        app = web.Application()
        app.router.add_post("/v1/chat/completions", chat)
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as session:
                cfg = LlmConfig(True, "openai", str(server.make_url("")), "m", "en", "", 2, 0.6, 1)
                rev = LlmReviewer(session, cfg)
                assert (rev.frames, rev.image_width) == (2, 768)
                verdict = await rev.review("Tor", "motion", [b"a", b"b"])
                return rev, verdict
        finally:
            await server.close()

    rev, verdict = asyncio.run(run())
    assert seen == [2, 1] and verdict.error is None and verdict.alarm
    assert rev.light and (rev.frames, rev.image_width) == (1, 512) and rev.last_error is None
    builtin = LlmReviewer(None, LlmConfig(True, "openai", "http://x-alcedo-ai:8080", "alcedo-ai",
                                          "en", "", 2, 0.6, 120))  # fmt: skip
    assert builtin.timeout == 300


def test_too_slow_ai_pauses(monkeypatch):
    """Even a light review runs out of time: reviews pause, alarms are kept, no CPU is spent."""
    import asyncio

    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from alcedo.config import LlmConfig
    import alcedo.llm as llm_mod
    from alcedo.llm import LlmReviewer

    async def small(data, width=768):
        return b"small"

    monkeypatch.setattr(llm_mod, "scale_jpeg", small)
    calls = []

    async def chat(request):
        calls.append(1)
        await asyncio.sleep(3)  # always too slow
        return web.json_response({})

    async def run():
        app = web.Application()
        app.router.add_post("/v1/chat/completions", chat)
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as session:
                cfg = LlmConfig(True, "openai", str(server.make_url("")), "m", "en", "", 2, 0.6, 1)
                rev = LlmReviewer(session, cfg)
                first = await rev.review("Tor", "motion", [b"a", b"b"])
                second = await rev.review("Tor", "motion", [b"a", b"b"])
                return rev, first, second
        finally:
            await server.close()

    rev, first, second = asyncio.run(run())
    assert len(calls) == 2  # full + light review, then nothing more
    assert rev.paused and first.alarm and second.alarm
    assert "too slow" in first.error and second.error == first.error


def test_segment_before_a_gap_stays_out_of_the_clip(tmp_path):
    """An old segment (before a recorder restart / Ring on demand) is not part of a new clip."""
    import os

    def seg(start, written):
        path = tmp_path / f"{start}.mp4"
        path.write_bytes(b"x" * 5000)  # holds pictures
        os.utime(path, (written, written))
        return Segment(start, path)

    # 10:00 session (two segments), recorder off for an hour, 11:00 session for the alarm
    segs = [seg(1000, 1010), seg(1010, 1020), seg(4600, 4610), seg(4610, 4620)]
    chosen = select_segments(segs, 4595, 4615, include_last=True)
    assert [s.start for s in chosen] == [4600, 4610]
    # the stream of the new session never started: no clip of the old one either
    assert select_segments(segs[:2], 4595, 4700, include_last=True) == []


def test_clip_is_cut_to_the_alarm():
    """Whole 10 s segments, cut to pre-roll .. post-roll (the clip no longer starts early)."""
    from alcedo.media import clip_listing, quality_report

    segs = [Segment(t, Path(f"/s/{t}.mp4")) for t in (100, 110, 120)]
    text = clip_listing(segs, 107.0, 125.5)
    assert "inpoint 7.00" in text and "outpoint 5.50" in text
    assert clip_listing(segs, 100.2, None).count("inpoint") == 0  # nothing to cut
    good = quality_report(
        "Video: h264, 1920x1080, 20 fps\nframe=  300 fps= 20 bitrate=4096.0kbits/s", 15
    )
    assert good["ok"] and good["kbits"] == 4096.0
    bad = quality_report(
        "Video: h264, 20 fps\n[rtsp] RTP: missed 12 packets\nRTP: missed 3 packets\nframe=  180", 15
    )
    assert not bad["ok"] and bad["lost_packets"] == 15 and bad["frames"] == 180


def test_segments_without_pictures_stay_out(tmp_path):
    """A segment with only the MP4 header (stream stopped at once) broke the whole clip."""
    from alcedo.media import why_no_clip

    def seg(start, size):
        path = tmp_path / f"{start}.mp4"
        path.write_bytes(b"x" * size)
        return Segment(start, path)

    segs = [seg(100, 50_000), seg(110, 50_000), seg(120, 900)]
    assert [s.start for s in select_segments(segs, 105, 125, include_last=True)] == [100, 110]
    assert "nothing" in why_no_clip([], 0, 10, 20)
    assert "gap" in why_no_clip(segs, 50, 60, 130)


def test_running_segment_is_used_when_it_does_not_close(tmp_path):
    """Rare key frames: the segment holding the alarm is still open - use it as written."""
    segs = [Segment(t, tmp_path / f"{t}.mp4") for t in (0, 60)]
    assert select_segments(segs, 70, 90) == []  # old behaviour: no video at all
    assert [s.start for s in select_segments(segs, 70, 90, include_last=True)] == [60]


def test_recorder_watchdog_restarts_a_silent_recorder(tmp_path, monkeypatch):
    """A recorder whose stream is open but writes nothing is killed (and then restarted)."""
    import asyncio
    import os
    import time as _time

    from alcedo import media

    old = tmp_path / "20261215T110000Z.mp4"
    old.write_bytes(b"x" * 5000)
    os.utime(old, (_time.time() - 600, _time.time() - 600))
    os.utime(tmp_path, (_time.time() - 600, _time.time() - 600))
    assert media.last_write(tmp_path) < _time.time() - 500

    class Proc:
        returncode = None
        killed = False

        def kill(self):
            self.killed = True
            self.returncode = -9

    monkeypatch.setattr(media, "STALL_CHECK_SECONDS", 0)
    rec = media.Recorder("cam", "rtsp://x", tmp_path, 10, lambda *_: None)
    proc = Proc()
    asyncio.run(rec._watchdog(proc, _time.time() - 120))
    assert proc.killed and rec.stalled and rec.stalls == 1

    # a recorder that writes is left alone
    fresh = tmp_path / "20261215T120000Z.mp4"
    fresh.write_bytes(b"x" * 5000)
    assert media.last_write(tmp_path) > _time.time() - 5


def _companion():
    """Alcedo AI's run.py (a separate app) loaded as a module."""
    import importlib.util

    path = Path(__file__).parents[1] / "alcedo_ai" / "rootfs" / "app" / "run.py"
    spec = importlib.util.spec_from_file_location("alcedo_ai_run", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ai_models_in_sync_with_the_companion():
    """Alcedo NVR's guide and Alcedo AI offer the same models with the same rule."""
    from alcedo import builtin_ai

    run = _companion()
    assert list(run.MODELS) == list(builtin_ai.MODELS)
    for key, spec in run.MODELS.items():
        mine = builtin_ai.MODELS[key]
        assert (spec["label"], spec["size"], spec["ram"]) == (
            mine["label"],
            mine["size"],
            mine["ram"],
        ), key
        assert spec.get("deprecated", False) == mine.get("deprecated", False), key
    assert run.LEGACY == builtin_ai.LEGACY
    for cores in (1, 2, 4, 6, 8, 16):
        for ram in (None, 2, 4, 6, 8, 12, 14, 16, 32):
            assert run.recommend(cores, ram) == builtin_ai.recommend(cores, ram)
    # the app options offer exactly these models (+ auto, + the old "standard")
    config = (Path(__file__).parents[1] / "alcedo_ai" / "config.yaml").read_text("utf-8")
    listed = config.split("model: list(")[1].split(")")[0].split("|")
    assert set(listed) == {"auto", *run.MODELS, *run.LEGACY}


def test_ai_recommendation_and_catalog():
    from alcedo.builtin_ai import catalog, recommend, resolve

    assert recommend(2, 16) == "qwen35_08b"  # 2 cores: the smallest, whatever the RAM
    assert recommend(4, 4) == "qwen35_08b"  # little memory
    assert recommend(4, 8) == "qwen35_2b"
    assert recommend(8, 12) == "qwen35_4b"
    assert recommend(8, 16) == "qwen35_9b"  # 16 GB: the best model
    assert recommend(4, 32) == "qwen35_2b"  # memory alone is not enough: too slow
    assert resolve("standard", 2, 8) == "qwen25vl_3b"  # option of Alcedo AI 0.3
    assert resolve("auto", 2, 8) == "qwen35_08b"
    cat = catalog("moondream2", None, 2, 4.0)
    assert cat["active"] == "moondream2" and cat["recommended"] == "qwen35_08b"
    fits = {m["key"]: m["fits"] for m in cat["models"]}
    assert fits["qwen35_08b"] and not fits["moondream2"]  # 5 GB model, 4 GB RAM
    assert not cat["managed"]
    outdated = {m["key"] for m in cat["models"] if m.get("deprecated")}
    assert outdated == {"moondream2", "qwen25vl_3b"}


def test_companion_keeps_models_and_uninstalls(tmp_path, monkeypatch):
    """Switching keeps the other models; the old single model folder is migrated."""
    run = _companion()
    monkeypatch.setattr(run, "MODELS_DIR", tmp_path)
    old = run.MODELS["qwen25vl_3b"]["files"]
    for name in old:
        (tmp_path / name).write_bytes(b"x" * 10)  # Alcedo AI 0.3 layout
    (tmp_path / "SmolVLM-old.gguf").write_bytes(b"x")
    run.migrate()
    assert not (tmp_path / "SmolVLM-old.gguf").exists()
    assert run.installed() == {"qwen25vl_3b": 20}
    small = tmp_path / "qwen35_08b"
    small.mkdir()
    for name in run.MODELS["qwen35_08b"]["files"]:
        (small / name).write_bytes(b"y" * 5)
    assert set(run.installed()) == {"qwen25vl_3b", "qwen35_08b"}
    assert run.uninstall("qwen25vl_3b") == 20
    assert run.installed() == {"qwen35_08b": 10}
    assert run.resolve("standard") == "qwen25vl_3b" and run.resolve("qwen35_2b") == "qwen35_2b"


def test_home_assistant_sensors_linked_to_a_camera():
    """Sensors of any integration start a camera's alarms; own motion detection can go off."""
    import pytest

    from alcedo.config import parse_options
    from alcedo.settings import validate_camera_settings

    ok = validate_camera_settings(
        {
            "sensors": ["binary_sensor.hof_motion", "event.door_ding", "binary_sensor.hof_motion"],
            "own_motion": False,
        }
    )
    assert ok == {"sensors": ["binary_sensor.hof_motion", "event.door_ding"], "own_motion": False}
    for bad in (["light.kitchen"], "binary_sensor.x", ["binary_sensor.X Y"]):
        with pytest.raises(ValueError):
            validate_camera_settings({"sensors": bad})
    cams = [{"name": "Hof", "type": "generic", "rtsp_main": "rtsp://x:8554/abc_live"}]
    cfg = parse_options({"cameras": cams}, [], {"cameras": {"hof": ok}})
    cam = cfg.cameras[0]
    assert cam.sensors == ("binary_sensor.hof_motion", "event.door_ding")
    assert not cam.uses_motion and cam.uses_camera_events  # alarms only from the sensors
    assert cam.public_dict()["sensors"] == list(cam.sensors)
    assert parse_options({"cameras": cams}, [], {}).cameras[0].uses_motion  # default: on


def test_alarms_the_ai_rejected_are_deleted(tmp_path):
    """Rain, animals ...: the AI said no alarm - no files, no entry, no timeline."""
    import asyncio

    from alcedo.config import parse_options
    from alcedo.events import Event, EventManager, EventStore
    from alcedo.storage import Retention

    async def run():
        store = EventStore(tmp_path / "events.db")
        pic, thumb = tmp_path / "a.jpg", tmp_path / "a.jpg.thumb.jpg"
        pic.write_bytes(b"x")
        thumb.write_bytes(b"x")
        cfg = parse_options({"cameras": [], "storage_path": str(tmp_path)})
        assert cfg.keep_rejected is False
        published = []
        mgr = EventManager(cfg, store, None, None, None, published.append)
        ev = Event("cam-1", "cam", "motion", 1.0, 2.0, snapshot=str(pic), confirmed=False)
        await store.save(ev)
        await mgr._discard(ev, None)
        assert not pic.exists() and not thumb.exists()
        assert await store.get("cam-1") is None
        assert published[0]["type"] == "event_end" and published[0]["event"]["removed"]

        # left by an older version: removed by the storage check; others stay
        old = tmp_path / "b.mp4"
        old.write_bytes(b"x")
        for eid, confirmed, state in (
            ("no", False, "done"),
            ("yes", True, "done"),
            ("unknown", None, "done"),
            ("running", False, "active"),
        ):
            data = Event(eid, "cam", "motion", 1.0, 2.0, confirmed=confirmed, state=state)
            data.clip = str(old) if eid == "no" else None
            await store.save(data)
        assert [e["id"] for e in await store.rejected()] == ["no"]
        await Retention(cfg, store)._remove_local((await store.rejected())[0])
        assert not old.exists() and await store.rejected() == []
        assert await store.get("yes") is not None
        store.close()

    asyncio.run(run())


def test_ollama_asks_thinking_models_to_answer_at_once():
    """Qwen3.5 / Gemma 4 get think=false; an Ollama that refuses it gets the plain request."""
    import asyncio
    import json

    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from alcedo.config import LlmConfig
    from alcedo.llm import LlmReviewer

    seen = []
    answer = {"alarm": False, "confidence": 0.9, "objects": [], "description": "Rain"}

    async def chat(request):
        body = await request.json()
        seen.append(body.get("think", "missing"))
        if "think" in body and old_ollama:
            return web.json_response({"error": "think is not supported"}, status=400)
        return web.json_response({"message": {"content": json.dumps(answer)}})

    old_ollama = False

    async def run(old):
        nonlocal old_ollama
        old_ollama = old
        app = web.Application()
        app.router.add_post("/api/chat", chat)
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as session:
                cfg = LlmConfig(True, "ollama", str(server.make_url("")).rstrip("/"),
                                "qwen3.5:4b", "en", "", 1, 0.6, 30)  # fmt: skip
                return await LlmReviewer(session, cfg).review("Tor", "motion", [b"a"])
        finally:
            await server.close()

    verdict = asyncio.run(run(old=False))
    assert seen == [False] and verdict.error is None and not verdict.alarm
    seen.clear()
    verdict = asyncio.run(run(old=True))
    assert seen == [False, "missing"] and verdict.error is None
