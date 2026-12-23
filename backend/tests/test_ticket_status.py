"""工单状态工具：full 模式读项目一，lite 模式读本地台账。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.actions import store
from app.config import settings
from app.domain.agent import FrozenPlan
from app.services import data_source
from app.tools.actions import TicketStatusArgs, get_ticket_status


@pytest.fixture
def local_ticket(tmp_path, monkeypatch) -> str:
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "actions.db")
    plan = FrozenPlan(
        case_id="CASE-1",
        root_cause_label="固件版本回滚",
        owner_role="service-ops",
        sop_ref="SOP-FIRMWARE-ROLLBACK",
        actions=["回滚固件"],
        evidence_refs=["EVD-1"],
        impact={"region": "华南", "priority": "HIGH"},
        digest="digest-ticket-status",
    )
    draft = store.create_draft(plan, case_id="CASE-1", idempotency_key="ticket-status-key")
    store.approve(
        draft["ticket_id"],
        plan_digest="digest-ticket-status",
        actor="manager",
        note="批准",
        submit_fn=lambda item: "P1-9",
    )
    return draft["ticket_id"]


def _business_ticket() -> dict:
    return {
        "id": 9,
        "ticketNo": "TK-P1-9",
        "status": "RESOLVED",
        "priority": "HIGH",
        "slaDeadline": (datetime.now() + timedelta(hours=2)).isoformat(timespec="seconds"),
        "resolvedAt": datetime.now().isoformat(timespec="seconds"),
        "updatedAt": datetime.now().isoformat(timespec="seconds"),
        "satisfied": True,
        "satisfactionScore": 5,
    }


def test_full_mode_reads_authoritative_status_from_project_one(local_ticket, monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(
        data_source,
        "ticket_detail",
        lambda ticket_id: (_business_ticket(), {"source": "project_one", "degraded": False}),
    )
    result = get_ticket_status(TicketStatusArgs(ticket_id=local_ticket))
    assert result["found"] is True
    assert result["status"] == "RESOLVED"
    assert result["source"] == "project_one"
    assert result["satisfaction"] == 5
    assert result["local_status"] == "SUBMITTED"
    assert result["sla"]["breached"] is False


def test_full_mode_direct_external_ticket_id(local_ticket, monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(
        data_source,
        "ticket_detail",
        lambda ticket_id: (_business_ticket(), {"source": "project_one", "degraded": False}),
    )
    result = get_ticket_status(TicketStatusArgs(ticket_id="999"))
    assert result["found"] is True
    assert result["source"] == "project_one"
    assert result["local_status"] is None


def test_full_mode_degrades_to_local_with_explicit_source(local_ticket, monkeypatch):
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(
        data_source,
        "ticket_detail",
        lambda ticket_id: (None, {"source": "project_one", "degraded": True, "reason": "ConnectError"}),
    )
    result = get_ticket_status(TicketStatusArgs(ticket_id=local_ticket))
    assert result["status"] == "SUBMITTED"
    assert result["source"] == "project_one"
    assert result["degraded"] is True
    assert "业务状态可能过期" in result["degrade_reason"]


def test_lite_mode_keeps_local_status(local_ticket, monkeypatch):
    monkeypatch.setattr(settings, "data_source", "snapshot")
    monkeypatch.setattr(
        data_source,
        "ticket_detail",
        lambda ticket_id: pytest.fail("lite 模式不应调用项目一"),
    )
    result = get_ticket_status(TicketStatusArgs(ticket_id=local_ticket))
    assert result["status"] == "SUBMITTED"
    assert result["source"] == "local"
