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

# models that must recognise the person in the test picture (the smallest ones only warn)
STRICT = {"standard", "qwen25vl_3b", "qwen35_2b", "qwen35_4b"}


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


async def main(url: str, model: str) -> None:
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

        # raw answers (diagnostics): with and without the JSON schema
        import base64

        b64 = base64.b64encode(picture()).decode()
        from alcedo.llm import VERDICT_SCHEMA

        for fmt in (
            {"type": "json_schema", "json_schema": {"name": "verdict", "schema": VERDICT_SCHEMA}},
            None,
        ):
            payload = {
                "model": "alcedo-ai",
                "temperature": 0,
                "max_tokens": 300,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Describe the picture. Answer ONLY with JSON "
                                '{"alarm": bool, "confidence": 0-1, "objects": [], '
                                '"description": "one sentence"}',
                            },
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                            },
                        ],
                    }
                ],
            }
            if fmt:
                payload["response_format"] = fmt
            t0 = time.time()
            async with session.post(f"{url}/v1/chat/completions", json=payload) as r:
                data = await r.json(content_type=None)
            choice = (data.get("choices") or [{}])[0]
            print(
                "raw",
                "schema" if fmt else "plain",
                r.status,
                f"{time.time() - t0:.1f}s",
                choice.get("finish_reason"),
                repr((choice.get("message") or {}).get("content"))[:400],
                json.dumps(data.get("error"))[:300] if data.get("error") else "",
                flush=True,
            )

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
        person = "person" in " ".join(verdict.objects).lower()
        print(
            f"decision: person seen={person}, alarm={verdict.alarm} (rule: alarm only for people)"
        )
        if model in STRICT and not person:
            raise SystemExit(f"model '{model}' did not recognise the person")
        if not person:
            print(f"WARNING: model '{model}' did not recognise the person", flush=True)
        echo = verdict.description.lower().strip(" .") in ("one short sentence", "one sentence")
        if echo:
            print(
                f"WARNING: model '{model}' copied the placeholder instead of describing", flush=True
            )
            if model in STRICT:
                raise SystemExit(f"model '{model}' did not describe the picture")

        # model management (port 8081): the active model is listed as installed
        manage = url.rsplit(":", 1)[0] + ":8081"
        async with session.get(f"{manage}/models") as r:
            info = await r.json(content_type=None)
        print("models:", json.dumps(info)[:600], flush=True)
        expected = {"standard": "qwen25vl_3b"}.get(model, model)
        if info.get("active") != expected or expected not in info.get("installed", {}):
            raise SystemExit(f"management API does not list {expected} as active and installed")
        async with session.delete(f"{manage}/models/{expected}") as r:
            if r.status != 409:
                raise SystemExit(f"the model in use could be uninstalled (HTTP {r.status})")
        print("management API ok", flush=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "small"))
