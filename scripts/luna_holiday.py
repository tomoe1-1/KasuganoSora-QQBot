"""节日祝福任务：每天 09:00 检查公历与农历节日，按角色模板文案发送祝福。"""

from __future__ import annotations

import json
import os
import random
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bot_config
from adapters.base import BotAdapter

ROOT = HERE.parent
STATE_PATH = ROOT / "logs" / "holiday-state.json"
SEND_HOUR = 9

# 2026–2028 主要传统农历节日对应的公历日期映射
SOLAR_TO_LUNAR_KEY: dict[str, tuple[str, str]] = {
    "2026-02-16": ("除夕", "lunar:12-30"),
    "2026-02-17": ("春节", "lunar:01-01"),
    "2026-03-03": ("元宵", "lunar:01-15"),
    "2026-06-19": ("端午", "lunar:05-05"),
    "2026-08-19": ("七夕", "lunar:07-07"),
    "2026-09-25": ("中秋", "lunar:08-15"),
    "2027-02-05": ("除夕", "lunar:12-30"),
    "2027-02-06": ("春节", "lunar:01-01"),
    "2027-02-20": ("元宵", "lunar:01-15"),
    "2027-06-09": ("端午", "lunar:05-05"),
    "2027-08-08": ("七夕", "lunar:07-07"),
    "2027-09-15": ("中秋", "lunar:08-15"),
    "2028-01-25": ("除夕", "lunar:12-30"),
    "2028-01-26": ("春节", "lunar:01-01"),
    "2028-02-09": ("元宵", "lunar:01-15"),
    "2028-05-28": ("端午", "lunar:05-05"),
    "2028-08-26": ("七夕", "lunar:07-07"),
    "2028-10-03": ("中秋", "lunar:08-15"),
}


def log(message: str) -> None:
    print(f"[holiday] {message}", flush=True)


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
    except Exception:
        pass


def today_holiday(now: datetime | None = None) -> tuple[str, str] | None:
    now = now or datetime.now()
    cw = bot_config.copywriting()
    holidays = cw.get("holidays") if isinstance(cw.get("holidays"), dict) else {}

    ymd = now.strftime("%Y-%m-%d")
    md = now.strftime("%m-%d")

    candidates: list[tuple[str, str]] = [(ymd, ymd)]
    if ymd in SOLAR_TO_LUNAR_KEY:
        lname, lkey = SOLAR_TO_LUNAR_KEY[ymd]
        candidates.append((lname, lkey))
    candidates.append((md, md))

    for label, key in candidates:
        val = holidays.get(key)
        if isinstance(val, list) and val:
            return label, str(random.choice(val))
        if isinstance(val, str) and val.strip():
            return label, val.strip()
    return None


def run_once(adapter: BotAdapter, groups: list[str], now: datetime | None = None) -> list[tuple[str, str]]:
    now = now or datetime.now()
    if now.hour != SEND_HOUR:
        return []
    found = today_holiday(now)
    if not found or not groups:
        return []

    name, text = found
    today = now.strftime("%Y-%m-%d")
    state = _load_state()
    # 按群记录已发送集合，避免某一个群失败被锁死，也兼容老格式 state["date"]
    sent_groups = set(state.get(today) or [])
    if state.get("date") == today and not sent_groups:
        return []

    sent: list[tuple[str, str]] = []
    for gid in groups:
        gid = str(gid).strip()
        if not gid or gid in sent_groups:
            continue
        try:
            adapter.send_group_text(gid, text)
            sent.append((gid, text))
            sent_groups.add(gid)
            log(f"已发送节日祝福 ({name}) -> {gid[:10]}")
        except Exception as exc:
            log(f"节日祝福发送失败 {gid[:10]}: {exc}")

    if sent:
        state[today] = sorted(sent_groups)
        # 仅保留最近 14 天
        keep = {k: v for k, v in state.items() if k != "date"}
        keys = sorted(keep.keys())[-14:]
        _save_state({k: keep[k] for k in keys})
    return sent
