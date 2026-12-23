"""HITL interrupt 契约：把冻结计划包装成人工批准请求。"""

from __future__ import annotations

from app.domain.agent import AgentState


def build_interrupt(state: AgentState, ticket_id: str) -> dict | None:
    """从会话状态构造中断请求；无冻结计划时返回 None。"""
    plan = state.answer.frozen_plan if state.answer else None
    if plan is None:
        return None
    return {
        "session_id": state.session_id,
        "ticket_id": ticket_id,
        "plan_digest": plan.digest,
        "question": "是否批准按以下冻结计划提交整改工单？",
        "plan": {
            "case_id": plan.case_id,
            "root_cause_label": plan.root_cause_label,
            "owner_role": plan.owner_role,
            "sop_ref": plan.sop_ref,
            "actions": plan.actions,
            "evidence_refs": plan.evidence_refs,
            "impact": plan.impact,
            "digest": plan.digest,
        },
        "resume_endpoint": f"/api/v1/actions/{ticket_id}/approve",
    }
