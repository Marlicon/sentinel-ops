"""诊断四终态契约、动态工具面、证据引用隔离与经验/检索硬规则测试。"""

from __future__ import annotations

import json

from langgraph.checkpoint.memory import InMemorySaver

from app.agent import loop as loop_module
from app.agent.agentic_graph import run_agentic_task
from app.agent.diagnosis import parse_diagnosis_conclusion
from app.agent.loop import run_agent_loop
from app.agent.task_specs import (
    TASK_SPECS,
    build_system_prompt,
    resolve_active_tools,
)
from app.domain.agent import DiagnosisDisposition, RunStatus
from app.domain.router import TaskType
from app.llm.client import LlmResponse, ToolCall
from app.tools.executor import ToolContext, execute_tool


def resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock", prompt_tokens=10, completion_tokens=5, latency_ms=1,
        tool_calls=tool_calls,
    )


def call(name: str, args: dict, call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))


def router_payload(task_type: str) -> str:
    return json.dumps({"task_type": task_type, "complexity": "single", "confidence": 0.9, "reason": "test"})


def make_model(task_type: str, script):
    def fn(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return resp(text=router_payload(task_type))
        return script(messages, **kwargs)
    return fn


def test_parse_diagnosis_conclusion_only_accepts_structured_contract():
    assert parse_diagnosis_conclusion("很难判断，可能是固件问题") is None
    assert parse_diagnosis_conclusion('{"disposition":"ATTRIBUTE","mechanism_id":"X"}') is None
    assert parse_diagnosis_conclusion('{"disposition":"CLARIFY"}') is None
    got = parse_diagnosis_conclusion(
        '先说明一下。\n{"disposition":"ABSTAIN","reason":"关键证据不足"}\n'
    )
    assert got is not None
    assert got.disposition is DiagnosisDisposition.ABSTAIN
    assert got.reason == "关键证据不足"
    assert parse_diagnosis_conclusion(
        '```json\n{"disposition":"FLAG_PREMISE","reason":"指标口径不匹配"}\n```'
    ).disposition is DiagnosisDisposition.FLAG_PREMISE
    clarify = parse_diagnosis_conclusion('{"disposition":"CLARIFY","question":"请给出异常时间窗"}')
    assert clarify.question == "请给出异常时间窗"


def test_loop_accepts_non_attribute_json_without_draft():
    model = lambda messages, **kwargs: resp(
        text='{"disposition":"ABSTAIN","reason":"本轮没有取得可区分机制的证据"}'
    )
    result = run_agent_loop(
        system="s", user="u", tool_names=["search_experience"], model_fn=model,
        require_draft=True, diagnosis_mode=True,
    )
    assert result.ok and result.stop_reason == "final_answer"
    assert result.draft is None
    assert result.diagnosis is not None
    assert result.diagnosis.disposition is DiagnosisDisposition.ABSTAIN
    assert result.iterations == 1


def test_loop_reprompts_narrative_then_accepts_structured_terminal():
    responses = iter([
        resp(text="看起来证据不足，无法判断。"),
        resp(text='{"disposition":"CLARIFY","question":"请补充异常发生的具体时间窗"}'),
    ])
    calls = []

    def model(messages, **kwargs):
        calls.append(messages)
        return next(responses)

    result = run_agent_loop(
        system="s", user="u", tool_names=["search_experience"], model_fn=model,
        require_draft=True, diagnosis_mode=True,
    )
    assert result.ok
    assert result.diagnosis.disposition is DiagnosisDisposition.CLARIFY
    assert result.diagnosis.question.startswith("请补充")
    assert result.iterations == 2
    assert any("尚未形成有效的诊断终态" in m["content"] for m in calls[1] if m["role"] == "user")


def test_loop_draft_wins_attribute_terminal(monkeypatch):
    plan = {
        "case_id": "CASE-DEMO", "root_cause_label": "FW_RELEASE_REGRESSION",
        "owner_role": "service-ops", "sop_ref": "SOP-FW-RELEASE",
        "actions": ["ACT_FW_VERSION_ROLLBACK"], "evidence_refs": ["service_ticket#TK-1"],
        "impact": {}, "digest": "d",
    }
    drafts = iter([{"ok": True, "plan": plan, "draft_id": "draft-1"}])
    monkeypatch.setattr(
        loop_module, "execute_tool",
        lambda name, arguments, *, context=None: next(drafts),
    )
    model = iter([
        resp(tool_calls=(call("create_ticket_draft", {"plan": plan, "case_id": "CASE-DEMO"}, "d1"),)),
        resp(text="根因已定位，草案已提交。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["create_ticket_draft"], model_fn=lambda m, **k: next(model),
        require_draft=True, diagnosis_mode=True,
    )
    assert result.ok and result.draft is not None
    assert result.diagnosis.disposition is DiagnosisDisposition.ATTRIBUTE
    assert result.diagnosis.mechanism_id == "FW_RELEASE_REGRESSION"


def test_loop_force_final_without_valid_terminal_fails():
    model = lambda messages, **kwargs: resp(text="证据不足。")
    result = run_agent_loop(
        system="s", user="u", tool_names=["search_experience"], model_fn=model,
        require_draft=True, diagnosis_mode=True, max_iterations=1,
    )
    assert result.stop_reason == "diagnosis_terminal_missing"
    assert not result.ok
    assert result.diagnosis is None


def test_graph_maps_four_dispositions_to_state():
    def script_abstain(messages, **kwargs):
        return resp(text='{"disposition":"ABSTAIN","reason":"证据缺口"}')

    state = run_agentic_task(
        "排查异常", model_fn=make_model("diagnose", script_abstain),
        checkpointer=InMemorySaver(),
    )
    assert state.status is RunStatus.DONE
    assert state.answer.diagnosis.disposition is DiagnosisDisposition.ABSTAIN
    assert state.answer.frozen_plan is None
    assert state.answer.metrics["terminal_disposition"] == "ABSTAIN"
    assert state.answer.diagnosis.reason in state.answer.narrative

    def script_clarify(messages, **kwargs):
        return resp(text='{"disposition":"CLARIFY","question":"请给出故障时间窗"}')

    state2 = run_agentic_task(
        "排查异常", model_fn=make_model("diagnose", script_clarify),
        checkpointer=InMemorySaver(),
    )
    assert state2.status is RunStatus.CLARIFY
    assert "请给出故障时间窗" in state2.answer.pending_questions

    def script_flag(messages, **kwargs):
        return resp(text='{"disposition":"FLAG_PREMISE","reason":"该范围没有数据"}')

    state3 = run_agentic_task(
        "排查异常", model_fn=make_model("diagnose", script_flag),
        checkpointer=InMemorySaver(),
    )
    assert state3.status is RunStatus.DONE
    assert state3.answer.diagnosis.disposition is DiagnosisDisposition.FLAG_PREMISE


def test_active_tools_gate_query_database_and_run_sql():
    lite = resolve_active_tools(
        TaskType.QUERY, full_mode=False, data_source="snapshot", roles=("OPS_ADMIN",),
        has_project_one_token=True,
    )
    assert "run_sql_readonly" in lite and "query_database" not in lite
    for roles, token in [(("OPS_ADMIN",), False), (("CUSTOMER_MANAGER",), True)]:
        tools = resolve_active_tools(
            TaskType.QUERY, full_mode=True, data_source="project_one", roles=roles,
            has_project_one_token=token,
        )
        assert "run_sql_readonly" not in tools and "query_database" not in tools
    enabled = resolve_active_tools(
        TaskType.QUERY, full_mode=True, data_source="project_one", roles=("OPS_ADMIN",),
        has_project_one_token=True,
    )
    assert "query_database" in enabled and "run_sql_readonly" not in enabled
    assert "query_database" not in resolve_active_tools(
        TaskType.DIAGNOSE, full_mode=True, data_source="project_one", roles=("OPS_ADMIN",),
        has_project_one_token=True,
    )
    know = resolve_active_tools(
        TaskType.KNOWLEDGE, full_mode=True, data_source="project_one", roles=("OPS_ADMIN",),
        has_project_one_token=True,
    )
    assert "query_database" in know
    assert "search_experience" in TASK_SPECS[TaskType.DIAGNOSE].tools
    assert "search_experience" not in TASK_SPECS[TaskType.QUERY].tools
    assert "query_database" not in build_system_prompt(TaskType.QUERY)
    assert "query_database" in build_system_prompt(TaskType.QUERY, query_database_enabled=True)
    # v2 机制目录全部进入诊断系统提示（15 个机制而非旧 5 个族名）
    diagnose_prompt = build_system_prompt(TaskType.DIAGNOSE)
    assert "FW_RELEASE_REGRESSION" in diagnose_prompt
    assert "RESOLUTION_QUALITY_DECLINE" in diagnose_prompt
    assert "search_experience" in diagnose_prompt
    assert "evidence_refs 只能写本轮工具实际返回" in diagnose_prompt


def test_evidence_refs_must_come_from_current_tool_returns(monkeypatch):
    from app.tools import actions

    captured = []
    monkeypatch.setattr(
        actions, "create_ticket_draft",
        lambda args: captured.append(args) or {"ticket_id": "RECT-TEST", "plan": args.plan.model_dump()},
    )
    plan = {
        "case_id": "CASE-X", "root_cause_label": "FW_RELEASE_REGRESSION",
        "owner_role": "service-ops", "sop_ref": "SOP-FW-RELEASE",
        "actions": ["ACT_FW_VERSION_ROLLBACK"], "evidence_refs": ["service_ticket#TK-1"],
    }
    context = ToolContext(enforce_evidence_refs=True)
    blocked = execute_tool(
        "create_ticket_draft", {"plan": plan, "case_id": "CASE-X"}, context=context,
    )
    assert blocked["ok"] is False and "本轮未返回" in blocked["reason"]
    assert not captured

    context.seen_evidence_refs.add("service_ticket#TK-1")
    allowed = execute_tool(
        "create_ticket_draft", {"plan": plan, "case_id": "CASE-X"}, context=context,
    )
    assert allowed["ok"] is True and captured


def test_query_database_executor_gate_rejects_without_context():
    blocked = execute_tool("query_database", {"question": "有多少工单？"}, context=ToolContext())
    assert blocked["ok"] is False
    assert "query_database" in blocked["reason"]


def test_search_experience_args_forbid_card_id_version_status_and_sql():
    from pydantic import ValidationError

    from app.tools.schema import SearchExperienceArgs

    for extra in [
        {"card_id": "FW_RELEASE_REGRESSION"},
        {"version": 1},
        {"status": "active"},
        {"sql": "SELECT 1"},
    ]:
        try:
            SearchExperienceArgs(query="工单激增", **extra)
        except ValidationError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"extra field accepted: {extra}")
    # 空 query / top_k 越界统一拒绝
    for bad in [{"query": "", "top_k": 3}, {"query": "x", "top_k": 4}]:
        try:
            SearchExperienceArgs(**bad)
        except ValidationError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"bad args accepted: {bad}")
