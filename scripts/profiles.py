"""玩家身份卡：本地统计昵称、发言数、活跃群和常聊话题，不额外调用模型。"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bot_config

DIR = ROOT / "logs" / "profiles"
SAFE_RE = re.compile(r"[^0-9A-Za-z._-]+")
_LOCK = threading.RLock()

TOPICS: dict[str, tuple[str, ...]] = {
    "游戏": ("游戏", "抽卡", "副本", "开黑", "阴阳师", "式神", "御魂", "魂土", "魂王", "斗技", "道馆", "逢魔", "寮", "原神", "崩铁", "鸣潮", "明日方舟", "英雄联盟", "Steam", "打本", "排位"),
    "二次元": ("动画", "动漫", "新番", "追番", "漫画", "轻小说", "手办", "cos", "画师", "galgame", "缘之空", "二次元"),
    "美食": ("好吃", "外卖", "奶茶", "烧烤", "火锅", "泡面", "甜品", "蛋糕", "晚饭", "午饭", "宵夜", "咖啡"),
    "学习工作": ("作业", "考试", "论文", "代码", "加班", "上班", "开会", "实习", "写代码", "bug", "面试", "ddl"),
    "日常心情": ("困了", "好累", "开心", "难过", "摸鱼", "睡觉", "失眠", "周末", "出门", "下雨", "放假"),
    "影音音乐": ("听歌", "音乐", "电影", "剧集", "B站", "视频", "直播", "演唱会", "OST"),
}


def _path(user: str) -> Path:
    safe = SAFE_RE.sub("_", str(user or "unknown")).strip("_")[:80] or "unknown"
    return DIR / f"{safe}.json"


def _tier_label(tier: str) -> str:
    prof = bot_config.load_profile()
    labels = prof.get("tierLabels") if isinstance(prof.get("tierLabels"), dict) else {}
    mapping = {
        "special": labels.get("special") or prof.get("specialRoleLabel") or "哥哥",
        "sister": labels.get("special") or prof.get("specialRoleLabel") or "哥哥",
        "owner": labels.get("owner") or "群主",
        "admin": labels.get("admin") or "管理员",
        "member": labels.get("member") or "群友",
    }
    return str(mapping.get(str(tier or "").lower(), "群友"))


_PROFILE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def load(user: str) -> dict[str, Any]:
    p = _path(user)
    pkey = str(p)
    with _LOCK:
        if not p.exists():
            _PROFILE_CACHE.pop(pkey, None)
            return {}
        try:
            mtime = p.stat().st_mtime
            cached = _PROFILE_CACHE.get(pkey)
            if cached and cached[0] == mtime:
                return copy.deepcopy(cached[1])
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            parsed = data if isinstance(data, dict) else {}
            if len(_PROFILE_CACHE) > 500:
                _PROFILE_CACHE.clear()
            _PROFILE_CACHE[pkey] = (mtime, parsed)
            return copy.deepcopy(parsed)
        except Exception:
            return {}


def touch(
    group: str,
    user: str,
    name: str,
    tier: str,
    text: str,
    ts: float | None = None,
) -> dict[str, Any]:
    if not user:
        return {}
    now = int(time.time() if ts is None else ts)
    p = _path(user)

    with _LOCK:
        data = load(user)
        if not data:
            data = {
                "user": str(user),
                "name": "",
                "tier": str(tier or "member"),
                "first_seen": now,
                "last_seen": now,
                "messages": 0,
                "groups": {},
                "topics": {},
                "recent": [],
            }
        if name:
            data["name"] = str(name)[:40]
        if tier:
            data["tier"] = str(tier)
        data["last_seen"] = now
        data["messages"] = int(data.get("messages", 0)) + 1

        groups = data.setdefault("groups", {})
        if group:
            groups[str(group)] = int(groups.get(str(group), 0)) + 1

        topics = data.setdefault("topics", {})
        low = str(text or "").lower()
        for topic_name, keywords in TOPICS.items():
            if any(kw.lower() in low for kw in keywords):
                topics[topic_name] = int(topics.get(topic_name, 0)) + 1

        clean = str(text or "").strip()
        if clean:
            recent = data.setdefault("recent", [])
            recent.append(clean[:80])
            data["recent"] = recent[-5:]

        try:
            DIR.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(p)
            if len(_PROFILE_CACHE) > 500:
                _PROFILE_CACHE.clear()
            _PROFILE_CACHE[str(p)] = (p.stat().st_mtime, copy.deepcopy(data))
        except Exception:
            pass
        return data


def summary(user: str, limit: int = 360) -> str:
    data = load(user)
    msgs = int(data.get("messages", 0))
    dossier = ""
    try:
        import muse_memory

        dossier = muse_memory.format_user_dossier(user, limit_chars=240)
    except Exception:
        dossier = ""

    if msgs < 3 and not dossier:
        return ""
    parts: list[str] = []
    name = str(data.get("name") or "").strip()
    if name:
        parts.append(f"昵称:{name}")
    if data:
        parts.append(f"身份:{_tier_label(str(data.get('tier') or 'member'))}")
    if msgs >= 3:
        parts.append(f"累计发言:{msgs}条")

    topics = data.get("topics") or {}
    if isinstance(topics, dict) and topics:
        top = sorted(topics.items(), key=lambda kv: kv[1], reverse=True)[:3]
        parts.append("常聊:" + "、".join(k for k, _ in top))

    if dossier:
        parts.append(dossier)

    return " | ".join(parts)[:limit]
