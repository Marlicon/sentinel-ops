"""P0 基础安全：配置自检、响应头、请求体上限、限流与上传安全。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.common import streams
from app.config import Settings, settings
from app.contracts.service import _validate_file_signature
from app.main import app
from app.security.guards import reset_rate_limiter
from app.security.runtime import validate_runtime_settings


def test_full_mode_requires_project_one_and_auth():
    config = Settings(mode="full", data_source="snapshot", auth_required=True)
    with pytest.raises(RuntimeError, match="project_one"):
        validate_runtime_settings(config)

    config = Settings(mode="full", data_source="project_one", auth_required=False)
    with pytest.raises(RuntimeError, match="认证"):
        validate_runtime_settings(config)


def test_production_requires_secure_cookie_and_no_wildcard_cors():
    config = Settings(
        mode="full",
        data_source="project_one",
        auth_required=True,
        environment="production",
        session_cookie_secure=False,
    )
    with pytest.raises(RuntimeError, match="COOKIE_SECURE"):
        validate_runtime_settings(config)

    config = Settings(
        mode="full",
        data_source="project_one",
        auth_required=True,
        environment="production",
        session_cookie_secure=True,
        cors_origins="*",
    )
    with pytest.raises(RuntimeError, match="CORS"):
        validate_runtime_settings(config)


def test_security_headers_and_request_size_limit(monkeypatch):
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"

        monkeypatch.setattr(settings, "max_request_bytes", 16)
        too_large = client.post("/api/v1/route", json={"text": "x" * 64})
        assert too_large.status_code == 413
        assert too_large.json()["error"]["reason"] == "REQUEST_TOO_LARGE"


def test_rate_limit_returns_429(monkeypatch):
    reset_rate_limiter()
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)
    try:
        with TestClient(app) as client:
            assert client.get("/api/v1/dashboard/kpis").status_code == 200
            limited = client.get("/api/v1/dashboard/kpis")
            assert limited.status_code == 429
            assert limited.json()["error"]["reason"] == "RATE_LIMITED"
            assert limited.headers["Retry-After"] == "60"
    finally:
        reset_rate_limiter()


def test_upload_signature_rejects_fake_extension():
    with pytest.raises(Exception) as exc:
        _validate_file_signature(".pdf", b"not a pdf")
    assert getattr(exc.value, "reason", "") == "UPLOAD_TYPE_MISMATCH"
    _validate_file_signature(".pdf", b"%PDF-1.7\n")
    _validate_file_signature(".docx", b"PK\x03\x04payload")


def test_sse_concurrency_limiter(monkeypatch):
    streams.reset_streams()
    monkeypatch.setattr(settings, "sse_max_concurrent", 1)
    try:
        assert streams.try_acquire_stream() is True
        assert streams.try_acquire_stream() is False
        streams.release_stream()
        assert streams.try_acquire_stream() is True
    finally:
        streams.reset_streams()
