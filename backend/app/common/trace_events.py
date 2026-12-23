"""trace 事件统一序列化：chat / tasks 各入口共用，避免类型契约漂移。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def trace_event_payload(event: Any) -> dict[str, Any]:
    """把 ``TraceEvent`` / model_dump 结果 / dict 统一成前端消费的 step 字段。"""
    if isinstance(event, Mapping):
        task = dict(event)
        detail = task.get("detail")
        return {
            "node": str(task.get("node") or ""),
            "layer": str(task.get("layer") or ""),
            "summary": str(task.get("summary") or ""),
            "detail": dict(detail) if isinstance(detail, Mapping) else {},
        }
    model_dump = getattr(event, "model_dump", None)
    if callable(model_dump):
        task = model_dump()
        detail = task.get("detail")
        return {
            "node": str(task.get("node") or ""),
            "layer": str(task.get("layer") or ""),
            "summary": str(task.get("summary") or ""),
            "detail": dict(detail) if isinstance(detail, Mapping) else {},
        }
    return {
        "node": str(getattr(event, "node", "") or ""),
        "layer": str(getattr(event, "layer", "") or ""),
        "summary": str(getattr(event, "summary", "") or ""),
        "detail": dict(getattr(event, "detail", {}) or {}),
    }
