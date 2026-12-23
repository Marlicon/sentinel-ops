"""Harness 观测 API：trace 回放、状态观测、工具 hooks 与注入对抗集。"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.agent.hooks import hook_registry
from app.agent.session_registry import can_access
from app.api.envelope import envelope
from app.common.errors import ApiError
from app.harness import adversarial, memory, replay
from app.security.auth import current_enterprise_tenant

router = APIRouter(prefix="/harness", tags=["harness"])


@router.get("/replay/{session_id}")
def get_replay(session_id: str, request: Request) -> dict:
    _require_session(session_id)
    return envelope(replay.replay(session_id), request)


@router.get("/memory")
def get_memory(request: Request, session_id: str | None = None) -> dict:
    _require_session(session_id)
    return envelope(memory.layers(session_id), request)


@router.get("/hooks")
def get_hooks(request: Request) -> dict:
    """当前工具执行钩子清单（只读诊断；生产代码只注册内置项）。"""
    return envelope({
        "hooks": hook_registry.describe(),
        "scope": "tool execution; fail-closed",
        "model_configurable": False,
    }, request)


@router.get("/adversarial")
def get_adversarial(request: Request) -> dict:
    return envelope(adversarial.run_suite(), request)


class InjectRequest(BaseModel):
    text: str


@router.post("/adversarial/detect")
def detect_injection(payload: InjectRequest, request: Request) -> dict:
    hits = adversarial.detect(payload.text)
    return envelope({
        "text": payload.text,
        "blocked": bool(hits),
        "intercepts": [h.__dict__ for h in hits],
    }, request)


def _require_session(session_id: str | None) -> None:
    if session_id and not can_access(session_id, current_enterprise_tenant()):
        raise ApiError("SESSION_NOT_FOUND", "会话不存在", status_code=404, layer="会话")
