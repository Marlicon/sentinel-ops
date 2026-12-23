"""评测台 API：汇总、门禁四连、失败分布与基线采纳。"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.api.envelope import envelope
from app.eval import gates, service
from app.security.auth import require_permission, resolve_actor

router = APIRouter(prefix="/eval", tags=["eval"])


@router.get("/summary")
def get_summary(request: Request) -> dict:
    return envelope(service.summary(), request)


@router.get("/gates")
def get_gates(request: Request) -> dict:
    return envelope(gates.check_all(record_decision=False), request)


@router.post("/gates/check")
def run_gates(request: Request) -> dict:
    require_permission(request, "eval")
    return envelope(gates.check_all(record_decision=True), request)


@router.get("/decisions")
def get_decisions(request: Request) -> dict:
    return envelope({"items": gates.decisions()}, request)


@router.get("/agentic")
def get_agentic(request: Request) -> dict:
    """agentic 双轨评测：模型 tool-calling 循环的指标与确定性基线对照。"""
    return envelope(service.agentic_summary(), request)


@router.get("/external")
def get_external(request: Request) -> dict:
    """外部方法基线：裸模型与通用 RAG 同题对照。"""
    return envelope(service.external_summary(), request)


@router.get("/refusal")
def get_refusal(request: Request) -> dict:
    """归因拒答与澄清题：引擎当前表现及 LLM 对照。"""
    return envelope(service.refusal_summary(), request)


@router.get("/rag")
def get_rag(request: Request) -> dict:
    """块级检索评测：recall/MRR/引用正确率与分块、重排、向量权重消融。"""
    return envelope(service.rag_summary(), request)


class AdoptRequest(BaseModel):
    actor: str = "operator"
    reason: str = ""


@router.post("/baseline/adopt")
def adopt_baseline(payload: AdoptRequest, request: Request) -> dict:
    require_permission(request, "eval")
    return envelope(service.adopt_baseline(resolve_actor(request, payload.actor)), request)
