"""Router 内核与 API 契约测试（B1-4）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.domain.router import Complexity, RouteDecision, TaskType
from app.main import app
from app.router.engine import route

client = TestClient(app)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ticket_count 是怎么定义的", TaskType.KNOWLEDGE),
        ("查一下华南的工单数量", TaskType.QUERY),
        ("为什么 IOT 工单激增，帮我归因", TaskType.DIAGNOSE),
        ("生成一份本月运营月报", TaskType.COMPOSE),
    ],
)
def test_route_task_types(text: str, expected: TaskType) -> None:
    result = route(text)
    assert result.task_type == expected
    assert result.decision == RouteDecision.ROUTE
    assert 0 < result.confidence <= 1
    assert result.evidence, "分类依据需留档"


def test_low_confidence_clarifies() -> None:
    for text in ("你好", "", "那个怎么样"):
        result = route(text)
        assert result.decision == RouteDecision.CLARIFY
        assert result.clarify_question


def test_natural_language_write_request_is_not_routed_to_action() -> None:
    """单运行时收口：自然语言写操作不在能力内，不得路由到可执行 action。"""
    assert not hasattr(TaskType, "ACTION")
    result = route("帮我建工单并安排整改")
    assert result.decision == RouteDecision.CLARIFY


def test_composite_complexity() -> None:
    result = route("生成一份本月运营月报，汇总订单和工单")
    assert result.complexity == Complexity.COMPOSITE
    single = route("查一下上周工单数量")
    assert single.complexity == Complexity.SINGLE


def test_route_api_contract() -> None:
    resp = client.post("/api/v1/route", json={"text": "为什么华南工单激增？排查根因"})
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"data", "trace_id", "error"}
    assert body["error"] is None
    assert body["data"]["task_type"] == "diagnose"
    assert body["data"]["decision"] == "route"
    assert resp.headers.get("X-Trace-Id")


def test_contract_clause_question_routes_knowledge() -> None:
    result = route("解释所选合同的月度可用性和赔付条款")
    assert result.task_type == TaskType.KNOWLEDGE
    assert result.decision == RouteDecision.ROUTE


def test_llm_low_confidence_contract_question_falls_back_to_knowledge() -> None:
    from app.llm.client import LlmResponse
    from app.router.llm_router import route_with_llm

    def model(system: str, text: str) -> LlmResponse:
        return LlmResponse(
            text=(
                '{"task_type":"knowledge","complexity":"single",'
                '"confidence":0.2,"reason":"不确定"}'
            ),
            model="mock",
            prompt_tokens=1,
            completion_tokens=1,
            latency_ms=1,
        )

    result = route_with_llm("解释所选合同的月度可用性和赔付条款", model_fn=model)
    assert result.decision == RouteDecision.ROUTE
    assert result.task_type == TaskType.KNOWLEDGE
    assert any("合同条款问法兜底" in item for item in result.evidence)
