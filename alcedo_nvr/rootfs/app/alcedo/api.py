"""HTTP API (port 8765, token protected) and Ingress UI (port 8099, HA login)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
import hmac
import json
import logging
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any

from aiohttp import WSMsgType, web

from . import __version__
from .app_options import EDITABLE, public as public_options, validate_changes
from .archive import THUMB_SUFFIX, Archive, answer as archive_answer, watched_storage
from .builtin_ai import SupervisorError
from .config import LlmConfig, parse_options, redact
from .events import in_latest
from .export import Exporter
from .llm import LlmReviewer
from .media import check_quality, check_stream, scale_jpeg
from .ollama import RECOMMENDED, check_server, discover
from .probe import ProbeError, probe_camera, reolink_https
from .ptz import PtzError
from .scene import has_scene, take_scene
from .sources import instar_label

if TYPE_CHECKING:
    from .__main__ import AlcedoApp

_LOGGER = logging.getLogger(__name__)
INGRESS_PROXY = "172.30.32.2"  # Supervisor ingress proxy
WEB_DIR = Path(__file__).parent / "web"
LATEST_COUNT = 12  # events on the live page ...
LATEST_SEARCH = 500  # ... chosen from this many
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _token_ok(request: web.Request, key: str) -> bool:
    supplied = ""
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        supplied = header[7:]
    supplied = supplied or request.query.get("token", "")
    return bool(supplied) and hmac.compare_digest(supplied, key)


class Api:
    def __init__(self, app: AlcedoApp) -> None:
        self.app = app
        self._sockets: set[web.WebSocketResponse] = set()
        self._pending: set[asyncio.Task] = set()
        self._runners: list[web.AppRunner] = []
        self._probe_lock = asyncio.Lock()
        self._ptz_caps: dict[str, tuple[float, dict[str, Any]]] = {}
        self._index: bytes | None = None  # the web UI, read once
        # connection to the Home Assistant integration (for the UI and self-healing)
        self.last_api_ok = 0.0  # last request with the right API key
        self.last_reject = 0.0  # last request with a wrong / missing API key
        self._last_announce = 0.0

    # --------------------------------------------------------------- push

    def publish(self, message: dict[str, Any]) -> None:
        data = json.dumps(message)
        for ws in list(self._sockets):
            if not ws.closed:
                task = asyncio.create_task(ws.send_str(data))
                self._pending.add(task)
                task.add_done_callback(self._pending.discard)

    # --------------------------------------------------------------- servers

    async def start(self) -> None:
        api = web.Application(middlewares=[self._token_middleware])
        self._routes(api, "/api")
        api.router.add_route("*", "/api/hook/instar/{camera}", self.hook_instar)
        api.router.add_route("*", "/api/hook/{camera}", self.hook_generic)

        ui = web.Application(middlewares=[self._ingress_middleware])
        ui.router.add_get("/", self.index)
        ui.router.add_get("/index.html", self.index)  # ingress entry (new URL: no old cache)
        ui.router.add_get("/ui/key", self.api_key)
        ui.router.add_get("/logo.png", self.logo)
        ui.router.add_get("/ui/cameras/{camera}/settings", self.camera_settings)
        ui.router.add_patch("/ui/cameras/{camera}/settings", self.camera_settings_update)
        ui.router.add_get("/ui/ai", self.ai_info)
        ui.router.add_post("/ui/ai/discover", self.ai_discover)
        ui.router.add_post("/ui/ai/check", self.ai_check)
        ui.router.add_post("/ui/ai/pull", self.ai_pull)
        ui.router.add_get("/ui/ai/pull", self.ai_pull_status)
        ui.router.add_post("/ui/ai/test", self.ai_test)
        ui.router.add_post("/ui/ai/save", self.ai_save)
        ui.router.add_post("/ui/cameras/order", self.cameras_order)
        ui.router.add_get("/ui/latest", self.latest_get)
        ui.router.add_post("/ui/latest", self.latest_update)
        ui.router.add_get("/ui/latest/events", self.latest_events)
        ui.router.add_get("/ui/ai/builtin", self.ai_builtin_status)
        ui.router.add_post("/ui/ai/builtin", self.ai_builtin_start)
        ui.router.add_delete("/ui/ai/builtin/models/{key}", self.ai_builtin_uninstall)
        self._routes(ui, "/ui")

        for application, port in ((api, 8765), (ui, 8099)):
            runner = web.AppRunner(application, access_log=None)
            await runner.setup()
            await web.TCPSite(runner, "0.0.0.0", port).start()  # noqa: S104 - container
            self._runners.append(runner)
        _LOGGER.info("API on :8765, UI (Ingress) on :8099")

    @property
    def running(self) -> bool:
        return bool(self._runners)

    async def stop(self) -> None:
        """Only when the app shuts down - camera restarts keep the web server running."""
        for ws in list(self._sockets):
            await ws.close()
        for runner in self._runners:
            await runner.cleanup()
        self._runners.clear()

    def _routes(self, application: web.Application, prefix: str) -> None:
        r = application.router
        r.add_get(f"{prefix}/info", self.info)
        r.add_get(f"{prefix}/events", self.events)
        r.add_get(f"{prefix}/events/{{event_id}}", self.event)
        r.add_get(f"{prefix}/events/{{event_id}}/snapshot.jpg", self.event_snapshot)
        r.add_get(f"{prefix}/events/{{event_id}}/clip.mp4", self.event_clip)
        r.add_get(f"{prefix}/events/{{event_id}}/images/{{index}}.jpg", self.event_image)
        r.add_get(f"{prefix}/cameras/{{camera}}/snapshot.jpg", self.camera_snapshot)
        r.add_post(f"{prefix}/cameras/{{camera}}/detection", self.camera_detection)
        r.add_get(f"{prefix}/timeline", self.timeline)
        r.add_post(f"{prefix}/timelapse", self.timelapse_start)
        r.add_get(f"{prefix}/timelapse/{{job}}", self.timelapse_status)
        r.add_get(f"{prefix}/timelapse/{{job}}/video.mp4", self.timelapse_video)
        r.add_get(f"{prefix}/cameras/{{camera}}/recording.mp4", self.recording)
        r.add_get(f"{prefix}/cameras", self.cameras_list)
        # camera management: integration (API key) and web UI (HA ingress, admins)
        r.add_post(f"{prefix}/cameras", self.cameras_add)
        r.add_post(f"{prefix}/cameras/probe", self.cameras_probe)
        r.add_get(f"{prefix}/cameras/offers", self.offers_list)
        r.add_get(f"{prefix}/ha/sensors", self.ha_sensors_list)
        r.add_post(f"{prefix}/cameras/offers/add", self.offers_add)
        r.add_post(f"{prefix}/cameras/offers/hide", self.offers_hide)
        r.add_post(f"{prefix}/cameras/{{camera}}/check", self.camera_check)
        r.add_get(f"{prefix}/config", self.config_get)
        r.add_patch(f"{prefix}/config", self.config_update)
        r.add_post(f"{prefix}/config/test-export", self.config_test_export)
        r.add_get(f"{prefix}/archive", self.archive_status)
        r.add_post(f"{prefix}/archive/import", self.archive_import)
        r.add_patch(f"{prefix}/cameras/{{camera}}", self.camera_update)
        r.add_get(f"{prefix}/cameras/{{camera}}/live.mjpeg", self.camera_live)
        r.add_get(f"{prefix}/cameras/{{camera}}/live.ws", self.camera_live_ws)
        r.add_get(f"{prefix}/cameras/{{camera}}/ptz", self.ptz_info)
        r.add_get(f"{prefix}/cameras/{{camera}}/ring", self.camera_ring)
        r.add_post(f"{prefix}/cameras/{{camera}}/ptz", self.ptz_command)
        r.add_delete(f"{prefix}/cameras/{{camera}}", self.camera_remove)
        if prefix == "/api":
            r.add_post(f"{prefix}/cameras/offers", self.offers_update)
            # the integration: Home Assistant sensors that can start alarms
            r.add_post(f"{prefix}/ha/sensors", self.ha_sensors_update)
            r.add_get(f"{prefix}/cameras/{{camera}}/stream", self.camera_stream)
            r.add_get(f"{prefix}/ws", self.websocket)
            # the integration: what it uploads to pCloud, finished uploads, answers
            r.add_post(f"{prefix}/archive/integration", self.archive_integration)
            r.add_post(f"{prefix}/events/{{event_id}}/archived", self.archive_uploaded)
            r.add_post(f"{prefix}/archive/reply", self.archive_reply)

    def reannounce(self, reason: str) -> None:
        """Tell Home Assistant again where Alcedo is and which key it uses (max. once a minute).

        The integration then updates its stored host / key by itself - e.g. after
        the app was reinstalled and created a new API key.
        """
        now = time.time()
        if now - self._last_announce < 60:
            return
        self._last_announce = now
        _LOGGER.info("Announcing Alcedo to Home Assistant again (%s)", reason)
        task = asyncio.create_task(self.app._announce())
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    def connection_status(self) -> str:
        """connected | wrong_key | waiting (for the web UI)."""
        if self._sockets:
            return "connected"
        if time.time() - self.last_reject < 180:
            return "wrong_key"
        return "waiting"

    @web.middleware
    async def _token_middleware(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        if request.path.startswith("/api/hook/"):
            pass  # camera alarm hooks: counted neither way
        elif _token_ok(request, self.app.api_key):
            self.last_api_ok = time.time()
        else:
            self.last_reject = time.time()
            _LOGGER.warning(
                "Request from %s with a wrong API key - Home Assistant probably still uses "
                "an old key, announcing the current one",
                request.remote,
            )
            self.reannounce("wrong API key")
        if not _token_ok(request, self.app.api_key):
            _LOGGER.debug("Rejected %s from %s (token)", request.path, request.remote)
            raise web.HTTPUnauthorized()
        return await handler(request)

    @web.middleware
    async def _ingress_middleware(
        self, request: web.Request, handler: Handler
    ) -> web.StreamResponse:
        if request.remote != INGRESS_PROXY:
            raise web.HTTPForbidden()
        return await handler(request)

    # --------------------------------------------------------------- handlers

    def _camera(self, request: web.Request):
        cam = self.app.cameras.get(request.match_info["camera"])
        if cam is None:
            raise web.HTTPNotFound()
        return cam

    async def index(self, request: web.Request) -> web.StreamResponse:
        # no-cache: after an update the browser must not keep showing the old UI
        if self._index is None:
            html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            self._index = html.replace("__ALCEDO_VERSION__", __version__).encode()
        resp = web.Response(
            body=self._index,
            content_type="text/html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
        resp.enable_compression()  # ~140 kB -> ~30 kB: faster through ingress / mobile
        return resp

    async def logo(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(WEB_DIR / "logo.png", headers={"Cache-Control": "max-age=86400"})

    # --------------------------------------------------------------- live / PTZ

    def _live_source(self, request: web.Request) -> tuple[Any, str, int]:
        cam = self._camera(request)
        # Ring too: someone asked for the live view (the grid never opens it by itself)
        url = cam.sub_url or cam.main_url
        if not url:
            raise web.HTTPNotFound(text="no stream")
        try:
            width = max(320, min(1920, int(request.query.get("width", 1280))))
        except ValueError:
            width = 1280
        return cam, url, width

    async def camera_live(self, request: web.Request) -> web.StreamResponse:
        """MJPEG live view (with the privacy masks that apply right now)."""
        cam, url, width = self._live_source(request)
        return await self.app.live.respond(
            request, url, lambda: self.app.active_masks(cam.id), width, steady=cam.type == "ring"
        )

    async def camera_live_ws(self, request: web.Request) -> web.StreamResponse:
        """Live view as WebSocket (one JPEG per message) - works through HA ingress."""
        cam, url, width = self._live_source(request)
        return await self.app.live.websocket(
            request, url, lambda: self.app.active_masks(cam.id), width, steady=cam.type == "ring"
        )

    async def ptz_info(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        controller = self.app.ptz.get(cam.id)
        if controller is None:
            return web.json_response({"supported": False})
        cached = self._ptz_caps.get(cam.id)
        if cached is None or time.time() - cached[0] > 300:
            try:
                caps = await controller.capabilities()
            except PtzError as err:
                return web.json_response({"supported": False, "error": str(err)})
            self._ptz_caps[cam.id] = (time.time(), caps)
        else:
            caps = cached[1]
        tracker = self.app.trackers.get(cam.id)
        if tracker is not None and controller is not None:
            await tracker.refresh()
        pos = tracker.position if tracker else None
        return web.json_response(
            {
                **caps,
                "position": None
                if pos is None
                else {
                    "pan": pos.pan,
                    "tilt": pos.tilt,
                    "zoom": pos.zoom,
                    "preset": pos.preset,
                    "away": pos.away,
                },
                "masks_active": [m.id for m in self.app.active_masks(cam.id)],
            }
        )

    async def ptz_command(self, request: web.Request) -> web.Response:
        """Body: {action: move|stop|zoom|goto, direction, speed, preset}."""
        cam = self._camera(request)
        controller = self.app.ptz.get(cam.id)
        if controller is None:
            raise web.HTTPConflict(text="camera has no PTZ")
        try:
            body = await request.json()
            action = body.get("action")
            if action == "move":
                await controller.move(str(body.get("direction")), int(body.get("speed", 32)))
            elif action == "stop":
                await controller.stop()
            elif action == "zoom":
                await controller.zoom_step("in" if body.get("direction") == "in" else "out")
            elif action == "goto":
                await controller.goto(str(body.get("preset")))
            else:
                raise web.HTTPBadRequest(text="unknown action")
        except PtzError as err:
            raise web.HTTPBadGateway(text=f"camera: {err}") from err
        except (ValueError, TypeError) as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        tracker = self.app.trackers.get(cam.id)
        if tracker is not None and action in ("stop", "goto"):
            task = asyncio.create_task(self._settle(tracker, 3 if action == "goto" else 1))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)
        return web.json_response({"ok": True})

    async def _settle(self, tracker: Any, delay: float) -> None:
        await asyncio.sleep(delay)  # wait until the camera stopped moving
        await tracker.refresh()
        pos = tracker.position
        if pos is not None and pos.preset is not None and not pos.away:
            # at a preset via Alcedo: (re)take the scene of the zones bound to it
            zones = [
                m.id
                for m in tracker.cam.masks
                if m.view and str(m.view.get("preset")) == str(pos.preset)
            ]
            take_scene(tracker.cam.id, zones, delay=2)

    # --------------------------------------------------------------- camera settings

    async def camera_settings(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        return web.json_response(
            {
                **self.app.settings.load()["cameras"].get(cam.id, {}),
                "ptz": cam.ptz,
                "mask_unknown": cam.mask_unknown,
                "mask_recordings": cam.mask_recordings,
                "wired": cam.wired,
                "masks": cam.public_dict()["masks"],
            }
        )

    async def camera_settings_update(self, request: web.Request) -> web.Response:
        """Body: any of ptz, masks, mask_unknown, mask_recordings, wired, sensors, own_motion
        (works for every camera)."""
        cam = self._camera(request)
        try:
            body = await request.json()
            saved = await asyncio.to_thread(self.app.settings.update_camera, cam.id, body)
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        if "masks" in body:
            # zones bound just now (or without a scene yet): the camera points
            # there - take their scene
            before = {m.id: m.view for m in cam.masks}
            fresh = [
                m["id"]
                for m in saved.get("masks", [])
                if m.get("view")
                and (before.get(m["id"]) != m["view"] or not has_scene(cam.id, m["id"]))
            ]
            take_scene(cam.id, fresh)
        _LOGGER.info("Camera %s settings changed: %s", cam.name, ", ".join(sorted(body)))
        self.app.request_reload()
        return web.json_response({"saved": saved, "restarting": True})

    # --------------------------------------------------------------- AI guide

    def _llm_from(self, body: dict[str, Any]) -> LlmConfig:
        cfg = self.app.cfg.llm
        return LlmConfig(
            enabled=True,
            provider=body.get("provider") or cfg.provider,
            url=str(body.get("url") or cfg.url).rstrip("/"),
            model=str(body.get("model") or cfg.model),
            language=body.get("language") or cfg.language,
            prompt=str(body.get("prompt") if body.get("prompt") is not None else cfg.prompt),
            frames=1,
            min_confidence=float(body.get("min_confidence", cfg.min_confidence)),
            timeout=180,  # the first answer loads the model into memory
        )

    async def ai_info(self, request: web.Request) -> web.Response:
        cfg = self.app.cfg.llm
        return web.json_response(
            {
                "enabled": cfg.enabled,
                "provider": cfg.provider,
                "url": cfg.url,
                "model": cfg.model,
                "language": cfg.language,
                "prompt": cfg.prompt,
                "frames": cfg.frames,
                "min_confidence": cfg.min_confidence,
                "reviews": self.app.reviewer.reviews,
                "last_error": self.app.reviewer.last_error,
                "recommended": list(RECOMMENDED),
            }
        )

    async def _body(self, request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError as err:
            raise web.HTTPBadRequest(text="JSON body required") from err
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="object required")
        return body

    @staticmethod
    def _url(value: Any) -> str:
        url = str(value or "").strip().rstrip("/")
        if url and "://" not in url:
            url = f"http://{url}"
        if url and not url.startswith(("http://", "https://")):
            raise web.HTTPBadRequest(text="url must start with http:// or https://")
        if url and url.count(":") == 1:  # no port given: Ollama default
            url = f"{url}:11434"
        return url

    async def ai_discover(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        extra = [self._url(body.get("url")), self.app.cfg.llm.url]
        return web.json_response(await discover(self.app.session, [u for u in extra if u]))

    async def ai_check(self, request: web.Request) -> web.Response:
        url = self._url((await self._body(request)).get("url"))
        if not url:
            raise web.HTTPBadRequest(text="url required")
        return web.json_response(await check_server(self.app.session, url))

    async def ai_pull(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        url, model = self._url(body.get("url")), str(body.get("model") or "").strip()
        if not url or not model:
            raise web.HTTPBadRequest(text="url and model required")
        return web.json_response(self.app.pulls.start(self.app.session, url, model))

    async def ai_pull_status(self, request: web.Request) -> web.Response:
        job = self.app.pulls.get(
            self._url(request.query.get("url")), request.query.get("model", "")
        )
        return web.json_response(job or {"state": "none"})

    async def ai_test(self, request: web.Request) -> web.Response:
        """Review a current picture of a camera with the given settings (nothing is saved)."""
        body = await self._body(request)
        cfg = self._llm_from({**body, "url": self._url(body.get("url"))})
        cam = self.app.cameras.get(str(body.get("camera") or ""))
        if cam is None:
            raise web.HTTPBadRequest(text="camera required")
        try:
            image = await self.app.snapshot(cam)
        except Exception as err:
            raise web.HTTPBadGateway(
                text=f"no picture from the camera ({type(err).__name__})"
            ) from err
        reviewer = LlmReviewer(self.app.session, cfg)
        verdict = await reviewer.review(cam.name, "test", [await scale_jpeg(image)])
        return web.json_response(
            {
                **verdict.as_dict(),
                "confirmed": reviewer.is_confirmed(verdict) and not verdict.error,
            }
        )

    async def cameras_order(self, request: web.Request) -> web.Response:
        """Body: {"order": [camera ids]} - display order (no restart needed)."""
        body = await self._body(request)
        try:
            order = await asyncio.to_thread(self.app.settings.set_order, body.get("order"))
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        self.app.order = order
        self.publish({"type": "camera_order", "order": order})
        return web.json_response({"order": order})

    async def latest_get(self, request: web.Request) -> web.Response:
        """What "Latest events" on the live page shows."""
        return web.json_response(await asyncio.to_thread(self.app.settings.latest))

    async def latest_update(self, request: web.Request) -> web.Response:
        """Body: any of alarms, reviewing, dismissed, as_captured (no restart needed)."""
        body = await self._body(request)
        try:
            latest = await asyncio.to_thread(self.app.settings.update_latest, body)
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        return web.json_response(latest)

    async def latest_events(self, request: web.Request) -> web.Response:
        """The events of the live page, chosen by these settings."""
        rules = await asyncio.to_thread(self.app.settings.latest)
        found = await self.app.store.recent(LATEST_SEARCH)
        shown = [e for e in found if in_latest(e, self.app.cameras.get(e["camera"]), rules)]
        return web.json_response(shown[:LATEST_COUNT])

    async def ai_builtin_status(self, request: web.Request) -> web.Response:
        """State of the built-in AI (companion app): installed, running, download progress."""
        return web.json_response(await self.app.builtin.status())

    async def ai_builtin_start(self, request: web.Request) -> web.Response:
        """Body: {"size": model key or "auto"} - install / configure / start the companion."""
        if not self.app.builtin.available:
            raise web.HTTPConflict(text="only available when Alcedo runs as a Home Assistant app")
        body = await self._body(request)
        return web.json_response(self.app.builtin.start(str(body.get("size") or "auto")))

    async def ai_builtin_uninstall(self, request: web.Request) -> web.Response:
        """Remove a model from Alcedo AI (frees its disk space)."""
        try:
            await self.app.builtin.uninstall(request.match_info["key"])
        except SupervisorError as err:
            raise web.HTTPConflict(text=str(err)) from err
        return web.json_response(await self.app.builtin.status())

    async def ai_save(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        if "url" in body:
            body["url"] = self._url(body["url"])
        try:
            saved = await asyncio.to_thread(self.app.settings.update_llm, body)
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        if self.app.app_options.editable:
            # also in the app options: the Configuration tab shows the same AI settings
            try:
                llm = {f"llm_{k}": v for k, v in saved.items() if f"llm_{k}" in EDITABLE}
                if not llm.get("llm_url"):
                    llm.pop("llm_url", None)  # the app schema needs a URL there
                changes = validate_changes(llm)
                await self.app.app_options.update(changes)
                # the app options are the one place now - no shadow copy that would
                # hide later changes in the Configuration tab
                await asyncio.to_thread(self.app.settings.clear_llm)
            except (ValueError, SupervisorError) as err:
                _LOGGER.warning("AI settings kept in the web UI only: %s", err)
        _LOGGER.info(
            "AI settings saved: %s %s at %s (%s)",
            saved.get("provider", ""),
            saved.get("model", ""),
            saved.get("url", ""),
            "on" if saved.get("enabled") else "off",
        )
        self.app.request_reload()
        return web.json_response({"saved": saved, "restarting": True})

    # --------------------------------------------------------------- app options

    async def camera_ring(self, request: web.Request) -> web.Response:
        """What ring-mqtt says about a Ring camera (snapshot age, mode, interval, power)."""
        cam = self._camera(request)
        if cam.type != "ring":
            raise web.HTTPNotFound(text="not a Ring camera")
        try:
            return web.json_response(await self.app.ha_cameras.status(cam))
        except LookupError as err:
            raise web.HTTPServiceUnavailable(text=str(err)) from err

    async def camera_check(self, request: web.Request) -> web.Response:
        """Open the camera's stream once and report ffmpeg's view (diagnosis button)."""
        cam = self._camera(request)
        url = cam.main_url
        if not url:
            raise web.HTTPNotFound(text="no stream address")
        result = await check_stream(url)
        _LOGGER.info(
            "Stream check %s: %s %s", cam.name, "ok" if result["ok"] else "failed", result["reason"]
        )
        if result["ok"]:
            # 15 s like the recorder: does the stream arrive completely?
            result["quality"] = await check_quality(url)
            _LOGGER.info("Stream quality %s: %s", cam.name, result["quality"])
        return web.json_response(
            {
                **result,
                "stream": cam.stream_id,
                "log": [redact(ln, self.app.cfg) for ln in result["log"]],
            }
        )

    async def config_get(self, request: web.Request) -> web.Response:
        """Storage, export and AI options - the same values as the Configuration tab."""
        options = await asyncio.to_thread(self.app.app_options.read)
        return web.json_response(
            {"options": public_options(options), "editable": self.app.app_options.editable}
        )

    async def config_update(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        try:
            changes = validate_changes(body.get("options", body))
            options = await self.app.app_options.update(changes)
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        except SupervisorError as err:
            raise web.HTTPConflict(text=str(err)) from err
        _LOGGER.info("App options changed in the web UI: %s", ", ".join(sorted(changes)))
        self.app.request_reload()
        return web.json_response({"options": public_options(options), "restarting": True})

    async def config_test_export(self, request: web.Request) -> web.Response:
        """Try the export targets - with the values in the form (not saved yet)."""
        body = await self._body(request)
        try:
            changes = validate_changes(body.get("options", body))
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        current = await asyncio.to_thread(self.app.app_options.read)
        cfg = parse_options({**current, **changes, "cameras": []}).export
        results = await Exporter(cfg).test()
        return web.json_response(
            {"results": results, "ok": all(v == "ok" for v in results.values())}
        )

    async def api_key(self, request: web.Request) -> web.Response:
        return web.json_response(
            {"api_key": self.app.api_key, "port": 8765, "host": self.app.hostname}
        )

    async def info(self, request: web.Request) -> web.Response:
        return web.json_response(await self.app.info())

    async def events(self, request: web.Request) -> web.Response:
        try:
            limit = max(1, min(500, int(request.query.get("limit", 50))))
        except ValueError:
            raise web.HTTPBadRequest() from None
        camera = request.query.get("camera")
        return web.json_response(await self.app.store.recent(limit, camera))

    async def _event(self, request: web.Request) -> dict[str, Any]:
        event = await self.app.store.get(request.match_info["event_id"])
        if event is None:
            raise web.HTTPNotFound()
        return event

    async def event(self, request: web.Request) -> web.Response:
        return web.json_response(await self._event(request))

    def _file(self, path: str | None, content_type: str) -> web.StreamResponse:
        if not path:
            raise web.HTTPNotFound()
        file = Path(path).resolve()
        storage = Path(self.app.cfg.storage_path).resolve()
        if storage not in file.parents or not file.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(file, headers={"Content-Type": content_type})

    async def _media(
        self, request: web.Request, event: dict[str, Any], path: str | None, content_type: str
    ) -> web.StreamResponse:
        """An event file: local - or from the export target when only kept there.

        ``?thumb=1`` (pictures): a small copy for the event cards, made once and kept.
        """
        if not path:
            raise web.HTTPNotFound()
        if request.query.get("thumb") == "1" and content_type == "image/jpeg":
            thumb = Path(f"{path}{THUMB_SUFFIX}")
            if not await asyncio.to_thread(thumb.is_file):
                with contextlib.suppress(web.HTTPNotFound):
                    self._file(path, content_type)  # in the storage and still local?
                    await Archive.thumb(path)
            if await asyncio.to_thread(thumb.is_file):
                resp = self._file(str(thumb), content_type)
                # an event picture never changes: the browser keeps it (cards appear at once)
                resp.headers["Cache-Control"] = "private, max-age=604800, immutable"
                return resp
        try:
            return self._file(path, content_type)
        except web.HTTPNotFound:
            if not event.get("archive") or self.app.archive is None:
                raise
        return await self.app.archive.respond(request, event, path)

    async def event_snapshot(self, request: web.Request) -> web.StreamResponse:
        event = await self._event(request)
        path = event.get("snapshot_path")
        if not path and event.get("images"):
            path = event["images"][0]  # imported alarms: the first picture
        return await self._media(request, event, path, "image/jpeg")

    async def event_clip(self, request: web.Request) -> web.StreamResponse:
        event = await self._event(request)
        return await self._media(request, event, event.get("clip_path"), "video/mp4")

    # --------------------------------------------------------------- archive

    async def archive_integration(self, request: web.Request) -> web.Response:
        """The integration tells what it uploads to pCloud: {pcloud: off|confirmed|all}."""
        body = await request.json()
        if self.app.archive is not None:
            links = body.get("pcloud_links")
            status = body.get("pcloud_status")
            self.app.archive.set_pcloud_mode(
                str(body.get("pcloud", "off")),
                None if links is None else bool(links),
                status if isinstance(status, dict) else None,
            )
        return web.json_response({"ok": True})

    async def archive_uploaded(self, request: web.Request) -> web.Response:
        """The integration uploaded an alarm: {target: "pcloud", paths: [...]}."""
        body = await request.json()
        paths = [str(p) for p in body.get("paths") or [] if isinstance(p, str)]
        target = str(body.get("target") or "pcloud")
        if target != "pcloud" or not paths or self.app.archive is None:
            raise web.HTTPBadRequest(text="target pcloud and paths required")
        event = await self.app.archive.uploaded(request.match_info["event_id"], target, paths)
        if event is None:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "pruned": bool(event.get("pruned"))})

    async def archive_reply(self, request: web.Request) -> web.Response:
        """The integration answers a question (pCloud link / listing)."""
        return web.json_response({"ok": archive_answer(await request.json())})

    async def archive_status(self, request: web.Request) -> web.Response:
        arch = self.app.archive
        status = arch.pcloud_status
        sync = (status or {}).get("sync")
        return web.json_response(
            {
                "delete_local": arch.delete_local,
                "retention_days": self.app.cfg.retention_days,
                "pcloud": arch.pcloud_mode,
                "pcloud_status": status,
                "pcloud_counts": await self.app.store.pcloud_counts(),
                "storage_path": self.app.cfg.storage_path,
                # pCloud Sync folders that take Alcedo's files as well (a second upload)
                "pcloud_watch": watched_storage(self.app.cfg.storage_path, sync)
                if isinstance(sync, dict)
                else [],
                "targets": arch.app_targets(),
                "last_import": arch.last_import,
                "last_import_error": arch.last_import_error,
                "imported": arch.imported,
            }
        )

    async def archive_import(self, request: web.Request) -> web.Response:
        """Look for older alarms at the export targets now (web UI button)."""
        added = await self.app.archive.import_older()
        return web.json_response({"added": added, "error": self.app.archive.last_import_error})

    async def event_image(self, request: web.Request) -> web.StreamResponse:
        """Picture *index* (1..n) of the alarm's picture series."""
        event = await self._event(request)
        images = event.get("images") or []
        try:
            index = int(request.match_info["index"])
        except ValueError:
            raise web.HTTPNotFound() from None
        if not 1 <= index <= len(images):
            raise web.HTTPNotFound()
        return await self._media(request, event, images[index - 1], "image/jpeg")

    async def camera_snapshot(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        # raw=1: without privacy masks - only in the web UI (mask editor, admins)
        raw = request.path.startswith("/ui/") and request.query.get("raw") == "1"
        try:
            data = await self.app.snapshot(cam, masked=not raw)
            if not raw and request.query.get("width", "").isdigit():
                # dashboard tiles: a smaller copy loads much faster (through ingress, too)
                data = await self.app.scaled(cam.id, data, int(request.query["width"]))
        except Exception as err:
            raise web.HTTPServiceUnavailable(text=str(err) or type(err).__name__) from err
        return web.Response(
            body=data, content_type="image/jpeg", headers={"Cache-Control": "no-store"}
        )

    async def timeline(self, request: web.Request) -> web.Response:
        q = request.query
        try:
            start = float(q["start"]) if "start" in q else None
            end = float(q["end"]) if "end" in q else None
            return web.json_response(await self.app.timeline(q.get("day"), start, end))
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err

    async def timelapse_start(self, request: web.Request) -> web.Response:
        """Body: {hours | start+end, cameras?, only_confirmed?, mode?, speed?}."""
        try:
            body = await request.json()
            now = time.time()
            if "start" in body:
                start, end = float(body["start"]), float(body.get("end", now))
            else:
                hours = max(1.0, min(24 * 31, float(body.get("hours", 24))))
                # round to 5 minutes so repeated requests hit the cache
                end = now - now % 300
                start = end - hours * 3600
            cameras = body.get("cameras") or None
            job = await self.app.timelapse.request(
                start,
                end,
                cameras,
                bool(body.get("only_confirmed", True)),
                str(body.get("mode", "clips")),
                int(body.get("speed", 4)),
            )
        except (ValueError, TypeError) as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        return web.json_response(job)

    async def timelapse_status(self, request: web.Request) -> web.Response:
        job = self.app.timelapse.jobs.get(request.match_info["job"])
        if job is None:
            raise web.HTTPNotFound()
        return web.json_response(job)

    async def timelapse_video(self, request: web.Request) -> web.StreamResponse:
        job = self.app.timelapse.jobs.get(request.match_info["job"])
        if job is None or job["state"] != "done":
            raise web.HTTPNotFound()
        return self._file(job["path"], "video/mp4")

    async def recording(self, request: web.Request) -> web.StreamResponse:
        cam = self._camera(request)
        try:
            start = float(request.query["start"])
            duration = int(request.query.get("duration", 60))
        except (KeyError, ValueError):
            raise web.HTTPBadRequest() from None
        try:
            clip = await self.app.recording_clip(cam, start, duration)
        except FileNotFoundError as err:
            raise web.HTTPNotFound(text=str(err)) from err
        return web.FileResponse(clip, headers={"Content-Type": "video/mp4"})

    async def camera_stream(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        if cam.masks:
            # the raw stream would show what the privacy masks hide
            raise web.HTTPConflict(text="camera has privacy masks: use live.mjpeg")
        return web.json_response({"main": cam.main_url, "sub": cam.sub_url})

    async def cameras_list(self, request: web.Request) -> web.Response:
        return web.json_response([c.public_dict() for c in self.app.sorted_cameras()])

    async def cameras_add(self, request: web.Request) -> web.Response:
        """Body: {"cameras": [{name, type, host, ..., ha_entity}]} (from Home Assistant).

        The cameras are stored in /data/cameras.json and the camera workers are
        restarted a second after the reply.
        """
        try:
            body = await request.json()
            raws = body.get("cameras") if isinstance(body, dict) else None
            if not isinstance(raws, list) or not raws:
                raise ValueError("cameras: list required")
            taken = {c.name for c in self.app.cfg.cameras if c.source == "config"}
            raws = await self._reolink_schemes(raws)
            added = await asyncio.to_thread(self.app.managed.add, raws, taken)
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        names = [c["name"] for c in added]
        if added:
            _LOGGER.info("Cameras added from Home Assistant: %s", ", ".join(names))
            self.app.request_reload()
        return web.json_response({"added": names, "restarting": bool(added)})

    async def _reolink_schemes(self, raws: list[Any]) -> list[Any]:
        """Reolink without "use_https" (Home Assistant hands over the stream only): ask it."""

        async def one(raw: Any) -> Any:
            if not (
                isinstance(raw, dict)
                and raw.get("type") == "reolink"
                and "use_https" not in raw
                and raw.get("host")
            ):
                return raw
            try:
                https = await asyncio.wait_for(
                    reolink_https(
                        self.app.session,
                        str(raw["host"]),
                        str(raw.get("username") or ""),
                        str(raw.get("password") or ""),
                    ),
                    20,
                )
            except TimeoutError:
                https = None
            return raw if https is None else {**raw, "use_https": https}

        return list(await asyncio.gather(*(one(r) for r in raws)))

    async def cameras_probe(self, request: web.Request) -> web.Response:
        """Body: {address, username, password} -> what camera this is (setup guide).

        Only one probe runs at a time; it contacts nothing but the given host.
        """
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("object required")
            address = str(body.get("address") or "")
            username = str(body.get("username") or "")
            password = str(body.get("password") or "")
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        async with self._probe_lock:
            try:
                result = await probe_camera(self.app.session, address, username, password)
            except ProbeError as err:
                raise web.HTTPBadRequest(text=str(err)) from err
        return web.json_response(result)

    # --------------------------------------------------------------- cameras from HA

    async def ha_sensors_update(self, request: web.Request) -> web.Response:
        """The integration: sensors that can start alarms, and which ones do now.

        Body: {sensors: [{entity_id, name, device, integration, kind}],
        links: {entity_id: [camera id, label]}}.
        """
        body = await request.json()
        sensors = [
            {
                k: str(s.get(k) or "")[:200]
                for k in ("entity_id", "name", "device", "integration", "kind")
            }
            for s in body.get("sensors") or []
            if isinstance(s, dict) and s.get("entity_id")
        ][:2000]
        links = {
            str(e): [str(v[0]), str(v[1])]
            for e, v in (body.get("links") or {}).items()
            if isinstance(v, list) and len(v) == 2
        }
        self.app.ha_sensors = {"sensors": sensors, "links": links, "updated": time.time()}
        return web.json_response({"ok": True})

    async def ha_sensors_list(self, request: web.Request) -> web.Response:
        """For the web UI: sensors to link, and the links in use (automatic ones too)."""
        return web.json_response(
            getattr(self.app, "ha_sensors", None) or {"sensors": [], "links": {}, "updated": None}
        )

    async def offers_update(self, request: web.Request) -> web.Response:
        """Body: {"cameras": [{key, name, origin, address, camera}]} - from the integration."""
        body = await self._body(request)
        try:
            count = self.app.offers.replace(body.get("cameras"))
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        _LOGGER.debug("Home Assistant offers %d camera(s)", count)
        return web.json_response({"stored": count})

    async def offers_list(self, request: web.Request) -> web.Response:
        """Cameras in Home Assistant that Alcedo does not record yet (scan=1: ask again)."""
        connected = bool(self._sockets)
        if request.query.get("scan") == "1" and connected and self.app.offers.should_request_scan():
            self.publish({"type": "scan_request"})
        status = self.connection_status()
        if status != "connected" and request.query.get("scan") == "1":
            self.reannounce("web UI is waiting for Home Assistant")
        return web.json_response(
            {
                "connected": connected,
                "status": status,
                "last_contact": self.last_api_ok or None,
                "updated": self.app.offers.updated,
                "cameras": self.app.offers.public(self.app.settings.load()["hidden_offers"]),
            }
        )

    async def offers_hide(self, request: web.Request) -> web.Response:
        """Body: {"keys": [...], "hidden": true|false} - suggestions the user does not want."""
        body = await self._body(request)
        keys = body.get("keys")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise web.HTTPBadRequest(text="keys: list of strings required")
        hidden = await asyncio.to_thread(
            self.app.settings.set_offers_hidden, keys, bool(body.get("hidden", True))
        )
        return web.json_response({"hidden": hidden})

    async def offers_add(self, request: web.Request) -> web.Response:
        """Body: {"keys": [...], "settings": {capture, record, detect, objects, ...}}."""
        body = await self._body(request)
        keys = body.get("keys")
        if not isinstance(keys, list) or not keys:
            raise web.HTTPBadRequest(text="keys: list required")
        settings = body.get("settings") if isinstance(body.get("settings"), dict) else {}
        allowed = ("capture", "record", "detect", "objects", "motion_sensitivity")
        ready, from_ha = self.app.offers.take([str(k) for k in keys])
        requested = []
        if from_ha:
            if not self._sockets:
                raise web.HTTPConflict(
                    text="Home Assistant is not connected - open Alcedo once in Home Assistant"
                )
            # the integration reads the camera's stream (with login) only now and adds it
            self.publish(
                {
                    "type": "offer_add",
                    "keys": [o["key"] for o in from_ha],
                    "settings": {
                        k: v for k, v in settings.items() if k in allowed and v is not None
                    },
                }
            )
            requested = [o["name"] for o in from_ha]
            _LOGGER.info("Asked Home Assistant to hand over: %s", ", ".join(requested))
        cams = []
        for cam in ready:
            # Ring keeps on-demand recording and alarms from Home Assistant (battery)
            keep = ("record", "detect") if cam.get("type") == "ring" else ()
            cams.append(
                {
                    **cam,
                    **{
                        k: v
                        for k, v in settings.items()
                        if k in allowed and k not in keep and v is not None
                    },
                }
            )
        if not cams and not requested:
            raise web.HTTPNotFound(text="these cameras are no longer offered - search again")
        added: list[dict[str, Any]] = []
        if cams:
            try:
                taken = {c.name for c in self.app.cfg.cameras if c.source == "config"}
                added = await asyncio.to_thread(self.app.managed.add, cams, taken)
            except ValueError as err:
                raise web.HTTPBadRequest(text=str(err)) from err
        names = [c["name"] for c in added]
        if added:
            _LOGGER.info("Cameras taken over from Home Assistant: %s", ", ".join(names))
            self.app.request_reload()
        return web.json_response(
            {"added": names, "requested": requested, "restarting": bool(added or requested)}
        )

    async def camera_update(self, request: web.Request) -> web.Response:
        """Body: any of record, capture, detect, objects, motion_sensitivity."""
        cam = self._camera(request)
        if cam.source != "ha":
            raise web.HTTPConflict(
                text="This camera is configured in the app options; change it there."
            )
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("object required")
            updated = await asyncio.to_thread(self.app.managed.update, cam.name, body)
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        if updated is None:
            raise web.HTTPNotFound()
        _LOGGER.info("Camera %s changed: %s", cam.name, ", ".join(sorted(body)))
        self.app.request_reload()
        return web.json_response({"updated": cam.id, "restarting": True})

    async def camera_remove(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        if cam.source != "ha":
            # camera from the app options: remove it there; if Alcedo may not
            # change its options, it just stops using the camera
            try:
                if not self.app.app_options.editable:
                    raise SupervisorError("no access to the Supervisor")
                await self.app.app_options.remove_camera(cam.name)
            except SupervisorError as err:
                _LOGGER.info("%s stays in the app options (%s) - hidden instead", cam.name, err)
                await asyncio.to_thread(self.app.settings.hide_option_camera, cam.name)
        else:
            await asyncio.to_thread(self.app.managed.remove, cam.name)
        _LOGGER.info("Camera %s removed", cam.name)
        self.app.request_reload()
        return web.json_response({"removed": cam.id, "restarting": True})

    async def camera_detection(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        body = await request.json()
        enabled = bool(body.get("enabled", True))
        if enabled:
            self.app.events.paused.discard(cam.id)
        else:
            self.app.events.paused.add(cam.id)
        _LOGGER.info("Detection for %s %s", cam.name, "enabled" if enabled else "paused")
        self.publish({"type": "camera_update", "camera": cam.id, "detection": enabled})
        return web.json_response({"camera": cam.id, "detection": enabled})

    async def hook_instar(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        label = instar_label(request.query.get("active"))
        _LOGGER.debug("Instar alarm hook %s active=%s", cam.name, request.query.get("active"))
        if label in cam.objects or label in ("motion", "alarm", "alarm_input", "audio"):
            await self.app.events.trigger(cam.id, "camera", label)
        return web.Response(text="OK")

    async def hook_generic(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        label = request.query.get("label", "motion")[:32]
        await self.app.events.trigger(cam.id, "webhook", label)
        return web.Response(text="OK")

    async def websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self._sockets.add(ws)
        await ws.send_str(json.dumps({"type": "hello", "info": await self.app.info()}))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._sockets.discard(ws)
        return ws
