"""Pictures Home Assistant already has - Ring snapshots from ring-mqtt.

Grabbing a frame from a Ring stream starts a Ring live session each time: it
takes seconds and Ring's own motion detection pauses while the stream is open.
ring-mqtt publishes snapshots of every Ring camera as a camera entity instead
(on wired cameras as often as every 10 seconds). Alcedo shows those and only
opens the stream for the live view and during events.

The snapshot entity is found through Home Assistant's template API: the
device Alcedo knows from the takeover ("ring:<device id>"), or else the
ring-mqtt info sensor whose ``stream_Source`` is the camera's stream.
"""

from __future__ import annotations

import contextlib
from datetime import datetime
import json
import logging
import time
from typing import TYPE_CHECKING, Any

import aiohttp

from .supervisor import supervisor_token

if TYPE_CHECKING:
    from .config import CameraConfig

_LOGGER = logging.getLogger(__name__)
CORE = "http://supervisor/core/api"
FOUND_FOR = 600  # s: a found entity is reused this long
RETUNE = 600  # s: ring-mqtt's snapshot settings are checked again after this
# ring-mqtt info attributes worth showing (no addresses, no tokens)
INFO_KEYS = (
    "batteryLevel",
    "batteryLife",
    "batteryLife2",
    "wirelessNetwork",
    "wirelessSignal",
    "firmwareStatus",
    "lastUpdate",
)
MISSING_FOR = 120  # s: ask again after this when nothing was found

TEMPLATE = """
{%- set ns = namespace(dev=device or none) -%}
{%- if not ns.dev and url -%}
  {%- for s in states.sensor if s.attributes.get('stream_Source') == url -%}
    {%- set ns.dev = device_id(s.entity_id) -%}
  {%- endfor -%}
{%- endif -%}
{%- set ents = device_entities(ns.dev) if ns.dev else [] -%}
{{ {'cameras': ents | select('match', 'camera\\\\.') | list,
    'modes': ents | select('match', 'select\\\\..*snapshot_mode') | list,
    'intervals': ents | select('match', 'number\\\\..*snapshot_interval') | list,
    'battery': ents | select('match', 'sensor\\\\..*battery') | list | count > 0,
    'batteries': ents | select('match', 'sensor\\\\..*battery') | list,
    'info': ents | select('match', 'sensor\\\\..*_info$') | list,
    'known': ns.dev is not none} | tojson }}
"""


def parse_time(value: Any) -> float | None:
    """ring-mqtt's snapshot timestamp: seconds, milliseconds or an ISO time."""
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        ts = float(value)
        return ts / 1000 if ts > 1e12 else ts
    if isinstance(value, str) and value:
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    return None


def pick_snapshot_entity(entities: list[str]) -> str | None:
    """ring-mqtt's snapshot camera ("camera.front_door_snapshot") or the only camera."""
    cameras = [e for e in entities if e.startswith("camera.")]
    snapshot = [e for e in cameras if "snapshot" in e]
    return (snapshot or cameras or [None])[0]


class HaCameras:
    """Reads camera pictures from Home Assistant (needs ``homeassistant_api``)."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._entities: dict[str, tuple[float, str | None]] = {}
        self._battery: dict[str, bool | None] = {}  # None: device unknown
        self._controls: dict[str, tuple[list[str], list[str]]] = {}  # ring-mqtt snapshot settings
        self._more: dict[str, dict[str, list[str]]] = {}  # info / battery sensors
        self._tuned: dict[str, float] = {}  # camera id -> when the settings were checked

    def _headers(self) -> dict[str, str]:
        token = supervisor_token()
        if not token:
            raise LookupError("no access to Home Assistant")
        return {"Authorization": f"Bearer {token}"}

    async def entity(self, cam: CameraConfig) -> str | None:
        found = self._entities.get(cam.id)
        if found is not None and time.time() - found[0] < (FOUND_FOR if found[1] else MISSING_FOR):
            return found[1]
        device = cam.ha_entity.removeprefix("ring:") if cam.ha_entity.startswith("ring:") else ""
        try:
            async with self._session.post(
                f"{CORE}/template",
                json={"template": TEMPLATE, "variables": {"device": device, "url": cam.main_url}},
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                text = await resp.text()
                ok = resp.status == 200
            found = json.loads(text) if ok else {}
            if isinstance(found, list):  # older template result
                found = {"cameras": found}
            entity = pick_snapshot_entity(found.get("cameras") or [])
            self._battery[cam.id] = bool(found.get("battery")) if found.get("known") else None
            self._controls[cam.id] = (found.get("modes") or [], found.get("intervals") or [])
            self._more[cam.id] = {
                "info": found.get("info") or [],
                "batteries": found.get("batteries") or [],
            }
        except (TimeoutError, aiohttp.ClientError, ValueError, TypeError, AttributeError):
            entity = None
        if entity != (found[1] if found else None):
            _LOGGER.info("Camera %s: pictures from %s", cam.name, entity or "the stream")
        self._entities[cam.id] = (time.time(), entity)
        return entity

    async def on_battery(self, cam: CameraConfig) -> bool | None:
        """Runs on battery? The camera setting "wired" first, else ring-mqtt (None: unknown).

        ring-mqtt creates a battery sensor only for cameras with a battery.
        """
        if cam.wired is not None:
            return not cam.wired
        await self.entity(cam)
        return self._battery.get(cam.id)

    async def status(self, cam: CameraConfig) -> dict[str, Any]:
        """What ring-mqtt says about the camera (Check stream, web UI)."""
        entity = await self.entity(cam)
        out: dict[str, Any] = {
            "snapshot_entity": entity,
            "battery": await self.on_battery(cam),
            "wired_setting": cam.wired,
        }
        if entity:
            with contextlib.suppress(LookupError, TimeoutError, aiohttp.ClientError):
                attrs = (await self._state(entity)).get("attributes", {})
                out["snapshot_time"] = parse_time(attrs.get("timestamp"))
                out["snapshot_type"] = attrs.get("type")
        modes, intervals = self._controls.get(cam.id, ([], []))
        more = self._more.get(cam.id, {})
        for key, entities in (
            ("mode", modes),
            ("interval", intervals),
            ("battery_level", more.get("batteries", [])),
        ):
            if entities:
                with contextlib.suppress(LookupError, TimeoutError, aiohttp.ClientError):
                    state = await self._state(entities[0])
                    out[key] = state.get("state")
                    if key == "mode":
                        out["mode_options"] = state.get("attributes", {}).get("options")
                    if key == "interval":
                        out["interval_min"] = state.get("attributes", {}).get("min")
        if more.get("info"):
            with contextlib.suppress(LookupError, TimeoutError, aiohttp.ClientError):
                attrs = (await self._state(more["info"][0])).get("attributes", {})
                out["info"] = {k: attrs[k] for k in INFO_KEYS if k in attrs}
        return out

    async def snapshot_every(self, cam: CameraConfig, seconds: int = 10) -> None:
        """Let ring-mqtt take a snapshot every *seconds* (once per start, mains power only).

        ring-mqtt takes these through Ring's cloud - the camera's stream stays
        closed, so Ring's own motion detection keeps working. Battery cameras
        are left alone (it would drain them).
        """
        if time.time() - self._tuned.get(cam.id, 0) < RETUNE:
            return
        if await self.on_battery(cam) is not False:
            return
        # checked again now and then: a ring-mqtt restart or the Ring app may reset it
        self._tuned[cam.id] = time.time()
        modes, intervals = self._controls.get(cam.id, ([], []))
        try:
            for entity in modes:
                state = await self._state(entity)
                options = state.get("attributes", {}).get("options") or []
                wanted = next((o for o in ("All", "Interval") if o in options), None)
                if wanted and state.get("state") not in ("All", "Interval"):
                    await self._service(
                        "select", "select_option", {"entity_id": entity, "option": wanted}
                    )
                    _LOGGER.info("Camera %s: ring-mqtt snapshot mode set to %s", cam.name, wanted)
            for entity in intervals:
                state = await self._state(entity)
                low = float(state.get("attributes", {}).get("min") or seconds)
                value = max(seconds, int(low))
                if str(state.get("state")) not in (str(value), f"{value}.0"):
                    await self._service(
                        "number", "set_value", {"entity_id": entity, "value": value}
                    )
                    _LOGGER.info("Camera %s: ring-mqtt snapshot every %d s", cam.name, value)
        except (TimeoutError, aiohttp.ClientError, ValueError, LookupError) as err:
            _LOGGER.warning("Camera %s: ring-mqtt snapshot interval not set: %s", cam.name, err)

    async def _state(self, entity: str) -> dict:
        async with self._session.get(
            f"{CORE}/states/{entity}",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                raise LookupError(f"{entity}: status {resp.status}")
            return await resp.json()

    async def _service(self, domain: str, service: str, data: dict) -> None:
        async with self._session.post(
            f"{CORE}/services/{domain}/{service}",
            json=data,
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status >= 400:
                raise LookupError(f"{domain}.{service}: status {resp.status}")

    async def snapshot_time(self, cam: CameraConfig) -> float | None:
        """When ring-mqtt took its current snapshot (its "timestamp" attribute)."""
        entity = await self.entity(cam)
        if entity is None:
            return None
        try:
            attrs = (await self._state(entity)).get("attributes", {})
        except (LookupError, TimeoutError, aiohttp.ClientError):
            return None
        return parse_time(attrs.get("timestamp"))

    async def image(self, cam: CameraConfig) -> bytes:
        """Current snapshot of the camera in Home Assistant (LookupError if there is none)."""
        entity = await self.entity(cam)
        if entity is None:
            raise LookupError("no snapshot entity in Home Assistant")
        async with self._session.get(
            f"{CORE}/camera_proxy/{entity}",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            data = await resp.read()
            if resp.status != 200 or data[:2] != b"\xff\xd8":
                raise LookupError(f"{entity}: no picture (status {resp.status})")
        return data
