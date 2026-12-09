"""Pan / tilt / zoom control and orientation tracking.

* **Reolink** - documented HTTP API: ``PtzCtrl`` (move, stop, zoom, presets),
  ``GetPtzPreset``, ``GetPtzCurPos`` (pan / tilt position) and
  ``GetZoomFocus``. The position is polled, so Alcedo also notices when the
  camera is moved in the Reolink app or by auto tracking.
* **INSTAR** - CGI ``ptzctrl.cgi`` and ``param.cgi?cmd=preset``. INSTAR cameras
  do not report their position; Alcedo only knows it after moving to a
  preset itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time
from typing import Any

import aiohttp

from .config import CameraConfig
from .masks import Mask, Position, active_masks
from .sources import _NO_VERIFY

_LOGGER = logging.getLogger(__name__)
TIMEOUT = aiohttp.ClientTimeout(total=5)
DIRECTIONS = {
    "left": "Left",
    "right": "Right",
    "up": "Up",
    "down": "Down",
    "up_left": "LeftUp",
    "up_right": "RightUp",
    "down_left": "LeftDown",
    "down_right": "RightDown",
}
INSTAR_PRESETS = 8


class PtzError(Exception):
    """The camera rejected or did not answer a PTZ command."""


def parse_reolink_presets(data: Any) -> list[dict[str, str]]:
    """Enabled presets from a GetPtzPreset reply."""
    try:
        presets = data[0]["value"]["PtzPreset"]
    except (KeyError, IndexError, TypeError):
        return []
    return [
        {"id": str(p.get("id")), "name": str(p.get("name") or f"Position {p.get('id')}")}
        for p in presets
        if isinstance(p, dict) and p.get("enable")
    ]


def parse_reolink_position(data: Any) -> tuple[float | None, float | None, float | None]:
    """(pan, tilt, zoom) from a GetPtzCurPos (+ GetZoomFocus) reply."""
    pan = tilt = zoom = None
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict) or item.get("code") != 0:
            continue
        value = item.get("value") or {}
        if item.get("cmd") == "GetPtzCurPos":
            pos = value.get("PtzCurPos") or {}
            pan = float(pos["Ppos"]) if "Ppos" in pos else None
            tilt = float(pos["Tpos"]) if "Tpos" in pos else None
        elif item.get("cmd") == "GetZoomFocus":
            z = (value.get("ZoomFocus") or {}).get("zoom") or {}
            zoom = float(z["pos"]) if "pos" in z else None
    return pan, tilt, zoom


class PtzController:
    """Base class: one camera."""

    zoom = False

    def __init__(self, session: aiohttp.ClientSession, cam: CameraConfig) -> None:
        self._session = session
        self.cam = cam
        self.last_preset: str | None = None
        self.moved = False  # turned by hand via Alcedo since the last preset

    def _turned(self) -> None:
        self.last_preset, self.moved = None, True

    def _at_preset(self, preset: str) -> None:
        self.last_preset, self.moved = str(preset), False

    async def capabilities(self) -> dict[str, Any]:
        raise NotImplementedError

    async def move(self, direction: str, speed: int) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        raise NotImplementedError

    async def zoom_step(self, direction: str) -> None:
        raise PtzError("zoom not supported")

    async def goto(self, preset: str) -> None:
        raise NotImplementedError

    async def position(self) -> Position:
        return Position(preset=self.last_preset, away=self.moved)


class ReolinkPtz(PtzController):
    async def _call(self, cmds: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cam = self.cam
        try:
            async with self._session.post(
                f"{cam.http_base}/cgi-bin/api.cgi",
                params={"cmd": cmds[0]["cmd"], "user": cam.username, "password": cam.password},
                json=cmds,
                ssl=_NO_VERIFY if cam.use_https else None,
                timeout=TIMEOUT,
            ) as resp:
                data = await resp.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise PtzError(type(err).__name__) from err
        if not isinstance(data, list):
            raise PtzError("unexpected answer")
        return data

    async def _ctrl(self, op: str, **extra: Any) -> None:
        reply = await self._call(
            [
                {
                    "cmd": "PtzCtrl",
                    "action": 0,
                    "param": {"channel": self.cam.channel, "op": op, **extra},
                }
            ]
        )
        if reply[0].get("code") != 0:
            raise PtzError(str((reply[0].get("error") or {}).get("detail") or "rejected"))

    async def capabilities(self) -> dict[str, Any]:
        ch = {"channel": self.cam.channel}
        presets_reply = await self._call([{"cmd": "GetPtzPreset", "action": 0, "param": ch}])
        presets = parse_reolink_presets(presets_reply)
        pos_reply = await self._call(
            [
                {"cmd": "GetPtzCurPos", "action": 0, "param": {"PtzCurPos": ch}},
                {"cmd": "GetZoomFocus", "action": 0, "param": ch},
            ]
        )
        pan, _tilt, zoom = parse_reolink_position(pos_reply)
        self.zoom = zoom is not None
        supported = pan is not None or bool(presets)
        return {"supported": supported, "presets": presets, "zoom": self.zoom}

    async def move(self, direction: str, speed: int) -> None:
        if direction not in DIRECTIONS:
            raise PtzError("unknown direction")
        self._turned()
        await self._ctrl(DIRECTIONS[direction], speed=max(1, min(64, speed)))

    async def stop(self) -> None:
        await self._ctrl("Stop")

    async def zoom_step(self, direction: str) -> None:
        await self._ctrl("ZoomInc" if direction == "in" else "ZoomDec", speed=32)

    async def goto(self, preset: str) -> None:
        await self._ctrl("ToPos", id=int(preset), speed=32)
        self._at_preset(preset)

    async def position(self) -> Position:
        ch = {"channel": self.cam.channel}
        reply = await self._call(
            [
                {"cmd": "GetPtzCurPos", "action": 0, "param": {"PtzCurPos": ch}},
                {"cmd": "GetZoomFocus", "action": 0, "param": ch},
            ]
        )
        pan, tilt, zoom = parse_reolink_position(reply)
        return Position(pan=pan, tilt=tilt, zoom=zoom, preset=self.last_preset, away=self.moved)


class InstarPtz(PtzController):
    async def _get(self, path: str, params: dict[str, str]) -> None:
        cam = self.cam
        auth = aiohttp.BasicAuth(cam.username, cam.password) if cam.username else None
        try:
            async with self._session.get(
                f"{cam.http_base}/{path}",
                params=params,
                auth=auth,
                ssl=_NO_VERIFY if cam.use_https else None,
                timeout=TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    raise PtzError(f"HTTP {resp.status}")
                await resp.read()
        except (TimeoutError, aiohttp.ClientError) as err:
            raise PtzError(type(err).__name__) from err

    async def capabilities(self) -> dict[str, Any]:
        presets = [{"id": str(i), "name": f"Position {i + 1}"} for i in range(INSTAR_PRESETS)]
        return {"supported": True, "presets": presets, "zoom": False}

    async def move(self, direction: str, speed: int) -> None:
        act = direction.split("_")[0] if direction in DIRECTIONS else None
        if act is None:
            raise PtzError("unknown direction")
        self._turned()
        await self._get(
            "ptzctrl.cgi", {"-step": "0", "-act": act, "-speed": str(max(1, min(63, speed)))}
        )

    async def stop(self) -> None:
        await self._get("ptzctrl.cgi", {"-step": "0", "-act": "stop"})

    async def goto(self, preset: str) -> None:
        await self._get("param.cgi", {"cmd": "preset", "-act": "goto", "-number": str(int(preset))})
        self._at_preset(preset)


def controller_for(
    session: aiohttp.ClientSession, cam: CameraConfig, mode: str
) -> PtzController | None:
    """PTZ controller of a camera, or None.

    ``mode``: "auto" (Reolink: detect, INSTAR: off), "on" or "off".
    """
    if mode == "off" or not cam.host:
        return None
    if cam.type == "reolink":
        return ReolinkPtz(session, cam)
    if cam.type == "instar" and mode == "on":
        return InstarPtz(session, cam)
    return None


class OrientationTracker:
    """Knows where a camera points and which masks apply right now.

    ``on_change(cam_id, masks)`` is called whenever the set of active masks
    changes (the recorder, motion detection and live view then switch).
    """

    def __init__(
        self,
        cam: CameraConfig,
        controller: PtzController | None,
        on_change: Callable[[str, tuple[Mask, ...]], None],
        interval: float = 3.0,
    ) -> None:
        self.cam = cam
        self.controller = controller
        self._on_change = on_change
        self._interval = interval
        self.position: Position | None = None
        self.scene: dict[str, bool] = {}  # zone id -> camera looks at its scene
        self.updated = 0.0
        self.active: tuple[Mask, ...] = active_masks(cam.masks, None, cam.mask_unknown)
        self._task: asyncio.Task | None = None
        self._failing = False

    @property
    def needs_polling(self) -> bool:
        return self.controller is not None and any(m.view for m in self.cam.masks)

    def start(self) -> None:
        if self.needs_polling:
            self._task = asyncio.create_task(self._run(), name=f"orientation-{self.cam.id}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def refresh(self) -> None:
        """Ask the camera once (also used right after a PTZ command)."""
        if self.controller is None:
            return
        try:
            pos = await self.controller.position()
            self._failing = False
        except PtzError as err:
            if not self._failing:  # once, not every 3 s
                _LOGGER.warning(
                    "Camera %s does not report where it points (%s) - privacy zones bound to "
                    "an orientation follow the presets Alcedo moves to",
                    self.cam.name,
                    err,
                )
                self._failing = True
            pos = Position(preset=self.controller.last_preset, away=self.controller.moved)
        self.set_position(pos)

    def set_scene(self, scene: dict[str, bool]) -> None:
        """From the picture: which bound zones' scenes the camera looks at."""
        self.scene = scene
        self._apply()

    def set_position(self, pos: Position | None) -> None:
        self.position = pos
        self.updated = time.time()
        self._apply()

    def _apply(self) -> None:
        active = active_masks(self.cam.masks, self.position, self.cam.mask_unknown, self.scene)
        if {m.id for m in active} != {m.id for m in self.active}:
            _LOGGER.info(
                "Camera %s: privacy masks now %s",
                self.cam.name,
                ", ".join(m.name for m in active) or "off",
            )
            self.active = active
            self._on_change(self.cam.id, active)

    async def _run(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(self._interval)
