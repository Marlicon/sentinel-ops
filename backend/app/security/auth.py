"""认证中间件与请求身份辅助。"""

from __future__ import annotations

from contextvars import ContextVar
from secrets import compare_digest

from fastapi import Request
from fastapi.responses import JSONResponse

from app.common.errors import ApiError
from app.common.trace import get_trace_id
from app.config import settings
from app.security import sessions

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PUBLIC_PATHS = frozenset({
    "/api/v1/health",
    "/api/v1/auth/login",
    "/api/v1/auth/me",
    "/api/v1/auth/logout",
})

PERMISSIONS: dict[str, frozenset[str]] = {
    "approve": frozenset({"OPS_ADMIN", "SERVICE_AGENT"}),
    "knowledge": frozenset({"OPS_ADMIN"}),
    "contracts": frozenset({"OPS_ADMIN", "CUSTOMER_MANAGER", "ENTERPRISE_ADMIN"}),
    "contracts_delete": frozenset({"OPS_ADMIN", "ENTERPRISE_ADMIN"}),
    "eval": frozenset({"OPS_ADMIN"}),
    "reports": frozenset({
        "OPS_ADMIN", "CUSTOMER_MANAGER", "ENTERPRISE_ADMIN", "ENTERPRISE_USER", "SERVICE_AGENT",
    }),
}

_PROJECT_ONE_TOKEN: ContextVar[str | None] = ContextVar("project_one_token", default=None)
_CURRENT_SESSION: ContextVar[dict | None] = ContextVar("auth_session", default=None)


def session_token(request: Request) -> tuple[str | None, str | None]:
    """返回 (token, 来源)；cookie 优先，其次 Bearer（供程序化客户端/测试）。"""
    cookie = request.cookies.get(settings.session_cookie_name)
    if cookie:
        return cookie, "cookie"
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None, "bearer"
    return None, None


def current_user(request: Request) -> dict | None:
    return getattr(request.state, "user", None)


def set_project_one_token(token: str | None) -> None:
    _PROJECT_ONE_TOKEN.set(token or None)


def current_project_one_token() -> str | None:
    return _PROJECT_ONE_TOKEN.get()


def set_session_context(session: dict | None) -> None:
    _CURRENT_SESSION.set(session)


def session_context() -> dict | None:
    return _CURRENT_SESSION.get()


def current_enterprise_tenant() -> str | None:
    """已认证的企业用户返回所属企业 ID；平台角色或 lite 模式返回 None。"""
    if not settings.auth_enabled:
        return None
    session = _CURRENT_SESSION.get()
    if not session:
        return None
    enterprise_id = session.get("enterprise_id")
    return str(enterprise_id) if enterprise_id else None


def resolve_actor(request: Request, fallback: str = "operator") -> str:
    """认证开启时以服务端会话身份为准；lite 模式保留请求体 actor。"""
    user = current_user(request)
    if settings.auth_enabled and user:
        return str(user.get("username") or user.get("display_name") or fallback)
    return fallback


def require_permission(request: Request, permission: str):
    """高风险动作的角色权限校验；lite 模式保持免登录演示。"""
    if not settings.auth_enabled:
        return None
    user = current_user(request)
    if user is None:
        raise ApiError("AUTH_REQUIRED", "需要登录后才能访问", status_code=401, layer="auth")
    allowed = PERMISSIONS.get(permission)
    if allowed is None:
        raise ApiError("PERMISSION_UNDEFINED", "未定义的权限点", status_code=403, layer="auth")
    if not set(user.get("roles") or []) & allowed:
        raise ApiError("ACCESS_DENIED", "当前账号无权执行该操作", status_code=403, layer="auth")
    return user


def _trace_id(request: Request) -> str:
    return getattr(request.state, "trace_id", None) or get_trace_id()


def _error(request: Request, status_code: int, reason: str, message: str) -> JSONResponse:
    trace_id = _trace_id(request)
    detail = ApiError(
        reason,
        message,
        status_code=status_code,
        trace_id=trace_id,
        layer="auth",
    ).to_detail().model_dump()
    return JSONResponse(
        status_code=status_code,
        content={"data": None, "trace_id": trace_id, "error": detail},
        headers={"X-Trace-Id": trace_id},
    )


def _is_public(request: Request) -> bool:
    if request.method == "OPTIONS":
        return True
    if request.url.path in {"/api/v1/auth/login", "/api/v1/auth/logout"}:
        return True
    return request.method in SAFE_METHODS and request.url.path in PUBLIC_PATHS


async def auth_middleware(request: Request, call_next):
    """认证、CSRF 校验与 request.state.user 注入。

    认证只在开启时生效：full 模式默认开启，lite 模式默认关闭用于无依赖演示。
    """
    request.state.user = None
    request.state.auth_source = None
    set_project_one_token(None)
    set_session_context(None)
    if not settings.auth_enabled:
        return await call_next(request)

    token, source = session_token(request)
    user = sessions.get_session(token) if token else None
    request.state.user = user
    request.state.auth_source = source
    if user:
        set_project_one_token(user.get("project_one_token"))
        set_session_context(user)

    if _is_public(request):
        return await call_next(request)

    if user is None:
        return _error(request, 401, "AUTH_REQUIRED", "需要登录后才能访问")

    # Cookie 认证需要 CSRF；Bearer token 不依赖浏览器环境，跳过 CSRF。
    if source == "cookie" and request.method not in SAFE_METHODS:
        provided = request.headers.get("X-CSRF-Token", "")
        if not provided or not compare_digest(provided, user["csrf_token"]):
            return _error(request, 403, "CSRF_FAILED", "CSRF 校验失败，请刷新页面后重试")

    return await call_next(request)
