"""经验卡 SQLite 治理库：schema、WAL/外键、行映射与 CRUD 原语。

路径：默认 ``data/experience/experience.sqlite``；可用环境变量
``SENTINEL_EXPERIENCE_DB_PATH`` 覆盖（测试传临时库或显式传 ``db_path``）。

治理约束（由 SQLite 自身兜底）：

* ``experience_cards`` 以 ``id = {mechanism_id}:v{version}`` 为主键，
  ``UNIQUE(card_id, version)``；部分唯一索引保证每机制最多一个 ``draft``、
  一个 ``active``；
* ``experience_card_events.version_id`` 外键引用 ``experience_cards(id)`` 且
  ``ON DELETE RESTRICT``；应用不提供任何删除方法，版本不可物理删除；
* ``experience_card_usage`` 为 P3 使用记录（不设外键：停用/无卡时也可留痕）；
* 每次连接开启 ``PRAGMA foreign_keys=ON``、``journal_mode=WAL``、
  ``busy_timeout``；所有写操作在 ``BEGIN IMMEDIATE`` 事务里完成。

本模块不实现状态机；状态转换与审计语义在 ``app.experience.service``。
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.experience.schemas import (
    CARD_STATUSES,
    DEFAULT_DB_PATH,
    ExperienceError,
    canonical_json,
    utc_now,
)

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS experience_cards (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL,
    mechanism_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'disabled', 'archived')),
    title TEXT NOT NULL,
    applicable_scenario TEXT NOT NULL,
    diagnosis_hints TEXT NOT NULL,
    recommended_actions TEXT NOT NULL,
    precautions TEXT NOT NULL,
    action_stats TEXT NOT NULL,
    metric_ids TEXT NOT NULL,
    sources TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    data_insufficient INTEGER NOT NULL DEFAULT 0 CHECK (data_insufficient IN (0, 1)),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    published_by TEXT,
    published_at TEXT,
    data_version TEXT NOT NULL,
    as_of TEXT NOT NULL,
    source_case_count INTEGER NOT NULL DEFAULT 0,
    outcome_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE (card_id, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_experience_cards_one_draft
    ON experience_cards (mechanism_id) WHERE status = 'draft';

CREATE UNIQUE INDEX IF NOT EXISTS ux_experience_cards_one_active
    ON experience_cards (mechanism_id) WHERE status = 'active';

CREATE INDEX IF NOT EXISTS ix_experience_cards_status
    ON experience_cards (status);

CREATE INDEX IF NOT EXISTS ix_experience_cards_card_id
    ON experience_cards (card_id, version DESC);

CREATE TABLE IF NOT EXISTS experience_card_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    mechanism_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    from_status TEXT,
    to_status TEXT NOT NULL,
    from_version INTEGER,
    to_version INTEGER,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (version_id) REFERENCES experience_cards (id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS ix_experience_card_events_card_created
    ON experience_card_events (card_id, created_at DESC, event_id DESC);

CREATE INDEX IF NOT EXISTS ix_experience_card_events_version
    ON experience_card_events (version_id, event_id DESC);

CREATE TABLE IF NOT EXISTS experience_card_usage (
    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    turn_id INTEGER NOT NULL DEFAULT 0,
    trace_id TEXT NOT NULL DEFAULT '',
    query TEXT NOT NULL DEFAULT '',
    returned INTEGER NOT NULL DEFAULT 1 CHECK (returned IN (0, 1)),
    disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
    source TEXT NOT NULL DEFAULT 'online',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_experience_card_usage_card_version
    ON experience_card_usage (card_id, version, created_at DESC, usage_id DESC);
"""

#: ``experience_cards`` 的列顺序（INSERT/SELECT 共用）。
CARD_COLUMNS: tuple[str, ...] = (
    "id",
    "card_id",
    "mechanism_id",
    "version",
    "status",
    "title",
    "applicable_scenario",
    "diagnosis_hints",
    "recommended_actions",
    "precautions",
    "action_stats",
    "metric_ids",
    "sources",
    "content_hash",
    "revision",
    "data_insufficient",
    "created_by",
    "created_at",
    "updated_at",
    "published_by",
    "published_at",
    "data_version",
    "as_of",
    "source_case_count",
    "outcome_count",
)

#: 以 JSON 文本落库的列。
JSON_CARD_FIELDS: tuple[str, ...] = (
    "diagnosis_hints",
    "recommended_actions",
    "precautions",
    "action_stats",
    "metric_ids",
    "sources",
)


# ---------------------------------------------------------------------------
# 路径 / 连接 / schema
# ---------------------------------------------------------------------------


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """解析治理库路径：显式参数 → 环境变量 → 默认 ``data/experience``。"""

    if db_path is not None:
        return Path(db_path)
    raw = os.getenv("SENTINEL_EXPERIENCE_DB_PATH", "").strip()
    return Path(raw) if raw else DEFAULT_DB_PATH


def db_exists(db_path: str | Path | None = None) -> bool:
    return resolve_db_path(db_path).exists()


def _configure(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        # 只读介质上 WAL 设置失败不应阻断只读查询；写入由 init_db 负责。
        pass
    try:
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.OperationalError:
        pass


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)


def init_db(db_path: str | Path | None = None) -> Path:
    """创建目录/库/表/索引并启用 WAL；返回解析后的绝对路径。"""

    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    try:
        _configure(conn)
        _ensure_schema(conn)
    finally:
        conn.close()
    return path


@contextmanager
def read_connection(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """只读查询连接（库文件必须已存在；不会隐式创建空库）。"""

    path = resolve_db_path(db_path)
    if not path.exists():
        raise FileNotFoundError(str(path))
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    try:
        _configure(conn)
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """写事务：确保 schema，``BEGIN IMMEDIATE``，异常回滚，正常提交。"""

    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    try:
        _configure(conn)
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1", (table,)
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# experience_cards 行映射 / CRUD
# ---------------------------------------------------------------------------


def _dump_json_field(field: str, value: Any) -> str:
    if field in ("diagnosis_hints", "precautions", "metric_ids", "recommended_actions"):
        if value is None:
            value = []
    elif field in ("sources", "action_stats") and value is None:
        value = {}
    return canonical_json(value)


def card_to_db_values(card: dict[str, Any]) -> tuple[Any, ...]:
    values: list[Any] = []
    for column in CARD_COLUMNS:
        value = card.get(column)
        if column in JSON_CARD_FIELDS:
            values.append(_dump_json_field(column, value))
        elif column == "data_insufficient":
            values.append(1 if value else 0)
        else:
            values.append(value)
    return tuple(values)


def row_to_card(row: sqlite3.Row) -> dict[str, Any]:
    card: dict[str, Any] = {column: row[column] for column in CARD_COLUMNS}
    for field in JSON_CARD_FIELDS:
        raw = card.get(field)
        if raw is None or raw == "":
            card[field] = [] if field in ("diagnosis_hints", "recommended_actions", "precautions", "metric_ids") else {}
        else:
            card[field] = json.loads(raw)
    card["data_insufficient"] = bool(row["data_insufficient"])
    return card


def insert_card(conn: sqlite3.Connection, card: dict[str, Any]) -> None:
    placeholders = ", ".join("?" for _ in CARD_COLUMNS)
    columns = ", ".join(CARD_COLUMNS)
    conn.execute(
        f"INSERT INTO experience_cards ({columns}) VALUES ({placeholders})",
        card_to_db_values(card),
    )


def update_card(conn: sqlite3.Connection, card: dict[str, Any]) -> None:
    """按完整行更新（除主键 id 外的全部列）；卡内全部字段须已就位。"""

    columns = [column for column in CARD_COLUMNS if column != "id"]
    assignments = ", ".join(f"{column} = ?" for column in columns)
    values = card_to_db_values(card)
    id_index = CARD_COLUMNS.index("id")
    payload = values[:id_index] + values[id_index + 1 :] + (card["id"],)
    conn.execute(f"UPDATE experience_cards SET {assignments} WHERE id = ?", payload)


def fetch_card_row(conn: sqlite3.Connection, card_version_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM experience_cards WHERE id = ?", (card_version_id,)
    ).fetchone()


def fetch_card_rows(
    conn: sqlite3.Connection, statuses: list[str] | tuple[str, ...] | None = None
) -> list[sqlite3.Row]:
    if statuses:
        placeholders = ", ".join("?" for _ in statuses)
        return conn.execute(
            f"SELECT * FROM experience_cards WHERE status IN ({placeholders})",
            tuple(statuses),
        ).fetchall()
    return conn.execute("SELECT * FROM experience_cards").fetchall()


def fetch_versions_for_mechanism(
    conn: sqlite3.Connection, mechanism_id: str
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM experience_cards WHERE mechanism_id = ? ORDER BY version DESC",
        (mechanism_id,),
    ).fetchall()


def fetch_card_by_status(
    conn: sqlite3.Connection, mechanism_id: str, status: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM experience_cards WHERE mechanism_id = ? AND status = ? "
        "ORDER BY version DESC LIMIT 1",
        (mechanism_id, status),
    ).fetchone()


def fetch_latest_row(conn: sqlite3.Connection, mechanism_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM experience_cards WHERE mechanism_id = ? "
        "ORDER BY version DESC LIMIT 1",
        (mechanism_id,),
    ).fetchone()


def max_version(conn: sqlite3.Connection, mechanism_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS max_version FROM experience_cards "
        "WHERE mechanism_id = ?",
        (mechanism_id,),
    ).fetchone()
    return int(row["max_version"] or 0)


def counts_by_status(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {status: 0 for status in CARD_STATUSES}
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM experience_cards GROUP BY status"
    ).fetchall()
    for row in rows:
        if row["status"] in counts:
            counts[row["status"]] = int(row["n"])
    counts["total"] = sum(counts[status] for status in CARD_STATUSES)
    return counts


# ---------------------------------------------------------------------------
# experience_card_events
# ---------------------------------------------------------------------------


def append_event(
    conn: sqlite3.Connection,
    *,
    card_id: str,
    version_id: str,
    mechanism_id: str,
    version: int,
    action: str,
    actor: str,
    reason: str = "",
    from_status: str | None = None,
    to_status: str,
    from_version: int | None = None,
    to_version: int | None = None,
    detail: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO experience_card_events "
        "(card_id, version_id, mechanism_id, version, action, actor, reason, "
        "from_status, to_status, from_version, to_version, detail_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            card_id,
            version_id,
            mechanism_id,
            int(version),
            action,
            actor,
            reason,
            from_status,
            to_status,
            from_version,
            to_version,
            canonical_json(detail or {}),
            created_at or utc_now(),
        ),
    )
    return int(cursor.lastrowid or 0)


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    detail_raw = row["detail_json"] or "{}"
    try:
        detail = json.loads(detail_raw)
    except ValueError:
        detail = {}
    return {
        "event_id": row["event_id"],
        "card_id": row["card_id"],
        "version_id": row["version_id"],
        "mechanism_id": row["mechanism_id"],
        "version": row["version"],
        "action": row["action"],
        "actor": row["actor"],
        "reason": row["reason"],
        "from_status": row["from_status"],
        "to_status": row["to_status"],
        "from_version": row["from_version"],
        "to_version": row["to_version"],
        "detail": detail,
        "detail_json": detail_raw,
        "created_at": row["created_at"],
    }


def fetch_history(
    conn: sqlite3.Connection, card_id: str, limit: int | None = None
) -> list[dict[str, Any]]:
    """机制级操作历史，最新在前（created_at DESC, event_id DESC）。"""

    sql = (
        "SELECT * FROM experience_card_events WHERE card_id = ? "
        "ORDER BY created_at DESC, event_id DESC"
    )
    params: tuple[Any, ...] = (card_id,)
    if limit is not None:
        sql += " LIMIT ?"
        params = (card_id, int(limit))
    return [_row_to_event(row) for row in conn.execute(sql, params).fetchall()]


# ---------------------------------------------------------------------------
# experience_card_usage
# ---------------------------------------------------------------------------


def insert_usage(
    conn: sqlite3.Connection,
    *,
    card_id: str,
    version: int,
    session_id: str = "",
    turn_id: int = 0,
    trace_id: str = "",
    query: str = "",
    returned: bool = True,
    disabled: bool = False,
    source: str = "online",
    created_at: str | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO experience_card_usage "
        "(card_id, version, session_id, turn_id, trace_id, query, returned, disabled, "
        "source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(card_id),
            int(version),
            str(session_id or ""),
            int(turn_id or 0),
            str(trace_id or ""),
            str(query or ""),
            1 if returned else 0,
            1 if disabled else 0,
            str(source or "online"),
            created_at or utc_now(),
        ),
    )
    return int(cursor.lastrowid or 0)


def _row_to_usage(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "usage_id": row["usage_id"],
        "card_id": row["card_id"],
        "version": row["version"],
        "session_id": row["session_id"],
        "turn_id": row["turn_id"],
        "trace_id": row["trace_id"],
        "query": row["query"],
        "returned": bool(row["returned"]),
        "disabled": bool(row["disabled"]),
        "source": row["source"],
        "created_at": row["created_at"],
    }


def fetch_usage(
    conn: sqlite3.Connection,
    card_id: str,
    version: int | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """使用记录，最新在前；版本给定时只看该版本。"""

    sql = "SELECT * FROM experience_card_usage WHERE card_id = ?"
    params: list[Any] = [card_id]
    if version is not None:
        sql += " AND version = ?"
        params.append(int(version))
    sql += " ORDER BY created_at DESC, usage_id DESC LIMIT ?"
    params.append(int(limit))
    return [_row_to_usage(row) for row in conn.execute(sql, tuple(params)).fetchall()]


# ---------------------------------------------------------------------------
# 写入异常翻译（供 service 使用）
# ---------------------------------------------------------------------------


def translate_integrity_error(exc: sqlite3.IntegrityError) -> ExperienceError:
    """把并发/唯一约束冲突翻译成 409 领域异常。"""

    return ExperienceError(
        "EXPERIENCE_CONFLICT",
        f"经验卡治理约束冲突：{exc}",
        status_code=409,
        details={"sqlite_error": str(exc)},
    )


__all__ = [
    "CARD_COLUMNS",
    "JSON_CARD_FIELDS",
    "SCHEMA_SQL",
    "SCHEMA_VERSION",
    "append_event",
    "card_to_db_values",
    "counts_by_status",
    "db_exists",
    "fetch_card_by_status",
    "fetch_card_row",
    "fetch_card_rows",
    "fetch_history",
    "fetch_latest_row",
    "fetch_usage",
    "fetch_versions_for_mechanism",
    "init_db",
    "insert_card",
    "insert_usage",
    "max_version",
    "read_connection",
    "resolve_db_path",
    "row_to_card",
    "table_exists",
    "translate_integrity_error",
    "update_card",
    "write_transaction",
]
