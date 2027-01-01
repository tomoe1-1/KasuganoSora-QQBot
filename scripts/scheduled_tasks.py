"""持久化周期性定时群管任务（如「每周天，清理0级号」「每天早上9点提醒打卡」）。"""

from __future__ import annotations

import json
import calendar
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.base import BotAdapter, MessageEvent

ROOT = Path(__file__).resolve().parent.parent
TASKS_PATH = ROOT / "logs" / "scheduled-tasks.json"
_LOCK = threading.Lock()

WEEKDAY_MAP = {
    "一": 0, "1": 0,
    "二": 1, "2": 1,
    "三": 2, "3": 2,
    "四": 3, "4": 3,
    "五": 4, "5": 4,
    "六": 5, "6": 5,
    "日": 6, "天": 6, "7": 6,
}
WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_CN_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _parse_int_cn(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s in _CN_NUM:
        return _CN_NUM[s]
    if len(s) == 2 and s[0] == "十" and s[1] in _CN_NUM:
        return 10 + _CN_NUM[s[1]]
    if len(s) == 2 and s[1] == "十" and s[0] in _CN_NUM:
        return _CN_NUM[s[0]] * 10
    if len(s) == 3 and s[1] == "十" and s[0] in _CN_NUM and s[2] in _CN_NUM:
        return _CN_NUM[s[0]] * 10 + _CN_NUM[s[2]]
    return None


def load_tasks() -> list[dict[str, Any]]:
    if not TASKS_PATH.exists():
        return []
    try:
        data = json.loads(TASKS_PATH.read_text(encoding="utf-8-sig"))
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def save_tasks(tasks: list[dict[str, Any]]) -> None:
    TASKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = TASKS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(TASKS_PATH)
    if json.loads(TASKS_PATH.read_text(encoding="utf-8-sig")) != tasks:
        raise OSError("定时任务写入未通过核验")


def _parse_time_of_day(text: str, default_hour: int = 21, default_minute: int = 0) -> tuple[int, int]:
    # 1. 明确 HH:MM 格式（如 20:30 / 09:00）
    m_hm = re.search(r"(\d{1,2})\s*[:：]\s*(\d{2})", text)
    if m_hm:
        h, mn = int(m_hm.group(1)), int(m_hm.group(2))
        if 0 <= h <= 23 and 0 <= mn <= 59:
            return h, mn
    # 2. 中文时刻（如 晚上8点半 / 早上9点 / 下午3点15分 / 8点零五分）
    m_cn = re.search(
        r"(早上|早晨|上午|中午|下午|傍晚|晚上|夜里|凌晨)?\s*([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*(?:点|时)(?:\s*(半|[0-9]{1,2}|[零〇一二三四五六七八九十]{1,3})\s*分?)?",
        text,
    )
    if m_cn:
        period = m_cn.group(1) or ""
        h = _parse_int_cn(m_cn.group(2))
        if h is not None:
            mn = 0
            if m_cn.group(3) == "半":
                mn = 30
            elif m_cn.group(3):
                raw_mn = m_cn.group(3).lstrip("零〇") or "0"
                mn = _parse_int_cn(raw_mn) or 0
            if period in ("晚上", "夜里", "凌晨") and h == 12:
                h = 0
            elif period in ("下午", "傍晚", "晚上", "夜里") and 1 <= h <= 11:
                h += 12
            elif period == "中午" and 1 <= h <= 5:
                h += 12
            if 0 <= h <= 23 and 0 <= mn <= 59:
                return h, mn
    if "早上" in text or "上午" in text:
        return 9, 0
    if "中午" in text:
        return 12, 0
    if "下午" in text:
        return 15, 0
    return default_hour, default_minute


def _parse_schedule(text: str) -> dict[str, Any] | None:
    """解析周期频率（每月 / 每周X / 每周末 / 每天）与时刻。"""
    monthly = re.search(r"每(?:个)?月\s*(?:的)?\s*(末|底|最后一天|初(?![一二三四五六七八九十])|[0-9零一二两三四五六七八九十]+\s*[日号])", text)
    if monthly:
        token = monthly[1]
        if re.match(r"\s*(?:、|和|及|到|至)\s*[0-9一二三四五六七八九十]", text[monthly.end():]):
            return None
        if token in ("末", "底", "最后一天"):
            day = 0
        else:
            day = 1 if token == "初" else _parse_int_cn(token[:-1])
            if day is None or not 1 <= day <= 31:
                return None
        h, mn = _parse_time_of_day(text[:monthly.start()] + " " + text[monthly.end():])
        return {"freq": "monthly", "monthday": day, "hour": h, "minute": mn}
    m_week = re.search(r"每(?:个)?(?:周|星期|礼拜)\s*([一二三四五六日天1-7])", text)
    if m_week:
        wd = WEEKDAY_MAP.get(m_week.group(1))
        if wd is not None:
            h, mn = _parse_time_of_day(text, default_hour=21, default_minute=0)
            return {"freq": "weekly", "weekdays": [wd], "hour": h, "minute": mn}
    if re.search(r"每(?:个)?周末", text):
        h, mn = _parse_time_of_day(text, default_hour=21, default_minute=0)
        return {"freq": "weekly", "weekdays": [5, 6], "hour": h, "minute": mn}
    if re.search(r"每[天日]", text):
        h, mn = _parse_time_of_day(text, default_hour=21, default_minute=0)
        return {"freq": "daily", "weekdays": [], "hour": h, "minute": mn}
    return None


def _schedule_label(task: dict[str, Any]) -> str:
    hm = f"{int(task.get('hour', 21)):02d}:{int(task.get('minute', 0)):02d}"
    if task.get("freq") == "daily":
        return f"每天 {hm}"
    if task.get("freq") == "monthly":
        day = task.get("monthday")
        return ("每月最后一天" if day == 0 else f"每月{day}日") + f" {hm}"
    wds = task.get("weekdays") or [6]
    names = "、".join(WEEKDAY_CN[int(w) % 7] for w in wds)
    return f"每{names} {hm}"


def _task_desc(task: dict[str, Any]) -> str:
    kind = task.get("action")
    params = task.get("params") or {}
    if kind == "cleanup":
        parts = []
        if params.get("exact_level") is not None:
            parts.append(f"LV{params['exact_level']}成员")
        elif params.get("max_level") is not None:
            parts.append(f"LV{params['max_level']}及以下成员")
        if params.get("min_days") is not None:
            parts.append(f"{params['min_days']}天未发言")
        cond = "且".join(parts) or "低活跃成员"
        return f"自动清理「{cond}」（保护群主/管理/24小时内新人）"
    if kind == "level_report":
        return "自动汇报本群成员等级分布"
    if kind == "announce":
        return f"定时播报「{str(params.get('text') or '')[:40]}」"
    return str(kind)


def format_task_list(group_id: str, is_special: bool = False) -> str:
    prefix = "哥哥，" if is_special else ""
    with _LOCK:
        tasks = [t for t in load_tasks() if str(t.get("group_id")) == str(group_id)]
    if not tasks:
        return f"{prefix}本群当前还没有周期定时任务哦。\n例：发「@穹 每周天，清理0级号」或「@穹 每天晚上8点提醒大家打道馆」即可创建。"
    lines = [f"{prefix}本群当前有 {len(tasks)} 个周期定时任务："]
    for t in tasks:
        last = t.get("last_run_date") or "尚未执行"
        if t.get("paused"):
            last += "，已暂停"
        lines.append(f"• #{t['id']} [{_schedule_label(t)}] {_task_desc(t)}（上次：{last}）")
    lines.append("发「@穹 取消定时任务 编号」可随时删除。")
    return "\n".join(lines)


def change_schedule(gid: str, args: dict, *, requester="", speaker="",
                    approve=False, expected=None) -> str | dict:
    """原地更新排程。审批时复核原任务，避免套用到已更换的编号。"""
    action = args.get("action")
    tid = args.get("task_id")
    if type(tid) is not int or tid < 1:
        return "请先查看定时任务，再指定任务编号。"
    with _LOCK:
        tasks = load_tasks()
        task = next((t for t in tasks if str(t.get("group_id")) == str(gid) and t.get("id") == tid), None)
        if not task:
            return f"未找到编号 #{tid} 的定时任务。"
        if expected is not None and task != expected:
            return "任务已变化，原计划未执行，请重新确认。"
        new = dict(task)
        if action in ("pause", "resume"):
            new["paused"] = action == "pause"
            verb = "暂停" if action == "pause" else "恢复"
        elif action == "reschedule":
            verb = "调整"
            freq = args.get("freq", task["freq"])
            if freq not in ("daily", "weekly", "monthly"):
                return "请指定每天、每周或每月。"
            if not any(k in args for k in ("freq", "monthday", "weekday", "hour", "minute")):
                return "请指定新的执行时间或周期。"
            if ("monthday" in args and freq != "monthly") or ("weekday" in args and freq != "weekly"):
                return "周期与日期不匹配，请重新指定。"
            new["freq"] = freq
            new["weekdays"] = []
            new.pop("monthday", None)
            if freq == "monthly":
                day = args.get("monthday", task.get("monthday"))
                if not valid_monthday(day):
                    return "请指定每月几号，0 代表月底。"
                new["monthday"] = day
            if freq == "weekly":
                days = [args["weekday"]] if "weekday" in args else task.get("weekdays")
                if not days or not all(type(day) is int and 0 <= day <= 6 for day in days):
                    return "请指定每周星期几。"
                new["weekdays"] = days
            for field, maximum in (("hour", 23), ("minute", 59)):
                value = args.get(field, task.get(field))
                if type(value) is not int or not 0 <= value <= maximum:
                    return "执行时间无效，请使用 00:00 到 23:59。"
                new[field] = value
        else:
            return "不支持该排程操作。"
        label = f"{verb}定时任务 #{tid}（{_schedule_label(new)}，{_task_desc(new)}）"
        if approve and action != "pause" and task["action"] in ("cleanup", "announce") and new != task:
            import muse_approval
            plan = muse_approval.create_plan(group_id=gid, requester_id=requester, requester_name=speaker,
                action_type="change_schedule", title=f"{verb}定时任务 #{tid}", summary=label,
                payload={"args": args, "expected": task})
            return plan
        if new != task:
            task.update(new)
            save_tasks(tasks)
        return "已" + label + ("，仍处于暂停状态。" if action == "reschedule" and new.get("paused") else "。")


def maybe_handle_schedule_command(
    adapter: BotAdapter,
    event: MessageEvent,
    text: str,
    *,
    is_authorized: bool,
    is_special: bool,
    owner_id: str = "",
) -> str | None:
    """解析并管理周期性定时群管任务；未命中返回 None。"""
    raw = (text or "").strip()
    if not raw:
        return None
    gid = event.group_id
    prefix = "哥哥，" if is_special else ""

    toggle = re.fullmatch(r"(暂停|恢复)(?:周期|定时)任务\s*#?(\d+)[。！!]?", raw)
    if toggle:
        if not is_authorized:
            return "只有群主或特权用户可以修改定时任务。"
        change = {"action": "pause" if toggle[1] == "暂停" else "resume", "task_id": int(toggle[2])}
        result = change_schedule(gid, change, requester=event.user_id, speaker=event.sender_name, approve=True)
        if isinstance(result, dict):
            import muse_approval
            return muse_approval.format_plan_card(result, is_special=is_special)
        return result
    edit = re.fullmatch(r"(?:把|将)?(?:定时|周期)任务\s*#?(\d+)\s*(?:改为|改到|改成|调整为|调整到)\s*(.+)", raw)
    if edit:
        if not is_authorized:
            return "只有群主或特权用户可以修改定时任务。"
        schedule_text = edit[2].strip("。！! ")
        match = re.fullmatch(
            r"(?:(每(?:个)?月(?:底|末|最后一天|\d{1,2}[号日])|每周[一二三四五六日天1-7]|每天)\s*)?"
            r"(?:(?:([01]?\d|2[0-3])[:：]([0-5]\d))|((?:早上|上午|中午|下午|晚上)?(?:[01]?\d|2[0-3])点(?:半|[0-5]?\d分)?))?",
            schedule_text,
        )
        if not match:
            return None
        args = {"action": "reschedule", "task_id": int(edit[1])}
        if match[1]:
            sched = _parse_schedule(match[1])
            if not sched:
                return "请检查新的周期日期。"
            args["freq"] = sched["freq"]
            if args["freq"] == "monthly":
                args["monthday"] = sched["monthday"]
            if args["freq"] == "weekly":
                args["weekday"] = sched["weekdays"][0]
        if match[2] or match[4]:
            args["hour"], args["minute"] = _parse_time_of_day(schedule_text)
        result = change_schedule(gid, args, requester=event.user_id, speaker=event.sender_name, approve=True)
        if isinstance(result, dict):
            import muse_approval
            return muse_approval.format_plan_card(result, is_special=is_special)
        return result
    if re.search(r"(?:定时|周期)任务\s*#?\d+.*(?:改|调)|(?:修改|调整|改动).*(?:定时|周期)任务", raw):
        return None

    # 1. 查看定时任务列表（必须包含「定时/周期」，避免拦截「查看游戏任务」等普通聊）
    if re.match(r"^(?:查看|看看|列出|显示)?(?:周期|定时)任务(?:列表)?[？?吗呢吧!！。.]*$", raw) or raw in (
        "定时任务",
        "周期任务",
        "查看定时任务",
        "定时任务列表",
        "有哪些定时任务",
    ):
        return format_task_list(gid, is_special)

    # 2. 取消 / 删除定时任务
    if re.search(r"^(?:取消|删除|移除|关闭|停止|清空).*(?:定时任务|周期任务|清理任务)", raw):
        if not is_authorized:
            return "只有哥哥和群主才能修改定时群管任务哦。"
        if "清空" in raw or "全部" in raw:
            with _LOCK:
                all_t = load_tasks()
                kept = [t for t in all_t if str(t.get("group_id")) != str(gid)]
                removed = len(all_t) - len(kept)
                save_tasks(kept)
            return f"{prefix}已经清空本群的 {removed} 个定时任务啦。"
        m_id = re.search(r"#?\s*(\d+)", raw)
        with _LOCK:
            all_t = load_tasks()
            if m_id:
                tid = int(m_id.group(1))
                kept = [t for t in all_t if not (str(t.get("group_id")) == str(gid) and int(t.get("id", -1)) == tid)]
                if len(kept) == len(all_t):
                    return f"{prefix}没找到编号 #{tid} 的定时任务呢，发「@穹 查看定时任务」确认一下编号吧。"
                save_tasks(kept)
                return f"{prefix}已经取消定时任务 #{tid} 啦。"
            # 未指定编号且本群仅有一条定时任务时直接取消
            mine = [t for t in all_t if str(t.get("group_id")) == str(gid)]
            if len(mine) == 1:
                tid = int(mine[0]["id"])
                kept = [t for t in all_t if not (str(t.get("group_id")) == str(gid) and int(t.get("id", -1)) == tid)]
                save_tasks(kept)
                return f"{prefix}已经取消定时任务 #{tid}（{_task_desc(mine[0])}）啦。"
            if not mine:
                return f"{prefix}本群现在没有定时任务哦。"
            return f"{prefix}本群有 {len(mine)} 个定时任务，请带编号取消（例如「@穹 取消定时任务 {mine[0]['id']}」）。"

    # 3. 创建周期定时任务（必须包含「每月X号 / 每周X / 每周末 / 每天」）
    sched = _parse_schedule(raw)
    if not sched:
        if re.search(r"每(?:个)?月", raw) and re.search("提醒|推送|清理|定时|公告", raw):
            return "请指定每月几号（1～31）或月底，例如「每月15号晚上8点提醒大家签到」。"
        return None

    # 3a. 周期清理成员任务（如「每周天，清理0级号」「每周六晚上10点清理1级以下且30天没发言的人」）
    if re.search(r"(?:清理|清退|踢掉|踢出|清掉)", raw) and re.search(r"(?:级|lv|LV|天|潜水|没发言|未发言|不说话)", raw):
        if not is_authorized:
            return "只有哥哥和群主才能设置定时清理任务哦。"
        exact_lv: int | None = None
        max_lv: int | None = None
        min_days: int | None = None

        m_lv = re.search(
            r"(?:(?:lv|LV)\s*([0-9]+)(?:\s*级)?|(?:lv|LV)?\s*([0-9]+|[零〇一二两三四五六七八九十]+)\s*级)(?:号|成员)?\s*(及以下|以下|以内)?",
            raw,
        )
        if m_lv:
            v = _parse_int_cn(m_lv.group(1) or m_lv.group(2))
            if v is not None:
                if m_lv.group(3):
                    max_lv = v
                else:
                    exact_lv = v
        m_days = re.search(r"(?<!最后)([0-9]+|[零〇一二两三四五六七八九十]+)\s*天(?:没发言|未发言|没说话|不说话|潜水|以上)?", raw)
        if m_days:
            d = _parse_int_cn(m_days.group(1))
            if d is not None:
                min_days = max(1, d)
        elif "潜水" in raw or "没发言" in raw or "未发言" in raw:
            min_days = 30

        if exact_lv is None and max_lv is None and min_days is None:
            return None

        task = _add_task(
            group_id=gid,
            creator_id=event.user_id,
            sched=sched,
            action="cleanup",
            params={
                "exact_level": exact_lv,
                "max_level": max_lv,
                "min_days": min_days,
                "protect_new_hours": 24,
            },
        )
        return (
            f"记住啦{prefix}已创建周期任务 #{task['id']}：\n"
            f"• 执行时间：{_schedule_label(task)}\n"
            f"• 执行内容：{_task_desc(task)}\n"
            f"到点穹会自动执行并在群里向你汇报，发「@穹 查看定时任务」可随时查看或取消哦。"
        )

    # 3b. 周期汇报群成员等级
    if re.search(r"(?:查群成员|群成员等级|等级分布|统计群成员|汇报等级)", raw):
        if not is_authorized:
            return "只有哥哥和群主才能设置定时汇报任务哦。"
        task = _add_task(
            group_id=gid,
            creator_id=event.user_id,
            sched=sched,
            action="level_report",
            params={},
        )
        return (
            f"记住啦{prefix}已创建周期任务 #{task['id']}：\n"
            f"• 执行时间：{_schedule_label(task)}\n"
            f"• 执行内容：{_task_desc(task)}"
        )

    # 3c. 周期群公告 / 群提醒（如「每周五晚上8点提醒大家打道馆」「每天早上9点发通知签到」；疑问句不创建）
    if not re.search(r"(?:几点|什么时间|啥时候|来着|[?？]$)", raw):
        m_ann = re.search(r"(?:提醒大家|提醒群里|群里提醒|发通知|发公告|提醒全员|提醒|推送给大家|推送到群里|推送)\s*[：:，,]?\s*(.+)$", raw)
        if m_ann and len(m_ann.group(1).strip()) >= 2:
            if not is_authorized:
                return "只有哥哥和群主才能设置周期群提醒哦。"
            body = m_ann.group(1).strip()[:160]
            task = _add_task(
                group_id=gid,
                creator_id=event.user_id,
                sched=sched,
                action="announce",
                params={"text": body},
            )
            return (
                f"记住啦{prefix}已创建周期任务 #{task['id']}：\n"
                f"• 执行时间：{_schedule_label(task)}\n"
                f"• 执行内容：{_task_desc(task)}"
            )

    return None


def valid_monthday(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 31


def _add_task(
    *,
    group_id: str,
    creator_id: str,
    sched: dict[str, Any],
    action: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    if sched.get("freq") == "monthly" and not valid_monthday(sched.get("monthday")):
        raise ValueError("每月日期应为1～31，0代表月底")
    if action == "cleanup":
        p = params if isinstance(params, dict) else {}
        if p.get("exact_level") is None and p.get("max_level") is None and p.get("min_days") is None:
            raise ValueError("定时清理任务至少需要设置一个筛选条件（指定等级、最高等级或未发言天数），禁止无条件全员清理。")
    with _LOCK:
        tasks = load_tasks()
        if TASKS_PATH.exists() and json.loads(TASKS_PATH.read_text(encoding="utf-8-sig")) != tasks:
            raise ValueError("定时任务文件异常，已保留原文件。")
        for existing in tasks:
            if (existing.get("group_id") == str(group_id) and not existing.get("paused") and existing.get("action") == action
                    and existing.get("params") == params and existing.get("freq") == sched["freq"]
                    and existing.get("weekdays", []) == list(sched.get("weekdays") or [])
                    and existing.get("monthday") == sched.get("monthday")
                    and existing.get("hour") == sched["hour"] and existing.get("minute") == sched["minute"]):
                return existing
        next_id = max((int(t.get("id") or 0) for t in tasks), default=0) + 1
        task = {
            "id": next_id,
            "group_id": str(group_id),
            "creator_id": str(creator_id),
            "freq": sched["freq"],
            **({"monthday": sched["monthday"]} if sched["freq"] == "monthly" else {}),
            "weekdays": list(sched.get("weekdays") or []),
            "hour": int(sched["hour"]),
            "minute": int(sched["minute"]),
            "action": action,
            "params": params,
            "created_at": int(time.time()),
            "last_run_date": "",
        }
        tasks.append(task)
        save_tasks(tasks)
        return task


def _is_due(task: dict[str, Any], now: datetime) -> bool:
    today = now.strftime("%Y-%m-%d")
    if task.get("paused") or task.get("last_run_date") == today:
        return False
    if task.get("freq") == "monthly":
        day = task.get("monthday")
        if not valid_monthday(day) or now.day != (day or calendar.monthrange(now.year, now.month)[1]):
            return False
    elif task.get("freq") not in ("daily", "weekly"):
        return False
    if task.get("freq") == "weekly":
        wds = [int(w) for w in (task.get("weekdays") or [])]
        if now.weekday() not in wds:
            return False
    target_min = int(task.get("hour", 21)) * 60 + int(task.get("minute", 0))
    cur_min = now.hour * 60 + now.minute
    # 在计划时刻后 0~15 分钟窗口内触发，避免跨天补跑误触发
    return target_min <= cur_min <= target_min + 15


def run_due_tasks(adapter: BotAdapter, owner_id: str = "", now: datetime | None = None) -> int:
    """检查并执行所有到点的周期性群管任务。"""
    import group_admin

    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    with _LOCK:
        tasks = load_tasks()
    if not tasks:
        return 0

    executed = 0
    ran_ids: set[int] = set()
    for task in tasks:
        if not _is_due(task, now):
            continue
        gid = str(task.get("group_id") or "").strip()
        if not gid:
            continue
        kind = task.get("action")
        params = task.get("params") or {}
        try:
            if kind == "cleanup":
                exact_lv = params.get("exact_level")
                max_lv = params.get("max_level")
                min_days = params.get("min_days")
                if exact_lv is None and max_lv is None and min_days is None:
                    print(f"[scheduled] ABORT 无条件清理任务 #{task['id']}，防止误踢全群成员！", flush=True)
                    ran_ids.add(int(task.get("id") or 0))
                    continue
                members = adapter.get_group_member_list(gid, no_cache=True)
                now_ts = now.timestamp()
                protect_sec = int(params.get("protect_new_hours") or 24) * 3600
                bot_id = str(getattr(adapter, "self_id", "") or "")
                targets = []
                for m in members:
                    if group_admin._is_protected(m, bot_id, owner_id):
                        continue
                    join_ts = int(m.get("join_time") or 0)
                    if join_ts > 0 and (now_ts - join_ts) < protect_sec:
                        continue
                    lv = group_admin._member_level(m)
                    days = group_admin._days_inactive(m, now_ts)
                    if exact_lv is not None and lv != int(exact_lv):
                        continue
                    if max_lv is not None and lv > int(max_lv):
                        continue
                    if min_days is not None and days < int(min_days):
                        continue
                    targets.append(m)
                ok = 0
                fail = 0
                for idx, m in enumerate(targets):
                    try:
                        adapter.kick_member(gid, str(m.get("user_id")), reject_add_request=False)
                        ok += 1
                    except Exception:
                        fail += 1
                    if idx + 1 < len(targets):
                        time.sleep(0.4)
                report = (
                    f"哥哥，定时任务 #{task['id']}（{_task_desc(task)}）执行完成啦：\n"
                    f"• 本次移出 {ok} 人"
                    + (f"，失败 {fail} 人" if fail else "")
                    + "（已自动保护群主、管理员、机器人及 24 小时内新入群成员）。"
                )
                adapter.send_group_text(gid, report)
            elif kind == "level_report":
                members = adapter.get_group_member_list(gid, no_cache=True)
                report = group_admin._query_overview(members, is_special=True)
                adapter.send_group_text(gid, f"【定时任务 #{task['id']} 汇报】\n{report}")
            elif kind == "announce":
                body = str(params.get("text") or "").strip()
                if body:
                    adapter.send_group_text(gid, f"⏰ 定时提醒：{body}")
            ran_ids.add(int(task.get("id") or 0))
            executed += 1
            print(f"[scheduled] 已执行周期任务 #{task['id']} group={gid} action={kind}", flush=True)
        except Exception as exc:
            print(f"[scheduled] 执行周期任务 #{task['id']} 失败: {exc}", flush=True)

    if ran_ids:
        with _LOCK:
            latest = load_tasks()
            for item in latest:
                if int(item.get("id") or -1) in ran_ids:
                    item["last_run_date"] = today
            save_tasks(latest)
    return executed
