"""合同库 API（批次二 T007）。

- ``POST /contracts/upload``：上传 PDF/DOCX，解析通过才登记版本；
- ``GET /contracts``：合同列表，带版本数与最新版本；
- ``GET /contracts/{contract_no}``：合同详情与全部版本；
- ``GET /contracts/{contract_no}/versions/{version}``：版本详情（条款 + 表格 + 解析状态）；
- ``GET /contracts/{contract_no}/versions/{version}/clauses/{clause_no}``：条款预览；
- ``PATCH /contracts/{contract_no}/versions/{version}/clauses/{clause_no}``：人工校正条款（留痕）；
- ``GET /contracts/{contract_no}/versions/{version}/clauses/{clause_no}/reviews``：校正记录；
- ``GET /contracts/{contract_no}/versions/{version}/file``：原始文件流，供前端按页渲染原文；
- ``GET /contracts/{contract_no}/versions/{version}/pages/{page}``：该页条款与表格坐标；
- ``GET /contracts/{contract_no}/applicable``：按业务日期解析适用版本。

上传用同步端点：解析是 CPU/IO 阻塞操作，交给线程池执行，不占事件循环。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.api.envelope import envelope
from app.common.errors import ApiError
from app.contracts import service
from app.security.auth import current_enterprise_tenant, require_permission, resolve_actor

router = APIRouter(prefix="/contracts", tags=["contracts"])


def _tenant_for_read(requested: str | None) -> str | None:
    """企业用户只能查看本企业合同；平台角色保留按租户筛选/全量查看能力。"""
    return current_enterprise_tenant() or requested


def _tenant_for_write(requested: str) -> str:
    return current_enterprise_tenant() or requested or "default"


def _assert_contract_visible(contract_no: str) -> None:
    tenant = current_enterprise_tenant()
    if not tenant:
        return
    document = service.get_document(contract_no)
    if str(document.get("tenant")) != tenant:
        raise ApiError(
            "CONTRACT_NOT_FOUND",
            f"合同 {contract_no} 不存在",
            status_code=404,
            layer="retrieve",
        )


class ClausePatch(BaseModel):
    """人工校正请求体：只传要改的字段，不传的保持原值。"""

    text: str | None = None
    page: int | None = Field(default=None, ge=1)
    clause_no: str | None = None
    article_no: int | None = Field(default=None, ge=0)
    article_title: str | None = None
    actor: str = "operator"
    note: str = ""


@router.post("/upload")
def upload(
    request: Request,
    file: Annotated[UploadFile, File()],
    tenant: Annotated[str, Form()] = "default",
    actor: Annotated[str, Form()] = "operator",
    customer_id: Annotated[str | None, Form()] = None,
) -> dict:
    require_permission(request, "contracts")
    size = getattr(file, "size", None)
    if size is not None and size > service.MAX_UPLOAD_BYTES:
        raise ApiError(
            "FILE_TOO_LARGE",
            f"文件超过 {service.MAX_UPLOAD_BYTES // (1024 * 1024)}MB 上限",
            status_code=413,
            layer="retrieve",
            details={"size": size, "limit": service.MAX_UPLOAD_BYTES},
        )
    content = file.file.read()
    actor = resolve_actor(request, actor)
    scoped_tenant = current_enterprise_tenant()
    effective_tenant = _tenant_for_write(tenant)
    effective_customer = scoped_tenant or customer_id
    result = service.ingest(
        file.filename or "",
        content,
        tenant=effective_tenant,
        actor=actor,
        customer_id=effective_customer,
    )
    return envelope(result, request)


@router.get("")
def list_contracts(
    request: Request, q: str = "", tenant: str | None = None, limit: int = 50
) -> dict:
    return envelope(
        service.list_documents(q=q, tenant=_tenant_for_read(tenant), limit=limit),
        request,
    )


@router.delete("/{contract_no}")
def delete_contract(contract_no: str, request: Request) -> dict:
    require_permission(request, "contracts_delete")
    _assert_contract_visible(contract_no)
    actor = resolve_actor(request, "operator")
    result = service.delete_contract(
        contract_no,
        actor=actor,
        tenant=current_enterprise_tenant(),
        trace_id=getattr(request.state, "trace_id", None),
    )
    return envelope(result, request)


@router.get("/{contract_no}")
def get_contract(contract_no: str, request: Request) -> dict:
    _assert_contract_visible(contract_no)
    return envelope({"document": service.get_document(contract_no)}, request)


@router.get("/{contract_no}/applicable")
def get_applicable(contract_no: str, request: Request, date: str = "") -> dict:
    if not date:
        raise ApiError("INVALID_BUSINESS_DATE", "缺少业务日期参数 date", status_code=400, layer="retrieve")
    _assert_contract_visible(contract_no)
    return envelope(service.resolve_applicable(contract_no, date), request)


@router.get("/{contract_no}/versions/{version}")
def get_version(contract_no: str, version: str, request: Request) -> dict:
    _assert_contract_visible(contract_no)
    return envelope({"version": service.get_version(contract_no, version)}, request)


@router.get("/{contract_no}/versions/{version}/clauses/{clause_no}")
def get_clause(contract_no: str, version: str, clause_no: str, request: Request) -> dict:
    _assert_contract_visible(contract_no)
    return envelope({"clause": service.get_clause(contract_no, version, clause_no)}, request)


@router.patch("/{contract_no}/versions/{version}/clauses/{clause_no}")
def patch_clause(
    contract_no: str, version: str, clause_no: str, body: ClausePatch, request: Request
) -> dict:
    require_permission(request, "contracts")
    _assert_contract_visible(contract_no)
    actor = resolve_actor(request, body.actor)
    result = service.update_clause(
        contract_no,
        version,
        clause_no,
        text=body.text,
        page=body.page,
        new_clause_no=body.clause_no,
        article_no=body.article_no,
        article_title=body.article_title,
        actor=actor,
        note=body.note,
    )
    return envelope(result, request)


@router.get("/{contract_no}/versions/{version}/clauses/{clause_no}/reviews")
def list_clause_reviews(
    contract_no: str, version: str, clause_no: str, request: Request
) -> dict:
    _assert_contract_visible(contract_no)
    return envelope(service.list_clause_reviews(contract_no, version, clause_no), request)


@router.get("/{contract_no}/versions/{version}/file")
def get_version_file(contract_no: str, version: str, request: Request) -> FileResponse:
    """返回原始文件流。这里不走 envelope：pdf.js 要的是真字节流，不是 JSON。"""
    _assert_contract_visible(contract_no)
    path, name = service.get_source_file(contract_no, version)
    media_type = (
        "application/pdf" if path.suffix.lower() == ".pdf"
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    return FileResponse(path, media_type=media_type, filename=name)


@router.get("/{contract_no}/versions/{version}/pages/{page}")
def get_page(contract_no: str, version: str, page: int, request: Request) -> dict:
    if page < 1:
        raise ApiError("INVALID_PAGE", "页码需为正整数", status_code=400, layer="retrieve")
    _assert_contract_visible(contract_no)
    return envelope(service.get_page_annotations(contract_no, version, page), request)
