"""Model layer: free-tier providers behind one interface, with fallback, caching and pacing.

Order: Gemini (JSON mode, vision; several models) -> Groq -> OpenRouter, using whichever keys are set.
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


# One slow request must not hold a run for long: fixes usually take 5-20 s.
TIMEOUT = httpx.Timeout(float(os.getenv("LLM_TIMEOUT_S", "45")), connect=10)
OVERLOAD_COOLDOWN_S = 120
ATTEMPTS = 3  # passes over the whole provider chain, with a pause between them


class Gemini(Provider):
    """Tries each configured Gemini model in turn; quotas are per model.

    A model that is gone or has no quota left today (404, 403, a 429 naming a zero or daily
    limit, for example a Pro model on a free key) is skipped for an hour. A model that is
    overloaded (503, a per-minute 429, a timeout) moves to the back of the list for two
    minutes, so the next call starts with a model that answered instead of waiting on it again.
    """

    skip_until: dict = {}
    demoted_until: dict = {}

    def order(self) -> list[str]:
        now = time.time()
        models = [m.strip() for m in self.model.split(",") if m.strip()]
        usable = [m for m in models if self.skip_until.get(m, 0) <= now]
        return sorted(usable, key=lambda m: self.demoted_until.get(m, 0) > now)  # stable: keeps preference order

    def call(self, system, prompt, images):
        errors = []
        for model in self.order():
            try:
                data = self._call_model(model, system, prompt, images)
            except NotFound as exc:
                errors.append(str(exc))
                self.skip_until[model] = time.time() + 3600
            except RateLimited as exc:
                errors.append(str(exc)[:200])
                text = str(exc).lower()
                if "limit: 0" in text or "perday" in text:
                    self.skip_until[model] = time.time() + 3600
                else:
                    self.demoted_until[model] = time.time() + OVERLOAD_COOLDOWN_S
            except httpx.TransportError as exc:  # timeouts and dropped connections
                errors.append(f"{model}: {type(exc).__name__}")
                self.demoted_until[model] = time.time() + OVERLOAD_COOLDOWN_S
            except (ValueError, KeyError, IndexError) as exc:  # unusable answer: try the next model
                errors.append(f"{model}: {exc}"[:200])
            else:
                self.last_model = model
                self.demoted_until.pop(model, None)
                return data
        raise RateLimited("; ".join(errors) or "every Gemini model is unavailable for the next hour")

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
        r = httpx.post(url, json=body, headers={"x-goog-api-key": self.key}, timeout=TIMEOUT)
        if r.status_code in (429, 500, 503):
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
            timeout=TIMEOUT,
        )
        if r.status_code in (429, 500, 503):
            raise RateLimited(f"{self.name} {r.status_code}")
        r.raise_for_status()
        return _parse_json(r.json()["choices"][0]["message"]["content"])


class Groq(OpenAICompatible):
    base_url = "https://api.groq.com/openai/v1"


class OpenRouter(OpenAICompatible):
    base_url = "https://openrouter.ai/api/v1"


# Strongest first. Each model has its own free quota, so a longer list survives more busy periods.
DEFAULT_GEMINI_MODELS = "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite"


def _providers() -> list[Provider]:
    out: list[Provider] = []
    if os.getenv("GEMINI_API_KEY"):
        out.append(Gemini("gemini", os.getenv("GEMINI_MODELS", DEFAULT_GEMINI_MODELS), os.environ["GEMINI_API_KEY"], True,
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
    for attempt in range(ATTEMPTS):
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
        if attempt < ATTEMPTS - 1:
            time.sleep(20 * (attempt + 1))  # every provider failed: back off, then try the chain again
    raise LLMUnavailable("; ".join(errors[-3:]))
