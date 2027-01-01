"""春日野穹专属表情包与 QQ 原生表情（face）情绪匹配模块。"""

from __future__ import annotations

import random
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STICKER_DIR = ROOT / "表情包"

# 情绪关键词 -> (对应穹 Q 版表情包文件名, QQ 原生 face ID 候选列表)
MOOD_RULES: list[tuple[str, re.Pattern[str], str, tuple[str, ...]]] = [
    (
        "sleepy",
        re.compile(r"(?:晚安|好困|睡觉|睡啦|午睡|早点睡|早点休息|别熬太晚|别熬夜|困了|打哈欠)"),
        "sora-sleepy.jpg",
        ("8", "75"),
    ),
    (
        "clingy",
        re.compile(r"(?:贴贴|抱抱|粘着|一直等你|乖乖等|好想你|想你|陪我|哥哥回来|舍不得|早安|早呀|最喜欢哥哥)"),
        "sora-clingy.jpg",
        ("66", "21", "175"),
    ),
    (
        "shy",
        re.compile(r"(?:害羞|脸红|对不起|抱歉|不好意思|嘿嘿|被哥哥夸|摸头|摸摸|偷懒|错啦)"),
        "sora-shy.jpg",
        ("6", "21"),
    ),
    (
        "pout",
        re.compile(r"(?:哼|不许|讨厌|欺负|生气|别靠过来|离我远点|真没礼貌|坏蛋|才不是)"),
        "sora-pout.jpg",
        ("106", "6"),
    ),
    (
        "happy",
        re.compile(r"(?:开心|高兴|太好了|蛋糕|甜点|草莓|欢迎|节日快乐|新年|圣诞|中秋|喜欢吃|好吃)"),
        "sora-happy.jpg",
        ("21", "175", "66"),
    ),
    (
        "obedient",
        re.compile(r"(?:都听|乖乖|记住|记住了|明白|好的|好呀|听话|帮哥哥查|查好了|查到了|带伞|多穿|别着凉|辛苦|累不累)"),
        "sora-obedient.jpg",
        ("21", "66", "74"),
    ),
]

DEFAULT_FACES_BROTHER = ("21", "66", "175")
DEFAULT_FACES_MEMBER = ("21", "6")


def detect_mood(reply_text: str, user_text: str = "") -> tuple[str, str, tuple[str, ...]] | None:
    """根据回复内容与提问内容识别最贴合的情绪。"""
    combined = f"{reply_text or ''} {user_text or ''}"
    for mood, pat, filename, faces in MOOD_RULES:
        if pat.search(combined):
            return mood, filename, faces
    return None


def attach_qq_face(reply_text: str, user_text: str = "", *, is_special: bool = False) -> str:
    """为 OneBot 回复文本自然附带 QQ 原生表情标记（[face:ID]）。"""
    text = (reply_text or "").strip()
    if not text or "[face:" in text:
        return text
    hit = detect_mood(text, user_text)
    if hit:
        _, _, faces = hit
        prob = 0.85 if is_special else 0.55
        if random.random() <= prob:
            return f"{text} [face:{random.choice(faces)}]"
        return text
    # 未命中特定关键词时，对哥哥偶尔带个可爱小表情
    if is_special and random.random() <= 0.45:
        return f"{text} [face:{random.choice(DEFAULT_FACES_BROTHER)}]"
    if not is_special and random.random() <= 0.22:
        return f"{text} [face:{random.choice(DEFAULT_FACES_MEMBER)}]"
    return text


def list_stickers(sticker_dir: Path | None = None) -> list[Path]:
    base = sticker_dir or STICKER_DIR
    if not base.exists():
        return []
    files = [
        p
        for p in sorted(base.iterdir())
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".gif", ".webp")
    ]
    # 穹专属表情（sora-*）排在前面，同时保留用户自定义上传的其他表情包文件
    sora_files = [p for p in files if p.name.lower().startswith("sora-")]
    custom_files = [p for p in files if not p.name.lower().startswith("sora-")]
    return sora_files + custom_files


def pick_sticker_for_reply(
    reply_text: str,
    user_text: str = "",
    *,
    is_special: bool = False,
    last_sent_ts: float = 0.0,
    now: float | None = None,
    sticker_dir: Path | None = None,
) -> Path | None:
    """在合适的情绪节点自动挑选一张对应的穹 Q 版表情包（带防刷屏冷却）。"""
    now_ts = time.time() if now is None else float(now)
    min_gap = 20.0 if is_special else 50.0
    if now_ts - last_sent_ts < min_gap:
        return None

    base = sticker_dir or STICKER_DIR
    all_stickers = list_stickers(base)
    hit = detect_mood(reply_text, user_text)
    if hit:
        mood_tag, filename, _ = hit
        # 先匹配同名或同前缀表情（含用户新上传的 sora-<mood>*.png/.gif 等）
        mood_cands = [p for p in all_stickers if p.name.lower() == filename.lower() or mood_tag in p.stem.lower()]
        if mood_cands:
            prob = 0.72 if is_special else 0.45
            if random.random() <= prob:
                return random.choice(mood_cands)

    # 对哥哥即使没命中特定词，也偶尔发一张软萌贴贴/乖乖图或自定义表情
    if is_special and all_stickers and random.random() <= 0.3:
        preferred = [p for p in all_stickers if any(k in p.stem.lower() for k in ("clingy", "obedient", "happy"))]
        pool = preferred or all_stickers
        return random.choice(pool)
    return None
