"""agentic 统一任务图测试（整改 R2）。

全部用脚本化假模型 + InMemorySaver，不依赖真实密钥与外部服务；
覆盖 Router 语义分类、统一 loop 节点、DAG 复合任务、interrupt 人工批准。
"""

from __future__ import annotations

import json

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.agent import agentic_graph as ag
from app.agent import loop as loop_module
from app.agent.agentic_graph import build_agentic_graph, run_agentic_task
from app.domain.agent import AgentState, RunStatus
from app.llm import client as llm_client
from app.llm.client import LlmResponse, ToolCall
from app.router.llm_router import route_with_llm


def resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock", prompt_tokens=10, completion_tokens=5, latency_ms=1,
        tool_calls=tool_calls,
    )


def call(name: str, args: dict, call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))


def router_payload(task_type: str, confidence: float = 0.9) -> str:
    return json.dumps({
        "task_type": task_type, "complexity": "single",
        "confidence": confidence, "reason": "测试分类",
    })


def make_model(task_type: str, agent_script):
    """按 system 内容区分 Router 调用与 agent loop 调用。"""

    def fn(messages, **kwargs):
        system = messages[0]["content"]
        if "任务路由器" in system:
            return resp(text=router_payload(task_type))
        return agent_script(messages, **kwargs)

    return fn


def knowledge_script(messages, **kwargs):
    if not any(m["role"] == "tool" for m in messages):
        return resp(tool_calls=(call("search_knowledge", {"query": "工单 SOP"}, "k1"),))
    return resp(text="工单 SOP 分为受理、定位、处置、复盘四步 [SOP:IOT]")


def test_agent_chat_function_streams_only_user_facing_agent_responses(monkeypatch):
    calls = []

    def fake_chat_messages(messages, **kwargs):
        calls.append(kwargs)
        return resp(text="答案")

    monkeypatch.setattr(llm_client, "chat_messages", fake_chat_messages)
    on_delta = object()
    config = {"configurable": {"on_delta": on_delta}}

    ag._chat_fn(config)([])
    ag._chat_fn(config, stream_deltas=True)([])

    assert calls[0]["on_delta"] is None
    assert calls[1]["on_delta"] is on_delta


# ---------- Router ----------


def test_router_llm_classifies_with_reason():
    def model(system, user):
        return resp(text=router_payload("diagnose"))

    result = route_with_llm("为什么华南 IOT 工单激增", model_fn=model)

    assert result.task_type.value == "diagnose"
    assert result.decision.value == "route"
    assert any("source=llm" in e for e in result.evidence)


def test_router_llm_low_confidence_goes_clarify():
    def model(system, user):
        return resp(text=router_payload("query", confidence=0.2))

    result = route_with_llm("随便看看", model_fn=model)

    assert result.decision.value == "clarify"
    assert result.clarify_question


def test_router_llm_invalid_json_falls_back_to_rule():
    def model(system, user):
        return resp(text="我无法分类")

    result = route_with_llm("查一下华南工单数有多少", model_fn=model)

    assert result.task_type.value == "query"
    assert any("source=rule_fallback" in e for e in result.evidence)


# ---------- 统一 loop 节点 ----------


def test_agentic_knowledge_task_end_to_end():
    model = make_model("knowledge", knowledge_script)

    state = run_agentic_task(
        "工单 SOP 是怎么定义的", model_fn=model, checkpointer=InMemorySaver(),
    )

    assert state.status == RunStatus.DONE
    assert state.task_type.value == "knowledge"
    assert state.answer is not None
    assert state.answer.metrics["execution_mode"] == "agentic"
    assert state.answer.metrics["tool_call_count"] == 1
    assert "SOP" in state.answer.narrative
    assert any(e.node == "agent" and e.layer == "工具" for e in state.trace)


def test_contract_scope_and_citations_flow_through_agentic_tool(monkeypatch):
    seen_scopes = []
    citations = [{"contract_no": "CT-00002", "version": "V1.0", "clause_no": "4.2"}]
    ticket_refs = [{"ticket_no": "T-1", "sla_state": "BREACHED"}]

    def fake_execute(name, arguments, *, context=None):
        seen_scopes.append(dict(context.scope))
        return {
            "ok": True,
            "status": "OK",
            "citations": citations,
            "ticket_refs": ticket_refs,
            "traceId": "contract-tool-trace",
        }

    def contract_script(messages, **kwargs):
        if not any(message["role"] == "tool" for message in messages):
            return resp(
                tool_calls=(
                    call(
                        "search_contract_clauses",
                        {"query": "月度可用性"},
                        "contract-search-1",
                    ),
                )
            )
        return resp(text="合同约定的月度可用性目标为 99.5%。")

    monkeypatch.setattr(loop_module, "execute_tool", fake_execute)
    prior = AgentState(
        session_id="contract-session",
        trace_id="prior-trace",
        turn_id=1,
        current_scope={
            "contract_no": "CT-00001",
            "business_date": "2026-02-01",
            "region": "华南",
        },
    )
    model = make_model("knowledge", contract_script)

    state = run_agentic_task(
        "查询合同可用性约定",
        session_id="contract-session",
        model_fn=model,
        checkpointer=InMemorySaver(),
        prior_state=prior,
        scope_update={
            "contract_no": "CT-00002",
            "business_date": "2026-03-01",
        },
    )

    assert state.current_scope == {
        "contract_no": "CT-00002",
        "business_date": "2026-03-01",
        "region": "华南",
    }
    assert seen_scopes == [state.current_scope]
    assert state.answer.contract_citations == citations
    assert state.answer.contract_ticket_refs == ticket_refs


def test_agentic_router_failure_does_not_fake_deterministic_result():
    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return resp(text=router_payload("knowledge"))
        from app.llm.client import LlmUnavailable

        raise LlmUnavailable("模型密钥未配置")

    state = run_agentic_task("工单 SOP", model_fn=model, checkpointer=InMemorySaver())

    assert state.status == RunStatus.FAILED
    assert state.answer.metrics["stop_reason"] == "llm_unavailable"


# ---------- diagnose 草案 + interrupt ----------


PLAN = {
    "case_id": "CASE-DEMO", "root_cause_label": "固件版本缺陷", "owner_role": "service-ops",
    "sop_ref": "SOP-IOT", "actions": ["核对固件版本"], "evidence_refs": ["service_ticket#TK-1"],
    "impact": {}, "digest": "demo-digest",
}


def diagnose_script(messages, **kwargs):
    tool_messages = [m for m in messages if m["role"] == "tool"]
    if not tool_messages:
        return resp(tool_calls=(call("search_knowledge", {"query": "IOT 异常"}, "d1"),))
    if len(tool_messages) == 1:
        return resp(tool_calls=(call("create_ticket_draft", {"plan": PLAN, "case_id": "CASE-DEMO"}, "d2"),))
    return resp(text="根因：固件版本缺陷，已生成整改草案。")


def test_diagnose_interrupts_then_resume_approval(monkeypatch):
    def fake_execute(name, arguments, *, context=None):
        if name == "create_ticket_draft":
            return {"ok": True, "plan": PLAN, "draft_id": "draft-1", "traceId": "t-draft"}
        return {"ok": True, "hits": [], "traceId": "t-search"}

    monkeypatch.setattr(loop_module, "execute_tool", fake_execute)
    model = make_model("diagnose", diagnose_script)
    graph = build_agentic_graph(InMemorySaver())
    config = {"configurable": {"thread_id": "diag-1", "model_fn": model}}
    initial = {
        "session_id": "diag-1", "trace_id": "t", "turn_id": 1,
        "user_text": "为什么华南 IOT 工单激增", "current_scope": {}, "trace": [],
    }

    interrupted = graph.invoke(initial, config)

    assert interrupted.get("__interrupt__")
    assert interrupted["status"] == RunStatus.AWAITING_APPROVAL.value
    assert interrupted["answer"]["frozen_plan"]["sop_ref"] == "SOP-IOT"

    resumed = graph.invoke(Command(resume={"approved": True}), config)

    assert resumed["status"] == RunStatus.DONE.value
    assert "已批准" in resumed["answer"]["narrative"]


# ---------- compose DAG ----------


def test_compose_executes_llm_dag_with_tool_args(monkeypatch):
    executed = []

    def fake_execute(name, arguments, *, context=None):
        executed.append(name)
        return {"ok": True, "traceId": f"t-{name}", "value": 1}

    monkeypatch.setattr(ag, "execute_tool", fake_execute)

    dag = {
        "steps": [
            {"id": "s1", "tool": "query_metric", "args": {"metric_id": "ticket_count"}, "depends_on": []},
            {"id": "s2", "tool": "search_knowledge", "args": {"query": "SOP"}, "depends_on": ["s1"]},
        ],
        "rationale": "月度运营分析需要取数与口径",
    }

    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return resp(text=router_payload("compose"))
        return resp(text=json.dumps(dag))

    state = run_agentic_task("做本月运营指标分析", model_fn=model, checkpointer=InMemorySaver())

    assert state.status == RunStatus.DONE
    assert executed == ["query_metric", "search_knowledge"]
    assert state.answer.metrics["plan_source"] == "llm"
    assert state.answer.metrics["success_rate"] == 1.0
    assert state.plan["steps"][0]["tool"] == "query_metric"
