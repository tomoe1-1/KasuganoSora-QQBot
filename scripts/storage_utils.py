"""统一线程安全存储工具：原子 JSON/文本落盘、尾部 JSONL 读取与 SQLite PRAGMA 配置。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

_IO_LOCK = threading.RLock()


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def atomic_write_json(path: Path, data: Any, *, indent: int = 2, trailing_newline: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=indent) + ("\n" if trailing_newline else "")
    with _IO_LOCK:
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _IO_LOCK:
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)


def tail_jsonl(path: Path, *, limit: int = 100, max_read_bytes: int = 1024 * 1024) -> list[dict[str, Any]]:
    """安全从文件尾部寻址读取 JSONL，跳过首行残片与损坏行。"""
    if not path.exists():
        return []
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            start = max(0, size - max_read_bytes)
            fh.seek(start)
            raw = fh.read()
        lines = raw.decode("utf-8", errors="ignore").splitlines()
        if start > 0 and lines:
            lines = lines[1:]
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for ln in reversed(lines[-max(1, limit * 2) :]):
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                out.append(obj)
                if len(out) >= limit:
                    break
        except Exception:
            continue
    return out


def configure_sqlite_conn(conn: sqlite3.Connection, *, timeout_ms: int = 15000) -> None:
    """应用统一连接级 PRAGMA（每次建连均需设置 synchronous 与 temp_store）。"""
    try:
        conn.execute(f"PRAGMA busy_timeout={int(timeout_ms)}")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
    except Exception:
        pass
