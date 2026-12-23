"""会话 API 单测（批次 1）：会话落库与恢复、多轮上下文注入、HITL 恢复。

run_task / resume_agentic_task 用假实现注入，避免依赖真实模型密钥；
会话存储指向 tmp_path，不污染 data/ 下的运行产物。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.agent import agentic_graph
from app.agent.cancellation import registry
from app.agent.context_builder import merge_scope
from app.agent.conversation import ConversationStore
from app.agent.run_state import run_state_store
from app.api import chat as chat_api
from app.domain.agent import AgentState, FrozenPlan, RunStatus, TaskAnswer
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


def make_state(
    session_id: str,
    turn: int,
    text: str,
    *,
    status: RunStatus = RunStatus.DONE,
    plan: FrozenPlan | None = None,
) -> AgentState:
    return AgentState(
        session_id=session_id,
        trace_id=f"trace-{turn}",
        turn_id=turn,
        user_text=text,
        status=status,
        task_type=TaskType.DIAGNOSE,
        answer=TaskAnswer(
            task_type=TaskType.DIAGNOSE,
            headline="已定位根因",
            narrative="根因：固件版本缺陷",
            citations=["sop#SOP-IOT"],
            frozen_plan=plan,
        ),
    )


@pytest.fixture
def chat_store(tmp_path):
    store = ConversationStore(tmp_path / "conversations.sqlite")
    chat_api.set_store(store)
    yield store
    chat_api.set_store(None)
    store.close()


@pytest.fixture
def captured(monkeypatch):
    """替换 run_task，记录每次调用的入参。"""
    calls: list[dict] = []

    def fake_run_task(
        text,
        session_id,
        *,
        on_trace=None,
        history=None,
        turn=None,
        thread_id=None,
        prior_state=None,
        cancel_event=None,
        on_delta=None,
        scope_update=None,
    ):
        calls.append({
            "text": text,
            "session_id": session_id,
            "history": history,
            "turn": turn,
            "thread_id": thread_id,
            "on_trace": on_trace,
            "prior_state": prior_state,
            "cancel_event": cancel_event,
            "scope_update": scope_update,
        })
        state = make_state(session_id, turn or 0, text)
        state.current_scope = merge_scope(
            prior_state.current_scope if prior_state else {},
            scope_update,
        )
        run_state_store.save(state)
        if on_trace is not None:
            on_trace({
                "node": "router",
                "layer": "路由",
                "summary": "查询任务",
                "detail": {"task_type": "query"},
            })
            on_trace(SimpleNamespace(node="agent", layer="工具", summary="search_knowledge → ok", detail={}))
        if on_delta is not None:
            on_delta("实时增量")
        return state

    monkeypatch.setattr(chat_api, "run_task", fake_run_task)
    return calls


def test_send_message_persists_conversation_and_artifacts(client: TestClient, chat_store, captured):
    response = client.post("/api/v1/chat/messages", json={"text": "查一下华南工单数"})

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    conversation_id = data["conversation_id"]
    assert data["message"]["role"] == "assistant"
    assert data["message"]["status"] == "done"
    assert data["awaiting_approval"] is False
    # 首轮没有历史可注入
    assert captured[0]["history"] == []

    restored = client.get(f"/api/v1/chat/conversations/{conversation_id}").json()["data"]
    assert [m["role"] for m in restored["messages"]] == ["user", "assistant"]
    assert any(a["type"] == "evidence" for a in restored["artifacts"])


def test_second_turn_injects_prior_history(client: TestClient, chat_store, captured):
    first = client.post("/api/v1/chat/messages", json={"text": "为什么华南工单激增"}).json()["data"]
    conversation_id = first["conversation_id"]

    client.post(
        "/api/v1/chat/messages",
        json={"text": "那华东呢", "conversation_id": conversation_id},
    )

    history = captured[1]["history"]
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[0]["content"] == "为什么华南工单激增"
    # 本轮问题不能重复出现在历史里
    assert all(m["content"] != "那华东呢" for m in history)
    assert captured[1]["turn"] == 2
    assert captured[1]["thread_id"] == f"{conversation_id}-turn2"


def test_five_turn_conversation_preserves_scope_and_contract_version(
    client: TestClient, chat_store, monkeypatch
):
    calls: list[dict] = []

    def fake_run_task(
        text,
        session_id,
        *,
        on_trace=None,
        history=None,
        turn=None,
        thread_id=None,
        prior_state=None,
        cancel_event=None,
        scope_update=None,
    ):
        calls.append({
            "text": text,
            "history": history or [],
            "turn": turn,
            "thread_id": thread_id,
            "prior_state": prior_state,
            "scope_update": scope_update,
        })
        state = make_state(session_id, turn or 0, text)
        state.current_scope = merge_scope(
            prior_state.current_scope if prior_state else {},
            scope_update,
        )
        if text == "解释适用 SLA 条款":
            state.answer.narrative = "合同 CT-00001 V1.1 第 2 条规定月可用性。"
            state.answer.contract_citations = [
                {
                    "contract_no": "CT-00001",
                    "version": "V1.1",
                    "clause_no": "2",
                    "text": "月可用性不低于 99.9%",
                }
            ]
        run_state_store.save(state)
        return state

    monkeypatch.setattr(chat_api, "run_task", fake_run_task)
    conversation_id = None
    turns = [
        ("查本月工单数", "CT-00001", "2026-03-01"),
        ("解释适用 SLA 条款", None, None),
        ("改按工作日口径统计", None, None),
        ("换到 CT-00002 客户", "CT-00002", "2026-04-01"),
        ("生成本月服务报告", None, None),
    ]

    for text, contract_no, business_date in turns:
        payload = {"text": text, "conversation_id": conversation_id}
        if contract_no is not None:
            payload["contract_no"] = contract_no
        if business_date is not None:
            payload["business_date"] = business_date
        result = client.post("/api/v1/chat/messages", json=payload)
        assert result.status_code == 200, result.text
        conversation_id = result.json()["data"]["conversation_id"]

    assert [call["turn"] for call in calls] == [1, 2, 3, 4, 5]
    assert calls[2]["prior_state"].answer.contract_citations[0]["version"] == "V1.1"
    assert any("V1.1 第 2 条" in item["content"] for item in calls[4]["history"])
    assert calls[3]["scope_update"] == {
        "contract_no": "CT-00002",
        "business_date": "2026-04-01",
    }
    assert calls[4]["prior_state"].current_scope == {
        "contract_no": "CT-00002",
        "business_date": "2026-04-01",
    }
    persisted = client.get(
        f"/api/v1/chat/conversations/{conversation_id}"
    ).json()["data"]
    assert len(persisted["messages"]) == 10
    assert persisted["current_scope"] == {
        "contract_no": "CT-00002",
        "business_date": "2026-04-01",
    }
    assert persisted["messages"][3]["meta"]["contract_citations"][0]["version"] == "V1.1"


def test_contract_selection_and_explicit_clear_are_forwarded(client: TestClient, captured):
    first = client.post(
        "/api/v1/chat/messages",
        json={
            "text": "查看这份合同",
            "contract_no": "CT-00001",
            "business_date": "2026-03-01",
        },
    )
    assert first.status_code == 200, first.text
    conversation_id = first.json()["data"]["conversation_id"]
    assert captured[0]["scope_update"] == {
        "contract_no": "CT-00001",
        "business_date": "2026-03-01",
    }
    persisted = client.get(
        f"/api/v1/chat/conversations/{conversation_id}"
    ).json()["data"]
    assert persisted["current_scope"] == {
        "contract_no": "CT-00001",
        "business_date": "2026-03-01",
    }

    cleared = client.post(
        "/api/v1/chat/messages",
        json={
            "text": "清除合同选择",
            "conversation_id": conversation_id,
            "contract_no": None,
            "business_date": None,
        },
    )
    assert cleared.status_code == 200, cleared.text
    assert captured[1]["scope_update"] == {
        "contract_no": None,
        "business_date": None,
    }
    persisted = client.get(
        f"/api/v1/chat/conversations/{conversation_id}"
    ).json()["data"]
    assert persisted["current_scope"] == {}


def test_contract_citations_are_included_in_message_metadata(client: TestClient, chat_store, captured):
    conversation_id = client.post(
        "/api/v1/chat/conversations", json={}
    ).json()["data"]["conversation_id"]
    state = make_state(conversation_id, 1, "合同查询")
    state.answer.contract_citations = [
        {"contract_no": "CT-00001", "version": "V1", "clause_no": "3.2"}
    ]
    state.answer.contract_ticket_refs = [{"ticket_id": "TK-1", "sla_state": "BREACHED"}]
    meta = chat_api._message_meta(state, thread_id=f"{conversation_id}-turn1", turn=1)

    assert meta["contract_citations"] == state.answer.contract_citations
    assert meta["contract_ticket_refs"] == state.answer.contract_ticket_refs


def test_resume_without_pending_approval_returns_409(client: TestClient, chat_store, captured):
    conversation_id = client.post(
        "/api/v1/chat/messages", json={"text": "查一下华南工单数"}
    ).json()["data"]["conversation_id"]

    response = client.post(
        f"/api/v1/chat/conversations/{conversation_id}/resume",
        json={"approved": True},
    )

    assert response.status_code == 409
    assert response.json()["error"]["reason"] == "NO_PENDING_APPROVAL"


def test_resume_continues_interrupted_turn(client: TestClient, chat_store, monkeypatch):
    def fake_run_task(
        text,
        session_id,
        *,
        on_trace=None,
        history=None,
        turn=None,
        thread_id=None,
        prior_state=None,
        cancel_event=None,
    ):
        state = make_state(
            session_id, turn or 0, text, status=RunStatus.AWAITING_APPROVAL, plan=PLAN
        )
        run_state_store.save(state)
        return state

    resumed_calls: list[dict] = []

    def fake_resume(session_id, decision, *, thread_id, turn_id=0, user_text="", **kwargs):
        resumed_calls.append({"session_id": session_id, "decision": decision, "thread_id": thread_id})
        state = make_state(session_id, turn_id, user_text)
        state.answer.narrative = "根因：固件版本缺陷\n\n人工审批：已批准"
        run_state_store.save(state)
        return state

    tickets: list[dict] = []

    def fake_ticket(plan_digest, *, approved, actor, note):
        tickets.append({"digest": plan_digest, "approved": approved, "actor": actor, "note": note})
        return {"ticket_id": "RECT-1", "status": "SUBMITTED", "duplicate": False}

    monkeypatch.setattr(chat_api, "run_task", fake_run_task)
    monkeypatch.setattr(agentic_graph, "resume_agentic_task", fake_resume)
    # 计划从持久化检查点读取：单测用固定计划替代真实 checkpoint 查询
    monkeypatch.setattr(agentic_graph, "load_thread_plan", lambda thread_id: PLAN)
    monkeypatch.setattr(chat_api, "_resolve_ticket", fake_ticket)

    sent = client.post("/api/v1/chat/messages", json={"text": "为什么华南工单激增"}).json()["data"]
    conversation_id = sent["conversation_id"]
    assert sent["awaiting_approval"] is True
    assert sent["message"]["status"] == "awaiting_approval"

    response = client.post(
        f"/api/v1/chat/conversations/{conversation_id}/resume",
        json={"approved": True, "note": "同意", "actor": "tester"},
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["approved"] is True
    assert data["message"]["status"] == "done"
    # 恢复必须回到同一线程，而不是另起一次执行
    assert resumed_calls[0]["thread_id"] == f"{conversation_id}-turn1"
    assert resumed_calls[0]["decision"]["approved"] is True
    # 台账先落，且用的是检查点里的计划 digest
    assert tickets == [{"digest": "demo-digest", "approved": True, "actor": "tester", "note": "同意"}]

    restored = client.get(f"/api/v1/chat/conversations/{conversation_id}").json()["data"]
    assert len(restored["messages"]) == 2
    assert restored["messages"][-1]["status"] == "done"

    # 重复批准：消息已不在待批准状态，第二次必须被拒，不会二次落台账
    again = client.post(
        f"/api/v1/chat/conversations/{conversation_id}/resume",
        json={"approved": True},
    )
    assert again.status_code == 409
    assert again.json()["error"]["reason"] == "NO_PENDING_APPROVAL"
    assert len(tickets) == 1


def test_stream_emits_message_step_and_done(client: TestClient, chat_store, captured):
    response = client.post("/api/v1/chat/messages/stream", json={"text": "查一下华南工单数"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    body = response.text
    assert "event: message" in body
    assert "event: step" in body
    assert "event: route" in body
    assert "event: tool" in body
    assert "event: delta" in body
    assert "event: done" in body
    assert body.index("event: message") < body.index("event: step") < body.index("event: done")

    frames = [frame for frame in body.split("\n\n") if frame.strip()]
    payloads = []
    for frame in frames:
        event_name = next(line[7:] for line in frame.splitlines() if line.startswith("event: "))
        data = next(line[6:] for line in frame.splitlines() if line.startswith("data: "))
        payloads.append((event_name, json.loads(data)))
    message_id = next(payload["message_id"] for name, payload in payloads if name == "message")
    sequenced = [payload for _, payload in payloads if "seq" in payload]
    assert [payload["seq"] for payload in sequenced] == list(range(1, len(sequenced) + 1))
    assert all(payload["message_id"] == message_id for payload in sequenced)
    step = next(payload for name, payload in payloads if name == "step")
    assert step["node"] == "router"
    assert step["detail"] == {"task_type": "query"}

    conversation_id = payloads[0][1]["conversation_id"]
    recovered = client.get(
        f"/api/v1/chat/conversations/{conversation_id}/events",
        params={"message_id": message_id, "after_seq": 0},
    ).json()["data"]
    assert recovered["terminal"] is True
    assert [event["event"] for event in recovered["events"]][-1] == "done"


def test_replay_marks_orphaned_running_message_cancelled(client: TestClient, chat_store):
    conversation_id = chat_store.create_conversation("测试")["conversation_id"]
    message = chat_store.append_message(conversation_id, "assistant", "", status="running")

    recovered = client.get(
        f"/api/v1/chat/conversations/{conversation_id}/events",
        params={"message_id": message["message_id"], "after_seq": 0},
    ).json()["data"]

    assert recovered["terminal"] is True
    assert recovered["message"]["status"] == "cancelled"
    assert [event["event"] for event in recovered["events"]] == ["cancelled", "done"]


def test_edit_latest_turn_replaces_messages_without_losing_older_history(
    client: TestClient, chat_store, captured
):
    first = client.post(
        "/api/v1/chat/messages", json={"text": "按自然日统计"}
    ).json()["data"]
    conversation_id = first["conversation_id"]
    user_message_id = chat_store.list_messages(conversation_id)[0]["message_id"]
    assistant_message_id = first["message"]["message_id"]

    response = client.post(
        "/api/v1/chat/messages/stream",
        json={
            "text": "改按工作日统计",
            "conversation_id": conversation_id,
            "edit_message_id": user_message_id,
        },
    )

    assert response.status_code == 200
    messages = chat_store.list_messages(conversation_id)
    assert len(messages) == 2
    assert messages[0]["message_id"] == user_message_id
    assert messages[0]["content"] == "改按工作日统计"
    assert messages[1]["message_id"] == assistant_message_id
    assert messages[1]["status"] == "done"
    assert captured[1]["history"] == []
    assert captured[1]["turn"] == 2
    assert chat_store.list_artifacts(conversation_id)[0]["message_id"] == assistant_message_id


def test_edit_rejects_non_latest_user_message(client: TestClient, chat_store, captured):
    first = client.post(
        "/api/v1/chat/messages", json={"text": "第一轮"}
    ).json()["data"]
    conversation_id = first["conversation_id"]
    old_user_id = chat_store.list_messages(conversation_id)[0]["message_id"]
    client.post(
        "/api/v1/chat/messages",
        json={"text": "第二轮", "conversation_id": conversation_id},
    )

    response = client.post(
        "/api/v1/chat/messages/stream",
        json={
            "text": "尝试修改第一轮",
            "conversation_id": conversation_id,
            "edit_message_id": old_user_id,
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["reason"] == "MESSAGE_NOT_EDITABLE"


def test_unknown_conversation_returns_404(client: TestClient, chat_store):
    response = client.post(
        "/api/v1/chat/messages",
        json={"text": "查一下", "conversation_id": "conv-not-exist"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "CONVERSATION_NOT_FOUND"


def test_prior_state_is_persisted_and_reloaded(client: TestClient, chat_store, captured):
    """服务重启后 scope 仍可延续：状态进 SQLite，下一轮以 prior_state 注入。"""
    first = client.post("/api/v1/chat/messages", json={"text": "看一下华南工单"}).json()["data"]
    conversation_id = first["conversation_id"]

    saved = run_state_store.get_snapshot(conversation_id)
    assert saved is not None
    assert saved["session_id"] == conversation_id

    client.post(
        "/api/v1/chat/messages",
        json={"text": "那华东呢", "conversation_id": conversation_id},
    )

    prior = captured[1]["prior_state"]
    assert prior is not None
    assert prior.session_id == conversation_id
    assert prior.turn_id == 1


def test_cancel_without_running_turn_returns_409(client: TestClient, chat_store, captured):
    conversation_id = client.post(
        "/api/v1/chat/messages", json={"text": "查一下华南工单数"}
    ).json()["data"]["conversation_id"]

    response = client.post(f"/api/v1/chat/conversations/{conversation_id}/cancel")

    assert response.status_code == 409
    assert response.json()["error"]["reason"] == "NO_RUNNING_TURN"


def test_cancel_signals_registered_run(client: TestClient, chat_store):
    conversation_id = chat_store.create_conversation("测试")["conversation_id"]
    running = chat_store.append_message(conversation_id, "assistant", "", status="running")
    event = registry.register(running["message_id"])

    response = client.post(f"/api/v1/chat/conversations/{conversation_id}/cancel")

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "cancelling"
    assert data["signalled"] is True
    assert event.is_set()
    assert chat_store.get_message(running["message_id"])["status"] == "cancelling"
    registry.release(running["message_id"])


def test_cancel_stale_running_message_falls_back_to_cancelled(client: TestClient, chat_store):
    """重启后残留的 running 消息没有活着的执行：直接落终态，不留在 cancelling。"""
    conversation_id = chat_store.create_conversation("测试")["conversation_id"]
    running = chat_store.append_message(conversation_id, "assistant", "", status="running")

    response = client.post(f"/api/v1/chat/conversations/{conversation_id}/cancel")

    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "cancelled"
    assert chat_store.get_message(running["message_id"])["status"] == "cancelled"


def test_resume_requires_frozen_plan(client: TestClient, chat_store, monkeypatch):
    def fake_run_task(
        text, session_id, *, on_trace=None, history=None, turn=None, thread_id=None,
        prior_state=None, cancel_event=None,
    ):
        # 没有任何冻结计划的中断（例如确定性兜底的行动任务）
        return make_state(session_id, turn or 0, text, status=RunStatus.AWAITING_APPROVAL)

    monkeypatch.setattr(chat_api, "run_task", fake_run_task)
    conversation_id = client.post(
        "/api/v1/chat/messages", json={"text": "给它建个单"}
    ).json()["data"]["conversation_id"]

    response = client.post(f"/api/v1/chat/conversations/{conversation_id}/resume", json={"approved": True})

    assert response.status_code == 409
    assert response.json()["error"]["reason"] == "PLAN_NOT_FOUND"


def _interrupt_then(monkeypatch, decided: bool, responded: list[dict]):
    def fake_run_task(
        text, session_id, *, on_trace=None, history=None, turn=None, thread_id=None,
        prior_state=None, cancel_event=None,
    ):
        return make_state(
            session_id, turn or 0, text, status=RunStatus.AWAITING_APPROVAL, plan=PLAN
        )

    def fake_resume(session_id, decision, *, thread_id, turn_id=0, user_text="", **kwargs):
        responded.append({"decision": decision, "thread_id": thread_id, "turn": turn_id})
        state = make_state(session_id, turn_id, user_text)
        if not decided:
            state.status = RunStatus.REJECTED
            state.answer.narrative = "人工审批：已拒绝，草案作废"
        return state

    monkeypatch.setattr(chat_api, "run_task", fake_run_task)
    monkeypatch.setattr(agentic_graph, "resume_agentic_task", fake_resume)
    monkeypatch.setattr(agentic_graph, "load_thread_plan", lambda thread_id: PLAN)


def test_reject_flows_through_ledger_and_graph(client: TestClient, chat_store, monkeypatch):
    responded: list[dict] = []
    _interrupt_then(monkeypatch, decided=False, responded=responded)
    tickets: list[dict] = []
    monkeypatch.setattr(
        chat_api,
        "_resolve_ticket",
        lambda digest, *, approved, actor, note: tickets.append({"digest": digest, "approved": approved})
        or {"ticket_id": "RECT-1", "status": "REJECTED"},
    )

    conversation_id = client.post(
        "/api/v1/chat/messages", json={"text": "为什么华南工单激增"}
    ).json()["data"]["conversation_id"]

    response = client.post(
        f"/api/v1/chat/conversations/{conversation_id}/resume",
        json={"approved": False, "note": "证据不足"},
    )

    assert response.status_code == 200, response.text
    assert tickets == [{"digest": "demo-digest", "approved": False}]
    assert responded[0]["decision"]["approved"] is False
    assert response.json()["data"]["message"]["status"] == "rejected"


def test_resume_after_store_restart(client: TestClient, chat_store, monkeypatch, tmp_path):
    """会话存储进程重启：换新连接后仍能找回待批准消息并恢复到同一线程。"""
    responded: list[dict] = []
    _interrupt_then(monkeypatch, decided=True, responded=responded)
    monkeypatch.setattr(
        chat_api, "_resolve_ticket", lambda digest, *, approved, actor, note: {"status": "SUBMITTED"}
    )

    conversation_id = client.post(
        "/api/v1/chat/messages", json={"text": "为什么华南工单激增"}
    ).json()["data"]["conversation_id"]

    # 模拟服务重启：关闭原连接，用同一文件重建 store
    chat_store.close()
    reopened = ConversationStore(chat_store.path)
    chat_api.set_store(reopened)

    pending = client.get(f"/api/v1/chat/conversations/{conversation_id}").json()["data"]["messages"]
    assert pending[-1]["status"] == "awaiting_approval"

    response = client.post(
        f"/api/v1/chat/conversations/{conversation_id}/resume", json={"approved": True}
    )

    assert response.status_code == 200, response.text
    assert responded[0]["thread_id"] == f"{conversation_id}-turn1"
    assert responded[0]["turn"] == 1
    reopened.close()


def test_pending_inputs_are_included_in_message_metadata(client: TestClient, chat_store):
    conversation_id = client.post(
        "/api/v1/chat/conversations", json={}
    ).json()["data"]["conversation_id"]
    state = make_state(conversation_id, 1, "解释所选合同的月度可用性和赔付条款")
    state.answer.pending_inputs = [
        {
            "name": "business_date",
            "label": "业务日期",
            "options": ["2026-01-02", "2026-06-01"],
            "validity": {"from": "2025-08-05", "to": "2026-08-05"},
            "contract_no": "CT-00011",
        }
    ]
    state.answer.pending_questions = ["请选择业务日期"]

    meta = chat_api._message_meta(state, thread_id=f"{conversation_id}-turn1", turn=1)

    assert meta["pending_inputs"] == state.answer.pending_inputs
    assert meta["pending_questions"] == ["请选择业务日期"]
