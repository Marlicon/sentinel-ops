"""合同域存储（批次二 T007）。

三张表，唯一性约束就是业务规则：

- ``contract_document``：一份合同一行，``contract_no`` 全局唯一；
- ``contract_version``：``(document_id, version)`` 唯一，``sha256`` 全局唯一（同一文件不重复入库）；
- ``contract_clause``：``(version_id, clause_no)`` 唯一，条款顺序用 ``sort_key`` 固化，
  不依赖字符串排序（"10.2" 按字典序会排到 "2.1" 前面）。

表格不作为独立表：解析出的表格整块存在版本的 ``tables_json`` 里。
表格是原子的（SLA 指标表、赔付阶梯拆开就失去意义），T009 建索引时按块消费，
不需要再回读原始文件重新解析。

存储实现只用标准库，可在没有第三方依赖的环境里单测。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

from app.common import data_paths

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB = data_paths.CONTRACTS_DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS contract_document (
    document_id TEXT PRIMARY KEY,
    contract_no TEXT NOT NULL UNIQUE,
    customer_id TEXT,
    customer_name TEXT NOT NULL DEFAULT '',
    tenant TEXT NOT NULL DEFAULT 'default',
    doc_type TEXT NOT NULL DEFAULT 'MAIN',
    confidentiality TEXT NOT NULL DEFAULT '内部',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contract_version (
    version_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    version TEXT NOT NULL,
    doc_type TEXT NOT NULL DEFAULT 'MAIN',
    effective_from TEXT,
    effective_to TEXT,
    page_count INTEGER NOT NULL DEFAULT 0,
    source_path TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL UNIQUE,
    created_by TEXT NOT NULL DEFAULT '',
    parse_status TEXT NOT NULL DEFAULT 'PARSED',
    parse_errors_json TEXT,
    tables_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(document_id, version)
);
CREATE TABLE IF NOT EXISTS contract_clause (
    clause_id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL,
    clause_no TEXT NOT NULL,
    article_no INTEGER NOT NULL DEFAULT 0,
    article_title TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    page INTEGER NOT NULL DEFAULT 0,
    sort_key INTEGER NOT NULL DEFAULT 0,
    raw_label TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'explicit',
    confidence REAL NOT NULL DEFAULT 1.0,
    bbox_json TEXT,
    warnings_json TEXT,
    reviewed_by TEXT,
    reviewed_at TEXT,
    review_note TEXT,
    UNIQUE(version_id, clause_no)
);
CREATE TABLE IF NOT EXISTS contract_clause_review (
    review_id TEXT PRIMARY KEY,
    clause_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    before_json TEXT,
    after_json TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contract_delete_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contract_no TEXT NOT NULL,
    tenant TEXT NOT NULL,
    confidentiality TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL,
    trace_id TEXT,
    files_json TEXT,
    deleted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_version_doc ON contract_version(document_id);
CREATE INDEX IF NOT EXISTS idx_clause_version ON contract_clause(version_id, sort_key);
CREATE INDEX IF NOT EXISTS idx_clause_review ON contract_clause_review(clause_id, created_at);
"""

# 解析质量与人工校正字段是后加的：已有库不能要求用户删库重建，用 ALTER TABLE 补齐
_VERSION_COLUMNS = {
    "parse_warnings_json": "TEXT",
    "numbering": "TEXT NOT NULL DEFAULT 'decimal'",
    "quality": "REAL NOT NULL DEFAULT 0",
}
_CLAUSE_COLUMNS = {
    "raw_label": "TEXT NOT NULL DEFAULT ''",
    "source": "TEXT NOT NULL DEFAULT 'explicit'",
    "confidence": "REAL NOT NULL DEFAULT 1.0",
    "bbox_json": "TEXT",
    "warnings_json": "TEXT",
    "reviewed_by": "TEXT",
    "reviewed_at": "TEXT",
    "review_note": "TEXT",
}

_JSON_FIELDS = {
    "parse_errors_json",
    "parse_warnings_json",
    "tables_json",
    "bbox_json",
    "warnings_json",
    "before_json",
    "after_json",
}


class DuplicateFile(Exception):
    """同一份文件（sha256 相同）已经登记过。"""

    def __init__(self, existing: dict) -> None:
        super().__init__(existing.get("version_id", ""))
        self.existing = existing


class VersionConflict(Exception):
    """同一合同同一版本已有内容不同的文件，不静默覆盖。"""

    def __init__(self, existing: dict) -> None:
        super().__init__(existing.get("version_id", ""))
        self.existing = existing


class ClauseNumberConflict(Exception):
    """人工校正的条款号在版本内已被占用。"""

    def __init__(self, clause_no: str) -> None:
        super().__init__(clause_no)
        self.clause_no = clause_no


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    item = dict(row)
    for key in _JSON_FIELDS & set(item):
        raw = item.pop(key)
        item[key.removesuffix("_json")] = json.loads(raw) if raw else None
    item.setdefault("parse_errors", [])
    return item


def _sort_key(clause_no: str, article_no: int) -> int:
    """条款排序键：条号 * 100 + 款号，保证 9.2 排在 10.1 之前。"""
    minor = 0
    _, _, tail = clause_no.partition(".")
    if tail.isdigit():
        minor = int(tail)
    return article_no * 100 + minor


class ContractStore:
    """合同存储。进程内单连接 + 一把锁，与 checkpointer / 会话存储同策略。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_DB
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """给既有库补齐后加的列。

        解析质量与人工校正字段是迭代中新增的，老库不能要求用户删库重建；
        CREATE TABLE IF NOT EXISTS 不会改已存在的表，所以这里显式补列。
        """
        for table, columns in (
            ("contract_version", _VERSION_COLUMNS),
            ("contract_clause", _CLAUSE_COLUMNS),
        ):
            existing = {
                row["name"]
                for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for name, ddl in columns.items():
                if name not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- 合同 ----------

    def upsert_document(
        self,
        contract_no: str,
        *,
        customer_name: str = "",
        customer_id: str | None = None,
        tenant: str = "default",
        doc_type: str = "MAIN",
        confidentiality: str = "内部",
    ) -> dict:
        """合同主记录按合同号去重；客户名等展示字段以最新上传为准。"""
        now = _now()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM contract_document WHERE contract_no=?", (contract_no,)
            ).fetchone()
            if row is None:
                document_id = f"doc-{uuid.uuid4().hex[:12]}"
                self._conn.execute(
                    "INSERT INTO contract_document(document_id, contract_no, customer_id, "
                    "customer_name, tenant, doc_type, confidentiality, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        document_id, contract_no, customer_id, customer_name,
                        tenant, doc_type, confidentiality, now, now,
                    ),
                )
            else:
                document_id = row["document_id"]
                # 主合同先到还是补充协议先到不确定，文档级类型一旦是 MAIN 就不再被补充协议覆盖
                self._conn.execute(
                    "UPDATE contract_document SET customer_name=?, customer_id=COALESCE(?, customer_id), "
                    "doc_type=CASE WHEN ?='MAIN' THEN 'MAIN' ELSE doc_type END, "
                    "confidentiality=?, updated_at=? WHERE document_id=?",
                    (customer_name, customer_id, doc_type, confidentiality, now, document_id),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM contract_document WHERE document_id=?", (document_id,)
            ).fetchone()
        return _row(row) or {}

    def get_document(self, contract_no: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM contract_document WHERE contract_no=?", (contract_no,)
            ).fetchone()
        return _row(row)

    def get_document_by_id(self, document_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM contract_document WHERE document_id=?", (document_id,)
            ).fetchone()
        return _row(row)

    def list_documents(self, q: str = "", tenant: str | None = None, limit: int = 50) -> list[dict]:
        """列表带版本数与最新版本，避免前端逐份再查一次。"""
        sql = [
            "WITH ranked AS (",
            "  SELECT *, ROW_NUMBER() OVER (",
            "    PARTITION BY document_id ORDER BY COALESCE(effective_from, '') DESC, version DESC",
            "  ) AS rn FROM contract_version",
            ")",
            "SELECT d.*, v.version AS latest_version, v.effective_from AS latest_effective_from,",
            "  v.parse_status AS latest_parse_status,",
            "  (SELECT COUNT(*) FROM contract_version x WHERE x.document_id = d.document_id) AS version_count",
            "FROM contract_document d",
            "LEFT JOIN ranked v ON v.document_id = d.document_id AND v.rn = 1",
        ]
        where: list[str] = []
        params: list[Any] = []
        if q:
            where.append("(d.contract_no LIKE ? OR d.customer_name LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%"])
        if tenant:
            where.append("d.tenant = ?")
            params.append(tenant)
        if where:
            sql.append("WHERE " + " AND ".join(where))
        sql.append("ORDER BY d.updated_at DESC, d.contract_no ASC LIMIT ?")
        params.append(limit)
        with self._lock:
            rows = self._conn.execute("\n".join(sql), params).fetchall()
        return [_row(r) or {} for r in rows]

    def delete_document(self, contract_no: str, *, audit: dict[str, Any] | None = None) -> bool:
        """删除合同、版本、条款，并把删除摘要写入本地审计表。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT document_id FROM contract_document WHERE contract_no=?", (contract_no,)
            ).fetchone()
            if row is None:
                return False
            self._conn.execute(
                "DELETE FROM contract_clause_review WHERE version_id IN "
                "(SELECT version_id FROM contract_version WHERE document_id=?)",
                (row["document_id"],),
            )
            self._conn.execute(
                "DELETE FROM contract_clause WHERE version_id IN "
                "(SELECT version_id FROM contract_version WHERE document_id=?)",
                (row["document_id"],),
            )
            self._conn.execute("DELETE FROM contract_version WHERE document_id=?", (row["document_id"],))
            self._conn.execute("DELETE FROM contract_document WHERE document_id=?", (row["document_id"],))
            if audit is not None:
                self._conn.execute(
                    "INSERT INTO contract_delete_audit(contract_no, tenant, confidentiality, actor, "
                    "trace_id, files_json, deleted_at) VALUES(?,?,?,?,?,?,?)",
                    (
                        contract_no,
                        str(audit.get("tenant") or ""),
                        str(audit.get("confidentiality") or ""),
                        str(audit.get("actor") or ""),
                        audit.get("trace_id"),
                        json.dumps(audit.get("files") or [], ensure_ascii=False),
                        datetime.now().isoformat(timespec="seconds"),
                    ),
                )
            self._conn.commit()
        return True

    def list_delete_audit(self, contract_no: str | None = None, limit: int = 50) -> list[dict]:
        with self._lock:
            if contract_no:
                rows = self._conn.execute(
                    "SELECT * FROM contract_delete_audit WHERE contract_no=? "
                    "ORDER BY id DESC LIMIT ?",
                    (contract_no, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM contract_delete_audit ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(row) for row in rows]

    # ---------- 版本 ----------

    def find_version_by_sha(self, sha256: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM contract_version WHERE sha256=?", (sha256,)
            ).fetchone()
        return _row(row)

    def add_version(
        self,
        document_id: str,
        *,
        version: str,
        doc_type: str,
        effective_from: str | None,
        effective_to: str | None,
        page_count: int,
        source_path: str,
        source_name: str,
        sha256: str,
        created_by: str = "",
        parse_status: str = "PARSED",
        parse_errors: list[str] | None = None,
        parse_warnings: list[str] | None = None,
        numbering: str = "decimal",
        quality: float = 0.0,
        tables: list[dict] | None = None,
        clauses: list[dict] | None = None,
    ) -> dict:
        """登记版本与条款。合同号+版本唯一、文件哈希唯一，冲突抛异常而非覆盖。"""
        with self._lock:
            same_file = self._conn.execute(
                "SELECT * FROM contract_version WHERE sha256=?", (sha256,)
            ).fetchone()
            if same_file is not None:
                raise DuplicateFile(_row(same_file) or {})

            same_version = self._conn.execute(
                "SELECT * FROM contract_version WHERE document_id=? AND version=?",
                (document_id, version),
            ).fetchone()
            if same_version is not None:
                raise VersionConflict(_row(same_version) or {})

            version_id = f"ver-{uuid.uuid4().hex[:12]}"
            self._conn.execute(
                "INSERT INTO contract_version(version_id, document_id, version, doc_type, "
                "effective_from, effective_to, page_count, source_path, source_name, sha256, "
                "created_by, parse_status, parse_errors_json, parse_warnings_json, numbering, "
                "quality, tables_json, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    version_id, document_id, version, doc_type, effective_from, effective_to,
                    page_count, source_path, source_name, sha256, created_by, parse_status,
                    json.dumps(parse_errors or [], ensure_ascii=False),
                    json.dumps(parse_warnings or [], ensure_ascii=False),
                    numbering, float(quality or 0.0),
                    json.dumps(tables or [], ensure_ascii=False),
                    _now(),
                ),
            )
            for clause in clauses or []:
                self._conn.execute(
                    "INSERT INTO contract_clause(clause_id, version_id, clause_no, article_no, "
                    "article_title, text, page, sort_key, raw_label, source, confidence, "
                    "bbox_json, warnings_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        f"{version_id}:{clause['clause_no']}", version_id, clause["clause_no"],
                        int(clause.get("article_no") or 0), clause.get("article_title") or "",
                        clause["text"], int(clause.get("page") or 0),
                        _sort_key(clause["clause_no"], int(clause.get("article_no") or 0)),
                        clause.get("raw_label") or "",
                        clause.get("source") or "explicit",
                        # 没给置信度（老调用方）按库表默认值 1.0 走，不写成 0：
                        # 0 会被前端当成「极低置信」，把一条没评过分的条款标成红灯
                        float(clause["confidence"]) if clause.get("confidence") is not None else 1.0,
                        json.dumps(clause.get("bbox"), ensure_ascii=False)
                        if clause.get("bbox") else None,
                        json.dumps(clause.get("warnings") or [], ensure_ascii=False),
                    ),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM contract_version WHERE version_id=?", (version_id,)
            ).fetchone()
        return _row(row) or {}

    def list_versions(self, document_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT v.*, "
                "(SELECT COUNT(*) FROM contract_clause c WHERE c.version_id = v.version_id) AS clause_count "
                "FROM contract_version v WHERE v.document_id=? "
                "ORDER BY COALESCE(v.effective_from, '') ASC, v.version ASC",
                (document_id,),
            ).fetchall()
        return [_row(r) or {} for r in rows]

    def get_version(self, document_id: str, version: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM contract_version WHERE document_id=? AND version=?",
                (document_id, version),
            ).fetchone()
        return _row(row)

    def get_version_detail(self, document_id: str, version: str) -> dict | None:
        """版本详情：元信息 + 条款 + 表格。"""
        item = self.get_version(document_id, version)
        if item is None:
            return None
        item["clauses"] = self.list_clauses(item["version_id"])
        return item

    def covering_versions(self, document_id: str, business_date: str) -> list[dict]:
        """生效区间覆盖业务日期的版本，按生效日期升序。

        只取解析成功的版本：解析失败的版本没有条款，参与版本选择只会给出空依据。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM contract_version WHERE document_id=? AND parse_status='PARSED' "
                "AND COALESCE(effective_from, '') <= ? AND COALESCE(effective_to, '9999-12-31') >= ? "
                "ORDER BY COALESCE(effective_from, '') ASC, version ASC",
                (document_id, business_date, business_date),
            ).fetchall()
        return [_row(r) or {} for r in rows]

    # ---------- 条款 ----------

    def list_clauses(self, version_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM contract_clause WHERE version_id=? ORDER BY sort_key ASC",
                (version_id,),
            ).fetchall()
        return [_row(row) or {} for row in rows]

    def get_clause(self, contract_no: str, version: str, clause_no: str) -> dict | None:
        """条款预览：一次查询带出引用所需的合同号、版本、页码与原文。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT c.*, v.version, v.effective_from, v.effective_to, v.parse_status, "
                "d.contract_no, d.customer_name, d.confidentiality, d.tenant "
                "FROM contract_clause c "
                "JOIN contract_version v ON v.version_id = c.version_id "
                "JOIN contract_document d ON d.document_id = v.document_id "
                "WHERE d.contract_no=? AND v.version=? AND c.clause_no=?",
                (contract_no, version, clause_no),
            ).fetchone()
        return _row(row) if row else None

    def update_clause(
        self,
        clause_id: str,
        *,
        text: str | None = None,
        page: int | None = None,
        clause_no: str | None = None,
        article_no: int | None = None,
        article_title: str | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict:
        """人工校正条款：只改显式给出的字段，并留一条可追溯的校正记录。

        解析结果不是只读事实——编号体系认错、页码算错、免责段落被并进上一条，
        都要有人能改。改动前后都写进 ``contract_clause_review``：谁改的、改了什么、
        为什么改，一条不丢。条款号在版本内唯一，冲突直接抛错，不静默覆盖。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM contract_clause WHERE clause_id=?", (clause_id,)
            ).fetchone()
            if row is None:
                raise KeyError(clause_id)
            before = _row(row) or {}

            updates: dict[str, Any] = {}
            if text is not None:
                updates["text"] = text
            if page is not None:
                updates["page"] = int(page)
            if article_title is not None:
                updates["article_title"] = article_title

            new_clause_no = clause_no if clause_no is not None else before["clause_no"]
            new_article_no = (
                int(article_no) if article_no is not None else int(before["article_no"])
            )
            if clause_no is not None or article_no is not None:
                clash = self._conn.execute(
                    "SELECT clause_id FROM contract_clause "
                    "WHERE version_id=? AND clause_no=? AND clause_id<>?",
                    (before["version_id"], new_clause_no, clause_id),
                ).fetchone()
                if clash is not None:
                    raise ClauseNumberConflict(new_clause_no)
                updates["clause_no"] = new_clause_no
                updates["article_no"] = new_article_no
                updates["sort_key"] = _sort_key(new_clause_no, new_article_no)
                # clause_id 形如 "{version_id}:{clause_no}"，条款号改了主键要跟着走
                updates["clause_id"] = f"{before['version_id']}:{new_clause_no}"

            if not updates:
                return before

            updates["reviewed_by"] = actor
            updates["reviewed_at"] = _now()
            updates["review_note"] = note
            assignments = ", ".join(f"{key}=?" for key in updates)
            self._conn.execute(
                f"UPDATE contract_clause SET {assignments} WHERE clause_id=?",
                [*updates.values(), clause_id],
            )
            after_row = self._conn.execute(
                "SELECT * FROM contract_clause WHERE clause_id=?",
                (updates.get("clause_id", clause_id),),
            ).fetchone()
            after = _row(after_row) or {}
            self._conn.execute(
                "INSERT INTO contract_clause_review(review_id, clause_id, version_id, actor, "
                "note, before_json, after_json, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    f"rev-{uuid.uuid4().hex[:12]}",
                    after.get("clause_id", clause_id),
                    before["version_id"],
                    actor,
                    note,
                    json.dumps(before, ensure_ascii=False),
                    json.dumps(after, ensure_ascii=False),
                    _now(),
                ),
            )
            self._conn.commit()
        return after

    def list_clause_reviews(self, clause_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM contract_clause_review WHERE clause_id=? ORDER BY created_at ASC",
                (clause_id,),
            ).fetchall()
        return [_row(row) or {} for row in rows]
