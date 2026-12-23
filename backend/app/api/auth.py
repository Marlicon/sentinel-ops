"""项目二 BFF 认证：复用项目一账号登录，项目二签发服务端会话。"""

from __future__ import annotations

import httpx
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from app.api.envelope import envelope
from app.common.errors import ApiError
from app.config import settings
from app.integrations import project_one
from app.security import sessions
from app.security.auth import session_token

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=200)


def _public_user(user: dict) -> dict:
    return {
        "user_id": user["user_id"],
        "username": user["username"],
        "display_name": user["display_name"],
        "enterprise_id": user["enterprise_id"],
        "roles": user["roles"],
    }


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response) -> dict:
    if not settings.auth_enabled:
        return envelope({
            "auth_required": False,
            "authenticated": False,
            "user": None,
            "csrf_token": None,
        }, request)
    try:
        data = project_one.login(payload.username, payload.password)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {400, 401, 403}:
            raise ApiError(
                "AUTH_FAILED", "用户名或密码错误", status_code=401, layer="auth"
            ) from exc
        raise ApiError(
            "AUTH_UNAVAILABLE", "认证服务异常", status_code=503, layer="auth", retryable=True
        ) from exc
    except httpx.RequestError as exc:
        raise ApiError(
            "AUTH_UNAVAILABLE", "认证服务暂不可用", status_code=503,
            layer="auth", retryable=True,
        ) from exc

    enterprise_id = data.get("enterpriseId")
    user = {
        "user_id": str(data.get("userId") or ""),
        "username": payload.username,
        "display_name": str(data.get("displayName") or payload.username),
        "enterprise_id": str(enterprise_id) if enterprise_id is not None else None,
        "roles": [str(role) for role in (data.get("roles") or [])],
    }
    if not user["user_id"]:
        raise ApiError("AUTH_INVALID_RESPONSE", "认证服务返回不完整", status_code=502, layer="auth")
    project_one_token = str(data.get("token") or "").strip()
    if not project_one_token:
        raise ApiError("AUTH_INVALID_RESPONSE", "认证服务未返回令牌", status_code=502, layer="auth")

    token, csrf_token = sessions.create_session(
        user, settings.session_ttl_seconds, project_one_token=project_one_token
    )
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )
    return envelope({
        "auth_required": True,
        "authenticated": True,
        "user": _public_user(user),
        "csrf_token": csrf_token,
    }, request)


@router.get("/me")
def me(request: Request) -> dict:
    if not settings.auth_enabled:
        return envelope({
            "auth_required": False,
            "authenticated": False,
            "user": None,
            "csrf_token": None,
        }, request)
    user = getattr(request.state, "user", None)
    if user is None:
        return envelope({
            "auth_required": True,
            "authenticated": False,
            "user": None,
            "csrf_token": None,
        }, request)
    return envelope({
        "auth_required": True,
        "authenticated": True,
        "user": _public_user(user),
        "csrf_token": user["csrf_token"],
    }, request)


@router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    token, _source = session_token(request)
    if token:
        sessions.delete_session(token)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return envelope({"authenticated": False}, request)
