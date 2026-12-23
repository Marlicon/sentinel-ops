"""请求级 trace 上下文：让跨服务调用复用同一个链路标识。"""

from __future__ import annotations

from contextvars import ContextVar

from app.common.errors import new_trace_id

_TRACE_ID: ContextVar[str | None] = ContextVar("trace_id", default=None)


def set_trace_id(trace_id: str) -> None:
    _TRACE_ID.set(trace_id)


def get_trace_id() -> str:
    """当前请求的 traceId；没有中间件上下文时（后台任务/单测）生成一个。"""
    return _TRACE_ID.get() or new_trace_id()
