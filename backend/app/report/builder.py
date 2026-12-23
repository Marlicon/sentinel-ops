"""报告构建器：从 AgentState 生成结构化报告，每条结论挂 evidence_ref。

报告字段对齐 L1 §4.10：任务类型 / 现象 / 口径 / 路由摘要 / 跳转路径 / 根因与置信度 /
证据引用 / 影响面 / 历史对照 / 处置建议 / 未解决边界。版本快照记录语料版本与口径版本，
口径变更后可被识别为需复核。报告存 data/reports/（运行产物，入库忽略）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.agent.run_state import run_state_store
from app.domain.agent import AgentState

ROOT = Path(__file__).resolve().parents[3]
REPORT_DIR = ROOT / "data" / "reports"

CORPUS_VERSION = "v1"


def build_report(state: AgentState) -> dict:
    answer = state.answer
    if answer is None:
        return {"error": "无任务结论，无法生成报告", "session_id": state.session_id}

    evidence_refs = list(dict.fromkeys(answer.citations))
    top = answer.hypotheses[0] if answer.hypotheses else None
    report = {
        "report_id": f"RPT-{state.trace_id[:12]}",
        "session_id": state.session_id,
        "trace_id": state.trace_id,
        "task_type": answer.task_type.value,
        "headline": answer.headline,
        "sections": {
            "phenomenon": {
                "text": state.anomaly.symptom_text if state.anomaly else state.user_text,
                "metric": state.anomaly.metric_id if state.anomaly else None,
                "scope": state.anomaly.scope if state.anomaly else state.current_scope,
                "evidence_ref": f"anomaly#{state.anomaly.case_id}" if state.anomaly else None,
            },
            "definition": {
                "version": "v1",
                "evidence_ref": answer.citations[0] if answer.citations else None,
            },
            "route_summary": {
                "decision": state.router.decision.value if state.router else None,
                "confidence": state.router.confidence if state.router else None,
                "evidence_ref": f"trace#router/{state.trace_id[:8]}",
            },
            "jump_path": {
                "steps": [s.model_dump() for s in answer.jump_path],
                "evidence_ref": f"trace#diagnose/{state.trace_id[:8]}",
            },
            "root_cause": {
                "family": top.family if top else None,
                "label": top.label if top else None,
                "confidence": round(top.score, 6) if top else None,
                "verified": top.verified if top else False,
                "evidence_ref": top.evidence_refs[0] if top and top.evidence_refs else None,
            },
            "impact": state.answer.frozen_plan.impact if state.answer.frozen_plan else {},
            "evidence": {"refs": evidence_refs, "count": len(evidence_refs)},
            "recommendation": {
                "sop": state.answer.frozen_plan.sop_ref if state.answer.frozen_plan else None,
                "owner": state.answer.frozen_plan.owner_role if state.answer.frozen_plan else None,
                "plan_digest": state.answer.frozen_plan.digest if state.answer.frozen_plan else None,
                "evidence_ref": f"plan#{state.answer.frozen_plan.digest}" if state.answer.frozen_plan else None,
            },
            "unresolved": answer.pending_questions,
        },
        "narrative": answer.narrative,
        "versions": {"corpus": CORPUS_VERSION, "metric": "v1"},
    }
    report["citation_coverage"] = _citation_coverage(report)
    digest_src = json.dumps(report["sections"], ensure_ascii=False, sort_keys=True)
    report["snapshot_digest"] = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:16]
    return report


def _citation_coverage(report: dict) -> float:
    """引用覆盖率：有 evidence_ref 的论证节占比（口径/路由/现象/根因/建议）。"""
    keys = ["phenomenon", "definition", "route_summary", "root_cause", "recommendation"]
    covered = sum(1 for k in keys if report["sections"][k].get("evidence_ref"))
    return round(covered / len(keys), 4)


def save_report(report: dict) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORT_DIR / f"{report['report_id']}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def report_from_session(session_id: str) -> dict | None:
    state = run_state_store.load(session_id)
    return build_report(state) if state else None
