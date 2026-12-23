"""卡片向量索引后端测试：sqlite-vec 增量同步与 numpy 离线回退。"""

from __future__ import annotations

import pytest

from app.rag import vector_index
from app.rag.sqlite_vec_support import sqlite_vec_available
from app.rag.vector_index import VectorIndexUnavailable, build_index, vector_scores

requires_sqlite_vec = pytest.mark.skipif(
    not sqlite_vec_available(), reason="sqlite-vec 扩展不可用"
)


def doc(doc_id: str, title: str, body: str, keywords: list[str]) -> dict:
    return {
        "id": doc_id,
        "kind": "metric_def",
        "title": title,
        "body": body,
        "keywords": keywords,
        "eval_guard": {"root_cause_family": "*"},
        "payload": {},
    }


def fake_embed(texts):
    vectors = []
    for text in texts:
        if "固件" in text:
            vectors.append([1.0, 0.0])
        elif "SLA" in text:
            vectors.append([0.0, 1.0])
        else:
            vectors.append([0.7, 0.7])
    return vectors


@requires_sqlite_vec
def test_sqlite_backend_builds_and_syncs_incrementally(tmp_path, monkeypatch):
    output = tmp_path / "vector_index.sqlite"
    docs = [doc("d1", "固件版本", "升级失败", ["固件"]), doc("d2", "SLA 超期", "客服积压", ["SLA"])]
    metadata = build_index(docs, output_path=output, embed_fn=fake_embed)
    assert metadata["backend"] == "sqlite_vec"
    assert metadata["doc_count"] == 2
    assert metadata["sync"]["added"] == 2
    monkeypatch.setattr("app.rag.vector_index.index_path", lambda: output)

    scores = vector_scores("固件", docs, embed_fn=fake_embed)
    assert scores == pytest.approx([1.0, 0.0])

    docs2 = [
        doc("d1", "固件版本", "升级失败", ["固件"]),
        doc("d2", "SLA 超期", "正文已更新", ["SLA"]),
        doc("d3", "其他卡片", "固件相关", ["固件"]),
    ]
    metadata2 = build_index(docs2, output_path=output, embed_fn=fake_embed)
    assert metadata2["sync"] == {
        "added": 1, "updated": 1, "removed": 0, "unchanged": 1, "embedded": 2,
    }
    assert vector_scores("固件", docs2, embed_fn=fake_embed) == pytest.approx([1.0, 0.0, 1.0])

    metadata3 = build_index(docs2[:2], output_path=output, embed_fn=fake_embed)
    assert metadata3["sync"]["removed"] == 1 and metadata3["sync"]["embedded"] == 0


def test_numpy_fallback_when_backend_forced(tmp_path, monkeypatch):
    sqlite_path = tmp_path / "vector_index.sqlite"
    monkeypatch.setenv("SENTINEL_VECTOR_BACKEND", "numpy")
    monkeypatch.setattr("app.rag.vector_index.index_path", lambda: sqlite_path)
    docs = [doc("d1", "固件版本", "升级失败", ["固件"]), doc("d2", "SLA 超期", "客服积压", ["SLA"])]
    metadata = build_index(docs, output_path=sqlite_path, embed_fn=fake_embed)
    assert metadata["backend"] == "numpy"
    assert metadata["index_path"].endswith(".npz")
    assert (tmp_path / "vector_index.npz").exists()
    assert vector_scores("固件", docs, embed_fn=fake_embed) == pytest.approx([1.0, 0.0])


def test_auto_falls_back_to_numpy_when_sqlite_vec_unavailable(tmp_path, monkeypatch):
    sqlite_path = tmp_path / "vector_index.sqlite"
    monkeypatch.setattr(vector_index, "sqlite_vec_available", lambda: False)
    monkeypatch.setattr("app.rag.vector_index.index_path", lambda: sqlite_path)
    docs = [doc("d1", "固件版本", "升级失败", ["固件"])]
    metadata = build_index(docs, output_path=sqlite_path, embed_fn=fake_embed)
    assert metadata["backend"] == "numpy"
    assert vector_scores("固件", docs, embed_fn=fake_embed) == pytest.approx([1.0])


@requires_sqlite_vec
def test_sqlite_missing_index_raises_unavailable(tmp_path, monkeypatch):
    missing = tmp_path / "missing.sqlite"
    monkeypatch.setenv("SENTINEL_VECTOR_BACKEND", "sqlite_vec")
    monkeypatch.setattr("app.rag.vector_index.index_path", lambda: missing)
    with pytest.raises(VectorIndexUnavailable):
        vector_scores("固件", [doc("d1", "固件", "正文", ["固件"])], embed_fn=fake_embed)
