"""Helpers for the AI guide in the web UI: find Ollama, list / download models.

Everything stays local: Alcedo only talks to the server address the user
confirms (or the candidates below while searching).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import aiohttp

from .supervisor import supervisor_token

_LOGGER = logging.getLogger(__name__)
TIMEOUT = aiohttp.ClientTimeout(total=4)
# Ollama on the Home Assistant host (or an app that publishes port 11434)
HOST_GATEWAY = "http://172.30.32.1:11434"
_VISION_NAMES = re.compile(
    r"(?i)(vl\b|vl:|-vl|vision|llava|bakllava|moondream|gemma3|gemma4|qwen3\.5|minicpm-v|llama4|"
    r"mistral-small3)"
)

# Recommended vision models (Ollama library names). Size = download size.
RECOMMENDED = (
    {
        "name": "qwen3.5:4b",
        "size_gb": 3.3,
        "ram_gb": 6,
        "speed": "fast",
        "note": "Recommended for most systems (e.g. a mini PC with 8 GB RAM)",
    },
    {
        "name": "qwen3.5:9b",
        "size_gb": 6.6,
        "ram_gb": 10,
        "speed": "medium",
        "note": "Most reliable - needs 16 GB RAM or a graphics card",
    },
    {
        "name": "qwen3.5:2b",
        "size_gb": 2.7,
        "ram_gb": 4,
        "speed": "fastest",
        "note": "For small computers (4 cores, little RAM)",
    },
    {
        "name": "gemma4:e4b",
        "size_gb": 6.6,
        "ram_gb": 10,
        "speed": "medium",
        "note": "Alternative from Google, describes scenes well",
    },
)


def is_vision_name(name: str) -> bool:
    return bool(_VISION_NAMES.search(name))


async def _json(session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any) -> Any:
    async with session.request(method, url, timeout=TIMEOUT, **kwargs) as resp:
        resp.raise_for_status()
        return await resp.json(content_type=None)


async def check_server(session: aiohttp.ClientSession, url: str) -> dict[str, Any]:
    """What runs at *url*? {"ok", "provider", "version", "models": [...]} (never raises)."""
    url = url.rstrip("/")
    try:
        version = await _json(session, "GET", f"{url}/api/version")
        tags = await _json(session, "GET", f"{url}/api/tags")
    except (TimeoutError, aiohttp.ClientError, ValueError):
        pass
    else:
        models = []
        for item in tags.get("models", []) if isinstance(tags, dict) else []:
            name = str(item.get("name") or item.get("model") or "")
            if not name:
                continue
            vision = await model_has_vision(session, url, name)
            models.append(
                {"name": name, "size_gb": round((item.get("size") or 0) / 1e9, 1), "vision": vision}
            )
        return {
            "ok": True,
            "provider": "ollama",
            "url": url,
            "version": str((version or {}).get("version", "")),
            "models": models,
        }
    try:  # OpenAI compatible (llama.cpp server, LocalAI, LM Studio, ...)
        data = await _json(session, "GET", f"{url}/v1/models")
        models = [
            {"name": str(m.get("id")), "size_gb": None, "vision": is_vision_name(str(m.get("id")))}
            for m in data.get("data", [])
            if m.get("id")
        ]
        return {"ok": True, "provider": "openai", "url": url, "version": "", "models": models}
    except (TimeoutError, aiohttp.ClientError, ValueError, AttributeError):
        return {"ok": False, "url": url}


async def model_has_vision(session: aiohttp.ClientSession, url: str, name: str) -> bool:
    """Ollama >= 0.6 reports capabilities; older versions: guess from the name."""
    try:
        info = await _json(session, "POST", f"{url}/api/show", json={"model": name})
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return is_vision_name(name)
    caps = info.get("capabilities") if isinstance(info, dict) else None
    if isinstance(caps, list):
        return "vision" in caps
    return is_vision_name(name)


async def _supervisor_candidates(session: aiohttp.ClientSession) -> list[str]:
    """Running apps (add-ons) with "ollama" in their name -> their host name."""
    token = supervisor_token()
    if not token:
        return []
    try:
        data = await _json(
            session, "GET", "http://supervisor/addons", headers={"Authorization": f"Bearer {token}"}
        )
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return []
    out = []
    for addon in (data.get("data") or {}).get("addons", []):
        slug = str(addon.get("slug", ""))
        if "ollama" in slug.lower() and addon.get("state") == "started":
            out.append(f"http://{slug.replace('_', '-')}:11434")
    return out


async def discover(session: aiohttp.ClientSession, extra: list[str]) -> list[dict[str, Any]]:
    """Look for AI servers at the usual places (in parallel)."""
    candidates: list[str] = []
    for url in [*extra, *(await _supervisor_candidates(session)), HOST_GATEWAY]:
        url = (url or "").strip().rstrip("/")
        if url and url not in candidates:
            candidates.append(url)
    results = await asyncio.gather(*(check_server(session, u) for u in candidates))
    return [r for r in results if r.get("ok")]


class PullJobs:
    """Model downloads (``ollama pull``) running in the background."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self._tasks: set[asyncio.Task] = set()

    def start(self, session: aiohttp.ClientSession, url: str, model: str) -> dict[str, Any]:
        key = f"{url}|{model}"
        job = self.jobs.get(key)
        if job and job["state"] == "running":
            return job
        job = {"model": model, "state": "running", "status": "starting", "completed": 0, "total": 0}
        self.jobs[key] = job
        task = asyncio.create_task(self._pull(session, url, model, job), name=f"pull-{model}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    def get(self, url: str, model: str) -> dict[str, Any] | None:
        return self.jobs.get(f"{url}|{model}")

    async def _pull(
        self, session: aiohttp.ClientSession, url: str, model: str, job: dict[str, Any]
    ) -> None:
        started = time.time()
        try:
            async with session.post(
                f"{url}/api/pull",
                json={"model": model, "stream": True},
                timeout=aiohttp.ClientTimeout(total=None, sock_read=600),
            ) as resp:
                resp.raise_for_status()
                async for line in resp.content:
                    if not line.strip():
                        continue
                    msg = json.loads(line)
                    if msg.get("error"):
                        raise RuntimeError(msg["error"])
                    job["status"] = msg.get("status", job["status"])
                    if msg.get("total"):
                        job["total"] = msg["total"]
                        job["completed"] = msg.get("completed", 0)
            job["state"] = "done" if job["status"] == "success" else "error"
            if job["state"] == "error":
                job["error"] = job["status"]
        except Exception as err:
            job["state"] = "error"
            job["error"] = str(err)[:200] or type(err).__name__
        _LOGGER.info(
            "Model download %s: %s after %.0fs", model, job["state"], time.time() - started
        )
