"""One Gemini client for the whole service, with the two things the free tier
forces on us and a deployed service still benefits from:

* a rate limiter that respects the project's RPM and RPD so a batch never
  trips a 429 storm, with the daily count persisted across restarts;
* an on-disk response cache keyed on everything that determines the answer,
  so re-running the golden-set evaluation costs no quota and is reproducible.

Structured calls go through `generate_structured`, which passes a Pydantic
model as `response_schema` so the model cannot return free text.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel

from .settings import get_settings

T = TypeVar("T", bound=BaseModel)


class QuotaExhausted(RuntimeError):
    """Raised when today's request allowance is used up rather than waiting hours."""


class _RateLimiter:
    def __init__(self, rpm: int, rpd: int, state_file: Path):
        self.rpm = rpm
        self.rpd = rpd
        self.state_file = state_file
        self._minute: deque[float] = deque()
        self._lock = threading.Lock()
        self._day, self._count = self._load()

    def _load(self) -> tuple[str, int]:
        try:
            d = json.loads(self.state_file.read_text())
            if d.get("day") == date.today().isoformat():
                return d["day"], int(d["count"])
        except Exception:
            pass
        return date.today().isoformat(), 0

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps({"day": self._day, "count": self._count}))

    def acquire(self) -> None:
        with self._lock:
            today = date.today().isoformat()
            if today != self._day:
                self._day, self._count = today, 0
            if self._count >= self.rpd:
                raise QuotaExhausted(
                    f"Daily Gemini quota of {self.rpd} requests reached; resets at midnight Pacific."
                )
            now = time.monotonic()
            while self._minute and now - self._minute[0] > 60:
                self._minute.popleft()
            if len(self._minute) >= self.rpm:
                sleep_for = 60 - (now - self._minute[0]) + 0.25
                time.sleep(max(sleep_for, 0))
                now = time.monotonic()
                while self._minute and now - self._minute[0] > 60:
                    self._minute.popleft()
            self._minute.append(now)
            self._count += 1
            self._save()

    @property
    def used_today(self) -> int:
        return self._count


@dataclass
class ImagePart:
    data: bytes
    mime_type: str


class GeminiClient:
    def __init__(self) -> None:
        s = get_settings()
        # With retries off the SDK makes exactly one attempt, so a caller that paces and defers (the benchmark) is the
        # only retry layer and a 429 surfaces in seconds instead of stacking three layers of backoff.
        http = types.HttpOptions(timeout=s.gemini_timeout_s * 1000,
                                 **({"retry_options": types.HttpRetryOptions(attempts=1)} if s.gemini_retries == 0 else {}))
        if s.google_genai_use_vertexai:
            self.client = genai.Client(
                vertexai=True, project=s.google_cloud_project, location=s.google_cloud_location, http_options=http,
            )
        else:
            if not s.google_api_key:
                raise RuntimeError("GOOGLE_API_KEY is not set and Vertex mode is off.")
            self.client = genai.Client(api_key=s.google_api_key, http_options=http)
        self.model = s.gemini_model
        self.cache_dir = s.resolve(s.gemini_cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.limiter = _RateLimiter(s.gemini_rpm, s.gemini_rpd, self.cache_dir / "_quota.json")

    # -- cache -------------------------------------------------------------

    def _key(self, model: str, prompt: str, images: list[ImagePart], schema: dict | None, opts: str = "") -> str:
        h = hashlib.sha256()
        h.update(model.encode())
        if opts:  # only when a per-call override is set, so existing cache entries keep their keys
            h.update(b"\x00opts:" + opts.encode())
        h.update(b"\x00")
        h.update(prompt.encode())
        for im in images:
            h.update(b"\x00")
            h.update(im.mime_type.encode())
            h.update(hashlib.sha256(im.data).digest())
        if schema is not None:
            h.update(b"\x00")
            h.update(json.dumps(schema, sort_keys=True).encode())
        return h.hexdigest()

    def _cache_get(self, key: str) -> tuple[str, dict] | None:
        p = self.cache_dir / f"{key}.json"
        if p.exists():
            d = json.loads(p.read_text())
            return d["text"], d.get("usage") or {}
        return None

    def _cache_put(self, key: str, text: str, usage: dict | None = None) -> None:
        (self.cache_dir / f"{key}.json").write_text(json.dumps({"text": text, "usage": usage or {}}))

    @staticmethod
    def _usage(resp: Any, started: float) -> dict:
        u = getattr(resp, "usage_metadata", None)
        g = lambda n: int(getattr(u, n, 0) or 0)  # noqa: E731
        return {"prompt_tokens": g("prompt_token_count"), "output_tokens": g("response_token_count") or g("candidates_token_count"),
                "thoughts_tokens": g("thoughts_token_count"), "latency_s": round(time.monotonic() - started, 3)}

    @staticmethod
    def _call_config(thinking: str | None, media_resolution: str | None) -> dict:
        """Per-call generation settings. Empty means the model's own default."""
        out: dict[str, Any] = {}
        if thinking:
            out["thinking_config"] = types.ThinkingConfig(thinking_level=thinking.upper())
        if media_resolution:
            out["media_resolution"] = f"MEDIA_RESOLUTION_{media_resolution.upper()}"
        return out

    # -- calls -------------------------------------------------------------

    def _generate(self, **kwargs: Any):
        """One generate_content call with a retry on transient refusals (503 high
        demand, 429 burst). The SDK already retries internally with backoff;
        stacking more on top turns an outage into minutes of spinner, and each
        attempt costs a request against the daily budget. On the free tier one
        more try after a pause, then surface the error. On Vertex AI the quota is
        shared and bursts of 429 are short, so wait a little longer and try twice."""
        from google.genai import errors as genai_errors

        s = get_settings()
        delays = ((3.0, 8.0) if s.google_genai_use_vertexai else (4.0,))[: max(s.gemini_retries, 0)]
        for attempt, delay in enumerate((*delays, None)):
            try:
                return self.client.models.generate_content(**kwargs)
            except genai_errors.APIError as exc:
                code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                if code not in (429, 503) or delay is None:
                    raise
                time.sleep(delay)
                self.limiter.acquire()
        raise RuntimeError("unreachable")

    def _contents(self, prompt: str, images: list[ImagePart]) -> list[Any]:
        parts: list[Any] = [types.Part.from_bytes(data=im.data, mime_type=im.mime_type) for im in images]
        parts.append(types.Part.from_text(text=prompt))
        return parts

    def generate_text(
        self,
        prompt: str,
        *,
        images: list[ImagePart] | None = None,
        system: str | None = None,
        model: str | None = None,
        use_cache: bool = True,
    ) -> str:
        images = images or []
        model = model or self.model
        full_prompt = (system + "\n\n" if system else "") + prompt
        key = self._key(model, full_prompt, images, None)
        if use_cache and (hit := self._cache_get(key)) is not None:
            return hit[0]
        self.limiter.acquire()
        resp = self._generate(
            model=model,
            contents=self._contents(prompt, images),
            config=types.GenerateContentConfig(system_instruction=system) if system else None,
        )
        text = resp.text or ""
        if use_cache:
            self._cache_put(key, text)
        return text

    def generate_structured(
        self,
        prompt: str,
        schema: type[T],
        *,
        images: list[ImagePart] | None = None,
        system: str | None = None,
        model: str | None = None,
        use_cache: bool = True,
        thinking: str | None = None,
        media_resolution: str | None = None,
        meta: dict | None = None,
    ) -> T:
        """`thinking` is minimal|low|medium|high, `media_resolution` low|medium|high; None keeps the model default.
        When `meta` is given it receives prompt/output/thought token counts, latency and whether the cache answered."""
        images = images or []
        model = model or self.model
        full_prompt = (system + "\n\n" if system else "") + prompt
        schema_json = schema.model_json_schema()
        extra = self._call_config(thinking, media_resolution)
        key = self._key(model, full_prompt, images, schema_json, f"t={thinking or ''};m={media_resolution or ''}" if extra else "")
        if use_cache and (hit := self._cache_get(key)) is not None:
            if meta is not None:
                meta.update(hit[1] | {"cached": True})
            return schema.model_validate_json(hit[0])
        self.limiter.acquire()
        started = time.monotonic()
        resp = self._generate(
            model=model,
            contents=self._contents(prompt, images),
            config=types.GenerateContentConfig(
                system_instruction=system,
                response_mime_type="application/json",
                response_schema=schema,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                **extra,
            ),
        )
        text = resp.text or "{}"
        parsed = schema.model_validate_json(text)
        usage = self._usage(resp, started)
        if meta is not None:
            meta.update(usage | {"cached": False})
        if use_cache:
            self._cache_put(key, parsed.model_dump_json(), usage)
        return parsed


_client: GeminiClient | None = None


def get_gemini() -> GeminiClient:
    global _client
    if _client is None:
        _client = GeminiClient()
    return _client
