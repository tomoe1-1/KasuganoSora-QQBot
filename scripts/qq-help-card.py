"""渲染「/帮助」指令的说明卡片 PNG（根据当前角色模板与协议能力动态生成）。"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bot_config

ROOT = HERE.parent
OUT = ROOT / "logs" / "help" / "help.png"
_HELP_LOCK = threading.Lock()

WIDTH = 1000
PAD = 56
INNER = WIDTH - 2 * PAD

BG = (23, 24, 28)
CARD = (31, 32, 38)
TEXT = (245, 245, 247)
MUTED = (154, 154, 162)
ACCENT = (146, 178, 255)
LINE = (45, 46, 54)


def _font(bold: bool, size: int):
    reg, bld, _ = bot_config.font_paths()
    path = bld if bold else reg
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int) -> list[str]:
    lines, current = [], ""
    for char in text:
        trial = current + char
        if draw.textlength(trial, font=font) <= width or not current:
            current = trial
        else:
            lines.append(current)
            current = char
    if current:
        lines.append(current)
    return lines


def build(protocol: str | None = None) -> Path:
    cfg = bot_config.load_config()
    proto = (protocol or bot_config.get_protocol(cfg)).lower()
    prof = bot_config.load_profile(cfg)
    cw = bot_config.copywriting(cfg)

    bname = bot_config.bot_name(cfg)
    chat_cmd = bot_config.chat_command_display(cfg)
    meme_cmd = bot_config.meme_command_display(cfg)
    special_label = str(prof.get("specialRoleLabel") or "哥哥")
    allow_all_rem = bool(cfg.get("reminderAllowAll", True))

    title = bot_config.format_copy(cw.get("helpTitle", "{botName} 使用说明"), cfg)
    subtitle = f"群里 @我、喊「{bname}」或发 {chat_cmd} 即可接话"

    qtan_tip = (
        "发图片、引用图片或 /Q弹 @某人 揉头像"
        if proto == "onebot"
        else "发图片或引用图片 + /Q弹"
    )
    rem_tip = (
        "到点在群里 @提醒 · 群友可用"
        if allow_all_rem
        else f"到点在群里 @提醒 · 仅{special_label}可用"
    )

    items = [
        (chat_cmd, [
            f"用{bname}的口吻聊天，支持看图与上下文",
            f"@某人 可让{bname}点评对方 · 每人 4 秒冷却",
        ]),
        ("/找图", [
            "按角色名或英文 tag 从图库搜图，最多 2 张",
            f"例：/找图 {bot_config.full_name(cfg)} 2；/找图 随机图",
        ]),
        ("/Q弹", [qtan_tip, "把图片揉成果冻导出 GIF · 每人 60 秒"]),
        ("/聊天总结", ["把当天群聊压成一张要点卡片（至少 5 条消息）"]),
        ("/天气", ["例：/天气 北京，渲染多日预报卡片"]),
        ("/身份卡 & /表情包", ["查看发言画像与记忆档案；随机发送角色表情包"]),
        ("定时提醒", ["直接说「明天下午三点提醒我交表」或「10分钟后提醒我喝水」", rem_tip]),
        ("小工具（命中才查）", [
            "天气：北京天气  |  时间：现在几点",
            "算数：算一下 (3+5)*2  |  B站：B站搜一下猫猫",
        ]),
        ("长期记忆", ["聊过的内容自动索引进 SQLite", "问「还记得上次……」即可检索旧消息"]),
        ("Muse 自主智能体", [
            "后台长任务：「后台帮我深度调研…并做成Excel/PPT」「任务进度」「取消任务 #M01」",
            "持续盯梢：「帮我盯着 阴阳师新式神官宣」「我的盯梢」「今日简报」",
            "记忆与专题：「记住我…」「你记得关于我的什么」「#专题名 深入讨论」",
            f"计划审批与语音：「批准/驳回 #P01」「用语音说…」· 支持私聊{bname}专属助理模式",
        ]),
        ("自动任务", ["主动插话、B 站分享、22:30 晚安、节日祝福、每日早报" + ("、周末频道发帖" if proto == "official" else "")]),
        (meme_cmd, ["趣味三段表情包互动，触发三次会冷静 10 分钟"]),
        ("群成员与群管", [
            f"查等级分布、1级号人数、查潜水成员（如「@{bname} 群里1级号有多少」）",
            f"禁言/解禁、全员禁言、改名片、踢人与确认清理（仅{special_label}/群主生效）",
        ]),
        ("/撤回", [f"撤回{bname}上一条或引用撤回任意消息（仅{special_label}/群主生效）"]),
    ]

    footer_key = "helpFooterOnebot" if proto == "onebot" else "helpFooterOfficial"
    footer = bot_config.format_copy(cw.get(footer_key, ""), cfg)

    title_font = _font(True, 46)
    sub_font = _font(False, 24)
    item_font = _font(True, 30)
    body_font = _font(False, 25)
    foot_font = _font(False, 21)

    probe = ImageDraw.Draw(Image.new("RGB", (WIDTH, 10)))
    blocks = []
    for name, lines in items:
        wrapped = []
        for line in lines:
            wrapped.extend(_wrap(probe, line, body_font, INNER - 24))
        blocks.append((name, wrapped))

    footer_lines = _wrap(probe, footer, foot_font, INNER) if footer else []
    height = PAD + 46 + 12 + 24 + 34
    for _, wrapped in blocks:
        height += 30 + 12 + len(wrapped) * (25 + 10) + 20
    height += 24 + max(1, len(footer_lines)) * (21 + 6) + PAD + 16

    card = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((0, 0, WIDTH - 1, height - 1), radius=28, fill=CARD)
    draw.rounded_rectangle((0, 0, 10, height - 1), radius=5, fill=ACCENT)

    x = PAD
    y = PAD
    draw.text((x, y), title, font=title_font, fill=TEXT)
    y += 46 + 12
    draw.text((x, y), subtitle, font=sub_font, fill=MUTED)
    y += 24 + 34

    for index, (name, wrapped) in enumerate(blocks):
        draw.text((x, y), name, font=item_font, fill=ACCENT)
        y += 30 + 12
        for line in wrapped:
            draw.text((x + 2, y), line, font=body_font, fill=TEXT)
            y += 25 + 10
        y += 20
        if index < len(blocks) - 1:
            draw.line((x, y - 10, WIDTH - PAD, y - 10), fill=LINE, width=1)

    if footer_lines:
        y += 4
        for line in footer_lines:
            draw.text((x, y), line, font=foot_font, fill=MUTED)
            y += 21 + 6

    with _HELP_LOCK:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        tmp = OUT.with_name(f"{OUT.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        card.save(tmp, "PNG", optimize=True)
        tmp.replace(OUT)
    return OUT


if __name__ == "__main__":
    print(build())
