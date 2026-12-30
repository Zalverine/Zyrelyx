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
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta

import httpx
from sqlalchemy import DateTime, String, Text, select
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, session_scope, utcnow

log = logging.getLogger(__name__)


class LLMUnavailable(RuntimeError):
    """No provider configured, or every provider failed.

    reason: no_key | bad_key | quota | busy. With the first three, asking again within this run
    cannot succeed.
    """

    def __init__(self, msg: str, reason: str = "busy"):
        super().__init__(msg)
        self.reason = reason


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

    def call(self, system: str, prompt: str, images: list[str], check=None) -> dict:
        """check(data) raises ValueError for an answer the caller cannot use."""
        raise NotImplementedError


class RateLimited(RuntimeError):
    """Busy or over a per-minute limit: worth another try shortly."""


class QuotaExhausted(RateLimited):
    """No quota left today: another try within this run cannot succeed."""


class KeyRejected(RuntimeError):
    """The provider does not accept the API key."""


def _check_key(name: str, r: httpx.Response) -> None:
    """Gemini answers an invalid key with 400 and API_KEY_INVALID; the others use 401."""
    if r.status_code == 401 or (r.status_code in (400, 403) and re.search(r"api[ _]key", r.text, re.I)):
        raise KeyRejected(f"{name} rejected the API key ({r.status_code})")


def _parse_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("model did not return JSON")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("model did not return a JSON object")
    return data


class NotFound(RuntimeError):
    pass


GEMINI_API_URL = os.getenv("GEMINI_API_URL", "https://generativelanguage.googleapis.com")  # a stand-in, for tests

# One slow request must not hold a run for long: fixes usually take 5-20 s.
TIMEOUT = httpx.Timeout(float(os.getenv("LLM_TIMEOUT_S", "45")), connect=10)
ANSWER_LIMIT_S = 60
OVERLOAD_COOLDOWN_S = 120
# No new request for one question after this long. With five models that hang, one file could
# otherwise hold the only fix worker for more than ten minutes.
CALL_BUDGET_S = float(os.getenv("LLM_CALL_BUDGET_S", "150"))
ATTEMPTS = 3  # passes over the whole provider chain, with a pause between them


def _post(url: str, **options) -> httpx.Response:
    """httpx.post with a limit on the whole answer: httpx's own timeout starts again with every
    byte, so a connection that trickles would hold the only fix worker for ever."""
    until = time.monotonic() + ANSWER_LIMIT_S
    with httpx.stream("POST", url, **options) as r:
        body = bytearray()
        for chunk in r.iter_bytes():
            body += chunk
            if time.monotonic() > until:
                raise httpx.ReadTimeout("the answer took too long", request=r.request)
        return httpx.Response(r.status_code, content=bytes(body), request=r.request)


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

    def call(self, system, prompt, images, check=None):
        errors = []
        retry_later = False
        started = time.monotonic()
        for model in self.order():
            if time.monotonic() - started > CALL_BUDGET_S:
                break
            try:
                data = self._call_model(model, system, prompt, images)
                if check:
                    check(data)
            except NotFound as exc:
                errors.append(str(exc))
                self.skip_until[model] = time.time() + 3600
            except RateLimited as exc:
                errors.append(str(exc)[:200])
                if isinstance(exc, QuotaExhausted):
                    self.skip_until[model] = time.time() + 3600
                else:
                    retry_later = True
                    self.demoted_until[model] = time.time() + OVERLOAD_COOLDOWN_S
            except httpx.TransportError as exc:  # timeouts and dropped connections
                retry_later = True
                errors.append(f"{model}: {type(exc).__name__}")
                self.demoted_until[model] = time.time() + OVERLOAD_COOLDOWN_S
            except httpx.HTTPStatusError as exc:  # a request this model does not accept
                errors.append(f"{model}: HTTP {exc.response.status_code}")
            except (ValueError, KeyError, IndexError, TypeError) as exc:  # unusable answer: try the next model
                retry_later = True
                errors.append(f"{model}: {exc}"[:200])
            else:
                self.last_model = model
                self.demoted_until.pop(model, None)
                return data
        text = "; ".join(errors) or "no free quota left today on any configured Gemini model"
        raise RateLimited(text) if retry_later else QuotaExhausted(text)

    def _call_model(self, model, system, prompt, images):
        parts = [{"text": prompt}] + [
            {"inlineData": {"mimeType": "image/png", "data": img}} for img in images
        ]
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        url = f"{GEMINI_API_URL}/v1beta/models/{model}:generateContent"
        r = _post(url, json=body, headers={"x-goog-api-key": self.key}, timeout=TIMEOUT)
        _check_key("Gemini", r)
        # The quota's name is far into a long message, so look at all of it, not the logged excerpt.
        if r.status_code == 429 and re.search(r"per_?day|limit: 0\b", r.text, re.I):
            raise QuotaExhausted(f"{model}: no free quota left today")
        if r.status_code == 429 or r.status_code >= 500:
            raise RateLimited(f"{model} {r.status_code}: {r.text[:300]}")
        if r.status_code in (403, 404):
            raise NotFound(f"{model} not available ({r.status_code})")
        r.raise_for_status()
        cand = r.json()["candidates"][0]
        text = "".join(p.get("text", "") for p in cand["content"]["parts"])
        return _parse_json(text)


class OpenAICompatible(Provider):
    base_url: str = ""

    def call(self, system, prompt, images, check=None):
        body = {
            "model": self.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }
        r = _post(
            f"{self.base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {self.key}"},
            timeout=TIMEOUT,
        )
        _check_key(self.name, r)
        if r.status_code == 429 and re.search(r"per day|\(RPD\)|\(TPD\)|free-models-per-day", r.text, re.I):
            raise QuotaExhausted(f"{self.name}: no free quota left today")
        if r.status_code == 429 or r.status_code >= 500:
            raise RateLimited(f"{self.name} {r.status_code}")
        r.raise_for_status()
        data = _parse_json(r.json()["choices"][0]["message"]["content"])
        if check:
            check(data)
        return data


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


def complete_json(system: str, prompt: str, images: list[str] | None = None, purpose: str = "",
                  check=None, remember_as: str | None = None, only_remembered: bool = False,
                  notify=lambda msg: None) -> LLMResult:
    """Ask the first provider that answers. check(data) raises ValueError when the answer is JSON
    but not usable; the next model is asked then, and the bad answer is not cached.
    remember_as: what the answer depends on, when the prompt also holds details that vary.
    only_remembered: use an earlier answer or raise LLMUnavailable; ask nobody.
    notify(msg) hears what a person would otherwise wait for without knowing."""
    images = images or []
    key = _cache_key(system, prompt, images) if remember_as is None else _cache_key(system, remember_as, [])
    with session_scope() as s:
        hit = s.get(LLMCache, key)
        if hit:
            result = LLMResult(json.loads(hit.response), hit.provider, hit.model, True, 0)
    if hit:
        try:
            if check:
                check(result.data)
        except ValueError:
            log.info("ignoring an unusable cached answer")
        else:
            _log_call(purpose, result.provider, result.model, True, cached=True)
            return result

    if only_remembered:
        raise LLMUnavailable("no earlier answer")
    chain = providers()
    if not chain:
        raise LLMUnavailable("no model API key configured (set GEMINI_API_KEY or GROQ_API_KEY)", "no_key")
    notify("asking the AI model")
    errors: list[str] = []
    gone: dict[str, str] = {}  # providers another try cannot help, and why
    started = time.monotonic()
    for attempt in range(ATTEMPTS):
        for p in chain:
            if p.name in gone:
                continue
            try:
                p.pacer.wait()
                t0 = time.monotonic()
                # Text-only fallbacks still get the full code context; only the image is dropped.
                data = p.call(system, prompt, images if p.vision else [], check)
                ms = int((time.monotonic() - t0) * 1000)
            except (RateLimited, KeyRejected, httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                if isinstance(exc, KeyRejected):
                    gone[p.name] = "bad_key"
                elif isinstance(exc, (QuotaExhausted, httpx.HTTPStatusError)):
                    gone[p.name] = "quota"
                text = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else str(exc)
                log.warning("provider %s failed: %s", p.name, text)
                errors.append(f"{p.name}: {text}")
                _log_call(purpose, p.name, p.model, False, error=text)
                continue
            model = getattr(p, "last_model", None) or p.model
            with session_scope() as s:
                s.merge(LLMCache(key=key, provider=p.name, model=model, response=json.dumps(data)))
            _log_call(purpose, p.name, model, True, latency_ms=ms)
            return LLMResult(data, p.name, model, False, ms)
        if len(gone) == len(chain):
            reason = "bad_key" if all(r == "bad_key" for r in gone.values()) else "quota"
            raise LLMUnavailable("; ".join(errors[-3:]), reason)
        if time.monotonic() - started > CALL_BUDGET_S:
            break
        if attempt < ATTEMPTS - 1:
            notify(f"the AI models are busy, trying again in {20 * (attempt + 1)} seconds")
            time.sleep(20 * (attempt + 1))  # every provider failed: back off, then try the chain again
    raise LLMUnavailable("; ".join(errors[-3:]), "busy")


def status() -> dict:
    """What the dashboard says about AI fixes, from the configured keys and the last real answers.

    state: ready (a key is set) | no_key | bad_key | quota | busy. The last three come from the
    most recent call in the last hour, so the dashboard recovers by itself when calls do.
    """
    names = [p.name for p in providers()]
    if not names:
        return {"state": "no_key", "providers": []}
    since = utcnow() - timedelta(hours=1)
    with session_scope() as s:
        last = s.scalars(select(LLMCall).where(LLMCall.cached.is_(False), LLMCall.created_at > since)
                         .order_by(LLMCall.id.desc()).limit(1)).first()
        state = "ready"
        if last and not last.ok:
            error = last.error or ""
            state = "bad_key" if "rejected the API key" in error else \
                "quota" if error.endswith("no free quota left today") or "quota left today on any" in error else "busy"
    return {"state": state, "providers": names}
