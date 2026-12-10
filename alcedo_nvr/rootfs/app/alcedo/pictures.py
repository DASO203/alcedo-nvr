"""Fast JPEG work inside Python (Pillow) - no ffmpeg process per picture.

Scaling a camera picture for a dashboard tile used to start ffmpeg (process
start, full decode, encode): a second and more on a small machine, for every
new picture of every camera. Pillow decodes a JPEG directly at 1/2, 1/4 or
1/8 of its size ("draft" mode) - a 4K picture becomes a tile in a few
milliseconds. Without Pillow (or for a picture it cannot read) the callers
fall back to ffmpeg, so nothing depends on it.
"""

from __future__ import annotations

from io import BytesIO
import logging
import math
from typing import Any

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover - Pillow is in the app image
    Image = ImageDraw = None  # type: ignore[assignment]

_LOGGER = logging.getLogger(__name__)
AVAILABLE = Image is not None


def _encode(image: Any, quality: int) -> bytes:
    out = BytesIO()
    image.save(out, "JPEG", quality=quality)
    return out.getvalue()


def scale(data: bytes, width: int, quality: int = 80) -> bytes | None:
    """JPEG no wider than *width* (None: Pillow is missing or cannot read it)."""
    if not AVAILABLE:
        return None
    try:
        with Image.open(BytesIO(data)) as im:
            if im.width <= width:
                return data
            height = max(2, round(im.height * width / im.width) // 2 * 2)
            im.draft("RGB", (width, height))  # JPEG: decode at a fraction of the size
            small = im.convert("RGB").resize((width, height), Image.Resampling.BILINEAR)
            return _encode(small, quality)
    except Exception as err:
        _LOGGER.debug("Pillow could not scale a picture: %s", err)
        return None


def black_out(
    data: bytes, rects: list[tuple[float, float, float, float]], quality: int = 85
) -> bytes | None:
    """Black rectangles (relative 0..1) over a JPEG (None: let ffmpeg try)."""
    if not AVAILABLE:
        return None
    try:
        with Image.open(BytesIO(data)) as im:
            pic = im.convert("RGB")
        w, h = pic.size
        draw = ImageDraw.Draw(pic)
        for x, y, rw, rh in rects:
            # floor the start, ceil the end: never a visible line at the edge
            box = (
                math.floor(x * w),
                math.floor(y * h),
                math.ceil((x + rw) * w) - 1,
                math.ceil((y + rh) * h) - 1,
            )
            draw.rectangle(box, fill=(0, 0, 0))
        return _encode(pic, quality)
    except Exception as err:
        _LOGGER.debug("Pillow could not mask a picture: %s", err)
        return None
