"""新人入群与首次发言欢迎（支持 OneBot v11 纯文本与 QQ 官方可选 Markdown 卡片）。"""

from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bot_config
import chat_log
import llm_client
import luna_chat

ROOT = HERE.parent
SEEN_PATH = ROOT / "logs" / "seen-members.json"
_LOCK = threading.Lock()
_LAST_JOIN: dict[str, float] = {}


def log(message: str) -> None:
    print(f"[welcome] {message}", flush=True)


_SEEN_CACHE: tuple[str, float, dict[str, list[str]]] = ("", -1.0, {})


def _load() -> dict[str, list[str]]:
    global _SEEN_CACHE
    key = str(SEEN_PATH)
    if not SEEN_PATH.exists():
        _SEEN_CACHE = (key, -1.0, {})
        return {}
    try:
        mt = SEEN_PATH.stat().st_mtime
        if _SEEN_CACHE[0] == key and _SEEN_CACHE[1] == mt:
            return {k: list(v) for k, v in _SEEN_CACHE[2].items() if isinstance(v, list)}
        data = json.loads(SEEN_PATH.read_text(encoding="utf-8-sig"))
        parsed = {str(k): list(v) for k, v in data.items() if isinstance(v, list)} if isinstance(data, dict) else {}
        _SEEN_CACHE = (key, mt, parsed)
        return {k: list(v) for k, v in parsed.items()}
    except Exception:
        return {}


def _save(data: dict[str, list[str]]) -> None:
    global _SEEN_CACHE
    try:
        SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = SEEN_PATH.with_name(f"{SEEN_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SEEN_PATH)
        _SEEN_CACHE = (str(SEEN_PATH), SEEN_PATH.stat().st_mtime, {k: list(v) for k, v in data.items()})
    except Exception:
        pass


def seed(group_id: str) -> None:
    """将已有今日聊天记录中的成员记为已知，避免重启后把老群友当新人欢迎。"""
    if not group_id:
        return
    entries = chat_log.history(group_id, limit=400)
    if not entries:
        return
    with _LOCK:
        data = _load()
        seen = set(data.get(str(group_id)) or [])
        changed = False
        for item in entries:
            uid = str(item.get("user") or "").strip()
            if uid and uid not in seen:
                seen.add(uid)
                changed = True
        if changed:
            data[str(group_id)] = sorted(seen)
            _save(data)


def is_new(group_id: str, user_id: str) -> bool:
    if not group_id or not user_id:
        return False
    with _LOCK:
        data = _load()
        return str(user_id) not in set(data.get(str(group_id)) or [])


def mark_seen(group_id: str, user_id: str) -> None:
    if not group_id or not user_id:
        return
    with _LOCK:
        data = _load()
        seen = set(data.get(str(group_id)) or [])
        if str(user_id) not in seen:
            seen.add(str(user_id))
            data[str(group_id)] = sorted(seen)
            _save(data)


def join_too_soon(group_id: str, cooldown: float = 20.0) -> bool:
    now = time.time()
    last = _LAST_JOIN.get(str(group_id), 0.0)
    if now - last < cooldown:
        return True
    _LAST_JOIN[str(group_id)] = now
    return False


def greet(speaker: str = "", first_message: str = "") -> str:
    cw = bot_config.copywriting()
    fallbacks = cw.get("welcomeFallbacks") or ["……来了个新人啊。欢迎。"]
    if not llm_client.api_key():
        return str(random.choice(fallbacks))
    prompt = f"群里来了一位新人「{speaker or '新群友'}」"
    if first_message:
        prompt += f"，对方刚说了：「{first_message[:80]}」"
    prompt += "。请用你的角色口吻简短欢迎对方，1 句话，不超过 30 字，自然不赶人。"
    try:
        text, _ = llm_client.chat_completion(
            [
                {"role": "system", "content": luna_chat.persona()},
                {"role": "user", "content": prompt},
            ],
            source="welcome",
            model_role="fast",
            temperature=0.8,
            max_tokens=80,
        )
        if text:
            return text.strip().strip('"“”')[:80]
    except Exception as exc:
        log(f"greet LLM failed: {exc}")
    return str(random.choice(fallbacks))


def join_greeting(speaker: str = "") -> str:
    cw = bot_config.copywriting()
    fallbacks = cw.get("welcomeJoinFallbacks") or ["……新来的吗，欢迎。"]
    if not llm_client.api_key():
        return str(random.choice(fallbacks))
    return greet(speaker=speaker, first_message="")


def batch_join_greeting(count: int) -> str:
    """多人同时入群时的合体欢迎语（@ 到每一位新人，绝不漏掉任何一人）。"""
    bname = bot_config.bot_name()
    if count <= 1:
        return join_greeting()
    return f"嗯……欢迎 {count} 位新朋友加入呀，在这里慢慢待着就好，有事可以随时 @{bname} 或发 /帮助 看看哦。"


def join_card(user_id: str, speaker: str = "") -> tuple[str, dict[str, Any] | None, str]:
    """返回 (official_markdown, official_keyboard, plain_text_fallback)。"""
    line = join_greeting(speaker)
    prof = bot_config.load_profile()
    bname = bot_config.bot_name()
    chat_cmd = bot_config.chat_command_display()
    img_url = str(prof.get("welcomeImageUrl") or "").strip()

    md_lines = [f'<qqbot-at-user id="{user_id}" /> {line}']
    if img_url:
        md_lines.append(f"![{bname}]({img_url})")
    md = "\n\n".join(md_lines)

    keyboard = {
        "content": {
            "rows": [
                {
                    "buttons": [
                        {
                            "id": "w1",
                            "render_data": {"label": "查看帮助", "visited_label": "查看帮助", "style": 1},
                            "action": {
                                "type": 2,
                                "permission": {"type": 2},
                                "data": "/帮助",
                                "enter": True,
                                "unsupport_tips": "请升级 QQ",
                            },
                        },
                        {
                            "id": "w2",
                            "render_data": {"label": f"和{bname}打招呼", "visited_label": f"和{bname}打招呼", "style": 1},
                            "action": {
                                "type": 2,
                                "permission": {"type": 2},
                                "data": f"{chat_cmd} 你好",
                                "enter": False,
                                "unsupport_tips": "请升级 QQ",
                            },
                        },
                    ]
                }
            ]
        }
    }
    return md, keyboard, line
