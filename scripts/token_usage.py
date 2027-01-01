"""LLM Token 用量线程安全记录器。"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = ROOT / "logs" / "token-usage.jsonl"
MAX_BYTES = 4 * 1024 * 1024
KEEP_LINES = 8000
_LOCK = threading.Lock()
_WRITE_COUNT = 0


def _safe_int(val: Any) -> int:
    try:
        return int(val)
    except Exception:
        return 0


def _shrink() -> None:
    try:
        if not LOG_PATH.exists() or LOG_PATH.stat().st_size <= MAX_BYTES:
            return
        lines = LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
        keep = lines[-KEEP_LINES:] if len(lines) > KEEP_LINES else lines[-(len(lines) // 2 or 1) :]
        tmp = LOG_PATH.with_name(f"{LOG_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
        tmp.replace(LOG_PATH)
    except Exception:
        pass


def record(source: str, model: str, usage: Any, images: int = 0) -> None:
    global _WRITE_COUNT
    if not isinstance(usage, dict):
        return
    try:
        entry: dict[str, Any] = {
            "ts": int(time.time()),
            "source": str(source),
            "model": str(model),
            "prompt_tokens": _safe_int(usage.get("prompt_tokens")),
            "completion_tokens": _safe_int(usage.get("completion_tokens")),
            "total_tokens": _safe_int(usage.get("total_tokens")),
        }
        if "prompt_cache_hit_tokens" in usage:
            entry["cache_hit"] = _safe_int(usage.get("prompt_cache_hit_tokens"))
        if "prompt_cache_miss_tokens" in usage:
            entry["cache_miss"] = _safe_int(usage.get("prompt_cache_miss_tokens"))
        if images > 0:
            entry["images"] = int(images)

        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _WRITE_COUNT += 1
            if _WRITE_COUNT % 50 == 0:
                _shrink()
    except Exception:
        pass


def from_response(source: str, model: str, payload: Any, images: int = 0) -> None:
    if not isinstance(payload, dict):
        return
    usage = payload.get("usage")
    if isinstance(usage, dict):
        record(source, model, usage, images=images)
