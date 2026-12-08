"""Recognise a camera from its address and login (used by the setup guide).

The Home Assistant integration lets the user add a camera with just an
address (IP, host name or RTSP URL) and a login. This module finds out what
it is, so the user never has to pick a camera type:

1. **Reolink** - documented HTTP API (``GetDevInfo``): model and channels.
2. **INSTAR** - CGI ``param.cgi?cmd=getserverinfo``: model.
3. **Any RTSP camera** - common stream paths are tried with ffprobe.

Only the given host is contacted. Passwords are never logged.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
import ssl
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import aiohttp

_LOGGER = logging.getLogger(__name__)

FFPROBE = "ffprobe"
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=5)
STREAM_TIMEOUT = 8.0
_HOST = re.compile(r"^[A-Za-z0-9.\-]{1,253}$|^\[[0-9A-Fa-f:.]+\]$")
_INSTAR_MODEL = re.compile(r"""model\s*=\s*["']([^"']*)["']""")
_REOLINK_PATH = re.compile(r"(?i)/(h264|h265)?Preview_\d{2}_(main|sub)$")

_NO_VERIFY = ssl.create_default_context()
_NO_VERIFY.check_hostname = False
_NO_VERIFY.verify_mode = ssl.CERT_NONE

# (main, sub) stream paths of common cameras, tried in this order
GENERIC_PATHS: tuple[tuple[str, str], ...] = (
    ("/11", "/12"),  # INSTAR
    ("/h264Preview_01_main", "/h264Preview_01_sub"),  # Reolink
    ("/Preview_01_main", "/Preview_01_sub"),  # Reolink (H.265)
    ("/stream1", "/stream2"),  # TP-Link Tapo / VIGI, many others
    ("/Streaming/Channels/101", "/Streaming/Channels/102"),  # Hikvision & OEMs
    ("/cam/realmonitor?channel=1&subtype=0", "/cam/realmonitor?channel=1&subtype=1"),  # Dahua
    ("/live/ch00_0", "/live/ch00_1"),
    ("/live", ""),
    ("/", ""),
)


class ProbeError(ValueError):
    """Invalid input (shown to the user)."""


@dataclass(slots=True)
class Target:
    """What the user entered, split up."""

    host: str
    http_port: int | None = None
    username: str = ""
    password: str = field(default="", repr=False)
    rtsp_url: str = ""  # only if the user entered an RTSP URL


def parse_target(address: str, username: str = "", password: str = "") -> Target:
    """Split an IP / host name / URL into host, port and credentials."""
    address = (address or "").strip()
    if not address:
        raise ProbeError("address is required")
    if "://" not in address:
        address = f"http://{address}"
    try:
        parts = urlsplit(address)
        port = parts.port
    except ValueError as err:
        raise ProbeError("address: invalid") from err
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if not _HOST.match(host):
        raise ProbeError("address: invalid host")
    user = username.strip() or unquote(parts.username or "")
    pwd = password or unquote(parts.password or "")
    scheme = parts.scheme.lower()
    if scheme in ("rtsp", "rtsps"):
        return Target(host, None, user, pwd, rtsp_url=with_credentials(address, user, pwd))
    if scheme not in ("http", "https"):
        raise ProbeError("address: use an IP address, a host name or an rtsp:// URL")
    return Target(host, port, user, pwd)


def with_credentials(url: str, username: str, password: str) -> str:
    """Return *url* with the given login (replacing any login in the URL)."""
    parts = urlsplit(url)
    netloc = parts.hostname or ""
    if ":" in netloc:
        netloc = f"[{netloc}]"
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    if username:
        netloc = f"{quote(username, safe='')}:{quote(password, safe='')}@{netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))


def _with_path(url: str, path: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def parse_reolink_devinfo(data: Any) -> tuple[str, dict[str, Any]]:
    """Return ("ok", info) / ("auth", {}) for a Reolink reply, ("none", {}) otherwise."""
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return "none", {}
    reply = data[0]
    if reply.get("cmd") != "GetDevInfo":
        return "none", {}
    if reply.get("code") != 0:
        return "auth", {}  # login failed / locked out
    info = (reply.get("value") or {}).get("DevInfo") or {}
    try:
        channels = max(1, int(info.get("channelNum") or 1))
    except (TypeError, ValueError):
        channels = 1
    return "ok", {"model": str(info.get("model") or "Reolink"), "channels": channels}


def parse_instar_model(text: str) -> str | None:
    """Model from an INSTAR ``getserverinfo`` reply, None if it is not one."""
    match = _INSTAR_MODEL.search(text or "")
    return (match[1].strip() or "INSTAR") if match else None


class Prober:
    """Find out what camera is behind an address."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self.reachable = False  # anything answered at all
        self.auth_failed = False

    def _http_base(self, target: Target, scheme: str) -> str:
        port = f":{target.http_port}" if target.http_port else ""
        return f"{scheme}://{target.host}{port}"

    async def _reolink(self, target: Target) -> dict[str, Any] | None:
        body = [{"cmd": "GetDevInfo", "action": 0, "param": {}}]
        params = {"cmd": "GetDevInfo", "user": target.username, "password": target.password}
        for scheme in ("https", "http"):
            try:
                async with self._session.post(
                    f"{self._http_base(target, scheme)}/cgi-bin/api.cgi",
                    params=params,
                    json=body,
                    ssl=_NO_VERIFY if scheme == "https" else None,
                    timeout=HTTP_TIMEOUT,
                ) as resp:
                    self.reachable = True
                    data = await resp.json(content_type=None)
            except (TimeoutError, aiohttp.ClientError, ValueError):
                continue
            status, info = parse_reolink_devinfo(data)
            if status == "auth":
                self.auth_failed = True
                return None
            if status == "ok":
                return {**info, "use_https": scheme == "https"}
        return None

    async def _instar(self, target: Target) -> dict[str, Any] | None:
        auth = aiohttp.BasicAuth(target.username, target.password) if target.username else None
        for scheme in ("http", "https"):
            try:
                async with self._session.get(
                    f"{self._http_base(target, scheme)}/param.cgi",
                    params={"cmd": "getserverinfo"},
                    auth=auth,
                    ssl=_NO_VERIFY if scheme == "https" else None,
                    timeout=HTTP_TIMEOUT,
                ) as resp:
                    self.reachable = True
                    if resp.status == 401:
                        self.auth_failed = True
                        continue
                    text = await resp.text(errors="replace")
            except (TimeoutError, aiohttp.ClientError):
                continue
            if (model := parse_instar_model(text)) is not None:
                self.auth_failed = False
                return {"model": model, "use_https": scheme == "https"}
        return None

    async def stream(self, url: str) -> str:
        """Check an RTSP URL with ffprobe: "ok", "auth" or "fail"."""
        args = [
            FFPROBE,
            "-v",
            "error",
            "-rtsp_transport",
            "tcp",
            "-timeout",
            "5000000",  # µs, connection / read timeout
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "csv=p=0",
            "-i",
            url,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
        except OSError:
            return "fail"
        try:
            out, err = await asyncio.wait_for(proc.communicate(), STREAM_TIMEOUT)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return "fail"
        message = err.decode(errors="replace")
        if "401" in message or "Unauthorized" in message:
            self.reachable = True
            self.auth_failed = True
            return "auth"
        if proc.returncode == 0 and out.strip():
            self.reachable = True
            return "ok"
        if "Connection refused" not in message and "timed out" not in message.lower():
            self.reachable = self.reachable or bool(message)
        return "fail"

    async def _first_stream(self, target: Target, paths: tuple[tuple[str, str], ...]) -> tuple:
        """First (main, sub) path pair whose main stream plays, or ()."""
        base = with_credentials(f"rtsp://{target.host}:554", target.username, target.password)
        sem = asyncio.Semaphore(3)

        async def _check(main: str) -> str:
            async with sem:
                return await self.stream(base + main)

        results = await asyncio.gather(*(_check(main) for main, _sub in paths))
        for (main, sub), result in zip(paths, results, strict=True):
            if result == "ok":
                return base + main, (base + sub) if sub else ""
        return ()

    async def probe(self, target: Target) -> dict[str, Any]:
        """Return {"ok": True, type, model, channels, warning, camera} or {"ok": False, reason}."""
        cam: dict[str, Any] = {
            "host": target.host,
            "username": target.username,
            "password": target.password,
        }
        if target.http_port:
            cam["port"] = target.http_port

        reolink, instar = await asyncio.gather(self._reolink(target), self._instar(target))

        if target.rtsp_url:
            result = await self.stream(target.rtsp_url)
            if result != "ok":
                return self._failure()
            path = urlsplit(target.rtsp_url).path
            if reolink:
                cam_type, info = "reolink", reolink
            elif instar or re.fullmatch(r"/1[123]", path):
                cam_type, info = "instar", instar or {"model": "INSTAR"}
            else:
                cam_type, info = "generic", {"model": ""}
            cam.update(type=cam_type, rtsp_main=target.rtsp_url)
            if m := _REOLINK_PATH.search(path):
                cam["rtsp_sub"] = _with_path(target.rtsp_url, path[: -len(m[2])] + "sub")
            elif path in ("/11", "/13"):
                cam["rtsp_sub"] = _with_path(target.rtsp_url, "/12")
            if "use_https" in info:
                cam["use_https"] = info["use_https"]
            return self._success(cam, info, warning="")

        if reolink:
            cam.update(type="reolink", channel=0, use_https=reolink["use_https"])
            streams = await self._first_stream(target, GENERIC_PATHS[1:3])
            if streams and "/Preview_" in streams[0]:
                cam.update(rtsp_main=streams[0], rtsp_sub=streams[1])
            return self._success(cam, reolink, warning="" if streams else "rtsp_unavailable")

        if instar:
            cam.update(type="instar", use_https=instar["use_https"])
            streams = await self._first_stream(target, GENERIC_PATHS[:1])
            return self._success(cam, instar, warning="" if streams else "rtsp_unavailable")

        streams = await self._first_stream(target, GENERIC_PATHS)
        if not streams:
            return self._failure()
        main, sub = streams
        is_instar = main.endswith("/11")
        cam.update(type="instar" if is_instar else "generic", rtsp_main=main)
        if sub:
            cam["rtsp_sub"] = sub
        return self._success(cam, {"model": "INSTAR" if is_instar else ""}, warning="")

    def _success(self, cam: dict[str, Any], info: dict[str, Any], warning: str) -> dict[str, Any]:
        return {
            "ok": True,
            "type": cam["type"],
            "model": info.get("model", ""),
            "channels": info.get("channels", 1),
            "warning": warning,
            "camera": cam,
        }

    def _failure(self) -> dict[str, Any]:
        if self.auth_failed:
            reason = "auth_failed"
        elif self.reachable:
            reason = "not_detected"
        else:
            reason = "unreachable"
        return {"ok": False, "reason": reason}


async def reolink_https(
    session: aiohttp.ClientSession, host: str, username: str, password: str
) -> bool | None:
    """True: the Reolink web API answers on HTTPS, False: HTTP only, None: unknown."""
    try:
        target = parse_target(host, username, password)
    except ProbeError:
        return None
    info = await Prober(session)._reolink(target)
    return None if info is None else bool(info["use_https"])


async def probe_camera(
    session: aiohttp.ClientSession, address: str, username: str = "", password: str = ""
) -> dict[str, Any]:
    """Recognise the camera at *address* (raises ProbeError for invalid input)."""
    target = parse_target(address, username, password)
    result = await Prober(session).probe(target)
    _LOGGER.info(
        "Camera probe %s: %s",
        target.host,
        f"{result['type']} {result['model']}".strip() if result["ok"] else result["reason"],
    )
    return result
