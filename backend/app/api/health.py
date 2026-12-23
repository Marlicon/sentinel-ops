"""健康检查与运行形态自述。

作为骨架期的前端契约锚点：返回结构即 API 响应的最小样例。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app import __version__
from app.common.errors import new_trace_id
from app.config import settings

router = APIRouter(tags=["health"])


@router.get("/health")
def health(request: Request) -> dict:
    """存活检查，返回运行形态与依赖就绪状态。"""
    trace_id = getattr(request.state, "trace_id", None) or new_trace_id()
    return {
        "data": {
            "status": "ok",
            "version": __version__,
            "mode": settings.mode,
            "data_source": settings.data_source,
            "auth_required": settings.auth_enabled,
            "llm_configured": settings.llm_configured,
        },
        "trace_id": trace_id,
        "error": None,
    }
