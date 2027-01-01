"""OneBot v11 群成员等级查询与安全群管操作模块。

支持：
- 群成员等级总览与指定等级人数/名单查询（如「群里1级号有多少」「查群成员等级」「查 @某人 等级」）
- 潜水 / 长期未发言成员查询（如「30天没发言的人」「查潜水」）
- 禁言 / 解除禁言 / 全员禁言 / 改群名片 / 单人踢出（仅限特权「哥哥」或群主）
- 按等级/未发言天数批量清理成员（强制两步确认 + 自动保护群主、管理员、机器人）
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.base import BotAdapter, GroupJoinRequestEvent, MessageEvent, NotSupportedError

ROOT = Path(__file__).resolve().parent.parent
ADMIN_CFG_PATH = ROOT / "logs" / "group-admin-config.json"

_LOCK = threading.Lock()
_PENDING_CLEANUPS: dict[tuple[str, str], dict[str, Any]] = {}
_LIVE_JOIN_REQUESTS: dict[str, list[dict[str, Any]]] = {}
PENDING_TTL_SECONDS = 120

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _parse_int_cn(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s in _CN_DIGITS:
        return _CN_DIGITS[s]
    if len(s) == 2 and s[0] == "十" and s[1] in _CN_DIGITS:
        return 10 + _CN_DIGITS[s[1]]
    if len(s) == 2 and s[1] == "十" and s[0] in _CN_DIGITS:
        return _CN_DIGITS[s[0]] * 10
    if len(s) == 3 and s[1] == "十" and s[0] in _CN_DIGITS and s[2] in _CN_DIGITS:
        return _CN_DIGITS[s[0]] * 10 + _CN_DIGITS[s[2]]
    return None


def _member_level(m: dict[str, Any]) -> int:
    raw = str(m.get("level") or "0").strip()
    m_num = re.search(r"\d+", raw)
    return int(m_num.group(0)) if m_num else 0


def _member_name(m: dict[str, Any]) -> str:
    return str(m.get("card") or m.get("nickname") or m.get("user_id") or "群友").strip()[:20]


def _member_role_cn(role: str) -> str:
    return {"owner": "群主", "admin": "管理员"}.get(str(role or "").lower(), "成员")


def _days_inactive(m: dict[str, Any], now_ts: float) -> int:
    last_ts = int(m.get("last_sent_time") or 0)
    join_ts = int(m.get("join_time") or 0)
    ref = last_ts if last_ts > 0 else join_ts
    if ref <= 0:
        return 0
    return max(0, int((now_ts - ref) // 86400))


def _is_protected(m: dict[str, Any], bot_id: str, owner_id: str) -> bool:
    uid = str(m.get("user_id") or "").strip()
    role = str(m.get("role") or "").lower()
    if role in ("owner", "admin"):
        return True
    if bot_id and uid == str(bot_id):
        return True
    if owner_id and uid == str(owner_id):
        return True
    return False


def _extract_target_uid(event: MessageEvent, text: str) -> str:
    for m in event.mentions:
        if not m.is_bot and m.user_id:
            return str(m.user_id)
    # 先剔除 URL 再提取 5~13 位 QQ 号，避免把网址日期/ID 误判为 QQ 号，同时兼容中文紧贴数字（如「同意加群12345678」）
    cleaned = re.sub(r"https?://\S+", " ", text or "", flags=re.I)
    for num in re.findall(r"(?<!\d)(\d{5,13})(?!\d)", cleaned):
        if num != event.bot_id:
            return num
    return ""


def parse_duration_minutes(text: str, default: int = 10) -> int:
    m = re.search(r"(\d+)\s*(秒|秒钟|分|分钟|小时|时|天|日)", text or "")
    if m:
        val = int(m.group(1))
        unit = m.group(2)
        if unit in ("秒", "秒钟"):
            return max(1, (val + 59) // 60)
        if unit in ("分", "分钟"):
            return max(1, min(43200, val))
        if unit in ("小时", "时"):
            return max(1, min(43200, val * 60))
        if unit in ("天", "日"):
            return max(1, min(43200, val * 1440))
    # 末尾裸数字（如「禁言 @某人 30」，避开 5 位以上 QQ 号）
    nums = [int(x) for x in re.findall(r"\b(\d{1,4})\b", text or "")]
    if nums:
        return max(1, min(43200, nums[-1]))
    return default


def _format_member_brief(m: dict[str, Any], now_ts: float, show_qq: bool = True) -> str:
    lv = _member_level(m)
    name = _member_name(m)
    days = _days_inactive(m, now_ts)
    uid = str(m.get("user_id") or "")
    day_txt = f"{days}天未发言" if days > 0 else "今日活跃"
    if show_qq:
        return f"• {name} ({uid}) — LV{lv} · {day_txt}"
    return f"• {name} — LV{lv} · {day_txt}"


def _fetch_members(adapter: BotAdapter, group_id: str) -> list[dict[str, Any]]:
    return adapter.get_group_member_list(group_id, no_cache=True)


def _addr(is_special: bool) -> str:
    return "哥哥，" if is_special else ""


def _deny_admin(is_special: bool) -> str:
    return "只有哥哥和群主才能让我执行群管操作哦。"


def _query_overview(members: list[dict[str, Any]], is_special: bool) -> str:
    total = len(members)
    admins = sum(1 for m in members if str(m.get("role") or "").lower() in ("owner", "admin"))
    dist: dict[int, int] = {}
    for m in members:
        lv = _member_level(m)
        dist[lv] = dist.get(lv, 0) + 1

    lv0 = dist.get(0, 0)
    lv1 = dist.get(1, 0)
    lv2 = dist.get(2, 0)
    lv3_5 = sum(cnt for lv, cnt in dist.items() if 3 <= lv <= 5)
    lv6_9 = sum(cnt for lv, cnt in dist.items() if 6 <= lv <= 9)
    lv10p = sum(cnt for lv, cnt in dist.items() if lv >= 10)

    top5 = sorted(members, key=lambda x: (_member_level(x), -int(x.get("join_time") or 0)), reverse=True)[:5]
    top_lines = [f"  {i}. {_member_name(m)} (LV{_member_level(m)})" for i, m in enumerate(top5, 1)]

    lines = [
        f"{_addr(is_special)}帮查好本群成员等级啦（共 {total} 人，群主/管理 {admins} 人）：",
        f"• LV0（未满1级）：{lv0} 人",
        f"• LV1：{lv1} 人（1级及以下共 {lv0 + lv1} 人）",
        f"• LV2：{lv2} 人 | LV3~5：{lv3_5} 人 | LV6~9：{lv6_9} 人 | LV10+：{lv10p} 人",
        "等级前 5：",
        *top_lines,
        "提示：可继续问「1级号有多少」「30天没发言的人」或「清理0级且30天没发言的人」。",
    ]
    return "\n".join(lines)


def _query_level_filter(
    members: list[dict[str, Any]],
    level_val: int,
    op: str,
    *,
    is_special: bool,
    show_list: bool,
    show_qq: bool = True,
) -> str:
    now_ts = time.time()
    if op == "le":
        matched = [m for m in members if _member_level(m) <= level_val]
        label = f"LV{level_val} 及以下"
    elif op == "lt":
        matched = [m for m in members if _member_level(m) < level_val]
        label = f"低于 LV{level_val}"
    elif op == "ge":
        matched = [m for m in members if _member_level(m) >= level_val]
        label = f"LV{level_val} 及以上"
    else:
        matched = [m for m in members if _member_level(m) == level_val]
        label = f"LV{level_val}"

    matched.sort(key=lambda m: (_member_level(m), -_days_inactive(m, now_ts)))
    extra_note = ""
    if op == "eq" and level_val == 1:
        lv0_cnt = sum(1 for m in members if _member_level(m) == 0)
        if lv0_cnt:
            extra_note = f"（另外还有未满 1 级的 LV0 成员 {lv0_cnt} 人，LV0+LV1 合计 {len(matched) + lv0_cnt} 人）"
    elif not matched and members:
        max_lv = max(_member_level(m) for m in members)
        if level_val > max_lv:
            extra_note = f"（当前本群最高群聊等级为 LV{max_lv} 哦）"

    head = f"{_addr(is_special)}本群群聊等级 {label} 的成员共有 {len(matched)} 人{extra_note}。"
    if not matched or not show_list:
        return head

    sample = matched[:15]
    lines = [head] + [_format_member_brief(m, now_ts, show_qq=show_qq) for m in sample]
    if len(matched) > len(sample):
        lines.append(f"……还有 {len(matched) - len(sample)} 人未全部展开。")
    return "\n".join(lines)


def _query_single_member(members: list[dict[str, Any]], target_uid: str, is_special: bool) -> str:
    now_ts = time.time()
    for m in members:
        if str(m.get("user_id") or "") == str(target_uid):
            name = _member_name(m)
            lv = _member_level(m)
            role_cn = _member_role_cn(str(m.get("role") or ""))
            join_ts = int(m.get("join_time") or 0)
            join_str = datetime.fromtimestamp(join_ts).strftime("%Y-%m-%d") if join_ts > 0 else "未知"
            days = _days_inactive(m, now_ts)
            act_str = "今天刚发过言" if days == 0 else f"已 {days} 天未发言"
            return (
                f"{_addr(is_special)}查到啦：{name} ({target_uid})\n"
                f"• 群聊等级：LV{lv}（{role_cn}）\n"
                f"• 入群日期：{join_str} · {act_str}"
            )
    return f"{_addr(is_special)}在群成员列表里没找到 QQ {target_uid} 呢。"


def _query_inactive(
    members: list[dict[str, Any]],
    days_threshold: int,
    *,
    max_level: int | None,
    bot_id: str,
    owner_id: str,
    is_special: bool,
    show_list: bool,
) -> str:
    now_ts = time.time()
    matched = []
    for m in members:
        if _is_protected(m, bot_id, owner_id):
            continue
        if max_level is not None and _member_level(m) > max_level:
            continue
        if _days_inactive(m, now_ts) >= days_threshold:
            matched.append(m)
    matched.sort(key=lambda m: (_days_inactive(m, now_ts), -_member_level(m)), reverse=True)
    cond = f"超过 {days_threshold} 天未发言"
    if max_level is not None:
        cond = f"LV{max_level} 及以下且" + cond
    head = f"{_addr(is_special)}本群满足「{cond}」的普通成员共有 {len(matched)} 人（已排除群主、管理员与机器人）。"
    if not matched or not show_list:
        return head
    sample = matched[:15]
    lines = [head] + [_format_member_brief(m, now_ts, show_qq=True) for m in sample]
    if len(matched) > len(sample):
        lines.append(f"……还有 {len(matched) - len(sample)} 人。如需批量清理，可直接发「@穹 清理{cond}的人」。")
    return "\n".join(lines)


def _prepare_batch_cleanup(
    members: list[dict[str, Any]],
    *,
    group_id: str,
    operator_id: str,
    bot_id: str,
    owner_id: str,
    max_level: int | None,
    exact_level: int | None,
    min_days: int | None,
    is_special: bool,
) -> str:
    now_ts = time.time()
    targets = []
    for m in members:
        if _is_protected(m, bot_id, owner_id):
            continue
        lv = _member_level(m)
        days = _days_inactive(m, now_ts)
        if exact_level is not None and lv != exact_level:
            continue
        if max_level is not None and lv > max_level:
            continue
        if min_days is not None and days < min_days:
            continue
        targets.append(m)

    targets.sort(key=lambda m: (_member_level(m), -_days_inactive(m, now_ts)))
    cond_parts = []
    if exact_level is not None:
        cond_parts.append(f"LV{exact_level}")
    elif max_level is not None:
        cond_parts.append(f"LV{max_level}及以下")
    if min_days is not None:
        cond_parts.append(f"{min_days}天未发言")
    cond_desc = " 且 ".join(cond_parts) or "筛选条件"

    if not targets:
        return f"{_addr(is_special)}没有找到符合「{cond_desc}」的普通成员（群主、管理员与机器人已自动保护）。"

    plan_code = ""
    try:
        import muse_approval

        sample_names = "、".join(f"{_member_name(m)}({m.get('user_id')})" for m in targets[:6])
        if len(targets) > 6:
            sample_names += f" 等共 {len(targets)} 人"
        plan = muse_approval.create_plan(
            group_id=group_id,
            requester_id=operator_id,
            requester_name="哥哥" if is_special else operator_id,
            action_type="batch_cleanup",
            title=f"批量清理群成员（{cond_desc} · 命中 {len(targets)} 人）",
            summary=f"筛选条件：{cond_desc}；命中：{sample_names}",
            payload={
                "exact_level": exact_level,
                "max_level": max_level,
                "min_days": min_days,
                "protect_new_hours": 0,
            },
            ttl_minutes=15,
        )
        plan_code = str(plan.get("code") or "")
    except Exception:
        plan_code = ""

    with _LOCK:
        _PENDING_CLEANUPS[(group_id, operator_id)] = {
            "ts": now_ts,
            "cond": cond_desc,
            "uids": [str(m.get("user_id")) for m in targets],
            "names": {str(m.get("user_id")): _member_name(m) for m in targets},
            "plan_code": plan_code,
        }

    preview = [_format_member_brief(m, now_ts, show_qq=True) for m in targets[:15]]
    lines = [
        f"{_addr(is_special)}已筛选出 {len(targets)} 位符合「{cond_desc}」的普通成员（已自动排除群主、管理员和机器人）：",
        *preview,
    ]
    if len(targets) > 15:
        lines.append(f"……其余 {len(targets) - 15} 人略。")
    if plan_code:
        lines.append(
            f"为防止误踢，请在 2 分钟内回复「@穹 确认清理」执行，或回复「@穹 取消清理」放弃（已同步至 Muse 计划单 #{plan_code}，也可在私聊/Web 面板一键批准）。"
        )
    else:
        lines.append("为防止误踢，请在 2 分钟内回复「@穹 确认清理」执行，或回复「@穹 取消清理」放弃。")
    return "\n".join(lines)


def _execute_pending_cleanup(adapter: BotAdapter, group_id: str, operator_id: str, is_special: bool) -> str:
    now_ts = time.time()
    with _LOCK:
        pending = _PENDING_CLEANUPS.pop((group_id, operator_id), None)
    if not pending or (now_ts - float(pending.get("ts") or 0)) > PENDING_TTL_SECONDS:
        return f"{_addr(is_special)}当前没有待确认的清理任务（或已超过 2 分钟失效），请重新发起筛选哦。"

    plan_code = str(pending.get("plan_code") or "")
    if plan_code:
        try:
            import muse_approval

            claimed, st = muse_approval.claim_plan_for_direct_exec(plan_code, str(operator_id))
            if not claimed:
                return f"{_addr(is_special)}该清理计划单 #{plan_code} 已处理（状态：{st}），无需重复执行哦。"
        except Exception:
            pass

    uids: list[str] = pending.get("uids") or []
    ok = 0
    fail = 0
    for idx, uid in enumerate(uids):
        try:
            adapter.kick_member(group_id, uid, reject_add_request=False)
            ok += 1
        except Exception:
            fail += 1
        if idx + 1 < len(uids):
            time.sleep(0.4)
    msg = f"{_addr(is_special)}清理「{pending.get('cond')}」完成啦：成功移出 {ok} 人" + (f"，失败 {fail} 人。" if fail else "。")
    if plan_code:
        try:
            import muse_approval

            muse_approval.finish_direct_exec_plan(plan_code, msg, ok=(ok > 0 or fail == 0))
        except Exception:
            pass
    return msg


# ---------- 加群审批（实时播报、手动审批、可选自动审批） ----------


def _load_admin_cfg() -> dict[str, Any]:
    if not ADMIN_CFG_PATH.exists():
        return {}
    try:
        data = json.loads(ADMIN_CFG_PATH.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_admin_cfg(data: dict[str, Any]) -> None:
    ADMIN_CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = ADMIN_CFG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ADMIN_CFG_PATH)


def get_auto_approve(group_id: str) -> dict[str, Any]:
    cfg = _load_admin_cfg()
    g = cfg.get(str(group_id))
    if isinstance(g, dict):
        hp = str(g.get("hideQQLevelPolicy") or "ask_owner").strip().lower()
        if hp not in ("ask_owner", "auto_reject"):
            hp = "ask_owner"
        return {
            "enabled": bool(g.get("autoApprove")),
            "keywords": [str(k).strip() for k in (g.get("keywords") or []) if str(k).strip()],
            "minQQLevel": max(0, int(g.get("minQQLevel") or 0)),
            "hideQQLevelPolicy": hp,
        }
    return {"enabled": False, "keywords": [], "minQQLevel": 0, "hideQQLevelPolicy": "ask_owner"}


def set_hide_qq_level_policy(group_id: str, policy: str) -> None:
    val = "auto_reject" if str(policy or "").strip().lower() == "auto_reject" else "ask_owner"
    with _LOCK:
        cfg = _load_admin_cfg()
        entry = dict(cfg.get(str(group_id)) or {})
        entry["hideQQLevelPolicy"] = val
        cfg[str(group_id)] = entry
        _save_admin_cfg(cfg)


def set_auto_approve(group_id: str, enabled: bool, keywords: list[str] | None = None) -> None:
    with _LOCK:
        cfg = _load_admin_cfg()
        entry = dict(cfg.get(str(group_id)) or {})
        entry["autoApprove"] = bool(enabled)
        if keywords is not None:
            entry["keywords"] = [str(k).strip() for k in keywords if str(k).strip()]
        cfg[str(group_id)] = entry
        _save_admin_cfg(cfg)


def set_min_qq_level(group_id: str, min_level: int) -> None:
    with _LOCK:
        cfg = _load_admin_cfg()
        entry = dict(cfg.get(str(group_id)) or {})
        entry["minQQLevel"] = max(0, int(min_level))
        cfg[str(group_id)] = entry
        _save_admin_cfg(cfg)


def _query_qq_level(adapter: BotAdapter, user_id: str) -> tuple[int | None, bool, str]:
    """查询申请人 QQ 账号等级；返回 (qqLevel或None, 是否隐藏等级, 昵称)。"""
    try:
        info = adapter.get_stranger_info(user_id, no_cache=True)
        if not isinstance(info, dict):
            return None, False, ""
        nick = str(info.get("nick") or info.get("nickname") or "").strip()
        hidden = bool(info.get("isHideQQLevel"))
        raw_lv = info.get("qqLevel")
        if raw_lv is None:
            raw_lv = info.get("level")
        if raw_lv is None:
            return None, hidden, nick
        lv = int(raw_lv)
        if hidden and lv <= 0:
            return None, True, nick
        return lv, hidden, nick
    except NotSupportedError:
        return None, False, ""
    except Exception:
        return None, False, ""


def format_approval_rules(group_id: str, is_special: bool = False) -> str:
    rule = get_auto_approve(group_id)
    min_lv = rule["minQQLevel"]
    auto_on = rule["enabled"]
    kws = rule["keywords"]
    hide_policy = str(rule.get("hideQQLevelPolicy") or "ask_owner")
    hide_desc = "自动拒绝" if hide_policy == "auto_reject" else "转人工审核"
    lines = [
        f"{_addr(is_special)}本群当前的加群审批规则如下：",
        f"• QQ 等级门槛：{'低于 ' + str(min_lv) + ' 级自动拒绝（隐藏等级' + hide_desc + '）' if min_lv > 0 else '未限制'}",
        f"• 自动通过审批：{'已开启' + ('（关键词：' + ' / '.join(kws) + '）' if kws else '（不限关键词）') if auto_on else '未开启（默认提醒哥哥手动审批）'}",
        "可随时发「@穹 低于45级的q号申请入群，执行拒绝入群」「@穹 取消入群等级限制」「@穹 开启自动审批 关键词」或「@穹 关闭自动审批」调整。",
    ]
    return "\n".join(lines)


def record_join_request(event: GroupJoinRequestEvent) -> dict[str, Any]:
    item = {
        "flag": str(event.flag),
        "group_id": str(event.group_id),
        "user_id": str(event.user_id),
        "nick": "",
        "comment": str(event.comment or "").strip(),
        "sub_type": str(event.sub_type or "add"),
        "checked": False,
        "ts": int(time.time()),
    }
    with _LOCK:
        arr = _LIVE_JOIN_REQUESTS.setdefault(str(event.group_id), [])
        arr = [x for x in arr if x.get("flag") != item["flag"] and (time.time() - float(x.get("ts") or 0)) < 3600]
        arr.append(item)
        _LIVE_JOIN_REQUESTS[str(event.group_id)] = arr[-30:]
    return item


def _mark_live_request_handled(group_id: str, flag: str) -> None:
    with _LOCK:
        arr = _LIVE_JOIN_REQUESTS.get(str(group_id)) or []
        for x in arr:
            if str(x.get("flag")) == str(flag):
                x["checked"] = True


def fetch_pending_join_requests(adapter: BotAdapter, group_id: str) -> list[dict[str, Any]]:
    """合并 NapCat 实时推送队列与 get_group_system_msg，列出全部未处理的加群申请。"""
    gid = str(group_id)
    by_flag: dict[str, dict[str, Any]] = {}
    with _LOCK:
        for item in _LIVE_JOIN_REQUESTS.get(gid) or []:
            if not item.get("checked") and item.get("flag"):
                by_flag[str(item["flag"])] = dict(item)
    try:
        sys_reqs = adapter.get_group_join_requests(gid)
        for item in sys_reqs:
            flag = str(item.get("flag") or "")
            if not flag:
                continue
            if item.get("checked"):
                # 若官方系统消息已标记为已处理，从实时缓存里同步清除
                by_flag.pop(flag, None)
                _mark_live_request_handled(gid, flag)
            else:
                existing = by_flag.get(flag) or {}
                merged = dict(existing)
                merged.update({k: v for k, v in item.items() if v not in ("", None)})
                merged["checked"] = False
                by_flag[flag] = merged
    except NotSupportedError:
        pass
    except Exception:
        pass
    return list(by_flag.values())


def on_join_request(adapter: BotAdapter, event: GroupJoinRequestEvent) -> str:
    """收到实时加群申请事件时的 QQ 等级门槛检查、自动审批或播报。"""
    item = record_join_request(event)
    gid = event.group_id
    uid = event.user_id
    comment = item["comment"] or "（无验证信息）"
    rule = get_auto_approve(gid)
    min_lv = int(rule.get("minQQLevel") or 0)

    qq_lv, lv_hidden, nick = _query_qq_level(adapter, uid)
    who_txt = f"{nick}({uid})" if nick else f"QQ {uid}"
    lv_txt = (
        f"QQ等级 {qq_lv} 级"
        if qq_lv is not None
        else ("隐藏了QQ等级" if lv_hidden else "QQ等级未知")
    )

    # 1. 优先检查 QQ 账号等级门槛（例如低于 45 级自动拒绝入群）
    if min_lv > 0:
        if qq_lv is not None and qq_lv < min_lv:
            reason = f"本群要求 QQ 等级达到 {min_lv} 级以上"
            try:
                adapter.handle_group_join_request(event.flag, approve=False, sub_type=event.sub_type, reason=reason)
                _mark_live_request_handled(gid, event.flag)
                msg = f"已自动拒绝入群申请：{who_txt}（{lv_txt}，低于本群 {min_lv} 级门槛；验证信息：{comment}）。"
                adapter.send_group_text(gid, msg)
                return msg
            except Exception as exc:
                msg = f"收到入群申请 {who_txt}（{lv_txt}，低于 {min_lv} 级），自动拒绝失败：{exc}。请哥哥手动发「@穹 拒绝加群 {uid}」。"
                adapter.send_group_text(gid, msg)
                return msg
        if qq_lv is None:
            hide_policy = str(rule.get("hideQQLevelPolicy") or "ask_owner")
            if hide_policy == "auto_reject":
                reason = f"本群要求公开且达到 {min_lv} 级以上 QQ 等级"
                try:
                    adapter.handle_group_join_request(event.flag, approve=False, sub_type=event.sub_type, reason=reason)
                    _mark_live_request_handled(gid, event.flag)
                    msg = f"已自动拒绝入群申请：{who_txt}（{lv_txt}，已设为隐藏等级自动拒绝；验证信息：{comment}）。"
                    adapter.send_group_text(gid, msg)
                    return msg
                except Exception as exc:
                    msg = f"收到入群申请 {who_txt}（{lv_txt}），自动拒绝失败：{exc}。请哥哥手动发「@穹 拒绝加群 {uid}」。"
                    adapter.send_group_text(gid, msg)
                    return msg
            msg = (
                f"哥哥，收到加群申请：{who_txt}（{lv_txt}，无法核验是否达到 {min_lv} 级门槛；验证信息：{comment}）。\n"
                f"请哥哥手动审核：回复「@穹 同意加群 {uid}」或「@穹 拒绝加群 {uid}」。"
            )
            adapter.send_group_text(gid, msg)
            return msg

    # 2. 通过等级门槛后，按自动审批规则处理
    if rule["enabled"]:
        kws = rule["keywords"]
        matched = (not kws) or any(kw.lower() in item["comment"].lower() for kw in kws)
        if matched:
            try:
                adapter.handle_group_join_request(event.flag, approve=True, sub_type=event.sub_type)
                _mark_live_request_handled(gid, event.flag)
                msg = f"收到新加群申请：{who_txt}（{lv_txt}，验证信息：{comment}），已按审批规则自动放行啦。"
                adapter.send_group_text(gid, msg)
                return msg
            except Exception as exc:
                msg = f"收到新加群申请：{who_txt}（{lv_txt}），自动同意失败：{exc}。请哥哥手动发「@穹 同意加群」或直接在 QQ 审批。"
                adapter.send_group_text(gid, msg)
                return msg
        else:
            msg = (
                f"哥哥，收到加群申请：{who_txt}（{lv_txt}，验证信息：{comment}），未命中自动审批关键词「{'/'.join(kws)}」。\n"
                f"需要放行请发「@穹 同意加群 {uid}」，拒绝请发「@穹 拒绝加群 {uid}」。"
            )
            adapter.send_group_text(gid, msg)
            return msg

    msg = (
        f"哥哥，有新朋友申请进群啦：{who_txt}（{lv_txt}，验证信息：{comment}）。\n"
        f"发「@穹 同意加群」可直接放行，「@穹 拒绝加群」可驳回（也可发「@穹 开启自动审批」让我以后自动通过哦）。"
    )
    adapter.send_group_text(gid, msg)
    return msg


def _handle_join_approval_commands(
    adapter: BotAdapter,
    event: MessageEvent,
    raw: str,
    *,
    is_authorized: bool,
    is_special: bool,
) -> str | None:
    gid = event.group_id

    # A0. 查看当前审批规则
    if re.match(r"^(?:查看|看看|当前)?(?:加群|入群)?(?:审批|入群|加群)规则[？?吗呢吧!！。.]*$", raw):
        return format_approval_rules(gid, is_special)

    # A1. 取消 / 关闭入群 QQ 等级限制
    if re.search(r"(?:取消|关闭|解除|不限制).*(?:入群|加群|qq|q号)?等级(?:限制|门槛|要求)?", raw, re.I) and re.search(
        r"(?:入群|加群|审批|qq|q号|门槛|限制)", raw, re.I
    ):
        if not is_authorized:
            return _deny_admin(is_special)
        set_min_qq_level(gid, 0)
        return f"{_addr(is_special)}已经取消入群 QQ 等级限制啦。"

    # A2. 设置入群 QQ 等级拒绝门槛（如「低于45级的q号申请入群，执行拒绝入群」「QQ等级低于45级拒绝」「设置入群等级45」）
    # 排除纯粹提问句（如「我们群申请入群要求多少级来着？1级能进吗」），并先剔除 5+ 位 QQ 号避免被错抓前 3 位
    if (
        re.search(r"(?:入群|加群|进群|申请|审批)", raw)
        and re.search(r"(?:级|lv|LV|等级)", raw)
        and re.search(r"(?:低于|小于|不到|不足|以下|未满|要求|门槛|限制|设置|至少|达到|拒绝|驳回|不让进|不通过)", raw)
        and not (re.search(r"(?:多少级|几级|来着|能进吗|可以进吗|[?？]$)", raw) and not re.search(r"(?:设置|改成|改为|执行|拒绝|驳回)", raw))
    ):
        if not is_authorized:
            return _deny_admin(is_special)
        no_qq = re.sub(r"(?<!\d)\d{5,13}(?!\d)", " ", raw)
        m_min = re.search(
            r"(?:(?:低于|小于|不到|不足|未满|要求|至少|达到|门槛|等级|lv|LV)\s*([0-9]{1,3})\s*级?|([0-9]{1,3})\s*级\s*(?:以下|以内))",
            no_qq,
            re.I,
        )
        if m_min:
            lv_threshold = int(m_min.group(1) or m_min.group(2))
            if 1 <= lv_threshold <= 300:
                set_min_qq_level(gid, lv_threshold)
                rule = get_auto_approve(gid)
                extra = (
                    f"达到 {lv_threshold} 级以上再按自动审批规则（关键词：{' / '.join(rule['keywords']) or '不限'}）放行"
                    if rule["enabled"]
                    else f"达到 {lv_threshold} 级以上会提醒哥哥审核"
                )
                return (
                    f"记住啦{_addr(is_special)}已设置本群入群 QQ 等级门槛：\n"
                    f"• 低于 {lv_threshold} 级的 QQ 号申请入群 → 自动拒绝（理由：本群要求 QQ 等级达到 {lv_threshold} 级以上）并播报；\n"
                    f"• 若对方隐藏了 QQ 等级 → 提醒哥哥手动确认，避免误拒；\n"
                    f"• {extra}。\n"
                    f"发「@穹 查看审批规则」可随时查看，「@穹 取消入群等级限制」可取消。"
                )

    # A. 开启 / 关闭自动审批
    m_auto_off = re.match(r"^(?:帮我|请)?(?:关闭|停止|取消)(?:自动审批|自动通过|自动同意)(?:加群|入群)?$", raw)
    if m_auto_off:
        if not is_authorized:
            return _deny_admin(is_special)
        set_auto_approve(gid, False)
        return f"{_addr(is_special)}已经关闭自动加群审批啦，以后有新申请我会先在群里告诉哥哥等你决定。"

    m_auto_on = re.match(r"^(?:帮我|请)?(?:开启|打开)?(?:自动审批|自动通过|自动同意)(?:加群|入群)?(?:\s+(.*))?$", raw)
    if m_auto_on:
        if not is_authorized:
            return _deny_admin(is_special)
        kw_str = (m_auto_on.group(1) or "").strip()
        kws = [k.strip() for k in re.split(r"[,，、\s]+", kw_str) if k.strip()] if kw_str else []
        set_auto_approve(gid, True, kws)
        if kws:
            return f"{_addr(is_special)}已经开启自动加群审批啦（验证信息包含「{' / '.join(kws)}」时自动同意，否则先提醒哥哥审核）。"
        return f"{_addr(is_special)}已经开启自动加群审批啦，以后收到入群申请穹会自动同意并通知群里哦。"

    # B. 拒绝加群申请（支持直接说「拒绝加群」或引用加群申请通知短回复「拒绝 / 驳回 / 不让进」）
    quoted_is_join = bool(
        re.search(r"(?:加群申请|申请进群|入群申请|同意加群|拒绝加群)", event.reply_text or "")
    )
    quoted_qq = ""
    if quoted_is_join:
        m_qq = re.search(r"(?<!\d)(\d{5,13})(?!\d)", event.reply_text or "")
        if m_qq:
            quoted_qq = m_qq.group(1)

    short_reject_m = re.match(
        r"^(?:帮我|请)?(?:拒绝|驳回|不同意|不让进|不给进|拒了|不通过)(?:\s+(.*))?$", raw
    )
    short_approve_m = re.match(
        r"^(?:帮我|请)?(?:同意|通过|放行|批准|准了|允许|同意吧|放进来|让他进|让她进|同意进群|通过吧|可以进)[!！。.~～]*$",
        raw,
    )

    if re.search(r"^(?:帮我|请)?(?:拒绝|驳回|不同意)(?:加群|入群|申请|进群)", raw) or (
        short_reject_m and quoted_is_join
    ):
        if not is_authorized:
            return _deny_admin(is_special)
        pending = fetch_pending_join_requests(adapter, gid)
        if not pending:
            return f"{_addr(is_special)}刚查了入群系统消息，当前没有未处理的加群申请哦。"
        target_qq = _extract_target_uid(event, raw) or quoted_qq
        reason = re.sub(r"^(?:帮我|请)?(?:拒绝|驳回|不同意|不让进|不给进|拒了|不通过)(?:加群|入群|申请|进群)?\s*", "", raw)
        if target_qq:
            reason = re.sub(rf"(?<!\d){re.escape(target_qq)}(?!\d)", "", reason, count=1).strip()
        targets = [p for p in pending if not target_qq or str(p.get("user_id")) == target_qq]
        if not targets:
            return f"{_addr(is_special)}待审批列表里没找到 QQ {target_qq}（可能已经处理过了）。"
        ok, fail = 0, 0
        for p in targets:
            try:
                adapter.handle_group_join_request(str(p["flag"]), approve=False, sub_type=str(p.get("sub_type") or "add"), reason=reason)
                _mark_live_request_handled(gid, str(p["flag"]))
                ok += 1
            except Exception:
                fail += 1
        return f"{_addr(is_special)}已执行拒绝 {ok} 条加群申请" + (f"（失败 {fail} 条）" if fail else "") + "。"

    # C. 同意 / 审批 / 处理加群申请（支持「同意加群」「有人加群，处理下」及引用申请通知直接回复「同意 / 通过 / 放行」）
    if re.search(
        r"(?:同意加群|同意入群|同意进群|通过加群|通过入群|批准加群|批准进群|全部同意|审批通过|处理加群|处理入群|有人加群.*处理|加群.*处理|进群.*处理|审批.*加群|审批.*进群|处理.*申请)",
        raw,
    ) or (short_approve_m and quoted_is_join):
        if not is_authorized:
            return _deny_admin(is_special)
        pending = fetch_pending_join_requests(adapter, gid)
        if not pending:
            rule = get_auto_approve(gid)
            tip = "（当前自动审批：已开启）" if rule["enabled"] else "（如果想以后自动放行，可以对我说「@穹 开启自动审批」）"
            return f"{_addr(is_special)}刚查了加群系统通知，当前没有未处理的入群申请啦，之前的申请都已处理过哦。{tip}"
        target_qq = _extract_target_uid(event, raw) or quoted_qq
        targets = [p for p in pending if not target_qq or str(p.get("user_id")) == target_qq]
        if not targets:
            return f"{_addr(is_special)}未处理的加群申请里没找到 QQ {target_qq}（可能已经处理过了）。"
        ok_names: list[str] = []
        fail = 0
        for p in targets:
            try:
                adapter.handle_group_join_request(str(p["flag"]), approve=True, sub_type=str(p.get("sub_type") or "add"))
                _mark_live_request_handled(gid, str(p["flag"]))
                who = p.get("nick") or p.get("user_id")
                ok_names.append(f"{who}({p.get('user_id')})")
            except Exception:
                fail += 1
        if ok_names:
            return f"{_addr(is_special)}已经执行同意 {len(ok_names)} 位新朋友进群啦：{'、'.join(ok_names[:10])}" + (f"（失败 {fail} 条）" if fail else "。")
        return f"{_addr(is_special)}审批操作失败（共 {fail} 条），请确认穹在本群具有管理员权限。"

    # D. 查看待处理的加群申请（排除「怎么让朋友申请进群呀」这类日常咨询）
    if (
        re.search(r"(?:加群申请|入群申请|谁申请(?:加群|进群|入群)|有人申请(?:加群|进群|入群)|审批列表|待审批)", raw)
        and not re.search(r"(?:怎么|如何|怎样|能不能).*(?:申请进群|申请加群)", raw)
    ):
        if not is_authorized:
            return _deny_admin(is_special)
        pending = fetch_pending_join_requests(adapter, gid)
        if not pending:
            return f"{_addr(is_special)}刚查了一下，本群目前没有待审批的入群申请哦。"
        lines = [f"{_addr(is_special)}本群目前有 {len(pending)} 条待审批的加群申请："]
        for p in pending[:10]:
            p_uid = str(p.get("user_id") or "")
            qq_lv, lv_hidden, nick = _query_qq_level(adapter, p_uid) if p_uid else (None, False, "")
            who = p.get("nick") or nick or "新朋友"
            c = p.get("comment") or "无验证信息"
            lv_part = f"QQ{qq_lv}级" if qq_lv is not None else ("隐藏等级" if lv_hidden else "等级未知")
            lines.append(f"• {who} ({p_uid}, {lv_part}) — 验证：{c}")
        lines.append("回复「@穹 同意加群」可全部通过，或「@穹 同意加群 QQ号」/「@穹 拒绝加群 QQ号」单独处理。")
        return "\n".join(lines)

    return None


def handle_admin_or_query(
    adapter: BotAdapter,
    event: MessageEvent,
    text: str,
    *,
    is_authorized: bool,
    is_special: bool,
    owner_id: str = "",
) -> str | None:
    """识别并处理群成员等级查询与群管操作；未命中返回 None 交由普通聊天处理。"""
    raw = (text or "").strip()
    if not raw:
        return None
    gid = event.group_id
    uid = event.user_id
    bot_id = event.bot_id

    # 0. 两步确认：确认清理 / 取消清理
    if re.match(r"^(?:确认清理|确定清理|执行清理)[!！。.]*$", raw):
        if not is_authorized:
            return _deny_admin(is_special)
        return _execute_pending_cleanup(adapter, gid, uid, is_special)
    if re.match(r"^(?:取消清理|算了不清理|放弃清理)[!！。.]*$", raw):
        with _LOCK:
            popped = _PENDING_CLEANUPS.pop((gid, uid), None)
        if popped and popped.get("plan_code"):
            try:
                import muse_approval

                muse_approval.decide_plan(
                    str(popped["plan_code"]),
                    approve=False,
                    operator=f"{uid}",
                    reason="群内已取消清理",
                )
            except Exception:
                pass
        return f"{_addr(is_special)}{'好的，已经取消刚才的清理任务啦。' if popped is not None else '当前没有待取消的清理任务哦。'}"

    # 0.5 加群审批与自动审批指令
    join_reply = _handle_join_approval_commands(
        adapter, event, raw, is_authorized=is_authorized, is_special=is_special
    )
    if join_reply is not None:
        return join_reply

    # 1. 全员禁言 / 解除全员禁言
    if re.match(r"^(?:帮我|请)?(?:关闭|解除|取消)全员禁言$", raw) or re.match(r"^全员禁言\s*(?:关|关闭|off|0)$", raw, re.I):
        if not is_authorized:
            return _deny_admin(is_special)
        try:
            adapter.set_whole_ban(gid, enable=False)
            return f"{_addr(is_special)}已经关闭全员禁言啦。"
        except NotSupportedError:
            return "当前协议不支持全员禁言操作，需要 OneBot v11 协议且机器人为群管理员。"
        except Exception as exc:
            return f"{_addr(is_special)}关闭全员禁言失败：{exc}"

    if re.match(r"^(?:帮我|请)?(?:开启|打开)?全员禁言$", raw) or re.match(r"^全员禁言\s*(?:开|开启|on|1)$", raw, re.I):
        if not is_authorized:
            return _deny_admin(is_special)
        try:
            adapter.set_whole_ban(gid, enable=True)
            return f"{_addr(is_special)}已经开启全员禁言啦，需要解除时告诉我一声就行。"
        except NotSupportedError:
            return "当前协议不支持全员禁言操作，需要 OneBot v11 协议且机器人为群管理员。"
        except Exception as exc:
            return f"{_addr(is_special)}开启全员禁言失败（请确认机器人是本群管理员）：{exc}"

    # 2. 单人解禁
    if re.match(r"^(?:帮我|请)?(?:解禁|解除禁言|取消禁言)(?:\s|$|\d|@)", raw):
        if not is_authorized:
            return _deny_admin(is_special)
        target_uid = _extract_target_uid(event, raw)
        if not target_uid:
            return f"{_addr(is_special)}要给谁解除禁言呀？请 @对方 或附上对方的 QQ 号哦。"
        try:
            adapter.mute_member(gid, target_uid, minutes=0)
            return f"{_addr(is_special)}已经帮 {target_uid} 解除禁言啦。"
        except NotSupportedError:
            return "当前协议不支持解除禁言操作。"
        except Exception as exc:
            return f"{_addr(is_special)}解除禁言失败：{exc}"

    # 3. 单人禁言
    if re.match(r"^(?:帮我|请)?(?:禁言|口球)(?:\s|$|\d|@)", raw):
        if not is_authorized:
            return _deny_admin(is_special)
        target_uid = _extract_target_uid(event, raw)
        if not target_uid:
            return f"{_addr(is_special)}要禁言谁呀？请发「@穹 禁言 @某人 10分钟」。"
        if target_uid in (bot_id, owner_id):
            return f"{_addr(is_special)}这个不能禁言啦。"
        mins = parse_duration_minutes(raw, default=10)
        try:
            adapter.mute_member(gid, target_uid, minutes=mins)
            return f"{_addr(is_special)}好，已经把 {target_uid} 禁言 {mins} 分钟啦。"
        except NotSupportedError:
            return "当前协议不支持禁言操作。"
        except Exception as exc:
            return f"{_addr(is_special)}禁言失败（可能对方是群主/管理员或权限不足）：{exc}"

    # 4. 改群名片
    m_card = re.match(r"^(?:帮我|请)?(?:改名片|修改名片|改群名片|设置名片)\s*(.*)$", raw)
    if m_card:
        if not is_authorized:
            return _deny_admin(is_special)
        target_uid = _extract_target_uid(event, raw)
        rest = m_card.group(1).strip()
        if target_uid:
            rest = re.sub(rf"(?<!\d){re.escape(target_uid)}(?!\d)", "", rest, count=1).strip()
        if not target_uid or not rest:
            return f"{_addr(is_special)}请告诉我对象和新名片，例如「@穹 改名片 @某人 萌新大佬」。"
        try:
            adapter.set_member_card(gid, target_uid, rest)
            return f"{_addr(is_special)}已经把 {target_uid} 的群名片改成「{rest[:60]}」啦。"
        except NotSupportedError:
            return "当前协议不支持修改群名片。"
        except Exception as exc:
            return f"{_addr(is_special)}修改群名片失败：{exc}"

    # 5. 按条件批量清理（两步确认）
    if re.search(r"^(?:帮我|请)?(?:清理|清退|批量踢|踢掉所有|踢出所有|清掉)", raw) and re.search(
        r"(?:级|lv|LV|天|潜水|没发言|未发言|不说话)", raw
    ):
        if not is_authorized:
            return _deny_admin(is_special)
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
        m_days = re.search(r"([0-9]+|[零〇一二两三四五六七八九十]+)\s*天(?:没发言|未发言|没说话|不说话|潜水|以上)?", raw)
        if m_days:
            d = _parse_int_cn(m_days.group(1))
            if d is not None:
                min_days = max(1, d)
        elif "潜水" in raw or "没发言" in raw or "未发言" in raw:
            min_days = 30

        if exact_lv is None and max_lv is None and min_days is None:
            return f"{_addr(is_special)}请说明筛选条件，例如「@穹 清理0级且30天没发言的人」或「@穹 清理1级及以下成员」。"
        try:
            members = _fetch_members(adapter, gid)
            return _prepare_batch_cleanup(
                members,
                group_id=gid,
                operator_id=uid,
                bot_id=bot_id,
                owner_id=owner_id,
                max_level=max_lv,
                exact_level=exact_lv,
                min_days=min_days,
                is_special=is_special,
            )
        except NotSupportedError:
            return "当前协议不支持获取群成员列表或踢人，请使用 OneBot v11 协议。"
        except Exception as exc:
            return f"{_addr(is_special)}筛选群成员失败：{exc}"

    # 6. 单人踢出
    if re.match(r"^(?:帮我|请)?(?:踢出|踢掉|踢了|踢走|踢人|踢)(?:\s|$|\d|@)", raw):
        if not is_authorized:
            return _deny_admin(is_special)
        target_uid = _extract_target_uid(event, raw)
        if not target_uid:
            return f"{_addr(is_special)}要移出哪位成员呀？请发「@穹 踢出 @某人」或附上 QQ 号。"
        try:
            members = _fetch_members(adapter, gid)
            for m in members:
                if str(m.get("user_id") or "") == target_uid and _is_protected(m, bot_id, owner_id):
                    return f"{_addr(is_special)}对方是群主/管理员或受保护账号，不能踢出哦。"
            adapter.kick_member(gid, target_uid, reject_add_request=False)
            return f"{_addr(is_special)}已经把 {target_uid} 移出本群啦。"
        except NotSupportedError:
            return "当前协议不支持踢出群成员。"
        except Exception as exc:
            return f"{_addr(is_special)}移出成员失败：{exc}"

    # 7. 查询某人 / 自己的群等级（绝不匹配泛词「资料」，防止劫持查网址资料）
    if re.search(r"(?:群等级|群聊等级|等级|几级|活跃度)", raw) and not re.search(r"https?://", raw, re.I):
        if re.search(r"^(?:查|看看|看下|帮我查)?(?:我的|我)(?:群)?(?:等级|几级)", raw):
            try:
                return _query_single_member(_fetch_members(adapter, gid), uid, is_special)
            except Exception as exc:
                return f"{_addr(is_special)}查询等级失败：{exc}"
        target_uid = _extract_target_uid(event, raw)
        if target_uid:
            try:
                return _query_single_member(_fetch_members(adapter, gid), target_uid, is_special)
            except Exception as exc:
                return f"{_addr(is_special)}查询成员等级失败：{exc}"

    # 8. 查询潜水 / 长期未发言成员（排除「你怎么不说话了」这类对着机器人吐槽的闲聊）
    if re.search(
        r"(?:查潜水|潜水成员|潜水的人|多久没发言|(?:群里|本群|成员|群员).*(?:没发言|未发言|没说话|不说话)|"
        r"(?:[0-9]+|[零〇一二两三四五六七八九十]+)\s*天(?:没发言|未发言|没说话|不说话|潜水)|"
        r"(?:没发言|未发言|没说话|不说话)的(?:人|成员|群员))",
        raw,
    ):
        m_days = re.search(r"([0-9]+|[零〇一二两三四五六七八九十]+)\s*天", raw)
        days = (_parse_int_cn(m_days.group(1)) if m_days else None) or 30
        m_lv = re.search(r"(?:lv|LV)?\s*([0-9]+|[零〇一二两三四五六七八九十]+)\s*级", raw)
        max_lv = _parse_int_cn(m_lv.group(1)) if m_lv else None
        try:
            members = _fetch_members(adapter, gid)
            return _query_inactive(
                members,
                max(1, days),
                max_level=max_lv,
                bot_id=bot_id,
                owner_id=owner_id,
                is_special=is_special,
                show_list=is_authorized,
            )
        except NotSupportedError:
            return "当前协议不支持查看群成员发言记录（需 OneBot v11 协议）。"
        except Exception as exc:
            return f"{_addr(is_special)}查询未发言成员失败：{exc}"

    # 9. 查询指定群聊等级人数/名单（排除入群规则、游戏装备/式神/寮等级等，必须带群聊/成员/LV/级号语境）
    if not re.search(
        r"(?:申请|入群|加群|进群|审批|拒绝|同意|规则|门槛|q号|qq号|阴阳师|式神|御魂|寮|强化|经验|金币|副本|通关|升级|武器|装备|圣遗物)",
        raw,
        re.I,
    ):
        m_lvl_q = re.search(
            r"(?:(?:lv|LV)\s*([0-9]+)(?:\s*级)?|([0-9]+|[零〇一二两三四五六七八九十]+)\s*级)(?:号|成员|群员|的人|的)?\s*(及以下|以下|以内|及以上|以上)?",
            raw,
        )
        has_group_ctx = bool(re.search(r"(?:群里|本群|群成员|群员|群聊|lv|LV|级号|级成员|级群员|级的人|有谁|是谁|谁是|都有谁|多少人)", raw))
        if m_lvl_q and has_group_ctx and re.search(r"(?:群|成员|群员|号|多少|哪些|有谁|是谁|谁是|都有谁|名单|列表|查|看|统计|以下|以上)", raw):
            lv_val = _parse_int_cn(m_lvl_q.group(1) or m_lvl_q.group(2))
            if lv_val is not None and 0 <= lv_val <= 100:
                mod = m_lvl_q.group(3) or ""
                op = "le" if mod in ("及以下", "以下", "以内") else ("ge" if mod in ("及以上", "以上") else "eq")
                wants_list = is_authorized or bool(re.search(r"(?:有哪些|有谁|是谁|谁是|都有谁|名单|列表|列出)", raw))
                try:
                    members = _fetch_members(adapter, gid)
                    return _query_level_filter(
                        members, lv_val, op, is_special=is_special, show_list=wants_list, show_qq=is_authorized
                    )
                except NotSupportedError:
                    return "当前协议不支持查看群成员等级（需 OneBot v11 协议）。"
                except Exception as exc:
                    return f"{_addr(is_special)}查询群成员等级失败：{exc}"

    # 10. 群成员等级总览（如「/等级」「/群成员」「查看群员等级」「查群成员等级」「群里有多少人」）
    if re.match(r"^(?:等级|群成员|群员|群等级)$", raw) or re.search(
        r"(?:群聊成员等级|群成员等级|群员等级|群等级分布|等级分布|查等级|看等级|查看等级|群成员列表|查群成员|查看群成员|查群员|查看群员|群成员统计|群里有多少人|本群有多少人|低等级成员)",
        raw,
    ):
        try:
            members = _fetch_members(adapter, gid)
            if "低等级" in raw:
                return _query_level_filter(
                    members, 1, "le", is_special=is_special, show_list=True, show_qq=is_authorized
                )
            return _query_overview(members, is_special)
        except NotSupportedError:
            return "当前协议不支持查看群成员等级（需 OneBot v11 协议）。"
        except Exception as exc:
            return f"{_addr(is_special)}查询群成员列表失败：{exc}"

    return None
