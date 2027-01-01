"""Muse 「计划 + 审批」安全双轨工作台（Plan & Approval Model）。

所有高危/批量/外部写操作（批量清理、踢人、全员禁言、修改审批规则、定时清理任务、
标记为 confirm 的 MCP 工具等）统一生成结构化计划单（#P01...），支持：
- QQ 群内回复「批准 #P01」「驳回 #P01」或引用计划单直接回复「批准」「驳回」
- Web 面板「Muse 智能体工作台」一键批准/驳回并实时反馈执行结果
"""

from __future__ import annotations

import json
import re
import time
from contextlib import closing
from datetime import datetime
from typing import Any

import group_admin
import muse_store
import scheduled_tasks


_APPROVE_CMD_RE = re.compile(
    r"^(?:批准|同意计划|通过计划|同意执行|确认执行|执行计划|通过)\s*#?(P\d{2,4})\b",
    re.I,
)
_REJECT_CMD_RE = re.compile(
    r"^(?:驳回|拒绝计划|取消计划|否决|拒绝执行)\s*#?(P\d{2,4})(?:\s+(.+))?$",
    re.I,
)
_LIST_CMD_RE = re.compile(r"^(?:待审批|审批列表|查看计划单|计划单列表|待批准)$")
_PLAN_CODE_IN_TEXT_RE = re.compile(r"#?(P\d{2,4})\b", re.I)


def _row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["payload"] = muse_store.json_loads_safe(d.pop("payload_json", "{}"), {})
    return d


def _expire_stale(conn: Any) -> None:
    now = muse_store.now_ts()
    conn.execute(
        "UPDATE approvals SET status='expired' WHERE status='pending' AND expires_ts > 0 AND expires_ts < ?",
        (now,),
    )


def create_plan(
    *,
    group_id: str,
    requester_id: str,
    requester_name: str,
    action_type: str,
    title: str,
    summary: str,
    payload: dict[str, Any],
    ttl_minutes: int = 15,
) -> dict[str, Any]:
    now = muse_store.now_ts()
    exp = now + max(1, int(ttl_minutes)) * 60
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        muse_store.begin_immediate(conn)
        _expire_stale(conn)
        code = muse_store.next_code(conn, "approvals", "P")
        conn.execute(
            """
            INSERT INTO approvals
                (code, group_id, requester_id, requester_name, action_type, title, summary, payload_json, status, created_ts, expires_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                code,
                str(group_id or ""),
                str(requester_id or ""),
                str(requester_name or "群友")[:40],
                str(action_type or ""),
                str(title or "")[:120],
                str(summary or "")[:600],
                json.dumps(payload or {}, ensure_ascii=False),
                now,
                exp,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM approvals WHERE code=?", (code,)).fetchone()
        return _row_to_dict(row)


def format_plan_card(plan: dict[str, Any], *, is_special: bool = True) -> str:
    prefix = "哥哥，" if is_special else ""
    code = plan["code"]
    exp_s = datetime.fromtimestamp(int(plan.get("expires_ts") or time.time())).strftime("%H:%M")
    return (
        f"{prefix}已为你生成【Muse 执行计划单 #{code} · 待审批】\n"
        f"• 拟执行：{plan['title']}\n"
        f"• 影响详情：{plan['summary']}\n"
        f"• 有效期至：{exp_s}\n"
        f"确认无误请回复「批准 #{code}」，取消请回复「驳回 #{code}」（也可在 Web 面板「Muse 工作台」一键处理）。"
    )


def list_plans(
    *,
    group_id: str = "",
    status: str = "",
    limit: int = 40,
) -> list[dict[str, Any]]:
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        _expire_stale(conn)
        conn.commit()
        sql = "SELECT * FROM approvals WHERE 1=1"
        args: list[Any] = []
        if group_id:
            sql += " AND group_id=?"
            args.append(str(group_id))
        if status:
            sql += " AND status=?"
            args.append(str(status))
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(100, int(limit))))
        rows = conn.execute(sql, args).fetchall()
        return [_row_to_dict(r) for r in rows]


def get_plan(code: str) -> dict[str, Any] | None:
    norm = str(code or "").strip().lstrip("#").upper()
    if not norm:
        return None
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        _expire_stale(conn)
        conn.commit()
        row = conn.execute("SELECT * FROM approvals WHERE code=?", (norm,)).fetchone()
        return _row_to_dict(row) if row else None


def _execute_approved_payload(
    plan: dict[str, Any],
    *,
    adapter: Any = None,
    owner_id: str = "",
) -> tuple[bool, str]:
    action_type = str(plan.get("action_type") or "").strip()
    gid = str(plan.get("group_id") or "").strip()
    p = plan.get("payload") if isinstance(plan.get("payload"), dict) else {}

    if action_type == "batch_cleanup":
        if adapter is None:
            return False, "当前协议端未在线，无法执行批量清理（请确保 OneBot 已连通）"
        exact_lv = p.get("exact_level")
        max_lv = p.get("max_level")
        min_days = p.get("min_days")
        if exact_lv is None and max_lv is None and min_days is None:
            return False, "安全拦截：拒绝执行无筛选条件的全员清理计划"
        raw_protect = p.get("protect_new_hours")
        protect_hours = max(0, int(raw_protect)) if raw_protect is not None else 24
        members = adapter.get_group_member_list(gid, no_cache=True)
        now_t = time.time()
        bot_id = str(getattr(adapter, "self_id", "") or "")
        kicked_ok = 0
        kicked_fail = 0
        for m in members:
            if group_admin._is_protected(m, bot_id, owner_id):
                continue
            join_ts = int(m.get("join_time") or 0)
            if protect_hours > 0 and join_ts > 0 and (now_t - join_ts) < protect_hours * 3600:
                continue
            lv = group_admin._member_level(m)
            days = group_admin._days_inactive(m, now_t)
            if exact_lv is not None and lv != int(exact_lv):
                continue
            if max_lv is not None and lv > int(max_lv):
                continue
            if min_days is not None and days < int(min_days):
                continue
            try:
                if kicked_ok > 0:
                    time.sleep(0.15)
                adapter.kick_member(gid, str(m.get("user_id") or ""), reject_add_request=False)
                kicked_ok += 1
            except Exception:
                kicked_fail += 1
        return True, f"已完成批量清理：成功移出 {kicked_ok} 人" + (f"，失败 {kicked_fail} 人" if kicked_fail else "") + "（已自动保护群主/管理/机器人/新进成员）。"

    if action_type == "kick_member":
        if adapter is None:
            return False, "当前协议端未在线，无法执行踢出操作"
        uid = str(p.get("user_id") or "").strip()
        if not uid:
            return False, "缺少目标成员 QQ 号"
        bot_id = str(getattr(adapter, "self_id", "") or "")
        if uid == str(owner_id) or (bot_id and uid == bot_id):
            return False, "安全拦截：禁止移出群主或机器人自身"
        try:
            info = adapter.get_group_member_info(gid, uid, no_cache=False)
            if isinstance(info, dict) and group_admin._is_protected(info, bot_id, owner_id):
                return False, "安全拦截：禁止移出群主、管理员或机器人自身"
        except Exception:
            pass
        adapter.kick_member(gid, uid, reject_add_request=bool(p.get("reject_add", False)))
        return True, f"已将成员 {p.get('name') or uid} ({uid}) 移出本群。"

    if action_type == "mute_member":
        if adapter is None:
            return False, "当前协议端未在线，无法执行禁言操作"
        uid = str(p.get("user_id") or "").strip()
        if not uid:
            return False, "缺少目标成员 QQ 号"
        bot_id = str(getattr(adapter, "self_id", "") or "")
        if uid == str(owner_id) or (bot_id and uid == bot_id):
            return False, "安全拦截：禁止禁言群主或机器人自身"
        try:
            info = adapter.get_group_member_info(gid, uid, no_cache=False)
            if isinstance(info, dict) and group_admin._is_protected(info, bot_id, owner_id):
                return False, "安全拦截：禁止禁言群主、管理员或机器人自身"
        except Exception:
            pass
        minutes = max(0, min(43200, int(p.get("minutes") or 0)))
        adapter.mute_member(gid, uid, minutes=minutes)
        return True, (f"已禁言成员 {p.get('name') or uid} ({uid}) {minutes} 分钟。" if minutes > 0 else f"已解除成员 {uid} 的禁言。")

    if action_type == "whole_ban":
        if adapter is None:
            return False, "当前协议端未在线，无法切换全员禁言"
        enable = bool(p.get("enable", True))
        adapter.set_whole_ban(gid, enable=enable)
        return True, "已开启本群全员禁言。" if enable else "已解除本群全员禁言。"

    if action_type == "update_join_rules":
        changes: list[str] = []
        if "min_qq_level" in p and p["min_qq_level"] is not None:
            lv = max(0, int(p["min_qq_level"]))
            group_admin.set_min_qq_level(gid, lv)
            changes.append(f"入群最低QQ等级={lv}级" if lv > 0 else "已取消QQ等级门槛")
        if "hide_qq_level_policy" in p and p["hide_qq_level_policy"]:
            group_admin.set_hide_qq_level_policy(gid, str(p["hide_qq_level_policy"]))
            changes.append(f"隐藏等级策略={p['hide_qq_level_policy']}")
        if "auto_approve" in p or "keywords" in p:
            cur_rule = group_admin.get_auto_approve(gid)
            en = bool(p["auto_approve"]) if ("auto_approve" in p and p["auto_approve"] is not None) else cur_rule["enabled"]
            raw_kw = p.get("keywords")
            if isinstance(raw_kw, str):
                kws = [k.strip() for k in re.split(r"[,，、\s]+", raw_kw) if k.strip()]
            elif isinstance(raw_kw, list):
                kws = [str(k).strip() for k in raw_kw if str(k).strip()]
            else:
                kws = cur_rule["keywords"]
            group_admin.set_auto_approve(gid, en, kws)
            changes.append(f"自动审批={'开启' if en else '关闭'}")
        return True, "已更新入群审批规则：" + ("，".join(changes) or "无变更")

    if action_type == "change_schedule":
        if not p.get("expected"):
            return False, "缺少原任务，无法确认变更。"
        result = scheduled_tasks.change_schedule(gid, p["args"], expected=p["expected"])
        return result.startswith("已"), result

    if action_type == "create_scheduled_task":
        sched = p.get("sched") or {}
        act = str(p.get("action") or "cleanup")
        params = p.get("params") or {}
        task = scheduled_tasks._add_task(
            group_id=gid,
            creator_id=str(plan.get("requester_id") or "muse"),
            sched=sched,
            action=act,
            params=params,
        )
        return True, f"已创建周期任务 #{task['id']}（{scheduled_tasks._schedule_label(task)} {scheduled_tasks._task_desc(task)}）。"

    if action_type == "mcp_tool":
        import mcp_client

        server_name = str(p.get("server") or "").strip()
        tool_name = str(p.get("tool") or "").strip()
        arguments = p.get("arguments") if isinstance(p.get("arguments"), dict) else {}
        res = mcp_client.call_server_tool(server_name, tool_name, arguments)
        return True, f"已执行 MCP 工具 {server_name}/{tool_name}：\n{str(res)[:1200]}"

    return False, f"未知的执行计划类型：{action_type}"


def claim_plan_for_direct_exec(code: str, operator: str) -> tuple[bool, str]:
    """跨进程原子认领 pending 计划单，供群内「确认清理」在开始踢人前锁死状态防双执行。"""
    norm = str(code or "").strip().lstrip("#").upper()
    if not norm:
        return True, ""
    now = muse_store.now_ts()
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        muse_store.begin_immediate(conn)
        _expire_stale(conn)
        cur = conn.execute(
            "UPDATE approvals SET status='approved', decided_by=?, decided_ts=? WHERE code=? AND status='pending'",
            (str(operator)[:40], now, norm),
        )
        if cur.rowcount == 1:
            conn.commit()
            return True, ""
        row = conn.execute("SELECT status FROM approvals WHERE code=?", (norm,)).fetchone()
        conn.commit()
        return False, str(row["status"] if row else "unknown")


def finish_direct_exec_plan(code: str, result_text: str, *, ok: bool = True) -> None:
    norm = str(code or "").strip().lstrip("#").upper()
    if not norm:
        return
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        muse_store.begin_immediate(conn)
        conn.execute(
            "UPDATE approvals SET status=?, result_text=? WHERE code=? AND status='approved'",
            ("executed" if ok else "failed", str(result_text)[:1500], norm),
        )
        conn.commit()


def decide_plan(
    code: str,
    *,
    approve: bool,
    operator: str,
    adapter: Any = None,
    owner_id: str = "",
    reason: str = "",
) -> dict[str, Any]:
    norm = str(code or "").strip().lstrip("#").upper()
    now = muse_store.now_ts()

    # 跨进程原子校验并锁定状态（BEGIN IMMEDIATE + WHERE status='pending' + rowcount==1，彻底杜绝并发双执行）
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        muse_store.begin_immediate(conn)
        _expire_stale(conn)
        row = conn.execute("SELECT * FROM approvals WHERE code=?", (norm,)).fetchone()
        if not row:
            conn.commit()
            return {"ok": False, "message": f"未找到计划单 #{norm}。"}
        plan = _row_to_dict(row)
        if plan["status"] != "pending":
            conn.commit()
            return {"ok": False, "message": f"计划单 #{norm} 当前状态为「{plan['status']}」，无需重复处理。"}
        if not approve:
            msg = f"已驳回计划单 #{norm}（{plan['title']}）" + (f"，原因：{reason}" if reason else "")
            cur = conn.execute(
                "UPDATE approvals SET status='rejected', result_text=?, decided_by=?, decided_ts=? WHERE code=? AND status='pending'",
                (msg, str(operator)[:40], now, norm),
            )
            conn.commit()
            if cur.rowcount != 1:
                return {"ok": False, "message": f"计划单 #{norm} 已被其他端抢先处理。"}
            _audit_plan(plan["group_id"], operator, "reject_plan", f"#{norm} {plan['title']} {reason}".strip(), ok=True)
            plan["status"] = "rejected"
            plan["result_text"] = msg
            return {"ok": True, "plan": plan, "message": msg}
        cur = conn.execute(
            "UPDATE approvals SET status='approved', decided_by=?, decided_ts=? WHERE code=? AND status='pending'",
            (str(operator)[:40], now, norm),
        )
        conn.commit()
        if cur.rowcount != 1:
            return {"ok": False, "message": f"计划单 #{norm} 已被其他端抢先处理，无需重复执行。"}

    # 执行已批准动作
    try:
        ok, exec_msg = _execute_approved_payload(plan, adapter=adapter, owner_id=owner_id)
    except Exception as exc:
        ok, exec_msg = False, f"执行异常：{exc}"

    final_status = "executed" if ok else "failed"
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        conn.execute(
            "UPDATE approvals SET status=?, result_text=? WHERE code=?",
            (final_status, exec_msg[:1500], norm),
        )
        conn.commit()
        row2 = conn.execute("SELECT * FROM approvals WHERE code=?", (norm,)).fetchone()
        updated = _row_to_dict(row2) if row2 else plan

    _audit_plan(plan["group_id"], operator, f"approve_plan:{plan['action_type']}", f"#{norm} => {exec_msg[:120]}", ok=ok)
    return {
        "ok": ok,
        "plan": updated,
        "message": f"计划单 #{norm} {'执行成功' if ok else '执行失败'}：{exec_msg}",
    }


def _audit_plan(group_id: str, operator: str, action: str, detail: str, *, ok: bool = True) -> None:
    try:
        import tool_registry

        tool_registry.record_audit(group_id, operator, action, detail, ok=ok)
    except Exception:
        pass


def maybe_handle_approval_command(
    adapter: Any,
    event: Any,
    text: str,
    *,
    is_authorized: bool,
    is_special: bool,
    owner_id: str = "",
) -> str | None:
    """拦截群内对 Muse 计划单的查看、批准与驳回指令。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    gid = str(getattr(event, "group_id", "") or "")
    uid = str(getattr(event, "user_id", "") or "")
    speaker = str(getattr(event, "sender_name", "") or uid)
    prefix = "哥哥，" if is_special else ""

    is_dm_owner = gid.startswith("private:") and (is_special or (owner_id and uid == owner_id))

    if _LIST_CMD_RE.match(raw):
        if not is_authorized:
            return "只有哥哥和群主/管理员可以查看和处理高危计划单哦。"
        pending = list_plans(group_id="" if is_dm_owner else gid, status="pending", limit=10)
        join_hint = ""
        if not is_dm_owner and adapter is not None and gid and raw in ("待审批", "审批列表"):
            try:
                jreqs = group_admin.fetch_pending_join_requests(adapter, gid)
                if jreqs:
                    join_hint = f"\n另外本群还有 {len(jreqs)} 条待审批入群申请，可发「加群申请」查看处理。"
            except Exception:
                pass
        if not pending:
            return f"{prefix}{'目前没有任何' if is_dm_owner else '本群目前没有'}待审批的 Muse 计划单。{join_hint}"
        lines = [f"{prefix}{'全部' if is_dm_owner else '本群'}待审批的计划单（共 {len(pending)} 条）："]
        for p in pending:
            g_note = f" [群 {p['group_id']}]" if is_dm_owner and p.get("group_id") else ""
            lines.append(f"• #{p['code']}{g_note} {p['title']} — {p['summary'][:60]}")
        lines.append("回复「批准 #编号」执行，或「驳回 #编号」取消。" + join_hint)
        return "\n".join(lines)

    # 引用计划单消息直接回复「批准 / 同意 / 驳回 / 取消」（必须同样做跨群越权校验！）
    reply_txt = str(getattr(event, "reply_text", "") or "")
    if "Muse 执行计划单" in reply_txt:
        m_code = _PLAN_CODE_IN_TEXT_RE.search(reply_txt)
        if m_code:
            code = m_code.group(1).upper()
            if re.fullmatch(r"(?:批准|同意|通过|确认|执行|好的|可以)", raw):
                if not is_authorized:
                    return "只有哥哥和群主/管理员可以批准执行计划单哦。"
                plan = get_plan(code)
                if not is_dm_owner and plan and plan.get("group_id") and gid and plan["group_id"] != gid:
                    return f"{prefix}计划单 #{code} 属于其他群，不能在本群越权审批哦。"
                res = decide_plan(code, approve=True, operator=f"{speaker}({uid})", adapter=adapter, owner_id=owner_id)
                return f"{prefix}{res['message']}"
            if re.fullmatch(r"(?:驳回|拒绝|取消|不用了|不要|算了)", raw):
                if not is_authorized:
                    return "只有哥哥和群主/管理员可以驳回计划单哦。"
                plan = get_plan(code)
                if not is_dm_owner and plan and plan.get("group_id") and gid and plan["group_id"] != gid:
                    return f"{prefix}计划单 #{code} 属于其他群，不能在本群越权处理哦。"
                res = decide_plan(code, approve=False, operator=f"{speaker}({uid})", adapter=adapter, owner_id=owner_id)
                return f"{prefix}{res['message']}"

    m_ok = _APPROVE_CMD_RE.match(raw)
    if m_ok:
        if not is_authorized:
            return "只有哥哥和群主/管理员可以批准执行计划单哦。"
        code = m_ok.group(1).upper()
        plan = get_plan(code)
        if not is_dm_owner and plan and plan.get("group_id") and gid and plan["group_id"] != gid:
            return f"{prefix}计划单 #{code} 属于其他群，不能在本群越权审批哦。"
        res = decide_plan(code, approve=True, operator=f"{speaker}({uid})", adapter=adapter, owner_id=owner_id)
        return f"{prefix}{res['message']}"

    m_no = _REJECT_CMD_RE.match(raw)
    if m_no:
        if not is_authorized:
            return "只有哥哥和群主/管理员可以驳回计划单哦。"
        code = m_no.group(1).upper()
        reason = str(m_no.group(2) or "").strip()
        plan = get_plan(code)
        if not is_dm_owner and plan and plan.get("group_id") and gid and plan["group_id"] != gid:
            return f"{prefix}计划单 #{code} 属于其他群，不能在本群越权处理哦。"
        res = decide_plan(code, approve=False, operator=f"{speaker}({uid})", adapter=adapter, owner_id=owner_id, reason=reason)
        return f"{prefix}{res['message']}"

    return None
