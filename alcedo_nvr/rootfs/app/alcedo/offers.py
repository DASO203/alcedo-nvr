"""Cameras that Home Assistant knows and Alcedo does not record yet.

The Alcedo NVR integration finds them (Reolink integration, Generic camera,
ring-mqtt, ...) and reports them here, so the web UI can show them right in
the "add camera" guide. An offer carries name, kind and address only: when
the user picks one, the app asks the integration to hand the camera over with
its login. (Integrations before 0.9.3 still send the full camera - it is used
directly.) The list is kept in memory and survives camera restarts, not app
restarts - the integration sends it again when asked.
"""

from __future__ import annotations

import time
from typing import Any

from .managed import TYPES, validate_camera

MAX_OFFERS = 64
SCAN_REQUEST_INTERVAL = 20  # seconds between scan requests sent to the integration


class Offers:
    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}
        self.updated: float | None = None
        self.last_request = 0.0

    def replace(self, raw: Any) -> int:
        """Replace the list with what the integration sent (invalid entries are skipped)."""
        if not isinstance(raw, list):
            raise ValueError("cameras: list required")
        items: dict[str, dict[str, Any]] = {}
        for entry in raw[:MAX_OFFERS]:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("key") or "")[:255]
            if not key:
                continue
            camera: dict[str, Any] | None = None
            if entry.get("camera"):  # integration before 0.9.3: full camera with login
                try:
                    camera = validate_camera({**entry["camera"], "ha_entity": key})
                except ValueError:
                    continue
            name = (camera or {}).get("name") or str(entry.get("name") or "").strip()[:64]
            cam_type = (camera or {}).get("type") or str(entry.get("type") or "generic")
            if not name or cam_type not in TYPES:
                continue
            items[key] = {
                "key": key,
                "name": name,
                "origin": str(entry.get("origin") or "")[:40],
                "address": str(entry.get("address") or "")[:300],
                "type": cam_type,
                "camera": camera,
            }
        self._items = items
        self.updated = time.time()
        return len(items)

    def public(self, hidden: list[str] | None = None) -> list[dict[str, Any]]:
        """Without the camera payload (no logins leave the app); hidden = not wanted."""
        hidden_set = set(hidden or [])
        return [
            {**{k: v for k, v in item.items() if k != "camera"}, "hidden": key in hidden_set}
            for key, item in self._items.items()
        ]

    def take(self, keys: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """For the given keys: (camera payloads to add now, offers Home Assistant must hand over).

        Offers with a payload are removed from the list; the others stay until
        the integration added them (its next scan drops them).
        """
        ready, from_ha = [], []
        for key in keys:
            item = self._items.get(str(key))
            if item is None:
                continue
            if item["camera"] is not None:
                ready.append(dict(self._items.pop(str(key))["camera"]))
            else:
                from_ha.append({k: v for k, v in item.items() if k != "camera"})
        return ready, from_ha

    def should_request_scan(self) -> bool:
        now = time.time()
        if now - self.last_request < SCAN_REQUEST_INTERVAL:
            return False
        self.last_request = now
        return True
