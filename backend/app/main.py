"""FastAPI 应用入口。

中间件为每个请求注入 traceId；异常处理器把业务异常转换为统一结构化错误响应。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from app import __version__
from app.api import api_router
from app.common.errors import ApiError, new_trace_id
from app.common.trace import set_trace_id
from app.config import settings
from app.security.auth import auth_middleware
from app.security.guards import rate_limit_middleware, request_size_middleware
from app.security.runtime import validate_runtime_settings


class _MCPMount:
    """把 ``/mcp`` 委派给当前应用 lifespan 内启动的 Streamable HTTP 子应用。

    Starlette 不会替 ``mount`` 的子应用执行 lifespan；而 SDK 的
    ``StreamableHTTPSessionManager`` 每个实例只允许 ``run()`` 一次。因此每次主应用
    lifespan 都新建 server（含独立 session manager）并在该生命周期内运行，请求经本
    委派器送往当前实例——同一 app 被多个 TestClient 依次/嵌套进入也能正常重启。
    """

    def __init__(self) -> None:
        self._apps: list[Any] = []

    def push(self, app: Any) -> None:
        self._apps.append(app)

    def pop(self, app: Any) -> None:
        if self._apps and self._apps[-1] is app:
            self._apps.pop()
        elif app in self._apps:
            self._apps.remove(app)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._apps:
            raise RuntimeError("MCP Streamable HTTP 未随应用 lifespan 启动")
        await self._apps[-1](scope, receive, send)


def create_app() -> FastAPI:
    validate_runtime_settings()

    mcp_mount = _MCPMount()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # MCP Streamable HTTP：与 stdio 共用同一工具注册。Starlette 不会替 mount 的
        # 子应用执行 lifespan，而 session_manager 必须运行在 run() 的 task group 内
        # 才会受理请求；这里显式启动/停止，否则 /mcp 会 500 "Task group is not initialized"。
        from app.harness.mcp_tools import build_server

        mcp_server = build_server()
        mcp_app = mcp_server.streamable_http_app(streamable_http_path="/")
        mcp_mount.push(mcp_app)
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            mcp_mount.pop(mcp_app)

    app = FastAPI(
        title="SentinelOps API",
        version=__version__,
        description="政企服务运营监控与优化平台 · Agent 服务层",
        docs_url=None if settings.environment == "production" else "/docs",
        redoc_url=None if settings.environment == "production" else "/redoc",
        openapi_url=None if settings.environment == "production" else "/openapi.json",
        lifespan=lifespan,
    )

    # 内层到外层：体积限制 → 限流（需要认证身份）→ 认证 → trace/CORS。
    app.middleware("http")(request_size_middleware)
    app.middleware("http")(rate_limit_middleware)
    app.middleware("http")(auth_middleware)

    @app.middleware("http")
    async def trace_middleware(request: Request, call_next):
        trace_id = request.headers.get("X-Request-Id") or new_trace_id()
        request.state.trace_id = trace_id
        set_trace_id(trace_id)
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"data": None, "trace_id": exc.trace_id, "error": exc.to_detail().model_dump()},
        )

    app.include_router(api_router)

    origins = [item.strip() for item in settings.cors_origins.split(",") if item.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["*"],
        )

    # 认证/CSRF 仍由外层 FastAPI 中间件统一拦截（未登录 /mcp 保持 401）。
    app.mount("/mcp", mcp_mount)
    return app


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        reload=False,
    )


if __name__ == "__main__":
    main()
