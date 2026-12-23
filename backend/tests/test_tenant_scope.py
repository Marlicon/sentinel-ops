"""会话租户上下文：企业用户只能读取本企业合同。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import contracts as contracts_api
from app.config import settings
from app.contracts import service
from app.contracts.retrieval import ContractPrincipal, configured_demo_principal
from app.main import app
from app.security.auth import current_enterprise_tenant, set_session_context


def _session(enterprise_id: str | None, role: str = "ENTERPRISE_ADMIN") -> dict:
    return {
        "user_id": "3",
        "username": "xinghe_admin",
        "display_name": "星河企业管理员",
        "enterprise_id": enterprise_id,
        "roles": [role],
    }


def test_session_enterprise_tenant_scopes_contract_principal(monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    set_session_context(_session("2", "CUSTOMER_MANAGER"))
    try:
        assert current_enterprise_tenant() == "2"
        principal = configured_demo_principal()
        assert principal == ContractPrincipal(
            tenant="2",
            enterprise_ids=frozenset({2}),
            clearance="内部",
        )
    finally:
        set_session_context(None)


def test_platform_role_has_no_forced_tenant(monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    set_session_context(_session(None, "OPS_ADMIN"))
    try:
        assert current_enterprise_tenant() is None
    finally:
        set_session_context(None)


def test_contract_list_forces_session_tenant(monkeypatch):
    monkeypatch.setattr(contracts_api, "current_enterprise_tenant", lambda: "2")
    captured: dict = {}

    def fake_list(q: str = "", tenant: str | None = None, limit: int = 50) -> dict:
        captured["tenant"] = tenant
        return {"items": [], "total": 0}

    monkeypatch.setattr(service, "list_documents", fake_list)
    with TestClient(app) as client:
        response = client.get("/api/v1/contracts", params={"tenant": "1"})
    assert response.status_code == 200
    assert captured["tenant"] == "2"


def test_cross_tenant_contract_is_not_found(monkeypatch):
    monkeypatch.setattr(contracts_api, "current_enterprise_tenant", lambda: "2")
    monkeypatch.setattr(service, "get_document", lambda contract_no: {"tenant": "1"})
    with TestClient(app) as client:
        response = client.get("/api/v1/contracts/CT-00001")
    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "CONTRACT_NOT_FOUND"


@pytest.mark.parametrize(("requested", "expected"), [("default", "2"), ("1", "2")])
def test_contract_write_tenant_forced(monkeypatch, requested, expected):
    monkeypatch.setattr(contracts_api, "current_enterprise_tenant", lambda: "2")
    assert contracts_api._tenant_for_write(requested) == expected
