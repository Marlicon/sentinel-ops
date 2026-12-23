"""把 AgentState 映射为会话工件卡（批次 1）。

工件是消息里的结构化产物，前端据此渲染卡片而不是让用户去翻页：
metric（取数结果）/ attribution（归因假设与跳转路径）/ plan（待批准整改草案）/
compose（复合任务 DAG）/ evidence（引用列表）。

只做确定性映射，不调用模型、不改写结论；缺什么就不产出对应卡片。
"""

from __future__ import annotations

from typing import Any

from app.domain.agent import AgentState


def build_artifacts(state: AgentState) -> list[dict[str, Any]]:
    """返回 [{type, title, payload, evidence_refs}]，顺序固定，便于前端稳定渲染。"""
    answer = state.answer
    if answer is None:
        return []

    cards: list[dict[str, Any]] = []

    summary = answer.result_summary
    if summary is not None:
        cards.append({
            "type": "metric",
            "title": f"指标 {summary.metric_id} 合计 {summary.total}",
            "payload": {
                "metric_id": summary.metric_id,
                "total": summary.total,
                "slices": summary.slices[:10],
                "others_share": summary.others_share,
                "agg": summary.agg,
                "raw_ref": summary.raw_ref,
            },
            "evidence_refs": [summary.raw_ref] if summary.raw_ref else [],
        })

    if answer.hypotheses:
        top = answer.hypotheses[0]
        cards.append({
            "type": "attribution",
            "title": f"根因假设：{top.label}",
            "payload": {
                "case_id": state.anomaly.case_id if state.anomaly else None,
                "hypotheses": [h.model_dump() for h in answer.hypotheses[:3]],
                "jump_path": [step.model_dump() for step in answer.jump_path],
                "evidence_coverage": state.evidence_coverage,
            },
            "evidence_refs": list(dict.fromkeys(top.evidence_refs)),
        })

    plan = answer.frozen_plan
    if plan is not None:
        cards.append({
            "type": "plan",
            "title": f"整改草案：{plan.root_cause_label}",
            "payload": {
                **plan.model_dump(),
                "needs_approval": True,
                "status": state.status.value,
            },
            "evidence_refs": list(plan.evidence_refs),
        })

    for item in answer.sql_results or []:
        if not isinstance(item, dict):
            continue
        sql = item.get("sql") or ""
        row_count = int(item.get("row_count") or 0)
        cards.append({
            "type": "sql_result",
            "title": f"SQL 查询结果 · {row_count} 行",
            "payload": {
                "status": item.get("status") or "answered",
                "sql": sql,
                "columns": item.get("columns") or [],
                "rows": item.get("rows") or [],
                "row_count": row_count,
                "truncated": bool(item.get("truncated")),
                "query_id": item.get("query_id"),
                "dataset_version": item.get("dataset_version"),
                "data_as_of": item.get("data_as_of"),
                "execution_ms": item.get("execution_ms"),
                "normalized_sql": item.get("normalized_sql"),
                "attempts": item.get("attempts") or [],
                "usage": item.get("usage") or {},
                "request_ids": item.get("request_ids") or [],
                "message": item.get("message") or "",
                "question": item.get("question") or "",
                "explanation": item.get("explanation") or "",
                "missing": item.get("missing") or [],
                "refusal_code": item.get("refusal_code"),
                "error": item.get("error"),
            },
            "evidence_refs": [],
        })

    if answer.report:
        report = dict(answer.report)
        cards.append({
            "type": "report",
            "title": str(report.get("title") or "监控报告"),
            "payload": report,
            "evidence_refs": list(answer.report_evidence_refs)[:20],
        })

    dag = state.plan if isinstance(state.plan, dict) else None
    if dag and dag.get("steps"):
        steps = dag["steps"]
        cards.append({
            "type": "compose",
            "title": f"复合任务 {len(steps)} 步",
            "payload": {
                "steps": steps,
                "records": dag.get("records", []),
                "source": dag.get("source"),
            },
            "evidence_refs": [],
        })

    evidence_citations = list(answer.evidence_citations or [])
    if evidence_citations or answer.citations:
        refs = [
            str(item.get("ref"))
            for item in evidence_citations
            if isinstance(item, dict) and item.get("ref")
        ] or list(answer.citations[:10])
        cards.append({
            "type": "evidence",
            "title": f"引用 {len(refs)} 条",
            "payload": {
                "citations": list(answer.citations[:10]),
                "evidence_citations": evidence_citations,
            },
            "evidence_refs": refs,
        })

    return cards
