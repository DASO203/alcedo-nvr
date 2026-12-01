"""Live view as MJPEG (multipart/x-mixed-replace) - works in every browser and in
Home Assistant, also through ingress.

ffmpeg decodes the sub stream, applies the privacy masks that are active right
now and encodes a few JPEG frames per second. When the masks change (the
camera was turned), ffmpeg is restarted inside the same HTTP response, so the
picture continues seamlessly with the new masks.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging

from aiohttp import web

from .masks import Mask, drawbox_filter
from .media import FFMPEG, ffmpeg_redacted

_LOGGER = logging.getLogger(__name__)
BOUNDARY = "alcedoframe"
MAX_STREAMS = 8
FPS = 6
CHUNK = 64 * 1024


class LiveStreams:
    """Limits and tracks the running live streams."""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(MAX_STREAMS)
        self.running = 0

    def args(self, url: str, masks: tuple[Mask, ...], width: int) -> list[str]:
        chain = ",".join(
            p for p in (f"fps={FPS}", drawbox_filter(masks), f"scale='min({width},iw)':-2") if p
        )
        return [
            FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-rtsp_transport",
            "tcp",
            "-timeout",
            "8000000",
            "-i",
            url,
            "-an",
            "-vf",
            chain,
            "-q:v",
            "6",
            "-f",
            "mpjpeg",
            "-boundary_tag",
            BOUNDARY,
            "pipe:1",
        ]

    async def respond(
        self,
        request: web.Request,
        url: str,
        masks: Callable[[], tuple[Mask, ...]],
        width: int = 1280,
    ) -> web.StreamResponse:
        """Stream until the viewer goes away. ``masks()`` returns the active masks."""
        if self._slots.locked():
            raise web.HTTPServiceUnavailable(text="too many live streams")
        async with self._slots:
            self.running += 1
            response = web.StreamResponse(
                headers={
                    "Content-Type": f"multipart/x-mixed-replace;boundary={BOUNDARY}",
                    "Cache-Control": "no-store",
                    "X-Accel-Buffering": "no",
                }
            )
            await response.prepare(request)
            try:
                await self._pump(response, url, masks, width)
            except (ConnectionResetError, asyncio.CancelledError):
                pass
            finally:
                self.running -= 1
            return response

    async def _pump(
        self,
        response: web.StreamResponse,
        url: str,
        masks: Callable[[], tuple[Mask, ...]],
        width: int,
    ) -> None:
        failures = 0
        while failures < 5:
            current = masks()
            args = self.args(url, current, width)
            _LOGGER.debug("Live stream: %s", ffmpeg_redacted(args))
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
            )
            assert proc.stdout is not None
            sent = False
            try:
                while True:
                    try:
                        chunk = await asyncio.wait_for(proc.stdout.read(CHUNK), 1.0)
                    except TimeoutError:
                        chunk = None
                    if {m.id for m in masks()} != {m.id for m in current}:
                        break  # camera turned: restart with the new masks
                    if chunk is None:
                        continue
                    if not chunk:
                        break  # ffmpeg ended
                    await response.write(chunk)
                    sent = True
            finally:
                if proc.returncode is None:
                    proc.kill()
                with contextlib.suppress(ProcessLookupError):
                    await proc.wait()
            failures = 0 if sent else failures + 1
            if not sent:
                await asyncio.sleep(2)
