"""Privacy masks that can depend on where a PTZ camera is pointing.

Masks built into cameras (e.g. Reolink) are attached to the image: when the
camera turns, the black area turns with it and covers something else. Alcedo
masks can instead be bound to an *orientation* (pan / tilt / zoom position or
a preset). They are only applied while the camera points there.

Masks are applied everywhere Alcedo produces pictures: live view, snapshots,
picture series, the frames the AI sees, the motion detection and - unless
switched off - recordings (which then have to be re-encoded).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from . import pictures
from .media import FFMPEG


@dataclass(frozen=True, slots=True)
class Position:
    """Where a PTZ camera points. Unknown values are None."""

    pan: float | None = None
    tilt: float | None = None
    zoom: float | None = None
    preset: str | None = None  # last preset moved to via Alcedo (INSTAR: only source)
    # turned by hand via Alcedo since the last preset: the camera does not point at
    # a saved orientation any more (for cameras that do not report pan / tilt)
    away: bool = False

    @property
    def known(self) -> bool:
        return self.pan is not None or self.preset is not None or self.away


@dataclass(frozen=True, slots=True)
class Mask:
    id: str
    name: str
    rects: tuple[tuple[float, float, float, float], ...]
    view: dict[str, Any] | None = field(default=None, hash=False, compare=False)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Mask:
        return cls(
            id=raw["id"],
            name=raw.get("name", ""),
            rects=tuple(tuple(r) for r in raw["rects"]),  # type: ignore[misc]
            view=raw.get("view"),
        )


def view_matches(view: dict[str, Any], pos: Position) -> bool:
    """Is the camera at the orientation *view*?"""
    if "pan" in view and pos.pan is not None:
        tol = float(view.get("tolerance", 40))
        if abs(pos.pan - view["pan"]) > tol:
            return False
        if "tilt" in view and pos.tilt is not None and abs(pos.tilt - view["tilt"]) > tol:
            return False
        if "zoom" in view and pos.zoom is not None:
            # zoom units are coarser; allow a bit more
            return abs(pos.zoom - view["zoom"]) <= max(tol, 2)
        return True
    if "preset" in view and pos.preset is not None:
        return str(view["preset"]) == str(pos.preset)
    return False  # turned away (or bound to pan / tilt the camera does not report)


def active_masks(
    masks: tuple[Mask, ...],
    pos: Position | None,
    unknown_policy: str = "apply",
    scene: dict[str, bool] | None = None,
) -> tuple[Mask, ...]:
    """Masks that apply right now.

    Masks without a view always apply. Bound masks apply when the camera is
    at their view: by the pan / tilt the camera reports, else by its picture
    (``scene``: zone id -> the camera looks at the zone's scene, see
    scene.py), else by the preset Alcedo moved it to. While nothing is known,
    ``unknown_policy`` decides ("apply" = better too much black than too little).
    """
    out = []
    for mask in masks:
        if mask.view is None:
            hit = True
        elif pos is not None and pos.pan is not None and "pan" in mask.view:
            hit = view_matches(mask.view, pos)
        elif scene and mask.id in scene:
            hit = scene[mask.id]
        elif pos is None or not pos.known:
            hit = unknown_policy == "apply"
        else:
            hit = view_matches(mask.view, pos)
        if hit:
            out.append(mask)
    return tuple(out)


def drawbox_filter(masks: tuple[Mask, ...]) -> str:
    """ffmpeg filter chain that blacks out all rectangles (resolution independent)."""
    boxes = [
        f"drawbox=x=iw*{x}:y=ih*{y}:w=iw*{w}:h=ih*{h}:color=black:t=fill"
        for mask in masks
        for x, y, w, h in mask.rects
    ]
    return ",".join(boxes)


async def mask_jpeg(data: bytes, masks: tuple[Mask, ...], timeout: float = 10) -> bytes:
    """Black out the masks in a JPEG picture (Pillow in a thread, ffmpeg as fallback)."""
    chain = drawbox_filter(masks)
    if not chain:
        return data
    rects = [r for m in masks for r in m.rects]
    done = await asyncio.to_thread(pictures.black_out, data, rects)
    if done:
        return done
    proc = await asyncio.create_subprocess_exec(
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "image2pipe",
        "-i",
        "pipe:0",
        "-vf",
        chain,
        "-frames:v",
        "1",
        "-q:v",
        "3",
        "-f",
        "image2",
        "-c:v",
        "mjpeg",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), timeout)
    except TimeoutError:
        proc.kill()
        raise
    if not out:
        # Never hand out an unmasked picture when masking failed.
        raise RuntimeError("masking the picture failed")
    return out
