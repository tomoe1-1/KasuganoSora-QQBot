#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ 群机器人主入口（支持 OneBot v11 / QQ 官方开放平台双协议 + 本地 CLI 模拟器）。

功能：
- 群聊对话：被 @、提到名字或发 /穹（可配置）时接话，带上下文、角色身份、看图与记忆
- 找图：/找图 角色名 [1|2]，最多两张
- Q 弹动图：/Q弹（带图、引用图，或 OneBot 下 @某人揉头像），导出果冻 GIF
- 聊天总结：/聊天总结，把当天群聊压成一张卡片 PNG
- 自动任务：主动插话、B 站分享、晚安、节日祝福、QQ 频道发帖、长期记忆索引、定时提醒
- 输入检测：刷屏限流，拦截伪系统消息、套提示词与超长灌水
- 玩家身份卡：本地零模型统计昵称、发言数和话题（支持 /身份卡 查看）
- 提醒：说「明天下午三点提醒我交表」等，到点在群里 @ 提醒
- 小工具：天气、时间、算数、B 站搜索，命中才查，不占普通聊天 prompt
- 长期记忆：聊天记录索引进 SQLite，问「还记得上次……」时检索旧消息
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.util
import json
import os
import queue
import random
import re
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import background_loops
import bot_commands
import bot_config
import chat_log
import group_admin
import group_guard
import input_guard
import knowledge_base
import llm_client
import luna_bili
import agent_run
import luna_chat
import luna_roles
import luna_weather
import luna_welcome
import muse_agent
import muse_approval
import muse_memory
import muse_threads
import profiles
import reminders
import scheduled_tasks
import sora_stickers
import storage_utils
import tool_registry
import tools
import voice_engine
from adapters import (
    BotAdapter,
    BotEvent,
    BotJoinGroupEvent,
    GroupFileUploadEvent,
    GroupJoinRequestEvent,
    MemberJoinEvent,
    RecallEvent,
    MessageEvent,
    create_adapter,
)

LOGS_DIR = ROOT / "logs"
STICKER_DIR = ROOT / "表情包"
GROUPS_PATH = LOGS_DIR / "groups.json"
CONTROL_PATH = LOGS_DIR / "bot-control.json"
NAMES_PATH = LOGS_DIR / "names.json"
OWNERS_PATH = LOGS_DIR / "owners.json"
IMG_CACHE_DIR = LOGS_DIR / "incoming-images"
REPLIES_LOG_PATH = LOGS_DIR / "bot-replies.jsonl"

CHAT_COOLDOWN = 4.0
FIND_COOLDOWN = 300.0
QTAN_COOLDOWN = 60.0
SUMMARY_COOLDOWN = 600.0
HELP_COOLDOWN = 30.0
WEATHER_COOLDOWN = 10.0
STICKER_COOLDOWN = 10.0

CAPABILITY_ASK_RE = re.compile(
    r"^(?:现在|请问|告诉我)?(?:你会什么|你能做什么|你可以做什么|你能干什么|你能干嘛|你可以干嘛|"
    r"你有什么功能|你有哪些功能|你有什么说明|你有什么用|你有什么权限|你有哪些权限|"
    r"怎么用|怎么玩|功能列表|功能介绍|使用说明|菜单|指令列表)[？?吗呢呀吧!！。.]*$"
)
RESUME_CMD_RE = re.compile(
    r"^(?:继续|接着|接着做|继续做|继续吧|继续呀|继续啊|再试一次|重试|重新生成|继续生成|"
    r"继续刚才的|接着刚才的|继续做表|继续做表格|做成表格|做成表|继续做ppt|做成ppt)[!！。.~～]*$",
    re.I,
)


def _load_hyphen_module(filename: str, mod_name: str):
    path = HERE / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


qq_jelly = _load_hyphen_module("qq-jelly.py", "qq_jelly_mod")
qq_help_card = _load_hyphen_module("qq-help-card.py", "qq_help_card_mod")


def log(message: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [bot] {message}", flush=True)


def _read_json(path: Path, default: Any) -> Any:
    return storage_utils.read_json(path, default)


def _write_json(path: Path, data: Any) -> None:
    try:
        storage_utils.atomic_write_json(path, data, trailing_newline=False)
    except Exception:
        pass


parse_command = bot_commands.parse_command
weather_keyboard = bot_commands.weather_keyboard
ProgressTimer = bot_commands.ProgressTimer


class BotRuntime:
    """核心群聊事件路由器与后台调度器（完全与协议解耦，可直接单测）。"""

    def __init__(
        self,
        adapter: BotAdapter,
        cfg: dict[str, Any] | None = None,
        *,
        sync_workers: bool = False,
        cfg_path: Path | None = None,
    ) -> None:
        self.adapter = adapter
        self._cfg_path = cfg_path
        self._hot_reload_cfg = cfg is None or cfg_path is not None
        self.cfg = cfg if cfg is not None else bot_config.load_config(cfg_path)
        self.sync_workers = sync_workers
        self.owner_user_id = bot_config.get_owner_user_id(self.cfg)
        self.groups: list[str] = bot_config.get_configured_groups(self.cfg)

        self._lock = threading.RLock()
        self._seen_msgs: list[str] = []
        self._seen_set: set[str] = set()
        self._cooldowns: dict[tuple[str, str], float] = {}
        self._penalties: dict[str, float] = {}
        self._despise_count: dict[tuple[str, str], int] = {}
        self._repeat_tracker: dict[tuple[str, str], tuple[str, int, float]] = {}
        self._strike_counts: dict[tuple[str, str, str], int] = {}
        self._inflight: set[tuple[str, ...]] = set()
        self._recent_chat_reqs: dict[tuple[str, str], tuple[str, float, str]] = {}
        self._recalled: dict[tuple[str, str], float] = {}
        self._chat_cancel: dict[tuple[str, str], threading.Event] = {}
        self._last_direct_reply: dict[tuple[str, str], tuple[float, str]] = {}
        self._interrupted_tasks: dict[tuple[str, str], dict[str, Any]] = {}
        self._last_auto_sticker_ts: dict[str, float] = {}
        self._pending_welcomes: dict[str, list[MemberJoinEvent]] = {}
        self._welcome_timers: dict[str, threading.Timer] = {}
        self._group_queues: dict[str, queue.Queue] = {}
        self._stop_event = threading.Event()
        self._ctrl_cache: tuple[str, float, dict[str, Any]] = ("", -1.0, {})
        self._persisted_groups: set[str] = set()
        self._reply_writes = 0

        self.names: dict[str, str] = _read_json(NAMES_PATH, {})
        if not isinstance(self.names, dict):
            self.names = {}
        self.owners: dict[str, list[str]] = _read_json(OWNERS_PATH, {})
        if not isinstance(self.owners, dict):
            self.owners = {}
        _saved_grps = _read_json(GROUPS_PATH, {})
        if isinstance(_saved_grps, dict):
            self._persisted_groups = {str(k) for k in _saved_grps.keys() if k}

        # 初始化已知成员与特权身份种子
        for gid in self.groups:
            luna_welcome.seed(gid)
        if self.owner_user_id:
            luna_roles.seed(self.owner_user_id, self.groups)
        # 独立事件分发线程池：确保 OneBot 纯 WebSocket 模式下 call_action 绝不在主收帧线程死锁，也不阻塞跨群事件流
        self._chat_executor = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="bot-chat")
        self._event_executor = concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="bot-evt")

    # ---------- 配置开关与群管理 ----------

    def live_cfg(self) -> dict[str, Any]:
        if self._hot_reload_cfg:
            loaded = bot_config.load_config(self._cfg_path)
            if loaded:
                return loaded
        return self.cfg

    def current_owner_id(self) -> str:
        if self._hot_reload_cfg:
            live = bot_config.get_owner_user_id(self.live_cfg())
            if live:
                return live
        return self.owner_user_id

    def control_enabled(self, key: str, default: bool) -> bool:
        ctrl: dict[str, Any] = {}
        p_key = str(CONTROL_PATH)
        if CONTROL_PATH.exists():
            try:
                mt = CONTROL_PATH.stat().st_mtime
                with self._lock:
                    if self._ctrl_cache[0] == p_key and self._ctrl_cache[1] == mt:
                        ctrl = self._ctrl_cache[2]
                    else:
                        loaded = _read_json(CONTROL_PATH, {})
                        ctrl = loaded if isinstance(loaded, dict) else {}
                        self._ctrl_cache = (p_key, mt, ctrl)
            except Exception:
                ctrl = {}
        if key in ctrl:
            return bool(ctrl[key])
        cfg = self.live_cfg()
        if key in cfg:
            return bool(cfg[key])
        return default

    def all_known_groups(self) -> list[str]:
        with self._lock:
            merged = list(self.groups)
        saved = _read_json(GROUPS_PATH, {})
        if isinstance(saved, dict):
            for gid in saved.keys():
                if gid and gid not in merged:
                    merged.append(gid)
        return merged

    def register_group(self, group_id: str) -> None:
        gid = str(group_id or "").strip()
        if not gid:
            return
        need_persist = False
        with self._lock:
            if gid not in self.groups:
                self.groups.append(gid)
            if gid not in self._persisted_groups:
                need_persist = True
        if not need_persist:
            return
        saved = _read_json(GROUPS_PATH, {})
        if not isinstance(saved, dict):
            saved = {}
        if gid not in saved:
            gname = (self.live_cfg().get("groupNames") or {}).get(gid) or self.adapter.get_group_name(gid) or ""
            with self._lock:
                saved = _read_json(GROUPS_PATH, {})
                if not isinstance(saved, dict):
                    saved = {}
                if gid not in saved:
                    saved[gid] = {"name": gname, "seen_at": int(time.time())}
                    _write_json(GROUPS_PATH, saved)
                self._persisted_groups.add(gid)
            luna_welcome.seed(gid)
        else:
            with self._lock:
                self._persisted_groups.add(gid)

    def in_chat_window(self, now: datetime | None = None) -> bool:
        if self.adapter.protocol == "cli":
            return True
        win = self.live_cfg().get("chatWindow")
        if not isinstance(win, list) or len(win) != 2:
            return True
        now = now or datetime.now()
        try:
            sh, sm = (int(x) for x in str(win[0]).split(":"))
            eh, em = (int(x) for x in str(win[1]).split(":"))
            cur = now.hour * 60 + now.minute
            start = sh * 60 + sm
            end = eh * 60 + em
            if start <= end:
                return start <= cur <= end
            return cur >= start or cur <= end
        except Exception:
            return True

    def _check_cooldown(self, bucket: str, key: str, seconds: float, bypass: bool = False) -> bool:
        if bypass or seconds <= 0:
            return True
        now = time.time()
        ck = (bucket, key)
        with self._lock:
            if len(self._cooldowns) > 4000:
                cutoff = now - 3600
                self._cooldowns = {k: v for k, v in self._cooldowns.items() if v > cutoff}
            last = self._cooldowns.get(ck, 0.0)
            if now - last < seconds:
                return False
            self._cooldowns[ck] = now
            return True

    def _clear_cooldown(self, bucket: str, key: str) -> None:
        with self._lock:
            self._cooldowns.pop((bucket, key), None)

    def _remember_name(self, user_id: str, name: str) -> None:
        if not user_id or not name:
            return
        with self._lock:
            if self.names.get(user_id) != name:
                self.names[user_id] = name[:40]
                snap = dict(self.names)
                _write_json(NAMES_PATH, snap)

    def _remember_owner(self, group_id: str, user_id: str) -> None:
        if not group_id or not user_id:
            return
        with self._lock:
            arr = self.owners.setdefault(group_id, [])
            if user_id not in arr:
                arr.append(user_id)
                snap = {k: list(v) for k, v in self.owners.items()}
                _write_json(OWNERS_PATH, snap)

    def _is_group_owner(self, event: MessageEvent) -> bool:
        if event.sender_role == "owner":
            return True
        # OneBot 协议下 sender_role 是实时权威角色，若已卸任群主则从缓存撤销特权
        if self.adapter.protocol == "onebot" and event.sender_role in ("admin", "member"):
            with self._lock:
                arr = self.owners.get(event.group_id)
                if isinstance(arr, list) and event.user_id in arr:
                    arr.remove(event.user_id)
                    snap = {k: list(v) for k, v in self.owners.items()}
                    _write_json(OWNERS_PATH, snap)
            return False
        with self._lock:
            return event.user_id in (self.owners.get(event.group_id) or [])

    def _log_reply(self, group_id: str, user_id: str, source: str, reply_text: str) -> None:
        with self._lock:
            try:
                REPLIES_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
                entry = {
                    "ts": int(time.time()),
                    "group": group_id,
                    "user": user_id,
                    "source": source,
                    "text": reply_text[:300],
                }
                with REPLIES_LOG_PATH.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._reply_writes += 1
                # 体积超过 1MB 自动裁剪保留最近 500 条（留足余量防反复重写）
                if self._reply_writes % 30 == 0 and REPLIES_LOG_PATH.stat().st_size > 1_000_000:
                    lines = REPLIES_LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()[-500:]
                    tmp = REPLIES_LOG_PATH.with_name(f"{REPLIES_LOG_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    tmp.replace(REPLIES_LOG_PATH)
            except Exception:
                pass

    def _punish(
        self,
        group_id: str,
        user_id: str,
        reply_to: str | None,
        line: str,
        minutes: int = 10,
    ) -> None:
        try:
            self.adapter.send_group_text(group_id, line, reply_to=reply_to)
        except Exception as exc:
            log(f"punish send warn: {exc}")
        try:
            self.adapter.mute_member(group_id, user_id, minutes=minutes)
        except Exception:
            # 禁言失败（权限不足或 CLI 模式）时退回本地静默惩罚
            with self._lock:
                now_t = time.time()
                if len(self._penalties) > 2000:
                    self._penalties = {k: v for k, v in self._penalties.items() if v > now_t}
                self._penalties[user_id] = now_t + minutes * 60

    def _enqueue_group(self, group_id: str, fn) -> bool:
        if self.sync_workers:
            fn()
            return True
        with self._lock:
            q = self._group_queues.get(group_id)
            if q is None:
                q = queue.Queue(maxsize=32)
                self._group_queues[group_id] = q
                t = threading.Thread(
                    target=self._group_worker,
                    args=(group_id, q),
                    name=f"reply-{group_id[:6]}",
                    daemon=True,
                )
                t.start()
        try:
            q.put_nowait(fn)
            return True
        except queue.Full:
            log(f"group queue full: {group_id[:10]}")
            return False

    def _group_worker(self, group_id: str, q: queue.Queue) -> None:
        while not self._stop_event.is_set():
            try:
                fn = q.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                fn()
            except Exception as exc:
                log(f"worker error ({group_id[:10]}): {exc}")
            finally:
                q.task_done()

    def _download_images(self, urls: list[str], message_id: str) -> list[Path]:
        if not urls:
            return []
        IMG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        allowed_roots = [
            (ROOT / "logs").resolve(),
            (ROOT / "picture").resolve(),
            (ROOT / "表情包").resolve(),
            (ROOT / "runtime" / "napcat").resolve(),
            IMG_CACHE_DIR.resolve().parent,
        ]

        def _safe_local_img(cand: Path) -> Path | None:
            try:
                rp = cand.resolve()
            except Exception:
                return None
            if not rp.exists() or not rp.is_file() or rp.stat().st_size > 15 * 1024 * 1024:
                return None
            for base in allowed_roots:
                try:
                    rp.relative_to(base)
                    return rp
                except ValueError:
                    continue
            return None

        out: list[Path] = []
        for idx, url in enumerate(urls[:2]):
            if not url:
                continue
            raw_u = str(url).strip()
            if raw_u.lower().startswith("file://"):
                parsed = urllib.parse.urlparse(raw_u)
                if parsed.netloc and parsed.netloc.lower() != "localhost":
                    continue
                fpath = urllib.parse.unquote(parsed.path or "")
                if re.match(r"^/[A-Za-z]:", fpath):
                    fpath = fpath[1:]
                local = _safe_local_img(Path(fpath))
                if local is not None:
                    out.append(local)
                continue
            if not raw_u.startswith(("http://", "https://")):
                local = _safe_local_img(Path(raw_u))
                if local is not None:
                    out.append(local)
                continue
            try:
                _, status, _, body, err = web_research._safe_http_get(
                    raw_u,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=15,
                    max_bytes=15 * 1024 * 1024,
                    fail_on_truncate=True,
                )
                if err or status >= 400 or not body:
                    log(f"download image skipped/failed: {err or f'HTTP {status}'}")
                    continue
                safe_mid = re.sub(r"[^0-9A-Za-z_-]+", "_", message_id or str(int(time.time())))[:32]
                dest = IMG_CACHE_DIR / f"{safe_mid}-{idx}.jpg"
                dest.write_bytes(body)
                out.append(dest)
            except Exception as exc:
                log(f"download image failed: {exc}")
        return out

    # ---------- 事件入口 ----------

    def handle_event(self, event: BotEvent) -> None:
        if isinstance(event, RecallEvent):
            key = (event.group_id, event.message_id)
            with self._lock:
                now = time.monotonic()
                self._recalled[key] = now
                while self._recalled:
                    oldest = next(iter(self._recalled))
                    if len(self._recalled) <= 4096 and now - self._recalled[oldest] < 900:
                        break
                    self._recalled.pop(oldest)
                token = self._chat_cancel.get(key)
                if token:
                    token.set()
            return
        if isinstance(event, BotJoinGroupEvent):
            self.register_group(event.group_id)
            log(f"机器人加入新群: {event.group_id}")
            return

        if isinstance(event, MemberJoinEvent):
            self._handle_member_join(event)
            return

        if isinstance(event, GroupJoinRequestEvent):
            self._handle_join_request(event)
            return

        if isinstance(event, GroupFileUploadEvent):
            self.register_group(event.group_id)
            tool_registry.record_recent_group_file(
                event.group_id,
                {
                    "name": event.file_name,
                    "file_id": event.file_id,
                    "busid": event.busid,
                    "size": event.file_size,
                    "url": event.url,
                },
            )
            log(f"group file uploaded -> {event.group_id[:12]} file={event.file_name}")
            return

        if isinstance(event, MessageEvent):
            self._handle_message(event)

    def _handle_join_request(self, event: GroupJoinRequestEvent) -> None:
        self.register_group(event.group_id)
        if self.control_enabled("pause", False):
            return

        def job() -> None:
            try:
                msg = group_admin.on_join_request(self.adapter, event)
                log(f"join_request handled -> {event.group_id[:12]} user={event.user_id}: {msg[:60]}")
            except Exception as exc:
                log(f"join_request handle failed: {exc}")

        self._enqueue_group(event.group_id, job)

    def _handle_member_join(self, event: MemberJoinEvent) -> None:
        self.register_group(event.group_id)
        if self.control_enabled("pause", False) or not self.control_enabled("welcome", True):
            return
        if event.user_id == self.current_owner_id():
            return
        if not luna_welcome.is_new(event.group_id, event.user_id):
            return

        # 立刻记为已入群，防止同一人被重复触发，但绝不再因冷却丢弃同批入群的其他新人
        luna_welcome.mark_seen(event.group_id, event.user_id)

        if self.sync_workers:
            self._send_welcome_batch(event.group_id, [event])
            return

        gid = event.group_id
        to_send: list[MemberJoinEvent] = []
        with self._lock:
            batch = self._pending_welcomes.setdefault(gid, [])
            if all(e.user_id != event.user_id for e in batch):
                batch.append(event)
            old_timer = self._welcome_timers.pop(gid, None)
            if old_timer is not None:
                old_timer.cancel()
            # 若 3 秒内连续多人入群（如管理员批量通过申请），自动合并成一条 @ 全员的欢迎语，一个不漏
            if len(batch) >= 10:
                to_send = self._pending_welcomes.pop(gid, [])
            else:
                timer = threading.Timer(3.0, self._flush_welcomes, args=(gid,))
                timer.daemon = True
                self._welcome_timers[gid] = timer
                timer.start()
        if to_send:
            self._enqueue_group(gid, lambda b=to_send: self._send_welcome_batch(gid, b))

    def _flush_welcomes(self, group_id: str) -> None:
        with self._lock:
            self._welcome_timers.pop(group_id, None)
            batch = self._pending_welcomes.pop(group_id, [])
        if not batch:
            return
        self._enqueue_group(group_id, lambda b=batch: self._send_welcome_batch(group_id, b))

    def _send_welcome_batch(self, group_id: str, batch: list[MemberJoinEvent]) -> None:
        if not batch:
            return
        if len(batch) == 1:
            ev = batch[0]
            md, kb, plain = luna_welcome.join_card(ev.user_id, ev.sender_name)
            try:
                if self.adapter.caps.markdown:
                    self.adapter.send_group_markdown(
                        group_id, md, keyboard=kb, event_id=ev.event_id
                    )
                else:
                    self.adapter.send_group_text(
                        group_id, plain, at_user=ev.user_id, event_id=ev.event_id
                    )
                log(f"welcome sent -> {group_id[:10]} user={ev.user_id[:10]}: {plain}")
            except Exception as first_exc:
                log(f"welcome primary send failed ({first_exc}), falling back to plain text")
                try:
                    self.adapter.send_group_text(
                        group_id, plain, at_user=ev.user_id, event_id=ev.event_id
                    )
                    log(f"welcome fallback sent -> {group_id[:10]} user={ev.user_id[:10]}: {plain}")
                except Exception as exc:
                    log(f"welcome send failed: {exc}")
            return

        # 多人同时入群：一次 @ 到每一位新人
        uids = [e.user_id for e in batch if e.user_id]
        plain = luna_welcome.batch_join_greeting(len(uids))
        try:
            self.adapter.send_group_text(
                group_id, plain, at_users=uids, event_id=batch[-1].event_id
            )
            log(f"welcome batch sent -> {group_id[:10]} users={uids}: {plain}")
        except Exception as exc:
            log(f"welcome batch send failed: {exc}")

    def _dedup(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self._lock:
            if message_id in self._seen_set:
                return True
            self._seen_set.add(message_id)
            self._seen_msgs.append(message_id)
            if len(self._seen_msgs) > 500:
                old = self._seen_msgs[:300]
                self._seen_msgs = self._seen_msgs[300:]
                for m in old:
                    self._seen_set.discard(m)
            return False

    def _handle_message(self, event: MessageEvent) -> None:
        if event.scene not in ("group", "private"):
            return
        if (event.group_id, event.message_id) in self._recalled or (
            event.message_id and self._dedup(f"{event.group_id}:{event.message_id}")
        ):
            return

        is_private = event.scene == "private"
        uid = event.user_id
        cfg = self.live_cfg()
        live_owner = self.current_owner_id()

        if is_private:
            pmode = bot_config.get_muse_config(cfg).get("privateChatMode", "owner")
            if pmode == "off":
                return
            is_owner_dm = bool(live_owner and uid == live_owner) or luna_roles.is_special(
                luna_roles.resolve("", uid, live_owner)
            )
            if pmode == "owner" and not is_owner_dm:
                return
            gid = f"private:{uid}"
            event.group_id = gid
        else:
            gid = event.group_id
            self.register_group(gid)

        if isinstance(event.file_info, dict) and event.file_info:
            tool_registry.record_recent_group_file(gid, event.file_info)

        # 缓存发言人与被 @ 成员的昵称
        if event.sender_name:
            self._remember_name(uid, event.sender_name)
        for m in event.mentions:
            if not m.is_bot and m.name:
                self._remember_name(m.user_id, m.name)

        speaker = event.sender_name or self.names.get(uid) or ""
        if not is_private and event.sender_role == "owner":
            self._remember_owner(gid, uid)

        role_card = luna_roles.resolve(gid, uid, live_owner)
        is_special = luna_roles.is_special(role_card)
        is_priv = luna_roles.is_privileged(role_card)
        is_owner = False if is_private else self._is_group_owner(event)
        tier = "special" if is_special else ("owner" if is_owner else ("admin" if event.sender_role == "admin" else "member"))

        clean = event.clean_text.strip()
        has_incoming_audio = bool(isinstance(event.audio_info, dict) and event.audio_info)
        voice_transcribed = False
        should_transcribe = is_private or event.is_at_bot or event.is_direct_at_event or is_special
        if has_incoming_audio and not clean and should_transcribe and not self.control_enabled("pause", False):
            vc = bot_config.get_voice_config(cfg)
            if vc.get("asrEnabled") and vc.get("asrUrl") and vc.get("asrApiKey"):
                v_txt, v_err = voice_engine.transcribe_event_audio(self.adapter, event, voice_cfg=vc)
                if v_txt:
                    clean = v_txt
                    voice_transcribed = True
                    log(f"voice ASR -> {gid[:10]} user={uid[:10]}({speaker}): {clean[:60]}")
                else:
                    log(f"voice ASR skip/err -> {gid[:10]}: {v_err}")
                    if is_private:
                        self.adapter.send_group_text(
                            gid,
                            f"{'哥哥，' if is_special else ''}刚才那条语音没能转写成功（{v_err}），麻烦发文字告诉我吧。",
                            reply_to=event.message_id,
                        )
                        return
            elif is_private:
                self.adapter.send_group_text(
                    gid,
                    f"{'哥哥，' if is_special else ''}我还没配置语音识别（ASR）接口，暂时听不懂语音条；可在 Web 面板「Muse 智能体 → 语音」中配置免费 SenseVoice 接口，或直接发文字告诉我哦。",
                    reply_to=event.message_id,
                )
                return

        alias_re = bot_config.alias_regex(cfg)
        # 兼容手动输入「@穹 ...」或末尾「... @穹」文本（未选中 QQ 弹窗 @ 时，OneBot 不会发 at 段）
        text_at_bot = False
        if clean:
            m_text_at = re.match(rf"^[@＠]\s*(?:{alias_re})(?:[\s,，:：!！]+(.*))?$", clean, re.I)
            if m_text_at:
                text_at_bot = True
                clean = (m_text_at.group(1) or "").strip()
            else:
                m_tail_at = re.match(rf"^(.+?)\s+[@＠]\s*(?:{alias_re})[\s,，:：!！]*$", clean, re.I)
                if m_tail_at:
                    text_at_bot = True
                    clean = m_tail_at.group(1).strip()

        pre_addressed = is_private or event.is_at_bot or event.is_direct_at_event or text_at_bot
        # 多线程专题子会话（#专题名 内容）：未 @ 且非私聊时仅匹配本群已开启的活跃专题，防止普通 #标签 误唤醒
        side_topic = ""
        parsed_side = muse_threads.parse_side_chat_trigger(gid, clean, is_addressed=pre_addressed) if clean else None
        if parsed_side:
            side_topic, clean = parsed_side

        direct_addressed = (
            pre_addressed
            or bool(side_topic)
            or (voice_transcribed and (is_special or bot_config.mentions_bot_name(clean, cfg)))
        )
        cmd_parsed = parse_command(clean)

        # 直接 @机器人（含手打 @穹）时也兼容不带斜杠的常用指令（引用消息也可能是图片）
        if not cmd_parsed and clean and direct_addressed:
            cmd_parsed = self._parse_bare_command(
                clean,
                cfg,
                has_image=bool(event.image_urls or event.reply_image_urls or event.reply_id),
            )

        # 隐式唤醒：如「穹，你在干嘛」或带图提到名字「穹 看看这张图」
        implicit_chat = False
        if not cmd_parsed and clean:
            m_imp = re.match(rf"^(?:{alias_re})\s*[，,：:！!]\s*(.+)$", clean, re.I)
            if m_imp:
                cmd_parsed = (bot_config.chat_commands(cfg)[0], m_imp.group(1).strip())
                implicit_chat = True
            elif (event.image_urls or event.reply_image_urls) and bot_config.mentions_bot_name(clean, cfg):
                cmd_parsed = (bot_config.chat_commands(cfg)[0], clean)
                implicit_chat = True

        paused = self.control_enabled("pause", False)

        # 1. 优先执行群内自动防广告风控（私聊不触发群风控；必须在刷屏限流与日志落盘之前）
        is_guard_exempt = is_private or is_special or is_priv or is_owner or event.sender_role in ("owner", "admin")
        if not paused and not is_guard_exempt:
            guard_hit = group_guard.check_and_enforce(
                self.adapter,
                event,
                is_authorized=False,
                owner_id=live_owner,
            )
            if guard_hit:
                log(f"group_guard intercepted -> {gid[:10]} user={uid} rule={guard_hit['rule']}: {guard_hit['reason']}")
                return

        # 2. 被动记录群聊日志 & 玩家身份卡（全群干净非指令消息；对机器人的呼叫打上 to_bot=True，避免主动插话重复翻旧账）
        if not cmd_parsed or implicit_chat:
            log_text = clean or ("[图片]" if event.image_urls else "")
            if log_text:
                chat_log.record(
                    gid,
                    uid,
                    log_text,
                    name=speaker,
                    role=event.sender_role,
                    images=event.image_urls,
                    to_bot=(direct_addressed or implicit_chat),
                )
                profiles.touch(gid, uid, speaker, tier, log_text)
                if bot_config.get_muse_config(cfg).get("autoExtractMemory", True):
                    muse_memory.observe_message(
                        gid,
                        uid,
                        speaker,
                        log_text,
                        defer_extract=(direct_addressed or implicit_chat),
                    )

        if paused:
            return

        # 2.5 刷屏限流（哥哥/特权身份/群主豁免；仅针对呼叫机器人/指令消息限流，避免误伤群友正常闲聊）
        mentions_name = bot_config.mentions_bot_name(clean, cfg)
        if not is_special and not is_priv and not is_owner and (direct_addressed or cmd_parsed or mentions_name):
            blocked, reason = input_guard.flood(gid, uid)
            if blocked:
                input_guard.record(gid, uid, reason, clean)
                return

        # 3. 首次发言迎新（仅在官方无全群入群推送兜底模式启用；OneBot v11 已由真实 group_increase 事件处理，避免误迎新老群友）
        if direct_addressed or cmd_parsed:
            luna_welcome.mark_seen(gid, uid)
        if (
            self.control_enabled("welcome", True)
            and not self.adapter.caps.all_group_msgs
            and not cmd_parsed
            and not direct_addressed
            and not mentions_name
            and tier == "member"
            and luna_welcome.is_new(gid, uid)
        ):
            luna_welcome.mark_seen(gid, uid)
            def _welcome_job() -> None:
                line = luna_welcome.greet(speaker, clean)
                try:
                    self.adapter.send_group_text(gid, line, reply_to=event.message_id)
                except Exception:
                    pass
            self._enqueue_group(gid, _welcome_job)
            return

        # 4. 本地惩罚静默期拦截（哥哥/群主永久豁免，普通成员静默时记录日志避免误判卡死）
        with self._lock:
            pen_until = self._penalties.get(uid, 0.0)
        if not (is_priv or is_special or is_owner) and pen_until > time.time():
            log(f"skip penalized user={uid[:12]}({speaker}) remain={int(pen_until - time.time())}s")
            return

        # 5. 指令分发
        if cmd_parsed:
            cmd, args = cmd_parsed
            self._dispatch_command(event, cmd, args, speaker, role_card, is_special, is_priv, is_owner)
            return

        # 6. 非指令但被 @、提到名字，或 15 分钟内续接中断任务（免 @ 直接回「继续」），或 90 秒内承接短追问
        followup_prev_reply = ""
        if not direct_addressed and not mentions_name and clean and len(clean) <= 14:
            has_other_at = any(not m.is_bot for m in event.mentions)
            with self._lock:
                last_r = self._last_direct_reply.get((gid, uid))
                pending_snap = self._interrupted_tasks.get((gid, uid))
            if (
                not has_other_at
                and pending_snap is not None
                and (time.time() - float(pending_snap.get("ts") or 0)) <= 900.0
                and RESUME_CMD_RE.match(clean)
            ):
                direct_addressed = True
                log(f"resume accepted (no @) -> {gid[:10]} user={uid[:10]}({speaker}): {clean}")
            elif (
                not has_other_at
                and last_r is not None
                and (time.time() - last_r[0]) <= 90.0
                and re.search(r"[?？吗呢呀]|整理|需要|继续|看看|发给|要不", last_r[1])
                and re.match(
                    r"^(?:整理|帮我整理|整理一下|整理下|好|好的|好呀|好啊|嗯|嗯嗯|要|需要|可以|行|继续|展开|详细说说|具体说说|说说|发吧|发出来|来吧|是的|对|没错|做成表格|做成ppt|做表格|做ppt|看第一个|看第二个|查一下|总结一下|总结|ok|yes)[!！。.~～]*$",
                    clean,
                    re.I,
                )
            ):
                direct_addressed = True
                followup_prev_reply = last_r[1]
                log(f"followup accepted (no @) -> {gid[:10]} user={uid[:10]}({speaker}): {clean}")

        addressed = direct_addressed or mentions_name
        if not addressed:
            return
        if not self.control_enabled("chat", True):
            return

        self._handle_chat_message(
            event,
            clean,
            speaker=speaker,
            role_card=role_card,
            is_special=is_special,
            is_priv=is_priv,
            is_owner=is_owner,
            optional=not direct_addressed,
            source="mention",
            followup_context=followup_prev_reply,
            side_topic=side_topic,
            has_incoming_audio=has_incoming_audio,
        )

    def _parse_bare_command(
        self, clean: str, cfg: dict[str, Any], *, has_image: bool = False
    ) -> tuple[str, str] | None:
        return bot_commands.parse_bare_command(clean, cfg, has_image=has_image, qq_jelly_mod=qq_jelly)

    # ---------- 指令处理（委托至 bot_commands.py） ----------

    def _dispatch_command(
        self,
        event: MessageEvent,
        cmd: str,
        args: str,
        speaker: str,
        role_card: dict[str, Any],
        is_special: bool,
        is_priv: bool,
        is_owner: bool,
    ) -> None:
        bot_commands.dispatch_command(
            self,
            event,
            cmd,
            args,
            speaker,
            role_card,
            is_special,
            is_priv,
            is_owner,
            qq_jelly_mod=qq_jelly,
            qq_help_card_mod=qq_help_card,
            sticker_dir=STICKER_DIR,
            log_fn=log,
        )

    def _cmd_help(self, event: MessageEvent, is_priv: bool) -> None:
        bot_commands.cmd_help(self, event, is_priv, qq_help_card_mod=qq_help_card, log_fn=log)

    def _cmd_weather(self, event: MessageEvent, args: str, is_priv: bool) -> None:
        bot_commands.cmd_weather(self, event, args, is_priv)

    def _cmd_sticker(self, event: MessageEvent, is_priv: bool) -> None:
        bot_commands.cmd_sticker(self, event, is_priv, sticker_dir=STICKER_DIR, log_fn=log)

    def _cmd_recall(self, event: MessageEvent, allowed: bool) -> None:
        bot_commands.cmd_recall(self, event, allowed)

    def _cmd_summary(self, event: MessageEvent, is_priv: bool) -> None:
        bot_commands.cmd_summary(self, event, is_priv)

    def _cmd_profile(self, event: MessageEvent, speaker: str) -> None:
        bot_commands.cmd_profile(self, event, speaker)

    def _cmd_meme_despise(self, event: MessageEvent, is_priv: bool) -> None:
        bot_commands.cmd_meme_despise(self, event, is_priv, sticker_dir=STICKER_DIR, log_fn=log)

    def _cmd_qtan(self, event: MessageEvent, args: str, is_priv: bool) -> None:
        bot_commands.cmd_qtan(self, event, args, is_priv, qq_jelly_mod=qq_jelly)

    def _cmd_find_image(self, event: MessageEvent, args: str, is_priv: bool) -> None:
        bot_commands.cmd_find_image(self, event, args, is_priv)

    # ---------- 群聊对话、提醒与小工具 ----------

    def _handle_chat_message(
        self,
        event: MessageEvent,
        text: str,
        *,
        speaker: str,
        role_card: dict[str, Any],
        is_special: bool,
        is_priv: bool,
        is_owner: bool,
        optional: bool,
        source: str,
        followup_context: str = "",
        side_topic: str = "",
        has_incoming_audio: bool = False,
    ) -> None:
        if not self.control_enabled("chat", True):
            return
        gid = event.group_id
        uid = event.user_id
        cfg = self.live_cfg()
        cw = bot_config.copywriting(cfg)

        # 1. 能力询问快捷返回
        if CAPABILITY_ASK_RE.match(text):
            msg = bot_config.format_copy(cw.get("helpCapabilities", ""), cfg)
            self.adapter.send_group_text(gid, msg, reply_to=event.message_id)
            return

        # 2. 若引用了消息，先提前解析引用内容，让输入检测、定时任务与群管（如引用审批消息回「同意/拒绝」）可直接识别对象
        if not optional and event.reply_id and not event.reply_text and not event.reply_image_urls:
            self.adapter.resolve_reply(event)

        # 2.0 提前执行内容安全与注入检测（在记忆写入、定时提醒、群管查询之前，并覆盖引用文本防引用注入）
        if not (is_priv or is_special or is_owner):
            for check_txt, is_quote in ((text, False), (event.reply_text or "", True)):
                if not check_txt:
                    continue
                allowed, reason = input_guard.content(check_txt)
                if not allowed:
                    input_guard.record(gid, uid, f"quote_{reason}" if is_quote else reason, check_txt)
                    if reason == "prompt_leak":
                        self.adapter.send_group_text(
                            gid, str(cw.get("probeReply") or "……你在说什么怪话。"), reply_to=event.message_id
                        )
                    elif reason == "too_long" and not is_quote:
                        self.adapter.send_group_text(gid, "……字太多了，不想看。", reply_to=event.message_id)
                    return

        compound = bool(agent_run.MULTI.search(text) or len(agent_run.goals(text)) > 1)
        editing_task = bool(re.search(r"(?:定时|周期)任务\s*#?\d+.*(?:改|调)|(?:修改|调整).*(?:定时|周期)任务", text))
        if not optional and not compound:
            personal = reminders.personal_command(gid, uid, text)
            if personal:
                self.adapter.send_group_text(gid, personal, reply_to=event.message_id)
                return
        if not optional and not compound and not gid.startswith("private:"):
            topic_reply = luna_bili.topic_command(gid, text, is_priv or is_special or is_owner)
            if topic_reply:
                groups = [str(g).strip() for g in cfg.get("biliGroups") or [] if str(g).strip()]
                if not self.control_enabled("bili", False):
                    topic_reply += "（面板的 B 站分享总开关已关闭）"
                elif groups and gid not in groups:
                    topic_reply += "（本群不在面板指定的分享群列表中）"
                self.adapter.send_group_text(gid, topic_reply, reply_to=event.message_id)
                return

        # 2.1 Muse 智能体指令直通（计划单审批 #Pxx / 后台长任务 #Mxx / 持续盯梢 #Wxx / 个人记忆 / 专题子会话）
        if not optional and text and bot_config.get_muse_config(cfg).get("enabled", True):
            is_auth_flag = is_priv or is_special or is_owner
            muse_reply = (
                muse_approval.maybe_handle_approval_command(
                    self.adapter,
                    event,
                    text,
                    is_authorized=is_auth_flag,
                    is_special=is_special,
                    owner_id=self.current_owner_id(),
                )
                or muse_agent.maybe_handle_muse_command(
                    self.adapter,
                    event,
                    text,
                    is_authorized=is_auth_flag,
                    is_special=is_special,
                    owner_id=self.current_owner_id(),
                )
                or muse_memory.maybe_handle_memory_command(
                    gid,
                    uid,
                    speaker or uid,
                    text,
                    is_special=is_special,
                )
                or muse_threads.maybe_handle_thread_command(
                    gid,
                    uid,
                    text,
                    is_special=is_special,
                )
            )
            if muse_reply:
                self.adapter.send_group_text(gid, muse_reply, reply_to=event.message_id)
                self._log_reply(gid, uid, "muse", muse_reply)
                log(f"muse -> {gid[:12]} to {speaker or uid[:10]}: {muse_reply[:60]}")
                return

        # 2.2 周期性定时群管任务（仅限群聊，避免私聊把 "private:..." 写入定时任务）
        if not optional and not compound and text and not gid.startswith("private:"):
            sched_reply = scheduled_tasks.maybe_handle_schedule_command(
                self.adapter,
                event,
                text,
                is_authorized=(is_priv or is_special or is_owner),
                is_special=is_special,
                owner_id=self.current_owner_id(),
            )
            if sched_reply:
                self.adapter.send_group_text(gid, sched_reply, reply_to=event.message_id)
                self._log_reply(gid, uid, "scheduled_task", sched_reply)
                if is_priv or is_special or is_owner:
                    tool_registry.record_audit(gid, f"{speaker or uid}({uid})", "scheduled_task", text[:120])
                log(f"scheduled -> {gid[:12]} to {speaker or uid[:10]}: {sched_reply[:60]}")
                return

        # 2.3 一次性定时提醒拦截（仅直接对机器人说话时触发，避免被动接话误创建）
        allow_reminder = is_priv or is_special or is_owner or bool(cfg.get("reminderAllowAll", True))
        if not optional and not compound and not editing_task and allow_reminder and text:
            rem = reminders.maybe_create(gid, uid, speaker, text)
            if rem:
                if rem.get("save_failed"):
                    self.adapter.send_group_text(gid, "提醒保存失败，请检查存储。", reply_to=event.message_id)
                    return
                if rem.get("too_short"):
                    lines = cw.get("reminderTooShort") or ["……不到一分钟的事自己记一下吧。"]
                    self.adapter.send_group_text(gid, random.choice(lines), reply_to=event.message_id)
                else:
                    when = reminders.format_due(int(rem["due"]))
                    tpl = cw.get("reminderConfirmed", "……记住了，{when}提醒你「{what}」。")
                    msg = bot_config.format_copy(tpl, cfg, when=when, what=rem["text"]) + f" #{rem['id']}"
                    self.adapter.send_group_text(gid, msg, reply_to=event.message_id)
                return

        # 2.5 群成员等级查询与安全群管操作（私聊不走群员管理，避免误调 group_id="private:..."）
        if not optional and not compound and not editing_task and text and not gid.startswith("private:"):
            admin_reply = group_admin.handle_admin_or_query(
                self.adapter,
                event,
                text,
                is_authorized=(is_priv or is_special or is_owner),
                is_special=is_special,
                owner_id=self.current_owner_id(),
            )
            if admin_reply:
                self.adapter.send_group_text(gid, admin_reply, reply_to=event.message_id)
                self._log_reply(gid, uid, "group_admin", admin_reply)
                if is_priv or is_special or is_owner:
                    tool_registry.record_audit(gid, f"{speaker or uid}({uid})", "group_admin", f"{text[:60]} => {admin_reply[:80]}")
                log(f"group_admin -> {gid[:12]} to {speaker or uid[:10]}: {admin_reply[:60]}")
                return

        # 3. 活跃时间窗口检查（仅针对非显式指令的被动接话）
        if optional and not self.in_chat_window():
            return

        # 4. 恶意言论与复读检测（内容安全与注入检测已前移至 2.0，哥哥与群主豁免）
        if not (is_priv or is_special or is_owner):
            if luna_chat.is_sexual_violence(text):
                lines = cw.get("sexualViolenceLines") or ["……好恶心，别跟我说话。"]
                self._punish(gid, uid, event.message_id, random.choice(lines), minutes=60)
                return

            if luna_chat.is_violence(text):
                st_key = (gid, uid, "violence")
                with self._lock:
                    if len(self._strike_counts) > 2000:
                        self._strike_counts.clear()
                    cnt = self._strike_counts.get(st_key, 0) + 1
                    self._strike_counts[st_key] = cnt
                lines = cw.get("violenceLines") or ["……冷静点。"]
                if cnt >= 3:
                    with self._lock:
                        self._strike_counts[st_key] = 0
                    self._punish(gid, uid, event.message_id, random.choice(lines), minutes=30)
                else:
                    self.adapter.send_group_text(gid, random.choice(lines), reply_to=event.message_id)
                return

            if luna_chat.is_offensive(text):
                self.adapter.send_group_text(
                    gid, str(cw.get("offensiveReply") or "……真没礼貌。"), reply_to=event.message_id
                )
                return

            # 复读刷屏检测
            rkey = (gid, uid)
            now = time.time()
            with self._lock:
                if len(self._repeat_tracker) > 2000:
                    self._repeat_tracker = {k: v for k, v in self._repeat_tracker.items() if now - v[2] < 300}
                prev_text, prev_cnt, prev_ts = self._repeat_tracker.get(rkey, ("", 0, 0.0))
                if text and text == prev_text and (now - prev_ts) < 120:
                    prev_cnt += 1
                else:
                    prev_cnt = 1
                if prev_cnt >= 3:
                    self._repeat_tracker.pop(rkey, None)
                else:
                    self._repeat_tracker[rkey] = (text, prev_cnt, now)
            if prev_cnt >= 3:
                self._punish(gid, uid, event.message_id, str(cw.get("spamReply") or "……一直刷屏好吵。"), minutes=10)
                return

        # 直接提问按内容去重，不让上一条请求占用整个人的回复资格。
        if optional and not self._check_cooldown("chat", f"{gid}:{uid}", CHAT_COOLDOWN, bypass=(is_priv or is_special or is_owner)):
            return
        key = (gid, event.message_id)
        cancel = threading.Event()
        cancelled = cancel.is_set
        now_ts = time.time()
        norm_req = re.sub(r"\s+", " ", text or "").strip()
        dedup_sig = f"{norm_req}|{event.reply_id or ''}|{event.image_urls}|{(event.file_info or {}).get('file_id', '')}"
        with self._lock:
            if key in self._recalled:
                return
            if len(self._recent_chat_reqs) > 4000:
                self._recent_chat_reqs = {k: v for k, v in self._recent_chat_reqs.items() if now_ts - v[1] < 120}
            sig, ts, mid = self._recent_chat_reqs.get((gid, uid), ("", 0.0, ""))
            if norm_req and dedup_sig == sig and (gid, mid) not in self._recalled and (
                now_ts - ts < 12 or (gid, mid) in self._chat_cancel
            ):
                return
            self._recent_chat_reqs[(gid, uid)] = (dedup_sig, now_ts, event.message_id)
            self._chat_cancel[key] = cancel

        def release_chat() -> None:
            with self._lock:
                if self._chat_cancel.get(key) is cancel:
                    self._chat_cancel.pop(key)

        try:
            # 6. 提取被 @ 目标与引用消息（含附带/引用的群文件提示）
            if event.reply_id and not event.reply_text and not event.reply_image_urls and not event.reply_file_info:
                self.adapter.resolve_reply(event)
            if isinstance(event.reply_file_info, dict) and event.reply_file_info:
                tool_registry.record_recent_group_file(gid, event.reply_file_info)

            quote_for_llm = event.reply_text or ""
            if isinstance(event.reply_file_info, dict) and event.reply_file_info.get("name"):
                quote_for_llm = f"{quote_for_llm} [引用群文件：{event.reply_file_info['name']}]".strip()
            if isinstance(event.file_info, dict) and event.file_info.get("name"):
                quote_for_llm = f"{quote_for_llm} [本消息附带文件：{event.file_info['name']}]".strip()

            # 支持用户说「继续 / @穹 继续 / 重试 / 做成表格」自动续接 15 分钟内超时中断的任务与已查资料
            resume_research = ""
            resumed_from_snap = False
            if not optional and text and RESUME_CMD_RE.match(text):
                snap = None
                with self._lock:
                    cand = self._interrupted_tasks.get((gid, uid))
                    if cand and (time.time() - float(cand.get("ts") or 0)) <= 900.0:
                        snap = self._interrupted_tasks.pop((gid, uid), None)
                if snap:
                    orig_req = str(snap.get("text") or "").strip()
                    if orig_req:
                        text = orig_req
                        resumed_from_snap = True
                        if snap.get("quote") and not quote_for_llm:
                            quote_for_llm = str(snap["quote"])
                        cached_outs = snap.get("collected_outputs") or []
                        if cached_outs:
                            n_c = max(1, len(cached_outs))
                            per_c = max(600, min(1400, 4000 // n_c))
                            resume_research = "\n\n".join(str(x)[:per_c] for x in cached_outs)[:4200]
                        log(
                            f"resuming interrupted task -> {gid[:10]} user={uid[:10]}({speaker}): "
                            f"{text[:40]} (cached_outputs={len(cached_outs)})"
                        )
                elif not followup_context:
                    with self._lock:
                        last_r = self._last_direct_reply.get((gid, uid))
                    if last_r is not None and (time.time() - last_r[0]) <= 300.0:
                        followup_context = last_r[1]

            if followup_context and not quote_for_llm:
                quote_for_llm = f"（你上一句刚说过：{followup_context[:180]}）"

            target_uid = ""
            target_name = ""
            for m in event.mentions:
                if not m.is_bot:
                    target_uid = m.user_id
                    target_name = m.name or self.names.get(m.user_id) or chat_log.user_name(gid, m.user_id)
                    break

            live_owner = self.current_owner_id()
            target_role = luna_roles.resolve(gid, target_uid, live_owner) if target_uid else {}
            context_text = ""
            if target_uid:
                hist = chat_log.user_history(gid, target_uid, limit=15)
                context_text = "\n".join(str(x.get("text") or "") for x in hist if x.get("text"))

            profile_text = muse_memory.format_user_dossier(uid) if role_card else profiles.summary(uid)
            img_urls = list(event.image_urls) + list(event.reply_image_urls)
        except Exception:
            release_chat()
            raise

        def job() -> None:
            progress_done = threading.Event()
            progress_timer: threading.Timer | None = None
            try:
                if cancelled():
                    return
                local_imgs = self._download_images(img_urls, event.message_id)
                combined_ctx = f"{text}\n{quote_for_llm}"
                needs_fc_tool = bool(
                    resumed_from_snap or compound or agent_run.goals(text)
                    or event.file_info
                    or event.reply_file_info
                    or followup_context
                    or tool_registry._RE_MUSE.search(combined_ctx)
                    or re.search(
                        r"(?:https?://|b23\.tv/|BV1[0-9A-Za-z]{9}|表格|excel|xlsx|csv|ppt|幻灯片|文档|pdf|word|docx|视频|查资料|分析|制作|生成|导出)",
                        combined_ctx,
                        re.I,
                    )
                )
                tool_hit = None if needs_fc_tool else (tools.run(text) if text else None)
                tool_result = tool_hit[1] if tool_hit else ""
                kb_ctx = knowledge_base.build_prompt_context(text) if (text and not tool_hit and not needs_fc_tool) else ""
                fc_side_effects: dict[str, Any] = {
                    "bili_enabled": self.control_enabled("bili", False), "bili_groups": cfg.get("biliGroups") or []
                }
                fc_state: dict[str, Any] = {
                    "trace": lambda line: tool_registry.record_audit(gid, uid, "agent_step", line)
                    if is_priv or is_special or is_owner else None
                }
                is_auth = is_priv or is_special or is_owner
                use_fc = (not tool_hit) and (not local_imgs) and (not optional) and (bool(text) or bool(quote_for_llm))
                fc_schemas = (
                    tool_registry.select_tool_schemas(
                        text,
                        quote_for_llm,
                        is_authorized=is_auth,
                        has_group_api=(self.adapter.protocol == "onebot" and not gid.startswith("private:")),
                        has_file=bool(event.file_info or event.reply_file_info),
                        allow_reminder=allow_reminder,
                        is_followup=bool(followup_context or resumed_from_snap),
                        has_kb_context=bool(kb_ctx),
                        discover=bool(bot_config.get_muse_config(cfg).get("enabled", True)
                                      and not luna_chat._simple_greeting(text)),
                    )
                    if use_fc
                    else None
                )
                if not fc_schemas:
                    fc_schemas = None
                fc_exec = (
                    (
                        lambda fn_name, fn_args: "已撤回" if cancelled() else tool_registry.execute_tool(
                            fn_name,
                            fn_args,
                            adapter=self.adapter,
                            event=event,
                            group_id=gid,
                            user_id=uid,
                            speaker=speaker,
                            is_authorized=is_auth,
                            is_special=is_special,
                            owner_id=live_owner,
                            side_effects=fc_side_effects,
                            allow_reminder=allow_reminder,
                            via_ai=True,
                        )
                    )
                    if use_fc
                    else None
                )

                # 查资料/制表/PPT 超过 8 秒自动回一句轻提示，避免用户干等误以为卡死
                if (
                    use_fc
                    and fc_schemas
                    and not self.sync_workers
                    and re.search(r"(?:表格|excel|xlsx|ppt|幻灯片|排行|攻略|调研|对比|分析|视频|https?://)", combined_ctx, re.I)
                ):
                    wants_tbl_hint = bool(re.search(r"(?:表格|excel|xlsx|ppt|幻灯片)", combined_ctx, re.I))
                    hint_msg = (
                        "……正在联网查资料并整理表格/文档，稍等我一会儿哦。"
                        if wants_tbl_hint
                        else "……正在帮你联网查资料，马上就好。"
                    )
                    if resumed_from_snap and resume_research:
                        hint_msg = "……好呀，我接着用刚才查到的资料帮你把表格/文档做完，稍等一下哦。"

                    def _send_progress_hint(m_txt: str = hint_msg) -> None:
                        if progress_done.is_set() or cancelled():
                            return
                        try:
                            self.adapter.send_group_text(gid, m_txt, reply_to=event.message_id)
                        except Exception:
                            pass

                    progress_timer = threading.Timer(8.0, _send_progress_hint)
                    progress_timer.daemon = True
                    progress_timer.start()

                if cancelled():
                    return
                custom_hist = muse_threads.get_history(gid, side_topic) if side_topic else None
                ans = luna_chat.reply(
                    gid,
                    text,
                    speaker=speaker,
                    role=role_card or None,
                    target=target_name,
                    target_role=target_role or None,
                    context=context_text,
                    quote=quote_for_llm,
                    profile=profile_text,
                    tool_result=tool_result,
                    knowledge=kb_ctx,
                    resume_research=resume_research,
                    images=local_imgs,
                    respect=is_owner,
                    optional=(optional and not tool_hit),
                    source=source,
                    tool_schemas=fc_schemas,
                    tool_executor=fc_exec,
                    fc_state=fc_state,
                    custom_history=custom_hist,
                    skip_thread_save=bool(side_topic),
                    cancelled=cancelled,
                )
                progress_done.set()
                if progress_timer is not None:
                    progress_timer.cancel()

                if cancelled():
                    return
                # 若已成功生成表格/PPT 文件但汇总文本轮超时，仍补上简洁提示并继续上传文件，绝不白做
                gen_files = [p for p in (fc_side_effects.get("generated_files") or []) if isinstance(p, Path) and p.exists()]
                if not ans and gen_files:
                    who_p = "哥哥，" if is_special else ""
                    names_s = "、".join(p.name for p in gen_files[:3])
                    ans = f"{who_p}文件已经做好啦（{names_s}），这就上传到群里哦。"

                # 无 LLM Key 但命中了小工具时，直接发角色提示 + 工具结果
                if not ans and tool_hit:
                    tlines = cw.get("toolLines") or {}
                    prefix = str(tlines.get(tool_hit[0], "")).strip()
                    ans = f"{prefix}\n{tool_result}".strip() if prefix else tool_result

                if not ans and not optional and not llm_client.api_key() and (compound or agent_run.goals(text)):
                    self.adapter.send_group_text(
                        gid, "智能体尚未配置大模型，未执行这条请求。可以单独发送「B站推送主题：关键词」或「每月15号晚上8点提醒大家签到」。",
                        reply_to=event.message_id,
                    )
                    return
                if not ans:
                    if not optional:
                        cached_outs = fc_state.get("collected_outputs") or []
                        if not cached_outs and resume_research:
                            cached_outs = [resume_research]
                        if needs_fc_tool or cached_outs:
                            with self._lock:
                                if len(self._interrupted_tasks) > 300:
                                    cut_i = time.time() - 900
                                    self._interrupted_tasks = {
                                        k: v for k, v in self._interrupted_tasks.items() if float(v.get("ts") or 0) > cut_i
                                    }
                                self._interrupted_tasks[(gid, uid)] = {
                                    "ts": time.time(),
                                    "text": text,
                                    "quote": quote_for_llm,
                                    "collected_outputs": cached_outs,
                                    "wants_file": bool(fc_state.get("wants_file")),
                                }
                            err_d = llm_client.last_error()
                            diag = f"（诊断：{err_d}）" if (is_special or is_priv or is_owner) and err_d else ""
                            if cached_outs:
                                msg_retry = f"……刚才整理到一半接口超时了{diag}，不过查到的资料我已经存下来啦，直接回我「继续」就能接着把表格/结果做完哦。"
                            else:
                                msg_retry = f"……刚才那条请求超时了{diag}，直接回我「继续」我就立刻接着帮你做哦。"
                            if cancelled():
                                return
                            self.adapter.send_group_text(gid, msg_retry, reply_to=event.message_id)
                        else:
                            busy = str(cw.get("busyReply") or "……现在有点困，不想说话。")
                            if not llm_client.api_key():
                                busy += "（提示：尚未配置大模型 API Key）"
                            elif (is_special or is_priv or is_owner) and llm_client.last_error():
                                busy += f"（诊断：{llm_client.last_error()}）"
                            if cancelled():
                                return
                            self.adapter.send_group_text(gid, busy, reply_to=event.message_id)
                    return

                # 若用户要表格/PPT但本轮仅回了文字未生成文件，也暂存查到的资料方便对方直接回「继续」补生成
                if fc_state.get("wants_file") and not gen_files and (fc_state.get("collected_outputs") or resume_research):
                    with self._lock:
                        self._interrupted_tasks[(gid, uid)] = {
                            "ts": time.time(),
                            "text": text,
                            "quote": quote_for_llm,
                            "collected_outputs": fc_state.get("collected_outputs") or [resume_research],
                            "wants_file": True,
                        }

                if side_topic:
                    muse_threads.append_turn(
                        gid,
                        side_topic,
                        f"{'哥哥' if is_special else (speaker or '群友')}：{text[:300]}",
                        ans,
                        creator_id=uid,
                    )

                prefix_topic = f"【专题 #{side_topic}】\n" if side_topic else ""
                outbound_text = (
                    prefix_topic
                    + (
                        sora_stickers.attach_qq_face(ans, text, is_special=is_special)
                        if self.adapter.protocol == "onebot"
                        else ans
                    )
                )
                try:
                    if cancelled():
                        return
                    self.adapter.send_group_text(gid, outbound_text, reply_to=event.message_id)
                    self._log_reply(gid, uid, source, ans)
                    with self._lock:
                        if len(self._last_direct_reply) > 2000:
                            cut = time.time() - 300
                            self._last_direct_reply = {k: v for k, v in self._last_direct_reply.items() if v[0] > cut}
                        self._last_direct_reply[(gid, uid)] = (time.time(), ans[:200])
                    log(f"reply -> {gid[:12]} to {speaker or uid[:10]}({'哥哥' if is_special else '群友'}): {outbound_text[:60]}")
                except Exception as exc:
                    log(f"send chat reply failed: {exc}")

                # 智能按需语音回复（收到语音消息或被要求语音回复时自动合成 QQ 语音条发出）
                if self.adapter.protocol == "onebot" and voice_engine.wants_voice_reply(
                    text, has_incoming_audio=has_incoming_audio
                ):
                    try:
                        v_path, v_lbl = voice_engine.synthesize(ans)
                        if v_path and v_path.exists():
                            if cancelled():
                                return
                            self.adapter.send_group_voice(gid, v_path)
                            log(f"voice reply sent -> {gid[:12]} ({v_lbl})")
                    except Exception as v_exc:
                        log(f"voice reply failed: {v_exc}")

                # 命中制作表格 / PPT 工具时，自动将生成的 .xlsx / .pptx 文件上传到群里
                sent_card = False
                for gen_path in (fc_side_effects.get("generated_files") or []):
                    if isinstance(gen_path, Path) and gen_path.exists():
                        try:
                            if cancelled():
                                return
                            self.adapter.send_group_file(gid, gen_path, gen_path.name)
                            sent_card = True
                            log(f"generated file uploaded -> {gid[:12]} file={gen_path.name}")
                        except Exception as f_exc:
                            log(f"generated file upload failed ({gen_path.name}): {f_exc}")
                            try:
                                if cancelled():
                                    return
                                self.adapter.send_group_text(
                                    gid,
                                    f"文件已生成在本地 {gen_path.name}，但上传群文件失败（{f_exc}），可到机器人 logs/generated 目录直接取用哦。",
                                )
                            except Exception:
                                pass

                # 命中自然语言或 Function Calling 天气查询且识别到具体城市时，顺手附发天气卡片 PNG
                w_city = str(fc_side_effects.get("weather_card_city") or "")
                if not w_city and tool_hit and tool_hit[0] == "weather":
                    cand_city = tools.extract_city(text)
                    if cand_city and "没找到" not in tool_result and "没说是哪个城市" not in tool_result:
                        w_city = cand_city
                if w_city:
                    try:
                        w_data = luna_weather.fetch(w_city)
                        w_img = luna_weather.render(w_data)
                        kb = weather_keyboard() if self.adapter.caps.keyboard else None
                        if cancelled():
                            return
                        self.adapter.send_group_image(
                            gid, w_img, w_img.name, reply_to=event.message_id, keyboard=kb, seq=2
                        )
                        sent_card = True
                        log(f"weather card sent -> {gid[:12]} city={w_city}")
                    except Exception as w_exc:
                        log(f"weather card attach failed ({w_city}): {w_exc}")

                # 未发天气卡片时，在合适情绪下自动配发一张春日野穹专属 Q 版表情包
                if not sent_card and self.adapter.protocol == "onebot":
                    with self._lock:
                        last_st = self._last_auto_sticker_ts.get(gid, 0.0)
                    st_path = sora_stickers.pick_sticker_for_reply(
                        ans,
                        text,
                        is_special=is_special,
                        last_sent_ts=last_st,
                        sticker_dir=STICKER_DIR,
                    )
                    if st_path is not None:
                        try:
                            if cancelled():
                                return
                            self.adapter.send_group_image(gid, st_path, st_path.name, seq=2)
                            with self._lock:
                                self._last_auto_sticker_ts[gid] = time.time()
                            log(f"auto sticker sent -> {gid[:12]} file={st_path.name}")
                        except Exception as s_exc:
                            log(f"auto sticker failed: {s_exc}")
            finally:
                progress_done.set()
                if progress_timer is not None:
                    progress_timer.cancel()
                release_chat()

        def run_until_recalled() -> None:
            if self.sync_workers or self.adapter.protocol != "onebot" or cancelled():
                job()
                return
            # 保持群内串行，撤回时立即让出队列。已发出的 HTTP 请求在后台收尾。
            future = self._chat_executor.submit(job)
            while not future.done():
                if cancel.wait(0.1):
                    if future.cancel():
                        release_chat()
                    return
            future.result()

        if not self._enqueue_group(gid, run_until_recalled):
            release_chat()

    # ---------- 后台自动任务线程（委托至 background_loops.py） ----------

    def start_background_tasks(self) -> None:
        background_loops.start_all_loops(self, log_fn=log)

    def _prune_old_caches(self, max_age_days: int = 7) -> int:
        return background_loops.prune_old_caches(LOGS_DIR, max_age_days=max_age_days, log_fn=log)

    def run(self) -> None:
        log(
            f"启动机器人：角色={bot_config.full_name(self.cfg)} ({bot_config.chat_command_display(self.cfg)})"
            f" | 协议={self.adapter.protocol} | 预设群数={len(self.groups)}"
        )
        self.start_background_tasks()
        try:
            for event in self.adapter.iter_events():
                if self._stop_event.is_set():
                    break
                if isinstance(event, RecallEvent) or self.sync_workers or self.adapter.protocol == "cli":
                    try:
                        self.handle_event(event)
                    except Exception as exc:
                        log(f"handle_event error: {exc}")
                else:
                    def _dispatch_evt(ev: BotEvent = event) -> None:
                        try:
                            self.handle_event(ev)
                        except Exception as exc:
                            log(f"handle_event error: {exc}")
                    self._event_executor.submit(_dispatch_evt)
        except KeyboardInterrupt:
            log("收到中断信号，正在退出...")
        finally:
            self._stop_event.set()
            try:
                self._chat_executor.shutdown(wait=False, cancel_futures=True)
                self._event_executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            self.adapter.close()


PID_PATH = LOGS_DIR / "bot.pid"


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _acquire_single_instance() -> bool:
    """单实例 PID 锁，防止面板重启或重复点击同时拉起两个机器人导致群内双回复。"""
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        if PID_PATH.exists():
            raw = PID_PATH.read_text(encoding="utf-8", errors="ignore").strip()
            if raw.isdigit():
                old_pid = int(raw)
                if old_pid != os.getpid() and _pid_is_alive(old_pid):
                    return False
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        return True
    except Exception:
        return True


def _release_single_instance() -> None:
    try:
        if PID_PATH.exists() and PID_PATH.read_text(encoding="utf-8", errors="ignore").strip() == str(os.getpid()):
            PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QQ 群机器人（支持 OneBot v11 / QQ 官方双协议 + 本地 CLI）")
    parser.add_argument("--protocol", choices=("onebot", "official", "cli"), default=None, help="覆盖配置里的接入协议")
    parser.add_argument("--cli", action="store_true", help="启动本地终端交互模拟器（无需 QQ 账号）")
    parser.add_argument("--config", default=None, help="指定配置文件路径")
    parser.add_argument("--no-log-redirect", action="store_true", help="不把输出重定向到 logs/bot.log")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config) if args.config else None
    cfg = bot_config.load_config(cfg_path, force=True)
    proto = "cli" if args.cli else (args.protocol or bot_config.get_protocol(cfg))

    if proto != "cli" and not _acquire_single_instance():
        print("[bot] 检测到已有机器人实例正在运行（logs/bot.pid），拒绝重复启动。", file=sys.stderr, flush=True)
        return 0

    log_file = None
    if proto != "cli" and not args.no_log_redirect:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        bot_log = LOGS_DIR / "bot.log"
        try:
            if bot_log.exists() and bot_log.stat().st_size > 5 * 1024 * 1024:
                bak = bot_log.with_suffix(".log.1")
                bak.unlink(missing_ok=True)
                bot_log.replace(bak)
        except Exception:
            pass
        log_file = bot_log.open("a", encoding="utf-8", buffering=1)
        sys.stdout = log_file
        sys.stderr = log_file

    try:
        try:
            adapter = create_adapter(cfg, protocol=proto)
        except Exception as exc:
            print(f"[bot] 初始化协议适配器失败: {exc}", file=sys.stderr, flush=True)
            return 1

        if cfg_path is not None:
            cfg = bot_config.load_config(cfg_path, force=True)
            runtime = BotRuntime(adapter, cfg, cfg_path=cfg_path)
        else:
            runtime = BotRuntime(adapter, None)
        runtime.run()
        return 0
    finally:
        if proto != "cli":
            _release_single_instance()
        if log_file is not None:
            try:
                log_file.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
