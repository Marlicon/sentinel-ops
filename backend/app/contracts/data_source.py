"""Read-only contract and ticket data from the local synthetic snapshot.

The existing Project One adapter lists tickets but does not support a reliable
contract-number filter or expose completeness metadata. Until that API contract
is available, this adapter uses the local snapshot rather than returning a
misleading partial/empty result.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from app.common import data_paths
from app.config import settings
from app.integrations import project_one

ROOT = Path(__file__).resolve().parents[3]
SNAPSHOT_DB = data_paths.PACK_DB


class ContractNotFoundError(LookupError):
    """The snapshot does not contain the requested contract number."""


def get_contract_enterprise_ids(
    contract_nos: list[str],
    *,
    snapshot_path: str | Path | None = None,
) -> dict[str, int]:
    """Return snapshot ownership for known contracts; unknown owners stay unmapped."""
    numbers = list(dict.fromkeys(number.strip() for number in contract_nos if number.strip()))
    if not numbers:
        return {}
    if snapshot_path is None and settings.data_source == "project_one":
        owners: dict[str, int] = {}
        for number in numbers:
            try:
                contract = project_one.contract(number)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    continue
                raise
            if contract.get("enterpriseId") is not None:
                owners[number] = int(contract["enterpriseId"])
        return owners

    path = Path(snapshot_path) if snapshot_path else SNAPSHOT_DB
    if not path.is_file():
        raise FileNotFoundError(f"contract snapshot does not exist: {path}")

    placeholders = ",".join("?" for _ in numbers)
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute(
            "SELECT contract_no, enterprise_id FROM service_contract "
            f"WHERE contract_no IN ({placeholders})",
            numbers,
        ).fetchall()
    finally:
        connection.close()

    return {
        row["contract_no"]: int(row["enterprise_id"])
        for row in rows
        if row["enterprise_id"] is not None
    }


def _as_date(value: str | date | None, field: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)") from exc


def _sla_result(ticket: dict) -> tuple[str, bool | None, int | None]:
    deadline = datetime.fromisoformat(ticket["sla_deadline"])
    resolved_at = ticket["resolved_at"]
    if resolved_at is None:
        return "unresolved", None, None

    elapsed_seconds = (datetime.fromisoformat(resolved_at) - deadline).total_seconds()
    breached = elapsed_seconds > 0
    breach_minutes = math.ceil(elapsed_seconds / 60) if breached else 0
    return "breached" if breached else "met", breached, breach_minutes


def get_contract_activity(
    contract_no: str,
    *,
    start_date: str | date | None = None,
    end_date: str | date | None = None,
    snapshot_path: str | Path | None = None,
) -> dict:
    """Return one contract and linked tickets, optionally filtered by creation date.

    Date bounds are inclusive calendar dates. SLA status is derived only for
    resolved tickets; unresolved tickets remain unknown instead of being
    classified against the machine's current clock.
    """
    start = _as_date(start_date, "start_date")
    end = _as_date(end_date, "end_date")
    if start and end and start > end:
        raise ValueError("start_date must be on or before end_date")
    if not contract_no or not contract_no.strip():
        raise ValueError("contract_no must not be empty")
    if snapshot_path is None and settings.data_source == "project_one":
        return _project_one_activity(contract_no.strip(), start=start, end=end)

    path = Path(snapshot_path) if snapshot_path else SNAPSHOT_DB
    if not path.is_file():
        raise FileNotFoundError(f"contract snapshot does not exist: {path}")

    where = ["c.contract_no = ?"]
    params: list[str] = [contract_no.strip()]
    if start:
        where.append("t.created_at >= ?")
        params.append(start.isoformat())
    if end:
        where.append("t.created_at < ?")
        params.append((end + timedelta(days=1)).isoformat())

    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        contract = connection.execute(
            "SELECT id, contract_no, order_id, enterprise_id, start_date, end_date, amount, status "
            "FROM service_contract WHERE contract_no = ?",
            (contract_no.strip(),),
        ).fetchone()
        if contract is None:
            raise ContractNotFoundError(f"contract not found in snapshot: {contract_no}")

        rows = connection.execute(
            "SELECT t.ticket_no, t.contract_id, t.enterprise_id, t.category, t.priority, "
            "t.title, t.description, t.status, t.sla_deadline, t.resolved_at, t.created_at "
            "FROM service_ticket t "
            "JOIN service_contract c ON c.id = t.contract_id "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY t.created_at, t.ticket_no",
            params,
        ).fetchall()
    finally:
        connection.close()

    tickets: list[dict] = []
    for row in rows:
        ticket = dict(row)
        ticket["sla_state"], ticket["sla_breached"], ticket["sla_breach_minutes"] = _sla_result(ticket)
        tickets.append(ticket)

    resolved = [ticket for ticket in tickets if ticket["resolved_at"] is not None]
    return {
        "contract": dict(contract),
        "tickets": tickets,
        "summary": {
            "ticket_count": len(tickets),
            "resolved_count": len(resolved),
            "sla_breach_count": sum(ticket["sla_breached"] is True for ticket in resolved),
            "unresolved_count": len(tickets) - len(resolved),
        },
        "data_source": {"source": "snapshot", "degraded": False},
    }


def _project_one_activity(
    contract_no: str,
    *,
    start: date | None,
    end: date | None,
) -> dict:
    try:
        raw_contract = project_one.contract(contract_no)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise ContractNotFoundError(f"contract not found in project one: {contract_no}") from exc
        raise
    if not raw_contract:
        raise ContractNotFoundError(f"contract not found in project one: {contract_no}")
    contract = _from_project_one_contract(raw_contract)
    enterprise_id = contract.get("enterprise_id")
    if enterprise_id is None:
        raise ValueError("project one contract has no enterpriseId")
    raw_tickets = project_one.all_tickets(
        enterprise_id=int(enterprise_id), contract_id=int(raw_contract["id"])
    )
    tickets: list[dict] = []
    for raw in raw_tickets:
        ticket = _from_project_one_ticket(raw)
        created = (ticket.get("created_at") or "")[:10]
        if start and created < start.isoformat():
            continue
        if end and created > end.isoformat():
            continue
        ticket["sla_state"], ticket["sla_breached"], ticket["sla_breach_minutes"] = _sla_result(ticket)
        tickets.append(ticket)
    tickets.sort(key=lambda item: (item.get("created_at") or "", item.get("ticket_no") or ""))
    resolved = [ticket for ticket in tickets if ticket.get("resolved_at") is not None]
    return {
        "contract": contract,
        "tickets": tickets,
        "summary": {
            "ticket_count": len(tickets),
            "resolved_count": len(resolved),
            "sla_breach_count": sum(ticket["sla_breached"] is True for ticket in resolved),
            "unresolved_count": len(tickets) - len(resolved),
        },
        "data_source": {"source": "project_one", "degraded": False},
    }


def _from_project_one_contract(raw: dict) -> dict:
    return {
        "id": raw.get("id"),
        "contract_no": raw.get("contractNo"),
        "order_id": raw.get("orderId"),
        "enterprise_id": raw.get("enterpriseId"),
        "start_date": raw.get("startDate"),
        "end_date": raw.get("endDate"),
        "amount": raw.get("amount"),
        "status": raw.get("status"),
    }


def _from_project_one_ticket(raw: dict) -> dict:
    return {
        "id": raw.get("id"),
        "ticket_no": raw.get("ticketNo"),
        "contract_id": raw.get("contractId"),
        "enterprise_id": raw.get("enterpriseId"),
        "category": raw.get("category"),
        "priority": raw.get("priority"),
        "title": raw.get("title"),
        "description": raw.get("description"),
        "status": raw.get("status"),
        "sla_deadline": raw.get("slaDeadline"),
        "resolved_at": raw.get("resolvedAt"),
        "created_at": raw.get("createdAt"),
    }
