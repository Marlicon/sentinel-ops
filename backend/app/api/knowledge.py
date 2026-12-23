"""业务知识运营台 API：六类语料 CRUD、版本、灰度、影响面预览与回滚。"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.api.envelope import envelope
from app.common.errors import ApiError
from app.knowledge import overlay, service
from app.security.auth import require_permission, resolve_actor

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


@router.get("/status")
def get_status(request: Request) -> dict:
    return envelope(service.corpus_status(), request)


@router.get("/versions")
def get_versions(request: Request) -> dict:
    return envelope({"items": overlay.list_versions()}, request)


@router.get("/docs")
def get_docs(request: Request, kind: str | None = None, q: str = "", limit: int = 100) -> dict:
    return envelope(service.list_docs(kind, q, limit), request)


@router.get("/docs/{doc_id}")
def get_doc(doc_id: str, request: Request) -> dict:
    doc = service.get_doc(doc_id)
    if doc is None:
        raise ApiError("DOC_NOT_FOUND", "语料不存在", status_code=404, layer="检索")
    return envelope({"doc": doc}, request)


class PatchRequest(BaseModel):
    patch: dict = Field(default_factory=dict)
    actor: str = "operator"
    reason: str = ""
    gray_scope: dict | None = None


@router.post("/docs/{doc_id}/patch")
def patch_doc(doc_id: str, payload: PatchRequest, request: Request) -> dict:
    require_permission(request, "knowledge")
    actor = resolve_actor(request, payload.actor)
    result = service.patch_doc(doc_id, payload.patch, actor, payload.reason, payload.gray_scope)
    if not result.get("version"):
        raise ApiError("DOC_NOT_FOUND", "语料不存在", status_code=404, layer="检索")
    return envelope({"overlay_version": result["version"], "doc": service.get_doc(doc_id)}, request)


class AddRequest(BaseModel):
    doc: dict
    actor: str = "operator"
    reason: str = ""


@router.post("/docs")
def add_doc(payload: AddRequest, request: Request) -> dict:
    require_permission(request, "knowledge")
    actor = resolve_actor(request, payload.actor)
    result = service.add_doc(payload.doc, actor, payload.reason)
    return envelope({"overlay_version": result["version"], "doc": payload.doc}, request)


class ReasonRequest(BaseModel):
    actor: str = "operator"
    reason: str = ""


@router.post("/docs/{doc_id}/disable")
def disable_doc(doc_id: str, payload: ReasonRequest, request: Request) -> dict:
    require_permission(request, "knowledge")
    actor = resolve_actor(request, payload.actor)
    result = service.disable_doc(doc_id, actor, payload.reason)
    return envelope({"overlay_version": result["version"], "disabled": doc_id in result["disabled"]}, request)


class ImpactRequest(BaseModel):
    doc_id: str
    patch: dict = Field(default_factory=dict)


@router.post("/impact-preview")
def preview_impact(payload: ImpactRequest, request: Request) -> dict:
    # 影响面预览是只读推演，不产生知识版本，任何已认证角色可用。
    return envelope(service.preview_impact(payload.doc_id, payload.patch), request)


class RollbackRequest(BaseModel):
    actor: str = "operator"


@router.post("/versions/{version_id}/rollback")
def rollback(version_id: str, payload: RollbackRequest, request: Request) -> dict:
    require_permission(request, "knowledge")
    result = service.rollback(version_id, resolve_actor(request, payload.actor))
    if result is None:
        raise ApiError("VERSION_NOT_FOUND", "版本不存在", status_code=404, layer="治理")
    return envelope({"overlay_version": result["version"], "status": service.corpus_status()}, request)
