"""模型接入观测 API：配置状态与连通性探测（密钥不回显）。"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.envelope import envelope
from app.llm.client import LlmCallError, chat, status

router = APIRouter(prefix="/llm", tags=["llm"])


@router.get("/status")
def llm_status(request: Request) -> dict:
    return envelope(status(), request)


@router.post("/probe")
def llm_probe(request: Request) -> dict:
    """真实发一条最小请求验证密钥与端点；失败返回结构化原因。"""
    try:
        response = chat(
            "只回复 OK。",
            "连通性检查",
            feature="planner",
            max_tokens=16,
        )
    except LlmCallError as exc:
        return envelope({"ok": False, "error": str(exc), "config": status()}, request)
    return envelope({"ok": bool(response.text), "reply": response.text[:80], "usage": response.usage}, request)
