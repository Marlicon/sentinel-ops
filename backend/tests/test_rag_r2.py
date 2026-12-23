"""R2 检索改造单测：多跳分解、表格路由、语义 rerank 降级与结果覆盖约束。"""

from __future__ import annotations

import hashlib
import math

import pytest
from corpus.policy.specs import build_policy_docs

from app.rag.chunk_index import ChunkIndex, ScopeFilter
from app.rag.chunk_retriever import (
    detect_query_intent,
    search_chunks,
    search_policy_chunks,
)
from app.rag.chunking import chunk_policy
from app.rag.multi_hop import rule_decompose
from app.rag.rerank_models import RerankUnavailable


def fake_embed(texts):
    vectors = []
    for text in texts:
        vec = [0.0] * 64
        for index in range(max(1, len(text) - 1)):
            bucket = int(hashlib.md5(text[index:index + 2].encode("utf-8")).hexdigest()[:8], 16) % 64
            vec[bucket] += 1.0
        norm = math.sqrt(sum(value * value for value in vec)) or 1.0
        vectors.append([value / norm for value in vec])
    return vectors


@pytest.fixture
def policy_index(tmp_path):
    docs = [d for d in build_policy_docs() if d.tenant == "default" and d.version == "V2.0"]
    chunks = [c for d in docs for c in chunk_policy(d)]
    index = ChunkIndex(tmp_path / "policy_index.sqlite")
    index.sync(chunks, embed_fn=fake_embed)
    scope = ScopeFilter(
        tenant="default", business_date="2026-06-01", clearance_rank=1,
        doc_types=("policy",), chunking="structured",
    )
    return index, scope


def test_rule_decompose_only_splits_joint_questions():
    parts = rule_decompose("一般数据导出由谁审批？常规单次阈值又是多少？")
    assert parts == ["一般数据导出由谁审批", "常规单次阈值又是多少"]
    assert rule_decompose("数据导出与共享的审批人是谁？") == []
    assert rule_decompose("合同服务费总额以及收费安排是什么？") == []
    assert rule_decompose("数据导出、脱敏与对外共享接口的全流程管理要求是什么？") == []


def test_query_intent_routes_table_and_formula_terms():
    assert detect_query_intent("表 1 中 P1 响应时限是多少？") == "table"
    assert detect_query_intent("可用性的计算公式是什么？") == "clause"
    assert detect_query_intent("表 2 的阶梯有几档，6.2 的公式怎么写？") == "mixed"
    assert detect_query_intent("服务未达标如何减免？") == "none"


def test_decompose_retrieves_both_subquery_targets(policy_index):
    index, scope = policy_index
    query = "数据导出审批单和操作日志至少留存多久？临时授权有效期最长多少小时，到期怎么办？"
    hits, meta = search_chunks(
        index, query, scope, top_k=10, vector_weight=0.3, rerank_mode="lexical",
        decompose=True, table_routing=True, embed_fn=fake_embed,
    )
    assert len(meta["subqueries"]) == 2
    assert meta["subqueries"] == [
        "数据导出审批单和操作日志至少留存多久", "临时授权有效期最长多少小时，到期怎么办",
    ]
    units = {(hit["doc_id"], hit["source_unit"]) for hit in hits[:5]}
    assert ("POL-DATA-HD", "5.4") in units
    assert ("POL-DATA-HD", "7.2") in units
    assert len(meta["coverage_units"]) == 2
    assert meta["coverage_units"][0]["best_source_unit"] == "5.4"
    assert meta["coverage_units"][1]["best_source_unit"] == "7.2"
    assert meta["coverage_units"][0]["best_chunk_id"]


def test_table_routing_weights_table_blocks(policy_index):
    index, scope = policy_index
    query = "表 1 数据安全审批权限表里常规数据导出的阈值和审批人是什么？"
    hits, meta = search_chunks(
        index, query, scope, top_k=5, vector_weight=0.3, rerank_mode="lexical",
        table_routing=True, embed_fn=fake_embed,
    )
    assert meta["table_intent"] == "table"
    assert meta["table_routing"] is True
    assert any("table:" in hit["source_unit"] for hit in hits[:3])

    # clause 意图下 metadata 明确记录表头词压制开关（只在条款路由时生效）
    clause_hits, clause_meta = search_chunks(
        index, "可用性如何计算？", scope, top_k=5, vector_weight=0.3,
        rerank_mode="lexical", table_routing=True, embed_fn=fake_embed,
    )
    assert clause_meta["table_intent"] == "clause"
    assert clause_meta.get("table_header_suppressed") is True
    assert clause_hits


def test_cross_encoder_unavailable_falls_back_to_lexical(policy_index, monkeypatch):
    index, scope = policy_index

    def broken(*args, **kwargs):
        raise RerankUnavailable("model cache miss")

    monkeypatch.setattr("app.rag.chunk_retriever.cross_encoder_scores", broken)
    hits, meta = search_chunks(
        index, "常规数据导出单次阈值是多少？", scope, top_k=5, vector_weight=0.3,
        rerank_mode="cross_encoder", embed_fn=fake_embed,
    )
    assert hits
    assert meta["rerank"] is True
    assert meta["rerank_status"] == "fallback_lexical"
    assert meta["rerank_effective_mode"] == "lexical"
    assert "model cache miss" in meta["rerank_reason"]
    assert meta["rerank_latency_ms"] >= 0


def test_cross_encoder_scores_are_used_when_available(policy_index, monkeypatch):
    index, scope = policy_index

    def ordered_scores(query, docs):
        # 故意把最后一个候选抬到最高，验证 semantic 分数真的进入排序
        return [float(i) for i in range(len(docs))]

    monkeypatch.setattr("app.rag.chunk_retriever.cross_encoder_scores", ordered_scores)
    hits, meta = search_chunks(
        index, "常规数据导出单次阈值是多少？", scope, top_k=5, vector_weight=0.3,
        rerank_mode="cross_encoder", rerank_top_n=10, embed_fn=fake_embed,
    )
    assert meta["rerank_status"] == "applied"
    assert meta["rerank_effective_mode"] == "cross_encoder"
    assert meta["rerank_top_n"] == 10
    assert len(hits) == 5
    assert hits[0]["rerank_score"] >= hits[-1]["rerank_score"]


def test_search_policy_chunks_wrapper_returns_metadata(policy_index):
    index, _scope = policy_index
    hits, meta = search_policy_chunks(
        "数据导出审批单和操作日志至少留存多久？临时授权有效期最长多少小时，到期怎么办？",
        tenant="default", business_date="2026-06-01", clearance="内部",
        top_k=5, index=index, embed_fn=fake_embed,
        decompose=True, table_routing=True,
    )
    assert hits
    assert meta["subqueries"]
    assert meta["coverage_units"]
    assert meta["elapsed_ms"] >= 0
