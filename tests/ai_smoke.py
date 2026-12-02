"""End-to-end check of the Alcedo AI companion (run in CI against the built container).

1. waits until the container downloaded its model and the AI engine is ready
2. reviews a picture with Alcedo's own reviewer (OpenAI-compatible path)

Usage: python tests/ai_smoke.py http://127.0.0.1:8080
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import sys
import time

import aiohttp
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).parents[1] / "alcedo_nvr" / "rootfs" / "app"))

from alcedo.config import LlmConfig
from alcedo.llm import LlmReviewer


def picture() -> bytes:
    """A simple scene: a person (head + body) in front of a garage."""
    img = Image.new("RGB", (768, 432), (90, 140, 200))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 300, 768, 432], fill=(70, 110, 60))
    draw.rectangle([80, 140, 330, 300], fill=(150, 150, 160))
    draw.ellipse([470, 120, 530, 180], fill=(230, 190, 160))
    draw.rectangle([460, 180, 540, 330], fill=(40, 60, 140))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


async def main(url: str) -> None:
    async with aiohttp.ClientSession() as session:
        started, last = time.time(), None
        while True:
            try:
                async with session.get(
                    f"{url}/health", timeout=aiohttp.ClientTimeout(total=5)
                ) as r:
                    body = await r.json(content_type=None)
                    if r.status == 200:
                        break
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                body = {"status": f"not reachable ({type(err).__name__})"}
            if body != last:
                print("health:", json.dumps(body)[:200], flush=True)
                last = body
            if time.time() - started > 1500:
                raise SystemExit("Alcedo AI did not become ready in time")
            await asyncio.sleep(5)
        print(f"ready after {time.time() - started:.0f} s", flush=True)

        cfg = LlmConfig(
            enabled=True,
            provider="openai",
            url=url,
            model="alcedo-ai",
            language="en",
            prompt="Alarm only for people. Ignore animals and shadows.",
            frames=1,
            min_confidence=0.6,
            timeout=600,
        )
        reviewer = LlmReviewer(session, cfg)
        verdict = await reviewer.review("Driveway", "motion", [picture()])
        print("verdict:", verdict.as_dict(), flush=True)
        if verdict.error:
            raise SystemExit(f"review failed: {verdict.error}")
        if not verdict.description:
            raise SystemExit("the model returned no description")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
