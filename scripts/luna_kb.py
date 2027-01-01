"""角色知识库检索（读取 persona/kb.json 与 persona/kb.md）。"""

from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bot_config

_LOCK = threading.RLock()
_entries_cache: tuple[str, float, list[dict[str, Any]]] = ("", 0.0, [])
_md_cache: tuple[str, float, list[tuple[str, str]]] = ("", 0.0, [])


def _json_path() -> Path:
    return bot_config.persona_dir() / "kb.json"


def _md_path() -> Path:
    return bot_config.persona_dir() / "kb.md"


def _load_entries() -> list[dict[str, Any]]:
    global _entries_cache
    p = _json_path()
    if not p.exists():
        return []
    mtime = p.stat().st_mtime
    with _LOCK:
        if _entries_cache[0] == str(p) and _entries_cache[1] == mtime:
            return _entries_cache[2]
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            items = [x for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []
        except Exception:
            items = []
        _entries_cache = (str(p), mtime, items)
        return items


def _load_md_sections() -> list[tuple[str, str]]:
    global _md_cache
    p = _md_path()
    if not p.exists():
        return []
    mtime = p.stat().st_mtime
    with _LOCK:
        if _md_cache[0] == str(p) and _md_cache[1] == mtime:
            return _md_cache[2]
        try:
            text = p.read_text(encoding="utf-8-sig")
        except Exception:
            return []
        sections: list[tuple[str, str]] = []
        title = ""
        buf: list[str] = []
        for line in text.splitlines():
            if line.startswith("##"):
                if buf:
                    body = "\n".join(buf).strip()
                    if body:
                        sections.append((title, body))
                title = line.lstrip("#").strip()
                buf = []
            else:
                if not line.strip().startswith("# "):
                    buf.append(line)
        if buf:
            body = "\n".join(buf).strip()
            if body:
                sections.append((title, body))
        _md_cache = (str(p), mtime, sections)
        return sections


def _bigrams(text: str) -> set[str]:
    clean = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", "", (text or "").lower())
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def lookup(query: str, max_chars: int = 1200) -> str:
    """优先检索 kb.json，未命中再检索 kb.md；文件为空时返回空串。"""
    q = (query or "").strip()
    if not q:
        return ""
    q_low = q.lower()
    q_bi = _bigrams(q)
    bname = bot_config.bot_name()

    entries = _load_entries()
    scored: list[tuple[float, dict[str, Any]]] = []
    for item in entries:
        score = 0.0
        for kw in item.get("keywords") or []:
            kw_s = str(kw).strip().lower()
            if kw_s and kw_s in q_low:
                score += 4.0 + min(3.0, len(kw_s) * 0.5)
        blob = f"{item.get('q', '')} {item.get('fact', '')}"
        overlap = len(q_bi & _bigrams(blob))
        score += overlap * 0.4
        if score >= 3.0:
            scored.append((score, item))

    if scored:
        scored.sort(key=lambda x: x[0], reverse=True)
        out: list[str] = []
        used = 0
        for _, item in scored[:2]:
            fact = str(item.get("fact") or "").strip()
            voice = str(item.get("voice") or "").strip()
            block = f"事实：{fact}"
            if voice:
                block += f"\n{bname}口吻参考：{voice}"
            if used + len(block) > max_chars and out:
                break
            out.append(block)
            used += len(block)
        if out:
            return "\n\n".join(out)

    # 回退检索 kb.md
    sections = _load_md_sections()
    md_scored: list[tuple[float, str, str]] = []
    for title, body in sections:
        score = 0.0
        if title and title.lower() in q_low:
            score += 5.0
        score += len(q_bi & _bigrams(title + " " + body)) * 0.5
        if score >= 2.5:
            md_scored.append((score, title, body))
    if md_scored:
        md_scored.sort(key=lambda x: x[0], reverse=True)
        best = md_scored[0]
        return f"【{best[1]}】\n{best[2]}"[:max_chars]

    return ""
