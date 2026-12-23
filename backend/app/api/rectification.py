"""整改看板与订阅 API（治理视图 1）。"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.actions import store
from app.api.envelope import envelope
from app.common.errors import ApiError
from app.governance.rectification import (
    board,
    business_ticket,
    effectiveness,
    experience_candidates,
)
from app.security.auth import require_permission, resolve_actor

router = APIRouter(prefix="/governance/rectification", tags=["rectification"])


@router.get("/board")
def get_board(request: Request) -> dict:
    return envelope(board(), request)


@router.get("/experience")
def get_experience_candidates(request: Request) -> dict:
    return envelope(experience_candidates(), request)


@router.get("/{ticket_id}/effectiveness")
def get_effectiveness(ticket_id: str, request: Request) -> dict:
    return envelope(effectiveness(ticket_id), request)


@router.get("/{ticket_id}/business-ticket")
def get_business_ticket(ticket_id: str, request: Request) -> dict:
    """读取项目一的权威工单状态；与本地 Agent 台账分开返回。"""
    return envelope(business_ticket(ticket_id), request)


class ReReviewRequest(BaseModel):
    actual_root_cause: str
    satisfaction: float = Field(ge=0, le=5)
    closed: bool = False
    actor: str = "operator"
    note: str = ""


@router.post("/{ticket_id}/review")
def post_review(ticket_id: str, payload: ReReviewRequest, request: Request) -> dict:
    require_permission(request, "approve")
    actor = resolve_actor(request, payload.actor)
    ticket = store.record_review(
        ticket_id,
        actual_root_cause=payload.actual_root_cause,
        satisfaction=payload.satisfaction,
        closed=payload.closed,
        actor=actor,
        note=payload.note,
    )
    return envelope({"ticket": ticket, "effectiveness": effectiveness(ticket_id)}, request)


class SubscriptionRequest(BaseModel):
    scope: dict = Field(default_factory=dict)
    channels: list[str] = Field(default_factory=lambda: ["dashboard"])
    frequency: str = "daily"
    fatigue_limit: int = 3


@router.post("/subscriptions")
def post_subscription(payload: SubscriptionRequest, request: Request) -> dict:
    return envelope({"rule": store.create_subscription(
        payload.scope, payload.channels, payload.frequency, payload.fatigue_limit
    )}, request)


@router.get("/subscriptions")
def get_subscriptions(request: Request) -> dict:
    return envelope({"items": store.list_subscriptions()}, request)


@router.post("/subscriptions/{rule_id}/toggle")
def toggle_subscription(rule_id: str, active: bool, request: Request) -> dict:
    rule = store.set_subscription(rule_id, active)
    if rule is None:
        raise ApiError("SUBSCRIPTION_NOT_FOUND", "订阅规则不存在", status_code=404, layer="治理")
    return envelope({"rule": rule}, request)
