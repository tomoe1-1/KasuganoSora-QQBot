"""主动插话任务：定时浏览近期群聊，有兴趣才自然接一句，没兴趣则静默跳过。"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bot_config
import chat_log
import llm_client
import luna_chat
import luna_roles
from adapters.base import BotAdapter

ROOT = HERE.parent
STATE_PATH = ROOT / "logs" / "proactive-state.json"
REPLIES_LOG_PATH = ROOT / "logs" / "bot-replies.jsonl"
MIN_INTERVAL_SECONDS = 35 * 60
BOT_RECENT_REPLY_QUIET_SECONDS = 10 * 60
ACTIVE_CONVERSATION_WINDOW_SECONDS = 8 * 60
MIN_NEW_MESSAGES = 6
_PROACTIVE_BRUSHOFF_RE = re.compile(
    r"(?:先不聊了|不太清楚|不清楚呢|不知道呢|没玩过|不太想做|没什么好说|不想聊|懒得聊)"
)


def log(message: str) -> None:
    print(f"[proactive] {message}", flush=True)


def _load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict[str, Any]) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_name(f"{STATE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except Exception as exc:
        log(f"save_state failed: {exc}")


def ask_model(lines: list[str], special_present: bool = False) -> str | None:
    if not lines or not llm_client.api_key():
        return None
    cw = bot_config.copywriting()
    prof = bot_config.load_profile()
    sys_prompt = bot_config.format_copy(cw.get("proactiveSystem", ""))
    persona_block = luna_chat.persona()
    system = f"{persona_block}\n\n【主动插话规则】\n{sys_prompt}"

    user_prompt = "最近群里的聊天记录：\n" + "\n".join(lines[-15:])
    if special_present:
        label = str(prof.get("specialRoleLabel") or "哥哥")
        user_prompt += f"\n\n（注意：{label} 刚刚也在群里说话了。）"
    user_prompt += "\n\n如果觉得没必要插话，只输出 [skip]。"

    try:
        # 主动插话绝大多数会返回 [skip]，优先走 fastModel 显著省成本并提速
        text, _ = llm_client.chat_completion(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user_prompt},
            ],
            source="proactive",
            model_role="fast",
            temperature=0.85,
            max_tokens=120,
        )
        if not text or "[skip]" in text.lower():
            return None
        cleaned = text.strip().strip('"“”')[:120]
        if not cleaned or _PROACTIVE_BRUSHOFF_RE.search(cleaned):
            log(f"跳过敷衍型主动插话: {cleaned}")
            return None
        return cleaned
    except Exception as exc:
        log(f"ask_model failed: {exc}")
        return None


def _last_bot_reply_ts(group_id: str) -> int:
    if not REPLIES_LOG_PATH.exists():
        return 0
    try:
        with REPLIES_LOG_PATH.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            read_size = min(size, 65536)
            fh.seek(max(0, size - read_size))
            lines = fh.read().decode("utf-8", errors="ignore").splitlines()
    except Exception:
        return 0
    gid = str(group_id)
    for line in reversed(lines[-200:]):
        try:
            obj = json.loads(line)
            if str(obj.get("group") or "") == gid:
                return int(obj.get("ts") or 0)
        except Exception:
            continue
    return 0


def run_once(
    adapter: BotAdapter,
    groups: list[str],
    owner_id: str = "",
    now: datetime | None = None,
) -> int:
    now = now or datetime.now()
    # 遵循配置的 chatWindow（缺省 08:00 - 22:30）
    hm = now.hour * 60 + now.minute
    start_m, end_m = 8 * 60, 22 * 60 + 30
    win = bot_config.load_config().get("chatWindow")
    if isinstance(win, list) and len(win) == 2:
        try:
            sh, sm = (int(x) for x in str(win[0]).split(":"))
            eh, em = (int(x) for x in str(win[1]).split(":"))
            start_m, end_m = sh * 60 + sm, eh * 60 + em
        except Exception:
            pass
    in_win = (start_m <= hm <= end_m) if start_m <= end_m else (hm >= start_m or hm <= end_m)
    if not in_win:
        return 0
    if not groups or not llm_client.api_key():
        return 0

    state = _load_state()
    now_ts = int(now.timestamp())
    sent = 0
    owner = str(owner_id or bot_config.get_owner_user_id() or "").strip()

    for gid in groups:
        gid = str(gid).strip()
        if not gid:
            continue
        gstate = state.get(gid) or {}
        last_sent_ts = int(gstate.get("last_sent_ts") or 0)
        last_seen_ts = int(gstate.get("last_seen_ts") or 0)
        if now_ts - last_sent_ts < MIN_INTERVAL_SECONDS:
            continue

        # 机器人刚在群里回复过（10 分钟内）时，推进游标并不再突兀插话
        last_reply_ts = _last_bot_reply_ts(gid)
        effective_cursor = max(last_seen_ts, last_reply_ts)
        entries = chat_log.history(gid, limit=30)
        recent = [e for e in entries if int(e.get("ts") or 0) > effective_cursor]
        if not recent:
            if effective_cursor > last_seen_ts:
                state[gid] = {"last_sent_ts": last_sent_ts, "last_seen_ts": effective_cursor}
            continue

        if last_reply_ts and (now_ts - last_reply_ts) < BOT_RECENT_REPLY_QUIET_SECONDS:
            state[gid] = {"last_sent_ts": last_sent_ts, "last_seen_ts": int(recent[-1].get("ts") or now_ts)}
            continue

        # 只统计「机器人上次发言之后」群友之间自然聊天（排除已对机器人说的话、指令、@机器人或直呼名字）
        peer_msgs = []
        for item in recent:
            if item.get("to_bot"):
                continue
            txt = str(item.get("text") or "").strip()
            if not txt or txt.startswith(("/", "／", "@", "＠")):
                continue
            if bot_config.mentions_bot_name(txt):
                continue
            peer_msgs.append(item)
        if len(peer_msgs) < MIN_NEW_MESSAGES:
            continue
        # 若群里最后一条群友自然聊天已过去超过 8 分钟，说明话题已结束，绝不翻旧账重答
        if now_ts - int(peer_msgs[-1].get("ts") or 0) > ACTIVE_CONVERSATION_WINDOW_SECONDS:
            state[gid] = {"last_sent_ts": last_sent_ts, "last_seen_ts": int(recent[-1].get("ts") or now_ts)}
            continue

        lines: list[str] = []
        special_present = False
        for item in peer_msgs[-12:]:
            uid = str(item.get("user") or "")
            role = luna_roles.resolve(gid, uid, owner)
            if luna_roles.is_special(role):
                special_present = True
                speaker = luna_roles.address_as(role, "哥哥")
            elif str(item.get("role") or "") == "owner":
                speaker = "群主"
            else:
                speaker = str(item.get("name") or "群友")
            lines.append(f"{speaker}：{str(item.get('text') or '')[:100]}")

        reply_text = ask_model(lines, special_present=special_present)
        state[gid] = {"last_sent_ts": last_sent_ts, "last_seen_ts": int(recent[-1].get("ts") or now_ts)}
        if not reply_text:
            continue

        try:
            adapter.send_group_text(gid, reply_text)
            state[gid]["last_sent_ts"] = now_ts
            sent += 1
            log(f"主动插话 {gid[:10]}: {reply_text}")
        except Exception as exc:
            log(f"发送主动插话失败 {gid[:10]}: {exc}")

    _save_state(state)
    return sent
