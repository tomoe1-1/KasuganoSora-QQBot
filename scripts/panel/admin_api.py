"""Web 面板群管、风控、FAQ、定时任务、备份恢复与表情包 API 处理模块。"""

from __future__ import annotations

import base64
import io
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import bot_config
import group_admin
import group_guard
import knowledge_base
import muse_agent
import muse_memory
import scheduled_tasks
import sora_stickers
import tool_registry
from panel.diagnostics import onebot_http_endpoint, onebot_panel_adapter, summarize_token_usage
from panel.process_mgr import tcp_open

ALLOWED_STICKER_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def get_overview(
    cfg: dict[str, Any],
    qs: dict[str, list[str]],
    *,
    sticker_dir: Path,
    load_settings_fn: Callable[[], dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    gid = str((qs.get("groupId") or [bot_config.get_primary_group(cfg)])[0] or "").strip()
    join_rules = group_admin.get_auto_approve(gid) if gid else {"enabled": False, "keywords": [], "minQQLevel": 0}
    tasks = [
        {
            **t,
            "scheduleLabel": scheduled_tasks._schedule_label(t),
            "desc": scheduled_tasks._task_desc(t),
        }
        for t in scheduled_tasks.load_tasks()
        if not gid or str(t.get("group_id")) == gid
    ]
    pending_reqs: list[dict[str, Any]] = []
    ob_h, ob_p, _ = onebot_http_endpoint(cfg)
    if gid and tcp_open(ob_p, host=ob_h):
        try:
            ob_ad = onebot_panel_adapter(cfg)
            for p in group_admin.fetch_pending_join_requests(ob_ad, gid)[:12]:
                p_uid = str(p.get("user_id") or "")
                qq_lv, hidden, nick = group_admin._query_qq_level(ob_ad, p_uid) if p_uid else (None, False, "")
                pending_reqs.append(
                    {
                        "flag": p.get("flag") or "",
                        "user_id": p_uid,
                        "nick": p.get("nick") or nick or "新朋友",
                        "comment": p.get("comment") or "",
                        "qqLevel": qq_lv,
                        "isHideQQLevel": hidden,
                        "sub_type": p.get("sub_type") or "add",
                    }
                )
        except Exception:
            pass
    stickers = [
        {
            "name": p.name,
            "size": p.stat().st_size,
            "url": f"/api/stickers/{urllib.parse.quote(p.name)}",
        }
        for p in sora_stickers.list_stickers(sticker_dir)
    ]
    return 200, {
        "ok": True,
        "groupId": gid,
        "joinRules": join_rules,
        "guardConfig": group_guard.get_guard_config(gid),
        "faqEntries": knowledge_base.load_entries(),
        "pendingRequests": pending_reqs,
        "tasks": tasks,
        "auditLogs": tool_registry.recent_audit(30),
        "tokenUsage": summarize_token_usage(),
        "panelSettings": load_settings_fn(),
        "stickers": stickers,
    }


def get_members_summary(cfg: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    gid = str((qs.get("groupId") or [bot_config.get_primary_group(cfg)])[0] or "").strip()
    ob_h, ob_p, _ = onebot_http_endpoint(cfg)
    if not gid or not tcp_open(ob_p, host=ob_h):
        return 200, {"ok": False, "message": "OneBot HTTP 未在线，暂无法拉取实时成员分布"}
    try:
        ob_ad = onebot_panel_adapter(cfg)
        members = ob_ad.get_group_member_list(gid, no_cache=True)
        now_ts = time.time()
        lv0 = lv1 = lv2 = lv3_5 = lv6_9 = lv10p = inactive30 = admins = 0
        for m in members:
            if str(m.get("role") or "").lower() in ("owner", "admin"):
                admins += 1
            lv = group_admin._member_level(m)
            if lv == 0:
                lv0 += 1
            elif lv == 1:
                lv1 += 1
            elif lv == 2:
                lv2 += 1
            elif 3 <= lv <= 5:
                lv3_5 += 1
            elif 6 <= lv <= 9:
                lv6_9 += 1
            else:
                lv10p += 1
            if group_admin._days_inactive(m, now_ts) >= 30:
                inactive30 += 1
        top5 = [
            {"name": group_admin._member_name(m), "level": group_admin._member_level(m)}
            for m in sorted(members, key=lambda x: group_admin._member_level(x), reverse=True)[:5]
        ]
        return 200, {
            "ok": True,
            "groupId": gid,
            "total": len(members),
            "admins": admins,
            "lv0": lv0,
            "lv1": lv1,
            "lv2": lv2,
            "lv3_5": lv3_5,
            "lv6_9": lv6_9,
            "lv10p": lv10p,
            "inactive30": inactive30,
            "top5": top5,
        }
    except Exception as exc:
        return 200, {"ok": False, "message": f"拉取失败：{exc}"}


def get_backup(
    cfg: dict[str, Any],
    qs: dict[str, list[str]],
    *,
    load_settings_fn: Callable[[], dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    gid = str((qs.get("groupId") or [bot_config.get_primary_group(cfg)])[0] or "").strip()
    sanitized_ps = dict(load_settings_fn())
    sanitized_ps["offlineWebhookUrl"] = ""
    bundle = {
        "version": 1,
        "exportedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "groupId": gid,
        "joinRules": group_admin.get_auto_approve(gid) if gid else {},
        "guardConfig": group_guard.get_guard_config(gid) if gid else {},
        "tasks": scheduled_tasks.load_tasks(),
        "faqEntries": knowledge_base.load_entries(),
        "museWatchers": [
            {
                "group_id": w.get("group_id") or "",
                "is_private": str(w.get("group_id") or "").startswith("private:"),
                "target": w["target"],
                "label": w["label"],
                "watch_type": w["watch_type"],
                "interval_min": w["interval_min"],
                "enabled": w["enabled"],
                "quiet_start": w["quiet_start"],
                "quiet_end": w["quiet_end"],
            }
            for w in muse_agent.list_watchers(limit=50)
        ],
        "museMemoryFacts": [
            {
                "user_id": f["user_id"],
                "user_name": f["user_name"],
                "category": f["category"],
                "content": f["content"],
                "source": f["source"],
            }
            for f in muse_memory.list_facts(limit=100)
        ],
        "panelSettings": sanitized_ps,
    }
    return 200, {"ok": True, "backup": bundle}


def post_rules(
    cfg: dict[str, Any],
    body: dict[str, Any],
    *,
    load_settings_fn: Callable[[], dict[str, Any]],
    save_settings_fn: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    gid = str(body.get("groupId") or bot_config.get_primary_group(cfg) or "").strip()
    wants_group_rule = any(k in body for k in ("minQQLevel", "hideQQLevelPolicy", "autoApprove", "keywords"))
    if wants_group_rule and not gid:
        return 400, {"ok": False, "message": "请先在「协议与群配置」页填写并保存主群号，再保存群审批规则"}
    if gid:
        if "minQQLevel" in body:
            group_admin.set_min_qq_level(gid, max(0, int(body.get("minQQLevel") or 0)))
        if "hideQQLevelPolicy" in body:
            group_admin.set_hide_qq_level_policy(gid, str(body.get("hideQQLevelPolicy") or "ask_owner"))
        if "autoApprove" in body or "keywords" in body:
            kws = body.get("keywords")
            if isinstance(kws, str):
                kws = [k.strip() for k in re.split(r"[,，、\s]+", kws) if k.strip()]
            elif isinstance(kws, list):
                flat_k: list[str] = []
                for item in kws:
                    flat_k.extend(k.strip() for k in re.split(r"[,，、\s]+", str(item)) if k.strip())
                kws = flat_k
            else:
                kws = None
            group_admin.set_auto_approve(gid, bool(body.get("autoApprove")), kws)
        tool_registry.record_audit(
            gid,
            "panel",
            "update_join_rules",
            f"minQQLevel={body.get('minQQLevel')} autoApprove={body.get('autoApprove')} keywords={body.get('keywords')}",
        )
    if isinstance(body.get("panelSettings"), dict):
        save_settings_fn(body["panelSettings"])
    return 200, {
        "ok": True,
        "message": "群管审批与运维规则已保存！",
        "joinRules": group_admin.get_auto_approve(gid) if gid else {},
        "panelSettings": load_settings_fn(),
    }


def post_join_decide(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    gid = str(body.get("groupId") or bot_config.get_primary_group(cfg) or "").strip()
    flag = str(body.get("flag") or "").strip()
    approve = bool(body.get("approve", True))
    reason = str(body.get("reason") or "").strip()
    sub_type = str(body.get("sub_type") or "add").strip()
    if not flag:
        return 400, {"ok": False, "message": "缺少申请 flag"}
    try:
        ob_ad = onebot_panel_adapter(cfg)
        ob_ad.handle_group_join_request(flag, approve=approve, sub_type=sub_type, reason=reason)
        group_admin._mark_live_request_handled(gid, flag)
        tool_registry.record_audit(
            gid, "panel", "approve_join" if approve else "reject_join", f"flag={flag} reason={reason}"
        )
        return 200, {"ok": True, "message": "已执行同意！" if approve else "已执行拒绝！"}
    except Exception as exc:
        return 200, {"ok": False, "message": f"操作失败：{exc}"}


def post_task_create(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    gid = str(body.get("groupId") or bot_config.get_primary_group(cfg) or "").strip()
    if not gid:
        return 400, {"ok": False, "message": "请先配置主群号"}
    freq = body.get("freq", "weekly")
    if freq not in ("daily", "weekly", "monthly") or (freq == "monthly" and not scheduled_tasks.valid_monthday(body.get("monthday"))):
        return 400, {"ok": False, "message": "请检查任务频率和每月日期（0～31）"}
    weekday = int(body.get("weekday") if body.get("weekday") is not None else 6)
    hour = max(0, min(23, int(body.get("hour") if body.get("hour") is not None else 21)))
    minute = max(0, min(59, int(body.get("minute") or 0)))
    action = str(body.get("action") or "cleanup")
    sched = {"freq": freq, "monthday": body.get("monthday"), "weekdays": [weekday] if freq == "weekly" else [], "hour": hour, "minute": minute}
    params: dict[str, Any] = {}
    if action == "cleanup":
        params = {
            "exact_level": int(body["exactLevel"]) if str(body.get("exactLevel", "")).strip() != "" else None,
            "max_level": int(body["maxLevel"]) if str(body.get("maxLevel", "")).strip() != "" else None,
            "min_days": int(body["minDays"]) if str(body.get("minDays", "")).strip() != "" else None,
            "protect_new_hours": max(0, int(body.get("protectNewHours") or 24)),
        }
        if params["exact_level"] is None and params["max_level"] is None and params["min_days"] is None:
            return 400, {
                "ok": False,
                "message": "定时清理任务必须至少填写一个筛选条件（指定等级 / 最高等级 / 未发言天数），禁止创建无条件全员清理任务。",
            }
    elif action == "announce":
        params = {"text": str(body.get("text") or "").strip()[:160]}
    try:
        task = scheduled_tasks._add_task(group_id=gid, creator_id="panel", sched=sched, action=action, params=params)
    except ValueError as exc:
        return 400, {"ok": False, "message": str(exc)}
    tool_registry.record_audit(
        gid,
        "panel",
        "create_task",
        f"#{task['id']} {scheduled_tasks._schedule_label(task)} {scheduled_tasks._task_desc(task)}",
    )
    return 200, {"ok": True, "task": task, "message": f"已创建周期任务 #{task['id']}"}


def post_task_delete(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    tid = body.get("id")
    if tid is None:
        return 400, {"ok": False, "message": "缺少任务 ID"}
    with scheduled_tasks._LOCK:
        all_t = scheduled_tasks.load_tasks()
        kept = [t for t in all_t if int(t.get("id", -1)) != int(tid)]
        scheduled_tasks.save_tasks(kept)
    tool_registry.record_audit("", "panel", "delete_task", f"删除周期任务 #{tid}")
    return 200, {"ok": True, "message": f"已删除周期任务 #{tid}"}


def post_task_preview(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    gid = str(body.get("groupId") or bot_config.get_primary_group(cfg) or "").strip()
    owner_id = bot_config.get_owner_user_id(cfg)
    ob_h, ob_p, _ = onebot_http_endpoint(cfg)
    if not gid or not tcp_open(ob_p, host=ob_h):
        return 200, {"ok": False, "message": "OneBot HTTP 未在线，无法实时预览群成员"}
    try:
        ob_ad = onebot_panel_adapter(cfg)
        members = ob_ad.get_group_member_list(gid, no_cache=True)
        now_ts = time.time()
        exact_lv = int(body["exactLevel"]) if str(body.get("exactLevel", "")).strip() != "" else None
        max_lv = int(body["maxLevel"]) if str(body.get("maxLevel", "")).strip() != "" else None
        min_days = int(body["minDays"]) if str(body.get("minDays", "")).strip() != "" else None
        protect_sec = max(0, int(body.get("protectNewHours") or 24)) * 3600
        bot_id = str(ob_ad.self_id or "")
        matched = []
        for m in members:
            if group_admin._is_protected(m, bot_id, owner_id):
                continue
            join_ts = int(m.get("join_time") or 0)
            if join_ts > 0 and (now_ts - join_ts) < protect_sec:
                continue
            lv = group_admin._member_level(m)
            days = group_admin._days_inactive(m, now_ts)
            if exact_lv is not None and lv != exact_lv:
                continue
            if max_lv is not None and lv > max_lv:
                continue
            if min_days is not None and days < min_days:
                continue
            matched.append(
                {
                    "user_id": str(m.get("user_id")),
                    "name": group_admin._member_name(m),
                    "level": lv,
                    "days": days,
                }
            )
        return 200, {
            "ok": True,
            "count": len(matched),
            "sample": matched[:20],
            "message": f"按当前条件预览将命中 {len(matched)} 位普通成员（不执行踢出，已保护群主/管理/新人）",
        }
    except Exception as exc:
        return 200, {"ok": False, "message": f"预览失败：{exc}"}


def post_test_alert(
    body: dict[str, Any],
    *,
    load_settings_fn: Callable[[], dict[str, Any]],
    send_alert_fn: Callable[..., dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    ps = load_settings_fn()
    if isinstance(body.get("panelSettings"), dict):
        ps = {**ps, **body["panelSettings"]}
    res = send_alert_fn(
        "春日野穹 · 掉线告警测试",
        "如果你看到了这条桌面弹窗或 Webhook 消息，说明掉线提醒已经正常生效啦！",
        settings=ps,
    )
    return 200, {
        "ok": res["ok"],
        "message": "已发送测试提醒！" if res["ok"] else f"发送未成功：{res.get('errors')}",
        **res,
    }


def post_guard_save(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    gid = str(body.get("groupId") or bot_config.get_primary_group(cfg) or "").strip()
    if not gid:
        return 400, {"ok": False, "message": "请先在「协议与群配置」页填写并保存主群号，再保存群防广告规则"}
    saved = group_guard.save_guard_config(gid, body)
    tool_registry.record_audit(
        gid,
        "panel",
        "update_guard_rules",
        f"enabled={saved['enabled']} mute={saved['muteMinutes']}m linkMaxLv={saved['blockLinksMaxLevel']} qr={saved['blockQrCodeImage']}",
    )
    return 200, {"ok": True, "guardConfig": saved, "message": "群内防广告风控规则已保存！"}


def post_guard_test(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    gid = str(body.get("groupId") or bot_config.get_primary_group(cfg) or "").strip()
    text = str(body.get("text") or "")
    lv = int(body.get("memberLevel") if body.get("memberLevel") is not None else 0)
    hit, rule_type, reason = group_guard.inspect_text(gid, text, member_level=lv)
    return 200, {
        "ok": True,
        "hit": hit,
        "rule": rule_type,
        "message": f"触发拦截：{reason}" if hit else "安全放行：未命中违禁词或低等级外链规则",
    }


def post_faq_save(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        entry = knowledge_base.upsert_entry(body)
        tool_registry.record_audit("", "panel", "save_faq", f"#{entry['id']} [{entry['category']}] {entry['title']}")
        return 200, {"ok": True, "entry": entry, "message": f"已保存知识库条目 #{entry['id']}"}
    except ValueError as exc:
        return 400, {"ok": False, "message": str(exc)}


def post_faq_delete(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    eid = body.get("id")
    if eid is None or not str(eid).isdigit():
        return 400, {"ok": False, "message": "缺少条目 ID"}
    ok = knowledge_base.delete_entry(int(eid))
    if ok:
        tool_registry.record_audit("", "panel", "delete_faq", f"删除知识库条目 #{eid}")
    return 200, {"ok": ok, "message": f"已删除知识库条目 #{eid}" if ok else "未找到该条目"}


def post_faq_search(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    q = str(body.get("query") or "").strip()
    hits = knowledge_base.search_entries(q, limit=3, min_score=2.2)
    return 200, {"ok": True, "hits": hits}


def post_restore(
    cfg: dict[str, Any],
    body: dict[str, Any],
    *,
    load_settings_fn: Callable[[], dict[str, Any]],
    save_settings_fn: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    bundle = body.get("backup") if isinstance(body.get("backup"), dict) else body
    cur_gid = str(bot_config.get_primary_group(cfg) or "").strip()
    old_gid = str(bundle.get("groupId") or "").strip()
    gid = cur_gid or old_gid
    restored: list[str] = []
    jr = bundle.get("joinRules")
    if gid and isinstance(jr, dict):
        if "minQQLevel" in jr:
            group_admin.set_min_qq_level(gid, max(0, int(jr.get("minQQLevel") or 0)))
        if "hideQQLevelPolicy" in jr:
            group_admin.set_hide_qq_level_policy(gid, str(jr.get("hideQQLevelPolicy") or "ask_owner"))
        if "enabled" in jr or "keywords" in jr:
            group_admin.set_auto_approve(
                gid, bool(jr.get("enabled")), jr.get("keywords") if isinstance(jr.get("keywords"), list) else None
            )
        restored.append("入群审批规则")
    gc = bundle.get("guardConfig")
    if gid and isinstance(gc, dict):
        group_guard.save_guard_config(gid, gc)
        restored.append("防广告风控")
    if isinstance(bundle.get("tasks"), list):
        valid_tasks = []
        for t in bundle["tasks"]:
            if not isinstance(t, dict) or not t.get("group_id"):
                continue
            t_copy = dict(t)
            if cur_gid and old_gid and str(t_copy.get("group_id")) == old_gid:
                t_copy["group_id"] = cur_gid
            valid_tasks.append(t_copy)
        with scheduled_tasks._LOCK:
            scheduled_tasks.save_tasks(valid_tasks)
        restored.append(f"周期任务({len(valid_tasks)}条)")
    if isinstance(bundle.get("faqEntries"), list):
        valid_faqs = [f for f in bundle["faqEntries"] if isinstance(f, dict) and f.get("title") and f.get("answer")]
        if valid_faqs:
            with knowledge_base._LOCK:
                knowledge_base.save_entries(valid_faqs)
            restored.append(f"群知识库({len(valid_faqs)}条)")
    if isinstance(bundle.get("museWatchers"), list):
        restored_w = 0
        owner_id_now = bot_config.get_owner_user_id(cfg)
        existing_pairs = {(w.get("group_id") or "", w["target"]) for w in muse_agent.list_watchers(limit=100)}
        for w in bundle["museWatchers"]:
            if not isinstance(w, dict) or not w.get("target"):
                continue
            is_priv_w = bool(w.get("is_private")) or str(w.get("group_id") or "").startswith("private:")
            if is_priv_w:
                dest_gid = f"private:{owner_id_now}" if owner_id_now else str(w.get("group_id") or "")
            else:
                dest_gid = gid
            if not dest_gid or (dest_gid, str(w["target"])) in existing_pairs:
                continue
            try:
                cw = muse_agent.create_watcher(
                    group_id=dest_gid,
                    user_id=owner_id_now or "panel",
                    user_name="哥哥",
                    target=str(w["target"]),
                    label=str(w.get("label") or w["target"])[:48],
                    watch_type=str(w.get("watch_type") or "auto"),
                    interval_min=int(w.get("interval_min") or 120),
                    quiet_start=str(w.get("quiet_start") or "23:00"),
                    quiet_end=str(w.get("quiet_end") or "08:00"),
                )
                if w.get("enabled") is False:
                    muse_agent.toggle_watcher(cw["code"], False)
                existing_pairs.add((dest_gid, str(w["target"])))
                restored_w += 1
            except Exception:
                continue
        if restored_w:
            restored.append(f"Muse盯梢({restored_w}个)")
    if isinstance(bundle.get("museMemoryFacts"), list):
        restored_m = 0
        for f in bundle["museMemoryFacts"]:
            if not isinstance(f, dict) or not f.get("user_id") or not f.get("content"):
                continue
            if muse_memory.upsert_fact(
                str(f["user_id"]),
                str(f["content"]),
                category=str(f.get("category") or "fact"),
                group_id=gid,
                user_name=str(f.get("user_name") or ""),
                source=str(f.get("source") or "panel"),
            ):
                restored_m += 1
        if restored_m:
            restored.append(f"Muse人物记忆({restored_m}条)")
    if isinstance(bundle.get("panelSettings"), dict):
        ps_in = dict(bundle["panelSettings"])
        if not str(ps_in.get("offlineWebhookUrl") or "").strip():
            ps_in["offlineWebhookUrl"] = load_settings_fn().get("offlineWebhookUrl", "")
        save_settings_fn(ps_in)
        restored.append("运维联启设置")
    if not restored:
        return 400, {"ok": False, "message": "备份文件中未找到可恢复的有效配置项"}
    tool_registry.record_audit(gid, "panel", "restore_backup", "、".join(restored))
    return 200, {"ok": True, "restored": restored, "message": f"已成功恢复：{'、'.join(restored)}"}


def post_sticker_upload(body: dict[str, Any], *, sticker_dir: Path) -> tuple[int, dict[str, Any]]:
    data_url = str(body.get("dataUrl") or "")
    raw_name = str(body.get("filename") or f"sora-custom-{int(time.time())}.jpg")
    safe_stem = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fa5]+", "_", Path(raw_name).stem).strip("_") or f"custom_{int(time.time())}"
    if not safe_stem.lower().startswith("sora-"):
        safe_stem = f"sora-{safe_stem}"
    if "," not in data_url:
        return 400, {"ok": False, "message": "无效的图片数据"}
    try:
        header, b64 = data_url.split(",", 1)
        raw_bytes = base64.b64decode(b64)
        sticker_dir.mkdir(parents=True, exist_ok=True)
        from PIL import Image

        if "image/gif" in header.lower():
            with Image.open(io.BytesIO(raw_bytes)) as im:
                if (im.format or "").upper() != "GIF":
                    raise ValueError("文件内容不是有效的 GIF 动图")
            out_path = sticker_dir / f"{safe_stem}.gif"
            if out_path.exists():
                out_path = sticker_dir / f"{safe_stem}_{int(time.time())}.gif"
            out_path.write_bytes(raw_bytes)
        else:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    rgb = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    rgb = im.convert("RGB")
                rgb.thumbnail((512, 512), Image.Resampling.LANCZOS)
                out_path = sticker_dir / f"{safe_stem}.jpg"
                if out_path.exists():
                    out_path = sticker_dir / f"{safe_stem}_{int(time.time())}.jpg"
                rgb.save(out_path, format="JPEG", quality=90, optimize=True)
        return 200, {"ok": True, "name": out_path.name, "message": f"已添加穹表情包：{out_path.name}"}
    except Exception as exc:
        return 400, {"ok": False, "message": f"上传失败：{exc}"}


def post_sticker_delete(body: dict[str, Any], *, sticker_dir: Path) -> tuple[int, dict[str, Any]]:
    fname = str(body.get("name") or "").strip()
    if not fname or "/" in fname or "\\" in fname or ".." in fname or Path(fname).suffix.lower() not in ALLOWED_STICKER_EXTS:
        return 400, {"ok": False, "message": "非法文件名"}
    target = (sticker_dir / fname).resolve()
    try:
        target.relative_to(sticker_dir.resolve())
        target.unlink(missing_ok=True)
        return 200, {"ok": True, "message": f"已删除表情包：{fname}"}
    except Exception as exc:
        return 400, {"ok": False, "message": f"删除失败：{exc}"}
