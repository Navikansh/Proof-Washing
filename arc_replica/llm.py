"""Minimal multi-provider chat client with caching and retries.

Providers: openai, openrouter, google (via its OpenAI-compatible endpoint), anthropic.
Keys come from .env: OPENAI_API_KEY, OPENROUTER_API_KEY, GEMINI_API_KEY, ANTHROPIC_API_KEY.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from dotenv import load_dotenv

from . import cache

load_dotenv()

_OPENAI_COMPAT = {
    "openai": (None, "OPENAI_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "google": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY"),
}
_clients: dict[str, object] = {}


def _client(provider: str):
    if provider in _clients:
        return _clients[provider]
    if provider == "anthropic":
        import anthropic

        c = anthropic.Anthropic()
    elif provider in _OPENAI_COMPAT:
        import openai

        base_url, env = _OPENAI_COMPAT[provider]
        if not os.environ.get(env):
            raise RuntimeError(f"{env} is not set (add it to .env)")
        c = openai.OpenAI(api_key=os.environ[env], base_url=base_url)
    else:
        raise ValueError(f"unknown provider {provider!r}")
    _clients[provider] = c
    return c


def _call(provider: str, model: str, system: str, user: str, temperature, max_tokens: int) -> str:
    c = _client(provider)
    if provider == "anthropic":
        kw = {} if temperature is None else {"temperature": temperature}
        r = c.messages.create(
            model=model, system=system, max_tokens=max_tokens,
            messages=[{"role": "user", "content": user}], **kw,
        )
        return "".join(b.text for b in r.content if b.type == "text"), {"finish": r.stop_reason}
    kw = {} if temperature is None else {"temperature": temperature}
    kw["max_tokens" if provider == "openrouter" else "max_completion_tokens"] = max_tokens
    r = c.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        **kw,
    )
    ch = r.choices[0]
    meta = {"finish": ch.finish_reason,
            "usage": r.usage.model_dump() if r.usage else None}
    return ch.message.content or "", meta


class EmptyResponse(RuntimeError):
    pass


def complete(
    provider: str, model: str, system: str, user: str,
    temperature: float | None = 0.0, sample: int = 0, max_tokens: int = 2000,
    retries: int = 4,
) -> dict:
    """Returns {"text", "provider", "model", "temperature", "sample", "timestamp", "cached"}.
    `sample` distinguishes repeated draws at T > 0, so each draw caches separately."""
    k = cache.key(provider=provider, model=model, system=system, user=user,
                  temperature=temperature, sample=sample, max_tokens=max_tokens)
    hit = cache.get(k)
    if hit is not None:
        return {**hit, "cached": True}
    for attempt in range(retries + 1):
        try:
            text, meta = _call(provider, model, system, user, temperature, max_tokens)
            # Never cache an empty reply: it is a transient failure, not a translation.
            if not text.strip():
                raise EmptyResponse(f"empty response (finish={meta.get('finish')})")
            break
        except Exception as e:
            status = getattr(e, "status_code", None)
            # 402 = out of credit; 429 = throttled or over the free daily cap. Every retry
            # counts against the 50/day free quota, so fail fast and let the cache resume later.
            if attempt == retries or status in (402, 429):
                raise
            time.sleep(2 ** attempt)
    rec = {"text": text, "provider": provider, "model": model, "temperature": temperature,
           "sample": sample, "timestamp": datetime.now(timezone.utc).isoformat(), **meta}
    cache.put(k, rec)
    return {**rec, "cached": False}
