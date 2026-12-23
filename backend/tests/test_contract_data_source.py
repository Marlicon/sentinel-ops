"""Contract-to-ticket read adapter tests (batch two T008)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.config import settings
from app.contracts.data_source import (
    SNAPSHOT_DB,
    ContractNotFoundError,
    get_contract_activity,
    get_contract_enterprise_ids,
)
from app.integrations import project_one


def _snapshot(path: Path) -> Path:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE service_contract (
            id INTEGER PRIMARY KEY, contract_no TEXT NOT NULL, order_id INTEGER NOT NULL,
            enterprise_id INTEGER NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
            amount REAL NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE service_ticket (
            id INTEGER PRIMARY KEY, ticket_no TEXT NOT NULL, enterprise_id INTEGER NOT NULL,
            contract_id INTEGER, assignee_id INTEGER, category TEXT NOT NULL, priority TEXT NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL, status TEXT NOT NULL,
            sla_deadline TEXT NOT NULL, resolved_at TEXT, created_at TEXT NOT NULL
        );
        INSERT INTO service_contract VALUES
            (1, 'CT-TEST-1', 10, 7, '2025-01-01', '2026-01-01', 120000, 'ACTIVE');
        INSERT INTO service_ticket VALUES
            (1, 'TK-ON-TIME', 7, 1, 1, 'IOT', 'HIGH', 'On time', '', 'RESOLVED',
             '2025-08-01 08:00:00', '2025-08-01 07:30:00', '2025-08-01 00:00:00'),
            (2, 'TK-LATE', 7, 1, 1, 'IOT', 'HIGH', 'Late', '', 'RESOLVED',
             '2025-08-02 08:00:00', '2025-08-02 08:31:00', '2025-08-02 00:00:00'),
            (3, 'TK-OPEN', 7, 1, 1, 'IOT', 'HIGH', 'Open', '', 'OPEN',
             '2025-08-03 08:00:00', NULL, '2025-08-03 00:00:00');
        """
    )
    connection.commit()
    connection.close()
    return path


def test_joins_contract_to_snapshot_tickets_and_preserves_source_metadata() -> None:
    assert SNAPSHOT_DB.is_file(), "generate the local snapshot before running this integration test"

    result = get_contract_activity("CT-00001", snapshot_path=SNAPSHOT_DB)

    assert result["contract"]["enterprise_id"] == 1
    # sentinelops_data_v2：CT-00001 关联工单 44 张（v1 为 8；测试数据包已切换 v2）。
    assert result["summary"]["ticket_count"] == 44
    assert result["tickets"][0]["ticket_no"].startswith("TK-")
    assert result["data_source"] == {"source": "snapshot", "degraded": False}


def test_inclusive_date_filter_and_deterministic_sla_status(tmp_path: Path) -> None:
    db = _snapshot(tmp_path / "snapshot.db")

    result = get_contract_activity(
        "CT-TEST-1",
        start_date="2025-08-02",
        end_date="2025-08-03",
        snapshot_path=db,
    )

    assert [ticket["ticket_no"] for ticket in result["tickets"]] == ["TK-LATE", "TK-OPEN"]
    assert result["tickets"][0]["sla_state"] == "breached"
    assert result["tickets"][0]["sla_breach_minutes"] == 31
    assert result["tickets"][1]["sla_state"] == "unresolved"
    assert result["tickets"][1]["sla_breached"] is None
    assert result["summary"] == {
        "ticket_count": 2,
        "resolved_count": 1,
        "sla_breach_count": 1,
        "unresolved_count": 1,
    }


def test_missing_contract_and_invalid_date_window_are_explicit(tmp_path: Path) -> None:
    db = _snapshot(tmp_path / "snapshot.db")

    with pytest.raises(ContractNotFoundError, match="CT-MISSING"):
        get_contract_activity("CT-MISSING", snapshot_path=db)

    with pytest.raises(ValueError, match="start_date"):
        get_contract_activity("CT-TEST-1", start_date="2025/08/01", snapshot_path=db)

    with pytest.raises(ValueError, match="on or before"):
        get_contract_activity(
            "CT-TEST-1",
            start_date="2025-08-03",
            end_date="2025-08-01",
            snapshot_path=db,
        )


def test_missing_snapshot_is_not_reported_as_empty_results(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="does not exist"):
        get_contract_activity("CT-TEST-1", snapshot_path=tmp_path / "missing.db")


def test_project_one_contract_activity_uses_live_adapter(monkeypatch) -> None:
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(project_one, "contract", lambda number: {
        "id": 1, "contractNo": number, "orderId": 10, "enterpriseId": 7,
        "startDate": "2025-01-01", "endDate": "2026-01-01", "amount": 120000,
        "status": "ACTIVE",
    })
    monkeypatch.setattr(project_one, "all_tickets", lambda **kwargs: [
        {
            "id": 2, "ticketNo": "TK-LATE", "contractId": 1, "enterpriseId": 7,
            "category": "IOT", "priority": "HIGH", "title": "Late", "description": "",
            "status": "RESOLVED", "slaDeadline": "2025-08-02T08:00:00",
            "resolvedAt": "2025-08-02T08:31:00", "createdAt": "2025-08-02T00:00:00",
        }
    ])
    result = get_contract_activity("CT-TEST-1", start_date="2025-08-02", end_date="2025-08-03")
    assert result["data_source"] == {"source": "project_one", "degraded": False}
    assert result["summary"]["sla_breach_count"] == 1
    assert result["tickets"][0]["ticket_no"] == "TK-LATE"


def test_project_one_contract_owner_lookup(monkeypatch) -> None:
    monkeypatch.setattr(settings, "data_source", "project_one")
    monkeypatch.setattr(project_one, "contract", lambda number: {
        "enterpriseId": 1 if number == "CT-1" else 2,
    })
    assert get_contract_enterprise_ids(["CT-1", "CT-2"]) == {"CT-1": 1, "CT-2": 2}
