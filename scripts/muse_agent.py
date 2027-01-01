"""Muse 后台自主长任务执行器 & 持续盯梢监控哨兵（Autonomous Agent & Persistent Watchers）。

核心能力：
1. 后台多步骤自主长任务（#M01...）：
   - 独立线程池执行（不阻塞主群聊消息队列），支持多达 6 轮自主工具调用（联网搜索/网页抓取/视频分析/生成表格与 PPT）；
   - 每一步进度实时落库至 logs/muse.db，支持群内「任务进度」「取消任务 #M01」「给 #M01 追加：…」及 Web 面板可视化追踪；
   - 完成后主动将报告与生成的文件（Excel/PPT）发回群里。
2. 持续盯梢哨兵（#W01...）：
   - 支持按关键词实时搜索盯梢（watch_type='search'）与网页更新盯梢（watch_type='webpage'）；
   - 指纹增量去重，只在发现真正新情报时主动推送；支持静默时段（默认 23:00–08:00）暂存、早间补报。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import agent_run
import bot_config
import llm_client
import luna_chat
import muse_store
import tool_registry
import web_research

_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="muse-job")
_CANCEL_FLAGS: set[str] = set()
_CANCEL_LOCK = threading.Lock()
_WATCH_RUNNING: set[str] = set()
_WATCH_LOCK = threading.Lock()

# 群内指令正则
_BG_TASK_CMD_RE = re.compile(
    r"^(?:后台(?:帮我|任务|深度)?|异步(?:帮我|执行)|深度调研|启动后台任务)[：:\s]*(.+)$",
    re.S,
)
_TASK_LIST_RE = re.compile(r"^(?:任务进度|我的任务|后台任务|查看任务|后台任务列表|任务列表)$")
_TASK_CANCEL_RE = re.compile(r"^(?:取消|停止|中止)(?:后台)?任务\s*#?(M\d{2,4})\b", re.I)
_TASK_NOTE_RE = re.compile(r"^(?:给|向)?\s*#?(M\d{2,4})\s*(?:追加|补充)(?:要求|说明|需求)?[：:\s]+(.+)$", re.I | re.S)

_WATCH_CREATE_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:一直|持续|长期|定时)?(?:盯着|盯梢|监控|追踪|持续关注)(?:一下)?[：:\s]*(.+)$"
)
_WATCH_LIST_RE = re.compile(r"^(?:我的盯梢|盯梢列表|监控列表|查看盯梢|查看监控|哨兵列表)$")
_WATCH_DEL_RE = re.compile(r"^(?:取消|删除|移除)(?:盯梢|监控|哨兵)\s*#?(W\d{2,4})\b", re.I)
_WATCH_PAUSE_RE = re.compile(r"^(?:暂停|停止)(?:盯梢|监控|哨兵)\s*#?(W\d{2,4})\b", re.I)
_WATCH_RESUME_RE = re.compile(r"^(?:恢复|开启|启动)(?:盯梢|监控|哨兵)\s*#?(W\d{2,4})\b", re.I)
_WATCH_CHECK_RE = re.compile(r"^(?:立即巡检|立刻检查|马上查一次|巡检)\s*#?(W\d{2,4})\b", re.I)
_BRIEF_CMD_RE = re.compile(r"^(?:今日简报|每日简报|早报|早安简报|个人简报|muse简报)[？?吗呢]*$", re.I)

BRIEF_STATE_PATH = Path(__file__).resolve().parent.parent / "logs" / "muse-brief-state.json"


def _log(msg: str) -> None:
    print(f"[muse] {msg}", flush=True)


def _task_row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["steps"] = muse_store.json_loads_safe(d.pop("steps_json", "[]"), [])
    d["notes"] = muse_store.json_loads_safe(d.pop("notes_json", "[]"), [])
    d["artifacts"] = muse_store.json_loads_safe(d.pop("artifacts_json", "[]"), [])
    return d


def _watcher_row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["enabled"] = bool(d.get("enabled"))
    return d


# ============================================================
# 一、后台异步自主长任务（Background Multi-Step Jobs）
# ============================================================

def _refresh_approvals(conn: Any) -> None:
    # 只同步同群、同申请人的计划单，批准后不重放整个后台任务。
    rows = conn.execute("SELECT * FROM muse_tasks WHERE status='pending'").fetchall()
    for row in rows:
        steps = muse_store.json_loads_safe(row["steps_json"], [])
        linked = next((step["approval"] for step in reversed(steps) if step.get("approval")), "")
        plan = conn.execute(
            "SELECT * FROM approvals WHERE code=? AND group_id=? AND requester_id=?",
            (linked, row["group_id"], row["user_id"]),
        ).fetchone()
        if not plan:
            continue
        status = plan["status"]
        now = muse_store.now_ts()
        if status == "pending" and 0 < plan["expires_ts"] < now:
            status = "expired"
        if status in ("pending", "approved"):
            continue
        result = plan["result_text"] or "审批已过期，未执行。"
        steps.append({"ts": now, "text": f"#{linked} {result[:140]}"})
        previous = row["result_text"].split("已为你生成【Muse 执行计划单")[0].removesuffix("哥哥，")
        conn.execute(
            "UPDATE muse_tasks SET status=?, steps_json=?, result_text=?, updated_ts=? WHERE id=? AND status='pending'",
            ("done" if status == "executed" else "failed", json.dumps(steps, ensure_ascii=False),
             previous + result, now, row["id"]),
        )
    if rows:
        conn.commit()


def list_tasks(*, group_id: str = "", limit: int = 30) -> list[dict[str, Any]]:
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        _refresh_approvals(conn)
        sql = "SELECT * FROM muse_tasks WHERE 1=1"
        args: list[Any] = []
        if group_id:
            sql += " AND group_id=?"
            args.append(str(group_id))
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(100, int(limit))))
        return [_task_row_to_dict(r) for r in conn.execute(sql, args).fetchall()]


def get_task(code: str) -> dict[str, Any] | None:
    norm = str(code or "").strip().lstrip("#").upper()
    if not norm:
        return None
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        _refresh_approvals(conn)
        row = conn.execute("SELECT * FROM muse_tasks WHERE code=?", (norm,)).fetchone()
        return _task_row_to_dict(row) if row else None


def _update_task(
    code: str,
    *,
    status: str | None = None,
    add_step: str | None = None,
    result_text: str | None = None,
    add_artifacts: list[dict[str, str]] | None = None,
    approval: str = "",
) -> None:
    now = muse_store.now_ts()
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        row = conn.execute("SELECT * FROM muse_tasks WHERE code=?", (code,)).fetchone()
        if not row:
            return
        if row["status"] == "cancelled":
            return
        steps = muse_store.json_loads_safe(row["steps_json"], [])
        if add_step:
            steps.append({"ts": now, "text": str(add_step)[:220]})
            if approval:
                steps[-1]["approval"] = approval
            steps = steps[-20:]
        arts = muse_store.json_loads_safe(row["artifacts_json"], [])
        if add_artifacts:
            arts.extend(add_artifacts)
            arts = arts[-10:]
        new_status = status if status is not None else row["status"]
        new_result = result_text if result_text is not None else row["result_text"]
        conn.execute(
            "UPDATE muse_tasks SET status=?, steps_json=?, result_text=?, artifacts_json=?, updated_ts=? WHERE code=?",
            (
                new_status,
                json.dumps(steps, ensure_ascii=False),
                str(new_result)[:4000],
                json.dumps(arts, ensure_ascii=False),
                now,
                code,
            ),
        )
        conn.commit()


def cancel_task(code: str) -> dict[str, Any]:
    norm = str(code or "").strip().lstrip("#").upper()
    t = get_task(norm)
    if not t:
        return {"ok": False, "message": f"未找到后台任务 #{norm}。"}
    if t["status"] == "pending":
        return {"ok": False, "message": "此任务已提交审批，请驳回对应的 #P 计划单。"}
    if t["status"] in ("done", "failed", "cancelled"):
        return {"ok": False, "message": f"任务 #{norm} 当前已结束（{t['status']}）。"}
    with _CANCEL_LOCK:
        _CANCEL_FLAGS.add(norm)
    _update_task(norm, status="cancelled", add_step="已被用户手动取消")
    return {"ok": True, "message": f"已取消后台任务 #{norm}（{t['goal'][:36]}）。"}


def append_task_note(code: str, note: str) -> dict[str, Any]:
    norm = str(code or "").strip().lstrip("#").upper()
    clean = str(note or "").strip()[:300]
    if not clean:
        return {"ok": False, "message": "追加内容不能为空"}
    now = muse_store.now_ts()
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        row = conn.execute("SELECT * FROM muse_tasks WHERE code=?", (norm,)).fetchone()
        if not row:
            return {"ok": False, "message": f"未找到任务 #{norm}"}
        if row["status"] in ("done", "failed", "cancelled", "pending"):
            return {"ok": False, "message": f"任务 #{norm} 已结束，无法追加要求"}
        notes = muse_store.json_loads_safe(row["notes_json"], [])
        notes.append({"ts": now, "text": clean})
        conn.execute(
            "UPDATE muse_tasks SET notes_json=?, updated_ts=? WHERE code=?",
            (json.dumps(notes[-10:], ensure_ascii=False), now, norm),
        )
        conn.commit()
    _update_task(norm, add_step=f"收到追加要求：{clean[:80]}")
    return {"ok": True, "message": f"已为任务 #{norm} 追加要求，后续步骤会自动结合你的补充。"}


def _is_cancelled(code: str) -> bool:
    with _CANCEL_LOCK:
        if code in _CANCEL_FLAGS:
            return True
    t = get_task(code)
    return bool(t and t.get("status") == "cancelled")


def recover_interrupted_tasks() -> int:
    """启动时将上次进程退出遗留的 running/queued 任务标为 interrupted，避免僵尸任务卡死。"""
    now = muse_store.now_ts()
    recovered = 0
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        rows = conn.execute(
            "SELECT code, steps_json FROM muse_tasks WHERE status IN ('running', 'queued')"
        ).fetchall()
        for row in rows:
            steps = muse_store.json_loads_safe(row["steps_json"], [])
            steps.append({"ts": now, "text": "机器人重启，任务中断，可重新发起或查看已有进度"})
            steps = steps[-20:]
            conn.execute(
                "UPDATE muse_tasks SET status='interrupted', steps_json=?, updated_ts=? WHERE code=?",
                (json.dumps(steps, ensure_ascii=False), now, row["code"]),
            )
            recovered += 1
        if recovered:
            conn.commit()
    if recovered:
        _log(f"已回收 {recovered} 个重启遗留的未完成任务")
    return recovered


def _run_background_task(
    code: str,
    *,
    adapter: Any,
    event: Any,
    group_id: str,
    user_id: str,
    user_name: str,
    goal: str,
    is_authorized: bool,
    is_special: bool,
    owner_id: str,
) -> None:
    run = None
    try:
        if _is_cancelled(code):
            return
        _update_task(code, status="running", add_step="启动自主规划与多步工具调用")

        if not llm_client.api_key():
            if agent_run.goals(goal) or re.search(r"提醒|表格|excel|ppt|踢人|禁言|清理|设置|调整|订阅|推送", goal, re.I):
                raise RuntimeError("尚未配置模型，未执行后台操作。可在群内直接设置提醒或推送主题。")
            # 无 LLM Key 时降级执行实时联网搜索并汇报
            _update_task(code, add_step="未配置大模型 Key，执行实时搜索直查")
            raw_res = web_research.web_search(goal, freshness="auto")
            if _is_cancelled(code):
                return
            if not raw_res or re.search("失败|超时|未配置|未找到|未检索到", raw_res[:60]):
                raise RuntimeError(raw_res or "未取得检索结果。")
            _update_task(code, status="done", result_text=raw_res, add_step="完成直查并发送结果")
            if adapter is not None and group_id:
                adapter.send_group_text(
                    group_id,
                    f"【Muse 后台任务 #{code} 已完成】\n{raw_res[:1200]}",
                    at_user=user_id or None,
                )
            return

        now_dt = datetime.now()
        who = "哥哥" if is_special else (user_name or "群友")
        has_group_api = bool(
            adapter
            and getattr(adapter, "protocol", "") == "onebot"
            and not str(group_id or "").startswith("private:")
        )
        schemas = tool_registry.build_tool_schemas(
            is_authorized=is_authorized,
            has_group_api=has_group_api,
            include_mcp=False,
            include_muse=False,  # 后台任务内部禁止递归套娃再建后台任务
        )
        sys_prompt = (
            f"{luna_chat.persona()}\n\n"
            f"【当前真实日期】{now_dt:%Y年%m月%d日}。\n"
            f"【Muse 自主长任务模式 · 任务 #{code}】你正在后台为「{who}」独立完成一项多步骤复杂任务。\n"
            "工作原则：\n"
            "1. 可以连续多轮调用 web_search（查最新务必带 freshness='week'/'month'）、fetch_webpage、analyze_video、analyze_group_file、create_excel_table、create_ppt_presentation 等工具，直到拿到扎实的一手信息与所需产物。\n"
            "2. 如果目标要求做表格或 PPT，务必真实调用 create_excel_table / create_ppt_presentation 生成文件，不要只给文字大纲。\n"
            "3. 严禁编造未查到的数值或来源；最后用自然、条理清晰、贴合你角色口吻的中文交付完整成果，严禁输出任何 DSML/XML 标签。"
        )
        sys_prompt += "\n" + agent_run.HINT
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": f"{who} 下达的后台任务目标：{goal}"},
        ]

        side_effects: dict[str, Any] = {}
        def invoke(name, args):
            return tool_registry.execute_tool(
                name, args, adapter=adapter, event=event, group_id=group_id, user_id=user_id,
                speaker=user_name, is_authorized=is_authorized, is_special=is_special,
                owner_id=owner_id, side_effects=side_effects, via_ai=True,
            )

        schemas = agent_run.Catalog(schemas, schemas, tool_registry.plugin_loader(is_authorized))
        run = agent_run.Run(goal, schemas, invoke, background=True, cancelled=lambda: _is_cancelled(code),
                            trace=lambda msg: _update_task(code, add_step=msg))
        schemas = run.schemas
        nudged = False
        collected_outputs: list[str] = []
        seen_note_count = 0
        final_answer: str | None = None
        wants_excel = bool(re.search(r"(?:表格|excel|xlsx|对比表|汇总表|统计表|做表|制表)", goal, re.I))
        wants_ppt = bool(re.search(r"(?:ppt|pptx|幻灯片|演示文稿)", goal, re.I))
        wants_file = wants_excel or wants_ppt
        nudged_file = False
        task_deadline = time.time() + 240.0  # 单任务总墙钟超时上限 4 分钟，防止长循环无限卡池

        for step_idx in range(1, 7):  # 最多 6 轮自主深度执行
            if _is_cancelled(code):
                return
            if run.pending:
                break
            if time.time() > task_deadline:
                _update_task(code, add_step="达到单任务执行时长上限，进入最终汇总交付")
                break
            # 裁剪过长历史工具输出，避免多轮拼接突破模型上下文窗口
            if len(messages) > 10:
                total_m_chars = sum(len(str(m.get("content") or "")) for m in messages[2:])
                if total_m_chars > 14000:
                    for old_m in messages[2:-4]:
                        if old_m.get("role") == "tool" and len(str(old_m.get("content") or "")) > 700:
                            old_m["content"] = str(old_m["content"])[:700] + "\n…（早期工具输出已压缩）"
            # 检查用户在任务运行中途是否追加了新要求（若最后一条已是 user，则合并内容防连续 user 触发 HTTP 400）
            cur = get_task(code)
            cur_notes = (cur or {}).get("notes") or []
            if len(cur_notes) > seen_note_count:
                fresh_notes = cur_notes[seen_note_count:]
                seen_note_count = len(cur_notes)
                note_txt = "\n".join(f"- {n['text']}" for n in fresh_notes)
                note_block = f"【用户中途追加要求】请结合以下补充继续完成任务：\n{note_txt}"
                if messages and messages[-1].get("role") == "user":
                    messages[-1]["content"] = f"{messages[-1]['content']}\n\n{note_block}"
                else:
                    messages.append({"role": "user", "content": note_block})

            # 进度里程碑提醒：若任务需要产出 Excel/PPT，第 4 轮起催促模型停止无限搜索、立即调用制表/做PPT工具
            if wants_file and not side_effects.get("generated_files") and step_idx >= 4 and not nudged_file:
                nudged_file = True
                need_tools = []
                if wants_excel:
                    need_tools.append("create_excel_table")
                if wants_ppt:
                    need_tools.append("create_ppt_presentation")
                nudge_txt = (
                    f"【进度里程碑提醒】你已完成前期调研，且尚未调用 {' / '.join(need_tools)} 生成真实文件。"
                    f"请停止继续搜索，立刻基于已查到的资料调用 {' / '.join(need_tools)} 生成目标文件！"
                )
                if messages and messages[-1].get("role") == "user":
                    messages[-1]["content"] = f"{messages[-1]['content']}\n\n{nudge_txt}"
                else:
                    messages.append({"role": "user", "content": nudge_txt})

            _update_task(code, add_step=f"第 {step_idx} 轮自主推理与工具决策")
            msg_obj, _ = llm_client.chat_completion_raw(
                messages,
                source="muse_task",
                model_role="main",
                max_tokens=1600,
                temperature=0.35,
                tools=schemas,
                tool_choice="auto",
            )
            if _is_cancelled(code):
                return
            tcalls = msg_obj.get("tool_calls") or []
            if not tcalls:
                raw_txt = str(msg_obj.get("content") or "").strip()
                dsml = luna_chat._extract_dsml_tool_calls(raw_txt)
                if dsml and step_idx < 6:
                    obs: list[str] = []
                    for fn_name, fn_args in dsml[:3]:
                        if _is_cancelled(code):
                            return
                        _update_task(code, add_step=f"调用工具 {fn_name}({str(fn_args)[:60]})")
                        try:
                            res_s = run.call(fn_name, fn_args)
                        except Exception as texc:
                            res_s = f"工具调用失败：{texc}"
                        trimmed = str(res_s)[:2600]
                        collected_outputs.append(f"[{fn_name}] {trimmed}")
                        obs.append(f"【工具结果：{fn_name}】\n{trimmed}")
                    messages.append({"role": "assistant", "content": "好的，继续执行下一步。"})
                    messages.append({"role": "user", "content": "\n\n".join(obs)})
                    continue
                cleaned = luna_chat._strip_leaked_tool_markup(raw_txt)
                if not nudged and run.nudge() and step_idx < 6:
                    nudged = True
                    messages.append({"role": "assistant", "content": cleaned or "需要核验。"})
                    messages.append({"role": "user", "content": run.nudge()})
                    continue
                if cleaned:
                    final_answer = cleaned
                    break
                continue

            tcalls = tcalls[:3]
            messages.append(
                {
                    "role": "assistant",
                    "content": luna_chat._strip_leaked_tool_markup(str(msg_obj.get("content") or "")),
                    "tool_calls": tcalls,
                }
            )
            for tc in tcalls:
                if _is_cancelled(code):
                    return
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "").strip()
                raw_args = fn.get("arguments")
                try:
                    fn_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    fn_args = None
                _update_task(code, add_step=f"调用工具 {fn_name}({str(fn_args)[:60]})")
                try:
                    res_s = run.call(fn_name, fn_args)
                except Exception as texc:
                    res_s = f"工具调用失败：{texc}"
                trimmed = str(res_s)[:2600]
                collected_outputs.append(f"[{fn_name}] {trimmed}")
                messages.append({"role": "tool", "tool_call_id": str(tc.get("id") or fn_name), "content": trimmed})

        if _is_cancelled(code):
            return

        # 若目标明确要求产出表格/PPT 但前面轮次还没来得及生成，单独执行一次仅开放制表/PPT 工具的收尾生成轮
        if not run.pending and wants_file and not side_effects.get("generated_files") and collected_outputs:
            file_tool_names = set()
            if wants_excel:
                file_tool_names.add("create_excel_table")
            if wants_ppt:
                file_tool_names.add("create_ppt_presentation")
            file_schemas = [s for s in schemas if (s.get("function") or {}).get("name") in file_tool_names]
            if file_schemas:
                _update_task(code, add_step="执行目标文件收尾生成")
                n_out0 = max(1, len(collected_outputs))
                per_cap0 = max(650, min(1500, 4800 // n_out0))
                synth0 = "\n\n".join(x[:per_cap0] for x in collected_outputs)[:5000]
                try:
                    msg_f, _ = llm_client.chat_completion_raw(
                        [
                            {"role": "system", "content": sys_prompt},
                            {
                                "role": "user",
                                "content": (
                                    f"任务目标：{goal}\n\n【已采集资料】\n{synth0}\n\n"
                                    f"请立刻调用 {' / '.join(sorted(file_tool_names))} 生成真实文件。"
                                ),
                            },
                        ],
                        source="muse_task",
                        model_role="main",
                        max_tokens=1800,
                        temperature=0.2,
                        tools=file_schemas,
                        tool_choice="auto",
                    )
                    for tc in (msg_f.get("tool_calls") or [])[:2]:
                        if _is_cancelled(code):
                            return
                        fn = tc.get("function") or {}
                        fn_name = str(fn.get("name") or "").strip()
                        raw_args = fn.get("arguments")
                        try:
                            fn_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                        except Exception:
                            fn_args = None
                        _update_task(code, add_step=f"调用工具 {fn_name}")
                        res_s = run.call(fn_name, fn_args)
                        collected_outputs.append(f"[{fn_name}] {str(res_s)[:800]}")
                except Exception as f_exc:
                    _log(f"task #{code} final file gen err: {f_exc}")

        if _is_cancelled(code):
            return
        final_answer = run.finish(final_answer)
        if not final_answer and not collected_outputs:
            raise RuntimeError("没有得到可核验的执行结果，请补充任务要求。")
        if not final_answer:
            _update_task(code, add_step="汇总所有轮次情报并生成最终交付报告")
            n_out = max(1, len(collected_outputs))
            per_cap = max(700, min(1800, 6000 // n_out))
            synth = "\n\n".join(x[:per_cap] for x in collected_outputs)[:6200]
            real_files = [
                (gf.name if isinstance(gf, Path) else str(gf.get("name") or ""))
                for gf in (side_effects.get("generated_files") or [])
            ]
            files_fact = "、".join(f for f in real_files if f) or "无（本次未生成本地文件，严禁声称文件已生成！）"
            raw_final, _ = llm_client.chat_completion(
                [
                    {"role": "system", "content": sys_prompt},
                    {
                        "role": "user",
                        "content": (
                            f"任务目标：{goal}\n\n"
                            f"【全部工具采集结果】\n{synth}\n\n"
                            f"【系统核验·本次真实生成的本地文件】{files_fact}\n\n"
                            f"请直接向{who}汇报清晰完整的最终结果（严格以真实文件清单为准，严禁编造未生成的文件，严禁输出任何 DSML/XML 标签）。"
                        ),
                    },
                ],
                source="muse_task",
                model_role="main",
                max_tokens=1000,
                temperature=0.35,
            )
            final_answer = run.finish(luna_chat._strip_leaked_tool_markup(raw_final or ""))
            if not final_answer:
                raise RuntimeError("汇总未返回内容，未确认任务完成。")

        # 收集产物文件并主动上传到群里
        artifacts_meta: list[dict[str, str]] = []
        gen_files = side_effects.get("generated_files") or []
        delivery_errors = []
        for gf in gen_files:
            if _is_cancelled(code):
                return
            if isinstance(gf, Path):
                p, fname = gf, gf.name
            elif isinstance(gf, dict):
                p = Path(str(gf.get("path") or ""))
                fname = str(gf.get("name") or p.name)
            else:
                continue
            if p.is_file() and p.stat().st_size:
                artifacts_meta.append({"name": fname, "path": str(p)})
                if adapter is not None and group_id:
                    try:
                        adapter.send_group_file(group_id, p, fname)
                    except Exception as exc:
                        delivery_errors.append(f"{fname} 已生成，但上传失败。")
                        _log(f"task #{code} upload file failed: {exc}")

        if _is_cancelled(code):
            return
        suffixes = {Path(a["path"]).suffix.lower() for a in artifacts_meta}
        if wants_excel and ".xlsx" not in suffixes:
            delivery_errors.append("未生成 Excel 文件。")
        if wants_ppt and ".pptx" not in suffixes:
            delivery_errors.append("未生成 PPT 文件。")
        if delivery_errors:
            final_answer = "\n".join(run.receipts + delivery_errors)
        status = "failed" if delivery_errors or run.missing() or run.errors or run.unconfirmed else "pending" if run.pending else "done"
        label = {"failed": "未全部完成", "pending": "待审批", "done": "已完成"}[status]

        _update_task(
            code,
            status=status,
            result_text=final_answer,
            add_step=f"任务{label}（生成文件 {len(artifacts_meta)} 个）",
            add_artifacts=artifacts_meta,
            approval=side_effects.get("approval_code", ""),
        )
        if adapter is not None and group_id:
            header = f"【Muse 后台任务 #{code} {label}】\n"
            max_chars = max(800, int(bot_config.load_config().get("maxChars") or 1500))
            body = (header + final_answer)[:max_chars]
            adapter.send_group_text(group_id, body, at_user=user_id or None)
    except Exception as exc:
        if _is_cancelled(code):
            return
        _log(f"background task #{code} failed: {exc}")
        prior = get_task(code) or {}
        detail = prior.get("result_text", "")
        if not detail and run is not None:
            detail = run.finish(None) or ""
        error = f"{detail}\n未全部完成：{exc}".strip()
        _update_task(code, status=prior.get("status") if prior.get("status") == "pending" else "failed",
                     result_text=error, add_step=f"执行失败：{exc}")
        if adapter is not None and group_id:
            try:
                adapter.send_group_text(
                    group_id,
                    f"【Muse 后台任务 #{code} 执行异常】\n{error[:1000]}",
                    at_user=user_id or None,
                )
            except Exception:
                pass
    finally:
        with _CANCEL_LOCK:
            _CANCEL_FLAGS.discard(code)


def submit_task(
    *,
    adapter: Any,
    event: Any,
    group_id: str,
    user_id: str,
    user_name: str,
    goal: str,
    is_authorized: bool = False,
    is_special: bool = False,
    owner_id: str = "",
    sync: bool = False,
) -> dict[str, Any]:
    clean_goal = str(goal or "").strip()[:500]
    if not clean_goal:
        raise ValueError("后台任务目标不能为空")
    now = muse_store.now_ts()
    init_steps = [{"ts": now, "text": f"已接收任务：{clean_goal[:80]}"}]
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        muse_store.begin_immediate(conn)
        code = muse_store.next_code(conn, "muse_tasks", "M")
        conn.execute(
            """
            INSERT INTO muse_tasks
                (code, group_id, user_id, user_name, goal, status, steps_json, notes_json, result_text, artifacts_json, created_ts, updated_ts)
            VALUES (?, ?, ?, ?, ?, 'queued', ?, '[]', '', '[]', ?, ?)
            """,
            (
                code,
                str(group_id or ""),
                str(user_id or ""),
                str(user_name or "群友")[:40],
                clean_goal,
                json.dumps(init_steps, ensure_ascii=False),
                now,
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM muse_tasks WHERE code=?", (code,)).fetchone()
        task = _task_row_to_dict(row)

    kwargs = dict(
        adapter=adapter,
        event=event,
        group_id=str(group_id or ""),
        user_id=str(user_id or ""),
        user_name=str(user_name or "群友"),
        goal=clean_goal,
        is_authorized=is_authorized,
        is_special=is_special,
        owner_id=owner_id,
    )
    if sync:
        _run_background_task(code, **kwargs)
        return get_task(code) or task
    _EXECUTOR.submit(_run_background_task, code, **kwargs)
    return task


# ============================================================
# 二、持续盯梢监控哨兵（Persistent Watchers）
# ============================================================

def _parse_interval_minutes(text: str, default: int = 120) -> tuple[int, str]:
    m_h = re.search(r"每隔?\s*(\d{1,2})\s*(?:小时|钟头|h)\s*(?:查|看|巡检)?(?:一次)?", text, re.I)
    if m_h:
        mins = max(15, min(1440, int(m_h.group(1)) * 60))
        cleaned = (text[: m_h.start()] + " " + text[m_h.end() :]).strip()
        return mins, re.sub(r"\s+", " ", cleaned)
    m_m = re.search(r"每隔?\s*(\d{1,3})\s*(?:分钟|分|min)\s*(?:查|看|巡检)?(?:一次)?", text, re.I)
    if m_m:
        mins = max(15, min(1440, int(m_m.group(1))))
        cleaned = (text[: m_m.start()] + " " + text[m_m.end() :]).strip()
        return mins, re.sub(r"\s+", " ", cleaned)
    return default, text


def create_watcher(
    *,
    group_id: str,
    user_id: str,
    user_name: str,
    target: str,
    label: str = "",
    watch_type: str = "auto",
    interval_min: int = 120,
    quiet_start: str = "23:00",
    quiet_end: str = "08:00",
) -> dict[str, Any]:
    raw_t = str(target or "").strip()
    if not raw_t:
        raise ValueError("盯梢目标不能为空")
    m_url = re.search(r"https?://[^\s<>\"'\]）】]+", raw_t)
    if watch_type == "auto":
        wtype = "webpage" if m_url else "search"
    else:
        wtype = "webpage" if watch_type == "webpage" else "search"
    clean_target = m_url.group(0) if (wtype == "webpage" and m_url) else raw_t[:160]
    clean_label = str(label or clean_target).strip()[:60]
    ival = max(15, min(1440, int(interval_min or 120)))
    now = muse_store.now_ts()

    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        muse_store.begin_immediate(conn)
        code = muse_store.next_code(conn, "muse_watchers", "W")
        conn.execute(
            """
            INSERT INTO muse_watchers
                (code, group_id, user_id, user_name, watch_type, target, label, interval_min, enabled, quiet_start, quiet_end, created_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                code,
                str(group_id or ""),
                str(user_id or ""),
                str(user_name or "群友")[:40],
                wtype,
                clean_target,
                clean_label,
                ival,
                str(quiet_start or "23:00")[:5],
                str(quiet_end or "08:00")[:5],
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM muse_watchers WHERE code=?", (code,)).fetchone()
        return _watcher_row_to_dict(row)


def list_watchers(*, group_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        sql = "SELECT * FROM muse_watchers WHERE 1=1"
        args: list[Any] = []
        if group_id:
            sql += " AND group_id=?"
            args.append(str(group_id))
        sql += " ORDER BY enabled DESC, id DESC LIMIT ?"
        args.append(max(1, min(100, int(limit))))
        return [_watcher_row_to_dict(r) for r in conn.execute(sql, args).fetchall()]


def get_watcher(code: str) -> dict[str, Any] | None:
    norm = str(code or "").strip().lstrip("#").upper()
    if not norm:
        return None
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        row = conn.execute("SELECT * FROM muse_watchers WHERE code=?", (norm,)).fetchone()
        return _watcher_row_to_dict(row) if row else None


def toggle_watcher(code: str, enabled: bool) -> dict[str, Any]:
    norm = str(code or "").strip().lstrip("#").upper()
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        cur = conn.execute("UPDATE muse_watchers SET enabled=? WHERE code=?", (1 if enabled else 0, norm))
        conn.commit()
        if cur.rowcount == 0:
            return {"ok": False, "message": f"未找到盯梢哨兵 #{norm}"}
        row = conn.execute("SELECT * FROM muse_watchers WHERE code=?", (norm,)).fetchone()
        return {"ok": True, "watcher": _watcher_row_to_dict(row), "message": f"已{'恢复' if enabled else '暂停'}盯梢 #{norm}"}


def delete_watcher(code: str) -> dict[str, Any]:
    norm = str(code or "").strip().lstrip("#").upper()
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        cur = conn.execute("DELETE FROM muse_watchers WHERE code=?", (norm,))
        conn.commit()
        if cur.rowcount == 0:
            return {"ok": False, "message": f"未找到盯梢哨兵 #{norm}"}
        return {"ok": True, "message": f"已删除盯梢哨兵 #{norm}"}


def _in_quiet_hours(now_dt: datetime, q_start: str, q_end: str) -> bool:
    try:
        sh, sm = [int(x) for x in str(q_start or "23:00").split(":")]
        eh, em = [int(x) for x in str(q_end or "08:00").split(":")]
        cur_m = now_dt.hour * 60 + now_dt.minute
        s_m = sh * 60 + sm
        e_m = eh * 60 + em
        if s_m == e_m:
            return False
        if s_m < e_m:
            return s_m <= cur_m < e_m
        return cur_m >= s_m or cur_m < e_m
    except Exception:
        return False


def _summarize_watch_diff(label: str, prev_snapshot: str, new_snapshot: str) -> str:
    """对比新旧基线快照，用轻量模型提炼 1~2 句真实新增变化，严禁脑补。"""
    if not llm_client.api_key() or not new_snapshot or prev_snapshot == new_snapshot:
        return ""
    try:
        raw, _ = llm_client.chat_completion(
            [
                {
                    "role": "system",
                    "content": "你是情报变化摘要助手。对比旧基线与新快照，用 1 到 2 句简洁中文说明真正新增或变化的核心信息（不超过 75 字），严禁编造快照外的信息。",
                },
                {
                    "role": "user",
                    "content": f"监控主题：{label}\n【旧基线】\n{prev_snapshot[:380]}\n【新快照】\n{new_snapshot[:420]}",
                },
            ],
            source="muse_watcher",
            model_role="fast",
            max_tokens=110,
            temperature=0.1,
        )
        cleaned = re.sub(r"\s+", " ", str(raw or "")).strip()
        return cleaned[:100] if len(cleaned) >= 4 else ""
    except Exception:
        return ""


def _extract_watch_signature(watch_type: str, content: str) -> tuple[str, str]:
    """提取去重指纹与简明快照，屏蔽动态时间/播放量抖动。"""
    text = str(content or "").strip()
    if not text:
        return "", ""
    if watch_type == "search":
        # 只取前 3 条搜索结果的 [日期 · 来源] 标题行作为核心变化指纹
        item_lines = [ln.strip() for ln in text.splitlines() if re.match(r"^[1-3]\.\s+\[", ln.strip())]
        if not item_lines:
            item_lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:4]
        sig_basis = "\n".join(item_lines)
        snapshot = "\n".join(item_lines[:3])[:420]
    else:
        clean = re.sub(r"\s+", " ", text)
        sig_basis = clean[:500]
        snapshot = clean[:420]
    digest = hashlib.sha1(sig_basis.encode("utf-8", errors="ignore")).hexdigest()[:20]
    return digest, snapshot


_WATCH_ERR_HINTS = (
    "未找到有效结果",
    "抓取失败",
    "安全策略拒绝",
    "无法打开网页",
    "网页访问失败",
    "未能提取到有效正文",
    "触发了登录或人机安全验证",
    "请提供有效的",
)


def flush_watcher_pending_alert(code: str, adapter: Any, *, now_dt: datetime | None = None) -> bool:
    """仅补发静默期积压的新动态，不重复触发联网巡检。"""
    norm = str(code or "").strip().lstrip("#").upper()
    w = get_watcher(norm)
    if not w or not w.get("pending_alert") or not w.get("group_id") or adapter is None:
        return False
    now_d = now_dt or datetime.now()
    if _in_quiet_hours(now_d, w["quiet_start"], w["quiet_end"]):
        return False
    try:
        adapter.send_group_text(w["group_id"], w["pending_alert"], at_user=w["user_id"] or None)
        with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
            conn.execute("UPDATE muse_watchers SET pending_alert='' WHERE code=?", (norm,))
            conn.commit()
        return True
    except Exception as exc:
        _log(f"watcher #{norm} flush pending failed: {exc}")
        return False


def check_watcher_now(
    code: str,
    *,
    adapter: Any = None,
    notify_on_change: bool = True,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """执行一次哨兵巡检：首次采集建基线，后续仅在指纹变化时推送新动态。"""
    norm = str(code or "").strip().lstrip("#").upper()
    with _WATCH_LOCK:
        if norm in _WATCH_RUNNING:
            return {"ok": False, "changed": False, "message": f"哨兵 #{norm} 正在巡检中"}
        _WATCH_RUNNING.add(norm)

    try:
        w = get_watcher(norm)
        if not w:
            return {"ok": False, "changed": False, "message": f"未找到哨兵 #{norm}"}

        now_d = now_dt or datetime.now()
        now_i = int(now_d.timestamp())

        # 先检查是否有静默期积压待补报的新动态
        if w.get("pending_alert") and adapter is not None and not _in_quiet_hours(now_d, w["quiet_start"], w["quiet_end"]):
            flush_watcher_pending_alert(norm, adapter, now_dt=now_d)

        if w["watch_type"] == "webpage":
            raw = web_research.fetch_webpage(w["target"], max_chars=2400)
        else:
            raw = web_research.web_search(w["target"], freshness="week", limit=5)

        if not raw or any(h in raw for h in _WATCH_ERR_HINTS):
            with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
                conn.execute("UPDATE muse_watchers SET last_check_ts=? WHERE code=?", (now_i, norm))
                conn.commit()
            return {"ok": True, "changed": False, "message": f"哨兵 #{norm} 巡检完成，暂未抓到新内容。"}

        digest, snapshot = _extract_watch_signature(w["watch_type"], raw)
        prev_digest = str(w.get("last_digest") or "")

        if not prev_digest:
            # 首次建立基线，不刷屏
            with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
                conn.execute(
                    "UPDATE muse_watchers SET last_check_ts=?, last_digest=?, last_snapshot=? WHERE code=?",
                    (now_i, digest, snapshot, norm),
                )
                conn.commit()
            return {"ok": True, "changed": False, "baseline": True, "snapshot": snapshot, "message": f"哨兵 #{norm} 已建立初始基线：\n{snapshot}"}

        if digest == prev_digest:
            with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
                conn.execute("UPDATE muse_watchers SET last_check_ts=? WHERE code=?", (now_i, norm))
                conn.commit()
            return {"ok": True, "changed": False, "snapshot": snapshot, "message": f"哨兵 #{norm} 巡检无变化（最新基线未变）。"}

        # 检测到真正的新动态！若有配置大模型，用 fastModel 提炼 1~2 句变化要点（失败则回退纯快照）
        diff_summary = _summarize_watch_diff(w["label"], str(w.get("last_snapshot") or ""), snapshot)
        body_parts = []
        if diff_summary:
            body_parts.append(f"📌 变化要点：{diff_summary}")
        body_parts.append(snapshot)
        alert_text = (
            f"【Muse 盯梢哨兵 #{norm} 发现新动态 · {w['label']}】\n"
            + "\n".join(body_parts)
            + f"\n（如需停止监控可回复「取消盯梢 #{norm}」）"
        )
        quiet = _in_quiet_hours(now_d, w["quiet_start"], w["quiet_end"])
        pushed = False
        existing_pending = str(w.get("pending_alert") or "").strip()
        pending_val = existing_pending
        if notify_on_change and adapter is not None and w.get("group_id"):
            if quiet:
                pending_val = f"{existing_pending}\n\n---\n{alert_text}"[-2000:] if existing_pending else alert_text
            else:
                try:
                    adapter.send_group_text(w["group_id"], alert_text, at_user=w["user_id"] or None)
                    pushed = True
                    pending_val = ""
                except Exception as exc:
                    _log(f"watcher #{norm} push failed: {exc}")
                    pending_val = f"{existing_pending}\n\n---\n{alert_text}"[-2000:] if existing_pending else alert_text

        with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
            conn.execute(
                """
                UPDATE muse_watchers
                SET last_check_ts=?, last_digest=?, last_snapshot=?, pending_alert=?, hit_count=hit_count+1
                WHERE code=?
                """,
                (now_i, digest, snapshot, pending_val, norm),
            )
            conn.commit()

        return {
            "ok": True,
            "changed": True,
            "pushed": pushed,
            "quietHeld": bool(pending_val),
            "snapshot": snapshot,
            "message": alert_text,
        }
    finally:
        with _WATCH_LOCK:
            _WATCH_RUNNING.discard(norm)


def run_due_watchers(adapter: Any, *, now_dt: datetime | None = None) -> int:
    """后台守护循环周期调用：并发检查到点的盯梢哨兵与静默期积压播报。"""
    now_d = now_dt or datetime.now()
    now_i = int(now_d.timestamp())
    watchers = list_watchers(limit=60)
    due_codes: list[str] = []
    flush_codes: list[str] = []
    for w in watchers:
        if not w.get("enabled"):
            continue
        due = (now_i - int(w.get("last_check_ts") or 0)) >= int(w.get("interval_min") or 120) * 60
        has_pending = bool(w.get("pending_alert")) and bool(w.get("group_id")) and not _in_quiet_hours(now_d, w["quiet_start"], w["quiet_end"])
        if due:
            due_codes.append(w["code"])
        elif has_pending:
            flush_codes.append(w["code"])

    checked = 0
    if len(due_codes) == 1:
        try:
            check_watcher_now(due_codes[0], adapter=adapter, notify_on_change=True, now_dt=now_d)
            checked = 1
        except Exception as exc:
            _log(f"watcher #{due_codes[0]} loop err: {exc}")
    elif len(due_codes) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(due_codes)), thread_name_prefix="muse-watch") as pool:
            futs = {
                pool.submit(check_watcher_now, code, adapter=adapter, notify_on_change=True, now_dt=now_d): code
                for code in due_codes
            }
            for fut, code in futs.items():
                try:
                    fut.result(timeout=60)
                    checked += 1
                except Exception as exc:
                    _log(f"watcher #{code} loop err: {exc}")

    for code in flush_codes:
        flush_watcher_pending_alert(code, adapter, now_dt=now_d)
    return checked


# ============================================================
# 二点五、Muse 每日个人早报（Morning Briefing）
# ============================================================

def build_morning_brief(
    *,
    user_id: str = "",
    group_id: str = "",
    is_special: bool = True,
    now_dt: datetime | None = None,
) -> str:
    """汇总记忆中的约定与常驻城市天气、今日提醒、待审批计划单、后台任务与盯梢最新动态。"""
    import muse_approval
    import muse_memory
    import reminders
    import tools

    now_d = now_dt or datetime.now()
    wd = "一二三四五六日"[now_d.weekday()]
    who = "哥哥" if is_special else "你"
    lines: list[str] = [f"早安，{who} ☀️ 这是 {now_d:%Y年%m月%d日}（周{wd}）的 Muse 个人简报："]

    # 1. 从记忆档案里识别常住城市并查实况天气 + 读取未完约定
    _HOME_CITY_RE = re.compile(
        r"(?:住在|常住|坐标|人在|家在|平时在|身在|位于)\s*([\u4e00-\u9fa5]{2,4}?)(?:市|区|县|[，,。.\s]|$)"
    )
    _KNOWN_CITIES_RE = re.compile(
        r"(北京|上海|广州|深圳|成都|杭州|重庆|武汉|西安|南京|苏州|天津|长沙|郑州|东莞|青岛|沈阳|宁波|昆明|无锡|合肥|厦门|福州|济南|哈尔滨|长春|大连|南充|绵阳|贵阳|南宁|石家庄|太原|南昌|海口|兰州|银川|西宁|呼和浩特|乌鲁木齐|拉萨|香港|澳门|台北)"
    )
    facts = muse_memory.list_facts(user_id=user_id, limit=15) if user_id else []
    city_found = ""
    commitments: list[str] = []
    for f in facts:
        txt = str(f.get("content") or "")
        if not city_found:
            m_hc = _HOME_CITY_RE.search(txt)
            m_kc = _KNOWN_CITIES_RE.search(txt)
            cand = (m_kc.group(1) if m_kc else "") or (m_hc.group(1) if m_hc else "") or tools.extract_city(txt)
            if cand:
                city_found = cand
        if f.get("category") == "commitment":
            commitments.append(txt)

    if city_found:
        try:
            w_line = tools.weather(city_found, tomorrow=False)
            if w_line and "没找到" not in w_line:
                lines.append(f"\n🌤️ 今日天气（{city_found}）：\n• {w_line}")
        except Exception:
            pass

    # 2. 今日待触发提醒（仅展示说话人自己的提醒，哥哥可附带看本群提醒）
    try:
        rem_items = reminders.load() if hasattr(reminders, "load") else []
        now_ts_i = int(now_d.timestamp())
        today_rems = [
            r for r in rem_items
            if isinstance(r, dict)
            and not r.get("sent")
            and now_ts_i <= int(r.get("due") or 0) <= now_ts_i + 86400
            and (
                (user_id and str(r.get("user") or "") == str(user_id))
                or (is_special and group_id and str(r.get("group") or "") == str(group_id))
            )
        ]
        if today_rems:
            lines.append("\n⏰ 未来 24 小时提醒：")
            for r in today_rems[:5]:
                lines.append(f"• {reminders.format_due(int(r['due']))} — {r.get('text')}")
    except Exception:
        pass

    # 3. 个人约定待办
    if commitments:
        lines.append("\n📝 记在小本本里的约定待办：")
        for c in commitments[:5]:
            lines.append(f"• {c}")

    # 4. 待审批计划单（仅特权/哥哥可见，避免普通群友窥探管理员审批列表）
    if is_special:
        pending_plans = muse_approval.list_plans(group_id="", status="pending", limit=5)
        if pending_plans:
            lines.append(f"\n🛡️ 待审批计划单（{len(pending_plans)} 条）：")
            for p in pending_plans:
                lines.append(f"• #{p['code']} {p['title']}")

    # 5. 活跃盯梢哨兵最新快照（按群隔离，哥哥可查看全部）
    w_scope = "" if is_special else str(group_id or "")
    watchers = [w for w in list_watchers(group_id=w_scope, limit=10) if w.get("enabled")] if (is_special or w_scope) else []
    if watchers:
        lines.append(f"\n👁️ 持续盯梢哨兵（{len(watchers)} 个巡检中）：")
        for w in watchers[:4]:
            snap = (str(w.get("last_snapshot") or "").splitlines()[:1] or ["尚未捕获基线"])[0]
            lines.append(f"• #{w['code']} {w['label']} — {snap[:65]}")

    if len(lines) == 1:
        lines.append("\n今天暂时没有待办提醒、待审批计划或活跃盯梢，可以轻松度过一天呀~")
    return "\n".join(lines)


def run_morning_brief_if_due(
    adapter: Any,
    *,
    owner_id: str = "",
    primary_group: str = "",
    now_dt: datetime | None = None,
) -> bool:
    """每日到点自动发送一次 Muse 个人早报（优先私聊哥哥，失败自动降级主群）。"""
    mc = bot_config.get_muse_config()
    if not mc.get("enabled") or not mc.get("morningBriefEnabled"):
        return False
    now_d = now_dt or datetime.now()
    today_s = now_d.strftime("%Y-%m-%d")
    target_hm = str(mc.get("morningBriefTime") or "08:30")
    try:
        th, tm = [int(x) for x in target_hm.split(":")]
    except Exception:
        th, tm = 8, 30
    cur_m = now_d.hour * 60 + now_d.minute
    tgt_m = th * 60 + tm
    if not (tgt_m <= cur_m < tgt_m + 30):
        return False

    state: dict[str, Any] = {}
    if BRIEF_STATE_PATH.exists():
        try:
            state = json.loads(BRIEF_STATE_PATH.read_text(encoding="utf-8-sig"))
        except Exception:
            state = {}
    if state.get("last_date") == today_s:
        return False
    # 若刚刚发送失败，冷却 10 分钟后再试，避免每 60 秒反复撞错误
    if (int(now_d.timestamp()) - int(state.get("last_fail_ts") or 0)) < 600:
        return False

    valid_owner = owner_id if (owner_id and not str(owner_id).startswith("YOUR_")) else ""
    valid_group = primary_group if (primary_group and not str(primary_group).startswith("YOUR_")) else ""
    use_dm = bool(valid_owner and getattr(adapter, "protocol", "") == "onebot" and mc.get("privateChatMode", "owner") != "off")
    dest = f"private:{valid_owner}" if use_dm else valid_group
    if not dest:
        return False

    text = build_morning_brief(user_id=valid_owner, group_id=valid_group, is_special=True, now_dt=now_d)
    sent_dest = ""
    try:
        adapter.send_group_text(dest, text)
        sent_dest = dest
    except Exception as exc:
        _log(f"morning brief send to {dest} failed: {exc}")
        if use_dm and valid_group:
            try:
                adapter.send_group_text(valid_group, text, at_user=valid_owner or None)
                sent_dest = valid_group
            except Exception as exc2:
                _log(f"morning brief fallback to {valid_group} failed: {exc2}")
    BRIEF_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_b = BRIEF_STATE_PATH.with_name(f"{BRIEF_STATE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    if sent_dest:
        tmp_b.write_text(json.dumps({"last_date": today_s, "dest": sent_dest}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_b.replace(BRIEF_STATE_PATH)
        _log(f"morning brief sent -> {sent_dest}")
        return True
    state["last_fail_ts"] = int(now_d.timestamp())
    tmp_b.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_b.replace(BRIEF_STATE_PATH)
    return False


# ============================================================
# 三、群内自然语言统一入口（任务 + 盯梢 + 简报）
# ============================================================

def maybe_handle_muse_command(
    adapter: Any,
    event: Any,
    text: str,
    *,
    is_authorized: bool,
    is_special: bool,
    owner_id: str = "",
) -> str | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    gid = str(getattr(event, "group_id", "") or "")
    uid = str(getattr(event, "user_id", "") or "")
    speaker = str(getattr(event, "sender_name", "") or uid)
    prefix = "哥哥，" if is_special else ""
    is_dm_owner = gid.startswith("private:") and is_special

    # 0. 立即生成 Muse 个人简报 / 今日早报
    if _BRIEF_CMD_RE.match(raw):
        return build_morning_brief(user_id=uid, group_id=gid, is_special=is_special)

    # 1. 查看后台任务进度
    if _TASK_LIST_RE.match(raw):
        tasks = list_tasks(group_id="" if is_dm_owner else gid, limit=8)
        if not tasks:
            return f"{prefix}本群最近没有后台任务记录哦。你可以对我说「后台帮我深度调研……并整理成表格/PPT」。"
        st_map = {"queued": "排队中", "running": "执行中", "done": "已完成", "failed": "失败", "pending": "待审批", "cancelled": "已取消"}
        lines = [f"{prefix}本群近期 Muse 后台任务："]
        for t in tasks:
            last_s = (t["steps"][-1]["text"] if t["steps"] else "")[:40]
            lines.append(f"• #{t['code']} [{st_map.get(t['status'], t['status'])}] {t['goal'][:32]}" + (f"（{last_s}）" if last_s else ""))
        lines.append("可发「取消任务 #M01」中止，或「给 #M01 追加：…」中途补充要求。")
        return "\n".join(lines)

    m_tc = _TASK_CANCEL_RE.match(raw)
    if m_tc:
        t_obj = get_task(m_tc.group(1))
        if not is_dm_owner and t_obj and t_obj.get("group_id") and gid and t_obj["group_id"] != gid:
            return f"{prefix}任务 #{t_obj['code']} 不属于本群，不能跨群取消哦。"
        if t_obj and not is_authorized and str(t_obj.get("user_id") or "") != uid:
            return "只能取消自己发起的后台任务，或由哥哥/管理员取消哦。"
        res = cancel_task(m_tc.group(1))
        return f"{prefix}{res['message']}"

    m_tn = _TASK_NOTE_RE.match(raw)
    if m_tn:
        t_obj = get_task(m_tn.group(1))
        if not is_dm_owner and t_obj and t_obj.get("group_id") and gid and t_obj["group_id"] != gid:
            return f"{prefix}任务 #{t_obj['code']} 不属于本群哦。"
        if t_obj and not is_authorized and str(t_obj.get("user_id") or "") != uid:
            return "只能给自己的后台任务追加要求，不能干涉别人的任务哦。"
        res = append_task_note(m_tn.group(1), m_tn.group(2))
        return f"{prefix}{res['message']}"

    # 2. 创建后台自主长任务（仅哥哥/群主/管理可用，防群内任意成员滥用多轮模型资源）
    m_bg = _BG_TASK_CMD_RE.match(raw)
    if m_bg:
        if not is_authorized:
            return "后台多步自主长任务需要消耗较多额度，目前仅对哥哥和群主/管理员开放哦。"
        goal = m_bg.group(1).strip()
        if len(goal) >= 4:
            task = submit_task(
                adapter=adapter,
                event=event,
                group_id=gid,
                user_id=uid,
                user_name=speaker,
                goal=goal,
                is_authorized=is_authorized,
                is_special=is_special,
                owner_id=owner_id,
            )
            return (
                f"{prefix}好呀，已立项后台任务 **#{task['code']}**：「{goal[:50]}」。\n"
                f"你先正常聊，不会卡着你；我在后台一步步查好/做好后主动发给你（随时可说「任务进度」查看或「取消任务 #{task['code']}」）。"
            )

    # 3. 持续盯梢哨兵管理
    if _WATCH_LIST_RE.match(raw):
        ws = list_watchers(group_id="" if is_dm_owner else gid, limit=12)
        if not ws:
            return f"{prefix}目前没有开启持续盯梢哨兵。你可以直接说「帮我盯着阴阳师新式神官宣，有新消息立刻报我」。"
        lines = [f"{prefix}{'全部' if is_dm_owner else '本群的'}持续盯梢哨兵（共 {len(ws)} 个）："]
        for w in ws:
            st = "巡检中" if w["enabled"] else "已暂停"
            lines.append(f"• #{w['code']} [{st} · 每{w['interval_min']}分钟] {w['label']}（已命中新动态 {w['hit_count']} 次）")
        lines.append("可发「立即巡检 #W01」「暂停盯梢 #W01」「取消盯梢 #W01」。")
        return "\n".join(lines)

    m_wd = _WATCH_DEL_RE.match(raw)
    if m_wd:
        w_obj = get_watcher(m_wd.group(1))
        if not is_dm_owner and w_obj and w_obj.get("group_id") and gid and w_obj["group_id"] != gid:
            return f"{prefix}哨兵 #{w_obj['code']} 不属于本群哦。"
        if w_obj and not is_authorized and str(w_obj.get("user_id") or "") != uid:
            return "只能删除自己创建的盯梢哨兵，或由哥哥/管理员删除哦。"
        return f"{prefix}{delete_watcher(m_wd.group(1))['message']}"

    m_wp = _WATCH_PAUSE_RE.match(raw)
    if m_wp:
        w_obj = get_watcher(m_wp.group(1))
        if not is_dm_owner and w_obj and w_obj.get("group_id") and gid and w_obj["group_id"] != gid:
            return f"{prefix}哨兵 #{w_obj['code']} 不属于本群哦。"
        if w_obj and not is_authorized and str(w_obj.get("user_id") or "") != uid:
            return "只能暂停自己创建的盯梢哨兵，或由哥哥/管理员操作哦。"
        return f"{prefix}{toggle_watcher(m_wp.group(1), False)['message']}"

    m_wr = _WATCH_RESUME_RE.match(raw)
    if m_wr:
        w_obj = get_watcher(m_wr.group(1))
        if not is_dm_owner and w_obj and w_obj.get("group_id") and gid and w_obj["group_id"] != gid:
            return f"{prefix}哨兵 #{w_obj['code']} 不属于本群哦。"
        if w_obj and not is_authorized and str(w_obj.get("user_id") or "") != uid:
            return "只能恢复自己创建的盯梢哨兵，或由哥哥/管理员操作哦。"
        return f"{prefix}{toggle_watcher(m_wr.group(1), True)['message']}"

    m_wc = _WATCH_CHECK_RE.match(raw)
    if m_wc:
        if not is_authorized:
            return "只有哥哥和群主/管理员可以手动触发哨兵巡检哦。"
        w_obj = get_watcher(m_wc.group(1))
        if not is_dm_owner and w_obj and w_obj.get("group_id") and gid and w_obj["group_id"] != gid:
            return f"{prefix}哨兵 #{w_obj['code']} 不属于本群哦。"
        res = check_watcher_now(m_wc.group(1), adapter=None, notify_on_change=False)
        return f"{prefix}{res['message']}"

    m_watch = _WATCH_CREATE_RE.match(raw)
    if m_watch:
        if not is_authorized:
            return "持续盯梢哨兵会长期后台定时巡检，目前仅对哥哥和群主/管理员开放哦。"
        body = m_watch.group(1).strip()
        # 剔除口语尾巴（如「，有新消息立刻报我」「一有更新告诉我」）
        body = re.sub(r"[，,。]?(?:有|一有|一旦有)(?:新消息|新动态|更新|变动|降价|官宣).*$", "", body).strip()
        ival, clean_target = _parse_interval_minutes(body, default=120)
        if len(clean_target) >= 2:
            mcfg = bot_config.get_muse_config()
            q_start = str(mcfg.get("watcherQuietStart") or "23:00")
            q_end = str(mcfg.get("watcherQuietEnd") or "08:00")
            w = create_watcher(
                group_id=gid,
                user_id=uid,
                user_name=speaker,
                target=clean_target,
                label=clean_target[:48],
                interval_min=ival,
                quiet_start=q_start,
                quiet_end=q_end,
            )
            # 后台异步建好初始基线，不阻塞回复
            _EXECUTOR.submit(check_watcher_now, w["code"], adapter=None, notify_on_change=False)
            kind = "网页变更" if w["watch_type"] == "webpage" else "实时资讯"
            return (
                f"{prefix}嗯，我已经派出盯梢哨兵 **#{w['code']}**（{kind} · 每 {w['interval_min']} 分钟巡检一次）：「{w['label']}」。\n"
                f"一发现有真正的新动态我就会主动在群里叫你（夜间 {q_start}–{q_end} 自动静默，早起统一播报；发「取消盯梢 #{w['code']}」可随时撤回）。"
            )

    return None
