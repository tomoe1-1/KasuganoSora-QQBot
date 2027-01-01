"""Muse 结构化深度人物记忆档案（Contact & Preference Memory）。

在本地发言统计（profiles.py）之上，为哥哥和每位群友建立跨天、跨会话的结构化档案：
- preference（偏好习惯：常问城市、常用阵容/式神、作息、口味、沟通偏好）
- fact（长期事实：主玩游戏、身份背景、常用设备/工具）
- commitment（约定事项：未完成的计划、承诺、待办）
- note（互动备注）

支持：
1. 显式口令零延迟管理：「记住我…」「你记得关于我的什么」「忘掉关于我…的记忆」
2. 日常对话低开销异步提炼（累计 5 句有意义发言后后台用 fastModel 提取，不阻塞回复）
3. Web 面板人物档案墙可视化查看、补充与删除
"""

from __future__ import annotations

import json
import re
import threading
import time
from contextlib import closing
from typing import Any

import llm_client
import muse_store

VALID_CATEGORIES = ("preference", "fact", "commitment", "note")
CATEGORY_LABELS = {
    "preference": "偏好习惯",
    "fact": "个人属性",
    "commitment": "约定待办",
    "note": "互动备注",
}
MAX_FACTS_PER_USER = 25

_REMEMBER_CMD_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:记住|记一下|记下来|记在心里|记录一下)(?:关于)?(?:我)?[：:，,\s]*(.+)$"
)
_VIEW_MEM_CMD_RE = re.compile(
    r"^(?:你记得(?:关于)?我的?(?:什么|哪些|啥)|查看我的记忆|我的记忆档案|你对我有什么印象|我让你记过什么)[？?吗呢]*$"
)
_FORGET_CMD_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:"
    r"(?:忘掉|忘记)(?:关于)?(?:我)?(?:的)?(?:记忆)?[：:，,\s]*(.+?)(?:的记忆|这条记忆)?|"
    r"删除(?:关于我|我的)(?:的)?(?:记忆|档案|偏好)?[：:，,\s]*(.+?)(?:的记忆|这条记忆)?|"
    r"删除记忆[：:，,\s]*(.+?)"
    r")$"
)

_BUF_LOCK = threading.Lock()
_MSG_BUF: dict[str, list[str]] = {}
_LAST_EXTRACT: dict[str, float] = {}
_EXTRACTING: set[str] = set()


def _norm_category(cat: str) -> str:
    c = str(cat or "fact").strip().lower()
    return c if c in VALID_CATEGORIES else "fact"


def upsert_fact(
    user_id: str,
    content: str,
    *,
    category: str = "fact",
    group_id: str = "",
    user_name: str = "",
    confidence: float = 0.88,
    source: str = "auto",
) -> dict[str, Any] | None:
    uid = str(user_id or "").strip()
    text = re.sub(r"\s+", " ", str(content or "")).strip(" ，,。.;；")[:120]
    if not uid or len(text) < 2:
        return None
    cat = _norm_category(category)
    now = muse_store.now_ts()

    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        # 避免高度重复（如已存在包含该句的条目则仅刷新时间与名称）
        existing = conn.execute(
            "SELECT * FROM memory_facts WHERE user_id=? AND category=? AND content=?",
            (uid, cat, text),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE memory_facts SET updated_ts=?, user_name=CASE WHEN ?!='' THEN ? ELSE user_name END, confidence=MAX(confidence, ?) WHERE id=?",
                (now, str(user_name)[:40], str(user_name)[:40], float(confidence), existing["id"]),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM memory_facts WHERE id=?", (existing["id"],)).fetchone()
            return dict(row)

        conn.execute(
            """
            INSERT INTO memory_facts
                (user_id, group_id, user_name, category, content, confidence, source, created_ts, updated_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                str(group_id or ""),
                str(user_name or "")[:40],
                cat,
                text,
                max(0.1, min(1.0, float(confidence))),
                str(source or "auto")[:20],
                now,
                now,
            ),
        )
        # 超过单用户上限时淘汰最旧的自动提取条目（优先保留 explicit/panel）
        cnt = int(conn.execute("SELECT COUNT(*) FROM memory_facts WHERE user_id=?", (uid,)).fetchone()[0])
        if cnt > MAX_FACTS_PER_USER:
            excess = cnt - MAX_FACTS_PER_USER
            conn.execute(
                """
                DELETE FROM memory_facts WHERE id IN (
                    SELECT id FROM memory_facts
                    WHERE user_id=?
                    ORDER BY CASE WHEN source='auto' THEN 0 ELSE 1 END ASC, updated_ts ASC
                    LIMIT ?
                )
                """,
                (uid, excess),
            )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM memory_facts WHERE user_id=? AND category=? AND content=?",
            (uid, cat, text),
        ).fetchone()
        return dict(row) if row else None


def list_facts(
    *,
    user_id: str = "",
    group_id: str = "",
    limit: int = 80,
) -> list[dict[str, Any]]:
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        sql = "SELECT * FROM memory_facts WHERE 1=1"
        args: list[Any] = []
        if user_id:
            sql += " AND user_id=?"
            args.append(str(user_id))
        if group_id:
            sql += " AND (group_id=? OR group_id='')"
            args.append(str(group_id))
        sql += " ORDER BY updated_ts DESC, id DESC LIMIT ?"
        args.append(max(1, min(200, int(limit))))
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def delete_fact(fact_id: int, *, user_id: str = "") -> bool:
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        if user_id:
            cur = conn.execute("DELETE FROM memory_facts WHERE id=? AND user_id=?", (int(fact_id), str(user_id)))
        else:
            cur = conn.execute("DELETE FROM memory_facts WHERE id=?", (int(fact_id),))
        conn.commit()
        return cur.rowcount > 0


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def forget_by_keyword(user_id: str, keyword: str) -> int:
    uid = str(user_id or "").strip()
    kw = str(keyword or "").strip()
    if not uid or not kw:
        return 0
    if kw.startswith("#") and kw[1:].isdigit():
        return 1 if delete_fact(int(kw[1:]), user_id=uid) else 0
    with muse_store._DB_LOCK, closing(muse_store.connect()) as conn:
        if kw in ("全部", "所有", "一切"):
            cur = conn.execute("DELETE FROM memory_facts WHERE user_id=?", (uid,))
        else:
            escaped = _escape_like(kw)
            cur = conn.execute(
                "DELETE FROM memory_facts WHERE user_id=? AND LOWER(content) LIKE LOWER(?) ESCAPE '\\'",
                (uid, f"%{escaped}%"),
            )
        conn.commit()
        return int(cur.rowcount)


def format_user_dossier(user_id: str, *, limit_chars: int = 320) -> str:
    """将某位用户的结构化记忆格式化为紧凑摘要，注入对话上下文。"""
    facts = list_facts(user_id=user_id, limit=10)
    if not facts:
        return ""
    grouped: dict[str, list[str]] = {}
    for f in facts:
        cat = str(f.get("category") or "fact")
        grouped.setdefault(cat, []).append(str(f.get("content") or ""))
    parts: list[str] = []
    for cat in ("preference", "fact", "commitment", "note"):
        items = grouped.get(cat)
        if items:
            parts.append(f"{CATEGORY_LABELS[cat]}:{'；'.join(items[:3])}")
    return " | ".join(parts)[:limit_chars]


def _guess_category(text: str) -> str:
    if re.search(r"(?:喜欢|爱吃|不吃|讨厌|习惯|偏好|常用|默认|叫我|称呼|都在|住在|坐标)", text):
        return "preference"
    if re.search(r"(?:打算|计划|准备|下周|周末|月底|之前要|别忘了|承诺|约定)", text):
        return "commitment"
    return "fact"


def maybe_handle_memory_command(
    group_id: str,
    user_id: str,
    user_name: str,
    text: str,
    *,
    is_special: bool = False,
) -> str | None:
    """处理群内显式记忆指令（记住我 / 查看我的记忆 / 忘掉关于我…）。"""
    raw = str(text or "").strip()
    if not raw or not user_id:
        return None
    prefix = "哥哥，" if is_special else ""

    if _VIEW_MEM_CMD_RE.match(raw):
        facts = list_facts(user_id=user_id, limit=12)
        if not facts:
            return f"{prefix}我小本本里暂时还没专门记下你的个人偏好呢，你可以直接对我说「记住我喜欢……」或「记住我常在成都」。"
        lines = [f"{prefix}我记得关于你的这些事（共 {len(facts)} 条）："]
        for f in facts:
            lbl = CATEGORY_LABELS.get(str(f.get("category")), "记录")
            lines.append(f"• #{f['id']} [{lbl}] {f['content']}")
        lines.append("想删掉某条可以直接说「忘掉关于我 #编号」或「忘掉关于我 关键词」。")
        return "\n".join(lines)

    m_rem = _REMEMBER_CMD_RE.match(raw)
    if m_rem:
        body = m_rem.group(1).strip()
        # 避免把「帮我记住明天下午三点开会」这种明确带钟点/提醒的语句抢走（交给 reminders）
        if re.search(r"(?:提醒我|\d+\s*(?:分钟|小时|秒)后|(?:明天|后天|今晚|今天下午)\s*\d)", body):
            return None
        if len(body) < 2 or len(body) > 120:
            return None
        cat = _guess_category(body)
        saved = upsert_fact(
            user_id,
            body,
            category=cat,
            group_id=group_id,
            user_name=user_name,
            confidence=1.0,
            source="explicit",
        )
        if saved:
            return f"{prefix}嗯，我记在小本本里了（#{saved['id']} · {CATEGORY_LABELS[cat]}）：「{saved['content']}」。以后聊到相关话题我会记得的。"
        return None

    m_fgt = _FORGET_CMD_RE.match(raw)
    if m_fgt:
        kw = (m_fgt.group(1) or m_fgt.group(2) or m_fgt.group(3) or "").strip()
        if not kw:
            return None
        removed = forget_by_keyword(user_id, kw)
        if removed > 0:
            return f"{prefix}好的，已经把关于「{kw}」的 {removed} 条记忆从本子里擦掉啦。"
        return f"{prefix}我翻了翻小本本，好像没有找到和「{kw}」相关的记忆条目哦。"

    return None


def _parse_json_array(raw: str) -> list[Any] | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.I | re.S).strip()
    try:
        val = json.loads(txt)
        return val if isinstance(val, list) else None
    except Exception:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(txt):
        if ch == "[":
            try:
                val, _ = decoder.raw_decode(txt[idx:])
                if isinstance(val, list):
                    return val
            except Exception:
                continue
    return None


def _extract_facts_worker(group_id: str, user_id: str, user_name: str, snippets: list[str]) -> None:
    try:
        if not llm_client.api_key():
            return
        joined = "\n".join(f"- {s}" for s in snippets[-8:])
        sys_p = (
            "你是人物长期记忆提取器。请只从下面这位群友的近期发言中，提炼出【值得跨天长期记住】的个人事实、偏好习惯或未完成约定。\n"
            "规则：\n"
            "1. 严禁提取一次性闲聊、问候、情绪吐槽、提问内容或搜索词。\n"
            "2. 仅返回严格 JSON 数组，每项形如 {\"category\": \"preference|fact|commitment\", \"content\": \"15~45字简洁陈述\"}。\n"
            "3. 若没有值得长期记住的个人信息，直接返回空数组 []。"
        )
        raw, _ = llm_client.chat_completion(
            [
                {"role": "system", "content": sys_p},
                {"role": "user", "content": f"说话人：{user_name}\n近期发言：\n{joined}"},
            ],
            source="muse_memory",
            model_role="fast",
            max_tokens=220,
            temperature=0.1,
        )
        arr = _parse_json_array(str(raw or ""))
        if not isinstance(arr, list):
            return
        for item in arr[:3]:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            cat = _norm_category(str(item.get("category") or "fact"))
            if 4 <= len(content) <= 80:
                upsert_fact(
                    user_id,
                    content,
                    category=cat,
                    group_id=group_id,
                    user_name=user_name,
                    confidence=0.82,
                    source="auto",
                )
    except Exception as exc:
        print(f"[muse-memory] extract failed ({user_id}): {exc}", flush=True)
    finally:
        with _BUF_LOCK:
            _EXTRACTING.discard(user_id)


def _gc_memory_buffers(now: float) -> None:
    if len(_LAST_EXTRACT) > 500:
        stale = [k for k, ts in _LAST_EXTRACT.items() if now - ts > 86400 and k not in _EXTRACTING]
        for k in stale:
            _LAST_EXTRACT.pop(k, None)
            if not _MSG_BUF.get(k):
                _MSG_BUF.pop(k, None)
    if len(_MSG_BUF) > 500:
        stale_buf = [k for k in list(_MSG_BUF.keys()) if k not in _EXTRACTING and k not in _LAST_EXTRACT]
        for k in stale_buf[: max(0, len(_MSG_BUF) - 300)]:
            _MSG_BUF.pop(k, None)


def observe_message(
    group_id: str,
    user_id: str,
    user_name: str,
    text: str,
    *,
    async_extract: bool = True,
    defer_extract: bool = False,
) -> None:
    """无阻塞记录用户有意义发言，每累计 5 条且过冷却后后台提炼长期人物记忆。

    defer_extract=True 时仅入缓冲、不在当前这一秒抢占主对话的模型并发额度（防严格并发接口 429）。
    """
    uid = str(user_id or "").strip()
    clean = str(text or "").strip()
    if not uid or len(clean) < 8 or clean.startswith("/") or "http://" in clean or "https://" in clean:
        return
    now = time.time()
    to_run: list[str] | None = None
    with _BUF_LOCK:
        _gc_memory_buffers(now)
        buf = _MSG_BUF.setdefault(uid, [])
        buf.append(clean[:120])
        if len(buf) > 10:
            del buf[:-10]
        last_t = _LAST_EXTRACT.get(uid, 0.0)
        if (not defer_extract) and len(buf) >= 5 and (now - last_t) >= 180 and uid not in _EXTRACTING:
            to_run = list(buf)
            buf.clear()
            _LAST_EXTRACT[uid] = now
            _EXTRACTING.add(uid)
    if to_run:
        if async_extract:
            _get_extract_pool().submit(_extract_facts_worker, group_id, uid, user_name or uid, to_run)
        else:
            _extract_facts_worker(group_id, uid, user_name or uid, to_run)


_EXTRACT_POOL: Any = None


def _get_extract_pool():
    global _EXTRACT_POOL
    if _EXTRACT_POOL is None:
        import concurrent.futures

        _EXTRACT_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="muse-mem")
    return _EXTRACT_POOL
