"""The built-in AI: the "Alcedo AI" companion app from the same repository.

Alcedo installs, configures and starts it through the Supervisor when the
user chooses "Alcedo AI (built-in)" in the AI guide - nobody has to install
Ollama or anything else. The companion downloads its vision model on the
first start and then offers an OpenAI-compatible API on port 8080.
"""

from __future__ import annotations

import asyncio
import logging
import re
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
BUSY_WAIT = 10  # s between tries while the Supervisor is busy with the app
BUSY_TRIES = 90  # 15 minutes
ANSI = re.compile(r"\x1b\[[0-9;]*m")  # colour codes in app logs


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

    async def logs(self, slug: str, lines: int = 12) -> str:
        """Last lines of an app's log (best effort, "" if the Supervisor refuses)."""
        try:
            async with self._session.get(
                f"{SUPERVISOR}/addons/{slug}/logs",
                headers={
                    "Authorization": f"Bearer {supervisor_token()}",
                    "Accept": "text/plain",
                    "Range": f"entries=:-{lines}:",
                },
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    return ""
                text = await resp.text(errors="replace")
        except (TimeoutError, aiohttp.ClientError):
            return ""
        out = [ANSI.sub("", ln).rstrip() for ln in text.splitlines() if ln.strip()]
        return "\n".join(out[-lines:])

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
            update_available=bool(store.get("update_available")),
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
        elif self.job.get("state") not in ("installing", "updating", "starting"):
            # installed but not running (stopped, crashed): say why
            out["problem"] = f"Alcedo AI is {out['state'] or 'not running'}."
            out["log"] = await self.logs(slug)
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
                _LOGGER.info("Installing %s", slug)
                await self._install(slug)
            elif store.get("update_available"):
                # an older Alcedo AI (e.g. 0.1.0, which built its engine itself)
                _LOGGER.info("Updating %s to %s", slug, store.get("version_latest"))
                self.job["state"] = "updating"
                await self._busy_call("POST", f"/store/addons/{slug}/update", timeout=3600)
            self.job["state"] = "starting"
            info = await self._call("GET", f"/addons/{slug}/info")
            options = {**(info.get("options") or {}), "model": size}
            await self._busy_call("POST", f"/addons/{slug}/options", {"options": options})
            action = "restart" if info.get("state") == "started" else "start"
            await self._busy_call("POST", f"/addons/{slug}/{action}", timeout=600)
            self.job = {"state": "idle", "size": size}
            _LOGGER.info("Alcedo AI (%s) started", size)
        except SupervisorError as err:
            _LOGGER.warning("Built-in AI could not be set up: %s", err)
            log = await self.logs(self._slug) if self._slug else ""
            self.job = {"state": "error", "size": size, "error": explain(str(err)), "log": log}

    async def _busy_call(
        self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 30
    ) -> Any:
        """Like _call, but waits while Home Assistant is busy with the app.

        "Another job is running for job group ...": an install, update or start
        of Alcedo AI is still going on (e.g. started from the app store or
        after a Supervisor restart). Wait for it instead of failing.
        """
        for _ in range(BUSY_TRIES):
            try:
                return await self._call(method, path, body, timeout)
            except SupervisorError as err:
                if "another job is running" not in str(err).lower():
                    raise
                self.job["waiting"] = True
                await asyncio.sleep(BUSY_WAIT)
            finally:
                self.job.pop("waiting", None)
        raise SupervisorError(f"{path}: Home Assistant stayed busy with Alcedo AI")

    async def _install(self, slug: str) -> None:
        """Install through the Supervisor; a dropped request is not a failure by itself.

        The Supervisor keeps installing when the HTTP request ends early (time
        out, Alcedo restarted the cameras ...), so the store is asked again.
        """
        try:
            await self._busy_call("POST", f"/store/addons/{slug}/install", timeout=3600)
            return
        except SupervisorError as err:
            first = err
        for _ in range(120):  # up to 30 more minutes
            store = await self._call("GET", f"/store/addons/{slug}")
            if store.get("installed"):
                return
            if "timeout" not in str(first).lower():
                raise first  # a real refusal (e.g. the build failed)
            await asyncio.sleep(15)
        raise first


def explain(error: str) -> str:
    """Make the Supervisor's generic messages a bit more useful."""
    low = error.lower()
    if "supervisor logs" in low or "unknown error" in low:
        return (
            f"{error} - the Home Assistant Supervisor did not say more; its log "
            "(Settings > System > Logs > Supervisor) has the details."
        )
    if "timeout" in low:
        return f"{error} - Home Assistant did not answer in time."
    return error
