"""把当天群聊压成一张总结卡片 PNG。"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bot_config
import chat_log
import llm_client

ROOT = HERE.parent
OUT_DIR = ROOT / "logs" / "summary-cache"

MIN_MESSAGES = 5
WIDTH = 1000
PAD = 56
LINE_GAP = 18

BG = (23, 24, 28)
CARD = (31, 32, 38)
TEXT = (245, 245, 247)
MUTED = (154, 154, 162)
ACCENT = (146, 178, 255)

STOPWORDS = {
    "什么", "怎么", "这个", "那个", "就是", "可以", "没有", "不是", "我们", "你们",
    "他们", "一个", "现在", "还是", "但是", "因为", "所以", "感觉", "真的", "哈哈",
}
CARD_PATTERN = re.compile(r"^\[(卡片|Markdown|图文|分享|视频|语音|文件|图片|表情|链接)")


def _load_font(bold: bool, size: int):
    reg, bld, _ = bot_config.font_paths()
    path = bld if bold else reg
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()


def usable(text: str) -> bool:
    value = str(text or "").strip()
    if not value:
        return False
    if CARD_PATTERN.search(value):
        return False
    if "desc:" in value or "摘要:" in value:
        return False
    return True


def parse_json(content: str) -> dict[str, Any] | None:
    return llm_client.parse_json_text(content)


def log(message: str) -> None:
    print(f"[summary] {message}", flush=True)


def api_key() -> str:
    return llm_client.api_key()


def llm_summary(entries: list[dict[str, Any]], mapping: dict[str, str]) -> dict[str, Any] | None:
    if not llm_client.api_key():
        return None
    lines = []
    total_chars = 0
    for item in reversed(entries[-300:]):
        text = str(item.get("text", "")).strip()
        if not usable(text):
            continue
        row = f"{mapping.get(str(item.get('user', '')), '某人')}: {text[:160]}"
        if total_chars + len(row) > 12000 and len(lines) >= 20:
            break
        lines.append(row)
        total_chars += len(row) + 1
    lines.reverse()
    if len(lines) < 5:
        return None
    convo = "\n".join(lines)
    prompt = (
        "下面是今天一个QQ群的聊天记录。请像群友转述一样，按话题总结今天聊了什么，不要写成数据统计。\n"
        '只输出严格 JSON：{"headline": "一句话说清今天主要在聊什么，20 字以内", '
        '"points": ["3 到 6 条，每条 15-45 字，写清谁在聊什么、结论或分歧、有意思的点"], '
        '"quote": "一句最有意思的原话，30 字以内"}。\n'
        "要求：按话题归类，不要只报消息条数或活跃人数；不要编造没出现的内容；不要用 markdown。\n\n"
        f"聊天记录：\n{convo}"
    )
    for attempt in range(2):
        try:
            # 第 2 次重试去掉 response_format，兼容不支持 json_object 的中转/本地模型
            kwargs: dict[str, Any] = {
                "source": "summary",
                "model_role": "main",
                "temperature": 0.4 if attempt == 0 else 0.2,
                "max_tokens": 1000,
                "timeout": 45,
            }
            if attempt == 0:
                kwargs["response_format"] = {"type": "json_object"}
            content, _ = llm_client.chat_completion(
                [
                    {"role": "system", "content": "你是群聊总结助手，只输出严格 JSON。"},
                    {"role": "user", "content": prompt},
                ],
                **kwargs,
            )
            parsed = parse_json(content or "")
            if not parsed:
                log(f"LLM 总结 JSON 解析失败（第 {attempt + 1} 次）")
                continue
            headline = str(parsed.get("headline") or "").strip()
            points = [str(item).strip() for item in parsed.get("points") or [] if str(item).strip()]
            quote = re.sub(r"\s+", " ", str(parsed.get("quote") or "")).strip().strip("「」\"'")[:40]
            if headline and points:
                return {"headline": headline, "points": points[:6], "quote": quote}
        except Exception as exc:
            log(f"LLM 总结失败（第 {attempt + 1} 次）: {exc}")
    return None


def local_summary(entries: list[dict[str, Any]], mapping: dict[str, str], stat: dict[str, Any]) -> dict[str, Any]:
    rank = sorted(stat["rank"].items(), key=lambda item: item[1], reverse=True)[:3]
    active = "、".join(f"{mapping.get(user, '某人')}({count})" for user, count in rank if user)
    counter: dict[str, int] = {}
    for item in entries:
        for token in re.findall(r"[\u4e00-\u9fa5]{2,4}", str(item.get("text", ""))):
            if token in STOPWORDS:
                continue
            counter[token] = counter.get(token, 0) + 1
    hot = "、".join(
        word for word, count in sorted(counter.items(), key=lambda item: item[1], reverse=True)[:5] if count > 1
    )
    samples = [
        str(item.get("text", "")).strip()
        for item in entries
        if usable(str(item.get("text", ""))) and 6 <= len(str(item.get("text", "")).strip()) <= 60
    ]
    sample = samples[-1] if samples else ""
    points = [f"今天共有 {stat['messages']} 条消息，{stat['users']} 人参与。"]
    if active:
        points.append(f"最活跃：{active}。")
    if hot:
        points.append(f"常聊话题词：{hot}。")
    if sample:
        points.append(f"最新一条讨论：{sample[:40]}。")
    return {
        "headline": f"今日群聊共 {stat['messages']} 条消息",
        "points": points,
        "quote": sample[:40],
    }


def wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for char in text:
        if char == "\n":
            lines.append(current)
            current = ""
            continue
        trial = current + char
        if draw.textlength(trial, font=font) <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = char
    if current:
        lines.append(current)
    return lines


def _format_day(day: str | None) -> str:
    if day:
        try:
            dt = datetime.strptime(day, "%Y-%m-%d")
            return dt.strftime("%Y年%m月%d日")
        except Exception:
            return day
    return datetime.now().strftime("%Y年%m月%d日")


def build(group_id: str, day: str | None = None) -> Path:
    entries = chat_log.history(group_id, day=day, limit=400)
    if len(entries) < MIN_MESSAGES:
        raise ValueError(f"{len(entries)}")

    mapping = chat_log.labels(entries)
    stat = chat_log.stats(entries)
    summary = llm_summary(entries, mapping) or local_summary(entries, mapping, stat)

    date_text = _format_day(day)
    title_font = _load_font(True, 44)
    meta_font = _load_font(False, 24)
    head_font = _load_font(True, 32)
    body_font = _load_font(False, 28)
    quote_font = _load_font(False, 26)
    footer_font = _load_font(False, 22)

    head_sz = getattr(head_font, "size", 32)
    body_sz = getattr(body_font, "size", 28)
    quote_sz = getattr(quote_font, "size", 26)

    probe = ImageDraw.Draw(Image.new("RGB", (WIDTH, 10)))
    inner = WIDTH - PAD * 2 - 24

    head_lines = wrap(probe, summary["headline"], head_font, inner)
    point_lines = [wrap(probe, point, body_font, inner - 34) for point in summary["points"]]
    quote_text = f"「{summary['quote']}」" if summary.get("quote") else ""
    quote_lines = wrap(probe, quote_text, quote_font, inner - 40)

    height = PAD + 58 + 8 + 34 + 40
    height += len(head_lines) * (head_sz + 14) + 26
    for lines in point_lines:
        height += len(lines) * (body_sz + 12) + LINE_GAP
    if quote_text:
        height += 26 + 26 + len(quote_lines) * (quote_sz + 10) + 28
    height += 70 + PAD

    card = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((0, 0, WIDTH - 1, height - 1), radius=28, fill=CARD)
    draw.rounded_rectangle((0, 0, 12, height - 1), radius=6, fill=ACCENT)

    y = PAD
    draw.text((PAD, y), "今日群聊总结", font=title_font, fill=TEXT)
    y += 58 + 8
    meta = f"{date_text} · {stat['messages']} 条消息 · {stat['users']} 人参与"
    if stat.get("span"):
        meta += f" · {stat['span']}"
    draw.text((PAD, y), meta, font=meta_font, fill=MUTED)
    y += 34 + 40

    for line in head_lines:
        draw.text((PAD, y), line, font=head_font, fill=ACCENT)
        y += head_sz + 14
    y += 26

    for lines in point_lines:
        draw.text((PAD, y), "·", font=body_font, fill=ACCENT)
        for line in lines:
            draw.text((PAD + 34, y), line, font=body_font, fill=TEXT)
            y += body_sz + 12
        y += LINE_GAP

    if quote_text:
        y += 26
        draw.rounded_rectangle(
            (PAD, y, PAD + 6, y + 26 + len(quote_lines) * (quote_sz + 10)),
            radius=3,
            fill=ACCENT,
        )
        y += 4
        for line in quote_lines:
            draw.text((PAD + 26, y), line, font=quote_font, fill=MUTED)
            y += quote_sz + 10

    footer = bot_config.format_copy(
        bot_config.copywriting().get("summaryFooter", "由 {brandName} 自动生成")
    )
    draw.text((PAD, height - PAD - 26), footer, font=footer_font, fill=MUTED)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    safe_gid = chat_log._safe_id(group_id)[:12]
    target = OUT_DIR / f"summary-{safe_gid}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.png"
    card.save(target, "PNG", optimize=True)
    _prune_cache()
    log(f"生成 {target.name} ({target.stat().st_size // 1024}KB)")
    return target


def _prune_cache(keep: int = 40) -> None:
    try:
        files = sorted(OUT_DIR.glob("summary-*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[keep:]:
            old.unlink(missing_ok=True)
    except Exception:
        pass


if __name__ == "__main__":
    group = sys.argv[1] if len(sys.argv) > 1 else ""
    if not group:
        print("usage: python chat_summary.py <group_id>")
        raise SystemExit(2)
    print(build(group))
