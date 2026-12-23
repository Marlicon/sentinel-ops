"""驾驶舱 API 契约测试（B1-5）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_kpis_contract() -> None:
    resp = client.get("/api/v1/dashboard/kpis")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"data", "trace_id", "error"}
    assert body["error"] is None
    kpis = body["data"]
    assert len(kpis) == 4
    assert {k["metric_id"] for k in kpis} == {
        "sales_order_count", "ticket_count", "ticket_sla_breach_rate", "ticket_satisfaction_avg",
    }
    satisfaction = next(k for k in kpis if k["metric_id"] == "ticket_satisfaction_avg")
    # v2 数据含满意度下滑注入，当前窗口均分可能低于 3；评分值域仍是 1–5。
    assert 1.0 <= satisfaction["value"] <= 5.0


def test_trend_contract() -> None:
    resp = client.get("/api/v1/dashboard/trend", params={"metric_id": "ticket_count", "days": 30})
    assert resp.status_code == 200
    points = resp.json()["data"]
    assert len(points) == 30
    assert set(points[0]) == {"date", "value"}


def test_anomalies_contract() -> None:
    resp = client.get("/api/v1/dashboard/anomalies", params={"limit": 5})
    assert resp.status_code == 200
    items = resp.json()["data"]
    assert len(items) == 5
    assert {"case_id", "metric_id", "symptom_text", "scope"} <= set(items[0])
    # 运行态接口不得返回评测标注：根因结论只能由诊断链路产出。
    assert not {"root_cause_family", "difficulty_tier", "ground_truth"} & set(items[0])


def test_heatmap_contract() -> None:
    resp = client.get("/api/v1/dashboard/heatmap")
    assert resp.status_code == 200
    items = resp.json()["data"]
    assert items and {"region", "value"} <= set(items[0])


def test_subscriptions_contract(tmp_path, monkeypatch) -> None:
    from app.actions import store

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "subs.db")
    rule = store.create_subscription({"region": "华南"}, ["dashboard"], fatigue_limit=2)
    resp = client.get("/api/v1/dashboard/subscriptions")
    assert resp.status_code == 200
    items = resp.json()["data"]
    assert len(items) == 1
    assert {"id", "name", "enabled"} <= set(items[0])
    assert items[0]["id"] == rule["rule_id"]
    assert items[0]["enabled"] is True


@pytest.mark.parametrize("path", ["/kpis", "/anomalies", "/heatmap", "/subscriptions"])
def test_trace_header(path: str) -> None:
    resp = client.get(f"/api/v1/dashboard{path}")
    assert resp.headers.get("X-Trace-Id")
