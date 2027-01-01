"""群聊长期记忆：把聊天记录索引到 SQLite，问到「还记得上次……」时检索旧消息。"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import chat_log
import llm_client
import storage_utils

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "logs" / "memory.db"
CHAT_DIR = ROOT / "logs" / "chat"
KEEP_DAYS = 120
MAX_RESULTS = 3

TRIGGER = re.compile(r"(还记得|记得|上次|之前|以前|那天|说过|提过|聊过|后来|那个)")
STOP_PHRASES = re.compile(
    r"(你还记得吗|你还记得|还记得吗|还记得|记不记得|记得吗|记得|上次|之前|以前|那天|"
    r"我们|你们|他们|大家|群里|说过|提过|聊过|讲过|问过|发生|什么|怎么|为什么|到底|"
    r"有没有|是不是|那个|这个|那个事|吗|呢|吧|啊|呀|哦|哈|了|的|地|得|吗)"
)
SPLIT = re.compile(r"[^\u4e00-\u9fa5A-Za-z0-9]+")


def log(message: str) -> None:
    print(f"[memory] {message}", flush=True)


_DB_LOCK = threading.RLock()
_INITIALIZED_DBS: set[str] = set()
_FTS_AVAILABLE: dict[str, bool] = {}


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db_key = str(DB_PATH.resolve())
    need_init = (db_key not in _INITIALIZED_DBS) or (not DB_PATH.exists())
    conn = sqlite3.connect(DB_PATH, timeout=15)
    storage_utils.configure_sqlite_conn(conn, timeout_ms=15000)
    if need_init:
        with _DB_LOCK:
            if (db_key not in _INITIALIZED_DBS) or (not DB_PATH.exists()):
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except Exception:
                    pass
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        id INTEGER PRIMARY KEY,
                        ts INTEGER NOT NULL,
                        group_id TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        name TEXT,
                        text TEXT NOT NULL,
                        UNIQUE(group_id, ts, user_id, text)
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_group_ts ON messages(group_id, ts)")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS summaries (
                        group_id TEXT PRIMARY KEY,
                        text TEXT NOT NULL,
                        source_ts INTEGER NOT NULL,
                        updated_ts INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS index_state (
                        path TEXT PRIMARY KEY,
                        mtime REAL NOT NULL,
                        size INTEGER NOT NULL,
                        updated_ts INTEGER NOT NULL,
                        offset INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                # 兼容老库补充 offset 列
                try:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(index_state)").fetchall()}
                    if "offset" not in cols:
                        conn.execute("ALTER TABLE index_state ADD COLUMN offset INTEGER NOT NULL DEFAULT 0")
                except Exception:
                    pass
                # 启用 SQLite FTS5 trigram 全文索引与触发器（大幅加速 recall 检索）
                fts_ok = False
                try:
                    conn.execute(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                            text,
                            content='messages',
                            content_rowid='id',
                            tokenize='trigram'
                        )
                        """
                    )
                    conn.executescript(
                        """
                        CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                            INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
                        END;
                        CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                            INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text);
                        END;
                        """
                    )
                    # 若主表已有数据而 FTS 为空则做一次 rebuild
                    msg_cnt = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
                    if msg_cnt > 0:
                        fts_cnt = int(conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0])
                        if fts_cnt == 0:
                            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
                    fts_ok = True
                except Exception:
                    fts_ok = False
                conn.commit()
                _FTS_AVAILABLE[db_key] = fts_ok
                _INITIALIZED_DBS.add(db_key)
    return conn


def index_group(group_id: str) -> int:
    safe_gid = chat_log._safe_id(group_id)
    folder = CHAT_DIR / safe_gid
    if not folder.exists():
        folder = CHAT_DIR / str(group_id)
        if not folder.exists():
            return 0
    with closing(_conn()) as conn:
        state_rows = conn.execute("SELECT path, mtime, size, offset FROM index_state").fetchall()
        seen_state = {str(r[0]): (float(r[1]), int(r[2]), int(r[3] or 0)) for r in state_rows}
        rows: list[tuple[int, str, str, str, str]] = []
        updated_states: list[tuple[str, float, int, int, int]] = []
        now = int(time.time())
        for path in folder.glob("*.jsonl"):
            try:
                st = path.stat()
            except Exception:
                continue
            pkey = str(path.resolve())
            prev = seen_state.get(pkey)
            if prev and abs(prev[0] - st.st_mtime) < 1e-3 and prev[1] == st.st_size:
                continue
            # 文件仅追加时按上次字节偏移增量读取；若被裁剪变小则从头重读
            start_offset = prev[2] if (prev and 0 < prev[2] <= st.st_size) else 0
            try:
                with path.open("rb") as fh:
                    fh.seek(start_offset)
                    chunk = fh.read()
                    new_offset = fh.tell()
                raw_lines = chunk.decode("utf-8", errors="ignore").splitlines()
            except Exception:
                continue
            for line in raw_lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if not isinstance(item, dict):
                    continue
                text = str(item.get("text") or "").strip()
                try:
                    ts = int(item.get("ts") or 0)
                except Exception:
                    ts = 0
                if not text or not ts:
                    continue
                rows.append(
                    (
                        ts,
                        str(group_id),
                        str(item.get("user") or ""),
                        str(item.get("name") or "")[:40],
                        text[:300],
                    )
                )
            updated_states.append((pkey, float(st.st_mtime), int(st.st_size), now, new_offset))
        if not rows and not updated_states:
            return 0
        before_cnt = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        if rows:
            conn.executemany(
                "INSERT OR IGNORE INTO messages (ts, group_id, user_id, name, text) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
        after_cnt = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        inserted = max(0, after_cnt - before_cnt)
        if updated_states:
            conn.executemany(
                "INSERT OR REPLACE INTO index_state (path, mtime, size, updated_ts, offset) VALUES (?, ?, ?, ?, ?)",
                updated_states,
            )
        conn.commit()
    return inserted


def index_all() -> int:
    if not CHAT_DIR.exists():
        return 0
    total = 0
    for folder in CHAT_DIR.iterdir():
        if folder.is_dir():
            try:
                total += index_group(folder.name)
            except Exception as exc:
                log(f"index failed {folder.name[:8]}: {exc}")
    prune()
    return total


def prune() -> None:
    cutoff = int(time.time()) - KEEP_DAYS * 86400
    try:
        with closing(_conn()) as conn:
            conn.execute("DELETE FROM messages WHERE ts < ?", (cutoff,))
            # 清理已被 chat_log.cleanup() 删除的过期 JSONL 路径记录
            stale_paths = [
                r[0]
                for r in conn.execute("SELECT path FROM index_state").fetchall()
                if r[0] and not Path(str(r[0])).exists()
            ]
            if stale_paths:
                conn.executemany("DELETE FROM index_state WHERE path = ?", [(p,) for p in stale_paths])
            conn.commit()
    except Exception:
        pass


def keywords(text: str) -> list[str]:
    """将口语停用词替换为空格后再切分，避免跨词粘连导致 SQL LIKE 查不到。"""
    if not text:
        return []
    spaced = STOP_PHRASES.sub(" ", str(text))
    raw_parts = [p.strip() for p in SPLIT.split(spaced) if len(p.strip()) >= 2]
    result: list[str] = []

    def add(tok: str) -> None:
        if len(tok) >= 2 and tok not in result:
            result.append(tok)

    for part in raw_parts:
        add(part[:8])
        # 长中文串补充切分 2 字词，提升召回率（含 3 字粘连词如「魂土掉」->「魂土」「土掉」）
        if re.fullmatch(r"[\u4e00-\u9fa5]{3,}", part):
            add(part[:2])
            if len(part) >= 4:
                add(part[2:4])
            if len(part) >= 3:
                add(part[-2:])
    return result[:6]


def recall(group_id: str, text: str, limit: int = MAX_RESULTS) -> str:
    if not text or not TRIGGER.search(text):
        return ""
    words = keywords(text)
    if not words:
        return ""
    cutoff = int(time.time()) - KEEP_DAYS * 86400
    gid = chat_log._safe_id(group_id)
    rows = []
    db_key = str(DB_PATH.resolve())
    try:
        with closing(_conn()) as conn:
            # 3 字及以上关键词优先走 FTS5 trigram 索引，2 字词走 LIKE 兜底保证高召回
            long_words = [w for w in words if len(w) >= 3]
            if _FTS_AVAILABLE.get(db_key) and long_words and len(long_words) == len(words):
                fts_q = " OR ".join('"' + w.replace('"', '""') + '"' for w in long_words)
                rows = conn.execute(
                    """
                    SELECT m.ts, m.name, m.text
                    FROM messages_fts f
                    JOIN messages m ON m.id = f.rowid
                    WHERE messages_fts MATCH ? AND m.group_id IN (?, ?) AND m.ts >= ?
                    ORDER BY m.ts DESC LIMIT 80
                    """,
                    (fts_q, str(group_id), gid, cutoff),
                ).fetchall()
            else:
                clauses = " OR ".join("text LIKE ?" for _ in words)
                params = [str(group_id), gid, cutoff] + [f"%{word}%" for word in words]
                rows = conn.execute(
                    f"SELECT ts, name, text FROM messages WHERE group_id IN (?, ?) AND ts >= ? AND ({clauses}) "
                    "ORDER BY ts DESC LIMIT 80",
                    params,
                ).fetchall()
    except Exception as exc:
        log(f"recall failed: {exc}")
        return ""

    scored = []
    for ts, name, content in rows:
        hits = sum(1 for word in words if word in content)
        if not hits:
            continue
        scored.append((hits, ts, name or "群友", content))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

    lines = []
    for _, ts, name, content in scored[:limit]:
        day = time.strftime("%m-%d", time.localtime(ts))
        lines.append(f"{day} {name}：{content[:70]}")
    return "\n".join(lines)


def recent_summary(group_id: str) -> str:
    try:
        gid = chat_log._safe_id(group_id)
        with closing(_conn()) as conn:
            row = conn.execute(
                "SELECT text FROM summaries WHERE group_id IN (?, ?) ORDER BY updated_ts DESC LIMIT 1",
                (str(group_id), gid),
            ).fetchone()
        return str(row[0]) if row else ""
    except Exception:
        return ""


def update_summary(group_id: str, force: bool = False) -> str:
    if not llm_client.api_key():
        return ""
    gid = chat_log._safe_id(group_id)
    with closing(_conn()) as conn:
        row = conn.execute(
            "SELECT source_ts, updated_ts FROM summaries WHERE group_id = ?",
            (gid,),
        ).fetchone()
        since = int(row[0]) if row else 0
        if row and not force and time.time() - int(row[1] or 0) < 1800:
            return ""
        rows = conn.execute(
            "SELECT ts, name, text FROM messages WHERE group_id IN (?, ?) AND ts > ? ORDER BY ts DESC LIMIT 80",
            (str(group_id), gid, since),
        ).fetchall()
    if not rows or (len(rows) < 20 and not force):
        return ""
    rows = list(reversed(rows))
    convo = "\n".join(f"{name or '群友'}：{text[:80]}" for _, name, text in rows[-60:])
    prompt = (
        "把下面这段群聊压成两句中文，保留正在聊的话题、约定和结论，不写人名，不用列表。"
        "只输出这两句话。\n\n" + convo
    )
    try:
        text, _ = llm_client.chat_completion(
            [{"role": "user", "content": prompt}],
            source="memory",
            model_role="fast",
            temperature=0.3,
            max_tokens=120,
            timeout=35,
        )
        text = re.sub(r"\s+", " ", str(text or "")).strip()[:160]
        if not text:
            return ""
        with closing(_conn()) as conn:
            conn.execute(
                "INSERT INTO summaries (group_id, text, source_ts, updated_ts) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(group_id) DO UPDATE SET text=excluded.text, source_ts=excluded.source_ts, updated_ts=excluded.updated_ts",
                (gid, text, int(rows[-1][0]), int(time.time())),
            )
            conn.commit()
        return text
    except Exception as exc:
        log(f"summary failed: {exc}")
        return ""


def update_all_summaries() -> None:
    if not CHAT_DIR.exists():
        return
    for folder in CHAT_DIR.iterdir():
        if folder.is_dir():
            try:
                update_summary(folder.name)
            except Exception as exc:
                log(f"summary failed {folder.name[:8]}: {exc}")


def reset() -> None:
    db_key = str(DB_PATH.resolve())
    with _DB_LOCK:
        _INITIALIZED_DBS.discard(db_key)
        _FTS_AVAILABLE.pop(db_key, None)
    try:
        DB_PATH.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(str(DB_PATH) + suffix).unlink(missing_ok=True)
    except Exception:
        pass
