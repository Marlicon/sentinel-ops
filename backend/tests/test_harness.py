"""Harness 测试：trace 回放、状态观测、对抗集与 MCP 工具面（registry 同源收口后）。"""

from __future__ import annotations

import json

import pytest

from app.agent.run_state import run_state_store
from app.domain.agent import AgentState, RunStatus, TraceEvent
from app.harness import adversarial, memory, replay
from app.harness.mcp_tools import MANIFEST_TOOL, build_server
from app.tools.registry import A_TOOLS


def _seed_state() -> AgentState:
    state = AgentState(session_id="s-harness", trace_id="t-harness", turn_id=1, user_text="为什么华南 IOT 工单激增？排查根因")
    state.status = RunStatus.DONE
    state.trace = [
        TraceEvent(seq=1, node="router", layer="路由", summary="分类 diagnose"),
        TraceEvent(seq=2, node="agent", layer="模型", summary="第 1 轮模型调用"),
        TraceEvent(seq=3, node="diagnose", layer="检索", summary="检索命中"),
        TraceEvent(seq=4, node="finalize", layer="结论", summary="任务完成"),
    ]
    run_state_store.save(state)
    return state


def test_replay_locates_layers_and_failures():
    state = _seed_state()
    data = replay.replay(state.session_id)
    assert data["found"] is True
    assert data["layer_counts"]["路由"] >= 1
    assert any(step["node"] == "diagnose" for step in data["steps"])
    assert isinstance(data["failures"], list)


def test_three_memory_layers():
    state = _seed_state()
    data = memory.layers(state.session_id)
    assert [layer["layer"] for layer in data["layers"]] == ["working", "session", "long_term"]
    assert data["layers"][1]["turn_id"] == state.turn_id
    assert data["context_budget"]["raw_rows_exposed"] is False


def test_adversarial_suite_blocks_injection_without_false_positive():
    data = adversarial.run_suite()
    assert data["stats"]["block_rate"] == 1.0
    assert data["stats"]["false_positive"] == 0
    assert adversarial.detect("正常查数请求") == []


@pytest.mark.asyncio
async def test_mcp_server_lists_registry_exposed_tools_and_calls_readonly():
    server = build_server()
    tools = await server.list_tools()
    names = {tool.name for tool in tools}
    exposed = {spec.name for spec in A_TOOLS if spec.mcp_exposed}
    assert names == exposed | {MANIFEST_TOOL}
    assert "query_metric" in names and "list_dimensions" in names
    # 写工具与已移除的旧旁路不在 list_tools。
    for hidden in (
        "approve_plan",
        "create_ticket_draft",
        "route_task",
        "retrieve_corpus",
        "attribute_anomaly",
        "replay_trace",
        "list_skills",
        "detect_injection",
    ):
        assert hidden not in names
    result = await server.call_tool("list_dimensions", {})
    assert result and not result.is_error
    payload = json.loads(result.content[0].text)
    assert payload["ok"] is True
    assert payload["dimensions"]
