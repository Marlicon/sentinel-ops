"""B3-3 整改看板与有效性四闸门测试。"""

from __future__ import annotations

import pytest

from app.actions import store
from app.common.anomalies import RUNTIME_PATH, runtime_events
from app.config import settings
from app.domain.agent import FrozenPlan
from app.governance import rectification
from app.governance.rectification import board, effectiveness, experience_candidates
from app.integrations import project_one
from app.services import data_source


@pytest.fixture
def ticket(tmp_path, monkeypatch, anomaly_case_ids):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "actions.db")
    # v2 固定包中并非所有异常都在观察窗后恢复；本测试验证“通过四闸门”的链路，
    # 因此从真实运行态异常里选一条确实恢复且未复发的 case（不写死 v1 编号）。
    case_id = anomaly_case_ids["FIRMWARE_ONBOARDING"]
    for item in runtime_events():
        if str(item.get("case_id", "")).startswith("CASE-4"):
            continue  # 跳过鲁棒集
        recovered, _ = rectification._metric_recovered(item)
        recurring, _ = rectification._recurrence(item)
        if recovered and not recurring:
            case_id = item["case_id"]
            break
    plan = FrozenPlan(
        case_id=case_id,
        root_cause_label="固件版本回滚",
        owner_role="service-ops",
        sop_ref="SOP-FIRMWARE-ROLLBACK",
        actions=["回滚固件版本"],
        evidence_refs=["EVD-1"],
        impact={"region": "华南"},
        digest="rect-digest",
    )
    draft = store.create_draft(plan, case_id=case_id, idempotency_key="rect-key")
    store.approve(
        draft["ticket_id"], plan_digest="rect-digest", actor="manager", note="ok",
        submit_fn=lambda item: "P1-1",
    )
    return draft["ticket_id"]


def test_board_has_sla_and_progress(ticket):
    data = board()
    assert data["stats"]["submitted"] == 1
    item = next(i for i in data["items"] if i["ticket_id"] == ticket)
    assert item["sla"]["due_at"]
    assert "submitted" in item["progress"]
    assert item["status_source"] == "agent_workflow"
    assert item["sla_source"] == "agent_draft"


def test_effectiveness_passes_all_gates_after_valid_review(ticket):
    before = effectiveness(ticket)
    assert before["gates"][0]["passed"] is True  # 指标恢复 + 无复发
    assert before["eligible_for_experience"] is False

    store.record_review(
        ticket, actual_root_cause="固件版本回滚", satisfaction=4.6, closed=True, actor="manager"
    )
    after = effectiveness(ticket)
    assert after["verdict"] == "effective"
    assert after["eligible_for_experience"] is True
    assert all(g["passed"] for g in after["gates"])
    assert experience_candidates()["candidates"][0]["ticket_id"] == ticket


def test_inconsistent_root_cause_blocks_experience(ticket):
    store.record_review(
        ticket, actual_root_cause="客户合同到期", satisfaction=4.8, closed=True
    )
    result = effectiveness(ticket)
    assert result["verdict"] == "ineffective"
    assert "consistency" in result["failure_categories"]
    assert result["eligible_for_experience"] is False


def test_business_confirmation_reads_project_one_in_full_mode(ticket, monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(project_one, "runtime_anomalies", lambda: runtime_events(RUNTIME_PATH))
    monkeypatch.setattr(rectification, "_metric_recovered", lambda case, window_days=7: (True, {}))
    monkeypatch.setattr(
        data_source,
        "ticket_detail",
        lambda ticket_id: (
            {"id": 1, "status": "CLOSED", "satisfactionScore": 5},
            {"source": "project_one", "degraded": False},
        ),
    )
    store.record_review(ticket, actual_root_cause="固件版本回滚", satisfaction=4.6, closed=True, actor="manager")
    result = effectiveness(ticket)
    gate = next(g for g in result["gates"] if g["gate"] == "business_confirmation")
    assert gate["passed"] is True
    assert gate["detail"]["source"] == "project_one"
    assert result["verdict"] == "effective"


def test_business_confirmation_fails_when_project_one_is_down(ticket, monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(project_one, "runtime_anomalies", lambda: runtime_events(RUNTIME_PATH))
    monkeypatch.setattr(rectification, "_metric_recovered", lambda case, window_days=7: (True, {}))
    monkeypatch.setattr(
        data_source,
        "ticket_detail",
        lambda ticket_id: (
            None,
            {"source": "project_one", "degraded": True, "reason": "ConnectError"},
        ),
    )
    store.record_review(ticket, actual_root_cause="固件版本回滚", satisfaction=4.6, closed=True, actor="manager")
    result = effectiveness(ticket)
    gate = next(g for g in result["gates"] if g["gate"] == "business_confirmation")
    assert gate["passed"] is False
    assert gate["detail"]["source"] == "project_one"
    assert gate["detail"]["degraded"] is True
    assert "business_confirmation" in result["failure_categories"]


def test_subscription_crud(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "subs.db")
    rule = store.create_subscription({"region": "华南"}, ["dashboard", "wecom"], fatigue_limit=2)
    assert store.list_subscriptions()[0]["rule_id"] == rule["rule_id"]
    assert store.set_subscription(rule["rule_id"], False)["active"] is False


def test_metric_recovery_reads_project_one_in_full_mode(monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    calls = []

    def fake_query(metric_id, start, end, group_by=None, filters=None, limit=1000):
        calls.append((metric_id, start, end, tuple(group_by or []), tuple(filters or [])))
        return [{"stat_date": start, "total": 10.0}]

    monkeypatch.setattr(project_one, "query_metric", fake_query)
    recovered, detail = rectification._metric_recovered({
        "window_start": "2025-08-01 00:00:00",
        "window_end": "2025-08-03 00:00:00",
        "metric_id": "ticket_count",
        "scope": {"region": "华东"},
    })
    assert recovered is True
    assert detail["source"] == "project_one"
    assert any(item["field"] == "anomaly_case_id" for item in calls[0][4])
