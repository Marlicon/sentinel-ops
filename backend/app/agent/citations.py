"""把工具调用记录整理成用户可核验的结构化依据。

约定：
- ``citations`` / ``evidence_citations`` 是业务引用，不是工具 traceId；
  工具链路 ID 单独放 ``tool_trace_ids``。
- 合同引文维持 ``contract_citations`` 独立通道（合同号/版本/条款/页码/原文），
  这里只汇总知识卡、制度块与证据原文，避免前端重复展示。
"""

from __future__ import annotations

from typing import Any

MAX_EVIDENCE_CITATIONS = 12


def _compact(value: Any, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _knowledge_citation(item: dict[str, Any]) -> dict[str, Any] | None:
    ref = str(item.get("ref") or item.get("doc_id") or "").strip()
    if not ref:
        return None
    return {
        "source": "knowledge",
        "ref": ref,
        "doc_id": item.get("doc_id"),
        "title": _compact(item.get("title") or "业务知识", 120),
        "snippet": _compact(item.get("snippet") or item.get("body"), 240),
        "category": str(item.get("category") or ""),
        "channel": str(item.get("channel") or ""),
        "evidence_refs": list(item.get("evidence_refs") or [])[:5],
    }


def _policy_citation(item: dict[str, Any]) -> dict[str, Any] | None:
    ref = str(item.get("chunk_id") or "").strip()
    if not ref:
        policy_no = str(item.get("policy_no") or item.get("policy_id") or "").strip()
        section = str(item.get("section_no") or "").strip()
        ref = f"{policy_no}#{section}" if policy_no else ""
    if not ref:
        return None
    title = (
        item.get("section_title")
        or item.get("policy_no")
        or item.get("policy_id")
        or "制度条款"
    )
    location_parts = [
        str(part)
        for part in (
            item.get("policy_no") or item.get("policy_id"),
            item.get("version"),
            item.get("section_no"),
        )
        if part
    ]
    return {
        "source": "policy",
        "ref": ref,
        "doc_id": item.get("doc_id"),
        "chunk_id": item.get("chunk_id"),
        "policy_no": item.get("policy_no"),
        "policy_id": item.get("policy_id"),
        "version": item.get("version"),
        "section_no": item.get("section_no"),
        "title": _compact(title, 120),
        "location": " · ".join(location_parts),
        "snippet": _compact(item.get("text") or item.get("body"), 240),
        "page": item.get("page"),
    }


def _fetched_citation(item: dict[str, Any]) -> dict[str, Any] | None:
    ref = str(item.get("ref") or "").strip()
    if not ref:
        return None
    return {
        "source": "evidence",
        "ref": ref,
        "doc_id": item.get("doc_id"),
        "title": _compact(item.get("title") or "证据原文", 120),
        "snippet": _compact(item.get("snippet") or item.get("text"), 240),
        "evidence_refs": [ref],
    }


def build_evidence_citations(tool_calls: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """从本轮工具调用记录抽取依据，按 ref + source 去重并限长。"""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(item: dict[str, Any] | None) -> None:
        if item is None or len(out) >= MAX_EVIDENCE_CITATIONS:
            return
        key = (str(item.get("source") or ""), str(item.get("ref") or ""))
        if not key[1] or key in seen:
            return
        seen.add(key)
        out.append(item)

    for call in tool_calls or []:
        if not isinstance(call, dict):
            continue
        for raw in call.get("knowledge_citations") or []:
            if isinstance(raw, dict):
                add(_knowledge_citation(raw))
        if call.get("name") == "search_policy_chunks":
            for raw in call.get("citations") or []:
                if isinstance(raw, dict):
                    add(_policy_citation(raw))
        for raw in call.get("fetched_evidence") or []:
            if isinstance(raw, dict):
                add(_fetched_citation(raw))
    return out


def citation_refs(citations: list[dict[str, Any]] | None) -> list[str]:
    return [
        str(item.get("ref"))
        for item in (citations or [])
        if isinstance(item, dict) and item.get("ref")
    ]
