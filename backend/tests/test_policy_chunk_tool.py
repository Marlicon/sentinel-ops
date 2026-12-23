"""R3 制度块工具：引用定位、可信作用域、缺索引回退与 trace 元数据。"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from pathlib import Path

import pytest
from corpus.policy.specs import build_policy_docs

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.agent.loop import run_agent_loop
from app.contracts.retrieval import ContractPrincipal
from app.llm.client import LlmResponse, ToolCall
from app.rag.chunk_index import ChunkIndex
from app.rag.chunking import chunk_policy
from app.tools.executor import ToolContext
from app.tools.knowledge import search_policy_chunks
from app.tools.schema import SearchPolicyChunksArgs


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
    docs = [
        doc for doc in build_policy_docs()
        if doc.version == "V2.0" and doc.policy_id in {"POL-DATA-HD", "POL-DATA-HN"}
    ]
    chunks = [chunk for doc in docs for chunk in chunk_policy(doc)]
    index = ChunkIndex(tmp_path / "policy_tool.sqlite")
    index.sync(chunks, embed_fn=fake_embed)
    return index


def context(tenant="default", clearance="内部"):
    return ToolContext(
        scope={"business_date": "2026-06-01"},
        contract_principal=ContractPrincipal(tenant, frozenset({1}), clearance),
    )


def test_policy_chunk_tool_returns_reference_locators(policy_index):
    result = search_policy_chunks(
        SearchPolicyChunksArgs(query="数据安全制度中常规数据导出单次阈值是多少？", top_n=5),
        context(), index=policy_index, embed_fn=fake_embed,
    )
    assert result["ok"] is True
    assert result["vector_source"] == "chunk_index"
    assert result["hit_count"] == 5
    citation = result["hits"][0]
    assert citation["policy_id"] == "POL-DATA-HD"
    assert citation["policy_no"] == "ZD-DATA-HD"
    assert citation["version"] == "V2.0"
    assert citation["section_no"] == "5.1"
    assert citation["char_start"] < citation["char_end"]
    assert citation["text"]
    assert result["metadata"]["candidate_count"] > 0
    assert result["metadata"]["vector_source"] == "chunk_index"
    assert result["metadata"]["elapsed_ms"] >= 0
    assert "channel_count" in result["metadata"]
    assert "vector_reason" in result["metadata"]
    assert "query_rewritten" in result["metadata"]
    assert "temporal_version_boost" in result["metadata"]
    assert "rerank" in result["metadata"]


def test_policy_chunk_tool_uses_trusted_tenant_scope(policy_index):
    # 工具参数没有 tenant/clearance 字段；作用域只来自服务端 principal。
    default = search_policy_chunks(
        SearchPolicyChunksArgs(query="数据安全制度中常规数据导出单次阈值是多少？"),
        context("default"), index=policy_index, embed_fn=fake_embed,
    )
    south = search_policy_chunks(
        SearchPolicyChunksArgs(query="数据安全制度中常规数据导出单次阈值是多少？"),
        context("tenant-south"), index=policy_index, embed_fn=fake_embed,
    )
    assert default["hits"] and south["hits"]
    assert {hit["tenant"] for hit in default["hits"]} == {"default"}
    assert {hit["tenant"] for hit in south["hits"]} == {"tenant-south"}
    assert default["hits"][0]["policy_id"] == "POL-DATA-HD"
    assert south["hits"][0]["policy_id"] == "POL-DATA-HN"
    assert "tenant" not in SearchPolicyChunksArgs.model_fields
    assert "clearance" not in SearchPolicyChunksArgs.model_fields


def test_policy_chunk_tool_honours_trusted_scope_fields(policy_index):
    # 内部会话 scope 的 tenant/clearance 也属于可信上下文；工具 args 仍没有这些字段。
    scoped_context = ToolContext(
        scope={"tenant": "tenant-south", "clearance": "内部", "business_date": "2026-06-01"},
        contract_principal=ContractPrincipal("default", frozenset({1}), "内部"),
    )
    result = search_policy_chunks(
        SearchPolicyChunksArgs(query="数据安全制度中常规数据导出单次阈值是多少？"),
        scoped_context, index=policy_index, embed_fn=fake_embed,
    )
    assert result["hits"] and {hit["tenant"] for hit in result["hits"]} == {"tenant-south"}
    assert result["metadata"]["tenant"] == "tenant-south"


def test_missing_chunk_index_falls_back_to_dynamic_vectors(tmp_path):
    missing = ChunkIndex(tmp_path / "does-not-exist.sqlite")
    result = search_policy_chunks(
        SearchPolicyChunksArgs(query="数据安全制度中常规数据导出单次阈值是多少？", top_n=3),
        context(), index=missing, embed_fn=fake_embed,
    )
    assert result["ok"] is True
    assert result["vector_source"] == "dynamic_fallback"
    assert result["metadata"]["vector_source"] == "dynamic_fallback"
    assert result["hits"]
    assert result["hits"][0]["policy_id"] == "POL-DATA-HD"
    assert result["hits"][0]["section_no"] == "5.1"
    citation = result["hits"][0]
    assert citation["char_start"] < citation["char_end"]


def _resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock-model", prompt_tokens=10, completion_tokens=5,
        latency_ms=1, tool_calls=tool_calls,
    )


def test_agent_loop_trace_records_retrieval_metadata_and_chunk_ids(monkeypatch):
    tool_result = {
        "ok": True,
        "query": "数据导出阈值是多少？",
        "hit_count": 1,
        "hits": [{"chunk_id": "POL-DATA-HD:V2.0:section:5.1"}],
        "citations": [{
            "chunk_id": "POL-DATA-HD:V2.0:section:5.1",
            "policy_id": "POL-DATA-HD", "policy_no": "ZD-DATA-HD", "version": "V2.0",
            "section_no": "5.1", "char_start": 1601, "char_end": 1726,
        }],
        "metadata": {
            "channel_count": 3, "vector_reason": "", "candidate_count": 272,
            "query_rewritten": True, "temporal_version_boost": False,
            "rerank": True, "elapsed_ms": 12.5, "vector_source": "chunk_index",
        },
        "traceId": "trace-policy",
    }
    monkeypatch.setattr(
        "app.tools.executor.search_policy_chunks_tool",
        lambda args, context: tool_result,
    )
    calls = []

    def model_fn(messages, **kwargs):
        calls.append(len(messages))
        if len(calls) == 1:
            tc = ToolCall(
                id="c1", name="search_policy_chunks",
                arguments=json.dumps({"query": "数据导出阈值是多少？"}, ensure_ascii=False),
            )
            return _resp(tool_calls=(tc,))
        return _resp(text="依据 5.1 条，阈值见引用。")

    result = run_agent_loop(
        system="s", user="u", tool_names=["search_policy_chunks"],
        model_fn=model_fn, context=context(),
    )
    assert result.ok
    trace_record = result.tool_calls[0]
    assert trace_record["chunk_ids"] == ["POL-DATA-HD:V2.0:section:5.1"]
    meta = trace_record["retrieval_metadata"]
    assert meta["channel_count"] == 3
    assert meta["candidate_count"] == 272
    assert meta["vector_reason"] == ""
    assert meta["query_rewritten"] is True
    assert meta["temporal_version_boost"] is False
    assert meta["rerank"] is True
    assert meta["elapsed_ms"] == 12.5
    assert trace_record["citations"][0]["policy_id"] == "POL-DATA-HD"
