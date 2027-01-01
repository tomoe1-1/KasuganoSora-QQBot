"""机器人后台定时任务调度与 7 天临时缓存自动清理。"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import bot_config
import chat_log
import luna_bili
import luna_channel
import luna_holiday
import luna_night
import luna_proactive
import luna_roles
import memory
import muse_agent
import reminders
import scheduled_tasks


def prune_old_caches(
    logs_dir: Path,
    max_age_days: int = 7,
    *,
    log_fn: Callable[[str], None] | None = None,
) -> int:
    """清理临时媒体/文件缓存目录下超过 N 天的文件，以及过期原始群聊日志。"""
    cutoff = time.time() - max(1, int(max_age_days)) * 86400
    removed = 0
    dirs_to_scan = [
        logs_dir / sub
        for sub in ("incoming-images", "weather", "qtan", "jelly", "summary-cache", "summary", "files", "generated", "voice")
    ]
    dirs_to_scan.append(logs_dir.parent / "picture" / "cache")
    for d in dirs_to_scan:
        if not d.exists():
            continue
        for p in d.rglob("*"):
            if not p.is_file():
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass
    try:
        chat_log.cleanup()
    except Exception:
        pass
    if removed and log_fn:
        log_fn(f"已自动清理 {removed} 个超过 {max_age_days} 天的临时缓存文件")
    return removed


def start_all_loops(runtime: Any, *, log_fn: Callable[[str], None]) -> None:
    """按运行协议启动所有后台守护线程。"""
    try:
        muse_agent.recover_interrupted_tasks()
    except Exception as exc:
        log_fn(f"recover interrupted muse tasks error: {exc}")
    stop_ev = runtime._stop_event

    def _reminder_loop() -> None:
        if stop_ev.wait(3):
            return
        while not stop_ev.is_set():
            try:
                if runtime.control_enabled("pause", False):
                    stop_ev.wait(3)
                    continue
                due_list = reminders.take_due()
                if due_list:
                    cfg = runtime.live_cfg()
                    cw = bot_config.copywriting(cfg)
                    owner_id = runtime.current_owner_id()
                    special_prefix = str(cw.get("reminderPrefix") or "哥哥，时间到了，别忘了：")
                    normal_prefix = str(cw.get("reminderPrefixNormal") or "……时间到了，提醒一下别忘了：")
                    failed: list[dict[str, Any]] = []
                    for item in due_list:
                        gid = str(item.get("group") or "").strip()
                        uid = str(item.get("user") or "").strip()
                        text = str(item.get("text") or "").strip()
                        if not gid or not text:
                            continue
                        is_sp = bool(owner_id and uid == owner_id) or luna_roles.is_special(
                            luna_roles.resolve(gid, uid, owner_id)
                        )
                        prefix = special_prefix if is_sp else normal_prefix
                        try:
                            runtime.adapter.send_group_text(gid, f"{prefix}{text}", at_user=uid or None)
                            log_fn(f"已触发提醒 -> {gid[:10]} ({uid}): {text}")
                        except Exception as exc:
                            failed.append(item)
                            log_fn(f"发送提醒失败（稍后重试）: {exc}")
                    if failed:
                        reminders.rollback_due(failed)
            except Exception as exc:
                log_fn(f"reminder loop error: {exc}")
            stop_ev.wait(3)

    if runtime.adapter.protocol == "cli":
        threading.Thread(target=_reminder_loop, name="reminders", daemon=True).start()
        return

    def _scheduled_task_loop() -> None:
        runtime._prune_old_caches(max_age_days=7)
        last_prune_day = datetime.now().strftime("%Y-%m-%d")
        if stop_ev.wait(10):
            return
        while not stop_ev.is_set():
            try:
                if not runtime.control_enabled("pause", False):
                    scheduled_tasks.run_due_tasks(runtime.adapter, owner_id=runtime.current_owner_id())
                today = datetime.now().strftime("%Y-%m-%d")
                if today != last_prune_day:
                    runtime._prune_old_caches(max_age_days=7)
                    last_prune_day = today
            except Exception as exc:
                log_fn(f"scheduled task loop error: {exc}")
            if stop_ev.wait(60):
                break

    def _proactive_loop() -> None:
        if stop_ev.wait(20):
            return
        while not stop_ev.is_set():
            try:
                if not runtime.control_enabled("pause", False) and runtime.control_enabled("proactive", False):
                    exclude = {str(x) for x in (runtime.live_cfg().get("proactiveGroupsExclude") or [])}
                    targets = [g for g in runtime.all_known_groups() if g not in exclude]
                    luna_proactive.run_once(runtime.adapter, targets, runtime.current_owner_id())
            except Exception as exc:
                log_fn(f"proactive loop error: {exc}")
            stop_ev.wait(180)

    def _bili_loop() -> None:
        if stop_ev.wait(60):
            return
        last_run = 0.0
        while not stop_ev.is_set():
            try:
                now = time.time()
                if (
                    now - last_run >= 1800
                    and not runtime.control_enabled("pause", False)
                    and runtime.control_enabled("bili", False)
                ):
                    cfg = runtime.live_cfg()
                    bili_groups = [str(x) for x in (cfg.get("biliGroups") or []) if str(x).strip()]
                    if not bili_groups:
                        bili_groups = runtime.all_known_groups()
                    last_run = now  # 失败也退避，避免异常时每 60s 猛刷 B 站接口
                    luna_bili.run_once(runtime.adapter, bili_groups)
            except Exception as exc:
                log_fn(f"bili loop error: {exc}")
            stop_ev.wait(60)

    def _night_loop() -> None:
        while not stop_ev.is_set():
            try:
                if not runtime.control_enabled("pause", False) and runtime.control_enabled("goodnight", True):
                    luna_night.run_once(runtime.adapter, runtime.all_known_groups())
            except Exception as exc:
                log_fn(f"night loop error: {exc}")
            stop_ev.wait(30)

    def _holiday_loop() -> None:
        while not stop_ev.is_set():
            try:
                if not runtime.control_enabled("pause", False) and runtime.control_enabled("holiday", True):
                    luna_holiday.run_once(runtime.adapter, runtime.all_known_groups())
            except Exception as exc:
                log_fn(f"holiday loop error: {exc}")
            stop_ev.wait(60)

    def _memory_loop() -> None:
        if stop_ev.wait(20):
            return
        while not stop_ev.is_set():
            try:
                memory.index_all()
                memory.update_all_summaries()
            except Exception as exc:
                log_fn(f"memory loop error: {exc}")
            stop_ev.wait(300)

    def _channel_loop() -> None:
        if stop_ev.wait(90):
            return
        while not stop_ev.is_set():
            try:
                if not runtime.control_enabled("pause", False):
                    luna_channel.run_once()
            except Exception as exc:
                log_fn(f"channel loop error: {exc}")
            stop_ev.wait(300)

    def _muse_watcher_loop() -> None:
        if stop_ev.wait(25):
            return
        while not stop_ev.is_set():
            try:
                if not runtime.control_enabled("pause", False):
                    muse_agent.run_due_watchers(runtime.adapter)
                    muse_agent.run_morning_brief_if_due(
                        runtime.adapter,
                        owner_id=runtime.current_owner_id(),
                        primary_group=bot_config.get_primary_group(runtime.live_cfg()),
                    )
            except Exception as exc:
                log_fn(f"muse watcher loop error: {exc}")
            if stop_ev.wait(60):
                break

    for target, name in (
        (_proactive_loop, "proactive"),
        (_bili_loop, "bili"),
        (_night_loop, "goodnight"),
        (_holiday_loop, "holiday"),
        (_memory_loop, "memory"),
        (_reminder_loop, "reminders"),
        (_scheduled_task_loop, "scheduled_tasks"),
        (_muse_watcher_loop, "muse_watchers"),
    ):
        threading.Thread(target=target, name=name, daemon=True).start()

    live_cfg = runtime.live_cfg()
    if runtime.adapter.caps.forum and (
        live_cfg.get("forumImageChannelId") or live_cfg.get("forumMemeChannelId")
    ):
        threading.Thread(target=_channel_loop, name="channel", daemon=True).start()
