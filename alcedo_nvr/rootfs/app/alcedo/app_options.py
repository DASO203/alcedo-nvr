"""The app's own options (its Configuration tab), changed from the web UI.

A change is saved in the Supervisor - so the Configuration tab shows the same
values - and written to /data/options.json at once. (The Supervisor itself
writes options.json only when the app starts; without the second step a change
would only apply after a restart of the app.)
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from .builtin_ai import SupervisorError
from .config import OPTIONS_FILE

if TYPE_CHECKING:
    from .builtin_ai import BuiltinAI

# key -> (kind, extra): what the web UI may change, checked like the app's schema
EDITABLE: dict[str, tuple[str, Any]] = {
    "retention_days": ("int", (1, 365)),
    "max_storage_percent": ("int", (10, 98)),
    "pre_seconds": ("int", (0, 60)),
    "post_seconds": ("int", (2, 120)),
    "storage_path": ("path", None),
    "keep_rejected": ("bool", None),
    "export_only_confirmed": ("bool", None),
    "export_local": ("bool", None),
    "export_local_path": ("path", None),
    "export_remote": ("bool", None),
    "export_delete_local": ("bool", None),
    "remote_protocol": ("enum", ("sftp", "ftps", "ftp", "webdav")),
    "remote_host": ("str", 255),
    "remote_port": ("int", (1, 65535)),
    "remote_username": ("str", 255),
    "remote_password": ("secret", 255),
    "remote_path": ("str", 512),
    "remote_host_key": ("str", 2000),
    "remote_tls_verify": ("bool", None),
    "log_level": ("enum", ("debug", "info", "warning", "error")),
    "llm_enabled": ("bool", None),
    "llm_provider": ("enum", ("ollama", "openai")),
    "llm_url": ("str", 500),
    "llm_model": ("str", 200),
    "llm_language": ("enum", ("de", "en")),
    "llm_prompt": ("str", 4000),
    "llm_frames": ("int", (1, 4)),
    "llm_min_confidence": ("float", (0.0, 1.0)),
    "llm_timeout": ("int", (10, 600)),
}
SECRETS = {"remote_password"}
MAPPED = ("/media", "/share")  # folders the app can write to


def validate_changes(raw: Any) -> dict[str, Any]:
    """Only known keys with valid values (ValueError names the first bad one)."""
    if not isinstance(raw, dict):
        raise ValueError("an object with options is required")
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in EDITABLE:
            raise ValueError(f"{key}: cannot be changed here")
        kind, extra = EDITABLE[key]
        if kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{key}: true or false")
        elif kind in ("int", "float"):
            try:
                value = int(value) if kind == "int" else float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key}: a number is required") from None
            low, high = extra
            if not low <= value <= high:
                raise ValueError(f"{key}: between {low} and {high}")
        elif kind == "enum":
            if value not in extra:
                raise ValueError(f"{key}: one of {', '.join(extra)}")
        elif kind == "path":
            value = str(value or "").strip()
            parts = PurePosixPath(value).parts
            if not value.startswith("/") or ".." in parts:
                raise ValueError(f"{key}: an absolute path, e.g. /media/alcedo")
            if not any(value == m or value.startswith(m + "/") for m in MAPPED):
                raise ValueError(f"{key}: must be inside /media or /share (e.g. a NAS share)")
        else:  # str, secret
            value = str(value if value is not None else "").strip()
            if len(value) > extra or any(ord(c) < 32 for c in value if c != "\n"):
                raise ValueError(f"{key}: invalid text")
            if kind == "secret" and not value:
                continue  # empty = keep the stored password
        out[key] = value
    return out


def public(options: dict[str, Any]) -> dict[str, Any]:
    """The editable options for the web UI - passwords are never sent back."""
    out = {k: options.get(k) for k in EDITABLE if k not in SECRETS}
    for key in SECRETS:
        out[f"{key}_set"] = bool(options.get(key))
    return out


class AppOptions:
    def __init__(self, supervisor: BuiltinAI, path: Path = OPTIONS_FILE) -> None:
        self._supervisor = supervisor
        self._path = path

    @property
    def editable(self) -> bool:
        return self._supervisor.available

    def read(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    async def update(self, changes: dict[str, Any]) -> dict[str, Any]:
        """Save in the Supervisor (Configuration tab) and in options.json (applies now)."""
        if not self._supervisor.available:
            raise SupervisorError(
                "Alcedo may not change its app options on this system - "
                "change them in the Configuration tab of the app"
            )
        me = await self._supervisor._call("GET", "/addons/self/info")
        options = {**(me.get("options") or self.read()), **changes}
        await self._supervisor._call("POST", "/addons/self/options", {"options": options})
        self._write(options)
        return options

    def _write(self, options: dict[str, Any]) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(options, indent=1), encoding="utf-8")
        tmp.replace(self._path)

    async def remove_camera(self, name: str) -> None:
        cams = list(self.read().get("cameras") or [])
        me = await self._supervisor._call("GET", "/addons/self/info") if self.editable else {}
        cams = list((me.get("options") or {}).get("cameras") or cams)
        kept = [c for c in cams if c.get("name") != name]
        if len(kept) == len(cams):
            raise SupervisorError(f"camera {name} not found in the app options")
        await self.update({"cameras": kept})
