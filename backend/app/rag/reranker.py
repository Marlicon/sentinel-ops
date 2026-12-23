"""可选 LLM rerank：只对稀疏/向量融合后的候选排序，不扩大召回集合。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.domain.agent import RetrievalHit
from app.llm.client import chat_or_none, parse_json

RERANK_SYSTEM = """你是业务知识检索重排器。根据用户问题对候选文档排序。
只输出 JSON：{"ranking":["doc_id_1","doc_id_2"]}。
只能使用输入中的 doc_id，不得新增；与问题无关的文档排在后面。"""


def rerank_hits(
    query: str,
    hits: list[RetrievalHit],
    *,
    model_fn: Callable[..., Any] | None = None,
) -> tuple[list[RetrievalHit], dict[str, Any]]:
    if not hits:
        return hits, {"requested": True, "applied": False, "reason": "empty_candidates"}
    candidates = [
        {"doc_id": hit.doc_id, "title": hit.title, "body": hit.body[:240]}
        for hit in hits
    ]
    import json

    user = json.dumps({"query": query, "candidates": candidates}, ensure_ascii=False)
    response = model_fn(RERANK_SYSTEM, user) if model_fn else chat_or_none(
        RERANK_SYSTEM, user, feature="rerank", json_mode=True, max_tokens=800
    )
    if response is None:
        return hits, {"requested": True, "applied": False, "reason": "disabled_or_unavailable"}
    try:
        ranking = parse_json(response.text).get("ranking", [])
    except (TypeError, ValueError):
        return hits, {"requested": True, "applied": False, "reason": "invalid_model_json"}
    if not isinstance(ranking, list):
        return hits, {"requested": True, "applied": False, "reason": "invalid_ranking"}

    by_id = {hit.doc_id: hit for hit in hits}
    ordered_ids = list(dict.fromkeys(doc_id for doc_id in ranking if doc_id in by_id))
    ordered = [by_id[doc_id] for doc_id in ordered_ids]
    ordered.extend(hit for hit in hits if hit.doc_id not in ordered_ids)
    valid = bool(ordered_ids) and len(ordered) == len(hits)
    return (
        ordered if valid else hits,
        {"requested": True, "applied": valid, "model": response.model, "returned_ids": len(ordered_ids)},
    )
