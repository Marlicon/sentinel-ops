"""工具挂钩与任务级工具面强制（P0/ hook 收口）。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.actions import store as action_store
from app.agent import loop as loop_module
from app.agent.hooks import (
    ToolHookContext,
    hook_registry,
    reset_hooks,
)
from app.agent.loop import run_agent_loop
from app.agent.task_specs import COMPOSE_SYSTEM, TASK_SPECS
from app.llm.client import LlmResponse, ToolCall
from app.main import app
from app.tools.executor import ToolContext, execute_tool
from app.tools.registry import A_TOOLS


def _plan() -> dict:
    return {
        "case_id": "CASE-HOOK-1",
        "root_cause_label": "FIRMWARE_ONBOARDING",
        "owner_role": "service-ops",
        "sop_ref": "SOP-IOT",
        "actions": ["核对固件版本"],
        "evidence_refs": [],
        "impact": {},
        "digest": "",
    }


def _resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock", prompt_tokens=1, completion_tokens=1, latency_ms=1,
        tool_calls=tool_calls,
    )


def _call(name: str, args: dict, call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))


def test_active_tool_scope_hook_blocks_unoffered_draft(monkeypatch, tmp_path):
    monkeypatch.setattr(action_store, "DB_PATH", tmp_path / "actions.db")
    result = execute_tool(
        "create_ticket_draft",
        {"plan": _plan(), "case_id": "CASE-HOOK-1"},
        context=ToolContext(allowed_tools=("query_metric",)),
    )

    assert result["ok"] is False
    assert result["layer"] == "hook"
    assert "不在本轮工具面" in result["reason"]
    assert action_store.list_tickets(limit=10) == []


def test_executor_before_and_after_hooks_fail_closed():
    snapshot = hook_registry.snapshot()
    calls: list[str] = []

    def before_block(ctx: ToolHookContext):
        calls.append("before")
        return {"ok": False, "reason": "自定义策略拒绝", "layer": "hook"}

    def after_mark(ctx: ToolHookContext, result: dict):
        calls.append("after")
        return {**result, "hook_marked": True}

    def after_boom(ctx: ToolHookContext, result: dict):
        raise RuntimeError("boom")

    try:
        reset_hooks()
        hook_registry.register_before("test_block", before_block)
        blocked = execute_tool(
            "list_dimensions", {}, context=ToolContext(allowed_tools=("list_dimensions",))
        )
        assert blocked["ok"] is False and blocked["reason"] == "自定义策略拒绝"
        assert calls == ["before"]

        reset_hooks()
        hook_registry.register_after("test_mark", after_mark)
        ok = execute_tool(
            "list_dimensions", {}, context=ToolContext(allowed_tools=("list_dimensions",))
        )
        assert ok["ok"] is True and ok["hook_marked"] is True

        reset_hooks()
        hook_registry.register_after("test_boom", after_boom)
        failed = execute_tool(
            "list_dimensions", {}, context=ToolContext(allowed_tools=("list_dimensions",))
        )
        assert failed["ok"] is False and failed["layer"] == "hook"
        assert "后置钩子" in failed["reason"]
    finally:
        hook_registry.restore(snapshot)


def test_loop_rejects_unoffered_tool_without_executing(monkeypatch):
    executed: list[str] = []

    def fake_execute(name, arguments, *, context=None):
        executed.append(name)
        return {"ok": True, "traceId": "x"}

    monkeypatch.setattr(loop_module, "execute_tool", fake_execute)
    responses = iter([
        _resp(tool_calls=(_call("create_ticket_draft", {"plan": _plan(), "case_id": "CASE-HOOK-1"}),)),
        _resp(text="无法使用该工具，改用已有口径说明。"),
    ])
    ctx = ToolContext()

    result = run_agent_loop(
        system="s", user="u", tool_names=["list_dimensions"],
        context=ctx, model_fn=lambda *a, **k: next(responses), max_iterations=3,
    )

    assert executed == []
    assert result.tool_calls and result.tool_calls[0]["ok"] is False
    assert "不在本轮工具面" in result.tool_calls[0]["reason"]
    assert result.stop_reason == "final_answer"
    assert ctx.allowed_tools == ("list_dimensions",)


def test_task_and_compose_tool_sets_are_valid():
    a_names = {spec.name for spec in A_TOOLS}
    for task_type, spec in TASK_SPECS.items():
        assert set(spec.tools) <= a_names, f"{task_type} 有未登记工具"

    # 旧问题：COMPOSE_SYSTEM 宣称 policy 工具，但 validator 不收。
    from app.agent.agentic_graph import COMPOSE_TOOLS

    assert set(COMPOSE_TOOLS) <= a_names
    assert "search_policy_chunks" in COMPOSE_TOOLS
    assert "search_policy_chunks" in COMPOSE_SYSTEM


def test_hooks_observability_endpoint_lists_builtins():
    with TestClient(app) as client:
        response = client.get("/api/v1/harness/hooks")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["hooks"]["before"] == ["active_tool_scope"]
    assert data["hooks"]["after"] == ["evidence_collection"]
    assert data["model_configurable"] is False
