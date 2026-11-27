"""On-disk cache for LLM calls, keyed by a hash of (provider, model, prompt, params)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache" / "llm"


def key(**parts) -> str:
    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def get(k: str) -> dict | None:
    p = CACHE_DIR / k[:2] / f"{k}.json"
    return json.loads(p.read_text()) if p.exists() else None


def put(k: str, record: dict) -> None:
    p = CACHE_DIR / k[:2] / f"{k}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1))
    tmp.replace(p)
