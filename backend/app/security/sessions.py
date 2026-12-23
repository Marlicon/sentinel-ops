"""项目二服务端会话存储。

浏览器只保存随机会话 token，数据库只保存它的 SHA-256；CSRF token 放在会话行里。
会话表是项目二自身的运行数据，不承载业务主数据。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe

ROOT = Path(__file__).resolve().parents[3]
DB_PATH = ROOT / "data" / "auth_sessions.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_session (
    session_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    display_name TEXT NOT NULL,
    enterprise_id TEXT,
    roles_json TEXT NOT NULL,
    project_one_token TEXT,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
)
"""


def _now() -> datetime:
    return datetime.now()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(auth_session)")}
    if "project_one_token" not in columns:
        conn.execute("ALTER TABLE auth_session ADD COLUMN project_one_token TEXT")
    return conn


def create_session(user: dict, ttl_seconds: int, project_one_token: str | None = None) -> tuple[str, str]:
    """创建服务端会话，返回 (浏览器 cookie 值, CSRF token)。"""
    token = token_urlsafe(32)
    csrf_token = token_urlsafe(24)
    now = _now()
    expires = now + timedelta(seconds=ttl_seconds)
    with _connect() as conn:
        conn.execute(
            "INSERT INTO auth_session("
            "session_hash, user_id, username, display_name, enterprise_id, roles_json, project_one_token, "
            "csrf_token, created_at, expires_at, last_seen_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                _hash(token),
                str(user.get("user_id") or ""),
                str(user.get("username") or ""),
                str(user.get("display_name") or user.get("username") or ""),
                str(user["enterprise_id"]) if user.get("enterprise_id") is not None else None,
                json.dumps(list(user.get("roles") or []), ensure_ascii=False),
                project_one_token,
                csrf_token,
                now.isoformat(timespec="seconds"),
                expires.isoformat(timespec="seconds"),
                now.isoformat(timespec="seconds"),
            ),
        )
    return token, csrf_token


def get_session(token: str) -> dict | None:
    """按 cookie/Bearer token 取未过期会话；过期的行顺手删除。"""
    if not token:
        return None
    digest = _hash(token)
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM auth_session WHERE session_hash=?", (digest,)
        ).fetchone()
        if row is None:
            return None
        if datetime.fromisoformat(row["expires_at"]) <= _now():
            conn.execute("DELETE FROM auth_session WHERE session_hash=?", (digest,))
            return None
        return {
            "user_id": row["user_id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "enterprise_id": row["enterprise_id"],
            "roles": json.loads(row["roles_json"] or "[]"),
            "project_one_token": row["project_one_token"],
            "csrf_token": row["csrf_token"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
        }


def delete_session(token: str) -> None:
    if not token:
        return
    with _connect() as conn:
        conn.execute("DELETE FROM auth_session WHERE session_hash=?", (_hash(token),))
