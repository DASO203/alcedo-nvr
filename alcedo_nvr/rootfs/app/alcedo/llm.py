"""Alarm review by a local vision language model (Ollama or OpenAI-compatible).

The model gets 1-4 downscaled frames of the alarm plus your instructions and
must answer with JSON. Nothing leaves your network unless you point the URL
somewhere else.
"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
import json
import logging
import re
import time
from typing import Any

import aiohttp

from .config import LlmConfig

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


class LlmReviewer:
    """Calls the configured local model."""

    def __init__(self, session: aiohttp.ClientSession, cfg: LlmConfig) -> None:
        self._session = session
        self._cfg = cfg
        self.last_error: str | None = None
        self.reviews = 0

    @property
    def enabled(self) -> bool:
        return self._cfg.enabled and bool(self._cfg.url and self._cfg.model)

    def _prompt(self, camera: str, trigger: str, n: int) -> str:
        template = SYSTEM_PROMPT.get(self._cfg.language, SYSTEM_PROMPT["en"])
        return template.format(n=n, camera=camera, trigger=trigger, rules=self._cfg.prompt)

    async def review(self, camera: str, trigger: str, images: list[bytes]) -> Verdict:
        """Review an alarm. Never raises - errors become a verdict with error set."""
        started = time.monotonic()
        prompt = self._prompt(camera, trigger, len(images))
        b64 = [base64.b64encode(img).decode() for img in images]
        timeout = aiohttp.ClientTimeout(total=self._cfg.timeout)
        try:
            if self._cfg.provider == "ollama":
                payload = {
                    "model": self._cfg.model,
                    "stream": False,
                    "format": VERDICT_SCHEMA,
                    "options": {"temperature": 0, "num_predict": 300},
                    "messages": [{"role": "user", "content": prompt, "images": b64}],
                }
                async with self._session.post(
                    f"{self._cfg.url}/api/chat", json=payload, timeout=timeout
                ) as resp:
                    resp.raise_for_status()
                    text = (await resp.json())["message"]["content"]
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
            self.last_error = None
            self.reviews += 1
            return Verdict(
                model=self._cfg.model, seconds=round(time.monotonic() - started, 1), **data
            )
        except Exception as err:
            self.last_error = f"{type(err).__name__}: {err}"[:200]
            _LOGGER.warning("LLM review failed (%s) - alarm is kept", self.last_error)
            return Verdict(
                alarm=True,
                confidence=0.0,
                objects=[],
                description="",
                model=self._cfg.model,
                seconds=round(time.monotonic() - started, 1),
                error=self.last_error,
            )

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
