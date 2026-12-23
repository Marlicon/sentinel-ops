"""Agent task session 的租户归属（chat 会话另有 conversation.tenant）。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from threading import Lock

ROOT = Path(__file__).resolve().parents[3]
DB_PATH = ROOT / "data" / "agent_sessions.sqlite"
_LOCK = Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS session_owner (
  session_id TEXT PRIMARY KEY,
  tenant TEXT NOT NULL,
  created_at TEXT NOT NULL
)
"""


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(_SCHEMA)
    return conn


def register(session_id: str, tenant: str) -> None:
    with _LOCK, _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO session_owner(session_id, tenant, created_at) VALUES(?,?,?)",
            (session_id, tenant, datetime.now().isoformat(timespec="seconds")),
        )


def owner(session_id: str) -> str | None:
    with _LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT tenant FROM session_owner WHERE session_id=?", (session_id,)
        ).fetchone()
    return row[0] if row else None


def can_access(session_id: str, tenant: str | None) -> bool:
    from app.api.chat import get_store

    # 软删的 chat 会话对所有入口（含租户内已登记会话）都不可见；
    # 查不到记录的纯 tasks 会话不算删除，继续走原有归属判断。
    if get_store().is_deleted(session_id):
        return False
    if tenant is None:
        return True
    registered = owner(session_id)
    if registered is not None:
        return registered == tenant
    # 旧会话没有登记表记录时回退到 conversation.tenant；新任务会话必须已登记。
    conversation = get_store().get_conversation(session_id, tenant=None)
    if conversation is None:
        return False
    return str(conversation.get("tenant")) == tenant
