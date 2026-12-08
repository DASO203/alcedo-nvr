"""Live view: JPEG frames from ffmpeg, served two ways.

* **WebSocket** (``live.ws``) for the web UI. Home Assistant's ingress proxy
  passes WebSockets through unchanged, while it drops the ``boundary``
  parameter of a ``multipart/x-mixed-replace`` response - an MJPEG stream
  through ingress therefore stays black.
* **MJPEG** (``live.mjpeg``) for the integration, which talks to the app
  directly (no ingress).

ffmpeg decodes the sub stream, applies the privacy masks that are active right
now and encodes a few JPEG frames per second. When the masks change (the
camera was turned), ffmpeg is restarted and the picture continues with the
new masks.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
import logging

from aiohttp import WSMsgType, web

from .masks import Mask, drawbox_filter
from .media import FFMPEG, ffmpeg_reason, ffmpeg_redacted, ffmpeg_tail, steady_filter

_LOGGER = logging.getLogger(__name__)
BOUNDARY = "alcedoframe"
MAX_STREAMS = 8
FPS = 6
FIRST_FRAME = 40  # s: Ring (ring-mqtt) starts its stream only when asked - this takes a while
NEXT_FRAME = 15  # s: a running stream that stalls this long is restarted
MAX_FRAME = 8 * 1024 * 1024


async def read_mpjpeg_frame(stream: asyncio.StreamReader) -> bytes | None:
    """Next JPEG of an ffmpeg ``mpjpeg`` stream (None at the end).

    Each part: ``--boundary``, headers incl. ``Content-length``, empty line,
    the JPEG bytes.
    """
    length: int | None = None
    while True:
        line = await stream.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            if length is not None:
                break
            continue
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
            if not 0 < length <= MAX_FRAME:
                raise ValueError("invalid frame length")
    return await stream.readexactly(length)


class LiveStreams:
    """Limits and tracks the running live streams."""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(MAX_STREAMS)
        self.running = 0

    def args(
        self, url: str, masks: tuple[Mask, ...], width: int, steady: bool = False
    ) -> list[str]:
        # Ring: fixed box and frame rate - a resolution change cannot stop the picture
        size = steady_filter(width, width * 9 // 16, FPS) if steady else ""
        chain = ",".join(
            p
            for p in (
                "" if steady else f"fps={FPS}",
                drawbox_filter(masks),
                size or f"scale='min({width},iw)':-2",
            )
            if p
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
            "20000000",  # Ring (ring-mqtt) needs seconds to start a stream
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

    async def frames(
        self, url: str, masks: Callable[[], tuple[Mask, ...]], width: int, steady: bool = False
    ) -> AsyncIterator[bytes | str]:
        """JPEG frames until the consumer stops (restarts ffmpeg when masks change).

        A ``str`` instead of a frame is the reason why ffmpeg got no picture (the
        web UI shows it); ffmpeg is then started again.
        """
        failures = 0
        while failures < 5:
            current = masks()
            args = self.args(url, current, width, steady)
            _LOGGER.debug("Live stream: %s", ffmpeg_redacted(args))
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            assert proc.stdout is not None and proc.stderr is not None
            sent = False
            error = ""
            try:
                while True:
                    try:
                        frame = await asyncio.wait_for(
                            read_mpjpeg_frame(proc.stdout), NEXT_FRAME if sent else FIRST_FRAME
                        )
                    except TimeoutError:
                        frame, error = None, f"no picture within {FIRST_FRAME} s"
                    except (ValueError, asyncio.IncompleteReadError):
                        frame = None
                    if frame is None:
                        break
                    sent = True
                    yield frame
                    if {m.id for m in masks()} != {m.id for m in current}:
                        break  # camera turned: restart with the new masks
            finally:
                if proc.returncode is None:
                    proc.kill()
                with contextlib.suppress(ProcessLookupError):
                    await proc.wait()
                if not sent:
                    stderr = await proc.stderr.read()
                    error = ffmpeg_reason(stderr, error or "no picture")
                    _LOGGER.warning("Live view: %s (ffmpeg: %s)", error, ffmpeg_tail(stderr))
            failures = 0 if sent else failures + 1
            if not sent:
                yield error
                await asyncio.sleep(2)

    def _slot(self) -> None:
        if self._slots.locked():
            raise web.HTTPServiceUnavailable(text="too many live streams")

    async def respond(
        self,
        request: web.Request,
        url: str,
        masks: Callable[[], tuple[Mask, ...]],
        width: int = 1280,
        steady: bool = False,
    ) -> web.StreamResponse:
        """MJPEG over HTTP (integration / direct access)."""
        self._slot()
        async with self._slots:
            self.running += 1
            response = web.StreamResponse(
                headers={
                    "Content-Type": f"multipart/x-mixed-replace;boundary={BOUNDARY}",
                    "Cache-Control": "no-store",
                }
            )
            await response.prepare(request)
            frames = self.frames(url, masks, width, steady)
            try:
                async for frame in frames:
                    if isinstance(frame, str):
                        continue  # MJPEG has no place for messages
                    await response.write(
                        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                        f"Content-Length: {len(frame)}\r\n\r\n".encode()
                        + frame
                        + b"\r\n"
                    )
            except (ConnectionResetError, asyncio.CancelledError):
                pass
            finally:
                await frames.aclose()
                self.running -= 1
            return response

    async def websocket(
        self,
        request: web.Request,
        url: str,
        masks: Callable[[], tuple[Mask, ...]],
        width: int = 1280,
        steady: bool = False,
    ) -> web.WebSocketResponse:
        """One binary WebSocket message per JPEG frame (web UI through ingress)."""
        self._slot()
        async with self._slots:
            self.running += 1
            ws = web.WebSocketResponse(heartbeat=30)
            await ws.prepare(request)

            async def _reader() -> None:
                async for msg in ws:  # the client only closes
                    if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                        break

            reader = asyncio.create_task(_reader())
            frames = self.frames(url, masks, width, steady)
            try:
                async for frame in frames:
                    if ws.closed or reader.done():
                        break
                    if isinstance(frame, str):
                        await ws.send_json({"error": frame})
                    else:
                        await ws.send_bytes(frame)
            except (ConnectionResetError, asyncio.CancelledError):
                pass
            finally:
                await frames.aclose()
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader
                if not ws.closed:
                    await ws.close()
                self.running -= 1
            return ws
