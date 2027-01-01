"""Muse 智能体统一持久化存储层（SQLite WAL 模式，线程安全）。

集中管理五大 Muse 子系统的结构化状态：
1. approvals      —— 「计划 + 审批」高危操作计划单（#P01...）
2. memory_facts   —— 结构化深度人物记忆档案（偏好/事实/约定/备注）
3. muse_tasks     —— 后台异步自主长任务（#M01...）
4. muse_watchers  —— 持续盯梢/监控哨兵（#W01...）
5. side_threads   —— 多线程专题子会话（Side Chats）
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import storage_utils

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "logs" / "muse.db"
_DB_LOCK = threading.RLock()
_INITIALIZED_DBS: set[str] = set()


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db_key = str(DB_PATH.resolve())
    need_init = (db_key not in _INITIALIZED_DBS) or (not DB_PATH.exists())
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    storage_utils.configure_sqlite_conn(conn, timeout_ms=15000)
    if need_init:
        with _DB_LOCK:
            if (db_key not in _INITIALIZED_DBS) or (not DB_PATH.exists()):
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except Exception:
                    pass
                _ensure_schema(conn)
                _INITIALIZED_DBS.add(db_key)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            group_id TEXT NOT NULL,
            requester_id TEXT NOT NULL,
            requester_name TEXT NOT NULL,
            action_type TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            result_text TEXT NOT NULL DEFAULT '',
            decided_by TEXT NOT NULL DEFAULT '',
            created_ts INTEGER NOT NULL,
            expires_ts INTEGER NOT NULL,
            decided_ts INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_approvals_group_status ON approvals(group_id, status);

        CREATE TABLE IF NOT EXISTS memory_facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            group_id TEXT NOT NULL DEFAULT '',
            user_name TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'fact',
            content TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 0.85,
            source TEXT NOT NULL DEFAULT 'auto',
            created_ts INTEGER NOT NULL,
            updated_ts INTEGER NOT NULL,
            UNIQUE(user_id, category, content)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_user ON memory_facts(user_id, updated_ts);

        CREATE TABLE IF NOT EXISTS muse_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            group_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            user_name TEXT NOT NULL,
            goal TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            steps_json TEXT NOT NULL DEFAULT '[]',
            notes_json TEXT NOT NULL DEFAULT '[]',
            result_text TEXT NOT NULL DEFAULT '',
            artifacts_json TEXT NOT NULL DEFAULT '[]',
            created_ts INTEGER NOT NULL,
            updated_ts INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tasks_group_status ON muse_tasks(group_id, status);

        CREATE TABLE IF NOT EXISTS muse_watchers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            group_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            user_name TEXT NOT NULL,
            watch_type TEXT NOT NULL DEFAULT 'search',
            target TEXT NOT NULL,
            label TEXT NOT NULL,
            interval_min INTEGER NOT NULL DEFAULT 120,
            enabled INTEGER NOT NULL DEFAULT 1,
            quiet_start TEXT NOT NULL DEFAULT '23:00',
            quiet_end TEXT NOT NULL DEFAULT '08:00',
            last_check_ts INTEGER NOT NULL DEFAULT 0,
            last_digest TEXT NOT NULL DEFAULT '',
            last_snapshot TEXT NOT NULL DEFAULT '',
            pending_alert TEXT NOT NULL DEFAULT '',
            hit_count INTEGER NOT NULL DEFAULT 0,
            created_ts INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_watchers_enabled ON muse_watchers(enabled, last_check_ts);

        CREATE TABLE IF NOT EXISTS side_threads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            topic TEXT NOT NULL,
            creator_id TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            messages_json TEXT NOT NULL DEFAULT '[]',
            artifacts_json TEXT NOT NULL DEFAULT '[]',
            created_ts INTEGER NOT NULL,
            updated_ts INTEGER NOT NULL,
            UNIQUE(group_id, topic)
        );
        CREATE INDEX IF NOT EXISTS idx_threads_group_active ON side_threads(group_id, active);
        """
    )


def begin_immediate(conn: sqlite3.Connection) -> None:
    """开启跨进程排他写事务，避免多进程（Web 面板 + 机器人）同时写 SQLite 发生竞态。"""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")


def next_code(conn: sqlite3.Connection, table: str, prefix: str) -> str:
    row = conn.execute(f"SELECT COALESCE(MAX(id), 0) AS m FROM {table}").fetchone()
    max_id = int(row["m"] if row else 0)
    seq_val = 0
    try:
        srow = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        if srow:
            seq_val = int(srow["seq"] or 0)
    except Exception:
        pass
    num = max(max_id, seq_val) + 1
    return f"{prefix}{num:02d}"


def json_loads_safe(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def now_ts() -> int:
    return int(time.time())


def overview_counts() -> dict[str, int]:
    """纯只读总览计数，避免 Web 面板 2.5s 高频轮询触发 SQLite 写事务竞争。"""
    with _DB_LOCK, closing(connect()) as conn:
        now = now_ts()
        p_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM approvals WHERE status='pending' AND (expires_ts = 0 OR expires_ts >= ?)",
                (now,),
            ).fetchone()[0]
        )
        t_run = int(conn.execute("SELECT COUNT(*) FROM muse_tasks WHERE status IN ('queued','running','waiting_approval')").fetchone()[0])
        w_on = int(conn.execute("SELECT COUNT(*) FROM muse_watchers WHERE enabled=1").fetchone()[0])
        m_cnt = int(conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0])
        th_on = int(conn.execute("SELECT COUNT(*) FROM side_threads WHERE active=1").fetchone()[0])
        return {
            "pendingApprovals": p_cnt,
            "activeTasks": t_run,
            "activeWatchers": w_on,
            "memoryFacts": m_cnt,
            "activeThreads": th_on,
        }
