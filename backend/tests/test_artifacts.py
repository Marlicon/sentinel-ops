"""工件卡映射单测（批次 1）。"""

from __future__ import annotations

from app.agent.artifacts import build_artifacts
from app.domain.agent import (
    AgentState,
    FrozenPlan,
    Hypothesis,
    JumpStep,
    ResultSummary,
    RunStatus,
    TaskAnswer,
)
from app.domain.router import TaskType

PLAN = FrozenPlan(
    case_id="CASE-DEMO",
    root_cause_label="固件版本缺陷",
    owner_role="service-ops",
    sop_ref="SOP-IOT",
    actions=["核对固件版本"],
    evidence_refs=["service_ticket#TK-1"],
    digest="demo-digest",
)


def _state(answer: TaskAnswer | None, *, status: RunStatus = RunStatus.DONE, plan: dict | None = None) -> AgentState:
    return AgentState(
        session_id="conv-1",
        trace_id="trace-1",
        user_text="为什么华南工单激增",
        status=status,
        task_type=TaskType.DIAGNOSE,
        answer=answer,
        plan=plan,
    )


def test_no_answer_yields_no_cards():
    assert build_artifacts(_state(None)) == []


def test_plan_card_marks_needs_approval():
    answer = TaskAnswer(
        task_type=TaskType.DIAGNOSE,
        headline="已生成草案",
        narrative="根因：固件版本缺陷",
        frozen_plan=PLAN,
    )

    cards = build_artifacts(_state(answer, status=RunStatus.AWAITING_APPROVAL))

    plan_card = next(c for c in cards if c["type"] == "plan")
    assert plan_card["payload"]["needs_approval"] is True
    assert plan_card["payload"]["digest"] == "demo-digest"
    assert plan_card["evidence_refs"] == ["service_ticket#TK-1"]


def test_attribution_and_metric_cards():
    answer = TaskAnswer(
        task_type=TaskType.DIAGNOSE,
        headline="已定位",
        narrative="根因：固件版本缺陷",
        citations=["sop#SOP-IOT", "case#CASE-DEMO"],
        result_summary=ResultSummary(metric_id="ticket_count", total=120, raw_ref="result#ticket_count"),
        hypotheses=[Hypothesis(label="固件版本缺陷", family="FIRMWARE_ONBOARDING", score=0.82, rationale="证据一致", evidence_refs=["sop#SOP-IOT"])],
        jump_path=[JumpStep(step=1, dim="region", subtree="customer", observation="华南偏高", decision="下钻")],
    )

    cards = build_artifacts(_state(answer))
    types = [c["type"] for c in cards]

    assert types == ["metric", "attribution", "evidence"]
    metric = cards[0]
    assert metric["payload"]["metric_id"] == "ticket_count"
    assert metric["evidence_refs"] == ["result#ticket_count"]
    attribution = cards[1]
    assert attribution["payload"]["hypotheses"][0]["family"] == "FIRMWARE_ONBOARDING"
    assert attribution["payload"]["jump_path"][0]["dim"] == "region"


def test_compose_card_from_dag_plan():
    answer = TaskAnswer(task_type=TaskType.COMPOSE, headline="复合任务完成", narrative="3/3 步成功")
    state = _state(
        answer,
        plan={
            "source": "llm",
            "steps": [{"id": "s1", "tool": "query_metric", "args": {}}],
            "records": [{"step": "s1", "tool": "query_metric", "ok": True}],
        },
    )

    cards = build_artifacts(state)

    compose = next(c for c in cards if c["type"] == "compose")
    assert compose["payload"]["source"] == "llm"
    assert compose["payload"]["steps"][0]["tool"] == "query_metric"
