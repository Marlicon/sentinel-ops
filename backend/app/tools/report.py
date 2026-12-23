"""会话内一句话生成报告：薄封装现有报告编排服务。

报告快照、幂等、证据门禁、租户、导出全部复用 ``app.report.service.create_report``，
本工具只负责参数校验、把报告压缩成会话工件卡载荷，并返回结构化结果。
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.common.errors import ApiError, new_trace_id

logger = logging.getLogger(__name__)

class GenerateReportArgs(BaseModel):
    """一句话报告的受限入参；不接收生成后的正文、快照或任意外部路径。"""

    model_config = ConfigDict(extra="forbid")

    template_id: Literal["monthly_service", "single_attribution"] = Field(
        default="monthly_service",
        description="monthly_service=运营月报（默认）；single_attribution=单异常归因报告",
    )
    period_start: str | None = Field(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="统计开始日 YYYY-MM-DD；不确定/要求本月时留空，由服务端取最近完整自然月",
    )
    period_end: str | None = Field(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="统计结束日 YYYY-MM-DD；不确定/要求本月时留空",
    )
    case_id: str | None = Field(
        default=None, min_length=3,
        description="仅 single_attribution 必填：异常 case_id",
    )
    contract_no: str | None = Field(
        default=None, pattern=r"^CT-\d{5}$",
        description="可选：月报聚焦的合同号；用户未提及时留空",
    )


def generate_report(args: GenerateReportArgs, context: Any) -> dict[str, Any]:
    """调用报告服务并返回 report 工件卡数据；错误以结构化 reason 返回。"""
    from app.report import service as report_service
    from app.report.cards import report_card_payload

    try:
        doc = report_service.create_report(
            template_id=args.template_id,
            period_start=args.period_start,
            period_end=args.period_end,
            case_id=args.case_id,
            contract_no=args.contract_no,
            session_id=getattr(context, "session_id", None) or None,
            trace_id=getattr(context, "trace_id", None) or None,
            generated_by="chat",
        )
    except ApiError as exc:
        return {
            "ok": False,
            "reason": exc.reason,
            "message": exc.message,
            "retryable": exc.retryable,
            "details": exc.details or {},
            "traceId": new_trace_id(),
            "layer": "报告",
        }
    except Exception as exc:
        logger.exception("Conversation report generation failed")
        return {
            "ok": False,
            "reason": f"REPORT_FAILED: {type(exc).__name__}",
            "message": "报告生成失败，请检查报告数据/时段是否可用后重试。",
            "retryable": False,
            "traceId": new_trace_id(),
            "layer": "报告",
        }

    return {
        "ok": True,
        "report_id": doc.report_id,
        "report": report_card_payload(doc),
        "evidence_refs": list(doc.cited_refs()[:20]),
        "traceId": new_trace_id(),
        "layer": "工具",
    }
