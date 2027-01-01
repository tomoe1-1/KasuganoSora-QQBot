"""Web 面板 Muse 智能体工作台 API 处理模块。"""

from __future__ import annotations

import urllib.parse
from pathlib import Path
from typing import Any

import bot_config
import muse_agent
import muse_approval
import muse_memory
import muse_store
import muse_threads
import office_studio
from panel.diagnostics import onebot_http_endpoint, onebot_panel_adapter
from panel.process_mgr import tcp_open


def get_overview(cfg: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    gid = str((qs.get("groupId") or [bot_config.get_primary_group(cfg)])[0] or "").strip()
    return 200, {
        "ok": True,
        "groupId": gid,
        "counts": muse_store.overview_counts(),
        "approvals": muse_approval.list_plans(limit=30),
        "tasks": muse_agent.list_tasks(limit=25),
        "watchers": muse_agent.list_watchers(limit=30),
        "memoryFacts": muse_memory.list_facts(limit=60),
        "threads": muse_threads.list_threads(limit=25),
        "museConfig": bot_config.get_muse_config(cfg),
    }


def get_brief(cfg: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    oid = bot_config.get_owner_user_id(cfg)
    gid = bot_config.get_primary_group(cfg)
    txt = muse_agent.build_morning_brief(user_id=oid, group_id=gid, is_special=True)
    return 200, {"ok": True, "brief": txt}


def resolve_artifact(raw_tail: str) -> tuple[int, Path | None, str]:
    """解析 /api/muse/artifacts/<code>/<fname> 并做目录边界校验。"""
    parts = raw_tail.split("/", 1)
    if len(parts) != 2:
        return 404, None, ""
    t_code = urllib.parse.unquote(parts[0]).strip().lstrip("#").upper()
    fname = urllib.parse.unquote(parts[1]).strip()
    if not t_code or not fname or "/" in fname or "\\" in fname or ".." in fname:
        return 403, None, ""
    task_obj = muse_agent.get_task(t_code)
    if not task_obj:
        return 404, None, ""
    gen_root = office_studio.GENERATED_DIR.resolve()
    for art in (task_obj.get("artifacts") or []):
        if isinstance(art, dict) and str(art.get("name") or "") == fname:
            cand = Path(str(art.get("path") or "")).resolve()
            try:
                cand.relative_to(gen_root)
                if cand.exists() and cand.is_file():
                    return 200, cand, fname
            except ValueError:
                continue
    return 404, None, ""


def post_approval_decide(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    code = str(body.get("code") or "").strip()
    approve = bool(body.get("approve", True))
    reason = str(body.get("reason") or "").strip()
    if not code:
        return 400, {"ok": False, "message": "缺少计划单编号"}
    ob_ad = None
    try:
        ob_h, ob_p, _ = onebot_http_endpoint(cfg)
        if tcp_open(ob_p, host=ob_h):
            ob_ad = onebot_panel_adapter(cfg)
    except Exception:
        ob_ad = None
    res = muse_approval.decide_plan(
        code,
        approve=approve,
        operator="panel",
        adapter=ob_ad,
        owner_id=bot_config.get_owner_user_id(cfg),
        reason=reason,
    )
    return 200, res


def post_task_submit(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    goal = str(body.get("goal") or "").strip()
    gid = str(body.get("groupId") or bot_config.get_primary_group(cfg) or "").strip()
    if not goal:
        return 400, {"ok": False, "message": "请填写后台任务目标"}
    ob_ad = None
    try:
        ob_h, ob_p, _ = onebot_http_endpoint(cfg)
        if gid and tcp_open(ob_p, host=ob_h):
            ob_ad = onebot_panel_adapter(cfg)
    except Exception:
        ob_ad = None
    owner_id = bot_config.get_owner_user_id(cfg)
    task = muse_agent.submit_task(
        adapter=ob_ad,
        event=None,
        group_id=gid,
        user_id=owner_id or "panel",
        user_name="哥哥",
        goal=goal,
        is_authorized=True,
        is_special=True,
        owner_id=owner_id,
    )
    return 200, {"ok": True, "task": task, "message": f"已提交后台任务 #{task['code']}"}


def post_task_cancel(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    code = str(body.get("code") or "").strip()
    return 200, muse_agent.cancel_task(code)


def post_watcher_create(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    target = str(body.get("target") or "").strip()
    if not target:
        return 400, {"ok": False, "message": "请填写要盯梢的关键词或网址"}
    gid = str(body.get("groupId") or bot_config.get_primary_group(cfg) or "").strip()
    ival = max(15, min(1440, int(body.get("intervalMin") or 120)))
    mc = bot_config.get_muse_config(cfg)
    owner_id = bot_config.get_owner_user_id(cfg)
    w = muse_agent.create_watcher(
        group_id=gid,
        user_id=owner_id or "panel",
        user_name="哥哥",
        target=target,
        label=str(body.get("label") or target)[:48],
        interval_min=ival,
        quiet_start=mc["watcherQuietStart"],
        quiet_end=mc["watcherQuietEnd"],
    )
    muse_agent._EXECUTOR.submit(muse_agent.check_watcher_now, w["code"], adapter=None, notify_on_change=False)
    return 200, {"ok": True, "watcher": w, "message": f"已创建持续盯梢哨兵 #{w['code']}"}


def post_watcher_toggle(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    code = str(body.get("code") or "").strip()
    return 200, muse_agent.toggle_watcher(code, bool(body.get("enabled", True)))


def post_watcher_delete(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    code = str(body.get("code") or "").strip()
    return 200, muse_agent.delete_watcher(code)


def post_watcher_check(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    code = str(body.get("code") or "").strip()
    return 200, muse_agent.check_watcher_now(code, adapter=None, notify_on_change=False)


def post_memory_save(cfg: dict[str, Any], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    uid = str(body.get("userId") or bot_config.get_owner_user_id(cfg) or "owner").strip()
    uname = str(body.get("userName") or "").strip()
    cat = str(body.get("category") or "preference").strip()
    content = str(body.get("content") or "").strip()
    if len(content) < 2:
        return 400, {"ok": False, "message": "请填写至少 2 个字的记忆内容"}
    saved = muse_memory.upsert_fact(
        uid,
        content,
        category=cat,
        group_id=bot_config.get_primary_group(cfg),
        user_name=uname,
        confidence=1.0,
        source="panel",
    )
    return 200, {"ok": bool(saved), "fact": saved, "message": "已写入 Muse 人物记忆档案！"}


def post_memory_delete(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    fid = body.get("id")
    if fid is None or not str(fid).isdigit():
        return 400, {"ok": False, "message": "缺少记忆 ID"}
    ok = muse_memory.delete_fact(int(fid))
    return 200, {"ok": ok, "message": "已删除该条记忆" if ok else "未找到该条记忆"}


def post_thread_delete(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    tid = body.get("id")
    if tid is None or not str(tid).isdigit():
        return 400, {"ok": False, "message": "缺少专题 ID"}
    ok = muse_threads.delete_thread(int(tid))
    return 200, {"ok": ok, "message": "已删除专题子会话" if ok else "未找到该专题"}
