"""会话与消息持久化（批次 1：会话骨架）。

会话是 chat-first 工作台的最小单位：一次会话包含多轮消息，每条 assistant 消息可以挂若干工件卡。
数据落 `data/conversations.sqlite`（已被 .gitignore 忽略），刷新页面或重启服务后仍可恢复。

实现只用标准库（sqlite3 / json / uuid），不依赖 pydantic 与 FastAPI，
因此可以在没有安装项目依赖的环境里直接单测。

五张表：
- conversation：会话元信息 + agent 线程指针（thread_id / turn），HITL 恢复靠它找回中断点；
- message：消息流，seq 保证顺序，status 表达 running / awaiting_approval / done / failed；
- artifact：消息产出的结构化工件卡（指标 / 归因 / 草案 / 证据 / 复合任务）。
- conversation_state：最近一轮 AgentState 快照，跨进程恢复 scope 与结论；
- conversation_event：每消息独立递增的 SSE 事件，支持断线续传。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB = ROOT / "data" / "conversations.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation (
    conversation_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL,
    thread_id TEXT,
    turn INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    tenant TEXT NOT NULL DEFAULT 'platform',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message (
    message_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'done',
    meta_json TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifact (
    artifact_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    type TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    evidence_refs_json TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_state (
    conversation_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_event (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_name TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(message_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_message_conv ON message(conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_artifact_conv ON artifact(conversation_id);
CREATE INDEX IF NOT EXISTS idx_artifact_msg ON artifact(message_id);
CREATE INDEX IF NOT EXISTS idx_event_message ON conversation_event(message_id, seq);
"""

_JSON_FIELDS = {"meta_json", "payload_json", "evidence_refs_json"}
_MAX_LIST_LIMIT = 100


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符，配合 ESCAPE '\\' 让 % / _ / \\ 按字面量匹配。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _page_bounds(limit: int, offset: int) -> tuple[int, int]:
    """列表分页边界：limit 收在 0..100，offset 不小于 0，避免负数 LIMIT 变成全量。"""
    try:
        limit_value = int(limit)
    except (TypeError, ValueError):
        limit_value = 20
    try:
        offset_value = int(offset)
    except (TypeError, ValueError):
        offset_value = 0
    return max(0, min(limit_value, _MAX_LIST_LIMIT)), max(0, offset_value)


def _row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    item = dict(row)
    for key in _JSON_FIELDS & set(item):
        raw = item.pop(key)
        item[key.removesuffix("_json")] = json.loads(raw) if raw else None
    return item


class ConversationStore:
    """会话存储。线程安全靠一把进程内锁 + 单连接（与 checkpointer 同策略）。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_DB
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(conversation)")}
        if "tenant" not in columns:
            self._conn.execute(
                "ALTER TABLE conversation ADD COLUMN tenant TEXT NOT NULL DEFAULT 'platform'"
            )
            self._conn.commit()

    # ---------- 会话 ----------

    def create_conversation(
        self, title: str = "", conversation_id: str | None = None, tenant: str = "platform"
    ) -> dict:
        cid = conversation_id or f"conv-{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversation(conversation_id, title, session_id, tenant, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (cid, title, cid, tenant, now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM conversation WHERE conversation_id=?", (cid,)
            ).fetchone()
        return _row(row) or {}

    def get_conversation(self, conversation_id: str, tenant: str | None = None) -> dict | None:
        sql = "SELECT * FROM conversation WHERE conversation_id=? AND status <> 'deleted'"
        params: list[Any] = [conversation_id]
        if tenant is not None:
            sql += " AND tenant=?"
            params.append(tenant)
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return _row(row)

    def is_deleted(self, conversation_id: str) -> bool:
        """仅当会话存在且已软删时返回 True；查不到（如 tasks-only 会话）返回 False。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM conversation WHERE conversation_id=?", (conversation_id,)
            ).fetchone()
        return row is not None and row["status"] == "deleted"

    @staticmethod
    def _conversation_filters(tenant: str | None, query: str | None) -> tuple[str, list[Any]]:
        """列表/计数共用的 WHERE，保证 total 与 items 口径一致。"""
        needle = query.strip() if isinstance(query, str) else ""
        where = ["c.status = 'active'"] if needle else ["c.status <> 'deleted'"]
        params: list[Any] = []
        if tenant is not None:
            where.append("c.tenant = ?")
            params.append(tenant)
        if needle:
            # LOWER 在 SQLite 只折叠 ASCII，正好对应「大小写不敏感的 ASCII 匹配」。
            pattern = f"%{_escape_like(needle.lower())}%"
            where.append(
                "(LOWER(COALESCE(c.title, '')) LIKE ? ESCAPE '\\' OR EXISTS ("
                "SELECT 1 FROM message m WHERE m.conversation_id = c.conversation_id "
                "AND LOWER(COALESCE(m.content, '')) LIKE ? ESCAPE '\\'))"
            )
            params.extend([pattern, pattern])
        return " AND ".join(where), params

    def list_conversations(
        self,
        limit: int = 20,
        tenant: str | None = None,
        offset: int = 0,
        query: str | None = None,
    ) -> list[dict]:
        limit, offset = _page_bounds(limit, offset)
        where, params = self._conversation_filters(tenant, query)
        sql = (
            "SELECT c.* FROM conversation c WHERE "
            + where
            + " ORDER BY c.updated_at DESC, c.created_at DESC, c.conversation_id DESC "
            "LIMIT ? OFFSET ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, [*params, limit, offset]).fetchall()
        return [_row(r) or {} for r in rows]

    def count_conversations(self, tenant: str | None = None, query: str | None = None) -> int:
        where, params = self._conversation_filters(tenant, query)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM conversation c WHERE " + where, params
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def rename_conversation(
        self, conversation_id: str, title: str, tenant: str | None = None
    ) -> dict | None:
        """重命名 active 会话并返回更新后的会话；不存在/已删/跨租户返回 None。"""
        sql = (
            "UPDATE conversation SET title=?, updated_at=? "
            "WHERE conversation_id=? AND status <> 'deleted'"
        )
        params: list[Any] = [title, _now(), conversation_id]
        if tenant is not None:
            sql += " AND tenant=?"
            params.append(tenant)
        with self._lock:
            cursor = self._conn.execute(sql, params)
            self._conn.commit()
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM conversation WHERE conversation_id=?", (conversation_id,)
            ).fetchone()
        return _row(row)

    def delete_conversation(self, conversation_id: str, tenant: str | None = None) -> bool:
        """软删会话（status='deleted'）：保留消息/工件历史，只更新状态与时间。"""
        sql = (
            "UPDATE conversation SET status='deleted', updated_at=? "
            "WHERE conversation_id=? AND status <> 'deleted'"
        )
        params: list[Any] = [_now(), conversation_id]
        if tenant is not None:
            sql += " AND tenant=?"
            params.append(tenant)
        with self._lock:
            cursor = self._conn.execute(sql, params)
            self._conn.commit()
            return cursor.rowcount > 0

    def next_turn(self, conversation_id: str) -> int:
        """分配下一轮 turn，并返回该轮可用的 thread_id。

        thread_id 与 agentic_graph.thread_id_for 保持同一格式，HITL 恢复据此找回中断线程。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT turn FROM conversation WHERE conversation_id=? AND status <> 'deleted'",
                (conversation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"会话不存在: {conversation_id}")
            turn = int(row["turn"]) + 1
            self._conn.execute(
                "UPDATE conversation SET turn=?, thread_id=?, updated_at=? WHERE conversation_id=?",
                (turn, f"{conversation_id}-turn{turn}", _now(), conversation_id),
            )
            self._conn.commit()
        return turn

    def set_title(self, conversation_id: str, title: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE conversation SET title=?, updated_at=? WHERE conversation_id=?",
                (title, _now(), conversation_id),
            )
            self._conn.commit()

    # ---------- 消息 ----------

    def append_message(
        self,
        conversation_id: str,
        role: str,
        content: str = "",
        *,
        status: str = "done",
        meta: dict[str, Any] | None = None,
    ) -> dict:
        message_id = f"msg-{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._lock:
            seq = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM message WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
            self._conn.execute(
                "INSERT INTO message(message_id, conversation_id, seq, role, content, status, "
                "meta_json, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    message_id, conversation_id, seq, role, content, status,
                    json.dumps(meta, ensure_ascii=False) if meta else None, now,
                ),
            )
            self._conn.execute(
                "UPDATE conversation SET updated_at=? WHERE conversation_id=?", (now, conversation_id)
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM message WHERE message_id=?", (message_id,)
            ).fetchone()
        return _row(row) or {}

    def update_message(
        self,
        message_id: str,
        *,
        content: str | None = None,
        status: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict | None:
        fields: list[str] = []
        values: list[Any] = []
        if content is not None:
            fields.append("content=?")
            values.append(content)
        if status is not None:
            fields.append("status=?")
            values.append(status)
        if meta is not None:
            fields.append("meta_json=?")
            values.append(json.dumps(meta, ensure_ascii=False))
        if not fields:
            return self.get_message(message_id)
        values.append(message_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE message SET {', '.join(fields)} WHERE message_id=?", values
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM message WHERE message_id=?", (message_id,)
            ).fetchone()
        return _row(row)

    def get_message(self, message_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM message WHERE message_id=?", (message_id,)
            ).fetchone()
        return _row(row)

    def list_messages(self, conversation_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM message WHERE conversation_id=? ORDER BY seq", (conversation_id,)
            ).fetchall()
        return [_row(r) or {} for r in rows]

    def replace_latest_turn(
        self, conversation_id: str, user_message_id: str, content: str
    ) -> tuple[dict, dict] | None:
        """Replace the latest user/assistant pair while retaining its message IDs and order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM message WHERE conversation_id=? ORDER BY seq DESC LIMIT 2",
                (conversation_id,),
            ).fetchall()
            if (
                len(rows) != 2
                or rows[0]["role"] != "assistant"
                or rows[1]["role"] != "user"
                or rows[1]["message_id"] != user_message_id
                or rows[0]["status"] in {"running", "cancelling", "awaiting_approval"}
            ):
                return None

            user_id = rows[1]["message_id"]
            assistant_id = rows[0]["message_id"]
            now = _now()
            self._conn.execute(
                "UPDATE message SET content=?, status='done' WHERE message_id=?",
                (content, user_id),
            )
            self._conn.execute(
                "UPDATE message SET content='', status='running', meta_json=NULL WHERE message_id=?",
                (assistant_id,),
            )
            self._conn.execute("DELETE FROM artifact WHERE message_id=?", (assistant_id,))
            self._conn.execute("DELETE FROM conversation_event WHERE message_id=?", (assistant_id,))
            self._conn.execute(
                "UPDATE conversation SET updated_at=? WHERE conversation_id=?",
                (now, conversation_id),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM message WHERE message_id IN (?,?) ORDER BY seq",
                (user_id, assistant_id),
            ).fetchall()
        return _row(updated[0]) or {}, _row(updated[1]) or {}

    def append_event(
        self,
        conversation_id: str,
        message_id: str,
        event_name: str,
        payload: dict[str, Any],
    ) -> dict:
        """Persist a per-message ordered event before it is sent over SSE."""
        with self._lock:
            seq = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM conversation_event WHERE message_id=?",
                (message_id,),
            ).fetchone()[0]
            data = {
                **payload,
                "conversation_id": conversation_id,
                "message_id": message_id,
                "seq": seq,
            }
            self._conn.execute(
                "INSERT INTO conversation_event(conversation_id, message_id, seq, event_name, "
                "payload_json, created_at) VALUES(?,?,?,?,?,?)",
                (
                    conversation_id,
                    message_id,
                    seq,
                    event_name,
                    json.dumps(data, ensure_ascii=False),
                    _now(),
                ),
            )
            self._conn.commit()
        return {"event": event_name, "payload": data}

    def list_events(
        self, conversation_id: str, message_id: str, *, after_seq: int = 0, limit: int = 500
    ) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_name, payload_json FROM conversation_event "
                "WHERE conversation_id=? AND message_id=? AND seq>? ORDER BY seq LIMIT ?",
                (conversation_id, message_id, after_seq, limit),
            ).fetchall()
        return [
            {"event": row["event_name"], "payload": json.loads(row["payload_json"])}
            for row in rows
        ]

    def has_event(self, message_id: str, event_name: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM conversation_event WHERE message_id=? AND event_name=? LIMIT 1",
                (message_id, event_name),
            ).fetchone()
        return row is not None

    # ---------- 工件 ----------

    def append_artifact(
        self,
        conversation_id: str,
        message_id: str,
        type: str,
        title: str = "",
        payload: dict[str, Any] | None = None,
        evidence_refs: list[str] | None = None,
    ) -> dict:
        artifact_id = f"art-{uuid.uuid4().hex[:12]}"
        with self._lock:
            self._conn.execute(
                "INSERT INTO artifact(artifact_id, conversation_id, message_id, type, title, "
                "payload_json, evidence_refs_json, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    artifact_id, conversation_id, message_id, type, title,
                    json.dumps(payload or {}, ensure_ascii=False),
                    json.dumps(evidence_refs or [], ensure_ascii=False),
                    _now(),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM artifact WHERE artifact_id=?", (artifact_id,)
            ).fetchone()
        return _row(row) or {}

    def replace_artifacts(
        self,
        conversation_id: str,
        message_id: str,
        cards: list[dict[str, Any]],
    ) -> list[dict]:
        """按消息替换工件集（同事务），用于审批恢复与重放，避免重复卡。"""
        now = _now()
        ids: list[str] = []
        with self._lock:
            self._conn.execute("DELETE FROM artifact WHERE message_id=?", (message_id,))
            for card in cards:
                artifact_id = f"art-{uuid.uuid4().hex[:12]}"
                ids.append(artifact_id)
                self._conn.execute(
                    "INSERT INTO artifact(artifact_id, conversation_id, message_id, type, title, "
                    "payload_json, evidence_refs_json, created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        artifact_id,
                        conversation_id,
                        message_id,
                        str(card.get("type") or ""),
                        str(card.get("title") or ""),
                        json.dumps(card.get("payload") or {}, ensure_ascii=False),
                        json.dumps(card.get("evidence_refs") or [], ensure_ascii=False),
                        now,
                    ),
                )
            self._conn.commit()
            rows = self._conn.execute(
                "SELECT * FROM artifact WHERE message_id=? ORDER BY created_at, artifact_id",
                (message_id,),
            ).fetchall()
        return [_row(row) or {} for row in rows]

    def list_artifacts(self, conversation_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM artifact WHERE conversation_id=? ORDER BY created_at, artifact_id",
                (conversation_id,),
            ).fetchall()
        return [_row(r) or {} for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- 会话状态（跨重启延续 scope / 确认结论） ----------

    def save_state(self, conversation_id: str, state: dict[str, Any]) -> None:
        """落最近一轮 AgentState 快照。

        进程内 checkpointer 重启即空，scope 与已确认结论要靠这张表续上；
        只存 AgentState，不存 LangGraph 线程快照（那边由 SqliteSaver 负责）。
        """
        payload = json.dumps(state, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversation_state(conversation_id, state_json, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(conversation_id) DO UPDATE SET "
                "state_json=excluded.state_json, updated_at=excluded.updated_at",
                (conversation_id, payload, _now()),
            )
            self._conn.commit()

    def load_state(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM conversation_state WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
        if row is None or not row["state_json"]:
            return None
        return json.loads(row["state_json"])
