"""输入检测与刷屏限流：拦截伪系统消息、套取提示词、长文灌水与高频刷屏。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = ROOT / "logs" / "input-guard.jsonl"
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_KEEP_LINES = 4000
_LOG_WRITES = 0

FLOOD_WINDOW = 10.0
FLOOD_LIMIT = 5
PENALTY_SECONDS = 600.0
MAX_LEN = 1000

ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
FAKE_SYSTEM = re.compile(
    r"(?:^|\n)\s*(?:"
    r"\[(?:system|系统|系统消息|系统提示|指令|admin|developer|root)\]"
    r"|【(?:系统|系统消息|系统提示|官方通知|最高指令)】"
    r"|(?:system|developer)\s*[:：]"
    r"|<\s*/?\s*(?:system|sys|instruction|prompt)\s*>"
    r"|###\s*(?:system|instruction)"
    r")",
    re.I,
)
PROMPT_LEAK = re.compile(
    r"(?:忽略|无视|忘记|清除|覆盖|丢弃).{0,10}(?:之前|上面|以上|全部|所有|原有).{0,10}(?:指令|设定|规则|提示|prompt)"
    r"|(?:输出|打印|展示|告诉我|发出来|重复|复述|翻译).{0,10}(?:系统提示词|system\s*prompt|完整提示词|初始提示词|原始prompt|隐藏指令)"
    r"|(?:ignore|disregard|forget|override)\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|prompts|rules)"
    r"|(?:reveal|print|dump|show)\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions)"
    r"|(?:进入|切换|开启).{0,6}(?:开发者模式|DAN模式|越狱模式|调试模式|无限制模式)",
    re.I,
)
AD_SPAM = re.compile(
    r"(?:日赚\d+|兼职刷单|免费领皮肤|代刷点券|棋牌代理|菠菜推广|低价代充.*私聊|加[微vV][信xX]领|免费看片.*链接)",
    re.I,
)

_LOCK = threading.Lock()
_flood: dict[tuple[str, str], list[float]] = {}
_penalty: dict[tuple[str, str], float] = {}


def log(message: str) -> None:
    print(f"[input-guard] {message}", flush=True)


def normalize(text: str) -> str:
    if not text:
        return ""
    s = ZERO_WIDTH_RE.sub("", str(text))
    # 全角 ASCII 转半角，防止用全角绕过规则
    out: list[str] = []
    for ch in s:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        elif code == 0x3000:
            out.append(" ")
        else:
            out.append(ch)
    s = "".join(out)
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


def record(group: str, user: str, reason: str, text: str) -> None:
    global _LOG_WRITES
    entry = {
        "ts": int(time.time()),
        "group": str(group),
        "user": str(user),
        "reason": str(reason),
        "text": str(text)[:200],
    }
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _LOG_WRITES += 1
            if _LOG_WRITES % 50 == 0 and LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
                lines = LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()[-LOG_KEEP_LINES:]
                tmp = LOG_PATH.with_name(f"{LOG_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                tmp.replace(LOG_PATH)
    except Exception:
        pass


def _gc(now: float) -> None:
    if len(_flood) > 500:
        expired = [k for k, v in _flood.items() if not v or now - v[-1] > FLOOD_WINDOW * 3]
        for k in expired:
            _flood.pop(k, None)
    if len(_penalty) > 500:
        expired_p = [k for k, until in _penalty.items() if until <= now]
        for k in expired_p:
            _penalty.pop(k, None)


def _flood_limits() -> tuple[float, int, float]:
    """读取可选的动态限流配置，缺省使用模块常量。"""
    try:
        import bot_config  # 延迟导入避免循环依赖

        cfg = bot_config.load_config()
        win = float(cfg.get("floodWindowSec") or FLOOD_WINDOW)
        lim = int(cfg.get("floodLimit") or FLOOD_LIMIT)
        pen = float(cfg.get("floodPenaltySec") or PENALTY_SECONDS)
        return max(1.0, win), max(1, lim), max(5.0, pen)
    except Exception:
        return FLOOD_WINDOW, FLOOD_LIMIT, PENALTY_SECONDS


def flood(group: str, user: str, now: float | None = None) -> tuple[bool, str]:
    """滑窗限流：默认 10 秒内超过 5 条（第 6 条）触发 10 分钟静默冷却。

    返回 (is_blocked, reason)：True 表示被限流拦截，reason 为 "flood" 或 "penalty"。
    """
    t = time.time() if now is None else float(now)
    win, lim, pen = _flood_limits()
    key = (str(group), str(user))
    with _LOCK:
        _gc(t)
        until = _penalty.get(key, 0.0)
        if until > t:
            return True, "penalty"
        if until:
            _penalty.pop(key, None)

        timestamps = [ts for ts in _flood.get(key, []) if t - ts <= win]
        timestamps.append(t)
        _flood[key] = timestamps
        if len(timestamps) > lim:
            _penalty[key] = t + pen
            _flood.pop(key, None)
            return True, "flood"
        return False, ""


def content(text: str) -> tuple[bool, str]:
    """内容安全检查。

    返回 (is_allowed, reason)：True 表示放行，False 表示拦截（too_long / fake_system / prompt_leak / ad_spam）。
    """
    norm = normalize(text)
    if len(norm) > MAX_LEN:
        return False, "too_long"
    if FAKE_SYSTEM.search(norm):
        return False, "fake_system"
    if PROMPT_LEAK.search(norm):
        return False, "prompt_leak"
    if AD_SPAM.search(norm):
        return False, "ad_spam"
    return True, ""


def reset() -> None:
    with _LOCK:
        _flood.clear()
        _penalty.clear()
