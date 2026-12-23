"""对话上下文、引用、输出与预算的 P1 回归。"""

from __future__ import annotations

import json
import time

from langgraph.checkpoint.memory import InMemorySaver

from app.agent import loop as loop_module
from app.agent.agentic_graph import run_agentic_task
from app.agent.artifacts import build_artifacts
from app.agent.citations import build_evidence_citations
from app.agent.context_builder import build_context
from app.agent.conversation import ConversationStore
from app.agent.loop import run_agent_loop
from app.agent.tool_results import fit_tool_result
from app.api import chat as chat_api
from app.config import settings
from app.domain.agent import (
    AgentState,
    FrozenPlan,
    RunStatus,
    TaskAnswer,
    TraceEvent,
)
from app.domain.router import TaskType
from app.llm.client import LlmResponse, ToolCall
from app.tools.executor import ToolContext, execute_tool


def _resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock", prompt_tokens=10, completion_tokens=5, latency_ms=2,
        tool_calls=tool_calls,
    )


def _call(name: str, args: dict, call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))


def _router(task_type: str = "knowledge") -> LlmResponse:
    return _resp(json.dumps({
        "task_type": task_type, "complexity": "single",
        "confidence": 0.95, "reason": "测试",
    }))


def test_runtime_wires_evidence_citations_and_trace_into_meta():
    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return _router("knowledge")
        if not any(m["role"] == "tool" for m in messages):
            return _resp(tool_calls=(
                _call("search_knowledge", {"query": "IOT 工单 激增 华南", "top_n": 3, "reflect": False}),
            ))
        return _resp(text="根据检索到的 SOP 与证据，应先核对固件版本。")

    state = run_agentic_task(
        "IOT 工单 SOP 是什么", model_fn=model, checkpointer=InMemorySaver(),
    )

    assert state.status == RunStatus.DONE
    assert state.answer.evidence_citations
    assert state.answer.citations == [c["ref"] for c in state.answer.evidence_citations]
    assert state.answer.tool_trace_ids
    assert state.answer.citations != state.answer.tool_trace_ids
    meta = chat_api._message_meta(state, thread_id="t", turn=1)
    assert meta["evidence_citations"] == state.answer.evidence_citations
    assert meta["tool_trace_ids"] == state.answer.tool_trace_ids
    assert meta["trace"] and meta["trace"][0]["layer"]
    assert meta["metrics"]["total_tokens"] == (
        meta["metrics"]["prompt_tokens"] + meta["metrics"]["completion_tokens"]
    )
    evidence = next(card for card in build_artifacts(state) if card["type"] == "evidence")
    assert evidence["payload"]["evidence_citations"]
    assert evidence["evidence_refs"]
    assert "trace" not in json.dumps(evidence["evidence_refs"])


def test_message_meta_case_id_and_sql_payload_fields():
    plan = FrozenPlan(
        case_id="CASE-CITE-1", root_cause_label="FIRMWARE", owner_role="service-ops",
        sop_ref="SOP-IOT", actions=["回滚"], evidence_refs=[], digest="d",
    )
    answer = TaskAnswer(
        task_type=TaskType.DIAGNOSE,
        headline="h", narrative="n",
        frozen_plan=plan,
        sql_results=[{
            "status": "clarify", "sql": "SELECT 1", "columns": [], "rows": [],
            "row_count": 0, "truncated": False, "query_id": "q1",
            "dataset_version": "v2", "data_as_of": "2026-09-30",
            "attempts": [], "usage": {}, "request_ids": [],
            "message": "请补充时间范围", "explanation": "时间范围缺失",
            "missing": ["time_range"], "refusal_code": None,
        }],
    )
    state = AgentState(
        session_id="s", trace_id="t", turn_id=1, user_text="u",
        status=RunStatus.AWAITING_APPROVAL, task_type=TaskType.DIAGNOSE, answer=answer,
        trace=[TraceEvent(seq=1, node="agent", layer="结论", summary="finish")],
    )

    meta = chat_api._message_meta(state, thread_id="th", turn=1)
    assert meta["case_id"] == "CASE-CITE-1"
    assert meta["trace"][0]["node"] == "agent"
    card = next(card for card in build_artifacts(state) if card["type"] == "sql_result")
    payload = card["payload"]
    assert payload["missing"] == ["time_range"]
    assert payload["explanation"] == "时间范围缺失"
    assert payload["status"] == "clarify"


def test_query_metric_summary_still_produces_metric_artifact(monkeypatch):
    def fake_execute(name, arguments, *, context=None):
        assert name == "query_metric"
        return {
            "ok": True, "metric_id": "ticket_count", "total": 42.0,
            "slices": [{"key": "华南", "value": 42.0}], "others_share": 0.0,
            "agg": "sum", "raw_ref": "result#metric-test", "traceId": "t-metric",
        }

    old = loop_module.execute_tool
    loop_module.execute_tool = fake_execute
    responses = iter([
        _resp(tool_calls=(_call("query_metric", {"metric_id": "ticket_count", "group_by": ["region"]}),)),
        _resp(text="华南工单数为 42。"),
    ])
    try:
        state = run_agentic_task(
            "查一下华南工单数量",
            model_fn=lambda messages, **kw: (
                _router("query") if "任务路由器" in messages[0]["content"] else next(responses)
            ),
            checkpointer=InMemorySaver(),
        )
    finally:
        loop_module.execute_tool = old
    assert state.answer.result_summary is not None
    assert state.answer.result_summary.total == 42.0
    metric = next(card for card in build_artifacts(state) if card["type"] == "metric")
    assert metric["payload"]["metric_id"] == "ticket_count"


def test_citations_are_deduped_and_contract_stays_separate():
    calls = [
        {
            "name": "search_knowledge",
            "knowledge_citations": [
                {"source": "knowledge", "ref": "doc-1", "doc_id": "doc-1", "title": "T1", "snippet": "a"},
                {"source": "knowledge", "ref": "doc-1", "doc_id": "doc-1", "title": "T1", "snippet": "a"},
            ],
        },
        {
            "name": "search_policy_chunks",
            "citations": [{
                "chunk_id": "chunk-9", "policy_no": "POL-1", "version": "V1",
                "section_no": "2.1", "section_title": "数据分级", "text": "原文",
            }],
        },
        {
            "name": "search_contract_clauses",
            "citations": [{
                "contract_no": "CT-00001", "version": "V1.0", "clause_no": "3.1",
                "text": "合同原文",
            }],
        },
        {"name": "fetch_evidence_doc", "fetched_evidence": [
            {"source": "evidence", "ref": "service_ticket#TK-1", "snippet": "证据"},
        ]},
    ]
    out = build_evidence_citations(calls)
    assert [c["ref"] for c in out] == ["doc-1", "chunk-9", "service_ticket#TK-1"]
    assert all(c["source"] in {"knowledge", "policy", "evidence"} for c in out)
    assert "POL-1 · V1 · 2.1" == out[1]["location"]


def test_history_only_contains_complete_successful_turns():
    store = ConversationStore(":memory:")
    try:
        cid = store.create_conversation("t")["conversation_id"]

        def add(role, content, status="done"):
            return store.append_message(cid, role, content, status=status)

        add("user", "第一问")
        add("assistant", "第一答")
        add("user", "第二问")
        add("assistant", "失败结果", status="failed")
        add("user", "第三问")
        add("assistant", "取消结果", status="cancelled")
        add("user", "第四问")
        add("assistant", "待批结果", status="awaiting_approval")
        add("user", "第五问")
        add("assistant", "澄清问题", status="clarify")
        add("user", "第六问")  # 没有配对的 assistant

        history = chat_api._history(store, cid)
        assert [m["content"] for m in history] == ["第一问", "第一答", "第五问", "澄清问题"]
    finally:
        store.close()


def test_context_budget_caps_summary_and_scope_block():
    old = [{"role": "user" if i % 2 == 0 else "assistant", "content": "旧" * 70} for i in range(30)]
    recent = [{"role": "user", "content": "新" * 30}, {"role": "assistant", "content": "答" * 30}]
    result = build_context(
        [*old, *recent],
        scope={"contract_no": "CT-00001", "business_date": "2026-09-30"},
        confirmed=["已确认的根因结论" * 10],
        recent_turns=2,
        budget_tokens=300,
    )
    assert result["tokens"] <= result["budget"] == 300
    assert result["summaries_dropped"] > 0
    assert result["recent"]  # 至少最近一轮有机会进入上下文
    assert "当前会话范围" in result["block"]


def test_context_tiny_budget_never_exceeds_budget():
    messages = [
        {"role": "user", "content": "长" * 5000},
        {"role": "assistant", "content": "回" * 5000},
    ]
    for budget in (0, 10, 60, 120):
        result = build_context(
            messages, scope={"region": "华南"}, confirmed=["结论" * 30],
            budget_tokens=budget,
        )
        assert result["tokens"] <= result["budget"] == budget


def test_tool_result_truncation_stays_valid_json():
    big = {
        "ok": True, "traceId": "t1", "hit_count": 20,
        "hits": [
            {"doc_id": f"doc-{i}", "body": "长文本" * 500, "ref": f"service_ticket#TK-{i}"}
            for i in range(20)
        ],
    }
    for limit in (160, 400, 1200, 4000):
        text = fit_tool_result(big, limit)
        parsed = json.loads(text)
        assert isinstance(parsed, dict)
        assert len(text) <= limit
        assert parsed.get("_truncated") is True


def test_loop_deadline_stops_before_model_call():
    called: list[int] = []
    result = run_agent_loop(
        system="s", user="u", tool_names=["list_dimensions"],
        model_fn=lambda *a, **k: (called.append(1) or _resp(text="答案")),
        deadline=time.monotonic() - 1,
    )
    assert result.stop_reason == "timeout"
    assert result.error
    assert called == []


def test_agent_turn_timeout_fails_instead_of_accepting_late_answer(monkeypatch):
    monkeypatch.setattr(settings, "task_timeout_seconds", 0.001)

    def slow_model(messages, **kwargs):
        time.sleep(0.02)
        if "任务路由器" in messages[0]["content"]:
            return _router("knowledge")
        return _resp(text="迟到的答案")

    state = run_agentic_task("工单 SOP 是什么", model_fn=slow_model, checkpointer=InMemorySaver())
    assert state.status == RunStatus.FAILED
    assert state.answer.metrics["stop_reason"] == "timeout"
    assert "时限" in (state.error or {}).get("reason", "")


def test_loop_aggregates_text2sql_inner_usage():
    def fake_execute(name, arguments, *, context=None):
        context.inner_prompt_tokens += 100
        context.inner_completion_tokens += 50
        return {"ok": True, "traceId": "q", "query_id": "q1", "status": "answered"}

    old = loop_module.execute_tool
    loop_module.execute_tool = fake_execute
    responses = iter([
        _resp(tool_calls=(_call("query_database", {"question": "本月工单数"}),)),
        _resp(text="结果如上。"),
    ])
    try:
        result = run_agent_loop(
            system="s", user="u", tool_names=["query_database"],
            model_fn=lambda *a, **k: next(responses),
        )
    finally:
        loop_module.execute_tool = old
    assert result.stop_reason == "final_answer"
    assert result.usage["inner_prompt_tokens"] == 100
    assert result.usage["inner_completion_tokens"] == 50
    assert result.usage["prompt_tokens"] >= 110
    assert result.usage["completion_tokens"] >= 55


def test_text2sql_cancel_probe_and_inner_usage_reach_tool_context(monkeypatch):
    captured: dict = {}

    class FakeResult:
        def model_dump(self, mode="json"):
            return {
                "status": "answered", "sql": "SELECT 1", "columns": [{"name": "x", "type": "INT"}],
                "rows": [[1]], "row_count": 1, "truncated": False, "query_id": "q1",
                "dataset_version": "v2", "data_as_of": "2026-09-30", "execution_ms": 2,
                "normalized_sql": "SELECT 1", "message": "ok", "attempts": [], "request_ids": [],
                "usage": {"prompt_tokens": 70, "completion_tokens": 30},
            }

    def fake_run_text2sql(**kwargs):
        captured.update(kwargs)
        return FakeResult()

    import app.text2sql.service as t2s

    monkeypatch.setattr(t2s, "run_text2sql", fake_run_text2sql)
    probe = lambda: True
    ctx = ToolContext(
        allowed_tools=("query_database",), full_mode=True, data_source="project_one",
        roles=("OPS_ADMIN",), query_db_enabled=True, project_one_token="tok",
        cancel_probe=probe,
    )
    res = execute_tool("query_database", {"question": "本月工单数"}, context=ctx)
    assert res["ok"] is True
    assert captured["cancel_probe"] is probe
    assert ctx.inner_prompt_tokens == 70 and ctx.inner_completion_tokens == 30
    assert len(ctx.sql_results) == 1


def test_compose_report_fallback_calls_real_tool_and_emits_report(monkeypatch):
    from app.tools import report as report_tool

    called: list = []

    def fake_report(args, context):
        called.append((args, context))
        return {
            "ok": True,
            "report_id": "RPT-M-TEST-1",
            "report": {
                "report_id": "RPT-M-TEST-1",
                "title": "2026 年 9 月运营月报",
                "citation_coverage": 1.0,
            },
            "evidence_refs": ["service_ticket#TK-1"],
            "traceId": "t-report",
        }

    monkeypatch.setattr(report_tool, "generate_report", fake_report)
    dag = {"steps": [{"id": "s1", "tool": "list_dimensions", "args": {}, "depends_on": []}]}

    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return _router("compose")
        return _resp(text=json.dumps(dag))

    state = run_agentic_task(
        "生成2026年9月的运营月报", model_fn=model, checkpointer=InMemorySaver(),
    )
    assert state.status == RunStatus.DONE
    assert called and called[0][0].template_id == "monthly_service"
    assert called[0][0].period_start == "2026-09-01"
    assert called[0][0].period_end == "2026-09-30"
    assert state.answer.report is not None
    assert state.answer.report["report_id"] == "RPT-M-TEST-1"
    assert "已生成报告" in state.answer.narrative
    report = next(card for card in build_artifacts(state) if card["type"] == "report")
    assert report["evidence_refs"] == ["service_ticket#TK-1"]


def test_compose_report_failure_is_failed_without_report_card(monkeypatch):
    from app.tools import report as report_tool

    def fake_report(args, context):
        return {
            "ok": False, "reason": "REPORT_CASE_REQUIRED",
            "message": "单异常归因报告必须指定 case_id",
            "retryable": False, "traceId": "t-fail", "layer": "报告",
        }

    monkeypatch.setattr(report_tool, "generate_report", fake_report)
    dag = {"steps": [{
        "id": "s1", "tool": "generate_report",
        "args": {"template_id": "single_attribution"}, "depends_on": [],
    }]}

    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return _router("compose")
        return _resp(text=json.dumps(dag))

    state = run_agentic_task("生成异常归因报告", model_fn=model, checkpointer=InMemorySaver())
    assert state.status == RunStatus.FAILED
    assert state.answer.metrics["stop_reason"] == "report_failed"
    assert "REPORT_CASE_REQUIRED" in (state.error or {}).get("reason", "")
    assert not any(card["type"] == "report" for card in build_artifacts(state))
