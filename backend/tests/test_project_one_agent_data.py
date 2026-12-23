"""P1-1：full 模式的运行态异常、指标查询与 SQL 兜底边界。"""

from __future__ import annotations

import pytest

from app.common.anomalies import runtime_events
from app.config import settings
from app.integrations import project_one
from app.tools.metrics import QueryMetricArgs, query_metric
from app.tools.sql import ReadonlySqlArgs, run_sql_readonly


def test_runtime_events_read_from_project_one(monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(
        project_one,
        "runtime_anomalies",
        lambda: [{
            "case_id": "CASE-P1",
            "metric_id": "ticket_count",
            "ground_truth": {"root_cause_family": "SLA_BREACH"},
            "leakage_group": "SLA_BREACH",
        }],
    )
    events = runtime_events()
    assert events == [{"case_id": "CASE-P1", "metric_id": "ticket_count"}]


def test_metric_query_reads_project_one_in_full_mode(monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    calls = []

    def fake_query(metric_id, start, end, group_by=None, filters=None, limit=1000):
        calls.append((metric_id, tuple(group_by or []), tuple(filters or [])))
        if group_by:
            return [
                {"region": "华东", "total": 7.0},
                {"region": "华南", "total": 3.0},
            ]
        return [{"1": 1, "total": 10.0}]

    monkeypatch.setattr(project_one, "query_metric", fake_query)
    summary = query_metric(QueryMetricArgs(metric_id="ticket_count", group_by=["region"], limit=5))
    assert summary.total == 10.0
    assert summary.slices[0] == {"key": "华东", "value": 7.0, "share": 0.7}
    assert summary.stats["data_source"] == "project_one"
    assert calls[0][1] == ()
    assert calls[1][1] == ("region",)


def test_sql_fallback_is_disabled_in_full_mode(monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    result = run_sql_readonly(ReadonlySqlArgs(sql="SELECT COUNT(*) FROM sales_order", scope_region="华东"))
    assert result["ok"] is False
    assert "full 模式" in result["reason"]


def test_metric_query_fails_when_project_one_is_down(monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(
        project_one, "query_metric",
        lambda *args, **kwargs: (_ for _ in ()).throw(ConnectionError("down")),
    )
    with pytest.raises(ConnectionError):
        query_metric(QueryMetricArgs(metric_id="ticket_count"))
