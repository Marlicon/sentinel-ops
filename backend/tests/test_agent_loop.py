"""agent loop 与工具执行契约测试（整改 R1）。

模型侧用脚本化假模型注入，覆盖多轮 tool call、参数纠错、护栏与防泄漏，
不依赖真实模型密钥。
"""

from __future__ import annotations

import json

import pytest

from app.agent import loop as loop_module
from app.agent.loop import run_agent_loop
from app.config import settings
from app.llm.client import LlmResponse, LlmUnavailable, ToolCall
from app.tools.executor import ToolContext, execute_tool
from app.tools.schema import ARGS_MODELS, openai_tools


def resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock-model", prompt_tokens=10, completion_tokens=5, latency_ms=1,
        tool_calls=tool_calls,
    )


def call(name: str, args: dict, call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))


def scripted(responses: list):
    invocations = []

    def fn(messages, **kwargs):
        invocations.append({"messages": [dict(m) for m in messages], **kwargs})
        return responses[min(len(invocations) - 1, len(responses) - 1)]

    fn.invocations = invocations
    return fn


@pytest.fixture
def fake_tools(monkeypatch):
    """替换 loop 内的工具执行，隔离真实数据依赖。"""
    executed = []

    def fake(name, arguments, *, context=None):
        executed.append({"name": name, "arguments": arguments})
        return {"ok": True, "value": 42, "traceId": "trace-fake"}

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    return executed


@pytest.fixture
def isolated_actions_store(tmp_path, monkeypatch):
    """草案台账落到临时库，避免污染仓库里的 actions.db。"""
    from app.actions import store

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "actions.db")
    return tmp_path


def test_loop_executes_tool_then_final_answer(fake_tools):
    model = scripted([
        resp(tool_calls=(call("query_metric", {"metric_id": "ticket_count"}),)),
        resp(text="本月工单 42 件"),
    ])

    result = run_agent_loop(system="s", user="u", tool_names=["query_metric"], model_fn=model)

    assert result.ok
    assert result.stop_reason == "final_answer"
    assert result.answer_text == "本月工单 42 件"
    assert [r["name"] for r in result.tool_calls] == ["query_metric"]
    tool_messages = [m for m in result.messages if m["role"] == "tool"]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"])["value"] == 42
    # 第二轮模型调用必须看到 assistant.tool_calls + tool 结果
    second_messages = model.invocations[1]["messages"]
    assert any(m.get("tool_calls") for m in second_messages if m["role"] == "assistant")
    assert any(m["role"] == "tool" for m in second_messages)


def test_loop_feeds_tool_failure_back_for_correction(monkeypatch):
    outcomes = iter([
        {"ok": False, "reason": "参数校验失败：metric_id 未知", "retryable": True},
        {"ok": True, "value": 42},
    ])
    monkeypatch.setattr(
        loop_module, "execute_tool",
        lambda name, arguments, *, context=None: next(outcomes),
    )
    model = scripted([
        resp(tool_calls=(call("query_metric", {"metric_id": "bad"}, "c1"),)),
        resp(tool_calls=(call("query_metric", {"metric_id": "ticket_count"}, "c2"),)),
        resp(text="已修正"),
    ])

    result = run_agent_loop(system="s", user="u", tool_names=["query_metric"], model_fn=model)

    assert result.ok
    assert [r["ok"] for r in result.tool_calls] == [False, True]
    second_tool = next(m for m in result.messages if m["role"] == "tool")
    assert "参数校验失败" in second_tool["content"]


def test_loop_forces_final_answer_on_last_iteration(fake_tools):
    model = scripted([
        resp(tool_calls=(call("query_metric", {"metric_id": "ticket_count"}),)),
        resp(text="收敛结论"),
    ])

    result = run_agent_loop(
        system="s", user="u", tool_names=["query_metric"], model_fn=model, max_iterations=2,
    )

    assert result.ok
    # 最后一轮不再下发工具，强制模型收敛
    assert model.invocations[-1]["tools"] is None


def test_loop_reports_llm_unavailable():
    def failing(messages, **kwargs):
        raise LlmUnavailable("模型密钥未配置")

    result = run_agent_loop(system="s", user="u", tool_names=["query_metric"], model_fn=failing)

    assert result.stop_reason == "llm_unavailable"
    assert not result.ok
    assert result.error


def test_loop_circuit_breaker_on_empty_responses():
    model = scripted([resp(text=""), resp(text="")])

    result = run_agent_loop(system="s", user="u", tool_names=["query_metric"], model_fn=model)

    assert result.stop_reason == "circuit_breaker"


def test_loop_token_budget_guard(monkeypatch, fake_tools):
    monkeypatch.setattr(settings, "token_budget", 1)
    model = scripted([resp(tool_calls=(call("query_metric", {"metric_id": "m"}),))])

    result = run_agent_loop(system="s", user="u", tool_names=["query_metric"], model_fn=model)

    assert result.stop_reason == "budget"


def test_loop_tool_call_limit(monkeypatch, fake_tools):
    monkeypatch.setattr(settings, "agent_max_tool_calls", 1)
    model = scripted([
        resp(tool_calls=(call("query_metric", {"metric_id": "m"}, "c1"),)),
        resp(tool_calls=(call("query_metric", {"metric_id": "m"}, "c2"),)),
    ])

    result = run_agent_loop(system="s", user="u", tool_names=["query_metric"], model_fn=model)

    assert result.stop_reason == "tool_call_limit"
    assert len(result.tool_calls) == 1


def test_write_tool_is_rejected_for_model():
    result = execute_tool("submit_ticket", {"planDigest": "x"}, context=ToolContext())

    assert result["ok"] is False
    assert "不可调用" in result["reason"]


def test_pseudo_tool_call_text_is_not_accepted_as_answer(fake_tools):
    """兼容端点把工具调用写进 content 时，不能当成最终答案。"""
    model = scripted([
        resp(text='<｜DSML｜ function_calls>invoke name="query_metric">'),
        resp(text="工单量 42 件"),
    ])

    result = run_agent_loop(system="s", user="u", tool_names=["query_metric"], model_fn=model)

    assert result.ok
    assert result.answer_text == "工单量 42 件"
    assert result.iterations == 2


def test_require_draft_pushes_model_to_create_draft(monkeypatch):
    drafts = iter([{"ok": True, "plan": {"root_cause_label": "X"}}])
    monkeypatch.setattr(
        loop_module, "execute_tool",
        lambda name, arguments, *, context=None: next(drafts) if name == "create_ticket_draft" else {"ok": True},
    )
    model = scripted([
        resp(text="我先说结论：固件问题。"),
        resp(tool_calls=(call("create_ticket_draft", {"case_id": "C1"}, "c1"),)),
        resp(text="草案已提交。"),
    ])

    result = run_agent_loop(
        system="s", user="u", tool_names=["create_ticket_draft"], model_fn=model, require_draft=True,
    )

    assert result.ok
    assert result.draft is not None
    assert result.answer_text == "草案已提交。"


def test_unknown_metric_id_is_rejected_instead_of_empty_result():
    """模型填中文指标名时必须报错，否则空结果会被读成「该指标为零」。"""
    result = execute_tool("query_metric", {"metric_id": "服务工单数"}, context=ToolContext())

    assert result["ok"] is False
    assert "未知指标 ID" in result["reason"]
    assert "ticket_count" in result["reason"]


def test_unmaterialized_dimension_is_rejected_with_available_list():
    """维度校验按指标生效：合同类指标没有 category 分组能力。"""
    result = execute_tool(
        "query_metric",
        {"metric_id": "active_contract_amount", "group_by": ["category"]},
        context=ToolContext(),
    )

    assert result["ok"] is False
    assert "未物化" in result["reason"]
    assert "region" in result["reason"]


def test_dimension_materialized_for_one_metric_works():
    """同一维度在工单类指标上已物化，必须能正常分组且分组键非空。"""
    result = execute_tool(
        "query_metric",
        {"metric_id": "ticket_count", "group_by": ["priority"]},
        context=ToolContext(),
    )

    assert result["ok"] is True
    assert result["slices"]
    assert all(s["key"] != "None" for s in result["slices"])


def test_metric_definition_accepts_id_as_name():
    result = execute_tool("get_metric_definition", {"metric_name": "ticket_count"}, context=ToolContext())

    assert result["ok"] is True
    assert result["metric_id"] == "ticket_count"
    assert "priority" in result["queryable_dimensions"]
    assert result["aggregation"] == "sum"


def test_ratio_metric_declares_avg_aggregation():
    """比率类指标必须声明 avg 口径，否则跨切片相加量纲就是错的。"""
    result = execute_tool(
        "get_metric_definition", {"metric_id": "ticket_sla_breach_rate"}, context=ToolContext()
    )

    assert result["ok"] is True
    assert result["aggregation"] == "avg"


def test_list_dimensions_reports_per_metric_availability():
    result = execute_tool("list_dimensions", {}, context=ToolContext())

    available = {d["dimension"]: d for d in result["dimensions"]}
    blocked = {d["dimension"] for d in result["unavailable"]}
    assert "region" in available
    assert "priority" in available
    assert not set(available) & blocked
    # 同一维度在不同指标上物化情况不同，必须回传适用指标列表
    assert "ticket_count" in available["priority"]["metrics"]
    assert "active_contract_amount" not in available["priority"]["metrics"]


def test_list_dimensions_scoped_to_metric():
    result = execute_tool(
        "list_dimensions", {"metric_id": "active_contract_amount"}, context=ToolContext()
    )

    available = {d["dimension"] for d in result["dimensions"]}
    assert available == {"region", "industry", "stat_date"}


def test_draft_digest_is_computed_server_side(isolated_actions_store):
    """模型留空 digest 也必须由服务端补齐，否则批准闸门恒等通过。"""
    result = execute_tool(
        "create_ticket_draft",
        {
            "case_id": "CASE-FIRM-01",
            "plan": {
                "case_id": "CASE-FIRM-01",
                "root_cause_label": "FIRMWARE_RELEASE_WITH_ONBOARDING_WAVE",
                "owner_role": "service-ops",
                "sop_ref": "SOP-FIRMWARE-ROLLBACK",
                "actions": ["回滚固件"],
                "evidence_refs": ["service_ticket#TK-CASE-FIRM-01-001"],
                "impact": {},
            },
        },
        context=ToolContext(),
    )

    assert result["ok"] is True
    assert result["plan"]["digest"]
    assert result["plan_digest"] == result["plan"]["digest"]


def test_invalid_arguments_return_retryable_reason():
    result = execute_tool("query_metric", {"group_by": ["not_a_dim"]}, context=ToolContext())

    assert result["ok"] is False
    assert result["retryable"] is True
    assert "参数校验失败" in result["reason"]


def test_openai_tools_carry_field_hints():
    tools = openai_tools(["query_metric"])

    assert tools[0]["type"] == "function"
    props = tools[0]["function"]["parameters"]["properties"]
    assert "禁止臆造" in props["metric_id"]["description"]
    assert "submit_ticket" not in ARGS_MODELS


def test_search_knowledge_strips_ground_truth():
    result = execute_tool(
        "search_knowledge",
        {"query": "IOT 工单 激增 华南", "top_n": 5, "reflect": False},
        context=ToolContext(),
    )

    assert result["ok"] is True
    assert result["hit_count"] > 0
    for hit in result["hits"]:
        assert "ground_truth" not in hit["payload"]
    assert "ground_truth" not in json.dumps(result["hits"], ensure_ascii=False)


def test_search_knowledge_enforces_holdout_family():
    result = execute_tool(
        "search_knowledge",
        {"query": "IOT 工单 激增 华南", "kinds": ["anomaly_case"], "top_n": 8, "reflect": False},
        context=ToolContext(holdout_family="FIRMWARE_ONBOARDING"),
    )

    assert result["ok"] is True
    assert result["holdout_family"] == "FIRMWARE_ONBOARDING"
    for hit in result["hits"]:
        assert hit["root_cause_family"] != "FIRMWARE_ONBOARDING"


def test_needs_input_locks_tools_and_surfaces_pending_inputs(monkeypatch):
    """工具返回待补充输入：不再重试，下一轮强制收敛为向用户要输入。"""
    calls: list[str] = []

    def fake(name, arguments, *, context=None):
        calls.append(name)
        return {
            "ok": False,
            "status": "NEEDS_INPUT",
            "reason": "需要业务日期",
            "message": "请选择业务日期（2025-08-05 至 2026-08-05 内）",
            "missing_inputs": ["business_date"],
            "contract_no": "CT-00011",
            "suggestions": ["2026-01-02", "2026-06-01"],
            "validity": {"from": "2025-08-05", "to": "2026-08-05"},
            "retryable": False,
            "traceId": "t-needs",
        }

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    model = scripted([
        resp(tool_calls=(call("search_contract_clauses", {"query": "月度可用性"}, "c1"),)),
        resp(text="请选择业务日期：2026-01-02 或 2026-06-01。"),
    ])

    result = run_agent_loop(
        system="s",
        user="u",
        tool_names=["search_contract_clauses"],
        model_fn=model,
        max_iterations=6,
    )

    assert result.ok
    assert calls == ["search_contract_clauses"]
    # 第二轮不再下发工具
    assert model.invocations[1]["tools"] is None
    assert result.pending_inputs == [
        {
            "name": "business_date",
            "label": "业务日期",
            "message": "请选择业务日期（2025-08-05 至 2026-08-05 内）",
            "options": ["2026-01-02", "2026-06-01"],
            "validity": {"from": "2025-08-05", "to": "2026-08-05"},
            "contract_no": "CT-00011",
        }
    ]


def test_repeated_identical_failure_stops_retrying(monkeypatch):
    """同一失败重复两次即锁工具，避免整轮空转 19 步。"""
    calls: list[str] = []

    def fake(name, arguments, *, context=None):
        calls.append(name)
        return {
            "ok": False,
            "reason": "工具合同号与会话已选合同不一致；请先更新会话选择。",
            "retryable": True,
            "traceId": "t-fail",
        }

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    model = scripted([
        resp(tool_calls=(call("search_contract_clauses", {"query": "a"}, "c1"),)),
        resp(tool_calls=(call("search_contract_clauses", {"query": "b"}, "c2"),)),
        resp(text="请先更新会话的合同选择后再试。"),
    ])

    result = run_agent_loop(
        system="s",
        user="u",
        tool_names=["search_contract_clauses"],
        model_fn=model,
        max_iterations=6,
    )

    assert result.ok
    assert len(calls) == 2
    assert model.invocations[2]["tools"] is None
    assert result.pending_inputs == []
