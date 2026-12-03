"""Model layer: free-tier providers behind one interface, with fallback, caching and pacing.

Order: Gemini (JSON mode, vision) -> Groq -> OpenRouter, using whichever keys are set.
Every response is cached in Postgres by a hash of the request, so re-running a
remediation on unchanged code costs no model calls.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field

import httpx
from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, session_scope, utcnow

log = logging.getLogger(__name__)


class LLMUnavailable(RuntimeError):
    """No provider configured, or every provider failed."""


class LLMCache(Base):
    __tablename__ = "llm_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    response: Mapped[str] = mapped_column(Text)
    created_at = mapped_column(DateTime(timezone=True), default=utcnow)


class LLMCall(Base):
    """Every model request, for cost and reliability reporting."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    purpose: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    ok: Mapped[bool] = mapped_column(default=True)
    cached: Mapped[bool] = mapped_column(default=False)
    latency_ms: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at = mapped_column(DateTime(timezone=True), default=utcnow)


def _log_call(purpose: str, provider: str, model: str, ok: bool, cached: bool = False,
              latency_ms: int = 0, error: str | None = None) -> None:
    try:
        with session_scope() as s:
            s.add(LLMCall(purpose=purpose[:64], provider=provider, model=model[:128], ok=ok, cached=cached,
                          latency_ms=latency_ms, error=(error or "")[:500] or None))
    except Exception:  # noqa: BLE001 - logging must never break a run
        log.exception("could not log model call")


@dataclass
class LLMResult:
    data: dict
    provider: str
    model: str
    cached: bool
    latency_ms: int


class _Pacer:
    """Keeps at least `interval` seconds between calls to one provider (free-tier RPM limits)."""

    def __init__(self, interval: float):
        self.interval = interval
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self) -> None:
        with self.lock:
            delay = self.last + self.interval - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.last = time.monotonic()


@dataclass
class Provider:
    name: str
    model: str
    key: str
    vision: bool
    pacer: _Pacer = field(repr=False, default=None)

    def call(self, system: str, prompt: str, images: list[str]) -> dict:
        raise NotImplementedError


class RateLimited(RuntimeError):
    pass


def _parse_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("model did not return JSON")
    return json.loads(text[start : end + 1])


class NotFound(RuntimeError):
    pass


class Gemini(Provider):
    """Tries each configured Gemini model in turn; quotas are per model.

    A model that answers 404, 403 or a 429 with a zero or daily quota (for example a Pro
    model on a free key) is skipped for an hour instead of costing a request on every call.
    """

    skip_until: dict = {}

    def call(self, system, prompt, images):
        errors = []
        for model in [m.strip() for m in self.model.split(",") if m.strip()]:
            if self.skip_until.get(model, 0) > time.time():
                continue
            try:
                data = self._call_model(model, system, prompt, images)
                self.last_model = model
                return data
            except (RateLimited, NotFound) as exc:
                errors.append(str(exc))
                text = str(exc).lower()
                if isinstance(exc, NotFound) or "limit: 0" in text or "perday" in text or "403" in text:
                    self.skip_until[model] = time.time() + 3600
        raise RateLimited("; ".join(errors) or "every Gemini model is in its cool-down")

    def _call_model(self, model, system, prompt, images):
        parts = [{"text": prompt}] + [
            {"inlineData": {"mimeType": "image/png", "data": img}} for img in images
        ]
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        r = httpx.post(url, json=body, headers={"x-goog-api-key": self.key}, timeout=90)
        if r.status_code in (429, 503):
            raise RateLimited(f"{model} {r.status_code}: {r.text[:300]}")
        if r.status_code in (403, 404):
            raise NotFound(f"{model} not available ({r.status_code})")
        r.raise_for_status()
        cand = r.json()["candidates"][0]
        text = "".join(p.get("text", "") for p in cand["content"]["parts"])
        return _parse_json(text)


class OpenAICompatible(Provider):
    base_url: str = ""

    def call(self, system, prompt, images):
        body = {
            "model": self.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }
        r = httpx.post(
            f"{self.base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {self.key}"},
            timeout=90,
        )
        if r.status_code in (429, 503):
            raise RateLimited(f"{self.name} {r.status_code}")
        r.raise_for_status()
        return _parse_json(r.json()["choices"][0]["message"]["content"])


class Groq(OpenAICompatible):
    base_url = "https://api.groq.com/openai/v1"


class OpenRouter(OpenAICompatible):
    base_url = "https://openrouter.ai/api/v1"


def _providers() -> list[Provider]:
    out: list[Provider] = []
    if os.getenv("GEMINI_API_KEY"):
        out.append(Gemini("gemini", os.getenv("GEMINI_MODELS", "gemini-3.5-flash,gemini-3.1-flash-lite,gemini-2.5-flash"), os.environ["GEMINI_API_KEY"], True,
                          _Pacer(float(os.getenv("GEMINI_MIN_INTERVAL_S", "6.5")))))
    if os.getenv("GROQ_API_KEY"):
        out.append(Groq("groq", os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"), os.environ["GROQ_API_KEY"], False,
                        _Pacer(float(os.getenv("GROQ_MIN_INTERVAL_S", "2.5")))))
    if os.getenv("OPENROUTER_API_KEY"):
        out.append(OpenRouter("openrouter", os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free"),
                              os.environ["OPENROUTER_API_KEY"], False,
                              _Pacer(float(os.getenv("OPENROUTER_MIN_INTERVAL_S", "4")))))
    return out


_PROVIDERS: list[Provider] | None = None


def providers() -> list[Provider]:
    global _PROVIDERS
    if _PROVIDERS is None:
        _PROVIDERS = _providers()
    return _PROVIDERS


def available() -> bool:
    return bool(providers())


def _cache_key(system: str, prompt: str, images: list[str]) -> str:
    h = hashlib.sha256()
    for part in (system, prompt, *images):
        h.update(part.encode())
        h.update(b"\0")
    return h.hexdigest()


def complete_json(system: str, prompt: str, images: list[str] | None = None, purpose: str = "") -> LLMResult:
    images = images or []
    key = _cache_key(system, prompt, images)
    with session_scope() as s:
        hit = s.get(LLMCache, key)
        if hit:
            result = LLMResult(json.loads(hit.response), hit.provider, hit.model, True, 0)
    if hit:
        _log_call(purpose, result.provider, result.model, True, cached=True)
        return result

    chain = providers()
    if not chain:
        raise LLMUnavailable("no model API key configured (set GEMINI_API_KEY or GROQ_API_KEY)")
    errors = []
    for attempt in range(2):
        for p in chain:
            try:
                p.pacer.wait()
                t0 = time.monotonic()
                # Text-only fallbacks still get the full code context; only the image is dropped.
                data = p.call(system, prompt, images if p.vision else [])
                ms = int((time.monotonic() - t0) * 1000)
            except (RateLimited, httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
                log.warning("provider %s failed: %s", p.name, exc)
                errors.append(f"{p.name}: {exc}")
                _log_call(purpose, p.name, p.model, False, error=str(exc))
                continue
            model = getattr(p, "last_model", None) or p.model
            with session_scope() as s:
                s.merge(LLMCache(key=key, provider=p.name, model=model, response=json.dumps(data)))
            _log_call(purpose, p.name, model, True, latency_ms=ms)
            return LLMResult(data, p.name, model, False, ms)
        if attempt == 0:
            time.sleep(15)  # every provider failed: back off once, then try the chain again
    raise LLMUnavailable("; ".join(errors[-3:]))
