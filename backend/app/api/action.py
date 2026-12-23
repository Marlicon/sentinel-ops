"""行动闭环 API：草案、interrupt、人工批准、幂等落库与事件回放。"""

from __future__ import annotations

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel

from app.actions import store
from app.actions.hitl import build_interrupt
from app.agent.run_state import run_state_store
from app.agent.session_registry import can_access
from app.api.envelope import envelope
from app.attribution.engine import AblationMode, attribute
from app.common.anomalies import runtime_event_models
from app.common.errors import ApiError
from app.domain.anomaly import AnomalyEvent
from app.security.auth import current_enterprise_tenant, require_permission, resolve_actor

router = APIRouter(prefix="/actions", tags=["actions"])

def _anomaly(case_id: str) -> AnomalyEvent:
    for item in runtime_event_models():
        if item.case_id == case_id:
            return item
    raise ApiError("CASE_NOT_FOUND", "归因案例不存在", status_code=404, layer="取数")


class DraftRequest(BaseModel):
    session_id: str | None = None
    case_id: str | None = None
    idempotency_key: str | None = None


@router.post("/drafts")
def create_draft(payload: DraftRequest, request: Request) -> dict:
    """冻结计划 → 待批准草案。模型不持有写权限。"""
    if payload.session_id and not can_access(payload.session_id, current_enterprise_tenant()):
        raise ApiError("SESSION_NOT_FOUND", "会话不存在", status_code=404, layer="会话")
    state = run_state_store.load(payload.session_id) if payload.session_id else None
    if state and state.answer and state.answer.frozen_plan:
        plan = state.answer.frozen_plan
        anomaly = state.anomaly
        case_id = anomaly.case_id if anomaly else plan.case_id
        session_id = state.session_id
        plan_source = "model"
    else:
        case_id = payload.case_id or "CASE-FIRM-01"
        anomaly = _anomaly(case_id)
        plan = attribute(anomaly, mode=AblationMode.BIZ_RAG, scope=anomaly.scope)["frozen_plan"]
        session_id = None
        plan_source = "rule"
    if plan is None:
        raise ApiError("PLAN_UNAVAILABLE", "没有可批准的整改草案", status_code=422, layer="治理")

    draft = store.create_draft(
        plan,
        case_id=case_id,
        session_id=session_id,
        idempotency_key=payload.idempotency_key,
        category=(anomaly.scope.get("category") if anomaly else None) or "IOT",
    )
    interrupt = build_interrupt(state, draft["ticket_id"]) if state else None
    return envelope({**draft, "interrupt": interrupt, "plan_source": plan_source}, request)


class ApproveRequest(BaseModel):
    plan_digest: str
    actor: str = "operator"
    note: str = ""


@router.post("/{ticket_id}/approve")
def approve(
    ticket_id: str,
    payload: ApproveRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    require_permission(request, "approve")
    actor = resolve_actor(request, payload.actor)
    trace_id = getattr(request.state, "trace_id", None)
    result = store.approve(
        ticket_id,
        plan_digest=payload.plan_digest,
        actor=actor,
        note=payload.note,
        submit_fn=store.submit_local,
        idempotency_key=idempotency_key,
        trace_id=trace_id,
    )
    return envelope(result, request)


class RejectRequest(BaseModel):
    actor: str = "operator"
    note: str = ""


@router.post("/{ticket_id}/reject")
def reject(ticket_id: str, payload: RejectRequest, request: Request) -> dict:
    require_permission(request, "approve")
    actor = resolve_actor(request, payload.actor)
    return envelope(
        store.reject(ticket_id, actor, payload.note, trace_id=getattr(request.state, "trace_id", None)),
        request,
    )


@router.get("")
def list_action_tickets(request: Request, status: str | None = None, limit: int = 50) -> dict:
    return envelope({"items": store.list_tickets(status, limit)}, request)


@router.get("/{ticket_id}")
def get_ticket(ticket_id: str, request: Request) -> dict:
    item = store.get(ticket_id)
    if item is None:
        raise ApiError("TICKET_NOT_FOUND", "整改单不存在", status_code=404, layer="治理")
    state = run_state_store.load(item["session_id"]) if item.get("session_id") else None
    return envelope({**item, "interrupt": build_interrupt(state, ticket_id) if state else None}, request)


@router.get("/{ticket_id}/events")
def get_events(ticket_id: str, request: Request) -> dict:
    return envelope({"ticket_id": ticket_id, "events": store.events(ticket_id)}, request)


@router.post("/interrupt")
def create_interrupt(payload: DraftRequest, request: Request) -> dict:
    """从最近一次归因会话构造 interrupt，供工作台弹出批准卡片。"""
    if payload.session_id and not can_access(payload.session_id, current_enterprise_tenant()):
        raise ApiError("SESSION_NOT_FOUND", "会话不存在", status_code=404, layer="会话")
    state = run_state_store.load(payload.session_id) if payload.session_id else None
    if state is None:
        raise ApiError("SESSION_NOT_FOUND", "会话不存在", status_code=404, layer="治理")
    plan = state.answer.frozen_plan if state.answer else None
    if plan is None:
        raise ApiError("PLAN_UNAVAILABLE", "会话中没有冻结计划", status_code=422, layer="治理")
    draft = store.create_draft(
        plan,
        case_id=state.anomaly.case_id if state.anomaly else plan.case_id,
        session_id=state.session_id,
        idempotency_key=payload.idempotency_key,
    )
    return envelope({"interrupt": build_interrupt(state, draft["ticket_id"]), "draft": draft}, request)
