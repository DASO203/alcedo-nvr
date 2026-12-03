"""The built-in AI: the "Alcedo AI" companion app from the same repository.

Alcedo installs, configures and starts it through the Supervisor when the
user chooses "Alcedo AI (built-in)" in the AI guide - nobody has to install
Ollama or anything else. The companion downloads its vision model on the
first start and then offers an OpenAI-compatible API on port 8080.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from typing import Any

import aiohttp

from .supervisor import supervisor_token

_LOGGER = logging.getLogger(__name__)
SUPERVISOR = "http://supervisor"
COMPANION = "alcedo_ai"
PORT = 8080
MODEL_ALIAS = "alcedo-ai"  # model name the companion's server answers to
SIZES = ("standard",)


NO_SUPERVISOR = (
    'Alcedo may not install apps on this system. Install the app "Alcedo AI" '
    "(same repository as Alcedo NVR) and start it - Alcedo then uses it by itself."
)


def direct_url() -> str | None:
    """Alcedo AI next to this app, derived from the own host name.

    Apps are reachable under their slug with "-" ("a1b2c3d4-alcedo-nvr"), so
    the companion from the same repository is "a1b2c3d4-alcedo-ai".
    """
    host = socket.gethostname()
    if not host.endswith("alcedo-nvr"):
        return None
    return f"http://{host[: -len('alcedo-nvr')]}alcedo-ai:{PORT}"


class SupervisorError(Exception):
    """The Supervisor refused or failed a request."""


class BuiltinAI:
    def __init__(self) -> None:
        # own session: survives the camera restarts of the app (installing takes minutes)
        self._client: aiohttp.ClientSession | None = None
        self._slug: str | None = None
        self.job: dict[str, Any] = {"state": "idle"}  # idle | installing | starting | error
        self._task: asyncio.Task | None = None

    @property
    def _session(self) -> aiohttp.ClientSession:
        if self._client is None or self._client.closed:
            self._client = aiohttp.ClientSession()
        return self._client

    @property
    def available(self) -> bool:
        return bool(supervisor_token())

    async def _call(
        self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 30
    ) -> Any:
        token = supervisor_token()
        try:
            async with self._session.request(
                method,
                f"{SUPERVISOR}{path}",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                data = await resp.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise SupervisorError(f"{path}: {err or type(err).__name__}") from err
        if not isinstance(data, dict) or data.get("result") != "ok":
            message = data.get("message") if isinstance(data, dict) else None
            raise SupervisorError(f"{path}: {message or resp.status}")
        return data.get("data") or {}

    async def remove_option_camera(self, name: str) -> None:
        """Drop a camera from this app's own options (the Supervisor rewrites options.json)."""
        me = await self._call("GET", "/addons/self/info")
        options = dict(me.get("options") or {})
        cams = [c for c in options.get("cameras") or [] if c.get("name") != name]
        if len(cams) == len(options.get("cameras") or []):
            raise SupervisorError(f"camera {name} not found in the app options")
        options["cameras"] = cams
        await self._call("POST", "/addons/self/options", {"options": options})

    async def slug(self) -> str:
        """Slug of the companion: same repository prefix as this app ("abc123_alcedo_ai")."""
        if self._slug is None:
            me = await self._call("GET", "/addons/self/info")
            own = str(me.get("slug") or "")
            prefix = own[: -len("alcedo_nvr")] if own.endswith("alcedo_nvr") else ""
            self._slug = f"{prefix}{COMPANION}"
        return self._slug

    async def url(self) -> str:
        return f"http://{(await self.slug()).replace('_', '-')}:{PORT}"

    async def status(self) -> dict[str, Any]:
        """Everything the AI guide needs to show."""
        out: dict[str, Any] = {"available": self.available, "job": dict(self.job)}
        if not self.available:
            return await self._direct_status(out)
        try:
            slug = await self.slug()
            store = await self._call("GET", f"/store/addons/{slug}")
        except SupervisorError as err:
            out["error"] = str(err)
            return out
        out.update(
            slug=slug,
            url=await self.url(),
            model=MODEL_ALIAS,
            installed=bool(store.get("installed")),
            version=store.get("version_latest") or store.get("version"),
        )
        if not out["installed"]:
            return out
        try:
            info = await self._call("GET", f"/addons/{slug}/info")
        except SupervisorError as err:
            out["error"] = str(err)
            return out
        out["state"] = info.get("state")  # started | stopped | error ...
        out["size"] = (info.get("options") or {}).get("model", "standard")
        if out["state"] == "started":
            out["health"] = await self._health(out["url"])
        return out

    async def _direct_status(self, out: dict[str, Any]) -> dict[str, Any]:
        """No Supervisor access: talk to an Alcedo AI that was installed by hand."""
        url = direct_url()
        if url is None:
            return out  # not running as a Home Assistant app
        out.update(available=True, direct=True, url=url, model=MODEL_ALIAS)
        out["health"] = await self._health(url)
        out["installed"] = out["reachable"] = out["health"].get("reachable", False)
        out["state"] = "started" if out["reachable"] else None
        return out

    async def _health(self, url: str) -> dict[str, Any]:
        """ready | downloading (with progress) | loading | starting | error."""
        try:
            async with self._session.get(
                f"{url}/health", timeout=aiohttp.ClientTimeout(total=4)
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 200:
                    return {"status": "ready", "reachable": True}
        except (TimeoutError, aiohttp.ClientError, ValueError):
            return {"status": "starting", "reachable": False}
        if isinstance(data, dict) and data.get("status") in ("downloading", "error", "starting"):
            keys = ("status", "model", "completed", "total", "detail")
            return {**{k: data.get(k) for k in keys}, "reachable": True}
        return {"status": "loading", "reachable": True}  # llama-server: loading the model

    def start(self, size: str) -> dict[str, Any]:
        """Install (if needed), configure and start the companion in the background."""
        if not self.available:
            self.job = {"state": "error", "size": size, "error": NO_SUPERVISOR}
            return dict(self.job)
        if self._task is not None and not self._task.done():
            return dict(self.job)
        size = size if size in SIZES else "standard"
        self.job = {"state": "installing", "size": size}
        self._task = asyncio.create_task(self._run(size), name="builtin-ai")
        return dict(self.job)

    async def _run(self, size: str) -> None:
        try:
            slug = await self.slug()
            store = await self._call("GET", f"/store/addons/{slug}")
            if not store.get("installed"):
                _LOGGER.info(
                    "Installing %s (the AI engine is built once, this takes a while)", slug
                )
                await self._call("POST", f"/store/addons/{slug}/install", timeout=3600)
            self.job["state"] = "starting"
            info = await self._call("GET", f"/addons/{slug}/info")
            options = {**(info.get("options") or {}), "model": size}
            await self._call("POST", f"/addons/{slug}/options", {"options": options})
            action = "restart" if info.get("state") == "started" else "start"
            await self._call("POST", f"/addons/{slug}/{action}", timeout=600)
            self.job = {"state": "idle", "size": size}
            _LOGGER.info("Alcedo AI (%s) started", size)
        except SupervisorError as err:
            _LOGGER.warning("Built-in AI could not be set up: %s", err)
            self.job = {"state": "error", "size": size, "error": str(err)}
