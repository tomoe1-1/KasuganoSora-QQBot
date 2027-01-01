"""Muse 多线程专题子会话（Side Chats）。

允许在主群聊之外开启独立专题上下文（例如「#斗技阵容」「#旅行规划」「#工作表格」），
既能保持长达 12 轮的深度讨论，又绝不污染主群聊日常聊天上下文。
"""

from __future__ import annotations

import json
import re
from contextlib import closing
from typing import Any

import muse_store

MAX_THREAD_MESSAGES = 24  # 12 轮对话

_OPEN_RE = re.compile(r"^(?:开启|新建|创建)专题[：:\s]+(.+)$")
_CLOSE_RE = re.compile(r"^(?:结束|关闭|归档)专题[：:\s]+(.+)$")
_LIST_RE = re.compile(r"^(?:查看专题|专题列表|我的专题|所有专题)$")
_TALK_RE = re.compile(r"^#([^\s#]{1,24})\s+(.+)$", re.S)


def _norm_topic(topic: str) -> str:
    return re.sub(r"[\s#]+", "", str(topic or "")).strip()[:24]


def _row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["messages"] = muse_store.json_loads_safe(d.pop("messages_json", "[]"), [])
    d["artifacts"] = muse_store.json_loads_safe(d.pop("artifacts_json", "[]"), [])
    d["active"] = bool(d.get("active"))
    return d


def open_thread(group_id: str, topic: str, creator_id: str = "") -> dict[str, Any]:
    gid = str(group_id or "").strip()
    t = _norm_topic(topic)
    if not gid or not t:
        raise ValueError("专题名称不能为空")
    now = muse_store.now_ts()
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        row = conn.execute("SELECT * FROM side_threads WHERE group_id=? AND topic=?", (gid, t)).fetchone()
        if row:
            conn.execute(
                "UPDATE side_threads SET active=1, updated_ts=? WHERE id=?",
                (now, row["id"]),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM side_threads WHERE id=?", (row["id"],)).fetchone()
            return _row_to_dict(row)
        conn.execute(
            """
            INSERT INTO side_threads (group_id, topic, creator_id, active, messages_json, artifacts_json, created_ts, updated_ts)
            VALUES (?, ?, ?, 1, '[]', '[]', ?, ?)
            """,
            (gid, t, str(creator_id or ""), now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM side_threads WHERE group_id=? AND topic=?", (gid, t)).fetchone()
        return _row_to_dict(row)


def close_thread(group_id: str, topic: str) -> bool:
    gid = str(group_id or "").strip()
    t = _norm_topic(topic)
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        cur = conn.execute(
            "UPDATE side_threads SET active=0, updated_ts=? WHERE group_id=? AND topic=?",
            (muse_store.now_ts(), gid, t),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_thread(thread_id: int) -> bool:
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        cur = conn.execute("DELETE FROM side_threads WHERE id=?", (int(thread_id),))
        conn.commit()
        return cur.rowcount > 0


def get_thread(group_id: str, topic: str) -> dict[str, Any] | None:
    gid = str(group_id or "").strip()
    t = _norm_topic(topic)
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        row = conn.execute("SELECT * FROM side_threads WHERE group_id=? AND topic=?", (gid, t)).fetchone()
        return _row_to_dict(row) if row else None


def list_threads(*, group_id: str = "", active_only: bool = False, limit: int = 40) -> list[dict[str, Any]]:
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        sql = "SELECT * FROM side_threads WHERE 1=1"
        args: list[Any] = []
        if group_id:
            sql += " AND group_id=?"
            args.append(str(group_id))
        if active_only:
            sql += " AND active=1"
        sql += " ORDER BY active DESC, updated_ts DESC LIMIT ?"
        args.append(max(1, min(100, int(limit))))
        return [_row_to_dict(r) for r in conn.execute(sql, args).fetchall()]


def get_history(group_id: str, topic: str) -> list[dict[str, str]]:
    th = get_thread(group_id, topic)
    if not th:
        return []
    out: list[dict[str, str]] = []
    for m in th.get("messages") or []:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content"):
            out.append({"role": str(m["role"]), "content": str(m["content"])})
    return out[-MAX_THREAD_MESSAGES:]


def append_turn(
    group_id: str,
    topic: str,
    user_msg: str,
    assistant_msg: str,
    *,
    creator_id: str = "",
    artifacts: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    gid = str(group_id or "").strip()
    t = _norm_topic(topic)
    if not gid or not t:
        raise ValueError("专题名称不能为空")
    now = muse_store.now_ts()
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        muse_store.begin_immediate(conn)
        row = conn.execute("SELECT * FROM side_threads WHERE group_id=? AND topic=?", (gid, t)).fetchone()
        if not row:
            conn.execute(
                """
                INSERT INTO side_threads (group_id, topic, creator_id, active, messages_json, artifacts_json, created_ts, updated_ts)
                VALUES (?, ?, ?, 1, '[]', '[]', ?, ?)
                """,
                (gid, t, str(creator_id or ""), now, now),
            )
            row = conn.execute("SELECT * FROM side_threads WHERE group_id=? AND topic=?", (gid, t)).fetchone()
        msgs = list(muse_store.json_loads_safe(row["messages_json"], []))
        if user_msg:
            msgs.append({"role": "user", "content": str(user_msg)[:1200]})
        if assistant_msg:
            msgs.append({"role": "assistant", "content": str(assistant_msg)[:1500]})
        msgs = msgs[-MAX_THREAD_MESSAGES:]

        arts = list(muse_store.json_loads_safe(row["artifacts_json"], []))
        if artifacts:
            arts.extend(artifacts)
            arts = arts[-10:]

        conn.execute(
            "UPDATE side_threads SET active=1, messages_json=?, artifacts_json=?, updated_ts=? WHERE id=?",
            (json.dumps(msgs, ensure_ascii=False), json.dumps(arts, ensure_ascii=False), now, row["id"]),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM side_threads WHERE id=?", (row["id"],)).fetchone()
        return _row_to_dict(updated)


def parse_side_chat_trigger(group_id: str, text: str, *, is_addressed: bool = True) -> tuple[str, str] | None:
    """识别 `#专题名 内容` 格式；排除 `#P01`/`#M01`/`#W01`。
    未被显式 @ 且非私聊时（is_addressed=False），仅匹配本群已开启的活跃专题，防止群内普通 #标签 误唤醒。
    """
    raw = str(text or "").strip()
    m = _TALK_RE.match(raw)
    if not m:
        return None
    topic = _norm_topic(m.group(1))
    body = m.group(2).strip()
    if not topic or not body:
        return None
    if re.fullmatch(r"[PMWpmw]\d{2,4}", topic):
        return None
    if not is_addressed:
        existing = get_thread(group_id, topic)
        if not existing or not existing.get("active"):
            return None
    return topic, body


def maybe_handle_thread_command(
    group_id: str,
    user_id: str,
    text: str,
    *,
    is_special: bool = False,
) -> str | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    prefix = "哥哥，" if is_special else ""

    if _LIST_RE.match(raw):
        rows = list_threads(group_id=group_id, active_only=False, limit=12)
        if not rows:
            return f"{prefix}本群目前还没有专题子会话。发送「开启专题 斗技研究」或直接发「#斗技研究 问题内容」就能开启独立线程，不串主群聊哦。"
        lines = [f"{prefix}本群的专题子会话列表："]
        for r in rows:
            st = "进行中" if r["active"] else "已归档"
            lines.append(f"• #{r['topic']}（{st} · {len(r['messages']) // 2} 轮对话）")
        lines.append("发「#专题名 你的问题」可继续在对应专题里聊。")
        return "\n".join(lines)

    m_open = _OPEN_RE.match(raw)
    if m_open:
        topic = _norm_topic(m_open.group(1))
        if not topic:
            return f"{prefix}请告诉我专题名字呀，例如「开启专题 斗技研究」。"
        th = open_thread(group_id, topic, creator_id=user_id)
        return f"{prefix}已开启独立专题子会话 **#{th['topic']}**！之后只要用「#{th['topic']} 你的内容」开头，我就会在这个专属线程里陪你深入讨论，绝不和主群聊串台。"

    m_close = _CLOSE_RE.match(raw)
    if m_close:
        topic = _norm_topic(m_close.group(1))
        ok = close_thread(group_id, topic)
        if ok:
            return f"{prefix}已归档专题 **#{topic}**（历史记录仍可在 Web 面板查看，随时可重新开启）。"
        return f"{prefix}没有找到名为 #{topic} 的专题子会话哦。"

    return None
