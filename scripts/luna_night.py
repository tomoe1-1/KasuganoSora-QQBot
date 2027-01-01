"""每晚 22:30 自动道晚安（通过统一 BotAdapter 发送，文案读取自角色模板）。"""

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
STATE_PATH = ROOT / "logs" / "goodnight-state.json"


def log(message: str) -> None:
    print(f"[goodnight] {message}", flush=True)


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


def compose_line() -> str:
    cw = bot_config.copywriting()
    lines = cw.get("goodnightLines") or ["晚安，早点休息。"]
    tail = str(cw.get("goodnightSpecialTail") or "").strip()
    base = str(random.choice(lines)).strip()
    return f"{base} {tail}".strip() if tail else base


def run_once(adapter: BotAdapter, groups: list[str], now: datetime | None = None) -> int:
    now = now or datetime.now()
    if not (now.hour == 22 and 30 <= now.minute <= 35):
        return 0
    if not groups:
        return 0

    today = now.strftime("%Y-%m-%d")
    state = _load_state()
    sent_groups = set(state.get(today) or [])
    sent_count = 0

    for gid in groups:
        gid = str(gid).strip()
        if not gid or gid in sent_groups:
            continue
        text = compose_line()
        try:
            adapter.send_group_text(gid, text)
            sent_groups.add(gid)
            sent_count += 1
            log(f"已发送晚安到 {gid[:10]}: {text}")
        except Exception as exc:
            log(f"发送晚安失败 {gid[:10]}: {exc}")

    if sent_count:
        state[today] = sorted(sent_groups)
        # 只保留最近 14 天状态
        keys = sorted(state.keys())[-14:]
        _save_state({k: state[k] for k in keys})
    return sent_count
