"""本地 bge 向量索引：sqlite-vec 存储（默认），numpy + npz 离线回退。

索引只保存 doc_id、正文哈希与向量，不保存评测标注。overlay 新增或修改的卡片
按正文哈希识别并现场补向量，保证三路检索看到同一份知识视图。

后端选择（``SENTINEL_VECTOR_BACKEND`` 或索引路径后缀）：

- ``.sqlite`` / ``.db`` 且 sqlite-vec 可用 → ``sqlite_vec``：向量存 vec0 虚表，
  ``build_index`` 复用已有哈希做增量同步（只重算新增/变更文档）；
- ``.npz``、``SENTINEL_VECTOR_BACKEND=numpy``、或 sqlite-vec 不可用 → ``numpy``：
  整文件原子重建，保证离线环境仍可跑通。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterable
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any

import numpy as np

from app.common import data_paths
from app.rag.sqlite_vec_support import (
    connect as sqlite_vec_connect,
)
from app.rag.sqlite_vec_support import (
    cosine_to_score,
    sqlite_vec_available,
    to_blob,
)

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_INDEX_PATH = data_paths.CORPUS_DIR / "generated" / "vector_index.npz"
DEFAULT_INDEX_SQLITE_PATH = data_paths.CORPUS_DIR / "generated" / "vector_index.sqlite"
DEFAULT_CACHE_DIR = ROOT / "corpus" / "index" / "fastembed"
DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
EmbedFn = Callable[[list[str]], Iterable[Iterable[float]]]
_CONTRACT_VECTOR_CACHE: dict[tuple[str, str, str], np.ndarray] = {}
_CONTRACT_VECTOR_CACHE_LOCK = Lock()
_CONTRACT_VECTOR_CACHE_LIMIT = 4096


class VectorIndexUnavailable(Exception):
    """本地向量模型或索引不可用。"""


def model_name() -> str:
    return os.getenv("SENTINEL_VECTOR_MODEL", DEFAULT_MODEL)


def backend_choice() -> str:
    return os.getenv("SENTINEL_VECTOR_BACKEND", "auto").strip().lower() or "auto"


def index_path() -> Path:
    explicit = os.getenv("SENTINEL_VECTOR_INDEX_PATH")
    if explicit:
        return Path(explicit)
    if backend_choice() in {"numpy", "npz"} or not sqlite_vec_available():
        return DEFAULT_INDEX_PATH
    return DEFAULT_INDEX_SQLITE_PATH


def cache_dir() -> Path:
    return Path(os.getenv("SENTINEL_VECTOR_CACHE_DIR") or DEFAULT_CACHE_DIR)


def _backend_and_path(path: Path) -> tuple[str, Path]:
    """返回 (backend, 实际读写路径)；sqlite-vec 不可用时回退到同名 .npz。"""
    choice = backend_choice()
    suffix = path.suffix.lower()
    if choice in {"numpy", "npz"}:
        return "numpy", path if suffix == ".npz" else path.with_suffix(".npz")
    if suffix == ".npz":
        return "numpy", path
    if choice in {"sqlite_vec", "sqlite-vec", "sqlite"} and not sqlite_vec_available():
        return "numpy", path.with_suffix(".npz")
    if not sqlite_vec_available():
        return "numpy", path.with_suffix(".npz")
    return "sqlite_vec", path


def doc_text(doc: dict[str, Any]) -> str:
    keywords = " ".join(str(k) for k in doc.get("keywords", []))
    return f"{doc.get('title', '')} {doc.get('body', '')} {keywords}".strip()


def doc_hash(doc: dict[str, Any]) -> str:
    return hashlib.sha256(doc_text(doc).encode("utf-8")).hexdigest()


@lru_cache(maxsize=2)
def _model(name: str, cache: str):
    try:
        from fastembed import TextEmbedding

        return TextEmbedding(model_name=name, cache_dir=cache, threads=1)
    except Exception as exc:
        raise VectorIndexUnavailable(f"向量模型初始化失败：{type(exc).__name__}: {exc}") from exc


def _embed(texts: list[str], embed_fn: EmbedFn | None = None) -> np.ndarray:
    if not texts:
        return np.empty((0, 0), dtype=np.float32)
    try:
        vectors = embed_fn(texts) if embed_fn else _model(model_name(), str(cache_dir())).embed(texts)
        array = np.asarray(list(vectors), dtype=np.float32)
    except VectorIndexUnavailable:
        raise
    except Exception as exc:
        raise VectorIndexUnavailable(f"向量编码失败：{type(exc).__name__}: {exc}") from exc
    if array.ndim != 2 or array.shape[0] != len(texts):
        raise VectorIndexUnavailable("向量编码返回维度与输入数量不一致")
    norms = np.linalg.norm(array, axis=1, keepdims=True)
    return array / np.maximum(norms, 1e-12)


def _index_model(embed_fn: EmbedFn | None) -> str:
    return model_name() if embed_fn is None else "custom_embed"


# ---------- numpy / npz 后端 ----------


def _build_numpy_index(docs: list[dict[str, Any]], output: Path, embed_fn: EmbedFn | None) -> dict[str, Any]:
    texts = [doc_text(doc) for doc in docs]
    vectors = _embed(texts, embed_fn)
    temporary = output.with_name(output.stem + ".tmp" + output.suffix)
    np.savez_compressed(
        temporary,
        doc_ids=np.asarray([doc["id"] for doc in docs]),
        doc_hashes=np.asarray([doc_hash(doc) for doc in docs]),
        vectors=vectors,
    )
    temporary.replace(output)
    metadata = {
        "backend": "numpy",
        "model": _index_model(embed_fn),
        "doc_count": len(docs),
        "dimension": int(vectors.shape[1]),
        "index_path": str(output),
        "index_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "sync": {
            "added": len(docs),
            "updated": 0,
            "removed": 0,
            "unchanged": 0,
            "embedded": len(docs),
        },
    }
    output.with_suffix(".json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _load_index.cache_clear()
    return metadata


@lru_cache(maxsize=4)
def _load_index(path: str, modified_ns: int) -> dict[str, Any]:
    del modified_ns  # mtime 只参与缓存键，文件变化后必须重读
    try:
        with np.load(path, allow_pickle=False) as data:
            return {
                "doc_ids": data["doc_ids"].tolist(),
                "doc_hashes": data["doc_hashes"].tolist(),
                "vectors": np.asarray(data["vectors"], dtype=np.float32),
            }
    except Exception as exc:
        raise VectorIndexUnavailable(f"向量索引读取失败：{type(exc).__name__}: {exc}") from exc


def _persisted_vectors(docs: list[dict[str, Any]], path: Path) -> tuple[dict[int, np.ndarray], bool]:
    if not path.exists():
        return {}, False
    data = _load_index(str(path), path.stat().st_mtime_ns)
    rows = {doc_id: index for index, doc_id in enumerate(data["doc_ids"])}
    hashes = data["doc_hashes"]
    vectors = data["vectors"]
    matched: dict[int, np.ndarray] = {}
    for position, doc in enumerate(docs):
        row = rows.get(doc["id"])
        if row is not None and row < len(hashes) and hashes[row] == doc_hash(doc):
            matched[position] = vectors[row]
    return matched, True


def _numpy_scores(query: str, docs: list[dict[str, Any]], path: Path, embed_fn: EmbedFn | None) -> list[float]:
    matched, index_loaded = _persisted_vectors(docs, path)
    if not index_loaded:
        raise VectorIndexUnavailable("向量索引未构建，请运行 python corpus/build_vector_index.py")
    missing = [index for index in range(len(docs)) if index not in matched]
    if missing:
        vectors = _embed([doc_text(docs[index]) for index in missing], embed_fn)
        matched.update({index: vectors[row] for row, index in enumerate(missing)})
    query_vector = _embed([query], embed_fn)[0]
    return [float(np.dot(matched[index], query_vector)) for index in range(len(docs))]


# ---------- sqlite-vec 后端 ----------


def _create_sqlite_schema(conn, dimension: int) -> None:
    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS index_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS card_meta (
            rowid INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_id TEXT NOT NULL UNIQUE,
            doc_hash TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS vec_cards USING vec0(
            embedding float[{int(dimension)}] distance_metric=cosine,
            doc_id text
        );
        """
    )


def _sqlite_meta(conn) -> dict[str, str]:
    try:
        rows = conn.execute("SELECT key, value FROM index_meta").fetchall()
    except Exception:  # noqa: BLE001 - 索引尚未初始化
        return {}
    return {row["key"]: row["value"] for row in rows}


def _sqlite_has_table(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _build_sqlite_index(docs: list[dict[str, Any]], output: Path, embed_fn: EmbedFn | None) -> dict[str, Any]:
    output.parent.mkdir(parents=True, exist_ok=True)
    model = _index_model(embed_fn)
    conn = sqlite_vec_connect(output)
    try:
        meta = _sqlite_meta(conn)
        existing: dict[str, tuple[int, str]] = {}
        if _sqlite_has_table(conn, "card_meta") and meta.get("model") == model:
            for row in conn.execute("SELECT rowid, doc_id, doc_hash FROM card_meta").fetchall():
                existing[row["doc_id"]] = (int(row["rowid"]), row["doc_hash"])
        elif output.exists() and meta:
            # 模型变化或旧结构不兼容：清空重建
            for table in ("vec_cards", "card_meta", "index_meta"):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.commit()

        incoming = {doc["id"]: doc for doc in docs}
        added = [doc_id for doc_id in incoming if doc_id not in existing]
        updated = [
            doc_id
            for doc_id in incoming
            if doc_id in existing and existing[doc_id][1] != doc_hash(incoming[doc_id])
        ]
        removed = [doc_id for doc_id in existing if doc_id not in incoming]
        unchanged = len(incoming) - len(added) - len(updated)
        to_embed = added + updated
        vectors = _embed([doc_text(incoming[doc_id]) for doc_id in to_embed], embed_fn)
        dimension = int(vectors.shape[1]) if len(vectors) else int(meta.get("dimension", 0) or 0)
        if not _sqlite_has_table(conn, "vec_cards"):
            _create_sqlite_schema(conn, dimension)
        elif meta.get("dimension") and int(meta["dimension"]) != dimension and len(vectors):
            # 维度变化（换模型或测试用假编码器）：整库重建
            for table in ("vec_cards", "card_meta", "index_meta"):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            _create_sqlite_schema(conn, dimension)
            conn.commit()
            # 重建后所有文档都要重新编码
            existing = {}
            added = list(incoming)
            updated = []
            removed = []
            unchanged = 0
            to_embed = added
            vectors = _embed([doc_text(incoming[doc_id]) for doc_id in to_embed], embed_fn)
            dimension = int(vectors.shape[1])

        for doc_id in removed:
            rowid, _ = existing[doc_id]
            conn.execute("DELETE FROM vec_cards WHERE rowid=?", (rowid,))
            conn.execute("DELETE FROM card_meta WHERE rowid=?", (rowid,))
        vector_rows = {doc_id: vectors[index] for index, doc_id in enumerate(to_embed)}
        for doc_id in to_embed:
            vector = vector_rows[doc_id]
            doc = incoming[doc_id]
            if doc_id in existing:
                rowid, _ = existing[doc_id]
                conn.execute("DELETE FROM vec_cards WHERE rowid=?", (rowid,))
                conn.execute(
                    "UPDATE card_meta SET doc_hash=? WHERE rowid=?", (doc_hash(doc), rowid)
                )
            else:
                cursor = conn.execute(
                    "INSERT INTO card_meta(doc_id, doc_hash) VALUES(?,?)",
                    (doc_id, doc_hash(doc)),
                )
                rowid = int(cursor.lastrowid)
            conn.execute(
                "INSERT INTO vec_cards(rowid, embedding, doc_id) VALUES(?,?,?)",
                (rowid, to_blob(vector), doc_id),
            )
        for key, value in (
            ("model", model),
            ("dimension", str(dimension)),
            ("doc_count", str(len(incoming))),
            ("backend", "sqlite_vec"),
        ):
            conn.execute(
                "INSERT INTO index_meta(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()

    metadata = {
        "backend": "sqlite_vec",
        "model": model,
        "doc_count": len(incoming),
        "dimension": dimension,
        "index_path": str(output),
        "index_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "sync": {
            "added": len(added),
            "updated": len(updated),
            "removed": len(removed),
            "unchanged": unchanged,
            "embedded": len(to_embed),
        },
    }
    output.with_suffix(".json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return metadata


def _sqlite_scores(
    query: str, docs: list[dict[str, Any]], path: Path, embed_fn: EmbedFn | None
) -> list[float]:
    if not path.exists():
        raise VectorIndexUnavailable("向量索引未构建，请运行 python corpus/build_vector_index.py")
    try:
        conn = sqlite_vec_connect(path)
    except Exception as exc:
        raise VectorIndexUnavailable(f"sqlite-vec 连接失败：{type(exc).__name__}: {exc}") from exc
    try:
        if not _sqlite_has_table(conn, "card_meta") or not _sqlite_has_table(conn, "vec_cards"):
            raise VectorIndexUnavailable("向量索引未构建，请运行 python corpus/build_vector_index.py")
        persisted: dict[str, tuple[int, str]] = {
            row["doc_id"]: (int(row["rowid"]), row["doc_hash"])
            for row in conn.execute("SELECT rowid, doc_id, doc_hash FROM card_meta").fetchall()
        }
        query_vector = _embed([query], embed_fn)[0]
        scores = [0.0] * len(docs)
        persisted_positions: dict[str, list[int]] = {}
        dynamic_positions: list[int] = []
        for position, doc in enumerate(docs):
            item = persisted.get(doc["id"])
            if item is not None and item[1] == doc_hash(doc):
                persisted_positions.setdefault(doc["id"], []).append(position)
            else:
                dynamic_positions.append(position)
        if persisted_positions:
            found: dict[str, float] = {}
            # 2026-12-22 性能修复：原实现按 500 条分块，每块执行一次
            # ``MATCH ... k=块大小 AND doc_id IN (...)``；3,898 证据池要跑 8 次带
            # IN 过滤的 kNN（实测 ~1.8s/查询，而向量编码仅 ~3ms）。vec0 的 kNN
            # 本身一次全量 k=3898 只需 ~18ms；这里改成**单次 kNN**、按 doc_id
            # 回填分数，避免 O(n/500) 次带过滤扫描。
            # vec0 对 k 的上限为 4096：池子超过上限时只取全局最近 4096 条，
            # 其余文档向量分记 0（它们在向量通道属最低段，不影响 top-k 排序）。
            knn_k = min(len(persisted), 4096)
            rows = conn.execute(
                "SELECT doc_id, distance FROM vec_cards "
                "WHERE embedding MATCH ? AND k = ?",
                (to_blob(query_vector), knn_k),
            ).fetchall()
            for row in rows:
                found[row["doc_id"]] = cosine_to_score(row["distance"])
            for doc_id, positions in persisted_positions.items():
                score = found.get(doc_id, 0.0)
                for position in positions:
                    scores[position] = score
        if dynamic_positions:
            vectors = _embed([doc_text(docs[index]) for index in dynamic_positions], embed_fn)
            for row, position in enumerate(dynamic_positions):
                scores[position] = float(np.dot(vectors[row], query_vector))
        return scores
    finally:
        conn.close()


# ---------- 公共 API ----------


def build_index(
    docs: list[dict[str, Any]],
    *,
    output_path: Path | None = None,
    embed_fn: EmbedFn | None = None,
) -> dict[str, Any]:
    """构建或增量同步向量索引；返回可写入构建日志的元数据。"""
    if not docs:
        raise ValueError("语料为空，拒绝构建空向量索引")
    if len({doc["id"] for doc in docs}) != len(docs):
        raise ValueError("语料 doc_id 重复，拒绝构建向量索引")
    output = output_path or index_path()
    backend, effective = _backend_and_path(output)
    if backend == "numpy":
        return _build_numpy_index(docs, effective, embed_fn)
    return _build_sqlite_index(docs, effective, embed_fn)


def vector_scores(
    query: str,
    docs: list[dict[str, Any]],
    *,
    embed_fn: EmbedFn | None = None,
) -> list[float]:
    """返回与 docs 对齐的余弦分数；索引缺失或 overlay 变化只补算必要文本。"""
    if not docs:
        return []
    if not query.strip():
        return [0.0] * len(docs)
    backend, path = _backend_and_path(index_path())
    if backend == "numpy":
        return _numpy_scores(query, docs, path, embed_fn)
    return _sqlite_scores(query, docs, path, embed_fn)


def vector_scores_for_documents(
    query: str,
    docs: list[dict[str, Any]],
    *,
    embed_fn: EmbedFn | None = None,
) -> list[float]:
    """Score dynamic ACL-filtered documents without mixing them into the corpus index."""
    if not docs:
        return []
    if not query.strip():
        return [0.0] * len(docs)

    texts = [doc_text(doc) for doc in docs]
    if embed_fn:
        document_vectors = _embed(texts, embed_fn)
        query_vector = _embed([query], embed_fn)[0]
    else:
        name, cache = model_name(), str(cache_dir())
        keys = [
            (name, cache, hashlib.sha256(text.encode("utf-8")).hexdigest())
            for text in texts
        ]
        with _CONTRACT_VECTOR_CACHE_LOCK:
            missing_indices = [
                index for index, key in enumerate(keys) if key not in _CONTRACT_VECTOR_CACHE
            ]
            if len(missing_indices) > _CONTRACT_VECTOR_CACHE_LIMIT:
                document_vectors = _embed(texts)
                query_vector = _embed([query])[0]
                return [float(score) for score in document_vectors @ query_vector]
            if missing_indices:
                if len(_CONTRACT_VECTOR_CACHE) + len(missing_indices) > _CONTRACT_VECTOR_CACHE_LIMIT:
                    _CONTRACT_VECTOR_CACHE.clear()
                encoded = _embed([texts[index] for index in missing_indices])
                for row, index in enumerate(missing_indices):
                    _CONTRACT_VECTOR_CACHE[keys[index]] = encoded[row].copy()
            document_vectors = np.stack([_CONTRACT_VECTOR_CACHE[key] for key in keys])
            query_vector = _embed([query])[0]
    return [float(score) for score in document_vectors @ query_vector]
