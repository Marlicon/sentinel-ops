"""三路混合检索、持久向量索引与可选 rerank 测试。"""

from __future__ import annotations

import json

import pytest

from app.domain.agent import RetrievalHit
from app.llm.client import LlmResponse
from app.rag import retriever
from app.rag.reranker import rerank_hits
from app.rag.vector_index import VectorIndexUnavailable, build_index, vector_scores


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


def fake_embed(texts: list[str]) -> list[list[float]]:
    vectors = []
    for text in texts:
        if "固件" in text:
            vectors.append([1.0, 0.0])
        elif "SLA" in text:
            vectors.append([0.0, 1.0])
        else:
            vectors.append([0.7, 0.7])
    return vectors


def test_persistent_index_build_and_cosine_query(tmp_path, monkeypatch):
    docs = [doc("d1", "固件版本", "升级失败", ["固件"]), doc("d2", "SLA 超期", "客服积压", ["SLA"])]
    output = tmp_path / "vector_index.npz"
    metadata = build_index(docs, output_path=output, embed_fn=fake_embed)
    monkeypatch.setattr("app.rag.vector_index.index_path", lambda: output)

    scores = vector_scores("固件", docs, embed_fn=fake_embed)

    assert metadata["doc_count"] == 2
    assert metadata["dimension"] == 2
    assert output.exists()
    assert scores[0] > scores[1]


def test_changed_overlay_doc_is_embedded_without_rebuilding(tmp_path, monkeypatch):
    docs = [doc("d1", "原始卡片", "原始正文", ["原始"])]
    output = tmp_path / "vector_index.npz"
    build_index(docs, output_path=output, embed_fn=fake_embed)
    monkeypatch.setattr("app.rag.vector_index.index_path", lambda: output)
    changed = [doc("d1", "固件新版本", "正文已被知识运营修改", ["固件"])]

    scores = vector_scores("固件", changed, embed_fn=fake_embed)

    assert scores == pytest.approx([1.0])


def test_three_way_rrf_uses_vector_channel(monkeypatch):
    docs = [
        doc("d-vector", "活动到期", "活动规则", ["固件"]),
        doc("d-sparse", "固件版本", "升级失败", ["固件"]),
    ]
    monkeypatch.setattr(retriever, "docs_for_task", lambda **kwargs: docs)
    monkeypatch.setattr(retriever, "vector_scores", lambda query, docs: [0.99, 0.01])

    hits, metadata = retriever.retrieve_with_metadata("固件", top_n=2)

    assert metadata["vector"] is True
    assert metadata["channel_count"] == 3
    assert hits[0].doc_id == "d-vector"


def test_vector_failure_is_explicit_and_sparse_still_works(monkeypatch):
    docs = [doc("d1", "固件版本", "升级失败", ["固件"])]
    monkeypatch.setattr(retriever, "docs_for_task", lambda **kwargs: docs)

    def unavailable(query, docs):
        raise VectorIndexUnavailable("索引缺失")

    monkeypatch.setattr(retriever, "vector_scores", unavailable)
    hits, metadata = retriever.retrieve_with_metadata("固件")

    assert [hit.doc_id for hit in hits] == ["d1"]
    assert metadata["vector"] is False
    assert metadata["vector_reason"] == "索引缺失"
    assert metadata["channel_count"] == 2


def hit(doc_id: str) -> RetrievalHit:
    return RetrievalHit(
        doc_id=doc_id, kind="sop", title=doc_id, body="处置流程", rrf_score=0.1,
    )


def test_llm_rerank_reorders_only_known_ids():
    response = LlmResponse(
        text=json.dumps({"ranking": ["d2", "unknown", "d1"]}),
        model="mock", prompt_tokens=1, completion_tokens=1, latency_ms=1,
    )

    ranked, metadata = rerank_hits("问题", [hit("d1"), hit("d2")], model_fn=lambda s, u: response)

    assert [item.doc_id for item in ranked] == ["d2", "d1"]
    assert metadata["applied"] is True
    assert metadata["returned_ids"] == 2


def test_llm_rerank_invalid_json_keeps_rrf_order():
    response = LlmResponse(
        text="无法排序", model="mock", prompt_tokens=1, completion_tokens=1, latency_ms=1,
    )

    ranked, metadata = rerank_hits("问题", [hit("d1"), hit("d2")], model_fn=lambda s, u: response)

    assert [item.doc_id for item in ranked] == ["d1", "d2"]
    assert metadata["applied"] is False
