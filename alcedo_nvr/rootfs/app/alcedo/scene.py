"""Is a PTZ camera still looking at the scene a privacy zone was bound to?

Many PTZ cameras (several Reolink models, INSTAR) do not report where they
point. Turned in the camera's own app, by auto tracking or a patrol, Alcedo
would not notice - a zone bound to an orientation stayed on the same spot of
the picture and covered something else.

So Alcedo keeps a tiny grey picture (64x36) of the scene each bound zone
belongs to - taken when the zone is saved, or when Alcedo moved the camera to
the zone's preset - and compares the camera's picture with it once a second
(sub stream, negligible CPU):

* the picture clearly differs for a few seconds -> the camera turned away,
  the zone switches off;
* the picture matches again -> the zone switches on.

The comparison is a normalised correlation: brightness and contrast (day,
night, IR) hardly matter, a different scene does. The areas of the privacy
zones themselves are left out - also of the stored pictures.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from pathlib import Path
import time

import numpy as np

from .masks import Mask
from .media import FFMPEG, ffmpeg_redacted

_LOGGER = logging.getLogger(__name__)

SCENES = Path("/data/scenes")
WIDTH, HEIGHT = 64, 36
FRAME_BYTES = WIDTH * HEIGHT
MATCH = 0.6  # this similar: the camera looks at the zone's scene
AWAY = 0.3  # less similar than this: it looks somewhere else
MATCH_FRAMES = 2  # seconds in a row
AWAY_FRAMES = 4  # seconds in a row (a passing truck must not switch a zone off)
# camera id -> zone id -> take the zone's scene not before this time.monotonic()
# (module level: survives the restart of the camera workers after saving zones)
PENDING: dict[str, dict[str, float]] = {}
STILL = 0.9  # consecutive pictures this similar: the camera stopped moving
FOLLOW = 0.02  # a matching picture slowly updates the stored one (daylight, seasons)


def take_scene(cam_id: str, zone_ids: list[str], delay: float = 0.0) -> None:
    """Take the scene of these zones as soon as the camera stands still."""
    when = time.monotonic() + delay
    PENDING.setdefault(cam_id, {}).update(dict.fromkeys(zone_ids, when))


def has_scene(cam_id: str, zone_id: str, folder: Path = SCENES) -> bool:
    return (folder / f"{cam_id}-{zone_id}.npy").exists()


def keep_area(masks: tuple[Mask, ...]) -> np.ndarray:
    """Boolean HEIGHT x WIDTH array: True outside of all zones (with a margin)."""
    keep = np.ones((HEIGHT, WIDTH), dtype=bool)
    for mask in masks:
        for x, y, w, h in mask.rects:
            x0, y0 = max(0, int(x * WIDTH) - 1), max(0, int(y * HEIGHT) - 1)
            x1, y1 = min(WIDTH, int((x + w) * WIDTH) + 2), min(HEIGHT, int((y + h) * HEIGHT) + 2)
            keep[y0:y1, x0:x1] = False
    return keep


def similarity(a: np.ndarray, b: np.ndarray, keep: np.ndarray) -> float:
    """Normalised correlation of two grey pictures (-1..1), zones left out."""
    va, vb = a[keep].astype(np.float32), b[keep].astype(np.float32)
    if va.size < 50:
        return 1.0  # (almost) all of the picture is a zone: nothing to compare
    va -= va.mean()
    vb -= vb.mean()
    denom = float(np.sqrt((va * va).sum() * (vb * vb).sum()))
    if denom < 1e-3:
        return 0.0 if (va.std() < 1) != (vb.std() < 1) else 1.0  # uniform (lens covered)
    return float((va * vb).sum() / denom)


class SceneJudge:
    """Pure logic (testable): pictures in, "at the zone's scene?" per zone out."""

    def __init__(self, masks: tuple[Mask, ...], refs: dict[str, np.ndarray]) -> None:
        self.bound = {m.id for m in masks if m.view}
        self.keep = keep_area(masks)
        self.refs = {k: v for k, v in refs.items() if k in self.bound}
        self.state: dict[str, bool] = {}  # zone id -> camera looks at its scene
        self._count: dict[str, int] = {}
        self._last: np.ndarray | None = None
        self.still = 0  # pictures in a row without camera movement

    def blank(self, frame: np.ndarray) -> np.ndarray:
        """The picture without the zones (also what is stored)."""
        out = frame.astype(np.float32)
        out[~self.keep] = 0
        return out

    def capture(self, zone_id: str, frame: np.ndarray) -> np.ndarray:
        ref = self.blank(frame)
        self.refs[zone_id] = ref
        self.state[zone_id] = True
        self._count[zone_id] = 0
        return ref

    def feed(self, frame: np.ndarray) -> bool:
        """One picture; True when a zone's state changed."""
        pic = frame.astype(np.float32)
        if self._last is not None and similarity(pic, self._last, self.keep) >= STILL:
            self.still += 1
        else:
            self.still = 0
        self._last = pic
        changed = False
        for zone_id, ref in self.refs.items():
            sim = similarity(pic, ref, self.keep)
            count = self._count.get(zone_id, 0)
            if sim >= MATCH:
                count = max(count, 0) + 1
                if count >= MATCH_FRAMES and self.state.get(zone_id) is not True:
                    self.state[zone_id], changed = True, True
                if self.state.get(zone_id) and self.still >= 2:
                    self.refs[zone_id] = (1 - FOLLOW) * ref + FOLLOW * self.blank(pic)
            elif sim < AWAY:
                count = min(count, 0) - 1
                if count <= -AWAY_FRAMES and self.state.get(zone_id) is not False:
                    self.state[zone_id], changed = False, True
            else:
                count = 0
            self._count[zone_id] = count
        return changed


class SceneWatch:
    """Reads the camera's sub stream once a second and tells the tracker."""

    def __init__(
        self,
        cam_id: str,
        url: str,
        masks: tuple[Mask, ...],
        folder: Path,
        on_change: Callable[[dict[str, bool]], None],
        pending: dict[str, float],
    ) -> None:
        self._cam_id = cam_id
        self._url = url
        self._folder = folder
        self._on_change = on_change
        # zone id -> take its scene not before this time.monotonic() (shared, live)
        self._pending = pending
        self.judge = SceneJudge(masks, self._load(masks))
        self._task: asyncio.Task | None = None

    def _path(self, zone_id: str) -> Path:
        return self._folder / f"{self._cam_id}-{zone_id}.npy"

    def _load(self, masks: tuple[Mask, ...]) -> dict[str, np.ndarray]:
        refs = {}
        for mask in masks:
            if mask.view and self._path(mask.id).exists():
                try:
                    ref = np.load(self._path(mask.id))
                    if ref.shape == (HEIGHT, WIDTH):
                        refs[mask.id] = ref.astype(np.float32)
                except (OSError, ValueError):
                    pass
        return refs

    def _save(self, zone_id: str, ref: np.ndarray) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        np.save(self._path(zone_id), ref.astype(np.float16))

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"scene-{self._cam_id}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def handle(self, frame: np.ndarray) -> None:
        judge = self.judge
        changed = judge.feed(frame)
        # take the scene of a zone just saved / a preset just reached - once the
        # camera stands still
        now = time.monotonic()
        for zone_id, after in list(self._pending.items()):
            if zone_id in judge.bound and now >= after and judge.still >= 2:
                del self._pending[zone_id]
                self._save(zone_id, judge.capture(zone_id, frame))
                _LOGGER.info("Camera %s: scene of privacy zone %s saved", self._cam_id, zone_id)
                changed = True
        if changed:
            self._on_change(dict(judge.state))

    async def _run(self) -> None:
        args = [
            FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-rtsp_transport",
            "tcp",
            "-skip_frame",
            "nokey",  # key frames only (every 1-4 s): a fraction of the decoding work
            "-i",
            self._url,
            "-an",
            "-vf",
            f"fps=1,scale={WIDTH}:{HEIGHT},format=gray",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
        backoff = 5.0
        while True:
            _LOGGER.debug("Scene watch %s: %s", self._cam_id, ffmpeg_redacted(args))
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
            )
            try:
                assert proc.stdout is not None
                while True:
                    raw = await proc.stdout.readexactly(FRAME_BYTES)
                    self.handle(np.frombuffer(raw, dtype=np.uint8).reshape(HEIGHT, WIDTH))
                    backoff = 5.0
            except asyncio.IncompleteReadError:
                _LOGGER.debug("Scene watch %s: stream ended, restarting", self._cam_id)
            except asyncio.CancelledError:
                proc.kill()
                raise
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 120)
