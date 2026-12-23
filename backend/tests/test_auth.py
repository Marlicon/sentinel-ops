"""项目二认证：会话、登录、CSRF、公开路径与身份优先级。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.integrations import project_one
from app.main import app
from app.security import sessions
from app.security.auth import resolve_actor


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(sessions, "DB_PATH", tmp_path / "auth_sessions.sqlite")
    monkeypatch.setattr(
        project_one,
        "login",
        lambda username, password: {
            "token": "project-one-token",
            "userId": 1,
            "displayName": "运营管理员",
            "enterpriseId": None,
            "roles": ["OPS_ADMIN"],
        },
    )
    return tmp_path


def _login(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "ops_admin", "password": "demo-only"},
    )
    assert response.status_code == 200
    return response.json()["data"]


def test_protected_api_requires_session(auth_env):
    with TestClient(app) as client:
        response = client.get("/api/v1/dashboard/kpis")
        assert response.status_code == 401
        assert response.json()["error"]["reason"] == "AUTH_REQUIRED"
        assert response.headers.get("X-Trace-Id")

        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["data"] == {
            "auth_required": True,
            "authenticated": False,
            "user": None,
            "csrf_token": None,
        }


def test_health_and_login_are_public(auth_env):
    with TestClient(app) as client:
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["data"]["auth_required"] is True

        data = _login(client)
        assert data["authenticated"] is True
        assert data["user"]["username"] == "ops_admin"
        assert data["csrf_token"]
        assert client.cookies.get(settings.session_cookie_name)

        me = client.get("/api/v1/auth/me")
        assert me.json()["data"]["authenticated"] is True
        assert me.json()["data"]["user"]["roles"] == ["OPS_ADMIN"]
        assert "project_one_token" not in me.json()["data"]
        session = sessions.get_session(client.cookies.get(settings.session_cookie_name))
        assert session["project_one_token"] == "project-one-token"
        assert client.get("/api/v1/dashboard/kpis").status_code == 200


def test_cookie_write_requires_csrf(auth_env):
    with TestClient(app) as client:
        data = _login(client)
        blocked = client.post("/api/v1/route", json={"text": "查工单"})
        assert blocked.status_code == 403
        assert blocked.json()["error"]["reason"] == "CSRF_FAILED"

        allowed = client.post(
            "/api/v1/route",
            json={"text": "查工单"},
            headers={"X-CSRF-Token": data["csrf_token"]},
        )
        assert allowed.status_code == 200


def test_logout_revokes_session(auth_env):
    with TestClient(app) as client:
        _login(client)
        assert client.get("/api/v1/dashboard/kpis").status_code == 200
        response = client.post("/api/v1/auth/logout")
        assert response.status_code == 200
        assert client.get("/api/v1/dashboard/kpis").status_code == 401


def test_expired_session_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "DB_PATH", tmp_path / "sessions.sqlite")
    token, _csrf = sessions.create_session(
        {
            "user_id": "1",
            "username": "ops_admin",
            "display_name": "运营管理员",
            "enterprise_id": None,
            "roles": ["OPS_ADMIN"],
        },
        ttl_seconds=-1,
    )
    assert sessions.get_session(token) is None


def test_auth_enabled_resolves_actor_from_session(monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    request = SimpleNamespace(
        state=SimpleNamespace(user={"username": "ops_admin", "display_name": "运营管理员"})
    )
    assert resolve_actor(request, "spoofed") == "ops_admin"


def test_auth_disabled_keeps_lite_actor(monkeypatch):
    monkeypatch.setattr(settings, "auth_required", False)
    request = SimpleNamespace(state=SimpleNamespace(user=None))
    assert resolve_actor(request, "operator") == "operator"


def test_role_permission_denies_unprivileged_write(auth_env, monkeypatch):
    monkeypatch.setattr(
        project_one,
        "login",
        lambda username, password: {
            "token": "project-one-token",
            "userId": 2,
            "displayName": "客户经理",
            "enterpriseId": 1,
            "roles": ["CUSTOMER_MANAGER"],
        },
    )
    with TestClient(app) as client:
        data = _login(client)
        response = client.post(
            "/api/v1/knowledge/versions/v001/rollback",
            json={"actor": "spoofed"},
            headers={"X-CSRF-Token": data["csrf_token"]},
        )
        assert response.status_code == 403
        assert response.json()["error"]["reason"] == "ACCESS_DENIED"


def test_mcp_is_protected_when_auth_required(auth_env):
    with TestClient(app) as client:
        response = client.post("/mcp", json={})
        assert response.status_code == 401
        assert response.json()["error"]["reason"] == "AUTH_REQUIRED"
