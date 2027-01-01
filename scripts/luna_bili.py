"""按群保存 B 站视频主题，仅分享标题匹配的新视频。"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import storage_utils
import bot_config
import llm_client
from adapters.base import BotAdapter

ROOT = HERE.parent
STATE_PATH = ROOT / "logs" / "bili-share.json"
POPULAR_URL = "https://api.bilibili.com/x/web-interface/popular"
RANKING_URL = "https://api.bilibili.com/x/web-interface/ranking/v2"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://www.bilibili.com/",
}


def log(message: str) -> None:
    print(f"[bili] {message}", flush=True)


def _load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {"seen": [], "last_ts": {}}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {"seen": [], "last_ts": {}}
    except Exception:
        return {"seen": [], "last_ts": {}}


def _save_state(state: dict[str, Any]) -> None:
    try:
        # 保持插入顺序去重后再截取末尾 200 条，避免转 set 丢顺序把刚发过的视频淘汰掉
        ordered: list[str] = []
        seen_tmp: set[str] = set()
        for item in (state.get("seen") or []):
            s = str(item)
            if s and s not in seen_tmp:
                seen_tmp.add(s)
                ordered.append(s)
        state["seen"] = ordered[-200:]
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_name(f"{STATE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except Exception:
        pass


def fetch_candidates(seen: set[str], limit: int = 12) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for url, params in (
        (POPULAR_URL, {"ps": 20, "pn": 1}),
        (RANKING_URL, {"rid": 0, "type": "all"}),
    ):
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=15)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or payload.get("code") not in (0, None):
                continue
            raw_list = ((payload.get("data") or {}).get("list")) or []
            for v in raw_list:
                bvid = str(v.get("bvid") or "").strip()
                title = str(v.get("title") or "").strip()
                if not bvid or not title or bvid in seen:
                    continue
                if any(x["bvid"] == bvid for x in items):
                    continue
                owner = (v.get("owner") or {}).get("name") or "未知UP"
                tname = str(v.get("tname") or "")
                items.append({"bvid": bvid, "title": title, "owner": str(owner), "tname": tname})
                if len(items) >= limit:
                    return items
        except Exception as exc:
            log(f"fetch failed ({url}): {exc}")
    return items


def judge(videos: list[dict[str, str]]) -> tuple[dict[str, str] | None, str]:
    if not videos:
        return None, ""
    if not llm_client.api_key():
        return None, ""
    cw = bot_config.copywriting()
    sys_prompt = bot_config.format_copy(
        cw.get("biliJudgeSystem", '挑一个最有趣的视频，输出 JSON {"pick": 序号或null, "comment": "简短点评"}')
    )
    listing = "\n".join(
        f"{idx}. [{v['tname']}] {v['title']} — UP:{v['owner']}"
        for idx, v in enumerate(videos, 1)
    )
    try:
        raw, _ = llm_client.chat_completion(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": listing},
            ],
            source="bili",
            model_role="fast",
            temperature=0.7,
            max_tokens=160,
            response_format={"type": "json_object"},
        )
        parsed = llm_client.parse_json_text(raw)
        if not parsed:
            return None, ""
        pick = parsed.get("pick")
        comment = str(parsed.get("comment") or "").strip()
        if pick is None:
            return None, ""
        idx = int(pick) - 1
        if 0 <= idx < len(videos):
            return videos[idx], comment
    except Exception as exc:
        log(f"judge failed: {exc}")
    return None, ""


TOPICS_PATH = ROOT / "logs" / "bili-topics.json"
_topics_lock = threading.RLock()


def _topics() -> dict[str, str]:
    data = storage_utils.read_json(TOPICS_PATH, {})
    return data if isinstance(data, dict) else {}


def topic_command(gid: str, text: str, authorized: bool) -> str | None:
    raw = text.strip().rstrip("。！!")
    if re.fullmatch(r"(?:预览[Bb]\s*站推送|[Bb]\s*站推送预览)", raw):
        return preview(gid) if authorized else "只有群主或特权用户可以预览自动分享。"
    with _topics_lock:
        if re.fullmatch(r"(?:查看|查询)?[Bb]\s*站推送(?:主题|内容)?", raw):
            return manage_topic(gid, "get")
        stop = re.fullmatch(r"(?:关闭|取消|停止)[Bb]\s*站推送", raw)
        match = re.fullmatch(
            r"(?:以后|今后)?(?:请|帮我)?(?:把)?(?:"
            r"[Bb]\s*站(?:视频)?(?:以后|今后)?(?:只)?(?:推送|推|分享)(?:主题|内容)?"
            r"(?:设置为|改成|改为|设为|只推送|只推|只分享)?"
            r"|(?:只)?(?:给我)?(?:推送|分享)(?:一些|一下)?[Bb]\s*站"
            r"|只(?:给我)?推送?"
            r")\s*[：:]?\s*(.+)", raw
        )
        if not stop and not match:
            return None
        if raw.endswith(("?", "？", "吗", "呢")) or re.search(r"每(?:天|周|个?月)", raw):
            return None
        if not authorized:
            return "只有群主或特权用户可以修改本群推送。"
        topic = "" if stop else re.sub(r"(?:的)?(?:[Bb]\s*站)?视频$", "", match[1]).strip()
        topic = re.sub(r"^(?:关于|有关|一些|一下)", "", topic)
        topic = re.sub(r"(?:相关的?|的)$", "", topic).strip()
        if not stop and (not topic or len(topic) > 80):
            return "请用「B站推送主题：阴阳师 攻略」指定关键词。"
        return manage_topic(gid, "stop" if stop else "set", topic)


def manage_topic(gid: str, action: str, topic: str = "") -> str:
    if not gid or gid.startswith("private:"):
        return "请在目标群内操作 B 站推送。"
    with _topics_lock:
        topics = storage_utils.read_json(TOPICS_PATH, None) if TOPICS_PATH.exists() else {}
        if not isinstance(topics, dict):
            return "读取推送设置失败，已保留原文件。"
        old = topics.get(gid, "")
        if action == "get":
            return "本群 B 站推送主题：" + (old or "未设置，暂停分享")
        if action not in ("set", "stop"):
            return "请选择查看、设置或停止推送。"
        if action == "set":
            # 搜索接口已按发布时间排序，标题无需包含“最新”。
            topic = re.sub(r"最新(?:的)?", " ", topic)
        topic = " ".join(topic.split()) if action == "set" else ""
        if action == "set" and not 1 <= len(topic) <= 80:
            return "请指定 1～80 字的 B 站主题关键词。"
        if topic != old:
            topics[gid] = topic
            storage_utils.atomic_write_json(TOPICS_PATH, topics)
            saved = storage_utils.read_json(TOPICS_PATH, None)
            if not isinstance(saved, dict) or saved.get(gid) != topic:
                return "推送设置未通过核验，请检查存储。"
        return f"本群 B 站只推送「{topic}」，没有匹配视频就跳过。" if topic else "本群 B 站推送已停止。"


def preview(gid: str) -> str:
    topic = _topics().get(gid)
    if not topic:
        return "本群尚未设置 B 站推送主题。"
    state = _load_state()
    seen = (state.get("seen_by_group") or {}).get(gid, state.get("seen") or [])
    try:
        video = find_video(topic, set(seen), strict=True)
    except Exception:
        return "B 站检索失败，请稍后再试。"
    if _topics().get(gid) != topic:
        return "推送主题已更改，请重新预览。"
    if not video:
        return f"「{topic}」暂无符合条件的未推送视频。"
    return f"「{topic}」候选视频（仅预览）：\n{video['title']}\nhttps://www.bilibili.com/video/{video['bvid']}"


def find_video(topic: str, seen: set[str], *, strict: bool = False) -> dict[str, str] | None:
    terms = topic.casefold().split()
    if not terms:
        return None
    try:
        response = requests.get("https://api.bilibili.com/x/web-interface/search/type",
                                params={"search_type": "video", "keyword": topic, "order": "pubdate"},
                                headers=HEADERS, timeout=15)
        response.raise_for_status()
        data = response.json()
        if data.get("code") != 0:
            raise ValueError("B站检索不可用")
        for row in (data.get("data") or {}).get("result") or []:
            title = html.unescape(re.sub(r"<[^>]+>", "", str(row.get("title") or ""))).strip()
            bv = str(row.get("bvid") or "")
            if bv not in seen and re.fullmatch(r"BV[0-9a-zA-Z]{10}", bv) and all(t in title.casefold() for t in terms):
                return {"bvid": bv, "title": title}
    except Exception as exc:
        if strict:
            raise
        log(f"主题检索失败: {exc}")
    return None


def run_once(adapter: BotAdapter, groups: list[str], now: datetime | None = None) -> int:
    now = now or datetime.now()
    if not (10 <= now.hour < 23):
        return 0
    if not groups:
        return 0

    state = _load_state()
    seen_list = [str(x) for x in (state.get("seen") or []) if str(x)]
    by_group = state.setdefault("seen_by_group", {})
    last_ts = state.setdefault("last_ts", {})
    now_ts = now.timestamp()

    due_groups = [
        str(g).strip()
        for g in groups
        if str(g).strip() and (now_ts - float(last_ts.get(str(g).strip(), 0))) >= 4 * 3600
    ]
    if not due_groups:
        return 0

    sent = 0
    topics = _topics()
    for gid in dict.fromkeys(due_groups):
        topic = topics.get(gid)
        if not topic:
            continue
        history = by_group.get(gid, seen_list[:])
        chosen = find_video(topic, set(history))
        if not chosen or _topics().get(gid) != topic:
            continue
        try:
            adapter.send_group_text(gid, f"{chosen['title']}\nhttps://www.bilibili.com/video/{chosen['bvid']}")
            last_ts[gid] = int(now_ts)
            by_group[gid] = (history + [chosen["bvid"]])[-200:]
            sent += 1
        except Exception as exc:
            log(f"分享失败 {gid[:10]}: {exc}")
    if sent:
        state["seen"] = seen_list[-200:]
        _save_state(state)
    return sent
