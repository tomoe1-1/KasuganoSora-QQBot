"""群聊消息本地持久化日志（JSONL）。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CHAT_DIR = ROOT / "logs" / "chat"
MAX_FILE_BYTES = 800_000
TRIM_KEEP_LINES = 600
MENTION_RE = re.compile(r"<@!?[^>]+>")
SAFE_ID_RE = re.compile(r"[^0-9A-Za-z._-]+")

_LOCK = threading.Lock()
_WRITE_COUNT = 0


def _safe_id(group_id: str) -> str:
    cleaned = SAFE_ID_RE.sub("_", str(group_id or "default")).strip("_")
    return cleaned[:80] or "default"


def _group_dir(group_id: str) -> Path:
    return CHAT_DIR / _safe_id(group_id)


def _day_file(group_id: str, day: str | None = None) -> Path:
    date_str = day or datetime.now().strftime("%Y-%m-%d")
    return _group_dir(group_id) / f"{date_str}.jsonl"


def clean_text(content: str, attachments: list[dict[str, Any]] | None = None) -> str:
    text = MENTION_RE.sub("@某人 ", str(content or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if text:
        return text
    if attachments:
        for att in attachments:
            if not isinstance(att, dict):
                continue
            ctype = str(att.get("content_type") or "").lower()
            if "image" in ctype:
                return "[图片]"
            if "audio" in ctype or "voice" in ctype:
                return "[语音]"
        return "[附件]"
    return ""


def _trim(path: Path) -> None:
    try:
        if not path.exists() or path.stat().st_size < MAX_FILE_BYTES:
            return
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        keep = lines[-TRIM_KEEP_LINES:] if len(lines) > TRIM_KEEP_LINES else lines[-(len(lines) // 2 or 1) :]
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def record(
    group_id: str,
    user_id: str,
    text: str,
    name: str = "",
    role: str = "",
    images: list[str] | None = None,
    to_bot: bool = False,
) -> None:
    global _WRITE_COUNT
    text = str(text or "").strip()
    if not group_id or not user_id or (not text and not images):
        return
    entry: dict[str, Any] = {
        "ts": int(time.time()),
        "user": str(user_id),
        "text": text[:300] or "[图片]",
    }
    if name:
        entry["name"] = str(name)[:40]
    if role:
        entry["role"] = str(role)[:16]
    if images:
        entry["images"] = [str(u) for u in images[:2]]
    if to_bot:
        entry["to_bot"] = True

    path = _day_file(group_id)
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _WRITE_COUNT += 1
        if _WRITE_COUNT % 30 == 0:
            _trim(path)


def history(group_id: str, day: str | None = None, limit: int = 400) -> list[dict[str, Any]]:
    path = _day_file(group_id, day=day)
    if not path.exists():
        return []
    raw_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    if limit > 0 and len(raw_lines) > limit:
        raw_lines = raw_lines[-limit:]
    out: list[dict[str, Any]] = []
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                out.append(item)
        except Exception:
            continue
    return out


def user_history(group_id: str, user_id: str, limit: int = 40) -> list[dict[str, Any]]:
    entries = history(group_id, limit=800)
    uid = str(user_id)
    matched = [e for e in entries if str(e.get("user") or "") == uid]
    return matched[-limit:]


def user_name(group_id: str, user_id: str) -> str:
    entries = history(group_id, limit=800)
    uid = str(user_id)
    for item in reversed(entries):
        if str(item.get("user") or "") == uid:
            n = str(item.get("name") or "").strip()
            if n:
                return n
    return ""


def stats(entries: list[dict[str, Any]]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    timestamps: list[int] = []
    for item in entries:
        u = str(item.get("user") or "")
        if u:
            counts[u] = counts.get(u, 0) + 1
        ts = item.get("ts")
        if isinstance(ts, (int, float)):
            timestamps.append(int(ts))
    span = "--:--–--:--"
    if timestamps:
        t0 = datetime.fromtimestamp(min(timestamps)).strftime("%H:%M")
        t1 = datetime.fromtimestamp(max(timestamps)).strftime("%H:%M")
        span = f"{t0}–{t1}"
    ranked = dict(sorted(counts.items(), key=lambda kv: kv[1], reverse=True))
    return {
        "messages": len(entries),
        "users": len(counts),
        "span": span,
        "rank": ranked,
    }


def _col_label(index: int) -> str:
    chars: list[str] = []
    n = index
    while True:
        chars.append(chr(ord("A") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "用户" + "".join(reversed(chars))


def labels(entries: list[dict[str, Any]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    idx = 0
    for item in entries:
        u = str(item.get("user") or "")
        if not u or u in mapping:
            continue
        name = str(item.get("name") or "").strip()
        if name:
            mapping[u] = name
        else:
            mapping[u] = _col_label(idx)
            idx += 1
    return mapping


def cleanup(days: int = 7) -> None:
    if not CHAT_DIR.exists():
        return
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    for p in CHAT_DIR.glob("*/*.jsonl"):
        if p.stem < cutoff:
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass
