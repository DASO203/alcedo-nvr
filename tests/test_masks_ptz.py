"""Privacy masks, PTZ parsing, web UI settings and AI helpers (no cameras needed)."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "alcedo_nvr" / "rootfs" / "app"))

from alcedo.app_options import AppOptions
from alcedo.builtin_ai import BuiltinAI
from alcedo.config import parse_options
from alcedo.live import LiveStreams
from alcedo.masks import Mask, Position, active_masks, drawbox_filter, view_matches
from alcedo.media import Recorder
from alcedo.ollama import RECOMMENDED, is_vision_name
from alcedo.ptz import (
    InstarPtz,
    OrientationTracker,
    PtzError,
    ReolinkPtz,
    controller_for,
    parse_reolink_position,
    parse_reolink_presets,
)
from alcedo.settings import Settings, validate_llm, validate_masks

ALWAYS = Mask("a", "Nachbar", ((0.0, 0.0, 0.5, 0.25),))
BOUND = Mask(
    "b", "Fenster", ((0.6, 0.1, 0.2, 0.2),), view={"pan": 1000, "tilt": 200, "tolerance": 30}
)
PRESET = Mask("c", "Garten", ((0.1, 0.5, 0.2, 0.2),), view={"preset": "2", "tolerance": 30})


def test_view_matches():
    assert view_matches(BOUND.view, Position(pan=1020, tilt=190))
    assert not view_matches(BOUND.view, Position(pan=1100, tilt=200))
    assert not view_matches(BOUND.view, Position(pan=1000, tilt=260))
    assert view_matches(PRESET.view, Position(preset="2"))
    assert not view_matches(PRESET.view, Position(preset="3"))
    assert not view_matches(PRESET.view, Position(pan=10))  # INSTAR view, Reolink position


def test_active_masks():
    masks = (ALWAYS, BOUND, PRESET)
    assert active_masks(masks, Position(pan=1000, tilt=200)) == (ALWAYS, BOUND)
    assert active_masks(masks, Position(pan=3000, tilt=0)) == (ALWAYS,)
    # orientation unknown: bound masks follow the policy
    assert active_masks(masks, None, "apply") == masks
    assert active_masks(masks, None, "skip") == (ALWAYS,)
    assert active_masks((), Position(pan=1)) == ()


def test_drawbox_filter():
    chain = drawbox_filter((ALWAYS, BOUND))
    assert chain.count("drawbox=") == 2
    assert "x=iw*0.0:y=ih*0.0:w=iw*0.5:h=ih*0.25:color=black:t=fill" in chain
    assert drawbox_filter(()) == ""


def test_recorder_reencodes_only_with_masks(tmp_path):
    plain = Recorder("c", "rtsp://h/x", tmp_path, 10, lambda *_: None)._args()
    assert plain[plain.index("-c:v") + 1] == "copy"
    masked = Recorder("c", "rtsp://h/x", tmp_path, 10, lambda *_: None, "drawbox=x=0")._args()
    assert masked[masked.index("-c:v") + 1] == "libx264" and "drawbox=x=0" in masked
    assert "expr:gte(t,n_forced*10)" in masked


def test_live_args_include_masks():
    args = LiveStreams().args("rtsp://h/sub", (ALWAYS,), 1280)
    chain = args[args.index("-vf") + 1]
    assert chain.startswith("fps=6,drawbox=") and chain.endswith("scale='min(1280,iw)':-2")
    assert args[args.index("-f") + 1] == "mpjpeg"


def test_validate_masks():
    masks = validate_masks(
        [{"name": "Zone", "rects": [[0.9, 0.9, 0.5, 0.5], [0, 0, 0.001, 0.5]], "view": None}]
    )
    assert masks[0]["rects"] == [[0.9, 0.9, 0.1, 0.1]]  # clipped, tiny one dropped
    assert masks[0]["view"] is None and len(masks[0]["id"]) == 6
    bound = validate_masks([{"id": "x1", "rects": [[0, 0, 1, 1]], "view": {"pan": 5, "tilt": 6}}])
    assert bound[0]["view"] == {"pan": 5.0, "tilt": 6.0, "tolerance": 40.0}
    for bad in (
        [{"rects": []}],
        [{"rects": [[0, 0, 2, 1]]}],
        [{"rects": [[0, 0, 0.5, 0.5]], "view": {"tilt": 1}}],
        [{"id": "../x", "rects": [[0, 0, 0.5, 0.5]]}],
    ):
        with pytest.raises(ValueError):
            validate_masks(bad)


def test_validate_llm():
    assert validate_llm({"url": "http://10.0.0.2:11434/", "model": "qwen2.5vl:3b", "x": 1}) == {
        "url": "http://10.0.0.2:11434",
        "model": "qwen2.5vl:3b",
    }
    for bad in ({"url": "ftp://x"}, {"provider": "cloud"}, {"min_confidence": 2}, {"model": "a b"}):
        with pytest.raises(ValueError):
            validate_llm(bad)


def test_settings_roundtrip_and_parse(tmp_path):
    store = Settings(tmp_path / "settings.json")
    assert store.load() == {
        "llm": {},
        "cameras": {},
        "detected": {},
        "order": [],
        "removed": [],
        "hidden_offers": [],
    }
    store.update_llm({"enabled": True, "url": "http://ai:11434", "model": "gemma3:4b"})
    store.update_camera(
        "einfahrt",
        {"ptz": "on", "mask_unknown": "skip", "masks": [{"id": "m1", "rects": [[0, 0, 0.5, 0.5]]}]},
    )
    options = {
        "cameras": [{"name": "Einfahrt", "type": "reolink", "host": "h"}],
        "llm_url": "http://old:11434",
        "llm_model": "x",
    }
    cfg = parse_options(options, [], store.load())
    assert cfg.llm.url == "http://ai:11434" and cfg.llm.model == "gemma3:4b" and cfg.llm.enabled
    cam = cfg.cameras[0]
    assert cam.ptz == "on" and cam.mask_unknown == "skip" and cam.masks[0].id == "m1"
    assert cam.public_dict()["masks"][0]["rects"] == [[0, 0, 0.5, 0.5]]
    with pytest.raises(ValueError):
        store.update_camera("einfahrt", {"ptz": "maybe"})


def test_reolink_parsers():
    presets = [
        {
            "cmd": "GetPtzPreset",
            "code": 0,
            "value": {
                "PtzPreset": [
                    {"id": 0, "enable": 1, "name": "Tor"},
                    {"id": 1, "enable": 0, "name": "unused"},
                ]
            },
        }
    ]
    assert parse_reolink_presets(presets) == [{"id": "0", "name": "Tor"}]
    assert parse_reolink_presets([{"code": 1}]) == []
    pos = [
        {"cmd": "GetPtzCurPos", "code": 0, "value": {"PtzCurPos": {"Ppos": 1200, "Tpos": 340}}},
        {"cmd": "GetZoomFocus", "code": 0, "value": {"ZoomFocus": {"zoom": {"pos": 7}}}},
    ]
    assert parse_reolink_position(pos) == (1200.0, 340.0, 7.0)
    assert parse_reolink_position([{"cmd": "GetPtzCurPos", "code": 1}]) == (None, None, None)


def test_controller_for():
    opts = {
        "cameras": [
            {"name": "R", "type": "reolink", "host": "h"},
            {"name": "I", "type": "instar", "host": "i"},
        ]
    }
    reolink, instar = parse_options(opts).cameras
    assert isinstance(controller_for(None, reolink, "auto"), ReolinkPtz)
    assert controller_for(None, reolink, "off") is None
    assert controller_for(None, instar, "auto") is None  # INSTAR cannot be detected
    assert isinstance(controller_for(None, instar, "on"), InstarPtz)


def test_orientation_tracker_switches_masks():
    opts = {"cameras": [{"name": "R", "type": "reolink", "host": "h"}]}
    settings = {
        "cameras": {
            "r": {
                "masks": [
                    {"id": "a", "name": "A", "rects": [[0, 0, 0.5, 0.5]], "view": None},
                    {
                        "id": "b",
                        "name": "B",
                        "rects": [[0.5, 0.5, 0.2, 0.2]],
                        "view": {"pan": 100, "tilt": 0, "tolerance": 10},
                    },
                ],
                "mask_unknown": "skip",
            }
        }
    }
    cam = parse_options(opts, [], settings).cameras[0]
    changes = []
    tracker = OrientationTracker(
        cam, controller_for(None, cam, "auto"), lambda c, m: changes.append(m)
    )
    assert tracker.needs_polling
    assert [m.id for m in tracker.active] == ["a"]  # unknown + skip
    tracker.set_position(Position(pan=105, tilt=0))
    assert [m.id for m in tracker.active] == ["a", "b"] and len(changes) == 1
    tracker.set_position(Position(pan=104, tilt=2))  # still there: no restart
    assert len(changes) == 1
    tracker.set_position(Position(pan=400, tilt=0))
    assert [m.id for m in tracker.active] == ["a"] and len(changes) == 2


def test_ai_helpers():
    assert (
        is_vision_name("qwen2.5vl:3b")
        and is_vision_name("llava:7b")
        and is_vision_name("gemma3:4b")
    )
    assert is_vision_name("qwen3.5:9b") and is_vision_name("gemma4:e4b")
    assert not is_vision_name("llama3.1:8b")
    assert all(is_vision_name(m["name"]) for m in RECOMMENDED)


def test_settings_and_stream_api(tmp_path):
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from alcedo.api import Api

    class App:
        api_key = "k"

        def __init__(self) -> None:
            self.settings = Settings(tmp_path / "settings.json")
            self.app_options = AppOptions(BuiltinAI(), tmp_path / "options.json")
            self.reloads = 0
            self.ptz: dict = {}
            self.trackers: dict = {}
            self.load()

        def load(self) -> None:
            opts = {"cameras": [{"name": "Tor", "rtsp_main": "rtsp://u:p@h/1"}]}
            self.cfg = parse_options(opts, [], self.settings.load())
            self.cameras = {c.id: c for c in self.cfg.cameras}

        def request_reload(self, delay: float = 1.0) -> None:
            self.reloads += 1

        def active_masks(self, cam_id: str):
            return ()

    async def run() -> None:
        app = App()
        api = Api(app)
        web_app = web.Application()
        api._routes(web_app, "/ui")
        web_app.router.add_get("/ui/cameras/{camera}/settings", api.camera_settings)
        web_app.router.add_patch("/ui/cameras/{camera}/settings", api.camera_settings_update)
        web_app.router.add_post("/ui/ai/save", api.ai_save)
        web_app.router.add_get("/api/cameras/{camera}/stream", api.camera_stream)
        client = TestClient(TestServer(web_app))
        await client.start_server()
        try:
            assert (await client.get("/api/cameras/tor/stream")).status == 200
            mask = {"masks": [{"name": "Nachbar", "rects": [[0, 0, 0.3, 0.3]], "view": None}]}
            r = await client.patch("/ui/cameras/tor/settings", json=mask)
            assert r.status == 200 and app.reloads == 1
            bad = await client.patch("/ui/cameras/tor/settings", json={"masks": [{"rects": []}]})
            assert bad.status == 400 and app.reloads == 1
            app.load()
            got = await (await client.get("/ui/cameras/tor/settings")).json()
            assert got["masks"][0]["name"] == "Nachbar" and got["ptz"] == "auto"
            # masked camera: the raw stream is refused
            assert (await client.get("/api/cameras/tor/stream")).status == 409
            assert (await (await client.get("/ui/cameras/tor/ptz")).json()) == {"supported": False}
            r = await client.post("/ui/ai/save", json={"url": "192.168.1.5", "model": "gemma3:4b"})
            saved = (await r.json())["saved"]
            assert saved["url"] == "http://192.168.1.5:11434" and app.reloads == 2
            assert (await client.post("/ui/ai/save", json={"url": "ftp://x"})).status == 400
        finally:
            await client.close()

    asyncio.run(run())


def test_offers_from_home_assistant(tmp_path):
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from alcedo.api import Api
    from alcedo.managed import ManagedCameras
    from alcedo.offers import Offers

    class App:
        api_key = "k"

        def __init__(self) -> None:
            self.offers = Offers()
            self.settings = Settings(tmp_path / "settings.json")
            self.managed = ManagedCameras(tmp_path / "cameras.json")
            self.cfg = parse_options({"cameras": []})
            self.cameras = {}
            self.reloads = 0

        def request_reload(self, delay: float = 1.0) -> None:
            self.reloads += 1

    offers = [
        {
            "key": "reolink:e1:0",
            "name": "Einfahrt",
            "origin": "reolink",
            "address": "192.168.1.20",
            "camera": {
                "name": "Einfahrt",
                "type": "reolink",
                "host": "192.168.1.20",
                "password": "pw",
            },
        },
        {
            "key": "ring:d1",
            "name": "Haustür",
            "origin": "ring_mqtt",
            "address": "rtsp://ring:8554/x_live",
            "camera": {
                "name": "Haustür",
                "type": "ring",
                "rtsp_main": "rtsp://ring:8554/x_live",
                "record": "on_demand",
                "detect": "off",
            },
        },
        {"key": "bad", "name": "x", "camera": {"name": "x"}},  # no stream: skipped
    ]

    async def run() -> None:
        app = App()
        api = Api(app)
        web_app = web.Application(middlewares=[api._token_middleware])
        api._routes(web_app, "/api")
        client = TestClient(TestServer(web_app))
        await client.start_server()
        h = {"Authorization": "Bearer k"}
        try:
            r = await client.post("/api/cameras/offers", json={"cameras": offers}, headers=h)
            assert (await r.json()) == {"stored": 2}
            listed = await (await client.get("/api/cameras/offers", headers=h)).json()
            assert [c["name"] for c in listed["cameras"]] == ["Einfahrt", "Haustür"]
            assert "camera" not in listed["cameras"][0]  # no logins leave the app
            body = {
                "keys": ["reolink:e1:0", "ring:d1"],
                "settings": {"capture": "images", "record": "events", "detect": "motion"},
            }
            r = await client.post("/api/cameras/offers/add", json=body, headers=h)
            assert (await r.json())["added"] == ["Einfahrt", "Haustür"] and app.reloads == 1
            reolink, ring = app.managed.load()
            assert reolink["capture"] == "images" and reolink["detect"] == "motion"
            assert reolink["ha_entity"] == "reolink:e1:0" and reolink["password"] == "pw"
            assert ring["record"] == "on_demand" and ring["detect"] == "off"  # Ring keeps its mode
            again = await client.post("/api/cameras/offers/add", json=body, headers=h)
            assert again.status == 404
        finally:
            await client.close()

    asyncio.run(run())


def test_camera_type_is_optional(tmp_path):
    from alcedo.config import infer_camera

    # RTSP address: type, host and login follow from the URL
    cam = infer_camera(
        {"name": "Tor", "rtsp_main": "rtsp://admin:p%40ss@10.0.0.5:554/h264Preview_01_main"}
    )
    assert (cam["type"], cam["host"], cam["username"], cam["password"]) == (
        "reolink",
        "10.0.0.5",
        "admin",
        "p@ss",
    )
    assert infer_camera({"name": "I", "rtsp_main": "rtsp://u:p@10.0.0.6/11"})["type"] == "instar"
    assert infer_camera({"name": "R", "rtsp_main": "rtsp://ring:8554/abc_live"})["type"] == "ring"
    assert infer_camera({"name": "G", "rtsp_main": "rtsp://h/stream1"})["type"] == "generic"
    assert (
        infer_camera({"name": "X", "type": "instar", "host": "h"})["type"] == "instar"
    )  # explicit wins
    # host only: what the app recognised at start (same host) is used
    detected = {"Hof": {"type": "reolink", "host": "10.0.0.9", "use_https": False}}
    assert infer_camera({"name": "Hof", "host": "10.0.0.9"}, detected)["type"] == "reolink"
    assert (
        infer_camera({"name": "Hof", "host": "10.0.0.10"}, detected)["type"] == "generic"
    )  # host changed
    # end to end: options without type + stored detection
    store = Settings(tmp_path / "settings.json")
    store.set_detected(
        "Hof",
        {
            "type": "reolink",
            "host": "10.0.0.9",
            "use_https": False,
            "rtsp_main": "rtsp://x/Preview_01_main",
        },
    )
    cfg = parse_options(
        {"cameras": [{"name": "Hof", "host": "10.0.0.9", "username": "admin"}]}, [], store.load()
    )
    cam = cfg.cameras[0]
    assert cam.type == "reolink" and cam.use_https is False and cam.detect == "camera"
    assert cam.rtsp_main == "rtsp://x/Preview_01_main"
    with pytest.raises(ValueError):
        store.set_detected("Hof", {"type": "nest"})


def test_mpjpeg_parser_and_live_websocket(tmp_path):
    import asyncio

    from aiohttp import WSMsgType, web
    from aiohttp.test_utils import TestClient, TestServer

    from alcedo import live as live_mod
    from alcedo.api import Api

    jpeg1, jpeg2 = b"\xff\xd8one\xff\xd9", b"\xff\xd8two!\xff\xd9"

    async def parse() -> list:
        reader = asyncio.StreamReader()
        for part in (jpeg1, jpeg2):
            reader.feed_data(
                b"--alcedoframe\r\nContent-type: image/jpeg\r\nContent-length: %d\r\n\r\n"
                % len(part)
                + part
                + b"\r\n"
            )
        reader.feed_eof()
        return [
            await live_mod.read_mpjpeg_frame(reader),
            await live_mod.read_mpjpeg_frame(reader),
            await live_mod.read_mpjpeg_frame(reader),
        ]

    assert asyncio.run(parse()) == [jpeg1, jpeg2, None]

    class FakeLive(live_mod.LiveStreams):
        async def frames(self, url, masks, width, steady=False):
            self.seen = (url, width)
            for frame in (jpeg1, jpeg2):
                yield frame
            await asyncio.sleep(10)  # stream keeps running until the client leaves

    class App:
        api_key = "k"

        def __init__(self) -> None:
            self.cfg = parse_options(
                {
                    "cameras": [
                        {"name": "Tor", "rtsp_main": "rtsp://h/main", "rtsp_sub": "rtsp://h/sub"}
                    ]
                }
            )
            self.cameras = {c.id: c for c in self.cfg.cameras}
            self.live = FakeLive()

        def active_masks(self, cam_id):
            return ()

    async def run() -> None:
        app = App()
        api = Api(app)
        web_app = web.Application()
        api._routes(web_app, "/ui")
        client = TestClient(TestServer(web_app))
        await client.start_server()
        try:
            ws = await client.ws_connect("/ui/cameras/tor/live.ws?width=960")
            first = await ws.receive(timeout=5)
            second = await ws.receive(timeout=5)
            assert first.type == WSMsgType.BINARY and first.data == jpeg1 and second.data == jpeg2
            assert app.live.seen == ("rtsp://h/sub", 960)
            await ws.close()
            await asyncio.sleep(0.1)
            assert app.live.running == 0  # stream stopped when the viewer left
            assert (await client.get("/ui/cameras/unknown/live.ws")).status == 404
        finally:
            await client.close()

    asyncio.run(run())


def test_builtin_ai_companion(monkeypatch):
    """Install -> configure -> start the Alcedo AI companion via a fake Supervisor."""
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from alcedo import builtin_ai

    calls: list[str] = []
    state = {"installed": False, "started": False, "options": {"model": "auto", "threads": 0}}

    def ok(data=None):
        return web.json_response({"result": "ok", "data": data or {}})

    async def self_info(_):
        return ok({"slug": "a1b2c3d4_alcedo_nvr"})

    async def store(req):
        assert req.match_info["slug"] == "a1b2c3d4_alcedo_ai"
        return ok({"installed": state["installed"], "version_latest": "0.1.0"})

    async def install(req):
        calls.append("install")
        state["installed"] = True
        return ok()

    async def info(_):
        return ok(
            {"state": "started" if state["started"] else "stopped", "options": state["options"]}
        )

    async def options(req):
        calls.append("options")
        state["options"] = (await req.json())["options"]
        return ok()

    async def start(_):
        calls.append("start")
        state["started"] = True
        return ok()

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/addons/self/info", self_info)
        app.router.add_get("/store/addons/{slug}", store)
        app.router.add_post("/store/addons/{slug}/install", install)
        app.router.add_get("/addons/{slug}/info", info)
        app.router.add_post("/addons/{slug}/options", options)
        app.router.add_post("/addons/{slug}/start", start)
        server = TestServer(app)
        await server.start_server()
        monkeypatch.setattr(builtin_ai, "SUPERVISOR", str(server.make_url("")).rstrip("/"))
        monkeypatch.setenv("SUPERVISOR_TOKEN", "t")
        ai = builtin_ai.BuiltinAI()
        try:
            status = await ai.status()
            assert (
                status["installed"] is False and status["url"] == "http://a1b2c3d4-alcedo-ai:8080"
            )
            assert ai.start("small")["state"] == "installing"  # unknown model -> auto
            await ai._task
            assert calls == ["install", "options", "start"]
            assert state["options"] == {"model": "auto", "threads": 0} and ai.job["state"] == "idle"

            async def fake_health(url):
                return {"status": "downloading", "completed": 1, "total": 4}

            async def fake_models(url):
                return {
                    "active": "qwen35_08b",
                    "cores": 2,
                    "ram_gb": 7.7,
                    "disk_free": 20e9,
                    "installed": {"qwen35_08b": 950_000_000, "qwen25vl_3b": 2_770_000_000},
                }

            ai._health = fake_health
            ai._models = fake_models
            status = await ai.status()
            assert status["state"] == "started" and status["size"] == "qwen35_08b"
            assert status["health"]["status"] == "downloading"
            cat = status["catalog"]
            assert cat["recommended"] == "qwen35_08b" and cat["managed"]
            by_key = {m["key"]: m for m in cat["models"]}
            assert by_key["qwen35_08b"]["active"] and by_key["qwen25vl_3b"]["installed"]
            assert not by_key["qwen35_4b"]["installed"]
        finally:
            await ai._session.close()
            await server.close()

    asyncio.run(run())


def test_order_and_wired_ring(tmp_path):
    store = Settings(tmp_path / "settings.json")
    assert store.set_order(["hof", "tor", "hof"]) == ["hof", "tor"]
    with pytest.raises(ValueError):
        store.set_order(["../x"])
    store.update_camera("klingel", {"wired": True})
    opts = {
        "cameras": [
            {"name": "Tor", "rtsp_main": "rtsp://h/1"},
            {"name": "Klingel", "rtsp_main": "rtsp://ring:8554/a_live"},
            {"name": "Akku", "rtsp_main": "rtsp://ring:8554/b_live"},
        ]
    }
    cfg = parse_options(opts, [], store.load())
    _tor, klingel, akku = cfg.cameras
    # every Ring: no permanent stream (Ring's motion detection), live view on request
    assert klingel.type == "ring" and klingel.battery_saving
    assert klingel.record == "on_demand" and klingel.detect == "camera"
    assert akku.battery_saving and akku.record == "on_demand" and akku.detect == "camera"

    from alcedo.__main__ import AlcedoApp

    class Fake:
        sorted_cameras = AlcedoApp.sorted_cameras

    fake = Fake()
    fake.cfg, fake.order = cfg, ["akku", "tor"]
    assert [c.id for c in fake.sorted_cameras()] == ["akku", "tor", "klingel"]


def test_ring_never_streams_permanently(tmp_path):
    """Settings saved by 0.8.x (wired: events + own motion) become on demand + Ring motion."""
    store = Settings(tmp_path / "settings.json")
    store.update_camera("klingel", {"wired": True})
    ring = {"name": "Klingel", "type": "ring", "rtsp_main": "rtsp://ring:8554/a_live"}
    for record, detect in (("events", "motion"), ("continuous", "both"), ("on_demand", "off")):
        opts = {"cameras": [{**ring, "record": record, "detect": detect}]}
        (klingel,) = parse_options(opts, [], store.load()).cameras
        assert (klingel.record, klingel.detect) == ("on_demand", "camera")
        assert not klingel.uses_motion


def test_rtsp_snapshot_cache():
    """RTSP-only cameras answer from the cache and refresh in the background."""
    import asyncio
    import time

    from alcedo.__main__ import AlcedoApp

    (cam,) = parse_options(
        {"cameras": [{"name": "Klingel", "rtsp_main": "rtsp://h/x"}]}, [], {}
    ).cameras

    class Fake:
        snapshot = AlcedoApp.snapshot
        _grab = AlcedoApp._grab
        _http_snapshot = staticmethod(AlcedoApp._http_snapshot)

        def __init__(self):
            self.last_images, self._image_at, self._grabs, self.calls = {}, {}, {}, 0

        async def _take_snapshot(self, c):
            self.calls += 1
            await asyncio.sleep(0.05)
            self.last_images[c.id] = f"img{self.calls}".encode()
            self._image_at[c.id] = time.time()
            return self.last_images[c.id]

    async def run():
        app = Fake()
        first = await asyncio.gather(app.snapshot(cam), app.snapshot(cam))
        assert first == [b"img1", b"img1"] and app.calls == 1  # one grab shared
        assert await app.snapshot(cam) == b"img1" and app.calls == 1  # fresh: cache
        app._image_at[cam.id] -= 30  # older than 10 s: cached answer + refresh
        assert await app.snapshot(cam) == b"img1"
        await asyncio.sleep(0.1)
        assert app.calls == 2 and await app.snapshot(cam) == b"img2"
        app._image_at[cam.id] -= 7200  # too old: wait for a new picture
        assert await app.snapshot(cam) == b"img3"
        assert await app.snapshot(cam, fresh=True) == b"img4"  # events: always a new one

    asyncio.run(run())


def test_reload_is_debounced():
    """Several changes in a row restart the cameras once, after the last one."""
    import asyncio

    from alcedo.__main__ import AlcedoApp

    class Fake:
        request_reload = AlcedoApp.request_reload

    async def run():
        app = Fake()
        app.reload_requested, app._reload_timer = asyncio.Event(), None
        app.request_reload(0.1)
        await asyncio.sleep(0.06)
        app.request_reload(0.1)  # second change resets the timer
        await asyncio.sleep(0.06)
        assert not app.reload_requested.is_set()
        await asyncio.sleep(0.08)
        assert app.reload_requested.is_set()

    asyncio.run(run())


def test_live_reports_why_there_is_no_picture(monkeypatch):
    """ffmpeg's reason (e.g. 401) reaches the viewer instead of a silent black tile."""
    import asyncio
    import sys

    from alcedo import live as live_mod

    script = (
        "import sys; sys.stderr.write('[rtsp @ 0x55] method DESCRIBE failed: "
        "401 Unauthorized\\n'); sys.exit(1)"
    )
    monkeypatch.setattr(
        live_mod.LiveStreams,
        "args",
        lambda self, url, masks, width, steady=False: [sys.executable, "-c", script],
    )

    async def first() -> object:
        frames = live_mod.LiveStreams().frames("rtsp://u:p@h/x", lambda: (), 640)
        try:
            return await frames.__anext__()
        finally:
            await frames.aclose()

    assert asyncio.run(first()) == "method DESCRIBE failed: 401 Unauthorized"


def test_ffmpeg_reason_is_readable_and_redacted():
    from alcedo.media import ffmpeg_reason

    err = (
        b"[rtsp @ 0x55aa] something\n[in#0 @ 0x1] Error opening input: rtsp://u:geheim@h:8554/x\n\n"
    )
    reason = ffmpeg_reason(err, "fallback")
    assert reason == "Error opening input: rtsp://***@h:8554/x" and "geheim" not in reason
    assert ffmpeg_reason(b"", "no frame received") == "no frame received"


def test_ring_pictures_from_home_assistant(monkeypatch):
    """Ring outside events: ring-mqtt's snapshot; the stream only for a known wired camera."""
    import asyncio

    from alcedo import __main__ as main_mod
    from alcedo.hass import pick_snapshot_entity

    assert pick_snapshot_entity(["camera.tuer_live", "camera.tuer_snapshot"]) == (
        "camera.tuer_snapshot"
    )
    assert pick_snapshot_entity(["sensor.x"]) is None
    (akku, kabel) = parse_options(
        {
            "cameras": [
                {"name": "Akku", "type": "ring", "rtsp_main": "rtsp://ring:8554/a_live"},
                {"name": "Kabel", "type": "ring", "rtsp_main": "rtsp://ring:8554/b_live"},
            ]
        },
        [],
        {"cameras": {"kabel": {"wired": True}}},
    ).cameras
    grabbed = []

    async def grab(url, timeout=40):
        grabbed.append(url)
        return b"jpg-stream"

    monkeypatch.setattr(main_mod, "grab_frame", grab)

    import time

    class Ha:
        def __init__(self, ok, age=5.0):
            self.ok, self.age = ok, age

        async def snapshot_every(self, cam, seconds):
            self.tuned = seconds

        async def on_battery(self, cam):
            # Home Assistant: Akku has a battery sensor, Kabel none
            return {"akku": True, "kabel": False}.get(cam.id)

        async def image(self, cam):
            if not self.ok:
                raise LookupError("no snapshot entity in Home Assistant")
            return b"jpg-ha"

        async def snapshot_time(self, cam):
            return time.time() - self.age

    class Fake:
        _ring_picture = main_mod.AlcedoApp._ring_picture

    async def run():
        app = Fake()
        app._taken_at, app._ring_seen, app._ring_grabbed = {}, {}, {}
        app.ha_cameras = Ha(True)
        assert await app._ring_picture(akku) == b"jpg-ha" and not grabbed  # current
        app.ha_cameras = Ha(True, age=600)  # ring-mqtt's snapshot is 10 min old
        assert await app._ring_picture(kabel) == b"jpg-stream"  # mains: one frame
        assert await app._ring_picture(kabel) == b"jpg-ha"  # not again within 20 s
        assert await app._ring_picture(akku) == b"jpg-ha"  # battery: never woken
        app.ha_cameras = Ha(False)
        with pytest.raises(LookupError, match="next motion"):
            await app._ring_picture(akku)
        assert grabbed == ["rtsp://ring:8554/b_live"]

    asyncio.run(run())


def test_scaled_pictures_are_cached(monkeypatch):
    import asyncio

    from alcedo import __main__ as main_mod

    calls = []

    async def scale(data, width=768):
        calls.append(width)
        return data[:4]

    monkeypatch.setattr(main_mod, "scale_jpeg", scale)

    class Fake:
        scaled = main_mod.AlcedoApp.scaled
        _scale = main_mod.AlcedoApp._scale

    app = Fake()
    app._image_at, app._scaled, app._scaling = {"tor": 1.0}, {}, {}

    async def run():
        assert await app.scaled("tor", b"abcdefgh", 800) == b"abcd"
        assert await app.scaled("tor", b"abcdefgh", 800) == b"abcd" and calls == [800]
        app._image_at["tor"] = 2.0  # new picture: scale again
        await app.scaled("tor", b"abcdefgh", 99999)
        assert calls == [800, 1920]

    asyncio.run(run())


def test_hidden_suggestions(tmp_path):
    """Suggestions the user does not want stay hidden, but can be brought back."""
    from alcedo.offers import Offers

    store = Settings(tmp_path / "settings.json")
    assert store.set_offers_hidden(["ring:a", "entity:b"], True) == ["ring:a", "entity:b"]
    assert store.set_offers_hidden(["ring:a"], False) == ["entity:b"]
    offers = Offers()
    offers.replace(
        [
            {"key": "entity:b", "camera": {"name": "Garage", "rtsp_main": "rtsp://h/1"}},
            {"key": "entity:c", "camera": {"name": "Hof", "rtsp_main": "rtsp://h/2"}},
        ]
    )
    listed = {o["key"]: o["hidden"] for o in offers.public(store.load()["hidden_offers"])}
    assert listed == {"entity:b": True, "entity:c": False}


def test_ring_recordings_are_re_encoded(tmp_path):
    """Ring: few key frames - re-encode (no frozen smearing)."""
    from alcedo.media import Recorder

    def args(on_demand):
        rec = Recorder("tuer", "rtsp://h/x", tmp_path, 10, lambda *_: None, on_demand=on_demand)
        return rec._args()

    ring, normal = args(True), args(False)
    assert "libx264" in ring and "+genpts" in ring
    assert "-analyzeduration" not in ring  # Ring needs the full probe (rare key frames)
    assert ring[ring.index("-c:v") + 1] == "libx264" and "-force_key_frames" in ring
    assert normal[normal.index("-c:v") + 1] == "copy" and "-analyzeduration" not in normal
    assert "+genpts+discardcorrupt" in normal


def test_ffmpeg_reason_skips_lines_without_words():
    """'No picture: 1' - the reason is in a line above the lone number."""
    from alcedo.media import ffmpeg_reason, ffmpeg_tail

    err = b"[rtsp @ 0x1] method DESCRIBE failed: 401 Unauthorized\n1\n"
    assert ffmpeg_reason(err, "x") == "method DESCRIBE failed: 401 Unauthorized"
    assert ffmpeg_reason(b"1\n", "no picture") == "no picture"
    assert ffmpeg_tail(b"a\nrtsp://u:pw@h/x failed\n1\n") == "a | rtsp://***@h/x failed | 1"


def test_ring_live_and_recording_have_a_steady_size():
    """Ring changes its resolution mid-stream: the output box and frame rate stay fixed."""
    from alcedo.live import LiveStreams
    from alcedo.media import Recorder, steady_filter

    ring = LiveStreams().args("rtsp://h/x_live", (), 960, steady=True)
    chain = ring[ring.index("-vf") + 1]
    assert "pad=960:540" in chain and chain.startswith("fps=")
    normal = LiveStreams().args("rtsp://h/x", (), 960)
    assert "pad=" not in normal[normal.index("-vf") + 1]
    rec = Recorder("tuer", "rtsp://h/x", Path("."), 10, lambda *_: None, on_demand=True)._args()
    assert steady_filter(1280, 720) in rec[rec.index("-vf") + 1] and "cfr" in rec


def test_offers_without_login_are_handed_over_by_home_assistant(tmp_path, monkeypatch):
    """Offers carry no login: picking one asks the integration to add the camera."""
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    import alcedo.api as api_module
    from alcedo.api import Api
    from alcedo.managed import ManagedCameras
    from alcedo.offers import Offers

    class App:
        api_key = "k"

        def __init__(self) -> None:
            self.offers = Offers()
            self.settings = Settings(tmp_path / "settings.json")
            self.managed = ManagedCameras(tmp_path / "cameras.json")
            self.cfg = parse_options({"cameras": []})
            self.cameras = {}
            self.session = None
            self.reloads = 0

        def request_reload(self, delay: float = 1.0) -> None:
            self.reloads += 1

    async def https(_session, host, user, password):
        return host == "10.0.0.9" and password == "pw"

    monkeypatch.setattr(api_module, "reolink_https", https)
    offers = [
        {"key": "reolink:e1:0", "name": "Einfahrt", "origin": "reolink", "type": "reolink",
         "address": "10.0.0.9"},
        {"key": "x", "name": "Bad", "type": "toaster"},  # unknown type: skipped
    ]  # fmt: skip

    async def run() -> None:
        app = App()
        api = Api(app)
        sent = []
        api.publish = sent.append
        web_app = web.Application(middlewares=[api._token_middleware])
        api._routes(web_app, "/api")
        client = TestClient(TestServer(web_app))
        await client.start_server()
        h = {"Authorization": "Bearer k"}
        try:
            r = await client.post("/api/cameras/offers", json={"cameras": offers}, headers=h)
            assert (await r.json()) == {"stored": 1}
            body = {"keys": ["reolink:e1:0"], "settings": {"capture": "images"}}
            r = await client.post("/api/cameras/offers/add", json=body, headers=h)
            assert r.status == 409  # Home Assistant not connected
            api._sockets.add(object())
            r = await client.post("/api/cameras/offers/add", json=body, headers=h)
            assert (await r.json())["requested"] == ["Einfahrt"] and app.managed.load() == []
            assert sent == [
                {"type": "offer_add", "keys": ["reolink:e1:0"], "settings": {"capture": "images"}}
            ]
            # the integration adds it with the login from the stream - https is checked
            cam = {"name": "Einfahrt", "type": "reolink", "host": "10.0.0.9", "username": "a",
                   "password": "pw", "ha_entity": "reolink:e1:0"}  # fmt: skip
            r = await client.post("/api/cameras", json={"cameras": [cam]}, headers=h)
            assert (await r.json())["added"] == ["Einfahrt"]
            assert app.managed.load()[0]["use_https"] is True
            cam2 = {**cam, "name": "Hof", "host": "10.0.0.8", "ha_entity": "reolink:e2:0"}
            await client.post("/api/cameras", json={"cameras": [cam2]}, headers=h)
            assert app.managed.load()[1]["use_https"] is False
        finally:
            await client.close()

    asyncio.run(run())


def test_turned_away_switches_bound_masks_off():
    """A camera that does not report pan / tilt: turned by hand via Alcedo, a zone
    bound to a preset no longer blacks out the same spot of the picture."""
    import asyncio

    opts = {"cameras": [{"name": "R", "type": "reolink", "host": "h"}]}
    settings = {
        "cameras": {
            "r": {
                "masks": [
                    {"id": "p", "name": "P", "rects": [[0, 0, 0.3, 0.3]], "view": {"preset": "0"}},
                ],
                "mask_unknown": "apply",
            }
        }
    }
    cam = parse_options(opts, [], settings).cameras[0]
    ctrl = controller_for(None, cam, "auto")
    tracker = OrientationTracker(cam, ctrl, lambda c, m: None)
    assert [m.id for m in tracker.active] == ["p"]  # unknown at the start: black out

    async def ok(cmds):
        return [{"code": 0}]

    async def fails(cmds):
        raise PtzError("no position")

    ctrl._call = ok
    asyncio.run(ctrl.move("left", 10))
    ctrl._call = fails
    asyncio.run(tracker.refresh())
    assert tracker.position.away and tracker.active == ()  # turned away: picture stays clear
    ctrl._call = ok
    asyncio.run(ctrl.goto("0"))
    ctrl._call = fails
    asyncio.run(tracker.refresh())
    assert [m.id for m in tracker.active] == ["p"]  # back at the preset


def test_scene_judge_recognises_turning_away_and_back():
    """A camera that reports nothing: the picture tells whether it looks at the zone's scene."""
    import numpy as np

    from alcedo.masks import Mask
    from alcedo.scene import HEIGHT, WIDTH, SceneJudge

    rng = np.random.default_rng(1)
    home = (rng.random((HEIGHT, WIDTH)) * 200).astype(np.uint8)
    elsewhere = (rng.random((HEIGHT, WIDTH)) * 200).astype(np.uint8)
    zone = Mask("z", "Z", ((0.1, 0.1, 0.2, 0.2),), {"scene": True})
    judge = SceneJudge((zone,), {})
    for _ in range(3):
        judge.feed(home)
    judge.capture("z", home)
    states = []
    for pic in [elsewhere] * 5 + [home] * 3:
        judge.feed(pic)
        states.append(judge.state["z"])
    assert states[:3] == [True, True, True]  # a few seconds of patience (passing truck)
    assert states[3] is False and states[4] is False  # turned away: zone off
    assert states[-1] is True  # back: zone on
    # night (darker, less contrast) is still the same scene
    night = (home.astype(np.float32) * 0.4 + 20).astype(np.uint8)
    for _ in range(5):
        judge.feed(night)
    assert judge.state["z"] is True


def test_scene_decides_bound_masks():
    zone = Mask("z", "Z", ((0, 0, 0.2, 0.2),), {"preset": "0"})
    always = Mask("a", "A", ((0.5, 0.5, 0.2, 0.2),), None)
    masks = (zone, always)
    # preset 0 reached via Alcedo, but the picture shows the camera was turned in its app
    pos = Position(preset="0")
    assert [m.id for m in active_masks(masks, pos, "apply")] == ["z", "a"]
    assert [m.id for m in active_masks(masks, pos, "apply", {"z": False})] == ["a"]
    assert [m.id for m in active_masks(masks, None, "apply", {"z": True})] == ["z", "a"]


def test_pillow_scale_and_mask():
    """Tiles and masks without an ffmpeg process: fast on small machines, same result."""
    from io import BytesIO

    from PIL import Image

    from alcedo import pictures

    pic = Image.new("RGB", (1920, 1080), (200, 200, 200))
    buf = BytesIO()
    pic.save(buf, "JPEG")
    data = buf.getvalue()
    small = Image.open(BytesIO(pictures.scale(data, 800)))
    assert small.size == (800, 450)
    assert pictures.scale(data, 4000) == data  # never enlarged
    masked = Image.open(BytesIO(pictures.black_out(data, [(0.0, 0.0, 0.5, 0.5)])))
    assert masked.getpixel((10, 10))[0] < 20 and masked.getpixel((959, 539))[0] < 20
    assert masked.getpixel((970, 550))[0] > 150  # outside of the zone
    assert pictures.scale(b"not a jpeg", 800) is None  # ffmpeg takes over


def test_dashboard_never_waits_for_a_new_tile(tmp_path, monkeypatch):
    """While the copy of a new picture is made, the previous copy is answered at once."""
    import asyncio

    import alcedo.__main__ as main

    async def slow(data, width):
        await asyncio.sleep(5)
        return b"new"

    monkeypatch.setattr(main, "scale_jpeg", slow)
    monkeypatch.setattr(main, "SCALE_WAIT", 0.1)

    class Fake:
        _scale = main.AlcedoApp._scale

    app = Fake()
    app._image_at, app._scaled, app._scaling = {"c": 2.0}, {("c", 800): (1.0, b"old")}, {}

    async def run():
        return await main.AlcedoApp.scaled(app, "c", b"pic", 800)

    assert asyncio.run(run()) == b"old"


def test_event_card_thumbnails(tmp_path):
    """Event cards load a small copy, made once and kept next to the picture."""
    import asyncio
    from io import BytesIO
    from types import SimpleNamespace

    from aiohttp.test_utils import make_mocked_request
    from PIL import Image

    from alcedo.api import Api

    pic = tmp_path / "e1.jpg"
    buf = BytesIO()
    Image.new("RGB", (1920, 1080), (90, 90, 90)).save(buf, "JPEG")
    pic.write_bytes(buf.getvalue())
    api = Api.__new__(Api)
    api.app = SimpleNamespace(cfg=SimpleNamespace(storage_path=str(tmp_path)))

    async def run():
        req = make_mocked_request("GET", "/ui/events/e1/snapshot.jpg?thumb=1")
        return await api._media(req, {}, str(pic), "image/jpeg")

    resp = asyncio.run(run())
    thumb = tmp_path / "e1.jpg.thumb.jpg"
    assert thumb.is_file() and "immutable" in resp.headers["Cache-Control"]
    assert Image.open(thumb).size[0] == 480


def test_ring_snapshot_time_and_power_setting():
    from alcedo.hass import parse_time

    assert parse_time(1765400000) == 1765400000
    assert parse_time(1765400000123) == 1765400000.123
    assert parse_time("2026-12-11T10:00:00Z") == parse_time("2026-12-11T10:00:00+00:00")
    assert parse_time(None) is None and parse_time("soon") is None
    cams = parse_options(
        {
            "cameras": [
                {"name": f"R{i}", "type": "ring", "rtsp_main": f"rtsp://r/{i}"} for i in range(3)
            ]
        },
        [],
        {"cameras": {"r0": {"wired": True}, "r1": {"wired": False}}},
    ).cameras
    assert [c.wired for c in cams] == [True, False, None]  # None: ask ring-mqtt


def test_builtin_ai_uninstall(monkeypatch):
    """Uninstalling goes to Alcedo AI's management port; its refusal is passed on."""
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from alcedo import builtin_ai

    removed = []

    async def delete(req):
        key = req.match_info["key"]
        if key == "qwen35_08b":
            return web.json_response({"error": "this model is in use"}, status=409)
        removed.append(key)
        return web.json_response({"removed": key})

    async def run() -> None:
        app = web.Application()
        app.router.add_delete("/models/{key}", delete)
        server = TestServer(app)
        await server.start_server()
        base = str(server.make_url("")).rstrip("/")
        monkeypatch.setattr(builtin_ai.BuiltinAI, "_manage_url", staticmethod(lambda _u: base))
        monkeypatch.setenv("SUPERVISOR_TOKEN", "t")
        ai = builtin_ai.BuiltinAI()

        async def url():
            return "http://a1b2c3d4-alcedo-ai:8080"

        ai.url = url
        try:
            await ai.uninstall("moondream2")
            assert removed == ["moondream2"]
            try:
                await ai.uninstall("qwen35_08b")
            except builtin_ai.SupervisorError as err:
                assert "in use" in str(err)
            else:
                raise AssertionError("the model in use must not be removed")
            try:
                await ai.uninstall("../etc")
            except builtin_ai.SupervisorError as err:
                assert "unknown" in str(err)
            else:
                raise AssertionError("unknown model accepted")
        finally:
            await ai._session.close()
            await server.close()

    asyncio.run(run())
