"""治理视图 API：报告中心 + 图谱 + 归因复现。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.agent.run_state import run_state_store
from app.agent.session_registry import can_access
from app.api.envelope import envelope
from app.attribution.engine import AblationMode, attribute
from app.common.anomalies import runtime_event_models
from app.common.errors import ApiError
from app.domain.anomaly import AnomalyEvent
from app.report.builder import build_report, save_report
from app.security.auth import current_enterprise_tenant, require_permission

router = APIRouter(prefix="/governance", tags=["governance"])

ROOT = Path(__file__).resolve().parents[3]


def _anomalies() -> list[AnomalyEvent]:
    return runtime_event_models()


class ReportRequest(BaseModel):
    session_id: str | None = None


@router.post("/reports")
def create_report(payload: ReportRequest, request: Request) -> dict:
    require_permission(request, "reports")
    _require_session(payload.session_id)
    state = run_state_store.load(payload.session_id) if payload.session_id else None
    if state is None:
        raise ApiError(
            "SESSION_REQUIRED",
            "请先提供一次已完成的归因会话 session_id 再生成报告；不再用规则快照冒充模型任务结论。",
            status_code=422,
            layer="治理",
        )
    report = build_report(state)
    path = save_report(report) if "error" not in report else None
    return envelope({**report, "saved_to": str(path) if path else None}, request)


@router.get("/reports/{report_id}")
def get_report(report_id: str, request: Request) -> dict:
    path = ROOT / "data" / "reports" / f"{report_id}.json"
    if not path.exists():
        return envelope({"report_id": report_id, "found": False}, request)
    return envelope({**json.loads(path.read_text(encoding="utf-8")), "found": True}, request)


class GraphRequest(BaseModel):
    case_id: str | None = None
    session_id: str | None = None
    mode: str = AblationMode.BIZ_RAG


def _step_support(step, hits) -> str | None:
    """判断一次维度跳转是否有真实检索命中支撑，返回可引用的来源文档编号。

    仅当命中案例的 drill_path / 维度层级的 drill_hint 恰好给出该维度时，
    才算「有证据」；否则是结构可能但未验证的假设边，不伪造溯源字符串。
    """
    for hit in hits:
        if hit.kind == "anomaly_case":
            path = hit.payload.get("drill_path", [])
            if any(item.get("group_by") == step.dim for item in path):
                return hit.evidence_refs[0] if hit.evidence_refs else hit.doc_id
        if hit.kind == "dimension_node":
            hints = hit.payload.get("drill_hint", [])
            if any(item.get("next_group_by") == step.dim for item in hints):
                return hit.evidence_refs[0] if hit.evidence_refs else hit.doc_id
    return None


@router.post("/graph")
def build_graph(payload: GraphRequest, request: Request) -> dict:
    """影响面传导图：异常 + 影响范围 + 全量候选根因 + 处置方案。

    有证据边来自真实检索命中文档的来源编号；无命中支撑的传导标为假设（虚线）。
    每次实时按请求范围调用归因内核，保证与智能助手、整改方案同源。
    """
    _require_session(payload.session_id)
    anomalies = _anomalies()
    if payload.case_id:
        anomaly = next((a for a in anomalies if a.case_id == payload.case_id), None)
        if anomaly is None:
            raise ApiError("ANOMALY_NOT_FOUND", "异常事件不存在", status_code=404, layer="治理")
    else:
        state = run_state_store.load(payload.session_id) if payload.session_id else None
        found = state.anomaly if state and state.anomaly else None
        anomaly = found or (anomalies[0] if anomalies else None)
    if anomaly is None:
        raise ApiError("ANOMALY_NOT_FOUND", "暂无异常事件", status_code=404, layer="治理")

    result = attribute(anomaly, mode=payload.mode, scope=anomaly.scope)
    hits = result["retrieval_hits"]
    hypotheses = result["hypotheses"]
    nodes: list[dict] = []
    edges: list[dict] = []

    nodes.append({
        "id": "anomaly",
        "label": f"{anomaly.scope.get('region', '全域')} {anomaly.metric_name} 异常",
        "type": "anomaly",
        "observation": anomaly.symptom_text,
        "scope": anomaly.scope,
    })

    # 受影响范围节点：异常 scope 中已经锁定的业务对象（大区 / 品类 / 企业等）
    for key, value in anomaly.scope.items():
        node_id = f"scope-{key}"
        nodes.append({
            "id": node_id,
            "label": str(value),
            "type": "affected",
            "subtree": "scope",
            "observation": f"影响范围：{key} = {value}",
        })
        edges.append({
            "source": "anomaly",
            "target": node_id,
            "marked": "evidence",
            "label": "影响范围",
            "kind": "scope",
            "evidence_ref": None,
        })

    for index, step in enumerate(result["jump_path"], 1):
        node_id = f"dim-{index}"
        nodes.append({
            "id": node_id,
            "label": step.dim,
            "type": "dimension",
            "subtree": step.subtree,
            "observation": step.observation,
        })
        previous = "anomaly" if index == 1 else f"dim-{index - 1}"
        support = _step_support(step, hits)
        edges.append({
            "source": previous,
            "target": node_id,
            "marked": "evidence" if support else "hypothesis",
            "label": step.observation,
            "kind": "jump",
            "cross_subtree": step.cross_subtree,
            "evidence_ref": support,
        })

    # 证据通道命中的文档按根因族归档：只给真正有证据文档支撑的候选标实线
    evidence_refs_by_family: dict[str, list[str]] = {}
    for hit in hits:
        if hit.channel != "evidence":
            continue
        refs = hit.evidence_refs or [hit.doc_id]
        evidence_refs_by_family.setdefault(hit.root_cause_family, []).extend(refs)

    last_node = f"dim-{len(result['jump_path'])}" if result["jump_path"] else "anomaly"
    for index, hypothesis in enumerate(hypotheses[:3]):
        node_id = f"hyp-{index}"
        support_refs = evidence_refs_by_family.get(hypothesis.family, [])
        nodes.append({
            "id": node_id,
            "label": hypothesis.label,
            "type": "root_cause",
            "family": hypothesis.family,
            "score": hypothesis.score,
            "observation": hypothesis.rationale,
            "verified": bool(support_refs),
        })
        edges.append({
            "source": last_node,
            "target": node_id,
            "marked": "evidence" if support_refs else "hypothesis",
            "label": "最可能根因" if index == 0 else "候选根因",
            "kind": "hypothesis",
            "evidence_ref": support_refs[0] if support_refs else None,
        })

    if result["frozen_plan"]:
        plan = result["frozen_plan"]
        nodes.append({
            "id": "plan",
            "label": f"处置方案 · {plan.sop_ref}",
            "type": "action",
            "owner": plan.owner_role,
            "observation": "；".join(plan.actions[:4]),
            "digest": plan.digest,
            "actions": list(plan.actions),
        })
        edges.append({
            "source": "hyp-0" if hypotheses else last_node,
            "target": "plan",
            "marked": "hypothesis",
            "label": "待确认方案",
            "kind": "action",
            "evidence_ref": None,
        })

    return envelope({
        "case_id": anomaly.case_id,
        "summary": {
            "case_id": anomaly.case_id,
            "metric_id": anomaly.metric_id,
            "metric_name": anomaly.metric_name,
            "scope": anomaly.scope,
            "symptom_text": anomaly.symptom_text,
            "detected_at": anomaly.detected_at.strftime("%Y-%m-%d %H:%M"),
            "deviation_ratio": anomaly.deviation_ratio,
            "zscore": anomaly.zscore,
        },
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "evidence_edges": sum(1 for e in edges if e["marked"] == "evidence"),
            "hypothesis_edges": sum(1 for e in edges if e["marked"] == "hypothesis"),
            "evidence_coverage": result["evidence"]["coverage"],
            "hypothesis_count": len(hypotheses[:3]),
            "jump_steps": len(result["jump_path"]),
        },
    }, request)


def _require_session(session_id: str | None) -> None:
    if session_id and not can_access(session_id, current_enterprise_tenant()):
        raise ApiError("SESSION_NOT_FOUND", "会话不存在", status_code=404, layer="会话")
