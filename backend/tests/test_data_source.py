"""B3-5 full 模式数据源开关测试：项目一读取与失败降级。"""

from __future__ import annotations

import pytest

from app.config import settings
from app.integrations import project_one
from app.security.auth import set_project_one_token
from app.services import data_source


def test_empty_token_does_not_send_invalid_header(monkeypatch):
    """空 token 不发送非法头；项目一 Sa-Token 使用裸 token，不加 Bearer 前缀。"""
    monkeypatch.setattr(settings, "project_one_read_token", "")
    with project_one._client() as client:
        assert "Authorization" not in client.headers
        assert client.headers["X-Request-Id"]
    monkeypatch.setattr(settings, "project_one_read_token", "tk")
    with project_one._client() as client:
        assert client.headers["Authorization"] == "tk"


def test_project_one_health_uses_actuator(monkeypatch):
    """项目一健康端点为 /actuator/health，不是 /api/v1/health。"""
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"status": "UP"}

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, path):
            calls.append(path)
            return FakeResponse()

    monkeypatch.setattr(project_one, "_client", lambda token=None: FakeClient())
    result = project_one.health()
    assert calls == ["/actuator/health"]
    assert result["ok"] is True


def test_project_one_metric_value_extraction():
    assert project_one._metric_value([{"value": 2}, {"value": 4}]) == 3.0
    assert project_one._metric_value([{"label": "x"}]) == 0.0


def test_project_one_kpis_uses_query_adapter(monkeypatch):
    monkeypatch.setattr(
        project_one, "query_metric",
        lambda metric_id, start, end, **kwargs: [{"value": 5.0}],
    )
    kpis = project_one.kpis()
    assert len(kpis) == 4
    assert all(item["value"] == 5.0 for item in kpis)


def test_project_one_ticket_detail_uses_id_endpoint(monkeypatch):
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {"id": 9, "status": "CLOSED"}}

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, path):
            calls.append(path)
            return FakeResponse()

    monkeypatch.setattr(project_one, "_client", lambda token=None: FakeClient())
    result = project_one.ticket("9")
    assert result == {"id": 9, "status": "CLOSED"}
    assert calls == ["/api/v1/tickets/9"]


def test_project_one_ticket_rejects_non_numeric_id():
    with pytest.raises(ValueError, match="invalid project one ticket id"):
        project_one.ticket("../admin")


def test_project_one_login_parses_user(monkeypatch):
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {
                "token": "p1-token",
                "userId": 1,
                "displayName": "运营管理员",
                "enterpriseId": None,
                "roles": ["OPS_ADMIN"],
            }}

    class FakeClient:
        def __init__(self, **kwargs):
            self.headers = kwargs.get("headers", {})

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def post(self, path, json):
            calls.append((path, json))
            return FakeResponse()

    monkeypatch.setattr(project_one.httpx, "Client", FakeClient)
    result = project_one.login("ops_admin", "demo-only")
    assert result["userId"] == 1
    assert calls == [(
        "/api/v1/auth/login",
        {"username": "ops_admin", "password": "demo-only"},
    )]


def test_project_one_kpi_rows_degrades_per_metric(monkeypatch):
    def fake_query(metric_id, *args, **kwargs):
        if metric_id in {"ticket_sla_breach_rate", "ticket_satisfaction_avg"}:
            raise RuntimeError("metric missing")
        return [{"value": 4.0}]

    monkeypatch.setattr(project_one, "query_metric", fake_query)
    rows, failed = project_one.kpi_rows()
    assert {row["metric_id"] for row in rows} == {"sales_order_count", "ticket_count"}
    assert failed == ["ticket_sla_breach_rate", "ticket_satisfaction_avg"]


def test_project_one_metric_value_reads_named_aggregate():
    assert project_one._metric_value([{"order_count": 7}]) == 7.0
    assert project_one._metric_value([{"ticket_sla_breach_rate": 0.25}]) == 0.25
    assert project_one._metric_value([{"1": 1, "order_count": 7}]) == 7.0


def test_service_reader_credentials_login_once_and_cache(monkeypatch):
    project_one._clear_service_tokens()
    monkeypatch.setattr(settings, "project_one_agent_reader_username", "svc_agent_reader")
    monkeypatch.setattr(settings, "project_one_agent_reader_password", "demo-only")
    calls = []
    monkeypatch.setattr(
        project_one,
        "login",
        lambda username, password: (calls.append((username, password)) or {"token": "svc-read"}),
    )
    try:
        with project_one._client() as client:
            assert client.headers["Authorization"] == "svc-read"
        with project_one._client() as client:
            assert client.headers["Authorization"] == "svc-read"
        assert calls == [("svc_agent_reader", "demo-only")]
    finally:
        project_one._clear_service_tokens()


def test_service_writer_credentials_used_for_write_client(monkeypatch):
    project_one._clear_service_tokens()
    monkeypatch.setattr(settings, "project_one_agent_writer_username", "svc_agent_writer")
    monkeypatch.setattr(settings, "project_one_agent_writer_password", "demo-only")
    monkeypatch.setattr(
        project_one,
        "login",
        lambda username, password: {"token": f"svc-{username}"},
    )
    try:
        with project_one._client(service="write") as client:
            assert client.headers["Authorization"] == "svc-svc_agent_writer"
    finally:
        project_one._clear_service_tokens()


def test_session_token_overrides_service_token():
    set_project_one_token("project-one-user-token")
    try:
        with project_one._client("configured-write-token") as client:
            assert client.headers["Authorization"] == "project-one-user-token"
    finally:
        set_project_one_token(None)
    with project_one._client("configured-write-token") as client:
        assert client.headers["Authorization"] == "configured-write-token"


def test_data_source_full_mode_does_not_fall_back_to_snapshot(monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(project_one, "kpi_rows", lambda: (_ for _ in ()).throw(ConnectionError("down")))
    with pytest.raises(ConnectionError):
        data_source.kpis()


def test_data_source_degrades_missing_metrics_individually(monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(
        project_one,
        "kpi_rows",
        lambda: (
            [
                {"metric_id": "sales_order_count", "label": "销售订单数", "value": 1.0, "unit": "笔"},
                {"metric_id": "ticket_count", "label": "服务工单量", "value": 2.0, "unit": "单"},
            ],
            ["ticket_sla_breach_rate", "ticket_satisfaction_avg"],
        ),
    )
    data, meta = data_source.kpis()
    assert len(data) == 4
    assert meta["source"] == "project_one"
    assert meta["degraded"] is True
    assert meta["degraded_metrics"] == ["ticket_sla_breach_rate", "ticket_satisfaction_avg"]


def test_data_source_status_reports_degradation(monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(settings, "project_one_read_token", "token")
    monkeypatch.setattr(project_one, "health", lambda: (_ for _ in ()).throw(ConnectionError("down")))
    status = data_source.status()
    assert status["configured"] == "project_one"
    assert status["effective"] == "snapshot"
    assert status["degraded"] is True
