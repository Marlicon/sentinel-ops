"""骨架期测试：应用可创建、健康检查返回统一结构、traceId 可透传。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app

client = TestClient(create_app())


def test_health_returns_ok() -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["error"] is None
    assert body["data"]["status"] == "ok"
    assert body["data"]["mode"] in {"lite", "full"}


def test_health_exposes_llm_configured_flag() -> None:
    body = client.get("/api/v1/health").json()
    assert isinstance(body["data"]["llm_configured"], bool)


def test_trace_id_is_returned_in_header_and_body() -> None:
    response = client.get("/api/v1/health")
    header_trace = response.headers.get("X-Trace-Id")
    assert header_trace
    assert response.json()["trace_id"] == header_trace


def test_request_id_header_is_reused_as_trace_id() -> None:
    response = client.get("/api/v1/health", headers={"X-Request-Id": "trace-from-client"})
    assert response.headers["X-Trace-Id"] == "trace-from-client"
    assert response.json()["trace_id"] == "trace-from-client"
