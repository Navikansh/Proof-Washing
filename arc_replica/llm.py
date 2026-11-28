"""Minimal multi-provider chat client with caching and retries.

Providers: openai, openrouter, google (via its OpenAI-compatible endpoint), anthropic.
Keys come from .env: OPENAI_API_KEY, OPENROUTER_API_KEY, GEMINI_API_KEY, ANTHROPIC_API_KEY.
"""

from __future__ import annotations

import os
import re
import sys
import threading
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
_clients: dict[tuple[str, int], object] = {}

# Key rotation. Several keys per provider can be listed in .env as KEY, KEY_2, KEY_3, ...
# (e.g. OPENROUTER_API_KEY, OPENROUTER_API_KEY_2). When the active key hits its daily cap
# or runs out of credit, it is marked exhausted for this process and the next key is used.
_key_lock = threading.Lock()
_active: dict[str, int] = {}
_exhausted: dict[str, set[int]] = {}


class AllKeysExhausted(RuntimeError):
    pass


def _keys(env: str) -> list[str]:
    names = [n for n in os.environ if n == env or re.fullmatch(rf"{env}_\d+", n)]
    names.sort(key=lambda n: 1 if n == env else int(n.rsplit("_", 1)[1]))
    out = []
    for n in names:
        v = os.environ[n].strip()
        if v and v not in out:
            out.append(v)
    return out


def _client(provider: str):
    """Returns (client, key index) for the provider's active key."""
    if provider == "anthropic":
        if (provider, 0) not in _clients:
            import anthropic

            _clients[(provider, 0)] = anthropic.Anthropic()
        return _clients[(provider, 0)], 0
    if provider not in _OPENAI_COMPAT:
        raise ValueError(f"unknown provider {provider!r}")
    base_url, env = _OPENAI_COMPAT[provider]
    keys = _keys(env)
    if not keys:
        raise RuntimeError(f"{env} is not set (add it to .env)")
    with _key_lock:
        i = _active.get(provider, 0)
        if i in _exhausted.get(provider, set()) or i >= len(keys):
            raise AllKeysExhausted(f"all {len(keys)} {env} keys are exhausted")
        if (provider, i) not in _clients:
            import openai

            # 300 s per attempt (the SDK default is 600) and no SDK-level retries:
            # complete() decides what to retry, since every attempt costs free quota.
            _clients[(provider, i)] = openai.OpenAI(api_key=keys[i], base_url=base_url,
                                                    timeout=300, max_retries=0)
        return _clients[(provider, i)], i


def _rotate(provider: str, bad: int) -> bool:
    """Marks key `bad` exhausted and moves to the next usable key. False if none is left."""
    env = _OPENAI_COMPAT.get(provider, (None, None))[1]
    if env is None:
        return False
    n = len(_keys(env))
    with _key_lock:
        ex = _exhausted.setdefault(provider, set())
        if bad not in ex:
            ex.add(bad)
            print(f"[llm] {provider} key #{bad + 1} of {n} hit its limit; "
                  f"{n - len(ex)} left", file=sys.stderr, flush=True)
        if _active.get(provider, 0) not in ex:   # another thread already rotated
            return True
        for j in range(n):
            if j not in ex:
                _active[provider] = j
                print(f"[llm] {provider}: switched to key #{j + 1}", file=sys.stderr, flush=True)
                return True
        return False


def _is_key_limit(e: Exception) -> bool:
    """True for errors tied to the key/account (daily free cap, out of credit), which a
    different key can fix; False for upstream throttling of a model ("Provider returned
    error"), which affects every key."""
    status = getattr(e, "status_code", None)
    msg = str(e)
    return status == 402 or (status == 429 and "free-models-per-day" in msg)


def _call(provider: str, model: str, system: str, user: str, temperature, max_tokens: int) -> str:
    c, key_idx = _client(provider)
    try:
        return _call_with(c, provider, model, system, user, temperature, max_tokens)
    except Exception as e:
        e.key_idx = key_idx   # lets complete() rotate the key that actually failed
        raise


def _call_with(c, provider: str, model: str, system: str, user: str, temperature, max_tokens: int):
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
    if not r.choices:
        # OpenRouter sometimes returns 200 with an error body and no choices.
        err = getattr(r, "error", None) or (r.model_extra or {}).get("error")
        raise ProviderError(f"no choices in response: {err}")
    ch = r.choices[0]
    meta = {"finish": ch.finish_reason,
            "usage": r.usage.model_dump() if r.usage else None}
    return ch.message.content or "", meta


class EmptyResponse(RuntimeError):
    pass


class ProviderError(RuntimeError):
    pass


# On a reply cut off by the token limit (typical for reasoning models), retry once with
# this many times the cap. The reply is still cached under the requested cap, so
# successful calls keep their cache keys; rec["effective_max_tokens"] records the cap used.
LENGTH_RETRY_FACTOR = 3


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
    # Free models count every attempt against the daily cap, so retry them at most once.
    if model.endswith(":free"):
        retries = min(retries, 1)
    cap, length_retried, minute_waits = max_tokens, False, 0
    attempt = 0
    while True:
        try:
            text, meta = _call(provider, model, system, user, temperature, cap)
            # Never cache an empty reply: it is a transient failure, not a translation.
            if not text.strip():
                raise EmptyResponse(f"empty response (finish={meta.get('finish')})")
            break
        except EmptyResponse as e:
            if "finish=length" in str(e):
                if length_retried:
                    raise
                cap, length_retried = max_tokens * LENGTH_RETRY_FACTOR, True
                continue
            if attempt >= retries:
                raise
        except AllKeysExhausted:
            raise
        except Exception as e:
            # Key/account limit: switch keys and retry right away (not counted as an attempt).
            if _is_key_limit(e) and hasattr(e, "key_idx"):
                if _rotate(provider, e.key_idx):
                    continue
                raise AllKeysExhausted(f"all {provider} keys hit their limit; last error: {e}") from e
            status = getattr(e, "status_code", None)
            # Per-minute free-model limit: wait for the window to pass and retry. These
            # rejected requests do not count toward the daily cap; bounded to 6 waits.
            if status == 429 and "free-models-per-min" in str(e) and minute_waits < 6:
                minute_waits += 1
                time.sleep(65)
                continue
            # 402 = out of credit; 429 = throttled or over the free daily cap. Every retry
            # counts against the 50/day free quota, so fail fast and let the cache resume later.
            if attempt >= retries or status in (402, 429):
                raise
        attempt += 1
        time.sleep(2 ** attempt)
    rec = {"text": text, "provider": provider, "model": model, "temperature": temperature,
           "sample": sample, "timestamp": datetime.now(timezone.utc).isoformat(),
           "effective_max_tokens": cap, **meta}
    cache.put(k, rec)
    return {**rec, "cached": False}
