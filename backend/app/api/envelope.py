"""统一响应包装：{data, trace_id, error}。"""

from __future__ import annotations

from fastapi import Request

from app.common.errors import new_trace_id


def envelope(data: object, request: Request) -> dict:
    trace_id = getattr(request.state, "trace_id", None) or new_trace_id()
    return {"data": data, "trace_id": trace_id, "error": None}
