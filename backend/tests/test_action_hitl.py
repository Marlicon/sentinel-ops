"""B3-2 HITL 闭环测试：digest 闸门、幂等、事件回放。"""

from __future__ import annotations

import json

import pytest

from app.actions import store
from app.common.errors import ApiError
from app.domain.agent import FrozenPlan


@pytest.fixture
def action_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "actions.db")
    return store


def _plan(digest: str = "digest-abc") -> FrozenPlan:
    return FrozenPlan(
        case_id="CASE-FIRM-01",
        root_cause_label="固件版本回滚",
        owner_role="service-ops",
        sop_ref="SOP-FIRMWARE-ROLLBACK",
        actions=["回滚固件", "补发通知"],
        evidence_refs=["EVD-1"],
        impact={"region": "华南"},
        digest=digest,
    )


def test_draft_is_pending_and_idempotent(action_db):
    first = action_db.create_draft(_plan(), case_id="CASE-FIRM-01", idempotency_key="k1")
    second = action_db.create_draft(_plan(), case_id="CASE-FIRM-01", idempotency_key="k1")
    assert first["status"] == "PENDING_APPROVAL"
    assert second["duplicate"] is True
    assert second["ticket_id"] == first["ticket_id"]


def test_action_tickets_are_scoped_by_tenant(action_db):
    own = action_db.create_draft(
        _plan(), case_id="CASE-T-1", idempotency_key="same-key", tenant="1"
    )
    other = action_db.create_draft(
        _plan(), case_id="CASE-T-2", idempotency_key="same-key", tenant="2"
    )
    assert other["ticket_id"] != own["ticket_id"]
    assert [item["ticket_id"] for item in action_db.list_tickets(tenant="1")] == [
        own["ticket_id"]
    ]
    assert action_db.get(other["ticket_id"], tenant="1") is None
    assert action_db.get(other["ticket_id"], tenant="2")["tenant"] == "2"


def test_approve_rejects_digest_mismatch(action_db):
    draft = action_db.create_draft(_plan(), case_id="CASE-FIRM-01", idempotency_key="k2")
    with pytest.raises(ApiError) as exc:
        action_db.approve(
            draft["ticket_id"],
            plan_digest="stale-digest",
            actor="operator",
            note="",
            submit_fn=action_db.submit_local,
        )
    assert exc.value.reason == "PLAN_DIGEST_MISMATCH"
    assert action_db.get(draft["ticket_id"])["status"] == "PENDING_APPROVAL"


def test_approval_events_carry_session_and_trace(action_db):
    draft = action_db.create_draft(
        _plan(), case_id="CASE-FIRM-01", session_id="s-trace", idempotency_key="trace-key"
    )
    action_db.approve(
        draft["ticket_id"],
        plan_digest=draft["plan_digest"],
        actor="operator",
        note="ok",
        submit_fn=lambda item: "P1-" + item["ticket_id"],
        trace_id="trace-123",
    )
    submitted = next(
        json.loads(event["detail"])
        for event in action_db.events(draft["ticket_id"])
        if event["action"] == "submitted"
    )
    assert submitted["trace_id"] == "trace-123"
    assert submitted["session_id"] == "s-trace"


def test_approve_submits_once_and_records_events(action_db):
    draft = action_db.create_draft(_plan(), case_id="CASE-FIRM-01", idempotency_key="k3")
    calls: list[str] = []

    def submit(item: dict) -> str:
        calls.append(item["ticket_id"])
        return "P1-123"

    first = action_db.approve(
        draft["ticket_id"], plan_digest="digest-abc", actor="manager", note="确认回滚", submit_fn=submit
    )
    again = action_db.approve(
        draft["ticket_id"], plan_digest="digest-abc", actor="manager", note="重复点击", submit_fn=submit
    )
    assert first["status"] == "SUBMITTED"
    assert first["external_ticket_id"] == "P1-123"
    assert again["duplicate"] is True
    assert len(calls) == 1
    actions = [e["action"] for e in action_db.events(draft["ticket_id"])]
    assert actions == ["draft", "approved", "submitted"]


def test_reject_keeps_audit_trail(action_db):
    draft = action_db.create_draft(_plan(), case_id="CASE-FIRM-01", idempotency_key="k4")
    result = action_db.reject(draft["ticket_id"], "manager", "证据不足")
    assert result["status"] == "REJECTED"
    assert action_db.events(draft["ticket_id"])[-1]["action"] == "rejected"
