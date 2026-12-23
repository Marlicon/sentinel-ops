"""批次 1：多轮上下文注入与 HITL 恢复入口（agentic 图层）。

沿用 test_agentic_graph 的脚本化假模型，不依赖真实密钥。
"""

from __future__ import annotations

import json
import sqlite3
from threading import Event

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from app.agent import loop as loop_module
from app.agent.agentic_graph import (
    build_agentic_graph,
    load_thread_plan,
    resume_agentic_task,
    run_agentic_task,
    thread_id_for,
)
from app.domain.agent import RunStatus
from app.llm.client import LlmResponse, ToolCall

PLAN = {
    "case_id": "CASE-DEMO", "root_cause_label": "固件版本缺陷", "owner_role": "service-ops",
    "sop_ref": "SOP-IOT", "actions": ["核对固件版本"], "evidence_refs": ["service_ticket#TK-1"],
    "impact": {}, "digest": "demo-digest",
}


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


def test_thread_id_format_is_stable():
    assert thread_id_for("conv-abc", 3) == "conv-abc-turn3"


def test_history_is_injected_into_agent_prompt():
    seen: list[str] = []

    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return resp(text=router_payload("knowledge"))
        seen.append(messages[1]["content"])
        return resp(text="华东工单 80 单")

    state = run_agentic_task(
        "那华东呢",
        model_fn=model,
        checkpointer=InMemorySaver(),
        history=[
            {"role": "user", "content": "查一下华南工单数量"},
            {"role": "assistant", "content": "华南工单 120 单"},
        ],
    )

    assert state.status == RunStatus.DONE
    assert seen, "agent 节点应至少调用一次模型"
    assert "【会话记忆】" in seen[0]
    assert "查一下华南工单数量" in seen[0]
    assert "那华东呢" in seen[0]


def test_no_history_keeps_prompt_clean():
    seen: list[str] = []

    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return resp(text=router_payload("knowledge"))
        seen.append(messages[1]["content"])
        return resp(text="已回答")

    run_agentic_task("工单 SOP 是什么", model_fn=model, checkpointer=InMemorySaver())

    assert "【会话记忆】" not in seen[0]


def diagnose_script(messages, **kwargs):
    tool_messages = [m for m in messages if m["role"] == "tool"]
    if not tool_messages:
        return resp(tool_calls=(call("search_knowledge", {"query": "IOT 异常"}, "d1"),))
    if len(tool_messages) == 1:
        return resp(tool_calls=(call("create_ticket_draft", {"plan": PLAN, "case_id": "CASE-DEMO"}, "d2"),))
    return resp(text="根因：固件版本缺陷，已生成整改草案。")


def test_resume_agentic_task_continues_same_thread(monkeypatch):
    def fake_execute(name, arguments, *, context=None):
        if name == "create_ticket_draft":
            return {"ok": True, "plan": PLAN, "draft_id": "draft-1", "traceId": "t-draft"}
        return {"ok": True, "hits": [], "traceId": "t-search"}

    monkeypatch.setattr(loop_module, "execute_tool", fake_execute)

    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return resp(text=router_payload("diagnose"))
        return diagnose_script(messages, **kwargs)

    saver = InMemorySaver()
    thread_id = thread_id_for("conv-1", 1)
    graph = build_agentic_graph(saver)
    interrupted = graph.invoke(
        {
            "session_id": "conv-1", "trace_id": "t", "turn_id": 1,
            "user_text": "为什么华南 IOT 工单激增", "current_scope": {}, "trace": [],
        },
        {"configurable": {"thread_id": thread_id, "model_fn": model}},
    )
    assert interrupted.get("__interrupt__")

    state = resume_agentic_task(
        "conv-1",
        {"approved": True, "note": "同意"},
        thread_id=thread_id,
        turn_id=1,
        user_text="为什么华南 IOT 工单激增",
        model_fn=model,
        checkpointer=saver,
    )

    assert state.status == RunStatus.DONE
    assert "已批准" in state.answer.narrative


def test_cancel_event_stops_before_any_model_call():
    """取消信号在下发模型之前生效：不产生模型调用，状态落 cancelled。"""
    calls: list[int] = []

    def model(messages, **kwargs):
        calls.append(1)
        return resp(text="不应该被调用")

    event = Event()
    event.set()
    state = run_agentic_task(
        "查一下华南工单", model_fn=model, checkpointer=InMemorySaver(), cancel_event=event
    )

    assert state.status == RunStatus.CANCELLED
    assert calls == []
    assert state.answer.headline == "本轮已取消"


def test_cancel_event_stops_between_tool_rounds():
    """工具轮次之间停止：已执行工具保留在结果里，不再发起下一轮模型调用。"""
    event = Event()
    calls: list[int] = []

    def fake_execute(name, arguments, *, context=None):
        return {"ok": True, "hits": [], "traceId": "t-1"}

    def agent_model(messages, **kwargs):
        calls.append(1)
        return resp(tool_calls=(call("search_knowledge", {"query": "IOT"}, "c1"),))

    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return resp(text=router_payload("diagnose"))
        return agent_model(messages, **kwargs)

    def on_trace(payload) -> None:
        # 第一次工具调用完成后置位取消信号
        if getattr(payload, "get", None) and payload.get("layer") == "工具":
            event.set()

    original = loop_module.execute_tool
    loop_module.execute_tool = fake_execute
    try:
        state = run_agentic_task(
            "为什么华南 IOT 工单激增",
            model_fn=model,
            checkpointer=InMemorySaver(),
            cancel_event=event,
            on_trace=on_trace,
        )
    finally:
        loop_module.execute_tool = original

    assert state.status == RunStatus.CANCELLED
    assert len(calls) == 1


def test_hitl_plan_and_resume_survive_checkpointer_restart(tmp_path):
    """服务重启：新建连接/新图实例后，冻结计划仍可读出，且能恢复到同一线程。"""
    db = tmp_path / "checkpoints.sqlite"

    def open_saver():
        return SqliteSaver(sqlite3.connect(str(db), check_same_thread=False))

    def fake_execute(name, arguments, *, context=None):
        if name == "create_ticket_draft":
            return {"ok": True, "plan": PLAN, "draft_id": "draft-1", "traceId": "t-draft"}
        return {"ok": True, "hits": [], "traceId": "t-search"}

    original = loop_module.execute_tool
    loop_module.execute_tool = fake_execute
    thread_id = thread_id_for("conv-restart", 1)
    config = {"configurable": {"thread_id": thread_id, "model_fn": diagnose_model()}}
    payload = {
        "session_id": "conv-restart", "trace_id": "t", "turn_id": 1,
        "user_text": "为什么华南 IOT 工单激增", "current_scope": {}, "trace": [],
    }
    try:
        interrupted = build_agentic_graph(open_saver()).invoke(payload, config)
        assert interrupted.get("__interrupt__")

        # 模拟进程重启：旧连接丢弃，用同一数据库文件新建 saver 与图
        restarted = open_saver()
        plan = load_thread_plan(thread_id, saver=restarted)
        assert plan is not None and plan.digest == "demo-digest"

        resumed = build_agentic_graph(restarted).invoke(Command(resume={"approved": True}), config)
    finally:
        loop_module.execute_tool = original

    assert resumed["status"] == RunStatus.DONE.value
    assert "已批准" in resumed["answer"]["narrative"]


def diagnose_model():
    def model(messages, **kwargs):
        if "任务路由器" in messages[0]["content"]:
            return resp(text=router_payload("diagnose"))
        return diagnose_script(messages, **kwargs)

    return model
