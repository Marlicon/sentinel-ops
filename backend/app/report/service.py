"""报告编排服务（批次三 T018）。

一条链路：采集冻结快照 → 装配章节 → 解析证据附录 → 落库 → 按需渲染导出。
编排层不做业务判断，只保证顺序和幂等：同一时间窗重复生成得到同一个报告号，
同一份报告重复导出得到同一条导出记录。

导出门禁：附录里有解析不到的引用时拒绝导出。宁可让运营去补数据，
也不把一份带着悬空引用的报告发给客户。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from app.common.errors import ApiError
from app.contracts import service as contract_service
from app.report import store as report_store
from app.report.attribution import build_attribution_report
from app.report.evidence import resolve_evidence
from app.report.gates import failed_gates
from app.report.monthly import build_monthly_report
from app.report.render.docx import render_docx
from app.report.render.markdown import render_markdown
from app.report.schema import (
    ATTRIBUTION_TEMPLATE_ID,
    MONTHLY_TEMPLATE_ID,
    ReportDoc,
)
from app.report.snapshot import collect_snapshot, default_period
from app.security.auth import current_enterprise_tenant

FORMATS: dict[str, tuple[str, str]] = {
    "markdown": (".md", "text/markdown; charset=utf-8"),
    "docx": (
        ".docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
}


def create_report(
    *,
    template_id: str = MONTHLY_TEMPLATE_ID,
    period_start: str | None = None,
    period_end: str | None = None,
    case_id: str | None = None,
    contract_no: str | None = None,
    unavailable_minutes: dict[str, int] | None = None,
    session_id: str | None = None,
    trace_id: str | None = None,
    generated_by: str = "system",
    tenant: str | None = None,
) -> ReportDoc:
    """生成并落库一份报告，返回完整 ``ReportDoc``（含附录与未解析引用）。"""
    if not period_start or not period_end:
        period_start, period_end = default_period()
    effective_tenant = tenant or current_enterprise_tenant() or "platform"

    contract_store = contract_service.get_store()
    try:
        snapshot = collect_snapshot(
            period_start,
            period_end,
            store=contract_store,
            unavailable_minutes=unavailable_minutes,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise ApiError(
            "REPORT_SNAPSHOT_UNAVAILABLE",
            str(exc),
            status_code=409,
            layer="retrieve",
            details={"period_start": period_start, "period_end": period_end},
        ) from exc

    if template_id == MONTHLY_TEMPLATE_ID:
        doc = build_monthly_report(
            snapshot,
            generated_by=generated_by,
            session_id=session_id,
            trace_id=trace_id,
        )
    elif template_id == ATTRIBUTION_TEMPLATE_ID:
        if not case_id:
            raise ApiError(
                "REPORT_CASE_REQUIRED",
                "单异常归因报告必须指定 case_id",
                status_code=400,
                layer="plan",
            )
        try:
            doc = build_attribution_report(
                snapshot,
                case_id,
                contract_no=contract_no,
                generated_by=generated_by,
                session_id=session_id,
                trace_id=trace_id,
            )
        except ValueError as exc:
            raise ApiError(
                "REPORT_CASE_NOT_IN_PERIOD",
                str(exc),
                status_code=404,
                layer="plan",
                details={"case_id": case_id, "period": snapshot["period"]},
            ) from exc
    else:
        raise ApiError(
            "REPORT_TEMPLATE_UNKNOWN",
            f"未知模板 {template_id}",
            status_code=400,
            layer="plan",
            details={"template_id": template_id},
        )

    resolve_evidence(doc, snapshot, store=contract_store)
    if effective_tenant != "platform":
        doc = doc.model_copy(update={"report_id": f"T{effective_tenant}-{doc.report_id}"})
    report_store.save_doc(doc, tenant=effective_tenant)
    return doc


def get_report(report_id: str, tenant: str | None = None) -> ReportDoc:
    scope = tenant if tenant is not None else current_enterprise_tenant()
    doc = report_store.get_doc(report_id, tenant=scope)
    if doc is None:
        raise ApiError(
            "REPORT_NOT_FOUND",
            f"报告 {report_id} 不存在",
            status_code=404,
            layer="retrieve",
        )
    return doc


def list_reports(
    *, template_id: str | None = None, limit: int = 50, tenant: str | None = None
) -> list[dict[str, Any]]:
    scope = tenant if tenant is not None else current_enterprise_tenant()
    return report_store.list_docs(template_id=template_id, limit=limit, tenant=scope)


def list_exports(report_id: str, tenant: str | None = None) -> list[dict[str, Any]]:
    get_report(report_id, tenant=tenant)  # 报告不存在时给出 404，而不是空列表
    return report_store.list_exports(report_id)


def export_report(
    report_id: str, fmt: str, *, created_by: str = "system", tenant: str | None = None
) -> dict[str, Any]:
    """渲染并登记一次导出。同报告同格式同指纹重复调用返回原记录。"""
    if fmt not in FORMATS:
        raise ApiError(
            "REPORT_FORMAT_UNSUPPORTED",
            f"不支持的导出格式 {fmt}",
            status_code=400,
            layer="tool",
            details={"supported": sorted(FORMATS)},
        )

    doc = get_report(report_id, tenant=tenant)
    failures = failed_gates(doc)
    if failures:
        # 有悬空引用时沿用既有错误码，前端据此提示「先补数据」；其余门禁失败单独报。
        reason = "REPORT_EVIDENCE_UNRESOLVED" if doc.unresolved_refs else "REPORT_GATE_FAILED"
        message = (
            f"报告有 {len(doc.unresolved_refs)} 条引用无法解析，拒绝导出"
            if doc.unresolved_refs
            else "报告未通过导出门禁：" + "；".join(item.detail for item in failures)
        )
        raise ApiError(
            reason,
            message,
            status_code=409,
            layer="verify",
            details={
                "unresolved_refs": doc.unresolved_refs,
                "failures": [
                    {"name": item.name, "detail": item.detail, **item.data} for item in failures
                ],
            },
        )

    existing = report_store.find_export(report_id, fmt, doc.snapshot_digest)
    if existing and Path(existing["file_path"]).is_file():
        return {**existing, "reused": True}

    suffix, _ = FORMATS[fmt]
    file_name = f"{report_id}{suffix}"
    path = report_store.export_path(file_name)
    if fmt == "markdown":
        path.write_text(render_markdown(doc), encoding="utf-8")
    else:
        render_docx(doc, path)

    payload = path.read_bytes()
    record = report_store.record_export(
        export_id=f"EXP-{report_id}-{fmt}-{doc.snapshot_digest[:6]}",
        report_id=report_id,
        fmt=fmt,
        snapshot_digest=doc.snapshot_digest,
        file_name=file_name,
        file_path=str(path),
        file_sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
        created_by=created_by,
    )
    return {**record, "reused": False}


def get_export(export_id: str, tenant: str | None = None) -> dict[str, Any]:
    record = report_store.get_export(export_id)
    if record is None:
        raise ApiError(
            "REPORT_EXPORT_NOT_FOUND",
            f"导出记录 {export_id} 不存在",
            status_code=404,
            layer="retrieve",
        )
    scope = tenant if tenant is not None else current_enterprise_tenant()
    if scope is not None and report_store.get_doc(record["report_id"], tenant=scope) is None:
        raise ApiError(
            "REPORT_EXPORT_NOT_FOUND",
            f"导出记录 {export_id} 不存在",
            status_code=404,
            layer="retrieve",
        )
    return record


def media_type(fmt: str) -> str:
    return FORMATS[fmt][1]
