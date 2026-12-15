"""ffmpeg based recording, snapshots and clip assembly.

Recording normally never re-encodes video (``-c copy``): the CPU load is tiny
and the quality is exactly what the camera delivers. Only while a privacy mask
applies the recorder re-encodes (H.264, veryfast) to black out the areas.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import itertools
import logging
import math
import os
from pathlib import Path
import re
import time

from . import pictures

_LOGGER = logging.getLogger(__name__)

SEGMENT_FORMAT = "%Y%m%dT%H%M%SZ"
SEGMENT_SLACK = 2.0  # s: the last write may lag a little behind the last frame
# No shorter stream probing (-analyzeduration): ffmpeg needs a key frame to know the
# picture size, and Ring sends them rarely - with 1 s, Ring recordings, live view and
# pictures failed (0.9.4). ffmpeg stops probing as soon as it knows the streams anyway.
FFMPEG = "ffmpeg"


@dataclass(frozen=True, slots=True, order=True)
class Segment:
    """A recorded segment (start time in UTC epoch seconds)."""

    start: float
    path: Path


def segment_start(path: Path) -> float | None:
    """Parse the UTC start time from a segment file name."""
    try:
        return datetime.strptime(path.stem, SEGMENT_FORMAT).replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def list_segments(folder: Path) -> list[Segment]:
    """Return all finished and running segments below *folder*, sorted (blocking)."""
    segments = []
    if not folder.is_dir():
        return segments
    for path in folder.glob("*.mp4"):
        start = segment_start(path)
        if start is not None:
            segments.append(Segment(start, path))
    segments.sort()
    return segments


def select_segments(
    segments: list[Segment], start: float, end: float, *, include_last: bool = False
) -> list[Segment]:
    """Return the segments that overlap [start, end] (segments sorted by start).

    A segment lasts until the next one starts - or until ffmpeg last wrote to
    it, whichever is earlier: after a gap (a recorder restart, a privacy zone
    switching, a Ring stream opened on demand) the segment before the gap
    ended long before the next one began, and must not slip into a clip of
    a later alarm (it showed a different scene). The last segment is only
    returned with ``include_last`` (recorder stopped, or a running segment
    that has to be used: fragmented MP4 is readable while it is written).
    Segments without pictures (a stream that stopped at once) are left out -
    ffmpeg cannot open them and the whole clip failed.
    """
    chosen = []
    for current, following in itertools.pairwise(segments):
        if (
            current.start <= end
            and following.start > start
            and segment_end(current, following.start) > start
            and has_pictures(current)
        ):
            chosen.append(current)
    last = segments[-1] if segments else None
    if (
        include_last
        and last
        and last.start <= end
        and segment_end(last, None) > start
        and has_pictures(last)
    ):
        chosen.append(last)
    return chosen


MIN_SEGMENT_BYTES = 4096  # below: only the MP4 header, no picture


def has_pictures(seg: Segment) -> bool:
    """False for a segment that holds no picture yet (blocking stat; unknown -> True)."""
    try:
        return seg.path.stat().st_size >= MIN_SEGMENT_BYTES
    except OSError:
        return True


def why_no_clip(segments: list[Segment], start: float, end: float, now: float) -> str:
    """Explain in a few words why no segment was found for [start, end] (for the log)."""
    if not segments:
        return "no recording at all - the recorder wrote nothing (stream not delivering?)"
    newest = segments[-1]
    if newest.start < start - 600:
        return f"the newest recording started {now - newest.start:.0f} s ago - recorder stalled?"
    overlapping = [
        s
        for i, s in enumerate(segments)
        if s.start <= end and (i + 1 == len(segments) or segments[i + 1].start > start)
    ]
    if not overlapping:
        return f"no recording between {start:.0f} and {end:.0f} (recorder gap)"
    if not any(has_pictures(s) for s in overlapping):
        return "the recordings of this moment hold no pictures"
    lengths = [b.start - a.start for a, b in itertools.pairwise(segments[-6:])]
    return (
        f"{len(overlapping)} recording(s) overlap but ended before the alarm "
        f"(recent segment lengths: {', '.join(f'{x:.0f}s' for x in lengths) or '-'})"
    )


def segment_end(seg: Segment, next_start: float | None) -> float:
    """When a segment really ended: its last write (blocking stat), at most the next start."""
    try:
        written = seg.path.stat().st_mtime + SEGMENT_SLACK
    except OSError:
        written = math.inf  # unknown: until the next segment
    return min(written, next_start) if next_start is not None else written


def recording_ranges(
    segments: list[Segment], segment_seconds: float, start: float, end: float
) -> list[tuple[float, float]]:
    """Merge segments into continuous [from, to] ranges within [start, end] (timeline)."""
    ranges: list[list[float]] = []
    gap = segment_seconds * 1.5
    for seg in segments:
        seg_end = seg.start + segment_seconds
        if seg_end < start or seg.start > end:
            continue
        if ranges and seg.start - ranges[-1][1] <= gap:
            ranges[-1][1] = max(ranges[-1][1], seg_end)
        else:
            ranges.append([seg.start, seg_end])
    return [(max(a, start), min(b, end)) for a, b in ranges]


STEADY_FPS = 15  # Ring: constant frame rate - smooth clips and live view


def encoder_preset() -> str:
    """x264 preset: a weak CPU (2 cores or fewer) must keep up in real time.

    An encoder that falls behind loses pictures of the camera - the recording
    turns blurry and blocky. "superfast" needs about half of the CPU of
    "veryfast" and keeps the deblocking filter (unlike "ultrafast").
    """
    return "superfast" if (os.cpu_count() or 4) <= 2 else "veryfast"


def steady_filter(width: int, height: int, fps: int = STEADY_FPS) -> str:
    """Constant size and frame rate, whatever the camera sends.

    Ring (ring-mqtt, originally WebRTC) changes the resolution while streaming
    (it starts small and switches up) and sends frames irregularly. An encoder
    stops at a size change - so the picture is always scaled into the same box.
    """
    return (
        f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )


def ffmpeg_reason(stderr: bytes | str, fallback: str) -> str:
    """Last meaningful ffmpeg error line, without "[rtsp @ 0x..]" and credentials.

    Lines without a word (e.g. a lone "1") are skipped - the reason is above them.
    """
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr
    lines = [re.sub(r"^\[[^\]]*\]\s*", "", ln.strip()) for ln in text.splitlines()]
    useful = [ln for ln in lines if re.search(r"[A-Za-z]{3}", ln)]
    return ffmpeg_redacted([useful[-1] if useful else fallback])


def ffmpeg_tail(stderr: bytes | str, lines: int = 6) -> str:
    """The last lines of ffmpeg's output for the log (credentials removed)."""
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr
    out = [ffmpeg_redacted([ln.strip()]) for ln in text.splitlines() if ln.strip()]
    return " | ".join(out[-lines:])


async def check_stream(url: str, timeout: float = 45) -> dict:
    """Open a stream like a recording does and report what ffmpeg says (web UI button)."""
    args = [
        FFMPEG, "-hide_banner", "-loglevel", "info", "-nostdin",
        "-rtsp_transport", "tcp", "-timeout", "20000000",
        "-i", url, "-an", "-frames:v", "1", "-update", "1",
        "-f", "image2", "-c:v", "mjpeg", "pipe:1",
    ]  # fmt: skip
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        data, err = await asyncio.wait_for(proc.communicate(), timeout)
        timed_out = False
    except TimeoutError:
        proc.kill()
        data, err = b"", (await proc.stderr.read()) if proc.stderr else b""
        timed_out = True
    text = err.decode(errors="replace")
    log = [ffmpeg_redacted([ln.rstrip()]) for ln in text.splitlines() if ln.strip()][-30:]
    video = next((ln.strip() for ln in log if "Video:" in ln), "")
    ok = bool(data) and data[:2] == b"\xff\xd8"
    return {
        "ok": ok,
        "seconds": round(time.monotonic() - started, 1),
        "video": video,
        "reason": ""
        if ok
        else (
            f"no picture within {timeout:.0f} s" if timed_out else ffmpeg_reason(err, "no picture")
        ),
        "log": log,
    }


async def check_quality(url: str, seconds: int = 15) -> dict:
    """Read the stream like the recorder (copy, no decoding) and count what got lost.

    Blocky, smeared recordings while the camera's own app looks fine almost
    always mean the stream did not arrive completely (the app switches to a
    smaller stream on a weak connection - the recording does not).
    """
    args = [
        FFMPEG, "-hide_banner", "-loglevel", "info", "-nostdin",
        "-rtsp_transport", "tcp", "-timeout", "20000000",
        "-i", url, "-t", str(seconds), "-map", "0:v:0", "-c", "copy", "-f", "null", "-",
    ]  # fmt: skip
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), seconds + 45)
    except TimeoutError:
        proc.kill()
        return {"ok": False, "reason": f"the stream did not deliver {seconds} s"}
    return quality_report(err.decode(errors="replace"), seconds)


def quality_report(text: str, seconds: int) -> dict:
    """Frames, lost packets and bitrate from ffmpeg's output (see check_quality)."""
    lost = 0
    for m in re.finditer(r"missed (\d+) packets", text):
        lost += int(m.group(1))
    problems = len(re.findall(r"(?i)corrupt|non[- ]monoton|invalid nal|error while", text))
    frames = [int(m.group(1)) for m in re.finditer(r"frame=\s*(\d+)", text)]
    rates = re.findall(r"bitrate=\s*([\d.]+)kbits/s", text)
    fps_m = re.search(r"Video:.*?(\d+(?:\.\d+)?) fps", text)
    expected = float(fps_m.group(1)) * seconds if fps_m else None
    got = frames[-1] if frames else 0
    ratio = got / expected if expected else None
    ok = lost == 0 and problems == 0 and (ratio is None or ratio > 0.9)
    return {
        "ok": ok,
        "seconds": seconds,
        "frames": got,
        "expected_frames": round(expected) if expected else None,
        "lost_packets": lost,
        "problems": problems,
        "kbits": float(rates[-1]) if rates else None,
    }


def ffmpeg_redacted(args: list[str]) -> str:
    """Command line for logs without credentials in URLs."""
    out = []
    for arg in args:
        if "://" in arg and "@" in arg:
            scheme, rest = arg.split("://", 1)
            arg = f"{scheme}://***@{rest.split('@', 1)[1]}"
        out.append(arg)
    return " ".join(out)


STALL_SECONDS = 60  # a running recorder that wrote nothing this long is stuck
STALL_CHECK_SECONDS = 10
ON_DEMAND_START_SECONDS = 60  # Ring: the stream may need this long for its first picture


def last_write(folder: Path) -> float | None:
    """When the newest segment in *folder* was last written (blocking, cheap).

    The folder itself changes with every new segment - only when that is
    older, the newest segment (names sort by time) is looked at.
    """
    try:
        newest_folder = folder.stat().st_mtime
    except OSError:
        return None
    if time.time() - newest_folder < STALL_SECONDS:
        return newest_folder
    try:
        with os.scandir(folder) as entries:
            names = [e.name for e in entries if e.name.endswith(".mp4")]
        if not names:
            return None
        return max(newest_folder, (folder / max(names)).stat().st_mtime)
    except OSError:
        return newest_folder


class Recorder:
    """Keeps an ffmpeg segment recorder running for one camera."""

    def __init__(
        self,
        cam_id: str,
        url: str,
        folder: Path,
        segment_seconds: int,
        on_status: Callable[[str, bool], None],
        video_filter: str = "",
        on_demand: bool = False,
    ) -> None:
        self._cam_id = cam_id
        # on demand (Ring): the stream starts with the alarm - start fast and re-encode
        self._on_demand = on_demand
        self._filter = video_filter
        self._url = url
        self._folder = folder
        self._segment_seconds = segment_seconds
        self._on_status = on_status
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self.stalled = False  # the watchdog stopped the running ffmpeg
        self.stalls = 0

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"recorder-{self._cam_id}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _args(self) -> list[str]:
        pattern = str(self._folder / f"{SEGMENT_FORMAT}.mp4")
        return [
            FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-rtsp_transport",
            "tcp",
            "-timeout",
            "10000000",
            "-avoid_negative_ts",
            "make_zero",
            "-fflags",
            # Ring: keep damaged packets - the encoder conceals the error instead of
            # freezing everything up to the next (rare) key frame
            "+genpts" if self._on_demand else "+genpts+discardcorrupt",
            "-i",
            self._url,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            *self._video_args(),
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-f",
            "segment",
            "-segment_time",
            str(self._segment_seconds),
            "-segment_format",
            "mp4",
            "-segment_format_options",
            # a fragment at least every 2 s, not only at key frames: a camera with rare
            # key frames otherwise left the running segment empty (only the header) -
            # unreadable for a clip until the next key frame
            "movflags=+frag_keyframe+empty_moov+default_base_moof:frag_duration=2000000",
            "-reset_timestamps",
            "1",
            "-strftime",
            "1",
            pattern,
        ]

    def _video_args(self) -> list[str]:
        """Copy the camera's video - or re-encode it (privacy masks, Ring).

        Ring streams (ring-mqtt, originally WebRTC) have very few key frames.
        Copied, a single lost packet freezes the picture while moving parts smear
        over it until the next key frame. Re-encoded, every segment starts with a
        key frame and the decoder conceals errors.
        """
        if not self._filter and not self._on_demand:
            return ["-c:v", "copy"]
        seg = self._segment_seconds
        chain = ",".join(
            p for p in (self._filter, steady_filter(1280, 720) if self._on_demand else "") if p
        )
        return [
            "-vf",
            chain,
            *(["-fps_mode", "cfr"] if self._on_demand else []),
            "-c:v",
            "libx264",
            "-preset",
            encoder_preset(),
            "-crf",
            "21" if self._on_demand else "23",  # Ring: scaled to 720p - keep the detail
            "-pix_fmt",
            "yuv420p",
            "-force_key_frames",
            f"expr:gte(t,n_forced*{seg})",
        ]

    async def _watchdog(self, proc: asyncio.subprocess.Process, since: float) -> None:
        """Restart a recorder that runs but writes nothing.

        Seen with an INSTAR after its daily restart: the new ffmpeg kept its
        connection open, but no picture arrived and nothing was written for half
        an hour - ffmpeg's own timeout only fires when no data comes at all.
        Segments get data every 2 s (frag_duration), so a minute of silence
        means the recorder is stuck.
        """
        limit = STALL_SECONDS + (ON_DEMAND_START_SECONDS if self._on_demand else 0)
        while proc.returncode is None:
            await asyncio.sleep(STALL_CHECK_SECONDS)
            last = await asyncio.to_thread(last_write, self._folder)
            quiet = time.time() - max(last or 0.0, since)
            if quiet > limit and proc.returncode is None:
                self.stalled = True
                self.stalls += 1
                _LOGGER.warning(
                    "Recorder %s wrote nothing for %d s although its stream is open - restarting",
                    self._cam_id,
                    quiet,
                )
                proc.kill()
                return

    async def _run(self) -> None:
        backoff = 2.0
        env = {**os.environ, "TZ": "UTC"}  # segment names are UTC
        while True:
            await asyncio.to_thread(self._folder.mkdir, parents=True, exist_ok=True)
            args = self._args()
            _LOGGER.debug("Starting recorder %s: %s", self._cam_id, ffmpeg_redacted(args))
            started = asyncio.get_running_loop().time()
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                self._on_status(self._cam_id, True)
                watch = asyncio.create_task(
                    self._watchdog(self._proc, time.time()), name=f"rec-watch-{self._cam_id}"
                )
                try:
                    _, stderr = await self._proc.communicate()
                finally:
                    watch.cancel()
            except asyncio.CancelledError:
                if self._proc and self._proc.returncode is None:
                    self._proc.terminate()
                    try:
                        await asyncio.wait_for(self._proc.wait(), 5)
                    except TimeoutError:
                        self._proc.kill()
                raise
            self._on_status(self._cam_id, False)
            message = [ffmpeg_tail(stderr or b"", 4)]
            if self.stalled:
                self.stalled = False  # the watchdog said so already
            else:
                _LOGGER.warning(
                    "Recorder %s stopped (%s), restarting",
                    self._cam_id,
                    ffmpeg_redacted([message[0]]),
                )
            if asyncio.get_running_loop().time() - started > 60:
                backoff = 2.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


async def grab_frame(url: str, timeout: float = 40) -> bytes:
    """Grab one JPEG frame from an RTSP stream."""
    args = [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-rtsp_transport",
        "tcp",
        "-i",
        url,
        "-an",
        "-frames:v",
        "1",
        "-q:v",
        "4",
        "-update",
        "1",  # one picture, not a numbered sequence
        "-f",
        "image2",
        "-c:v",
        "mjpeg",
        "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        data, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise TimeoutError(f"no picture within {timeout:.0f} s") from None
    if not data:
        _LOGGER.warning("Picture from the stream failed: %s", ffmpeg_tail(err))
        raise RuntimeError(ffmpeg_reason(err, "no frame received"))
    return data


async def scale_jpeg(data: bytes, width: int = 768) -> bytes:
    """Downscale a JPEG (tiles, AI pictures). Pillow in a thread, ffmpeg as fallback."""
    small = await asyncio.to_thread(pictures.scale, data, width)
    if small:
        return small
    args = [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "image2pipe",
        "-i",
        "pipe:0",
        "-vf",
        f"scale='min({width},iw)':-2",
        "-q:v",
        "5",
        "-update",
        "1",  # one picture, not a numbered sequence
        "-f",
        "image2",
        "-c:v",
        "mjpeg",
        "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await asyncio.wait_for(proc.communicate(data), 20)
    return out or data


def clip_listing(segments: list[Segment], start: float | None, end: float | None) -> str:
    """ffmpeg concat list - cut to [start, end] (inpoint / outpoint).

    Segments are whole (10 s by default): without the cut a clip began up to a
    segment before the alarm's pre-roll and showed an earlier moment than its
    picture. With stream copy the cut lands on the key frame before the in
    point - a second or two of extra lead at most.
    """
    lines = []
    for index, seg in enumerate(segments):
        lines.append(f"file '{seg.path.as_posix()}'")
        if index == 0 and start is not None and start - seg.start > 0.5:
            lines.append(f"inpoint {start - seg.start:.2f}")
        if index == len(segments) - 1 and end is not None and end > seg.start:
            lines.append(f"outpoint {end - seg.start:.2f}")
    return "\n".join(lines) + "\n"


async def build_clip(
    segments: list[Segment],
    target: Path,
    start: float | None = None,
    end: float | None = None,
) -> bool:
    """Concatenate segments into one MP4 without re-encoding (cut to [start, end])."""
    if not segments:
        return False
    await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
    listing = target.with_suffix(".txt")
    lines = clip_listing(segments, start, end)
    await asyncio.to_thread(listing.write_text, lines, "utf-8")
    tmp = target.with_suffix(".part.mp4")
    args = [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(listing),
        "-c",
        "copy",
        "-avoid_negative_ts",
        "make_zero",  # the lead before the in point starts at 0
        "-movflags",
        "+faststart",
        str(tmp),
    ]
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    await asyncio.to_thread(listing.unlink, True)
    if proc.returncode != 0:
        _LOGGER.warning(
            "Clip %s failed: %s", target.name, (err or b"").decode(errors="replace")[-300:]
        )
        await asyncio.to_thread(tmp.unlink, True)
        return False
    await asyncio.to_thread(os.replace, tmp, target)
    return True
