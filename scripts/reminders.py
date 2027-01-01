"""群聊提醒：把「明天下午三点提醒我交表」「10分钟后提醒我喝水」解析成定时消息。

优先用本地规则解析常见相对时间与中式绝对时间（零模型消耗），
复杂表达再交由统一 LLM 客户端解析。
"""

from __future__ import annotations

import json
import os
import calendar
import uuid
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import llm_client

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "logs" / "reminders.json"
INTENT = re.compile(r"(提醒我|提醒一下|提醒下|叫我|记得提醒|到时候提醒|到点提醒)")
RECURRING_PREFIX_RE = re.compile(r"(?:每[天日周]|每(?:个)?(?:月|周|星期|礼拜|周末))")
MAX_DAYS = 365
MIN_SECONDS = 60
_LOCK = threading.Lock()

COMPOUND_HM_PATTERN = re.compile(
    r"([0-9]+|[零一二两三四五六七八九十]+)\s*个?(?:小时|钟头)\s*([0-9]+|[零一二两三四五六七八九十]+)\s*分钟?\s*(?:后|以后|之后)"
)
HALF_HOUR_COMPOUND = re.compile(
    r"([0-9]+|[零一二两三四五六七八九十]+)\s*个?半\s*(小时|钟头|分钟?)\s*(?:后|以后|之后)"
)
SHORT_PATTERN = re.compile(
    r"([0-9]+(?:\.[0-9]+)?|[零一二两三四五六七八九十]+|半)\s*(秒钟?|分钟?|分|个?小时|钟头)\s*(?:后|以后|之后)"
)
CLOCK_PATTERN = re.compile(
    r"(今天|今晚|今早|明天|明早|明晚|后天|大后天)?\s*"
    r"(凌晨|早上|清晨|上午|中午|下午|傍晚|晚上|今晚|明晚)?\s*"
    r"([0-9]{1,2}|[零一二两三四五六七八九十]{1,3})\s*(?:点|:|：)\s*"
    r"(?:(半|一刻|三刻)|([0-9]{1,2}|[零一二两三四五六七八九十]{1,3})\s*分?)?"
)
QUANTIFIER_YIDIAN_RE = re.compile(r"(?:买|吃|喝|给|来|要|多|少|省|加|放|带|拿|留|送|准备|囤)\s*一点")

CN_NUMBER = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def log(message: str) -> None:
    print(f"[reminder] {message}", flush=True)


def _number(value: str) -> float | None:
    if not value:
        return None
    if value == "半":
        return 0.5
    # 支持中文「零五」「零八」等分钟写法
    if len(value) == 2 and value.startswith(("零", "〇")) and value[1] in CN_NUMBER:
        return float(CN_NUMBER[value[1]])
    try:
        return float(value)
    except ValueError:
        pass
    if "十" in value:
        if value.count("十") > 1:
            return None
        head, _, tail = value.partition("十")
        tens = CN_NUMBER.get(head) if head else 1
        ones = CN_NUMBER.get(tail) if tail else 0
        if tens is None or ones is None:
            return None
        return float(tens * 10 + ones)
    if len(value) == 1 and value in CN_NUMBER:
        return float(CN_NUMBER[value])
    return None


def _clean_what(text: str, span_pattern: re.Pattern[str], match: re.Match[str]) -> str:
    what = text[: match.start()] + " " + text[match.end() :]
    what = re.sub(
        r"(?:到时候|到点|记得)?(?:提醒我|提醒一下|提醒下|提醒|叫我|让我)\s*(?:去)?",
        " ",
        what,
    )
    what = re.sub(r"\s+", " ", what).strip(" ，,。.！!？?~～：:")
    return (what or "该做说好的事了")[:60]


def _parse_short(text: str, now: datetime) -> dict[str, Any] | None:
    # 0. 先匹配「1小时20分后 / 两小时十分钟后」等复合时分
    hm = COMPOUND_HM_PATTERN.search(text or "")
    if hm:
        h_val = _number(hm.group(1))
        m_val = _number(hm.group(2))
        if h_val is not None and m_val is not None:
            seconds = h_val * 3600 + m_val * 60
            if 1 <= seconds <= MAX_DAYS * 86400:
                return {
                    "due": int((now + timedelta(seconds=seconds)).timestamp()),
                    "text": _clean_what(text, COMPOUND_HM_PATTERN, hm),
                    "seconds": seconds,
                }

    # 1. 再匹配「一个半小时后 / 两分半后」等复合半量词
    comp = HALF_HOUR_COMPOUND.search(text or "")
    if comp:
        base = _number(comp.group(1))
        if base is not None:
            amount = base + 0.5
            unit = comp.group(2)
            seconds = amount * 3600 if ("小时" in unit or "钟头" in unit) else amount * 60
            if 1 <= seconds <= MAX_DAYS * 86400:
                return {
                    "due": int((now + timedelta(seconds=seconds)).timestamp()),
                    "text": _clean_what(text, HALF_HOUR_COMPOUND, comp),
                    "seconds": seconds,
                }

    matched = SHORT_PATTERN.search(text or "")
    if not matched:
        return None
    amount = _number(matched.group(1))
    if amount is None:
        return None
    unit = matched.group(2)
    if "秒" in unit:
        seconds = amount
    elif "小时" in unit or "钟头" in unit:
        seconds = amount * 3600
    else:
        seconds = amount * 60
    if seconds < 1 or seconds > MAX_DAYS * 86400:
        return None
    return {
        "due": int((now + timedelta(seconds=seconds)).timestamp()),
        "text": _clean_what(text, SHORT_PATTERN, matched),
        "seconds": seconds,
    }


def _parse_clock(text: str, now: datetime, *, fixed_date: bool = False) -> dict[str, Any] | None:
    matched = CLOCK_PATTERN.search(text or "")
    if not matched:
        return None
    day_word = matched.group(1) or ""
    period_word = matched.group(2) or ""
    # 防止把「明天买一点零食」里的量词「一点」误解析成 01:00
    if matched.group(3) == "一" and not period_word and not (matched.group(4) or "").strip():
        prefix_ctx = (text or "")[max(0, matched.start() - 4) : matched.start() + len(matched.group(0))]
        if QUANTIFIER_YIDIAN_RE.search(prefix_ctx):
            return None
    hour_val = _number(matched.group(3) or "")
    if hour_val is None or hour_val < 0 or hour_val > 24:
        return None
    hour = int(hour_val)

    special_min = matched.group(4) or ""
    min_raw = matched.group(5) or ""
    if special_min == "半":
        minute = 30
    elif special_min == "一刻":
        minute = 15
    elif special_min == "三刻":
        minute = 45
    elif min_raw:
        mval = _number(min_raw)
        if mval is None or mval < 0 or mval >= 60:
            return None
        minute = int(mval)
    else:
        minute = 0

    day_offset = 0
    if day_word in ("明天", "明早", "明晚"):
        day_offset = 1
    elif day_word == "后天":
        day_offset = 2
    elif day_word == "大后天":
        day_offset = 3

    pm_hint = period_word in ("下午", "傍晚", "晚上", "今晚", "明晚") or day_word in ("今晚", "明晚")
    noon_hint = period_word == "中午"
    night_midnight_hint = period_word in ("晚上", "今晚", "明晚") or day_word in ("今晚", "明晚")
    if (period_word == "凌晨" or night_midnight_hint) and hour == 12:
        hour = 0
        if night_midnight_hint:
            day_offset += 1
    elif pm_hint and 1 <= hour <= 11:
        hour += 12
    elif noon_hint and 1 <= hour <= 3:
        hour += 12
    if hour == 24:
        hour = 0
        day_offset += 1

    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=day_offset)
    if target <= now and not fixed_date:
        if not day_word:
            # 未指定日期且时间已过，自动顺延到明天（或下午如果未指定上下午）
            if not period_word and hour < 12 and target + timedelta(hours=12) > now:
                target = target + timedelta(hours=12)
            else:
                target = target + timedelta(days=1)
        else:
            return None

    if target > now + timedelta(days=MAX_DAYS):
        return None

    return {
        "due": int(target.timestamp()),
        "text": _clean_what(text, CLOCK_PATTERN, matched),
    }


MAX_SEND_RETRIES = 5
_CACHE_KEY: tuple[str, float, int] = ("", -1.0, -1)
_CACHE_ITEMS: list[dict[str, Any]] = []


def load() -> list[dict[str, Any]]:
    global _CACHE_KEY, _CACHE_ITEMS
    if not STATE_PATH.exists():
        _CACHE_KEY = (str(STATE_PATH), -1.0, -1)
        _CACHE_ITEMS = []
        return []
    try:
        st = STATE_PATH.stat()
        sig = (str(STATE_PATH), st.st_mtime, st.st_size)
        if _CACHE_KEY == sig:
            return [dict(it) for it in _CACHE_ITEMS]
        data = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
        parsed = [it for it in data if isinstance(it, dict)] if isinstance(data, list) else []
        _CACHE_KEY = sig
        _CACHE_ITEMS = [dict(it) for it in parsed]
        return parsed
    except Exception:
        return []


def save(items: list[dict[str, Any]]) -> bool:
    global _CACHE_KEY, _CACHE_ITEMS
    try:
        # 先保留所有未发送的未来提醒，再只截取最近已发送历史，绝不误删待触发提醒
        unsent = [it for it in items if not it.get("sent")]
        sent = [it for it in items if it.get("sent")][-100:]
        merged = sent + unsent
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_name(f"{STATE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_PATH)
        st = STATE_PATH.stat()
        _CACHE_KEY = (str(STATE_PATH), st.st_mtime, st.st_size)
        _CACHE_ITEMS = [dict(it) for it in merged]
        return True
    except Exception as exc:
        log(f"save failed: {exc}")
        return False


def parse(text: str, now: datetime | None = None) -> dict[str, Any] | None:
    now = now or datetime.now()
    months = re.search(r"(?:([0-9一二两三四五六七八九十]{1,3})\s*个?月(?:以后|之后|后)|下个?月)\s*(?:([0-9一二两三四五六七八九十]{1,3})[日号]|(底|末))?", text)
    if months:
        count = int(_number(months[1] or "一") or 0)
        if not 1 <= count <= 12:
            return None
        year, month = divmod(now.month - 1 + count, 12)
        year += now.year
        month += 1
        last = calendar.monthrange(year, month)[1]
        day = min(now.day, last)
        if months[2]:
            day = int(_number(months[2]) or 0)
            if not 1 <= day <= last:
                return None
        elif months[3]:
            day = last
        target = now.replace(year=year, month=month, day=day)
        rest = text[:months.start()] + text[months.end():]
        clock = _parse_clock(rest.strip(), target, fixed_date=True)
        if clock:
            return clock
        return {"due": int(target.timestamp()), "text": _clean_what(text, months.re, months)}
    short = _parse_short(text, now)
    if short:
        return short
    clock = _parse_clock(text, now)
    if clock:
        return clock
    if not llm_client.api_key():
        return None
    prompt = (
        f"现在是 {now:%Y-%m-%d %H:%M}（周{'一二三四五六日'[now.weekday()]}）。\n"
        f"用户说：「{text[:120]}」\n"
        '把这个提醒解析成严格 JSON：{"when":"YYYY-MM-DD HH:MM","text":"要提醒的事"}。\n'
        'when 必须晚于现在且不超过一年；如果推算不出具体时间，输出 {"when":"","text":""}。\n'
        "只输出 JSON，不要解释。"
    )
    try:
        raw, _ = llm_client.chat_completion(
            [{"role": "user", "content": prompt}],
            source="reminder",
            model_role="fast",
            temperature=0,
            max_tokens=120,
            response_format={"type": "json_object"},
        )
        data = llm_client.parse_json_text(raw)
        if not data:
            return None
        when = str(data.get("when") or "").strip()
        what = str(data.get("text") or "").strip()[:60]
        if not when or not what:
            return None
        due = datetime.strptime(when, "%Y-%m-%d %H:%M")
        if due <= now or due > now + timedelta(days=MAX_DAYS):
            return None
        return {"due": int(due.timestamp()), "text": what}
    except Exception as exc:
        log(f"parse failed: {exc}")
        return None


def maybe_create(
    group_id: str,
    user_id: str,
    name: str,
    text: str,
    *,
    now: datetime | None = None,
    allow_implicit_intent: bool = False,
) -> dict[str, Any] | None:
    if not text:
        return None
    # 周期性表述（每天/每周/每星期）交由 scheduled_tasks 处理，绝不误建一次性提醒
    if RECURRING_PREFIX_RE.search(text):
        return None
    if not allow_implicit_intent and not INTENT.search(text):
        return None
    parsed = parse(text, now=now)
    if not parsed:
        return None
    base_ts = now.timestamp() if now else time.time()
    seconds = parsed.get("seconds")
    if seconds is not None:
        if seconds < MIN_SECONDS:
            return {"too_short": True}
    elif parsed["due"] - base_ts < MIN_SECONDS - 1:
        return {"too_short": True}

    with _LOCK:
        items = load()
        parsed["id"] = "R" + uuid.uuid4().hex[:8].upper()
        items.append(
            {
                "id": parsed["id"],
                "group": str(group_id),
                "user": str(user_id),
                "name": str(name or "")[:40],
                "text": parsed["text"],
                "due": int(parsed["due"]),
                "created": int(base_ts),
                "sent": False,
            }
        )
        if not save(items):
            return {"save_failed": True}
    return parsed


def take_due(now: float | None = None) -> list[dict[str, Any]]:
    now_ts = time.time() if now is None else float(now)
    with _LOCK:
        items = load()
        due = [
            item
            for item in items
            if not item.get("sent")
            and int(item.get("due") or 0) <= now_ts
            and float(item.get("next_retry_ts") or 0) <= now_ts
        ]
        if not due:
            return []
        for item in due:
            item["sent"] = True
        if not save(items):
            # 落盘失败时不返回，防止下次轮询重复发送
            return []
        return due


def rollback_due(failed_items: list[dict[str, Any]], *, now: float | None = None) -> None:
    """发送失败时带退避与上限地回滚 sent 标记，防止瞬时断网丢提醒也防止永久失败死循环刷接口。"""
    if not failed_items:
        return
    now_ts = time.time() if now is None else float(now)
    keys = {
        (str(it.get("group") or ""), str(it.get("user") or ""), int(it.get("due") or 0), str(it.get("text") or ""))
        for it in failed_items
    }
    with _LOCK:
        items = load()
        changed = False
        for it in items:
            k = (str(it.get("group") or ""), str(it.get("user") or ""), int(it.get("due") or 0), str(it.get("text") or ""))
            if k in keys and it.get("sent"):
                retries = int(it.get("retries") or 0) + 1
                due_ts = int(it.get("due") or 0)
                if retries > MAX_SEND_RETRIES or (due_ts > 0 and now_ts - due_ts > 86400):
                    it["retries"] = retries
                    it["failed"] = True
                    log(f"提醒重试超过上限（{retries}次），停止重试: {str(it.get('text') or '')[:40]}")
                else:
                    it["sent"] = False
                    it["retries"] = retries
                    backoff = min(300, 15 * (2 ** (retries - 1)))
                    it["next_retry_ts"] = int(now_ts + backoff)
                changed = True
        if changed:
            save(items)


def format_due(ts: int, now: datetime | None = None) -> str:
    now_dt = now or datetime.now()
    delta = ts - now_dt.timestamp()
    if 0 < delta < 3600:
        return f"{max(1, (int(delta) + 59) // 60)} 分钟后"
    moment = datetime.fromtimestamp(ts)
    today = now_dt.date()
    if moment.date() == today:
        return moment.strftime("%H:%M")
    if moment.date() == today + timedelta(days=1):
        return "明天 " + moment.strftime("%H:%M")
    return moment.strftime("%m-%d %H:%M")


def pending_for(group_id: str, user_id: str) -> list[dict[str, Any]]:
    gid, uid = str(group_id), str(user_id)
    with _LOCK:
        return [
            item
            for item in load()
            if not item.get("sent")
            and str(item.get("group")) == gid
            and str(item.get("user")) == uid
        ]


def manage_personal(group_id: str, user_id: str, action: str, reminder_id: str = "") -> str:
    """旧记录首次查询时补充稳定编号，始终按会话和本人过滤。"""
    with _LOCK:
        items = load()
        mine = sorted((item for item in items if not item.get("sent")
                       and str(item.get("group")) == str(group_id)
                       and str(item.get("user")) == str(user_id)), key=lambda item: item["due"])
        if action == "list":
            if not mine:
                return "你在这里没有待执行的个人提醒。"
            changed = False
            for item in mine:
                if not item.get("id"):
                    item["id"] = "R" + uuid.uuid4().hex[:8].upper()
                    changed = True
            if changed and not save(items):
                return "提醒编号保存失败，请稍后再试。"
            lines = [f"你在这里有 {len(mine)} 条待执行提醒："]
            for item in mine:
                lines.append(f"#{item['id']} {format_due(int(item['due']))} {item['text']}")
            return "\n".join(lines)
        rid = reminder_id.strip().lstrip("#").upper()
        if action != "cancel" or not re.fullmatch(r"R[0-9A-F]{8}", rid):
            return "请先查看「我的提醒」，再发送「取消提醒 #R编号」。"
        matches = [item for item in mine if item.get("id") == rid]
        if len(matches) != 1:
            return "未找到编号对应的个人提醒，可能已执行或已取消。"
        items.remove(matches[0])
        if not save(items):
            return "取消提醒失败，原记录未变。"
        return f"已取消个人提醒 #{rid}。"


def personal_command(gid: str, uid: str, text: str) -> str | None:
    raw = text.strip().rstrip("？?。！!")
    if re.fullmatch(r"(?:查看|列出|看看|查询)?(?:我的|个人)提醒(?:列表)?", raw):
        return manage_personal(gid, uid, "list")
    match = re.fullmatch(r"(?:取消|删除)(?:我的|个人)?提醒\s*#?([Rr][0-9a-fA-F]{8})?", raw)
    if match:
        return manage_personal(gid, uid, "cancel", match[1] or "")
    return None
