"""Cameras that Home Assistant knows and Alcedo does not record yet.

The Alcedo NVR integration finds them (Reolink integration, Generic camera,
ring-mqtt, ...) and reports them here, so the web UI can show them right in
the "add camera" guide. The list is kept in memory only (it contains camera
logins) and survives camera restarts, not app restarts - the integration
sends it again when asked.
"""

from __future__ import annotations

import time
from typing import Any

from .managed import validate_camera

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
            try:
                camera = validate_camera({**(entry.get("camera") or {}), "ha_entity": key})
            except ValueError:
                continue
            if not key:
                continue
            items[key] = {
                "key": key,
                "name": camera["name"],
                "origin": str(entry.get("origin") or "")[:40],
                "address": str(entry.get("address") or "")[:300],
                "type": camera["type"],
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

    def take(self, keys: list[str]) -> list[dict[str, Any]]:
        """Camera payloads for the given keys (they are removed from the list)."""
        out = []
        for key in keys:
            item = self._items.pop(str(key), None)
            if item is not None:
                out.append(dict(item["camera"]))
        return out

    def should_request_scan(self) -> bool:
        now = time.time()
        if now - self.last_request < SCAN_REQUEST_INTERVAL:
            return False
        self.last_request = now
        return True
