"""运行状态只读观测：工作状态 / 会话状态 / 业务语料（不是自动记忆系统）。

``harness/memory.layers`` 只是把当前 AgentState 和 RAG 文档计数投影给诊断接口；
它不抽取、不整合、不跨会话学习。长期业务知识在 RAG，已批准结论在 ``confirmed_conclusions``。
"""

from __future__ import annotations

from app.agent.run_state import run_state_store
from app.config import settings
from app.domain.agent import MemoryLayer
from app.rag.store import docs_for_task


def layers(session_id: str | None = None) -> dict:
    state = run_state_store.load(session_id) if session_id else None
    working = {
        "layer": MemoryLayer.WORKING.value,
        "fields": ["user_text", "router", "plan", "retrieval_hits", "tool_calls", "result_summaries"],
        "present": bool(state),
        "compressed_results": len(state.result_summaries) if state else 0,
        "trace_events": len(state.trace) if state else 0,
    }
    session = {
        "layer": MemoryLayer.SESSION.value,
        "scope": state.current_scope if state else {},
        "excluded_dimensions": len(state.excluded_dimensions) if state else 0,
        "confirmed_conclusions": state.confirmed_conclusions if state else [],
        "turn_id": state.turn_id if state else 0,
    }
    docs = docs_for_task()
    long_term = {
        "layer": MemoryLayer.LONG_TERM.value,
        "docs": len(docs),
        "by_kind": {kind: sum(1 for d in docs if d["kind"] == kind) for kind in sorted({d["kind"] for d in docs})},
        "citation_refs": state.answer.citations[:8] if state and state.answer else [],
    }
    return {
        "session_id": session_id,
        "layers": [working, session, long_term],
        "context_budget": {
            "max_drill_steps": settings.max_drill_steps,
            "result_summaries_in_context": len(state.result_summaries) if state else 0,
            "raw_rows_exposed": False,
        },
    }
