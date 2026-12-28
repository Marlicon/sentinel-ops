"""工具化写动作：create_ticket_draft（A 类 #7）/ get_ticket_status（A 类 #8）/ record_outcome（B 类 #11）。

B 类模型不可触达；record_outcome 只在有效性闸门通过后调用，是经验回流的唯一入口。
"""

from __future__ import annotations

import hashlib

from pydantic import BaseModel, Field

from app.actions import store
from app.common.errors import new_trace_id
from app.config import settings
from app.domain.agent import FrozenPlan
from app.domain.plan_details import enrich_plan
from app.governance.rectification import effectiveness
from app.services import data_source


def plan_digest(plan: FrozenPlan) -> str:
    """冻结计划的批准一致性凭据，必须由服务端计算。

    模型可以提交 plan 字段但不可信其 digest：若沿用模型给的值（含空串），
    批准闸门的等值比较会恒等通过，digest 校验形同虚设。
    """
    src = (
        f"{plan.case_id}|{plan.root_cause_label}|{plan.owner_role}|"
        f"{plan.sop_ref}|{','.join(plan.actions)}|{','.join(plan.evidence_refs)}"
    )
    return hashlib.sha256(src.encode("utf-8")).hexdigest()[:16]


class CreateDraftArgs(BaseModel):
    plan: FrozenPlan
    case_id: str = Field(min_length=3)
    session_id: str | None = None
    idempotency_key: str | None = None
    category: str = "IOT"


class TicketStatusArgs(BaseModel):
    ticket_id: str = Field(min_length=3)


class RecordOutcomeArgs(BaseModel):
    ticket_id: str = Field(min_length=3)
    actual_root_cause: str = Field(min_length=1)
    satisfaction: float = Field(ge=0, le=5)
    closed: bool = True
    actor: str = Field(min_length=1)
    note: str = ""


def create_ticket_draft(args: CreateDraftArgs) -> dict:
    """A 类 #7：只产出草案，不落库；幂等键默认服务端 digest。"""
    # 服务端覆盖模型提交的 digest：批准闸门靠它做一致性校验，不能由模型决定
    plan = enrich_plan(args.plan, category=args.category)
    args = args.model_copy(update={"plan": plan.model_copy(update={"digest": plan_digest(plan)})})
    draft = store.create_draft(
        args.plan,
        case_id=args.case_id,
        session_id=args.session_id,
        idempotency_key=args.idempotency_key,
        category=args.category,
    )
    return {**draft, "plan": args.plan.model_dump(), "traceId": new_trace_id(), "layer": "tool"}


def _external_ticket_view(ticket_id: str, business: dict, *, local: dict | None) -> dict:
    """以项目一状态为主体组装工具结果；本地只保留 Agent 决策记录。"""
    return {
        "found": True,
        "ticket_id": ticket_id,
        "external_ticket_id": business.get("id"),
        "status": business.get("status"),
        "sla": data_source.business_sla(business),
        "priority": business.get("priority"),
        "satisfaction": business.get("satisfactionScore"),
        "satisfied": business.get("satisfied"),
        "business": {
            "ticket_no": business.get("ticketNo"),
            "status": business.get("status"),
            "priority": business.get("priority"),
            "sla_deadline": business.get("slaDeadline"),
            "resolved_at": business.get("resolvedAt"),
            "updated_at": business.get("updatedAt"),
        },
        "local_status": local.get("status") if local else None,
        "local_satisfaction": local.get("satisfaction") if local else None,
        "actions": local.get("actions", []) if local else [],
        "source": "project_one",
        "degraded": False,
        "traceId": new_trace_id(),
        "layer": "tool",
    }


def get_ticket_status(args: TicketStatusArgs) -> dict:
    """A 类 #8：full 模式读项目一的权威状态，lite 模式读本地快照台账。"""
    ticket = store.get(args.ticket_id)

    # full 模式允许直接按项目一工单号查询，便于审批页/人工用外部单号追进度。
    if ticket is None and settings.data_source == "project_one":
        business, _meta = data_source.ticket_detail(args.ticket_id)
        if business:
            return _external_ticket_view(args.ticket_id, business, local=None)

    if ticket is None:
        return {"found": False, "reason": "ticket_not_found", "ticket_id": args.ticket_id, "traceId": new_trace_id()}
    from app.governance.rectification import sla_countdown

    result = {
        "found": True,
        "ticket_id": args.ticket_id,
        "status": ticket["status"],
        "sla": sla_countdown(ticket),
        "actions": ticket.get("actions", []),
        "satisfaction": ticket.get("satisfaction"),
        "traceId": new_trace_id(),
        "layer": "tool",
        "source": "local",
        "degraded": False,
    }

    external_id = ticket.get("external_ticket_id")
    if settings.data_source == "project_one" and external_id:
        business, meta = data_source.ticket_detail(str(external_id))
        if business:
            return _external_ticket_view(args.ticket_id, business, local=ticket)
        result.update({
            "external_ticket_id": external_id,
            "source": meta["source"],
            "degraded": True,
            "degrade_reason": (
                "项目一工单不可用，返回本地台账缓存；业务状态可能过期"
                f"（{meta.get('reason', 'unavailable')}）"
            ),
            "local_status": ticket["status"],
        })
    return result


def record_outcome(args: RecordOutcomeArgs) -> dict:
    """B 类 #11：有效性四闸门通过后回填业务结果，允许经验回流。"""
    before = effectiveness(args.ticket_id)
    ticket = store.record_review(
        args.ticket_id,
        actual_root_cause=args.actual_root_cause,
        satisfaction=args.satisfaction,
        closed=args.closed,
        actor=args.actor,
        note=args.note,
    )
    after = effectiveness(args.ticket_id)
    return {
        "ticket": ticket,
        "before": before.get("verdict"),
        "after": after.get("verdict"),
        "eligible_for_experience": after.get("eligible_for_experience", False),
        "gate_failures": after.get("failure_categories", []),
        "traceId": new_trace_id(),
        "layer": "tool",
    }
