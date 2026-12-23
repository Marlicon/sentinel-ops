"""Agent 运行状态的唯一持久化入口（按 session_id）。

与 LangGraph 的 checkpoint 分工：
- 本模块保存业务可查询的 ``AgentState``（trace、plan、answer、scope 等），
  供 ``/tasks``、对话、回放、整改、报告与审批读取，服务重启后仍可读；
- LangGraph ``SqliteSaver`` 只负责图内 checkpoint 与 ``interrupt`` 恢复，
  以 ``thread_id`` 定位，不用作业务状态查询入口。

旧 ``InMemoryCheckpointer`` 已删除：它只在进程内有效，却承担了跨模块状态读取，
重启后 trace/replay/审批恢复都会丢失。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from threading import Lock

from app.common import data_paths
from app.domain.agent import AgentState

ROOT = Path(__file__).resolve().parents[3]
DB_PATH = data_paths.AGENT_RUNS_DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_state (
    session_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL,
    turn_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
)
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class RunStateStore:
    """按 session_id 持久化 AgentState；线程安全靠一把锁 + 每次操作短连接。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else DB_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        with sqlite3.connect(str(self.path)) as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        conn.execute(SCHEMA)
        return conn

    def save(self, state: AgentState) -> None:
        payload = state.model_dump_json()
        now = _now()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO run_state(session_id, state_json, turn_id, updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                "state_json=excluded.state_json, turn_id=excluded.turn_id, updated_at=excluded.updated_at",
                (state.session_id, payload, int(state.turn_id or 0), now),
            )
            conn.commit()

    def load(self, session_id: str) -> AgentState | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM run_state WHERE session_id=?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            return AgentState.model_validate_json(row["state_json"])
        except ValueError:
            return None

    def get_snapshot(self, session_id: str) -> dict | None:
        state = self.load(session_id)
        return json.loads(state.model_dump_json()) if state else None

    def next_turn(self, session_id: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT turn_id FROM run_state WHERE session_id=?", (session_id,)
            ).fetchone()
        if row is None:
            return 0
        return int(row["turn_id"] or 0) + 1

    def delete(self, session_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM run_state WHERE session_id=?", (session_id,))
            conn.commit()


run_state_store = RunStateStore()
