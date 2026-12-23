"""合同检索接入块级索引的路径测试：持久索引优先、缺失时动态回退。"""

from __future__ import annotations

from typing import ClassVar

from app.contracts.retrieval import ContractPrincipal, search_contract_clauses
from app.contracts.store import ContractStore
from app.rag.vector_index import VectorIndexUnavailable


def _store_with_contract(tmp_path) -> ContractStore:
    store = ContractStore(tmp_path / "contracts.sqlite")
    document = store.upsert_document(
        "CT-70001",
        customer_name="测试客户",
        customer_id="1",
        tenant="default",
        confidentiality="内部",
    )
    store.add_version(
        document["document_id"],
        version="V1.0",
        doc_type="MAIN",
        effective_from="2025-01-01",
        effective_to="2027-12-31",
        page_count=2,
        source_path="CT-70001.pdf",
        source_name="CT-70001.pdf",
        sha256="synthetic-chunk-index-test",
        clauses=[
            {
                "clause_no": "1.1",
                "article_no": 1,
                "article_title": "服务范围",
                "text": "乙方提供平台订阅与运维支持服务。",
                "page": 1,
            },
            {
                "clause_no": "1.2",
                "article_no": 1,
                "article_title": "服务范围",
                "text": "服务级别指标按月度统计。",
                "page": 1,
            },
        ],
    )
    return store


class FakeChunkIndex:
    calls: ClassVar[list[dict]] = []

    def __init__(self) -> None:
        pass

    def exists(self) -> bool:
        return True

    @property
    def backend(self) -> str:
        return "sqlite_vec"

    def scores_for_chunk_ids(self, query, chunk_ids, scope, *, embed_fn=None):
        FakeChunkIndex.calls.append({"ids": list(chunk_ids), "scope": scope})
        return {chunk_id: 0.9 if chunk_id.endswith("clause:1.1") else 0.1 for chunk_id in chunk_ids}


def test_contract_retrieval_prefers_persistent_chunk_index(tmp_path, monkeypatch):
    FakeChunkIndex.calls = []
    monkeypatch.setattr("app.contracts.retrieval.ChunkIndex", FakeChunkIndex)
    store = _store_with_contract(tmp_path)

    result = search_contract_clauses(
        "服务范围",
        "2026-01-01",
        ContractPrincipal("default", frozenset({1}), "内部"),
        contract_no="CT-70001",
        top_n=5,
        store=store,
        snapshot_path=tmp_path / "unused.db",
    )

    assert result["status"] == "OK"
    assert result["metadata"]["vector_source"] == "chunk_index"
    assert result["metadata"]["vector_backend"] == "sqlite_vec"
    assert result["metadata"]["vector"] is True
    assert result["hits"][0]["clause_no"] == "1.1"
    assert FakeChunkIndex.calls
    scope = FakeChunkIndex.calls[0]["scope"]
    assert scope.tenant == "default"
    assert scope.doc_types == ("contract",)
    assert scope.business_date == "2026-01-01"


class MissingChunkIndex(FakeChunkIndex):
    def scores_for_chunk_ids(self, query, chunk_ids, scope, *, embed_fn=None):
        raise VectorIndexUnavailable("块级索引缺少候选块")


def test_contract_retrieval_falls_back_to_dynamic_vectors(tmp_path, monkeypatch):
    monkeypatch.setattr("app.contracts.retrieval.ChunkIndex", MissingChunkIndex)
    store = _store_with_contract(tmp_path)

    def fake_embed(texts):
        return [
            [1.0, 0.0] if "订阅" in text or text == "平台服务" else [0.0, 1.0]
            for text in texts
        ]

    result = search_contract_clauses(
        "平台服务",
        "2026-01-01",
        ContractPrincipal("default", frozenset({1}), "内部"),
        contract_no="CT-70001",
        top_n=5,
        store=store,
        snapshot_path=tmp_path / "unused.db",
        embed_fn=fake_embed,
    )

    assert result["status"] == "OK"
    assert result["metadata"]["vector_source"] == "dynamic_fallback"
    assert result["metadata"]["vector"] is True
    assert result["hits"][0]["clause_no"] == "1.1"
