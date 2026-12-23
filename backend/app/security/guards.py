"""接口基础安全中间件：请求体上限与按身份限流。"""

from __future__ import annotations

from threading import Lock
from time import monotonic

from fastapi import Request
from fastapi.responses import JSONResponse

from app.common.errors import ApiError
from app.common.trace import get_trace_id
from app.config import settings

_RATE_LOCK = Lock()
_RATE_BUCKETS: dict[str, tuple[int, int]] = {}


def reset_rate_limiter() -> None:
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


def _trace_id(request: Request) -> str:
    return getattr(request.state, "trace_id", None) or get_trace_id()


def _error(
    request: Request,
    status_code: int,
    reason: str,
    message: str,
    *,
    retryable: bool = False,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    trace_id = _trace_id(request)
    detail = ApiError(
        reason,
        message,
        retryable=retryable,
        status_code=status_code,
        trace_id=trace_id,
        layer="interface",
    ).to_detail().model_dump()
    response_headers = {"X-Trace-Id": trace_id, **(headers or {})}
    return JSONResponse(
        status_code=status_code,
        content={"data": None, "trace_id": trace_id, "error": detail},
        headers=response_headers,
    )


async def request_size_middleware(request: Request, call_next):
    raw = request.headers.get("content-length")
    if raw:
        try:
            size = int(raw)
        except ValueError:
            size = 0
        if size > settings.max_request_bytes:
            return _error(
                request,
                413,
                "REQUEST_TOO_LARGE",
                f"请求体超过 {settings.max_request_bytes // (1024 * 1024)}MB 上限",
            )
    return await call_next(request)


def _identity(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if user:
        return f"user:{user.get('username') or user.get('user_id')}"
    host = request.client.host if request.client else "unknown"
    return f"ip:{host}"


async def rate_limit_middleware(request: Request, call_next):
    if request.method == "OPTIONS" or request.url.path == "/api/v1/health":
        return await call_next(request)
    is_upload = request.url.path.endswith("/contracts/upload")
    limit = settings.upload_rate_limit_per_minute if is_upload else settings.rate_limit_per_minute
    if limit > 0:
        scope = "upload" if is_upload else "api"
        key = f"{scope}:{_identity(request)}"
        minute = int(monotonic() // 60)
        with _RATE_LOCK:
            window, count = _RATE_BUCKETS.get(key, (minute, 0))
            if window != minute:
                window, count = minute, 0
            count += 1
            _RATE_BUCKETS[key] = (window, count)
        if count > limit:
            return _error(
                request,
                429,
                "RATE_LIMITED",
                "请求过于频繁，请稍后再试",
                retryable=True,
                headers={"Retry-After": "60"},
            )
    return await call_next(request)
