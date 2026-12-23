"""监控报告 API（批次三 T018）。

- ``POST /reports``：按模板与时间窗生成报告（冻结快照 → 章节 → 证据附录 → 落库）；
- ``GET /reports``：报告列表，带快照指纹与引用覆盖率，用于版本回溯；
- ``GET /reports/{report_id}``：完整报告，含附录与未解析引用；
- ``POST /reports/{report_id}/exports``：导出 Markdown/DOCX，同指纹幂等；
- ``GET /reports/{report_id}/exports``：导出记录；
- ``GET /reports/{report_id}/exports/{export_id}/download``：文件流（不走统一包装）。

导出文件是二进制流，直接返回 ``FileResponse``；其余端点走统一 envelope。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.api.envelope import envelope
from app.common.errors import ApiError
from app.report import service
from app.report.schema import ATTRIBUTION_TEMPLATE_ID, MONTHLY_TEMPLATE_ID, ReportDoc
from app.security.auth import current_enterprise_tenant, require_permission, resolve_actor

router = APIRouter(prefix="/reports", tags=["reports"])


class CreateReportRequest(BaseModel):
    template_id: str = Field(default=MONTHLY_TEMPLATE_ID)
    period_start: str | None = Field(default=None, description="缺省取上一个完整自然月")
    period_end: str | None = None
    case_id: str | None = Field(default=None, description=f"{ATTRIBUTION_TEMPLATE_ID} 必填")
    contract_no: str | None = None
    unavailable_minutes: dict[str, int] | None = Field(
        default=None, description="经确认的系统不可用分钟数；缺省则赔付标为未测算"
    )
    session_id: str | None = None
    generated_by: str = "system"


class ExportRequest(BaseModel):
    format: Literal["markdown", "docx"] = "docx"
    created_by: str = "system"


def _doc_payload(doc: ReportDoc) -> dict[str, Any]:
    return doc.model_dump()


def _export_payload(record: dict[str, Any]) -> dict[str, Any]:
    """对外不暴露服务器路径，只给下载地址。"""
    return {
        "export_id": record["export_id"],
        "report_id": record["report_id"],
        "format": record["format"],
        "snapshot_digest": record["snapshot_digest"],
        "file_name": record["file_name"],
        "file_sha256": record["file_sha256"],
        "bytes": record["bytes"],
        "created_at": record["created_at"],
        "created_by": record["created_by"],
        "reused": record.get("reused", False),
        "download_url": f"/api/v1/reports/{record['report_id']}/exports/{record['export_id']}/download",
    }


@router.post("")
def create_report(request: Request, body: CreateReportRequest) -> dict:
    require_permission(request, "reports")
    generated_by = resolve_actor(request, body.generated_by)
    doc = service.create_report(
        template_id=body.template_id,
        period_start=body.period_start,
        period_end=body.period_end,
        case_id=body.case_id,
        contract_no=body.contract_no,
        unavailable_minutes=body.unavailable_minutes,
        session_id=body.session_id,
        trace_id=getattr(request.state, "trace_id", None),
        generated_by=generated_by,
        tenant=current_enterprise_tenant(),
    )
    return envelope(_doc_payload(doc), request)


@router.get("")
def list_reports(
    request: Request,
    template_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    require_permission(request, "reports")
    items = service.list_reports(
        template_id=template_id, limit=limit, tenant=current_enterprise_tenant()
    )
    return envelope({"items": items, "total": len(items)}, request)


@router.get("/{report_id}")
def get_report(request: Request, report_id: str) -> dict:
    require_permission(request, "reports")
    return envelope(_doc_payload(service.get_report(report_id, tenant=current_enterprise_tenant())), request)


@router.post("/{report_id}/exports")
def create_export(request: Request, report_id: str, body: ExportRequest) -> dict:
    require_permission(request, "reports")
    created_by = resolve_actor(request, body.created_by)
    record = service.export_report(
        report_id, body.format, created_by=created_by, tenant=current_enterprise_tenant()
    )
    return envelope(_export_payload(record), request)


@router.get("/{report_id}/exports")
def list_exports(request: Request, report_id: str) -> dict:
    require_permission(request, "reports")
    items = [
        _export_payload(record)
        for record in service.list_exports(report_id, tenant=current_enterprise_tenant())
    ]
    return envelope({"items": items, "total": len(items)}, request)


@router.get("/{report_id}/exports/{export_id}/download")
def download_export(request: Request, report_id: str, export_id: str) -> FileResponse:
    require_permission(request, "reports")
    record = service.get_export(export_id, tenant=current_enterprise_tenant())
    if record["report_id"] != report_id:
        raise ApiError(
            "REPORT_EXPORT_MISMATCH",
            "导出记录不属于该报告",
            status_code=404,
            layer="retrieve",
        )
    path = Path(record["file_path"])
    if not path.is_file():
        raise ApiError(
            "REPORT_EXPORT_FILE_MISSING",
            "导出文件已不存在，请重新导出",
            status_code=409,
            layer="retrieve",
            details={"export_id": export_id},
        )
    return FileResponse(
        path=str(path),
        filename=record["file_name"],
        media_type=service.media_type(record["format"]),
    )
