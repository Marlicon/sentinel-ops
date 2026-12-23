"""报告与导出记录存储（批次三 T018）。

两张表：``report_doc`` 存冻结后的 ``ReportDoc``（含快照指纹与引用覆盖率），
``report_export`` 存每次导出的文件指纹。导出按 ``(report_id, format, snapshot_digest)``
唯一：同一份快照重复导出返回同一条记录，不会产出第二个文件。

报告号里带快照指纹前缀，所以「同一时间窗重新采集」会得到同一个报告号；
指纹变了就是新报告，旧报告原样留着，版本回溯靠这两张表就够。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from app.report.schema import ReportDoc

ROOT = Path(__file__).resolve().parents[3]
DB_PATH = ROOT / "data" / "reports.db"
EXPORT_DIR = ROOT / "data" / "report_exports"

_LOCK = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_doc(
  report_id TEXT PRIMARY KEY,
  template_id TEXT NOT NULL,
  template_version TEXT NOT NULL,
  title TEXT NOT NULL,
  period_start TEXT,
  period_end TEXT,
  generated_at TEXT NOT NULL,
  generated_by TEXT NOT NULL,
  tenant TEXT NOT NULL DEFAULT 'platform',
  session_id TEXT,
  trace_id TEXT,
  snapshot_digest TEXT NOT NULL,
  citation_coverage REAL NOT NULL,
  unresolved_count INTEGER NOT NULL,
  doc_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS report_export(
  export_id TEXT PRIMARY KEY,
  report_id TEXT NOT NULL,
  format TEXT NOT NULL,
  snapshot_digest TEXT NOT NULL,
  file_name TEXT NOT NULL,
  file_path TEXT NOT NULL,
  file_sha256 TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  UNIQUE(report_id, format, snapshot_digest)
);
CREATE INDEX IF NOT EXISTS idx_report_export_report ON report_export(report_id);
"""


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(report_doc)")}
    if "tenant" not in columns:
        conn.execute(
            "ALTER TABLE report_doc ADD COLUMN tenant TEXT NOT NULL DEFAULT 'platform'"
        )
        conn.commit()
    return conn


@contextmanager
def _session():
    """串行化 + 事务 + 一定关闭连接：报告写入是低频操作，锁比连接池简单可靠。"""
    with _LOCK:
        conn = _connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "report_id": row["report_id"],
        "template_id": row["template_id"],
        "template_version": row["template_version"],
        "title": row["title"],
        "period_start": row["period_start"],
        "period_end": row["period_end"],
        "generated_at": row["generated_at"],
        "generated_by": row["generated_by"],
        "tenant": row["tenant"],
        "session_id": row["session_id"],
        "trace_id": row["trace_id"],
        "snapshot_digest": row["snapshot_digest"],
        "citation_coverage": row["citation_coverage"],
        "unresolved_count": row["unresolved_count"],
        "created_at": row["created_at"],
    }


def save_doc(doc: ReportDoc, tenant: str = "platform") -> dict[str, Any]:
    """落库。同报告号同指纹视为同一次生成，直接返回已有记录。"""
    payload = doc.model_dump_json()
    with _session() as conn:
        existing = conn.execute(
            "SELECT * FROM report_doc WHERE report_id=?", (doc.report_id,)
        ).fetchone()
        if existing is not None:
            if existing["tenant"] != tenant:
                raise ValueError(
                    f"report_id {doc.report_id} already belongs to tenant {existing['tenant']}"
                )
            if existing["snapshot_digest"] != doc.snapshot_digest:
                raise ValueError(
                    f"report_id {doc.report_id} 已存在且快照指纹不同："
                    f"{existing['snapshot_digest']} != {doc.snapshot_digest}"
                )
            return _summary(existing)
        conn.execute(
            "INSERT INTO report_doc(report_id, template_id, template_version, title, period_start, "
            "period_end, generated_at, generated_by, tenant, session_id, trace_id, snapshot_digest, "
            "citation_coverage, unresolved_count, doc_json, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                doc.report_id, doc.template_id, doc.template_version, doc.title,
                doc.period_start, doc.period_end, doc.generated_at, doc.generated_by, tenant,
                doc.session_id, doc.trace_id, doc.snapshot_digest, doc.citation_coverage,
                len(doc.unresolved_refs), payload, _now(),
            ),
        )
        row = conn.execute("SELECT * FROM report_doc WHERE report_id=?", (doc.report_id,)).fetchone()
    return _summary(row)


def get_doc(report_id: str, tenant: str | None = None) -> ReportDoc | None:
    with _session() as conn:
        if tenant is None:
            row = conn.execute(
                "SELECT doc_json FROM report_doc WHERE report_id=?", (report_id,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT doc_json FROM report_doc WHERE report_id=? AND tenant=?",
                (report_id, tenant),
            ).fetchone()
    if row is None:
        return None
    return ReportDoc.model_validate_json(row["doc_json"])


def list_docs(
    *, template_id: str | None = None, limit: int = 50, tenant: str | None = None
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM report_doc"
    params: list[Any] = []
    conditions = []
    if tenant is not None:
        conditions.append("tenant=?")
        params.append(tenant)
    if template_id:
        conditions.append("template_id=?")
        params.append(template_id)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY created_at DESC, report_id DESC LIMIT ?"
    params.append(limit)
    with _session() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_summary(row) for row in rows]


def find_export(report_id: str, fmt: str, snapshot_digest: str) -> dict[str, Any] | None:
    with _session() as conn:
        row = conn.execute(
            "SELECT * FROM report_export WHERE report_id=? AND format=? AND snapshot_digest=?",
            (report_id, fmt, snapshot_digest),
        ).fetchone()
    return dict(row) if row else None


def record_export(
    *,
    export_id: str,
    report_id: str,
    fmt: str,
    snapshot_digest: str,
    file_name: str,
    file_path: str,
    file_sha256: str,
    size: int,
    created_by: str,
) -> dict[str, Any]:
    """写入导出记录；同键已存在时更新文件指纹（重渲染场景），不新增行。"""
    with _session() as conn:
        conn.execute(
            "INSERT INTO report_export(export_id, report_id, format, snapshot_digest, file_name, "
            "file_path, file_sha256, bytes, created_at, created_by) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(report_id, format, snapshot_digest) DO UPDATE SET "
            "file_path=excluded.file_path, file_sha256=excluded.file_sha256, bytes=excluded.bytes",
            (
                export_id, report_id, fmt, snapshot_digest, file_name, file_path,
                file_sha256, size, _now(), created_by,
            ),
        )
        row = conn.execute(
            "SELECT * FROM report_export WHERE report_id=? AND format=? AND snapshot_digest=?",
            (report_id, fmt, snapshot_digest),
        ).fetchone()
    return dict(row)


def get_export(export_id: str) -> dict[str, Any] | None:
    with _session() as conn:
        row = conn.execute("SELECT * FROM report_export WHERE export_id=?", (export_id,)).fetchone()
    return dict(row) if row else None


def list_exports(report_id: str) -> list[dict[str, Any]]:
    with _session() as conn:
        rows = conn.execute(
            "SELECT * FROM report_export WHERE report_id=? ORDER BY created_at DESC, export_id DESC",
            (report_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def export_path(file_name: str) -> Path:
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    return EXPORT_DIR / file_name
