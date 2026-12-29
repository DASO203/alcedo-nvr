"""Settings changed in the web UI (stored in /data/settings.json).

The app options (Settings → Apps → Alcedo NVR → Configuration) stay the base.
Everything the guides in the web UI change is kept here and applied on top:

* ``llm`` - the local AI (from the Ollama guide)
* ``cameras.<id>`` - per camera extras that also work for cameras from the
  app options: PTZ on/off and privacy masks (optionally bound to a camera
  orientation)
* ``latest`` - what "Latest events" on the live page shows
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
import re
import secrets
from typing import Any

SETTINGS_FILE = Path("/data/settings.json")
MAX_MASKS = 16
MAX_RECTS = 8
PTZ_MODES = ("auto", "on", "off")
UNKNOWN_POLICIES = ("apply", "skip")
# Home Assistant entities that start alarms of a camera (any integration)
SENSOR_ID = re.compile(r"^(binary_sensor|event)\.[a-z0-9_]{1,200}$")
MAX_SENSORS = 20
_ID = re.compile(r"^[a-z0-9_-]{1,40}$")


def _num(value: Any, low: float, high: float, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name}: must be a number") from None
    if not low <= number <= high:
        raise ValueError(f"{name}: must be between {low} and {high}")
    return number


def validate_llm(raw: Any) -> dict[str, Any]:
    """Clean LLM settings (only known keys; raises ValueError)."""
    if not isinstance(raw, dict):
        raise ValueError("llm: object required")
    out: dict[str, Any] = {}
    if "enabled" in raw:
        out["enabled"] = bool(raw["enabled"])
    if "provider" in raw:
        if raw["provider"] not in ("ollama", "openai"):
            raise ValueError("provider: ollama or openai")
        out["provider"] = raw["provider"]
    if "url" in raw:
        url = str(raw["url"] or "").strip().rstrip("/")
        if url and not re.match(r"^https?://[^\s/]+", url):
            raise ValueError("url: must start with http:// or https://")
        out["url"] = url[:300]
    if "model" in raw:
        model = str(raw["model"] or "").strip()
        if model and not re.match(r"^[\w.\-:/@]{1,120}$", model):
            raise ValueError("model: invalid name")
        out["model"] = model
    if "language" in raw:
        if raw["language"] not in ("de", "en"):
            raise ValueError("language: de or en")
        out["language"] = raw["language"]
    if "prompt" in raw:
        out["prompt"] = str(raw["prompt"] or "").strip()[:2000]
    if "frames" in raw:
        out["frames"] = int(_num(raw["frames"], 1, 4, "frames"))
    if "min_confidence" in raw:
        out["min_confidence"] = round(_num(raw["min_confidence"], 0, 1, "min_confidence"), 2)
    if "timeout" in raw:
        out["timeout"] = int(_num(raw["timeout"], 10, 600, "timeout"))
    return out


def validate_view(raw: Any) -> dict[str, Any] | None:
    """Camera orientation a mask is bound to (None = always)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("view: object or null")
    view: dict[str, Any] = {}
    for key in ("pan", "tilt", "zoom"):
        if raw.get(key) is not None:
            view[key] = _num(raw[key], -1e6, 1e6, key)
    if raw.get("preset") not in (None, ""):
        view["preset"] = str(raw["preset"])[:40]
    if raw.get("scene"):
        view["scene"] = True  # recognised by the picture only (camera reports nothing)
    if not ("pan" in view or "preset" in view or "scene" in view):
        raise ValueError("view: pan/tilt, preset or scene required")
    view["tolerance"] = _num(raw.get("tolerance", 40), 1, 1e5, "tolerance")
    if raw.get("label"):
        view["label"] = str(raw["label"])[:60]
    return view


def validate_masks(raw: Any) -> list[dict[str, Any]]:
    """Privacy masks: rectangles in relative coordinates (0..1)."""
    if not isinstance(raw, list) or len(raw) > MAX_MASKS:
        raise ValueError(f"masks: list with at most {MAX_MASKS} entries")
    masks = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("mask: object required")
        rects = item.get("rects")
        if not isinstance(rects, list) or not 1 <= len(rects) <= MAX_RECTS:
            raise ValueError(f"mask: 1 to {MAX_RECTS} rectangles")
        clean = []
        for rect in rects:
            if not isinstance(rect, list | tuple) or len(rect) != 4:
                raise ValueError("rectangle: [x, y, width, height]")
            x, y, w, h = (_num(v, 0, 1, "rectangle") for v in rect)
            w, h = min(w, 1 - x), min(h, 1 - y)
            if w < 0.005 or h < 0.005:
                continue
            clean.append([round(x, 4), round(y, 4), round(w, 4), round(h, 4)])
        if not clean:
            raise ValueError("mask: rectangles too small")
        mask_id = str(item.get("id") or secrets.token_hex(3))
        if not _ID.match(mask_id):
            raise ValueError("mask id: invalid")
        masks.append(
            {
                "id": mask_id,
                "name": str(item.get("name") or "Privatzone").strip()[:40],
                "rects": clean,
                "view": validate_view(item.get("view")),
            }
        )
    return masks


def validate_camera_settings(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("camera settings: object required")
    out: dict[str, Any] = {}
    if "ptz" in raw:
        if raw["ptz"] not in PTZ_MODES:
            raise ValueError("ptz: auto, on or off")
        out["ptz"] = raw["ptz"]
    if "masks" in raw:
        out["masks"] = validate_masks(raw["masks"])
    if "mask_unknown" in raw:
        if raw["mask_unknown"] not in UNKNOWN_POLICIES:
            raise ValueError("mask_unknown: apply or skip")
        out["mask_unknown"] = raw["mask_unknown"]
    if "mask_recordings" in raw:
        out["mask_recordings"] = bool(raw["mask_recordings"])
    if "sensors" in raw:
        sensors = raw["sensors"]
        if not isinstance(sensors, list) or len(sensors) > MAX_SENSORS:
            raise ValueError(f"sensors: a list of at most {MAX_SENSORS} entity ids")
        out["sensors"] = []
        for item in sensors:
            if not SENSOR_ID.match(str(item)):
                raise ValueError(f"sensors: {item!r} is no binary_sensor or event entity")
            if item not in out["sensors"]:
                out["sensors"].append(str(item))
    if "own_motion" in raw:
        out["own_motion"] = bool(raw["own_motion"])
    if "wired" in raw:
        # Ring power supply: true mains, false battery, null automatic (ring-mqtt)
        out["wired"] = None if raw["wired"] is None else bool(raw["wired"])
    return out


def validate_detected(raw: Any) -> dict[str, Any]:
    """What the app recognised for a camera of the app options (type etc.)."""
    if not isinstance(raw, dict) or raw.get("type") not in ("reolink", "instar", "ring", "generic"):
        raise ValueError("detected: type required")
    out: dict[str, Any] = {"type": raw["type"], "host": str(raw.get("host") or "")[:253]}
    for key in ("rtsp_main", "rtsp_sub"):
        if raw.get(key):
            out[key] = str(raw[key])[:2048]
    if "use_https" in raw:
        out["use_https"] = bool(raw["use_https"])
    return out


def validate_order(raw: Any) -> list[str]:
    """Camera ids in display order."""
    if not isinstance(raw, list) or len(raw) > 128:
        raise ValueError("order: list of camera ids")
    out: list[str] = []
    for item in raw:
        cam_id = str(item)
        if not re.match(r"^[a-z0-9_]{1,64}$", cam_id):
            raise ValueError("order: invalid camera id")
        if cam_id not in out:
            out.append(cam_id)
    return out


# "Latest events" on the live page: which events, and alarms only with the video
# (or pictures) their camera is set to
LATEST_DEFAULT = {"alarms": True, "reviewing": False, "dismissed": False, "as_captured": True}


def validate_latest(raw: Any) -> dict[str, bool]:
    """Complete "Latest events" settings; missing ones get their default."""
    if not isinstance(raw, dict):
        raise ValueError("latest: object required")
    out = dict(LATEST_DEFAULT)
    for key in LATEST_DEFAULT:
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"{key}: must be true or false")
            out[key] = raw[key]
    if not (out["alarms"] or out["reviewing"] or out["dismissed"]):
        raise ValueError("Choose at least one kind of event")
    return out


EMPTY: dict[str, Any] = {"llm": {}, "cameras": {}, "detected": {}}


class Settings:
    """Read / change /data/settings.json (written atomically, app-only)."""

    def __init__(self, path: Path = SETTINGS_FILE) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {**EMPTY, "order": [], "removed": [], "hidden_offers": []}
        if not isinstance(data, dict):
            return {**EMPTY, "order": [], "removed": [], "hidden_offers": []}
        out: dict[str, Any] = {**EMPTY, "order": [], "removed": [], "hidden_offers": []}
        hidden = data.get("hidden_offers")
        if isinstance(hidden, list):
            out["hidden_offers"] = [str(k)[:255] for k in hidden[:256]]
        with contextlib.suppress(ValueError):
            out["order"] = validate_order(data.get("order") or [])
        removed = data.get("removed")
        if isinstance(removed, list):
            out["removed"] = [str(n)[:64] for n in removed[:128]]
        for name, raw in (data.get("detected") or {}).items():
            with contextlib.suppress(ValueError):
                out["detected"][str(name)] = validate_detected(raw)
        out["latest"] = dict(LATEST_DEFAULT)
        with contextlib.suppress(ValueError):
            out["latest"] = validate_latest(data.get("latest") or {})
        with contextlib.suppress(ValueError):
            out["llm"] = validate_llm(data.get("llm") or {})
        for cam_id, raw in (data.get("cameras") or {}).items():
            try:
                out["cameras"][str(cam_id)] = validate_camera_settings(raw)
            except ValueError:
                continue
        return out

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, **data}, indent=1), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.path)

    def set_detected(self, name: str, found: dict[str, Any]) -> None:
        data = self.load()
        data["detected"][name] = validate_detected(found)
        self._save(data)

    def set_offers_hidden(self, keys: list[str], hidden: bool) -> list[str]:
        """Camera suggestions from Home Assistant the user does not want (or wants back)."""
        data = self.load()
        current = [k for k in data["hidden_offers"] if k not in keys]
        data["hidden_offers"] = (
            (current + [str(k)[:255] for k in keys])[-256:] if hidden else current
        )
        self._save(data)
        return data["hidden_offers"]

    def hide_option_camera(self, name: str) -> None:
        """Camera from the app options that the user removed in the web UI."""
        data = self.load()
        if name not in data["removed"]:
            data["removed"].append(name)
        self._save(data)

    def set_order(self, order: Any) -> list[str]:
        data = self.load()
        data["order"] = validate_order(order)
        self._save(data)
        return data["order"]

    def latest(self) -> dict[str, bool]:
        return self.load().get("latest") or dict(LATEST_DEFAULT)

    def update_latest(self, changes: Any) -> dict[str, bool]:
        if not isinstance(changes, dict):
            raise ValueError("latest: object required")
        data = self.load()
        data["latest"] = validate_latest({**(data.get("latest") or {}), **changes})
        self._save(data)
        return data["latest"]

    def update_llm(self, changes: dict[str, Any]) -> dict[str, Any]:
        data = self.load()
        data["llm"] = {**data["llm"], **validate_llm(changes)}
        self._save(data)
        return data["llm"]

    def clear_llm(self) -> None:
        """The AI settings live in the app options now (Configuration tab)."""
        data = self.load()
        data["llm"] = {}
        self._save(data)

    def update_camera(self, cam_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        data = self.load()
        current = data["cameras"].get(cam_id, {})
        data["cameras"][cam_id] = {**current, **validate_camera_settings(changes)}
        self._save(data)
        return data["cameras"][cam_id]
