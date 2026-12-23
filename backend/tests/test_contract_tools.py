"""Contract tool authorization and session-scope behavior."""

from __future__ import annotations

from app.contracts.retrieval import ContractPrincipal
from app.tools import contracts
from app.tools.executor import ToolContext
from app.tools.schema import CalculateContractCompensationArgs, SearchContractArgs


def principal() -> ContractPrincipal:
    return ContractPrincipal(
        tenant="default",
        enterprise_ids=frozenset({1}),
        clearance="内部",
    )


def test_search_refuses_without_server_configured_principal(monkeypatch):
    monkeypatch.setattr(contracts, "configured_demo_principal", lambda: None)
    context = ToolContext(scope={"business_date": "2026-03-01"})

    result = contracts.search_contract_clauses(
        SearchContractArgs(query="服务级别"),
        context,
    )

    assert result["ok"] is False
    assert result["layer"] == "tool"
    assert result["traceId"]


def test_search_rejects_contract_mismatch_before_retrieval(monkeypatch):
    monkeypatch.setattr(contracts, "configured_demo_principal", principal)
    monkeypatch.setattr(
        contracts,
        "search",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not retrieve")),
    )
    context = ToolContext(
        scope={"contract_no": "CT-00001", "business_date": "2026-03-01"}
    )

    result = contracts.search_contract_clauses(
        SearchContractArgs(query="服务级别", contract_no="CT-00002"),
        context,
    )

    assert result["ok"] is False
    assert result["retryable"] is True


def test_compensation_uses_selected_contract_and_preserves_references(monkeypatch):
    monkeypatch.setattr(contracts, "configured_demo_principal", principal)
    called = {}

    def fake_calculate(contract_no, business_date, unavailable_minutes, authorized_principal):
        called.update(
            contract_no=contract_no,
            business_date=business_date,
            unavailable_minutes=unavailable_minutes,
            principal=authorized_principal,
        )
        return {
            "status": "NEEDS_CLARIFICATION",
            "citations": [{"contract_no": contract_no, "version": "V1.0"}],
            "ticket_refs": [{"ticket_no": "T-1", "sla_state": "BREACHED"}],
            "questions": ["请确认年度上限基数。"],
        }

    monkeypatch.setattr(contracts, "calculate", fake_calculate)
    context = ToolContext(
        scope={"contract_no": "CT-00001", "business_date": "2026-03-01"}
    )
    result = contracts.calculate_contract_compensation(
        CalculateContractCompensationArgs(unavailable_minutes=120),
        context,
    )

    assert called == {
        "contract_no": "CT-00001",
        "business_date": "2026-03-01",
        "unavailable_minutes": 120,
        "principal": principal(),
    }
    assert result["ok"] is False
    assert result["citations"][0]["version"] == "V1.0"
    assert result["ticket_refs"][0]["ticket_no"] == "T-1"


def test_search_returns_structured_needs_input_without_business_date(monkeypatch):
    """缺业务日期时返回待补充输入与候选日期，不再只是可重试报错。"""
    monkeypatch.setattr(contracts, "configured_demo_principal", principal)
    monkeypatch.setattr(
        contracts,
        "_contract_window",
        lambda contract_no: (
            {"from": "2025-08-05", "to": "2026-08-05"},
            ["2025-08-05", "2026-01-02", "2026-06-01"],
        ),
    )
    monkeypatch.setattr(
        contracts,
        "search",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not retrieve")),
    )
    context = ToolContext(scope={"contract_no": "CT-00011"})

    result = contracts.search_contract_clauses(
        SearchContractArgs(query="月度可用性 赔付条款"),
        context,
    )

    assert result["ok"] is False
    assert result["status"] == "NEEDS_INPUT"
    assert result["missing_inputs"] == ["business_date"]
    assert result["retryable"] is False
    assert result["contract_no"] == "CT-00011"
    assert result["validity"] == {"from": "2025-08-05", "to": "2026-08-05"}
    assert result["suggestions"] == ["2025-08-05", "2026-01-02", "2026-06-01"]
    assert result["questions"]
    assert result["traceId"]


def test_compensation_also_asks_for_business_date(monkeypatch):
    monkeypatch.setattr(contracts, "configured_demo_principal", principal)
    monkeypatch.setattr(contracts, "_contract_window", lambda contract_no: (None, []))

    result = contracts.calculate_contract_compensation(
        CalculateContractCompensationArgs(unavailable_minutes=120),
        ToolContext(scope={"contract_no": "CT-00011"}),
    )

    assert result["status"] == "NEEDS_INPUT"
    assert result["missing_inputs"] == ["business_date"]
