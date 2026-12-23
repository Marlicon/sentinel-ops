"""块级向量索引：sqlite-vec 为默认后端，numpy + npz/jsonl 为离线回退。

存储的是结构化分块后的 chunk 元数据与向量，和卡片索引分开：
- 元数据表 ``chunk_meta`` 保存引用定位、正文、内容哈希与作用域列；
- ``vec_chunks`` 是 vec0 虚表，复制一份可下推过滤的作用域列（租户、密级等级、
  生效区间、文档类型、合同号/制度号、版本、分块策略）；
- ``sync`` 按覆盖正文与引用定位的 ``content_hash`` 增量同步：只编码新增/变更块，
  删除消失块；定位字段变化也会刷新索引元数据；
- ``search_vector`` 把作用域条件直接写进 MATCH 查询，先过滤再取近邻；
- numpy 回退把同一份元数据写 jsonl、向量写 npz，过滤与余弦排序在本地完成。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from app.common import data_paths
from app.rag.chunking import Chunk
from app.rag.sqlite_vec_support import (
    connect as sqlite_vec_connect,
)
from app.rag.sqlite_vec_support import (
    cosine_to_score,
    sqlite_vec_available,
    to_blob,
)
from app.rag.vector_index import EmbedFn, VectorIndexUnavailable, _embed, model_name

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CHUNK_INDEX_PATH = data_paths.CHUNK_INDEX_PATH

_META_COLUMNS = (
    "chunk_id", "doc_id", "doc_type", "version", "tenant", "confidentiality",
    "clearance_rank", "effective_from", "effective_to", "contract_no", "policy_id",
    "title", "text", "embed_text", "keywords_json", "locator_json", "chunking",
    "content_hash", "char_start", "char_end", "source_unit", "section_path",
    "clause_no", "article_no", "article_title", "table_caption", "page", "policy_no",
)
_VEC_META_COLUMNS = (
    "chunk_id", "tenant", "doc_type", "clearance_rank", "effective_from",
    "effective_to", "contract_no", "policy_id", "chunking", "version", "doc_id",
)


class ChunkIndexUnavailable(VectorIndexUnavailable):
    """块级索引不可用（未构建、扩展不可用或维度不匹配）。"""


@dataclass(frozen=True)
class ScopeFilter:
    """检索作用域：和 ACL / 版本选择一起下推到向量查询。"""

    tenant: str
    business_date: str
    clearance_rank: int = 1
    doc_types: tuple[str, ...] = ("contract", "policy")
    chunking: str | None = "structured"
    contract_no: str | None = None
    policy_id: str | None = None
    doc_ids: tuple[str, ...] | None = None


def default_chunk_index_path() -> Path:
    explicit = os.getenv("SENTINEL_CHUNK_INDEX_PATH")
    if explicit:
        return Path(explicit)
    choice = os.getenv("SENTINEL_CHUNK_INDEX_BACKEND", "").strip().lower()
    if choice in {"numpy", "npz"} or not sqlite_vec_available():
        return DEFAULT_CHUNK_INDEX_PATH.with_suffix(".npz")
    return DEFAULT_CHUNK_INDEX_PATH


def _row_to_meta(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        item = dict(row)
    else:
        item = dict(row)
    keywords = item.pop("keywords_json", item.get("keywords", []))
    locator = item.pop("locator_json", item.get("locator", {}))
    item["keywords"] = json.loads(keywords) if isinstance(keywords, str) else list(keywords or [])
    item["locator"] = json.loads(locator) if isinstance(locator, str) else dict(locator or {})
    return item


def _chunk_meta_row(chunk: Chunk) -> dict[str, Any]:
    return {
        "chunk_id": chunk.chunk_id,
        "doc_id": chunk.doc_id,
        "doc_type": chunk.doc_type,
        "version": chunk.version,
        "tenant": chunk.tenant,
        "confidentiality": chunk.confidentiality,
        "clearance_rank": chunk.clearance_rank,
        "effective_from": chunk.effective_from,
        "effective_to": chunk.effective_to,
        "contract_no": chunk.contract_no,
        "policy_id": chunk.policy_id,
        "title": chunk.title,
        "text": chunk.text,
        "embed_text": chunk.embed_text,
        "keywords_json": json.dumps(list(chunk.keywords), ensure_ascii=False),
        "locator_json": json.dumps(chunk.locator, ensure_ascii=False),
        "chunking": chunk.chunking,
        "content_hash": chunk.content_hash,
        "char_start": chunk.char_start,
        "char_end": chunk.char_end,
        "source_unit": chunk.source_unit,
        "section_path": chunk.section_path,
        "clause_no": chunk.clause_no,
        "article_no": chunk.article_no,
        "article_title": chunk.article_title,
        "table_caption": chunk.table_caption,
        "page": chunk.page,
        "policy_no": chunk.policy_no,
    }


def _scope_match(row: dict[str, Any], scope: ScopeFilter) -> bool:
    if row["tenant"] != scope.tenant:
        return False
    if int(row["clearance_rank"]) > scope.clearance_rank:
        return False
    if scope.doc_types and row["doc_type"] not in scope.doc_types:
        return False
    if not scope.doc_types:
        return False
    if scope.chunking and row["chunking"] != scope.chunking:
        return False
    if row["effective_from"] > scope.business_date:
        return False
    if row["effective_to"] < scope.business_date:
        return False
    if scope.contract_no and row.get("contract_no") != scope.contract_no:
        return False
    if scope.policy_id and row.get("policy_id") != scope.policy_id:
        return False
    return not (scope.doc_ids is not None and row["doc_id"] not in scope.doc_ids)


def _sql_conditions(scope: ScopeFilter) -> tuple[list[str], list[Any]]:
    clauses = [
        "tenant = ?",
        "clearance_rank <= ?",
        "effective_from <= ?",
        "effective_to >= ?",
    ]
    params: list[Any] = [
        scope.tenant,
        scope.clearance_rank,
        scope.business_date,
        scope.business_date,
    ]
    if scope.doc_types:
        placeholders = ",".join("?" for _ in scope.doc_types)
        clauses.append(f"doc_type IN ({placeholders})")
        params.extend(scope.doc_types)
    if scope.chunking:
        clauses.append("chunking = ?")
        params.append(scope.chunking)
    if scope.contract_no:
        clauses.append("contract_no = ?")
        params.append(scope.contract_no)
    if scope.policy_id:
        clauses.append("policy_id = ?")
        params.append(scope.policy_id)
    if scope.doc_ids is not None:
        if not scope.doc_ids:
            clauses.append("1 = 0")
        else:
            placeholders = ",".join("?" for _ in scope.doc_ids)
            clauses.append(f"doc_id IN ({placeholders})")
            params.extend(scope.doc_ids)
    return clauses, params


class ChunkIndex:
    """块级索引统一入口；按路径后缀/环境选择 sqlite-vec 或 numpy 后端。"""

    def __init__(self, path: str | Path | None = None, backend: str | None = None) -> None:
        raw = Path(path) if path else default_chunk_index_path()
        choice = (backend or os.getenv("SENTINEL_CHUNK_INDEX_BACKEND", "")).strip().lower()
        suffix = raw.suffix.lower()
        if choice in {"numpy", "npz"} or suffix == ".npz":
            self.backend = "numpy"
            self.path = raw if suffix == ".npz" else raw.with_suffix(".npz")
        elif choice in {"sqlite_vec", "sqlite-vec", "sqlite"} and not sqlite_vec_available() or not sqlite_vec_available():
            self.backend = "numpy"
            self.path = raw.with_suffix(".npz")
        else:
            self.backend = "sqlite_vec"
            self.path = raw
        self._numpy_meta_path = self.path.with_suffix(".chunks.jsonl")

    # ---------- 通用 ----------

    def exists(self) -> bool:
        if self.backend == "numpy":
            return self.path.exists() and self._numpy_meta_path.exists()
        return self.path.exists()

    def sync(
        self,
        chunks: Iterable[Chunk],
        *,
        embed_fn: EmbedFn | None = None,
        prune: bool = True,
    ) -> dict[str, Any]:
        items = list(chunks)
        if not items:
            raise ValueError("块列表为空，拒绝同步空索引")
        if len({chunk.chunk_id for chunk in items}) != len(items):
            raise ValueError("chunk_id 重复，拒绝同步块级索引")
        if self.backend == "numpy":
            return self._sync_numpy(items, embed_fn=embed_fn, prune=prune)
        return self._sync_sqlite(items, embed_fn=embed_fn, prune=prune)

    def list_chunks(self, scope: ScopeFilter) -> list[dict[str, Any]]:
        if self.backend == "numpy":
            rows = [row for row in self._numpy_rows() if _scope_match(row, scope)]
            return [_row_to_meta(row) for row in rows]
        if not self.path.exists():
            raise ChunkIndexUnavailable("块级索引未构建")
        conn = sqlite_vec_connect(self.path)
        try:
            clauses, params = _sql_conditions(scope)
            rows = conn.execute(
                f"SELECT * FROM chunk_meta WHERE {' AND '.join(clauses)} "
                "ORDER BY rowid ASC",
                params,
            ).fetchall()
            return [_row_to_meta(row) for row in rows]
        finally:
            conn.close()

    def search_vector(
        self,
        query: str,
        scope: ScopeFilter,
        *,
        top_k: int = 10,
        embed_fn: EmbedFn | None = None,
    ) -> list[dict[str, Any]]:
        """向量近邻检索，作用域条件在 sqlite-vec 查询内先过滤再取 top_k。"""
        if not query.strip() or top_k < 1:
            return []
        if self.backend == "numpy":
            return self._search_numpy(query, scope, top_k=top_k, embed_fn=embed_fn)
        if not self.path.exists():
            raise ChunkIndexUnavailable("块级索引未构建")
        query_vector = _embed([query], embed_fn)[0]
        conn = sqlite_vec_connect(self.path)
        try:
            clauses, params = _sql_conditions(scope)
            where = " AND ".join(clauses)
            rows = conn.execute(
                f"SELECT rowid, distance FROM vec_chunks "
                f"WHERE embedding MATCH ? AND k = ? AND {where}",
                [to_blob(query_vector), top_k, *params],
            ).fetchall()
            if not rows:
                return []
            order = {int(row["rowid"]): cosine_to_score(row["distance"]) for row in rows}
            placeholders = ",".join("?" for _ in order)
            meta_rows = conn.execute(
                f"SELECT * FROM chunk_meta WHERE rowid IN ({placeholders})",
                list(order),
            ).fetchall()
        finally:
            conn.close()
        hits = []
        for row in meta_rows:
            item = _row_to_meta(row)
            item["vector_score"] = round(order[int(row["rowid"])], 6)
            item["score"] = item["vector_score"]
            hits.append(item)
        hits.sort(key=lambda item: item["vector_score"], reverse=True)
        return hits

    def scores_for_chunk_ids(
        self,
        query: str,
        chunk_ids: list[str],
        scope: ScopeFilter,
        *,
        embed_fn: EmbedFn | None = None,
    ) -> dict[str, float]:
        """按已知 chunk_id 取向量相似度；缺少任何 id 时抛不可用，让调用方回退。"""
        if not chunk_ids or not query.strip():
            return {}
        if self.backend == "numpy":
            return self._scores_numpy(query, chunk_ids, scope, embed_fn=embed_fn)
        if not self.path.exists():
            raise ChunkIndexUnavailable("块级索引未构建")
        query_vector = _embed([query], embed_fn)[0]
        conn = sqlite_vec_connect(self.path)
        try:
            clauses, params = _sql_conditions(scope)
            found: dict[str, float] = {}
            batch_size = 200
            for start in range(0, len(chunk_ids), batch_size):
                batch = chunk_ids[start:start + batch_size]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT chunk_id, distance FROM vec_chunks "
                    f"WHERE embedding MATCH ? AND k = ? AND chunk_id IN ({placeholders}) "
                    f"AND {' AND '.join(clauses)}",
                    [to_blob(query_vector), len(batch), *batch, *params],
                ).fetchall()
                for row in rows:
                    found[str(row["chunk_id"])] = cosine_to_score(row["distance"])
        finally:
            conn.close()
        missing = [chunk_id for chunk_id in chunk_ids if chunk_id not in found]
        if missing:
            raise ChunkIndexUnavailable(f"块级索引缺少 {len(missing)} 个候选块")
        return found

    def metadata(self) -> dict[str, Any]:
        if self.backend == "numpy":
            if not self.exists():
                return {"available": False, "backend": "numpy", "index_path": str(self.path)}
            rows = self._numpy_rows()
            return {
                "available": True,
                "backend": "numpy",
                "index_path": str(self.path),
                "chunk_count": len(rows),
                "documents": len({(row["doc_id"], row["version"]) for row in rows}),
                "model": model_name(),
            }
        if not self.path.exists():
            return {"available": False, "backend": "sqlite_vec", "index_path": str(self.path)}
        conn = sqlite_vec_connect(self.path)
        try:
            meta = {row["key"]: row["value"] for row in conn.execute("SELECT * FROM index_meta")}
            count = conn.execute("SELECT COUNT(*) AS c FROM chunk_meta").fetchone()["c"]
            docs = conn.execute(
                "SELECT COUNT(*) AS c FROM (SELECT DISTINCT doc_id, version FROM chunk_meta)"
            ).fetchone()["c"]
        finally:
            conn.close()
        return {
            "available": True,
            "backend": "sqlite_vec",
            "index_path": str(self.path),
            "chunk_count": int(count),
            "documents": int(docs),
            "model": meta.get("model", ""),
            "dimension": int(meta.get("dimension", 0) or 0),
            "vec_version": meta.get("vec_version", ""),
        }

    # ---------- sqlite-vec 实现 ----------

    @staticmethod
    def _create_sqlite_schema(conn, dimension: int) -> None:
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS index_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chunk_meta (
                rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                chunk_id TEXT NOT NULL UNIQUE,
                doc_id TEXT NOT NULL,
                doc_type TEXT NOT NULL,
                version TEXT NOT NULL,
                tenant TEXT NOT NULL,
                confidentiality TEXT NOT NULL,
                clearance_rank INTEGER NOT NULL,
                effective_from TEXT NOT NULL,
                effective_to TEXT NOT NULL,
                contract_no TEXT,
                policy_id TEXT,
                title TEXT NOT NULL,
                text TEXT NOT NULL,
                embed_text TEXT NOT NULL,
                keywords_json TEXT NOT NULL,
                locator_json TEXT NOT NULL,
                chunking TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                char_start INTEGER NOT NULL,
                char_end INTEGER NOT NULL,
                source_unit TEXT NOT NULL DEFAULT '',
                section_path TEXT NOT NULL DEFAULT '',
                clause_no TEXT,
                article_no INTEGER,
                article_title TEXT NOT NULL DEFAULT '',
                table_caption TEXT NOT NULL DEFAULT '',
                page INTEGER,
                policy_no TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_chunk_tenant ON chunk_meta(tenant, doc_type);
            CREATE INDEX IF NOT EXISTS idx_chunk_doc ON chunk_meta(doc_id, version);
            CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
                embedding float[{int(dimension)}] distance_metric=cosine,
                chunk_id text,
                tenant text,
                doc_type text,
                clearance_rank integer,
                effective_from text,
                effective_to text,
                contract_no text,
                policy_id text,
                chunking text,
                version text,
                doc_id text
            );
            """
        )

    def _sync_sqlite(
        self, items: list[Chunk], *, embed_fn: EmbedFn | None = None, prune: bool
    ) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        model = model_name() if embed_fn is None else "custom_embed"
        conn = sqlite_vec_connect(self.path)
        try:
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            meta = {}
            if "index_meta" in tables:
                meta = {
                    row["key"]: row["value"]
                    for row in conn.execute("SELECT key, value FROM index_meta")
                }
            existing: dict[str, tuple[int, str]] = {}
            rebuild = False
            if "chunk_meta" in tables and "vec_chunks" in tables and meta:
                if meta.get("model") != model:
                    rebuild = True
                else:
                    for row in conn.execute(
                        "SELECT rowid, chunk_id, content_hash FROM chunk_meta"
                    ):
                        existing[row["chunk_id"]] = (int(row["rowid"]), row["content_hash"])
            elif tables & {"chunk_meta", "vec_chunks", "index_meta"}:
                rebuild = True
            if rebuild:
                for table in ("vec_chunks", "chunk_meta", "index_meta"):
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
                conn.commit()
                existing = {}
            incoming = {chunk.chunk_id: chunk for chunk in items}
            added = [cid for cid in incoming if cid not in existing]
            updated = [
                cid
                for cid in incoming
                if cid in existing and existing[cid][1] != incoming[cid].content_hash
            ]
            removed = (
                [cid for cid in existing if cid not in incoming] if prune else []
            )
            unchanged = len(incoming) - len(added) - len(updated)
            to_embed = added + updated
            vectors = _embed(
                [incoming[cid].embed_text for cid in to_embed], embed_fn
            ) if to_embed else np.empty((0, 0), dtype=np.float32)
            dimension = (
                int(vectors.shape[1])
                if vectors.size
                else int(meta.get("dimension", 0) or 0)
            )
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "vec_chunks" not in tables or "chunk_meta" not in tables:
                if dimension <= 0:
                    raise ChunkIndexUnavailable("无法确定向量维度")
                self._create_sqlite_schema(conn, dimension)
            elif meta.get("dimension") and int(meta["dimension"]) != dimension and vectors.size:
                for table in ("vec_chunks", "chunk_meta", "index_meta"):
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
                conn.commit()
                self._create_sqlite_schema(conn, dimension)
                existing = {}
                added = list(incoming)
                updated = []
                removed = []
                unchanged = 0
                to_embed = added
                vectors = _embed([incoming[cid].embed_text for cid in to_embed], embed_fn)
                dimension = int(vectors.shape[1])

            for cid in removed:
                rowid, _ = existing[cid]
                conn.execute("DELETE FROM vec_chunks WHERE rowid=?", (rowid,))
                conn.execute("DELETE FROM chunk_meta WHERE rowid=?", (rowid,))

            vector_by_id = {cid: vectors[index] for index, cid in enumerate(to_embed)}
            meta_columns = ", ".join(_META_COLUMNS)
            placeholders = ", ".join("?" for _ in _META_COLUMNS)
            vec_columns = "rowid, embedding, " + ", ".join(_VEC_META_COLUMNS)
            vec_placeholders = "?, ?, " + ", ".join("?" for _ in _VEC_META_COLUMNS)
            for cid in to_embed:
                chunk = incoming[cid]
                row = _chunk_meta_row(chunk)
                if cid in existing:
                    rowid, _ = existing[cid]
                    assignments = ", ".join(
                        f"{name}=?" for name in _META_COLUMNS if name != "chunk_id"
                    )
                    values = [row[name] for name in _META_COLUMNS if name != "chunk_id"]
                    conn.execute(
                        f"UPDATE chunk_meta SET {assignments} WHERE rowid=?",
                        [*values, rowid],
                    )
                    conn.execute("DELETE FROM vec_chunks WHERE rowid=?", (rowid,))
                else:
                    cursor = conn.execute(
                        f"INSERT INTO chunk_meta({meta_columns}) VALUES({placeholders})",
                        [row[name] for name in _META_COLUMNS],
                    )
                    rowid = int(cursor.lastrowid)
                vec_values = [
                    rowid,
                    to_blob(vector_by_id[cid]),
                    row["chunk_id"],
                    row["tenant"],
                    row["doc_type"],
                    row["clearance_rank"],
                    row["effective_from"],
                    row["effective_to"],
                    row["contract_no"] or "",
                    row["policy_id"] or "",
                    row["chunking"],
                    row["version"],
                    row["doc_id"],
                ]
                conn.execute(
                    f"INSERT INTO vec_chunks({vec_columns}) VALUES({vec_placeholders})",
                    vec_values,
                )
            vec_version = conn.execute("SELECT vec_version()").fetchone()[0]
            for key, value in (
                ("model", model),
                ("dimension", str(dimension)),
                ("chunk_count", str(len(incoming))),
                ("backend", "sqlite_vec"),
                ("vec_version", str(vec_version)),
            ):
                conn.execute(
                    "INSERT INTO index_meta(key, value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
            conn.commit()
        finally:
            conn.close()
        return {
            "backend": "sqlite_vec",
            "index_path": str(self.path),
            "model": model,
            "dimension": dimension,
            "total": len(incoming),
            "added": len(added),
            "updated": len(updated),
            "removed": len(removed),
            "unchanged": unchanged,
            "embedded": len(to_embed),
        }

    # ---------- numpy 回退实现 ----------

    def _numpy_rows(self) -> list[dict[str, Any]]:
        if not self.exists():
            raise ChunkIndexUnavailable("块级索引未构建")
        return [
            json.loads(line)
            for line in self._numpy_meta_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _numpy_vectors(self) -> tuple[dict[str, str], np.ndarray]:
        if not self.path.exists():
            raise ChunkIndexUnavailable("块级索引未构建")
        with np.load(self.path, allow_pickle=False) as data:
            ids = data["chunk_ids"].tolist()
            hashes = data["hashes"].tolist()
            vectors = np.asarray(data["vectors"], dtype=np.float32)
        return dict(zip(ids, hashes)), vectors

    def _sync_numpy(
        self, items: list[Chunk], *, embed_fn: EmbedFn | None = None, prune: bool
    ) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existing_rows: dict[str, dict[str, Any]] = {}
        existing_vectors: dict[str, np.ndarray] = {}
        if self.exists():
            rows = self._numpy_rows()
            hashes, vectors = self._numpy_vectors()
            index_by_id = {row["chunk_id"]: row for row in rows}
            ids = list(hashes)
            for position, cid in enumerate(ids):
                if cid in index_by_id:
                    existing_rows[cid] = index_by_id[cid]
                    existing_vectors[cid] = vectors[position]
        incoming = {chunk.chunk_id: chunk for chunk in items}
        added = [cid for cid in incoming if cid not in existing_rows]
        updated = [
            cid
            for cid in incoming
            if cid in existing_rows
            and existing_rows[cid]["content_hash"] != incoming[cid].content_hash
        ]
        removed = [cid for cid in existing_rows if cid not in incoming] if prune else []
        unchanged = len(incoming) - len(added) - len(updated)
        to_embed = added + updated
        vectors = _embed(
            [incoming[cid].embed_text for cid in to_embed], embed_fn
        ) if to_embed else np.empty((0, 0), dtype=np.float32)
        record_by_id: dict[str, dict[str, Any]] = {
            cid: existing_rows[cid] for cid in existing_rows if cid not in updated
            and cid not in removed
        }
        vector_by_id: dict[str, np.ndarray] = {
            cid: existing_vectors[cid]
            for cid in existing_rows
            if cid not in updated and cid not in removed
        }
        for position, cid in enumerate(to_embed):
            record_by_id[cid] = _chunk_meta_row(incoming[cid])
            vector_by_id[cid] = vectors[position]
        # 保持插入顺序：已有块在前，新增块按传入顺序追加
        ordered_ids = [row["chunk_id"] for row in self._numpy_rows() if row["chunk_id"] in record_by_id] if self.exists() else []
        for cid in incoming:
            if cid in record_by_id and cid not in ordered_ids:
                ordered_ids.append(cid)
        meta_tmp = self._numpy_meta_path.with_suffix(".tmp.jsonl")
        meta_tmp.write_text(
            "\n".join(
                json.dumps(record_by_id[cid], ensure_ascii=False) for cid in ordered_ids
            ) + "\n",
            encoding="utf-8",
        )
        vec_tmp = self.path.with_name(self.path.stem + ".tmp.npz")
        stacked = (
            np.stack([vector_by_id[cid] for cid in ordered_ids])
            if ordered_ids
            else np.empty((0, 0), dtype=np.float32)
        )
        np.savez_compressed(
            vec_tmp,
            chunk_ids=np.asarray(ordered_ids),
            hashes=np.asarray([record_by_id[cid]["content_hash"] for cid in ordered_ids]),
            vectors=stacked,
        )
        meta_tmp.replace(self._numpy_meta_path)
        vec_tmp.replace(self.path)
        return {
            "backend": "numpy",
            "index_path": str(self.path),
            "model": model_name() if embed_fn is None else "custom_embed",
            "dimension": int(vectors.shape[1]) if vectors.size else 0,
            "total": len(incoming),
            "added": len(added),
            "updated": len(updated),
            "removed": len(removed),
            "unchanged": unchanged,
            "embedded": len(to_embed),
        }

    def _search_numpy(
        self,
        query: str,
        scope: ScopeFilter,
        *,
        top_k: int,
        embed_fn: EmbedFn | None,
    ) -> list[dict[str, Any]]:
        rows = self._numpy_rows()
        hashes, vectors = self._numpy_vectors()
        positions = {row["chunk_id"]: index for index, row in enumerate(rows)}
        candidates: list[tuple[dict[str, Any], np.ndarray]] = []
        for row in rows:
            if not _scope_match(row, scope):
                continue
            position = positions.get(row["chunk_id"])
            if position is None or row["chunk_id"] not in hashes:
                continue
            candidates.append((row, vectors[position]))
        if not candidates:
            return []
        query_vector = _embed([query], embed_fn)[0]
        scored = []
        for row, vector in candidates:
            score = float(np.dot(vector, query_vector))
            item = _row_to_meta(row)
            item["vector_score"] = round(score, 6)
            item["score"] = item["vector_score"]
            scored.append(item)
        scored.sort(key=lambda item: item["vector_score"], reverse=True)
        return scored[:top_k]

    def _scores_numpy(
        self,
        query: str,
        chunk_ids: list[str],
        scope: ScopeFilter,
        *,
        embed_fn: EmbedFn | None,
    ) -> dict[str, float]:
        wanted = set(chunk_ids)
        rows = self._numpy_rows()
        _hashes, vectors = self._numpy_vectors()
        positions = {row["chunk_id"]: index for index, row in enumerate(rows)}
        selected: list[tuple[str, np.ndarray]] = []
        for row in rows:
            cid = row["chunk_id"]
            if cid not in wanted or not _scope_match(row, scope):
                continue
            selected.append((cid, vectors[positions[cid]]))
        if len(selected) != len(wanted):
            raise ChunkIndexUnavailable("块级索引缺少候选块")
        query_vector = _embed([query], embed_fn)[0]
        return {cid: float(np.dot(vector, query_vector)) for cid, vector in selected}
