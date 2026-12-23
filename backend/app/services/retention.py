"""本地运行数据保留策略。

只清理项目二 Agent 运行数据与派生导出，不触碰业务主数据。
会话/报告/拒收文件按天保留；checkpoint 随会话线程一起清理。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from app.agent.agentic_graph import CHECKPOINT_PATH
from app.agent.conversation import DEFAULT_DB as CONVERSATION_DB
from app.agent.session_registry import DB_PATH as AGENT_SESSION_DB
from app.config import settings
from app.contracts.service import UPLOAD_ROOT
from app.report.store import DB_PATH as REPORT_DB
from app.report.store import EXPORT_DIR
from app.security.sessions import DB_PATH as SESSION_DB


def _cutoff(now: datetime | None, days: int) -> datetime:
    return (now or datetime.now()) - timedelta(days=days)


def purge_expired_sessions(*, db_path: Path = SESSION_DB, now: datetime | None = None,
                           apply: bool = False) -> int:
    if not db_path.exists():
        return 0
    cutoff = (now or datetime.now()).isoformat(timespec="seconds")
    with sqlite3.connect(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM auth_session WHERE expires_at < ?", (cutoff,)).fetchone()[0]
        if apply and count:
            conn.execute("DELETE FROM auth_session WHERE expires_at < ?", (cutoff,))
    return int(count)


def purge_old_conversations(*, db_path: Path = CONVERSATION_DB, checkpoint_db: Path = CHECKPOINT_PATH,
                            cutoff: datetime, apply: bool = False) -> int:
    if not db_path.exists():
        return 0
    stamp = cutoff.isoformat(timespec="seconds")
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT conversation_id, thread_id FROM conversation WHERE updated_at < ?", (stamp,)
        ).fetchall()
        if apply and rows:
            ids = [row[0] for row in rows]
            placeholders = ",".join("?" for _ in ids)
            for table in ("artifact", "conversation_event", "message"):
                conn.execute(f"DELETE FROM {table} WHERE conversation_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM conversation_state WHERE conversation_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM conversation WHERE conversation_id IN ({placeholders})", ids)
            threads = [row[1] for row in rows if row[1]]
            if threads and checkpoint_db.exists():
                marks = ",".join("?" for _ in threads)
                with sqlite3.connect(checkpoint_db) as cp:
                    cp.execute(f"DELETE FROM writes WHERE thread_id IN ({marks})", threads)
                    cp.execute(f"DELETE FROM checkpoints WHERE thread_id IN ({marks})", threads)
    return len(rows)


def purge_old_reports(*, db_path: Path = REPORT_DB, export_dir: Path = EXPORT_DIR,
                      cutoff: datetime, apply: bool = False) -> int:
    if not db_path.exists():
        return 0
    stamp = cutoff.isoformat(timespec="seconds")
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT report_id FROM report_doc WHERE created_at < ?", (stamp,)
        ).fetchall()
        if apply and rows:
            ids = [row[0] for row in rows]
            marks = ",".join("?" for _ in ids)
            exports = conn.execute(
                f"SELECT file_path FROM report_export WHERE report_id IN ({marks})", ids
            ).fetchall()
            for (file_path,) in exports:
                Path(file_path).unlink(missing_ok=True)
            conn.execute(f"DELETE FROM report_export WHERE report_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM report_doc WHERE report_id IN ({marks})", ids)
    return len(rows)


def purge_rejected_uploads(*, upload_root: Path = UPLOAD_ROOT, cutoff: datetime,
                           apply: bool = False) -> int:
    rejected = upload_root / "rejected"
    if not rejected.exists():
        return 0
    threshold = cutoff.timestamp()
    files = [path for path in rejected.rglob("*") if path.is_file() and path.stat().st_mtime < threshold]
    if apply:
        for path in files:
            path.unlink(missing_ok=True)
    return len(files)


def purge_old_task_sessions(*, db_path: Path = AGENT_SESSION_DB, cutoff: datetime,
                            apply: bool = False) -> int:
    if not db_path.exists():
        return 0
    stamp = cutoff.isoformat(timespec="seconds")
    with sqlite3.connect(db_path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM session_owner WHERE created_at < ?", (stamp,)
        ).fetchone()[0]
        if apply and count:
            conn.execute("DELETE FROM session_owner WHERE created_at < ?", (stamp,))
    return int(count)


def run_retention(*, now: datetime | None = None, apply: bool = False) -> dict[str, int]:
    return {
        "sessions": purge_expired_sessions(now=now, apply=apply),
        "conversations": purge_old_conversations(
            cutoff=_cutoff(now, settings.retention_conversation_days), apply=apply
        ),
        "reports": purge_old_reports(
            cutoff=_cutoff(now, settings.retention_report_days), apply=apply
        ),
        "rejected_uploads": purge_rejected_uploads(
            cutoff=_cutoff(now, settings.retention_rejected_upload_days), apply=apply
        ),
        "task_sessions": purge_old_task_sessions(
            cutoff=_cutoff(now, settings.retention_conversation_days), apply=apply
        ),
    }
