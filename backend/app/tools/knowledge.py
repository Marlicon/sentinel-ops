"""search_knowledge：业务语料检索的模型可调用入口（整改 R1/R3）。

两条硬约束：
- 防泄漏在工具层强制执行：holdout_family 由执行上下文传入并透传到检索层，
  留出族的案例卡与证据文档对模型不可见，不依赖 prompt 自觉；
- ground_truth 永不下发给模型：命中卡的 payload 只回传业务字段，答案标注被剥离。
"""

from __future__ import annotations

import time
from datetime import date
from typing import Any

from app.common.errors import new_trace_id
from app.config import settings
from app.domain.agent import RetrievalHit
from app.rag.reranker import rerank_hits
from app.rag.retriever import reflect, retrieve_with_metadata
from app.tools.schema import SearchKnowledgeArgs, SearchPolicyChunksArgs


def _public_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """剥离评测答案字段；drill_path / applies_to / 口径等业务字段保留。"""
    return {k: v for k, v in payload.items() if k != "ground_truth"}


def public_hit(hit: RetrievalHit) -> dict[str, Any]:
    return {
        "doc_id": hit.doc_id,
        "kind": hit.kind,
        "title": hit.title,
        "body": hit.body,
        "channel": hit.channel,
        "score": hit.rrf_score,
        "root_cause_family": hit.root_cause_family,
        "evidence_refs": hit.evidence_refs,
        "payload": _public_payload(hit.payload),
    }


def search_knowledge(
    args: SearchKnowledgeArgs,
    *,
    holdout_family: str | None = None,
    exclude_case_ids: set[str] | None = None,
) -> dict:
    allowed = set(args.kinds) if args.kinds else None
    hits, channels = retrieve_with_metadata(
        args.query,
        holdout_family=holdout_family,
        allowed_kinds=allowed,
        exclude_case_ids=exclude_case_ids,
        top_n=args.top_n,
    )
    coverage: dict[str, float] | None = None
    if args.reflect:
        hits, coverage = reflect(
            args.query,
            hits,
            holdout_family=holdout_family,
            allowed_kinds=allowed,
            exclude_case_ids=exclude_case_ids,
        )
    rerank_metadata = None
    if args.rerank:
        hits, rerank_metadata = rerank_hits(args.query, hits)
    return {
        "ok": True,
        "query": args.query,
        "hit_count": len(hits),
        "hits": [public_hit(h) for h in hits],
        "coverage": coverage,
        "channels": channels,
        "rerank": rerank_metadata,
        "holdout_family": holdout_family,
        "traceId": new_trace_id(),
        "layer": "tool",
    }


# ---------------------------------------------------------------------------
# R3：制度结构化块检索（search_policy_chunks）
# ---------------------------------------------------------------------------


class _DynamicPolicyIndex:
    """块索引缺失时的动态回退适配器：同一作用域过滤 + 动态向量打分。"""

    backend = "dynamic"

    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self._chunks = chunks

    def list_chunks(self, scope: Any) -> list[dict[str, Any]]:
        from app.rag.chunk_index import _scope_match

        return [dict(row) for row in self._chunks if _scope_match(row, scope)]

    def search_vector(
        self, query: str, scope: Any, *, top_k: int = 10, embed_fn: Any | None = None,
    ) -> list[dict[str, Any]]:
        from app.rag.vector_index import vector_scores_for_documents

        rows = self.list_chunks(scope)
        if not rows or top_k < 1:
            return []
        docs = [
            {
                "id": row["chunk_id"],
                "title": row.get("title", ""),
                "body": row.get("text", ""),
                "keywords": list(row.get("keywords") or []),
            }
            for row in rows
        ]
        scores = vector_scores_for_documents(query, docs, embed_fn=embed_fn)
        order = sorted(range(len(rows)), key=lambda idx: (scores[idx], -idx), reverse=True)[:top_k]
        return [
            {"chunk_id": rows[idx]["chunk_id"], "vector_score": round(float(scores[idx]), 6)}
            for idx in order
        ]


def _dynamic_policy_chunks() -> list[dict[str, Any]]:
    from corpus.policy.specs import build_policy_docs

    from app.rag.chunking import chunk_policy

    return [chunk.to_dict() for doc in build_policy_docs() for chunk in chunk_policy(doc)]


def _trusted_policy_scope(context: Any) -> tuple[str, str, str]:
    """只从服务端上下文构造作用域，绝不从工具 args 读 tenant/clearance。"""
    scope = getattr(context, "scope", None) or {}
    principal = getattr(context, "contract_principal", None)
    if principal is None:
        from app.contracts.retrieval import configured_demo_principal

        principal = configured_demo_principal()
    if principal is not None:
        tenant, clearance = principal.tenant, principal.clearance
    else:
        from app.security.auth import current_enterprise_tenant

        tenant = current_enterprise_tenant() or "default"
        clearance = settings.contract_demo_clearance or "内部"
    # 服务端会话 scope 显式携带 tenant/clearance 时作为可信上下文优先；
    # 工具 args 没有这些字段，模型无法伪造。
    tenant = str(scope.get("tenant") or tenant)
    clearance = str(scope.get("clearance") or clearance)
    # business_date 是会话中显式选择的时间范围（不是模型可伪造的工具参数）。
    business_date = scope.get("business_date") or date.today().isoformat()
    return tenant, clearance, business_date


def _policy_citation(hit: dict[str, Any]) -> dict[str, Any]:
    return {
        "chunk_id": hit.get("chunk_id"),
        "doc_id": hit.get("doc_id"),
        "doc_type": "policy",
        "tenant": hit.get("tenant"),
        "confidentiality": hit.get("confidentiality"),
        "policy_id": hit.get("policy_id") or hit.get("doc_id"),
        "policy_no": hit.get("policy_no"),
        "version": hit.get("version"),
        "section_no": hit.get("source_unit") or hit.get("section_no") or hit.get("clause_no"),
        "section_title": hit.get("article_title") or hit.get("section_path") or hit.get("title"),
        "char_start": hit.get("char_start"),
        "char_end": hit.get("char_end"),
        "page": hit.get("page"),
        "text": hit.get("text") or hit.get("body") or "",
        "score": hit.get("score"),
    }


def search_policy_chunks(
    args: SearchPolicyChunksArgs,
    context: Any | None = None,
    *,
    index: Any | None = None,
    embed_fn: Any | None = None,
) -> dict[str, Any]:
    """制度问答的块级入口：可信作用域 + 持久索引优先，缺失时动态向量回退。

    引用带 policy_id / policy_no / version / section_no / char_start / char_end；
    章节或表格块的 ``section_no`` 来自 source_unit（如 ``5.1``、``table:表 1 ...``）。
    """
    from app.rag.chunk_index import ChunkIndex, ChunkIndexUnavailable
    from app.rag.chunk_retriever import search_policy_chunks as block_search

    context = context or _tool_context()
    tenant, clearance, business_date = _trusted_policy_scope(context)
    started = time.perf_counter()
    source = "chunk_index"
    meta: dict[str, Any] = {}
    hits: list[dict[str, Any]] = []
    actual_index = index if index is not None else ChunkIndex()
    index_exists = bool(getattr(actual_index, "exists", lambda: False)())
    need_fallback = False
    try:
        if index_exists:
            hits, meta = block_search(
                args.query, tenant=tenant, business_date=business_date,
                clearance=clearance, top_k=args.top_n, index=actual_index,
                rerank=True, rerank_mode="lexical", embed_fn=embed_fn,
                decompose=True, table_routing=True,
            )
            need_fallback = int(meta.get("candidate_count", 0) or 0) == 0
        else:
            need_fallback = True
    except ChunkIndexUnavailable as exc:
        meta = {"vector_reason": str(exc)[:240], "candidate_count": 0}
        hits = []
        need_fallback = True
    if need_fallback:
        # 索引不存在、该作用域没有制度块或索引读失败：动态向量回退并显式标记。
        dynamic = _DynamicPolicyIndex(_dynamic_policy_chunks())
        hits, meta = block_search(
            args.query, tenant=tenant, business_date=business_date,
            clearance=clearance, top_k=args.top_n, index=dynamic,
            rerank=True, rerank_mode="lexical", embed_fn=embed_fn,
            decompose=True, table_routing=True,
        )
        source = "dynamic_fallback"
    citations = [_policy_citation(hit) for hit in hits]
    meta = {
        **meta,
        "vector_source": source,
        "tenant": tenant,
        "clearance": clearance,
        "business_date": business_date,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    return {
        "ok": True,
        "query": args.query,
        "hit_count": len(citations),
        "hits": citations,
        "citations": citations,
        "vector_source": source,
        "metadata": meta,
        "traceId": new_trace_id(),
        "layer": "tool",
    }


def _tool_context() -> Any:
    from app.tools.executor import ToolContext

    return ToolContext()
