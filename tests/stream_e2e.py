"""End-to-end check of the real app with real video streams (run in CI, see validate.yml).

A RTSP server (mediamtx) carries two test cameras published by ffmpeg:

* ``hof``     - a normal camera (moving test picture, key frame every 2 s)
* ``tor``     - a still picture (no motion): alarms only from outside
* ``wechsel`` - like Ring: changes its resolution while streaming
* ``klingel`` - like Ring: key frame only every 20 s, recorded on demand

The app runs in its Docker image with these cameras. This script checks what
users see: pictures, the live view, Alcedo's own motion detection, alarm clips
with picture series and the on-demand (Ring) recording. Every clip is checked
with ffprobe for real, decodable video frames.

Usage: python tests/stream_e2e.py <api key> <export dir>
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import aiohttp

API = "http://127.0.0.1:8765/api"
KEY, EXPORT = sys.argv[1], Path(sys.argv[2])
H = {"Authorization": f"Bearer {KEY}"}
results: list[tuple[bool, str]] = []


def check(ok: bool, text: str) -> bool:
    results.append((ok, text))
    print(("PASS " if ok else "FAIL ") + text, flush=True)
    return ok


async def get(session: aiohttp.ClientSession, path: str, **kw) -> aiohttp.ClientResponse:
    return await session.get(f"{API}{path}", headers=H, **kw)


async def until(fn, timeout: float, step: float = 1.0):
    """Call fn until it returns something truthy (or the time is up)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = await fn()
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
            value = None
        if value:
            return value
        await asyncio.sleep(step)
    return None


async def snapshot(session, cam: str) -> bytes | None:
    r = await get(session, f"/cameras/{cam}/snapshot.jpg", timeout=aiohttp.ClientTimeout(total=60))
    data = await r.read()
    return data if r.status == 200 and data[:2] == b"\xff\xd8" else None


async def live_frame(session, cam: str) -> bytes | None:
    """First JPEG of the MJPEG live view."""
    r = await get(session, f"/cameras/{cam}/live.mjpeg", timeout=aiohttp.ClientTimeout(total=60))
    if r.status != 200:
        return None
    buf = b""
    async for chunk in r.content.iter_chunked(65536):
        buf += chunk
        start = buf.find(b"\xff\xd8")
        end = buf.find(b"\xff\xd9", start + 2)
        if start >= 0 and end > start:
            r.close()
            return buf[start : end + 2]
        if len(buf) > 8_000_000:
            break
    r.close()
    return None


def probe(data: bytes) -> dict:
    """Duration and decoded frame count of an MP4 (ffprobe decodes every frame)."""
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as fh:
        fh.write(data)
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames,width,height:format=duration",
         "-of", "json", fh.name],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    Path(fh.name).unlink()
    info = json.loads(out.stdout or "{}")
    stream = (info.get("streams") or [{}])[0]
    return {
        "duration": float((info.get("format") or {}).get("duration") or 0),
        "frames": int(stream.get("nb_read_frames") or 0),
        "size": f"{stream.get('width')}x{stream.get('height')}",
    }


async def finished_event(session, cam: str, since: float, trigger: str | None = None, timeout=150):
    async def find():
        events = await (await get(session, f"/events?camera={cam}&limit=20")).json()
        for ev in events:
            done = ev["start"] >= since and ev.get("state") == "done"
            if done and (trigger is None or ev.get("trigger") == trigger):
                return ev
        return None

    return await until(find, timeout, 2)


async def clip_check(session, ev: dict, name: str, min_seconds: float, min_images: int) -> None:
    if not check(bool(ev.get("clip_path")), f"{name}: the event has a clip"):
        return
    r = await get(session, f"/events/{ev['id']}/clip.mp4")
    data = await r.read()
    info = probe(data)
    check(
        info["duration"] >= min_seconds and info["frames"] >= min_seconds * 5,
        f"{name}: clip {info['duration']:.1f} s, {info['frames']} decodable frames, {info['size']}",
    )
    images = len(ev.get("images") or [])
    check(images >= min_images, f"{name}: picture series ({images})")


async def main() -> int:
    async with aiohttp.ClientSession() as session:

        async def two_cameras():
            info = await (await get(session, "/info")).json()
            return len(info["cameras"]) == 4 and info

        info = await until(two_cameras, 60)
        check(bool(info), "app runs with 4 cameras")
        recording = await until(lambda: _recording(session, "hof"), 60)
        check(bool(recording), "hof: continuous ring buffer is recording")

        pic = await until(lambda: snapshot(session, "hof"), 60, 2)
        check(bool(pic), f"hof: still picture ({len(pic or b'')} bytes)")
        frame = await live_frame(session, "hof")
        check(bool(frame), f"hof: live view delivers frames ({len(frame or b'')} bytes)")

        # Alcedo's own motion detection on the moving test picture (it keeps moving,
        # so the event keeps running - it only has to start by itself)
        async def motion_event():
            events = await (await get(session, "/events?camera=hof&limit=20")).json()
            return next((e for e in events if e.get("trigger") == "motion"), None)

        ev = await until(motion_event, 120, 2)
        check(bool(ev), "hof: own motion detection raised an event by itself")

        # alarm from outside (camera hook / Home Assistant sensor) on a still picture
        pic = await until(lambda: snapshot(session, "tor"), 60, 2)
        check(bool(pic), f"tor: still picture ({len(pic or b'')} bytes)")
        t0 = time.time()
        await session.post(f"{API}/hook/tor", params={"label": "person"}, headers=H)
        ev = await finished_event(session, "tor", t0 - 1, "webhook", 120)
        check(bool(ev), "tor: alarm by hook finished")
        if ev:
            await clip_check(session, ev, "tor alarm", 3, 1)  # 3 s post time: one picture

        # Ring-like camera: stream only during the event, key frames every 20 s
        t0 = time.time()
        r = await session.post(f"{API}/hook/klingel", params={"label": "motion"}, headers=H)
        check(r.status == 200, "klingel: event started")
        frame = await live_frame(session, "klingel")
        check(bool(frame), f"klingel: live view during the event ({len(frame or b'')} bytes)")
        ev = await finished_event(session, "klingel", t0 - 1, "webhook", 180)
        check(bool(ev), "klingel: on-demand event finished")
        if ev:
            await clip_check(session, ev, "klingel on-demand recording", 10, 2)

        # Ring-like camera that changes its resolution while streaming
        t0 = time.time()
        await session.post(f"{API}/hook/wechsel", params={"label": "motion"}, headers=H)
        frames = []
        live = "/cameras/wechsel/live.mjpeg"
        r = await get(session, live, timeout=aiohttp.ClientTimeout(total=60))
        buf, end = b"", time.monotonic() + 25  # watch the live view across a resolution change
        async for chunk in r.content.iter_chunked(65536):
            buf += chunk
            while (s0 := buf.find(b"\xff\xd8")) >= 0 and (e0 := buf.find(b"\xff\xd9", s0 + 2)) > 0:
                frames.append(buf[s0 : e0 + 2])
                buf = buf[e0 + 2 :]
            if time.monotonic() > end:
                break
        r.close()
        n = len(frames)
        check(n >= 100, f"wechsel: live view keeps running over size changes ({n} frames)")
        ev = await finished_event(session, "wechsel", t0 - 1, "webhook", 180)
        check(bool(ev), "wechsel: on-demand event finished")
        if ev:
            await clip_check(session, ev, "wechsel recording across size changes", 20, 1)

        exported = sorted(p.name for p in EXPORT.glob("*") if p.is_file())
        check(
            any(n.endswith(".mp4") for n in exported) and any(n.endswith(".jpg") for n in exported),
            f"export folder: {len(exported)} files, e.g. {exported[:2]}",
        )
    failed = [t for ok, t in results if not ok]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed")
    return 1 if failed else 0


async def _recording(session, cam: str) -> bool:
    info = await (await get(session, "/info")).json()
    return any(c["id"] == cam and c.get("recording") for c in info["cameras"])


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
