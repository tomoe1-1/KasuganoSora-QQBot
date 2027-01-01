"""QQ 群机器人斜杠指令与裸指令解析/执行模块（从 qq-sticker-bot.py 抽离）。"""

from __future__ import annotations

import random
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import bot_config
import chat_summary
import group_admin
import image_source
import luna_help_menu
import luna_weather
import profiles
import scheduled_tasks
import sora_stickers
import tool_registry
import tools
from adapters.base import BotAdapter, MessageEvent

FIND_COOLDOWN = 300.0
QTAN_COOLDOWN = 60.0
SUMMARY_COOLDOWN = 600.0
HELP_COOLDOWN = 30.0
WEATHER_COOLDOWN = 10.0
STICKER_COOLDOWN = 10.0


def parse_command(text: str) -> tuple[str, str] | None:
    cleaned = (text or "").strip()
    if not cleaned or cleaned[0] not in ("/", "／"):
        return None
    body = cleaned[1:].strip()
    if not body:
        return None
    parts = body.split(None, 1)
    cmd = parts[0].strip().lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return cmd, args


def parse_bare_command(
    clean: str,
    cfg: dict[str, Any],
    *,
    has_image: bool = False,
    qq_jelly_mod: Any = None,
) -> tuple[str, str] | None:
    text = clean.strip()
    low = text.lower()
    exact_map = {
        "帮助": "帮助",
        "菜单": "帮助",
        "使用说明": "帮助",
        "help": "帮助",
        "聊天总结": "聊天总结",
        "今日总结": "聊天总结",
        "身份卡": "身份卡",
        "我的身份卡": "身份卡",
        "表情包": "表情包",
        "随机表情包": "表情包",
        "发表情": "表情包",
        "发个表情": "表情包",
        "发表情包": "表情包",
        "发个表情包": "表情包",
        "来个表情": "表情包",
        "来个表情包": "表情包",
        "来张表情包": "表情包",
        "给个表情": "表情包",
        "撤回": "撤回",
    }
    if low in exact_map:
        return exact_map[low], ""
    for mc in bot_config.meme_commands(cfg):
        if low == mc:
            return mc, ""
    m_find = re.match(r"^(?:找图|搜图)\s+(.+)$", text)
    if m_find:
        return "找图", m_find.group(1).strip()
    if text in ("找图", "搜图"):
        return "找图", ""
    m_w = re.match(r"^(?:今日|今天|明日|明天|现在)?天气\s+(\S.*)$", text)
    if m_w:
        return "天气", tools.clean_city(m_w.group(1).strip()) or m_w.group(1).strip()
    if re.match(r"^[qQ]\s*弹(?:\s+(.*))?$", text) or (
        has_image and qq_jelly_mod is not None and qq_jelly_mod.wanted(text)
    ):
        rest = re.sub(r"^[qQ]\s*弹\s*", "", text).strip()
        return "q弹", rest
    return None


def weather_keyboard() -> dict[str, Any]:
    return {
        "content": {
            "rows": [
                {
                    "buttons": [
                        {
                            "id": "weather_again",
                            "render_data": {
                                "label": "查其他城市",
                                "visited_label": "查其他城市",
                                "style": 1,
                            },
                            "action": {
                                "type": 2,
                                "permission": {"type": 2},
                                "data": "/天气 ",
                                "enter": False,
                                "unsupport_tips": "请升级 QQ",
                            },
                        }
                    ]
                }
            ]
        }
    }


class ProgressTimer:
    """耗时指令（如 /找图）的渐进式提示定时器。"""

    def __init__(self, adapter: BotAdapter, group_id: str, reply_to: str | None) -> None:
        self.adapter = adapter
        self.group_id = group_id
        self.reply_to = reply_to
        self.seq = 1
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def next_seq(self) -> int:
        with self._lock:
            val = self.seq
            self.seq += 1
            return val

    def finish(self) -> None:
        self._done.set()

    def _run(self) -> None:
        if self._done.wait(3.5):
            return
        try:
            self.adapter.send_group_text(
                self.group_id, "……正在翻图库，等一下。", reply_to=self.reply_to, seq=self.next_seq()
            )
        except Exception:
            return
        if self._done.wait(7.0):
            return
        try:
            self.adapter.send_group_text(
                self.group_id, "图源有点慢，再等几秒……", reply_to=self.reply_to, seq=self.next_seq()
            )
        except Exception:
            pass


def dispatch_command(
    runtime: Any,
    event: MessageEvent,
    cmd: str,
    args: str,
    speaker: str,
    role_card: dict[str, Any],
    is_special: bool,
    is_priv: bool,
    is_owner: bool,
    *,
    qq_jelly_mod: Any,
    qq_help_card_mod: Any,
    sticker_dir: Path,
    log_fn: Callable[[str], None],
) -> None:
    gid = event.group_id
    uid = event.user_id
    cfg = runtime.live_cfg()
    cw = bot_config.copywriting(cfg)
    log_fn(f"command /{cmd} args={args[:40]!r} user={uid[:10]} priv={is_priv}")

    if cmd in ("帮助", "help", "菜单", "使用说明"):
        cmd_help(runtime, event, is_priv, qq_help_card_mod=qq_help_card_mod, log_fn=log_fn)
        return

    if cmd in ("天气", "weather"):
        runtime._enqueue_group(gid, lambda: cmd_weather(runtime, event, args, is_priv or is_special or is_owner))
        return

    if cmd in ("随机表情包", "表情包", "随机表情"):
        cmd_sticker(runtime, event, is_priv or is_special or is_owner, sticker_dir=sticker_dir, log_fn=log_fn)
        return

    if cmd in ("撤回", "recall"):
        cmd_recall(runtime, event, is_priv or is_special or is_owner)
        return

    if cmd in ("定时任务", "周期任务", "查看定时任务", "取消定时任务", "删除定时任务"):
        if gid.startswith("private:"):
            runtime.adapter.send_group_text(
                gid,
                "群周期定时任务需要在对应 QQ 群里设置哦（私聊可直接发「今日简报」「待审批」「批准 #P01」或创建个人提醒/盯梢）。",
                reply_to=event.message_id,
            )
            return

        def _run_sched() -> None:
            if event.reply_id and not event.reply_text:
                runtime.adapter.resolve_reply(event)
            res = scheduled_tasks.maybe_handle_schedule_command(
                runtime.adapter,
                event,
                f"{cmd} {args}".strip(),
                is_authorized=(is_priv or is_special or is_owner),
                is_special=is_special,
                owner_id=runtime.current_owner_id(),
            )
            if res:
                runtime.adapter.send_group_text(gid, res, reply_to=event.message_id)
                if is_priv or is_special or is_owner:
                    tool_registry.record_audit(
                        gid, f"{speaker or uid}({uid})", f"cmd:/{cmd}", f"{args[:80]} => {res[:60]}"
                    )
                log_fn(f"scheduled /{cmd} -> {gid[:12]}: {res[:50]}")

        runtime._enqueue_group(gid, _run_sched)
        return

    if cmd in (
        "群成员",
        "查等级",
        "等级",
        "查潜水",
        "禁言",
        "解禁",
        "解除禁言",
        "全员禁言",
        "踢人",
        "踢出",
        "踢",
        "清理",
        "确认清理",
        "取消清理",
        "改名片",
        "入群申请",
        "加群申请",
        "同意加群",
        "拒绝加群",
        "自动审批",
    ):
        if gid.startswith("private:"):
            runtime.adapter.send_group_text(
                gid,
                "群成员查询与群管操作需要在对应 QQ 群里执行哦（私聊可发「待审批」「批准 #P01」远程审批群计划单）。",
                reply_to=event.message_id,
            )
            return

        def _run_admin() -> None:
            if event.reply_id and not event.reply_text:
                runtime.adapter.resolve_reply(event)
            res = group_admin.handle_admin_or_query(
                runtime.adapter,
                event,
                f"{cmd} {args}".strip(),
                is_authorized=(is_priv or is_special or is_owner),
                is_special=is_special,
                owner_id=runtime.current_owner_id(),
            )
            if res:
                runtime.adapter.send_group_text(gid, res, reply_to=event.message_id)
                if is_priv or is_special or is_owner:
                    tool_registry.record_audit(
                        gid, f"{speaker or uid}({uid})", f"cmd:/{cmd}", f"{args[:80]} => {res[:60]}"
                    )
                log_fn(f"group_admin /{cmd} -> {gid[:12]}: {res[:50]}")

        runtime._enqueue_group(gid, _run_admin)
        return

    if cmd in ("聊天总结", "总结"):
        runtime._enqueue_group(gid, lambda: cmd_summary(runtime, event, is_priv))
        return

    if cmd in ("身份卡", "我的身份卡", "资料卡", "profile"):
        cmd_profile(runtime, event, speaker)
        return

    if cmd in ("q弹", "q"):
        runtime._enqueue_group(gid, lambda: cmd_qtan(runtime, event, args, is_priv, qq_jelly_mod=qq_jelly_mod))
        return

    if cmd in ("找图", "搜图"):
        runtime._enqueue_group(gid, lambda: cmd_find_image(runtime, event, args, is_priv))
        return

    if cmd in bot_config.meme_commands(cfg):
        cmd_meme_despise(runtime, event, is_priv, sticker_dir=sticker_dir, log_fn=log_fn)
        return

    if cmd in bot_config.chat_commands(cfg):
        runtime._handle_chat_message(
            event,
            args,
            speaker=speaker,
            role_card=role_card,
            is_special=is_special,
            is_priv=is_priv,
            is_owner=is_owner,
            optional=False,
            source="command",
        )
        return

    if event.is_at_bot or event.is_direct_at_event or runtime.adapter.protocol == "cli":
        msg = bot_config.format_copy(cw.get("unknownCommand", "发 /帮助 查看可用指令。"), cfg)
        runtime.adapter.send_group_text(gid, msg, reply_to=event.message_id)


def cmd_help(
    runtime: Any,
    event: MessageEvent,
    is_priv: bool,
    *,
    qq_help_card_mod: Any,
    log_fn: Callable[[str], None],
) -> None:
    gid = event.group_id
    if not runtime._check_cooldown("help", gid, HELP_COOLDOWN, bypass=is_priv):
        return
    cfg = runtime.live_cfg()
    cw = bot_config.copywriting(cfg)
    plain = bot_config.format_copy(cw.get("helpCapabilities", ""), cfg)

    if runtime.adapter.caps.markdown:
        try:
            md, kb = luna_help_menu.build()
            runtime.adapter.send_group_markdown(gid, md, keyboard=kb, reply_to=event.message_id)
            return
        except Exception as exc:
            log_fn(f"help markdown fallback: {exc}")

    try:
        card_path = qq_help_card_mod.build(protocol=runtime.adapter.protocol)
        runtime.adapter.send_group_image(gid, card_path, "help.png", reply_to=event.message_id)
        help_url = str(cfg.get("helpUrl") or "").strip()
        if help_url:
            runtime.adapter.send_group_text(gid, f"在线说明：{help_url}", reply_to=event.message_id, seq=2)
        return
    except Exception as exc:
        log_fn(f"help card fallback: {exc}")

    runtime.adapter.send_group_text(gid, plain, reply_to=event.message_id)


def cmd_weather(runtime: Any, event: MessageEvent, args: str, is_priv: bool) -> None:
    gid = event.group_id
    city = tools.clean_city(args.strip()) or args.strip()
    if not city:
        runtime.adapter.send_group_text(gid, "……要查哪里的天气？发 `/天气 北京` 试试。", reply_to=event.message_id)
        return
    if not runtime._check_cooldown("weather", gid, WEATHER_COOLDOWN, bypass=is_priv):
        return
    try:
        data = luna_weather.fetch(city)
        img = luna_weather.render(data)
        kb = weather_keyboard() if runtime.adapter.caps.keyboard else None
        runtime.adapter.send_group_image(gid, img, img.name, reply_to=event.message_id, keyboard=kb)
    except Exception as exc:
        runtime.adapter.send_group_text(gid, f"……天气没查到：{exc}", reply_to=event.message_id)


def cmd_sticker(
    runtime: Any,
    event: MessageEvent,
    is_priv: bool,
    *,
    sticker_dir: Path,
    log_fn: Callable[[str], None],
) -> None:
    gid = event.group_id
    if not runtime._check_cooldown("sticker", event.user_id, STICKER_COOLDOWN, bypass=is_priv):
        return
    files = sora_stickers.list_stickers(sticker_dir)
    if not files:
        runtime.adapter.send_group_text(gid, "……表情包文件夹里还没有图。", reply_to=event.message_id)
        return
    pick = random.choice(files)
    runtime.adapter.send_group_image(gid, pick, pick.name, reply_to=event.message_id)
    log_fn(f"sticker sent -> {gid[:12]} file={pick.name}")


def cmd_recall(runtime: Any, event: MessageEvent, allowed: bool) -> None:
    gid = event.group_id
    cfg = runtime.live_cfg()
    cw = bot_config.copywriting(cfg)
    if not allowed:
        runtime.adapter.send_group_text(
            gid,
            bot_config.format_copy(cw.get("notAllowedRecall", "只有特权用户才能撤回。"), cfg),
            reply_to=event.message_id,
        )
        return
    if event.reply_id:
        try:
            runtime.adapter.recall_message(gid, str(event.reply_id))
            runtime.adapter.send_group_text(gid, "……已经把那条消息撤回掉啦。", reply_to=event.message_id)
            return
        except Exception as exc:
            runtime.adapter.send_group_text(gid, f"……撤回引用消息失败：{exc}", reply_to=event.message_id)
            return
    last = runtime.adapter.get_last_sent(gid)
    if not last or not last.get("id"):
        runtime.adapter.send_group_text(
            gid,
            bot_config.format_copy(cw.get("noRecallTarget", "没有可撤回的消息。"), cfg),
            reply_to=event.message_id,
        )
        return
    if time.time() - float(last.get("ts") or 0) > 115:
        runtime.adapter.send_group_text(
            gid,
            bot_config.format_copy(cw.get("recallExpired", "超过两分钟撤回不了。"), cfg),
            reply_to=event.message_id,
        )
        return
    try:
        runtime.adapter.recall_message(gid, str(last["id"]))
        runtime.adapter.clear_last_sent(gid)
        runtime.adapter.send_group_text(
            gid,
            bot_config.format_copy(cw.get("recallDone", "已撤回。"), cfg),
            reply_to=event.message_id,
        )
    except Exception as exc:
        runtime.adapter.send_group_text(gid, f"……撤回失败：{exc}", reply_to=event.message_id)


def cmd_summary(runtime: Any, event: MessageEvent, is_priv: bool) -> None:
    gid = event.group_id
    if not runtime._check_cooldown("summary", gid, SUMMARY_COOLDOWN, bypass=is_priv):
        runtime.adapter.send_group_text(gid, "……刚总结过没多久，等会儿再看吧。", reply_to=event.message_id)
        return
    try:
        img = chat_summary.build(gid)
        runtime.adapter.send_group_image(gid, img, img.name, reply_to=event.message_id)
    except ValueError as exc:
        runtime._clear_cooldown("summary", gid)
        cnt = str(exc)
        hint = f"……今天群里只记到 {cnt} 条消息，至少 5 条才能生成总结卡片。"
        if not runtime.adapter.caps.all_group_msgs:
            hint += "（QQ 官方机器人需在群设置开启「接收全部消息」）"
        runtime.adapter.send_group_text(gid, hint, reply_to=event.message_id)
    except Exception as exc:
        runtime._clear_cooldown("summary", gid)
        runtime.adapter.send_group_text(gid, f"……总结卡片生成失败：{exc}", reply_to=event.message_id)


def cmd_profile(runtime: Any, event: MessageEvent, speaker: str) -> None:
    gid = event.group_id
    uid = event.user_id
    data = profiles.load(uid)
    if not data or int(data.get("messages", 0)) == 0:
        runtime.adapter.send_group_text(gid, "……还没记到你的发言记录，多聊几句再看吧。", reply_to=event.message_id)
        return
    card = profiles.summary(uid, limit=260)
    if not card:
        card = f"昵称:{data.get('name') or speaker or uid} | 累计发言:{data.get('messages', 0)}条（满 3 条生成完整画像）"
    runtime.adapter.send_group_text(gid, f"【玩家身份卡】\n{card}", reply_to=event.message_id)


def cmd_meme_despise(
    runtime: Any,
    event: MessageEvent,
    is_priv: bool,
    *,
    sticker_dir: Path,
    log_fn: Callable[[str], None],
) -> None:
    gid = event.group_id
    uid = event.user_id
    cw = bot_config.copywriting(runtime.live_cfg())
    key = (gid, uid)
    with runtime._lock:
        level = runtime._despise_count.get(key, 0) + 1
        runtime._despise_count[key] = 0 if level >= 3 else level

    sticker = sticker_dir / "sora-pout.jpg"
    if not sticker.exists():
        sticker = sticker_dir / f"sticker-{min(3, level)}.jpg"
    seq = 1
    if sticker.exists():
        try:
            runtime.adapter.send_group_image(gid, sticker, sticker.name, reply_to=event.message_id, seq=seq)
            seq += 1
        except Exception as exc:
            log_fn(f"meme sticker failed: {exc}")

    if level >= 3 and not is_priv:
        lines = cw.get("despiseLines") or ["……安静十分钟吧。"]
        runtime._punish(gid, uid, event.message_id, random.choice(lines), minutes=10)
    elif not sticker.exists():
        levels = cw.get("despiseLevels") or ["嫌弃", "极度嫌弃", "拉黑警告"]
        runtime.adapter.send_group_text(
            gid, f"……[{levels[min(len(levels) - 1, level - 1)]}]", reply_to=event.message_id, seq=seq
        )


def cmd_qtan(
    runtime: Any,
    event: MessageEvent,
    args: str,
    is_priv: bool,
    *,
    qq_jelly_mod: Any,
) -> None:
    gid = event.group_id
    uid = event.user_id
    if event.reply_id and not event.reply_image_urls:
        runtime.adapter.resolve_reply(event)

    urls = list(event.image_urls) + list(event.reply_image_urls)
    if not urls and runtime.adapter.caps.avatars:
        for m in event.mentions:
            if not m.is_bot:
                av = runtime.adapter.get_user_avatar_url(m.user_id)
                if av:
                    urls.append(av)
                    break

    if not urls:
        tip = (
            "……要把图片和 /Q弹 一起发、引用图片，或者 /Q弹 @某人 揉头像。"
            if runtime.adapter.caps.avatars
            else "……要把图片和 /Q弹 放在同一条消息里，或者引用图片再发 /Q弹。"
        )
        runtime.adapter.send_group_text(gid, tip, reply_to=event.message_id)
        return

    if not runtime._check_cooldown("qtan", uid, QTAN_COOLDOWN, bypass=is_priv):
        runtime.adapter.send_group_text(gid, "……刚揉过一张，歇一会儿再发。", reply_to=event.message_id)
        return

    inflight_key = ("qtan", uid)
    with runtime._lock:
        if inflight_key in runtime._inflight:
            return
        runtime._inflight.add(inflight_key)
    try:
        model = "beat" if qq_jelly_mod.wants_beat(args) else "classic"
        gif_path = qq_jelly_mod.generate(urls[0], model=model)
        runtime.adapter.send_group_image(gid, gif_path, gif_path.name, reply_to=event.message_id)
    except Exception as exc:
        runtime._clear_cooldown("qtan", uid)
        runtime.adapter.send_group_text(gid, f"……果冻动图制作失败：{exc}", reply_to=event.message_id)
    finally:
        with runtime._lock:
            runtime._inflight.discard(inflight_key)


def cmd_find_image(runtime: Any, event: MessageEvent, args: str, is_priv: bool) -> None:
    gid = event.group_id
    uid = event.user_id
    cfg = runtime.live_cfg()
    raw = args.strip()
    if not raw:
        fname = bot_config.full_name(cfg)
        runtime.adapter.send_group_text(
            gid,
            f"……要找谁的图？例：`/找图 {fname}`、`/找图 {fname} 2` 或 `/找图 随机图`",
            reply_to=event.message_id,
        )
        return
    if not runtime._check_cooldown("find", uid, FIND_COOLDOWN, bypass=is_priv):
        runtime.adapter.send_group_text(gid, "……找图冷却中（每人 5 分钟一次），等会儿再来。", reply_to=event.message_id)
        return

    inflight_key = ("find", uid)
    with runtime._lock:
        if inflight_key in runtime._inflight:
            return
        runtime._inflight.add(inflight_key)

    count = 1
    m_cnt = re.match(r"^(.*?)\s+(\d+)$", raw)
    if m_cnt and m_cnt.group(1).strip():
        raw = m_cnt.group(1).strip()
        count = min(2, max(1, int(m_cnt.group(2))))

    progress = ProgressTimer(runtime.adapter, gid, event.message_id)
    if not runtime.sync_workers:
        progress.start()

    try:
        if raw.lower() in ("随机", "随机图", "random"):
            paths, _ = image_source.fetch_random(count=count)
        else:
            paths, _ = image_source.fetch_images(raw, count=count)
        progress.finish()
        for img_path in paths[:2]:
            runtime.adapter.send_group_image(
                gid, img_path, img_path.name, reply_to=event.message_id, seq=progress.next_seq()
            )
    except image_source.ImageNotFound as exc:
        runtime._clear_cooldown("find", uid)
        progress.finish()
        runtime.adapter.send_group_text(
            gid,
            f"……图库里没找到「{exc}」，换个角色名或英文 tag 试试。",
            reply_to=event.message_id,
            seq=progress.next_seq(),
        )
    except Exception as exc:
        runtime._clear_cooldown("find", uid)
        progress.finish()
        runtime.adapter.send_group_text(
            gid,
            f"……找图失败（可能是图源网络波动）：{exc}",
            reply_to=event.message_id,
            seq=progress.next_seq(),
        )
    finally:
        progress.finish()
        with runtime._lock:
            runtime._inflight.discard(inflight_key)
