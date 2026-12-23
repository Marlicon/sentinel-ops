"""批次 2：Agent 四类失败恢复的单测。

覆盖空结果改写重试、参数校验压缩回喂、预算将尽提前收敛、连续相同失败降级/澄清；
每类都断言 ``recovery`` 事件（trace 的数据源）与可观察行为，全部用脚本化假模型。
"""

from __future__ import annotations

import json

from langgraph.checkpoint.memory import InMemorySaver

from app.agent import loop as loop_module
from app.agent.agentic_graph import run_agentic_task
from app.agent.loop import draft_answer_text, run_agent_loop
from app.domain.agent import RunStatus
from app.llm.client import LlmResponse, ToolCall
from app.tools.executor import execute_tool as real_execute_tool


def resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock-model", prompt_tokens=10, completion_tokens=5,
        latency_ms=1, tool_calls=tool_calls,
    )


def call(name: str, args: dict, call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))


def scripted(responses: list):
    invocations: list[dict] = []

    def fn(messages, **kwargs):
        invocations.append({"messages": [dict(m) for m in messages], **kwargs})
        return responses[min(len(invocations) - 1, len(responses) - 1)]

    fn.invocations = invocations
    return fn


def recoveries_of(events: list[tuple[str, dict]], kind: str | None = None) -> list[dict]:
    items = [payload for event_kind, payload in events if event_kind == "recovery"]
    if kind is not None:
        items = [item for item in items if item.get("type") == kind]
    return items


def tool_names_of(invocation: dict) -> list[str]:
    tools = invocation.get("tools") or []
    return [item["function"]["name"] for item in tools]


def _fake_metric_ok(name, arguments, *, context=None):
    if name == "query_metric":
        return {"ok": True, "metric_id": "ticket_count", "total": 42.0, "slices": [{"key": "ALL", "value": 42.0}], "traceId": "t-ok"}
    if name == "search_knowledge":
        return {"ok": True, "hit_count": 1, "hits": [{"doc_id": "D1"}], "traceId": "t-hit"}
    if name == "create_ticket_draft":
        return {
            "ok": True,
            "ticket_id": "RECT-TEST-0001",
            "duplicate": False,
            "plan": {
                "case_id": "CASE-X",
                "root_cause_label": "FIRMWARE_RELEASE_WITH_ONBOARDING_WAVE",
                "owner_role": "service-ops",
                "sop_ref": "SOP-FIRMWARE-ROLLBACK",
                "actions": ["回滚固件", "复核接入引导"],
                "evidence_refs": ["service_ticket#TK-00001"],
                "impact": {},
            },
        }
    return {"ok": True, "value": 42}


# ---------- 1. 空结果：改写查询 / 切换策略后重试一次 ----------


def test_empty_result_emits_recovery_and_retries_once_after_rewrite(monkeypatch):
    calls: list[dict] = []

    def fake(name, arguments, *, context=None):
        args = json.loads(arguments) if isinstance(arguments, str) else arguments
        calls.append(args)
        if len(calls) == 1:
            return {"ok": True, "hit_count": 0, "hits": [], "traceId": "t-empty"}
        return {"ok": True, "hit_count": 1, "hits": [{"doc_id": "D1"}], "traceId": "t-hit"}

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("search_knowledge", {"query": "固件 工单 激增 华南 IOT 没有命中的长问法"}),)),
        resp(tool_calls=(call("search_knowledge", {"query": "固件 工单 激增"}),)),
        resp(text="根因与固件发布有关，证据见 D1。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["search_knowledge"], model_fn=model,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    assert len(calls) == 2
    assert calls[1]["query"] != calls[0]["query"]
    hit_events = recoveries_of(events, "empty_result")
    assert [item["action"] for item in hit_events] == ["retry_once"]
    assert hit_events[0]["tool"] == "search_knowledge"
    assert any(
        m["role"] == "user" and "结果为空" in m["content"] and "改写查询" in m["content"]
        for m in result.messages
    )
    assert result.recoveries == [payload for kind, payload in events if kind == "recovery"]


def test_empty_result_second_empty_disables_that_tool(monkeypatch):
    calls: list[str] = []

    def fake(name, arguments, *, context=None):
        calls.append(name)
        return {"ok": True, "hit_count": 0, "hits": [], "traceId": "t-empty"}

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("search_knowledge", {"query": "第一次查询"}, "c1"),)),
        resp(tool_calls=(call("search_knowledge", {"query": "改写后的查询"}, "c2"),)),
        resp(text="两次检索均为空，当前没有足够证据定位根因，请补充线索。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["search_knowledge"], model_fn=model,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    assert calls == ["search_knowledge", "search_knowledge"]
    assert [item["action"] for item in recoveries_of(events, "empty_result")] == [
        "retry_once", "stop_retry",
    ]
    assert any(
        m["role"] == "user" and "重试额度已用完" in m["content"] for m in result.messages
    )


def test_empty_detection_ignores_failures_and_nonempty_results():
    assert loop_module.is_empty_result("search_knowledge", {"ok": True, "hit_count": 0}) is True
    assert loop_module.is_empty_result("search_knowledge", {"ok": True, "hit_count": 1}) is False
    # ok=false 是工具失败，不能当空结果走空结果恢复
    assert loop_module.is_empty_result("search_knowledge", {"ok": False, "hit_count": 0}) is False
    assert loop_module.is_empty_result("query_metric", {"ok": True, "slices": [], "total": 0}) is True
    assert loop_module.is_empty_result("query_metric", {"ok": True, "slices": [{"key": "ALL"}], "total": 0}) is False
    assert loop_module.is_empty_result("run_sql_readonly", {"ok": True, "row_count": 0}) is True


# ---------- 2. 参数校验失败：压缩后的 schema 错误回喂模型修正 ----------


def test_schema_error_feeds_compressed_error_back_and_model_can_fix(monkeypatch):
    def pumping_executor(name, arguments, *, context=None):
        return real_execute_tool(name, arguments, context=context)

    monkeypatch.setattr(loop_module, "execute_tool", pumping_executor)
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("query_metric", {"metric_id": "服务工单数"}, "bad"),)),
        resp(tool_calls=(call("query_metric", {"metric_id": "ticket_count"}, "good"),)),
        resp(text="已修正指标 ID，工单量为 42。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["query_metric"], model_fn=model, max_iterations=5,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    assert [item["ok"] for item in result.tool_calls] == [False, True]
    schema_events = recoveries_of(events, "schema_error")
    assert len(schema_events) == 1
    assert schema_events[0]["action"] == "feedback_compressed_error"
    assert schema_events[0]["tool"] == "query_metric"
    detail = schema_events[0]["detail"]
    assert "参数校验失败" not in detail["error"]
    assert 0 < len(detail["error"]) <= 260
    assert any(
        m["role"] == "user" and "参数校验未通过（query_metric）" in m["content"]
        and "只修正上述出错字段" in m["content"]
        for m in result.messages
    )
    # 修正后的调用必须真的带上了新入参
    assert json.loads(result.tool_calls[1]["arguments"])["metric_id"] == "ticket_count"


def test_schema_error_compression_is_bounded():
    from app.agent.recovery import compress_schema_error

    long_reason = "参数校验失败：" + "；".join(f"field_{i}: 不允许的值" for i in range(50))
    compact = compress_schema_error(long_reason)
    assert compact.startswith("field_0")
    assert len(compact) == 260
    assert compact.endswith("…")


# ---------- 3. 预算将尽：提前收敛、说明缺口 ----------


def test_budget_near_restricts_to_draft_and_finishes_with_gap_summary(monkeypatch):
    executed: list[str] = []

    def fake(name, arguments, *, context=None):
        executed.append(name)
        return _fake_metric_ok(name, arguments, context=context)

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    monkeypatch.setattr(loop_module.settings, "agent_max_tool_calls", 3)
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("query_metric", {"metric_id": "ticket_count"}, "c1"),)),
        resp(tool_calls=(call("create_ticket_draft", {"case_id": "CASE-X"}, "c3"),)),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["query_metric", "create_ticket_draft"],
        model_fn=model, require_draft=True, max_iterations=6,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    assert result.stop_reason == "final_answer"
    assert result.draft is not None
    # 第 2 轮进入「预算将尽」（工具调用额度只剩 2 次）：工具面收窄到 create_ticket_draft，
    # 产出草案后直接确定性收尾，不再多花一轮写总结
    assert result.iterations == 2
    assert executed == ["query_metric", "create_ticket_draft"]
    budget_events = recoveries_of(events, "budget_near")
    assert len(budget_events) == 1
    assert budget_events[0]["action"] == "restrict_to_draft"
    assert budget_events[0]["detail"]["reason"] == "tool_calls"
    assert budget_events[0]["detail"]["remaining_tool_calls"] == 2
    assert tool_names_of(model.invocations[1]) == ["create_ticket_draft"]
    assert "预算将尽" in result.answer_text
    assert "缺口" in result.answer_text
    assert "等待人工批准" in result.answer_text
    assert "FIRMWARE_RELEASE_WITH_ONBOARDING_WAVE" in result.answer_text


def test_budget_near_without_draft_keeps_regular_tools_and_converges_next_round(monkeypatch):
    monkeypatch.setattr(loop_module, "execute_tool", lambda name, arguments, *, context=None: _fake_metric_ok(name, arguments, context=context))
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("query_metric", {"metric_id": "ticket_count"}, "c1"),)),
        resp(text="已基于现有数据给出结论，并说明尚未验证的缺口。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["query_metric"], model_fn=model,
        max_iterations=2, on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    assert recoveries_of(events, "budget_near")
    assert model.invocations[1]["tools"] is None


def test_tool_call_budget_exhaustion_skips_remaining_calls_and_forces_final(monkeypatch):
    executed: list[str] = []

    def fake(name, arguments, *, context=None):
        executed.append(name)
        return _fake_metric_ok(name, arguments, context=context)

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    monkeypatch.setattr(loop_module.settings, "agent_max_tool_calls", 1)
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(
            call("query_metric", {"metric_id": "ticket_count"}, "c1"),
            call("query_metric", {"metric_id": "ticket_count"}, "c2"),
        )),
        resp(text="工具额度已用尽，基于已有结果给出结论并说明缺口。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["query_metric"], model_fn=model, max_iterations=4,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    assert result.iterations == 2
    assert executed == ["query_metric"]
    assert len(result.tool_calls) == 1
    assert [item["action"] for item in recoveries_of(events, "budget_near")] == [
        "converge_now", "exhausted_skip_tools",
    ]
    # 被跳过的 tool_call 也必须有配对的 tool 消息，否则下一轮 messages 非法
    tool_messages = [m for m in result.messages if m["role"] == "tool"]
    assert len(tool_messages) == 2
    assert {m["tool_call_id"] for m in tool_messages} == {"c1", "c2"}
    assert any("预算已用尽" in m["content"] for m in result.messages if m["role"] == "tool")


def test_draft_answer_text_marks_gap_only_for_converged_path():
    draft = {"ticket_id": "RECT-1", "plan": {"root_cause_label": "X", "owner_role": "service-ops", "sop_ref": "SOP-X", "actions": [], "evidence_refs": []}}
    assert "预算将尽" in draft_answer_text(draft, converged=True)
    assert "缺口" in draft_answer_text(draft, converged=True)
    assert "预算将尽" not in draft_answer_text(draft, converged=False)


# ---------- 4. 连续相同失败：降级到可用工具或转用户澄清 ----------


def test_repeated_same_failure_disables_tool_and_degrades_to_fallback(monkeypatch):
    calls: list[str] = []

    def fake(name, arguments, *, context=None):
        calls.append(name)
        if name == "search_knowledge":
            return {"ok": False, "reason": "检索服务不可用", "retryable": True, "traceId": "t-fail"}
        return {"ok": True, "hit_count": 1, "hits": [{"doc_id": "P1"}], "traceId": "t-ok"}

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("search_knowledge", {"query": "a"}, "c1"),)),
        resp(tool_calls=(call("search_knowledge", {"query": "b"}, "c2"),)),
        resp(tool_calls=(call("search_policy_chunks", {"query": "制度"}, "c3"),)),
        resp(text="知识检索不可用，已改用制度块检索，结论见 P1。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["search_knowledge", "search_policy_chunks"],
        model_fn=model, max_iterations=6,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    assert calls == ["search_knowledge", "search_knowledge", "search_policy_chunks"]
    repeated = recoveries_of(events, "repeated_failure")
    assert len(repeated) == 1
    assert repeated[0]["action"] == "degrade_tool"
    assert repeated[0]["detail"]["fallback_tool"] == "search_policy_chunks"
    assert "search_knowledge" not in tool_names_of(model.invocations[2])
    assert "search_policy_chunks" in tool_names_of(model.invocations[2])
    # 已完成证据保留：两次失败记录 + 降级后成功记录都在
    assert [item["ok"] for item in result.tool_calls] == [False, False, True]
    assert result.answer_text.startswith("知识检索不可用")


def test_repeated_same_failure_without_fallback_locks_tools_for_clarification(monkeypatch):
    calls: list[str] = []

    def fake(name, arguments, *, context=None):
        calls.append(name)
        return {"ok": False, "reason": "检索服务不可用", "retryable": True, "traceId": "t-fail"}

    monkeypatch.setattr(loop_module, "execute_tool", fake)
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("search_knowledge", {"query": "a"}, "c1"),)),
        resp(tool_calls=(call("search_knowledge", {"query": "b"}, "c2"),)),
        resp(text="检索服务暂不可用，无法确认根因；请稍后重试或补充线索。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["search_knowledge"], model_fn=model, max_iterations=6,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    assert calls == ["search_knowledge", "search_knowledge"]
    repeated = recoveries_of(events, "repeated_failure")
    assert repeated and repeated[0]["action"] == "clarify_user"
    assert repeated[0]["detail"]["fallback_tool"] is None
    assert model.invocations[2]["tools"] is None
    assert any("向用户说明" in m["content"] for m in result.messages if m["role"] == "user")
    assert len(result.tool_calls) == 2


def test_failure_streak_resets_after_success(monkeypatch):
    outcomes = iter([
        {"ok": False, "reason": "临时失败", "traceId": "t1"},
        {"ok": True, "hit_count": 1, "hits": [{}], "traceId": "t2"},
        {"ok": False, "reason": "临时失败", "traceId": "t3"},
    ])

    monkeypatch.setattr(loop_module, "execute_tool", lambda name, arguments, *, context=None: next(outcomes))
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("search_knowledge", {"query": "a"}, "c1"),)),
        resp(tool_calls=(call("search_knowledge", {"query": "b"}, "c2"),)),
        resp(tool_calls=(call("search_knowledge", {"query": "c"}, "c3"),)),
        resp(text="完成。"),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["search_knowledge"], model_fn=model, max_iterations=6,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.ok
    # 中间成功一次清空 streak，所以第三次失败不触发「连续两次相同失败」
    assert recoveries_of(events, "repeated_failure") == []
    assert model.invocations[3]["tools"] is not None


# ---------- trace 事件落点（agentic graph） ----------


def test_agentic_graph_emits_recovery_trace_event():
    def router_payload() -> str:
        return json.dumps({"task_type": "knowledge", "complexity": "single", "confidence": 0.9, "reason": "测试分类"})

    def model(messages, **kwargs):
        system = messages[0]["content"]
        if "任务路由器" in system:
            return resp(text=router_payload())
        tool_messages = [m for m in messages if m["role"] == "tool"]
        if not tool_messages:
            # 缺 query：参数校验失败 → schema_error 恢复
            return resp(tool_calls=(call("search_knowledge", {"top_n": 3}, "bad"),))
        return resp(text="无法检索，只能给出保守结论。")

    state = run_agentic_task(
        "工单 SOP 是怎么定义的", model_fn=model, checkpointer=InMemorySaver(),
    )

    assert state.status == RunStatus.DONE
    recovery_traces = [event for event in state.trace if event.layer == "恢复"]
    assert recovery_traces, "恢复事件必须进入 AgentState.trace"
    assert recovery_traces[0].detail["type"] == "schema_error"
    assert recovery_traces[0].detail["tool"] == "search_knowledge"
    assert state.answer is not None
    assert state.answer.metrics["recovery_count"] == 1
    assert state.answer.metrics["recovery_by_type"] == {"schema_error": 1}


def test_recovery_disabled_keeps_pre_batch_hard_stop_behavior(monkeypatch):
    """--no-recovery 对照开关：不触发四类恢复，回到撞工具上限即硬停的旧语义。"""
    monkeypatch.setattr(loop_module.settings, "agent_max_tool_calls", 1)
    monkeypatch.setattr(
        loop_module, "execute_tool",
        lambda name, arguments, *, context=None: _fake_metric_ok(name, arguments, context=context),
    )
    events: list[tuple[str, dict]] = []
    model = scripted([
        resp(tool_calls=(call("query_metric", {"metric_id": "ticket_count"}, "c1"),)),
        resp(tool_calls=(call("query_metric", {"metric_id": "ticket_count"}, "c2"),)),
    ])
    result = run_agent_loop(
        system="s", user="u", tool_names=["query_metric"], model_fn=model, max_iterations=4,
        recovery_enabled=False, on_event=lambda kind, payload: events.append((kind, payload)),
    )

    assert result.stop_reason == "tool_call_limit"
    assert result.iterations == 2
    assert len(result.tool_calls) == 1
    assert result.recoveries == []
    assert recoveries_of(events) == []
