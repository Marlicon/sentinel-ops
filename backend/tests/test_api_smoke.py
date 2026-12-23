"""批次 3 API 冒烟：路径契约、草获批单、治理读数与 Harness。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_status_endpoints(client: TestClient):
    for path in (
        "/api/v1/llm/status",
        "/api/v1/dashboard/source",
        "/api/v1/knowledge/status",
        "/api/v1/harness/hooks",
        "/api/v1/harness/adversarial",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "data" in response.json()


def test_draft_approve_effectiveness_via_api(client: TestClient, anomaly_case_ids):
    draft_response = client.post("/api/v1/actions/drafts", json={
        "case_id": anomaly_case_ids["FIRMWARE_ONBOARDING"], "idempotency_key": "api-smoke",
    })
    assert draft_response.status_code == 200, draft_response.text
    draft = draft_response.json()["data"]
    assert draft["status"] == "PENDING_APPROVAL"

    approve_response = client.post(
        f"/api/v1/actions/{draft['ticket_id']}/approve",
        json={"plan_digest": draft["plan_digest"], "actor": "smoke"},
    )
    assert approve_response.status_code == 200, approve_response.text
    assert approve_response.json()["data"]["status"] == "SUBMITTED"

    board = client.get("/api/v1/governance/rectification/board").json()["data"]
    assert board["stats"]["submitted"] == 1
    effect = client.get(f"/api/v1/governance/rectification/{draft['ticket_id']}/effectiveness")
    assert effect.status_code == 200
    assert effect.json()["data"]["found"] is True


def test_mcp_endpoint_is_mounted(client: TestClient):
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/mcp" in paths


def test_task_endpoint_fails_explicitly_without_model_key(client: TestClient):
    response = client.post("/api/v1/tasks", json={"text": "查一下华南工单数有多少"})
    assert response.status_code == 503
    assert response.json()["error"]["reason"] == "LLM_NOT_CONFIGURED"


def test_task_stream_emits_trace_and_completion(client: TestClient, monkeypatch):
    """SSE 契约用脚本化 run_task 验证；真实无模型调用已在上一测试覆盖。"""
    from app.api import tasks as tasks_api
    from app.domain.agent import AgentState, RunStatus, TaskAnswer, TaskType, TraceEvent

    def fake_run_task(text, session_id=None, *, on_trace=None, **kwargs):
        if on_trace is not None:
            on_trace(TraceEvent(seq=1, node="router", layer="路由", summary="分类 query"))
        return AgentState(
            session_id=session_id or "s-stream-smoke",
            trace_id="t-stream-smoke",
            user_text=text,
            status=RunStatus.DONE,
            task_type=TaskType.QUERY,
            answer=TaskAnswer(task_type=TaskType.QUERY, headline="查询完成", narrative="查询完成"),
        )

    monkeypatch.setattr(tasks_api, "run_task", fake_run_task)
    response = client.post(
        "/api/v1/tasks/stream",
        json={"text": "查一下华南工单数有多少"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "event: step" in response.text
    assert "event: done" in response.text
    assert response.text.index("event: step") < response.text.index("event: done")
