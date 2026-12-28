"""Alarm review by a local vision language model (Ollama or OpenAI-compatible).

The model gets 1-4 downscaled frames of the alarm plus your instructions and
must answer with JSON. Nothing leaves your network unless you point the URL
somewhere else.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import asdict, dataclass
import json
import logging
import re
import time
from typing import Any

import aiohttp

from .config import LlmConfig
from .media import scale_jpeg

_LOGGER = logging.getLogger(__name__)

# Field order matters with structured output: the model writes what it sees
# first and decides about the alarm afterwards (deciding first gives worse answers).
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "objects": {"type": "array", "items": {"type": "string"}},
        "alarm": {"type": "boolean"},
        "confidence": {"type": "number"},
    },
    "required": ["description", "objects", "alarm", "confidence"],
}

SYSTEM_PROMPT = {
    # No example values: small models copy them instead of looking at the picture.
    "de": (
        "Du prüfst Alarme einer Überwachungskamera. Du bekommst {n} Bild(er) der Kamera "
        "'{camera}', ausgelöst durch '{trigger}'. Regeln des Nutzers: {rules}\n"
        "Schau dir das Bild genau an und antworte als JSON mit diesen Feldern: "
        "description = was auf dem Bild tatsächlich passiert, in einem kurzen deutschen Satz; "
        "objects = Liste der Dinge, die du siehst (z. B. Person, Auto, Katze); "
        "alarm = true, wenn auf dem Bild etwas zu sehen ist, wofür die Regeln einen Alarm "
        "verlangen (Beispiel: Regel 'Alarm nur bei Personen' und eine Person ist zu sehen "
        "-> true), sonst false; "
        "confidence = wie sicher du dir bist, von 0 bis 1."
    ),
    "en": (
        "You review alarms of a security camera. You get {n} image(s) of camera "
        "'{camera}', triggered by '{trigger}'. User rules: {rules}\n"
        "Look at the picture carefully and answer as JSON with these fields: "
        "description = what is actually happening in the picture, one short sentence; "
        "objects = list of the things you see (e.g. person, car, cat); "
        "alarm = true if the picture shows something the rules want an alarm for "
        "(example: rule 'alarm only for people' and a person is visible -> true), "
        "otherwise false; "
        "confidence = how sure you are, from 0 to 1."
    ),
}


@dataclass(slots=True)
class Verdict:
    """Result of the review."""

    alarm: bool
    confidence: float
    objects: list[str]
    description: str
    model: str
    seconds: float
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_verdict(text: str) -> dict[str, Any]:
    """Extract and validate the JSON object from a model answer."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON in answer")
    data = json.loads(match.group(0))
    alarm = data.get("alarm")
    if isinstance(alarm, str):
        alarm = alarm.strip().lower() in ("true", "yes", "ja", "1")
    try:
        confidence = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0.0
    objects = data.get("objects") or []
    if not isinstance(objects, list):
        objects = [str(objects)]
    return {
        "alarm": bool(alarm),
        "confidence": max(0.0, min(1.0, confidence)),
        "objects": [str(o)[:40] for o in objects][:10],
        "description": str(data.get("description", ""))[:300],
    }


BUILTIN_MIN_TIMEOUT = 300  # s: Alcedo AI runs on the CPU of the Home Assistant machine
QUEUE_LIMIT = 900  # s: a review that waited this long for its turn is given up
IMAGE_WIDTH = 768
LIGHT_WIDTH = 512  # light reviews: 1 picture, smaller - about a third of the work
BUILTIN_WIDTH = 640  # Alcedo AI (CPU): about 30 % less work than 768 px
BUILTIN_LIGHT_WIDTH = 448
PAUSE = 3600  # s: even a light review ran out of time - no reviews for this long
SLOW_SHARE = 0.5  # a review that needs half of the time limit switches to light reviews
FAST_SHARE = 0.15  # ... and this many light reviews in a row this fast switch back
FAST_STREAK = 10


class LlmReviewer:
    """Calls the configured local model.

    One review at a time: a local model works on one request anyway, and the
    time limit should count the work, not the wait behind other alarms. On a
    slow computer (a review needs half of the time limit, or runs out of it)
    the reviews become *light*: one smaller picture instead of several. When
    even a light review runs out of time, reviews pause for an hour: the AI
    would only keep the CPU busy that the recordings need (alarms are kept).
    """

    def __init__(self, session: aiohttp.ClientSession, cfg: LlmConfig) -> None:
        self._session = session
        self._cfg = cfg
        self._turn = asyncio.Lock()
        self.last_error: str | None = None
        self.last_seconds: float | None = None
        self.light = False
        self._fast = 0  # light reviews in a row that were fast
        self._paused_until = 0.0  # monotonic
        self.reviews = 0
        # what the AI server does right now (checked regularly, shown in the web UI):
        # checking | ready | loading | unreachable | model_missing
        self.state = "checking"
        self.state_detail = ""

    @property
    def enabled(self) -> bool:
        return self._cfg.enabled and bool(self._cfg.url and self._cfg.model)

    @property
    def builtin(self) -> bool:
        return self._cfg.model == "alcedo-ai" or "alcedo-ai" in self._cfg.url

    @property
    def timeout(self) -> int:
        """Seconds one review may take (Alcedo AI: at least 5 minutes)."""
        return max(self._cfg.timeout, BUILTIN_MIN_TIMEOUT) if self.builtin else self._cfg.timeout

    @property
    def paused(self) -> bool:
        """Too slow: even a light review ran out of time (reviews pause for an hour)."""
        return time.monotonic() < self._paused_until

    @property
    def frames(self) -> int:
        """Pictures per review (light reviews: one)."""
        return 1 if self.light else self._cfg.frames

    @property
    def image_width(self) -> int:
        """Picture width for the model (Alcedo AI runs on the CPU: a bit smaller)."""
        if self.light:
            return BUILTIN_LIGHT_WIDTH if self.builtin else LIGHT_WIDTH
        return BUILTIN_WIDTH if self.builtin else IMAGE_WIDTH

    def _pace(self, seconds: float, timed_out: bool) -> None:
        """Switch light reviews on for a slow computer - and off again when it is fast."""
        limit = self.timeout
        if timed_out or seconds >= SLOW_SHARE * limit:
            self._fast = 0
            if not self.light:
                self.light = True
                _LOGGER.info(
                    "AI review took %.0f s (limit %d s) - one smaller picture from now on",
                    seconds,
                    limit,
                )
        elif self.light and seconds < FAST_SHARE * limit:
            self._fast += 1
            if self._fast >= FAST_STREAK:
                self.light, self._fast = False, 0
                _LOGGER.info("AI reviews are fast again - back to %d pictures", self._cfg.frames)
        else:
            self._fast = 0

    async def probe(self) -> str:
        """Is the AI server up, and does it have the model? Updates state (never raises)."""
        if not self.enabled:
            self.state, self.state_detail = "off", ""
            return self.state
        url = self._cfg.url.rstrip("/")
        ollama = self._cfg.provider == "ollama"
        path = "/api/tags" if ollama else "/v1/models"
        try:
            async with self._session.get(
                f"{url}{path}", timeout=aiohttp.ClientTimeout(total=8)
            ) as resp:
                data = await resp.json(content_type=None)
                status = resp.status
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            self.state = "unreachable"
            self.state_detail = f"{url} does not answer ({type(err).__name__})"
            return self.state
        data = data if isinstance(data, dict) else {}
        if status == 503:  # llama.cpp / Alcedo AI: still downloading or loading the model
            self.state = "loading"
            if data.get("status") == "downloading" and data.get("total"):
                pct = round(100 * (data.get("completed") or 0) / data["total"])
                self.state_detail = f"downloading the model ({pct} %)"
            elif data.get("status") == "error":
                self.state = "unreachable"
                self.state_detail = str(data.get("detail") or "the AI engine reports an error")
            else:
                self.state_detail = "loading the model"
            return self.state
        if status != 200:
            self.state, self.state_detail = "unreachable", f"{url} answers {status}"
            return self.state
        items = data.get("models" if ollama else "data") or []
        names = {str(m.get("name") or m.get("model") or m.get("id") or "") for m in items}
        want = self._cfg.model
        if ollama and ":" not in want:
            want = f"{want}:latest"
        if names and want not in names and self._cfg.model not in names:
            self.state, self.state_detail = "model_missing", f"model {self._cfg.model} not found"
            return self.state
        self.state, self.state_detail = "ready", ""
        return self.state

    def _prompt(self, camera: str, trigger: str, n: int) -> str:
        template = SYSTEM_PROMPT.get(self._cfg.language, SYSTEM_PROMPT["en"])
        return template.format(n=n, camera=camera, trigger=trigger, rules=self._cfg.prompt)

    async def review(self, camera: str, trigger: str, images: list[bytes]) -> Verdict:
        """Review an alarm. Never raises - errors become a verdict with error set.

        Reviews run one after the other; a review that runs out of time is
        repeated once as a light review (one smaller picture).
        """
        if self.paused:
            return self._skipped()
        try:
            await asyncio.wait_for(self._turn.acquire(), QUEUE_LIMIT)
        except TimeoutError:
            return self._failed("TimeoutError", "the AI is busy with other alarms", 0.0)
        try:
            if self.paused:  # paused while this review waited for its turn
                return self._skipped()
            verdict = await self._review_once(camera, trigger, images)
            if self._timed_out(verdict):
                light_before = self.light
                self._pace(self.timeout, timed_out=True)
                if not light_before and images:
                    _LOGGER.info("AI review of %s ran out of time - trying a light review", camera)
                    small = await scale_jpeg(images[0], self.image_width)
                    verdict = await self._review_once(camera, trigger, [small])
                if self._timed_out(verdict):
                    self._paused_until = time.monotonic() + PAUSE
                    self.last_error = (
                        f"too slow: even one small picture took over {self.timeout} s - "
                        f"reviews paused for {PAUSE // 60} min, alarms are kept"
                    )
                    _LOGGER.warning(
                        "AI review is too slow for this computer - paused for %d min "
                        "(the recordings need the CPU). Run the AI on a faster computer "
                        "or switch AI review off.",
                        PAUSE // 60,
                    )
                    verdict.error = self.last_error
            return verdict
        finally:
            self._turn.release()

    @staticmethod
    def _timed_out(verdict: Verdict) -> bool:
        return bool(verdict.error and verdict.error.startswith("TimeoutError"))

    def _skipped(self) -> Verdict:
        """Paused: no review, the alarm is kept (last_error keeps the reason)."""
        return Verdict(
            alarm=True,
            confidence=0.0,
            objects=[],
            description="",
            model=self._cfg.model,
            seconds=0.0,
            error=self.last_error or "AI review paused",
        )

    def _failed(self, kind: str, message: str, seconds: float) -> Verdict:
        self.last_error = f"{kind}: {message}"[:200]
        _LOGGER.warning("LLM review failed (%s) - alarm is kept", self.last_error)
        return Verdict(
            alarm=True,
            confidence=0.0,
            objects=[],
            description="",
            model=self._cfg.model,
            seconds=round(seconds, 1),
            error=self.last_error,
        )

    async def _review_once(self, camera: str, trigger: str, images: list[bytes]) -> Verdict:
        started = time.monotonic()
        prompt = self._prompt(camera, trigger, len(images))
        b64 = [base64.b64encode(img).decode() for img in images]
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            if self._cfg.provider == "ollama":
                payload = {
                    "model": self._cfg.model,
                    "stream": False,
                    "format": VERDICT_SCHEMA,
                    # answer at once: thinking models (Qwen3.5, Gemma 4) would spend
                    # time and the token budget on "thinking" first
                    "think": False,
                    "options": {"temperature": 0, "num_predict": 300},
                    "messages": [{"role": "user", "content": prompt, "images": b64}],
                }
                text = await self._ollama(payload, timeout)
            else:
                content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
                content += [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}}
                    for b in b64
                ]
                payload = {
                    "model": self._cfg.model,
                    "temperature": 0,
                    "max_tokens": 300,  # a verdict is short; stops runaway answers
                    "messages": [{"role": "user", "content": content}],
                    # structured output: llama.cpp (Alcedo AI), LM Studio, vLLM ... answer
                    # with exactly this JSON; servers without support get the plain request
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": "verdict", "schema": VERDICT_SCHEMA},
                    },
                }
                text = await self._openai(payload, timeout)
            data = parse_verdict(text)
            seconds = time.monotonic() - started
            self.last_error = None
            self.last_seconds = round(seconds, 1)
            self.reviews += 1
            self._pace(seconds, timed_out=False)
            return Verdict(model=self._cfg.model, seconds=round(seconds, 1), **data)
        except TimeoutError:
            seconds = time.monotonic() - started
            return self._failed("TimeoutError", f"no answer within {self.timeout} s", seconds)
        except Exception as err:
            return self._failed(type(err).__name__, str(err), time.monotonic() - started)

    async def _ollama(self, payload: dict[str, Any], timeout: aiohttp.ClientTimeout) -> str:
        url = f"{self._cfg.url}/api/chat"
        async with self._session.post(url, json=payload, timeout=timeout) as resp:
            if resp.status == 400 and "think" in payload:
                # older Ollama, or a model that cannot think: ask without the switch
                retry = {k: v for k, v in payload.items() if k != "think"}
                return await self._ollama(retry, timeout)
            resp.raise_for_status()
            return (await resp.json())["message"]["content"]

    async def _openai(self, payload: dict[str, Any], timeout: aiohttp.ClientTimeout) -> str:
        url = f"{self._cfg.url}/v1/chat/completions"
        async with self._session.post(url, json=payload, timeout=timeout) as resp:
            if resp.status in (400, 422) and "response_format" in payload:
                retry = {k: v for k, v in payload.items() if k != "response_format"}
                return await self._openai(retry, timeout)
            resp.raise_for_status()
            return (await resp.json())["choices"][0]["message"]["content"]

    def is_confirmed(self, verdict: Verdict) -> bool:
        """An alarm counts as confirmed if the model says so with enough confidence.

        If the model failed, the alarm is treated as confirmed (fail-safe:
        better one false alarm than a missed burglary).
        """
        if verdict.error:
            return True
        return verdict.alarm and verdict.confidence >= self._cfg.min_confidence
