"""数据源开关：snapshot（lite）↔ project_one（full），失败自动降级到快照。"""

from __future__ import annotations

from datetime import datetime

from app.config import settings
from app.integrations import project_one
from app.services import dashboard


def status() -> dict:
    result = {
        "configured": settings.data_source,
        "effective": settings.data_source,
        "project_one_base_url": settings.project_one_base_url,
        "read_token_configured": bool(settings.project_one_read_token.strip()),
        "degraded": False,
    }
    if settings.data_source == "project_one":
        try:
            result["health"] = project_one.health().get("detail")
        except Exception as exc:  # noqa: BLE001 - 外部服务异常统一降级到快照

            result["health"] = f"{type(exc).__name__}: {exc}"
            result["effective"] = "snapshot"
            result["degraded"] = True
    return result


def trend(metric_id: str, days: int = 30) -> tuple[list[dict], dict]:
    if settings.data_source == "project_one":
        return project_one.metric_series(metric_id, days), {"source": "project_one"}
    return dashboard.get_trend(metric_id, days), {"source": "snapshot"}


def heatmap(metric_id: str = "ticket_count") -> tuple[list[dict], dict]:
    if settings.data_source == "project_one":
        return project_one.metric_heatmap(metric_id), {"source": "project_one"}
    return dashboard.get_heatmap(metric_id), {"source": "snapshot"}


def kpis() -> tuple[list[dict], dict]:
    """full 模式返回项目一指标；单指标失败时用占位卡降级并列出缺失项。"""
    meta = {"source": settings.data_source, "degraded": False}
    if settings.data_source == "project_one":
        rows, failed = project_one.kpi_rows()
        by_id = {item["metric_id"]: item for item in rows}
        ordered = [
            by_id.get(
                metric_id,
                {"metric_id": metric_id, "label": label, "value": None, "unit": unit},
            )
            for metric_id, label, unit in project_one.KPI_METRICS
        ]
        return ordered, {
            "source": "project_one",
            "degraded": bool(failed),
            "degraded_metrics": failed,
            "reason": "missing_metrics" if failed else None,
        }
    return dashboard.get_kpis(), meta


def tickets(limit: int = 20) -> tuple[list[dict], dict]:
    meta = {"source": settings.data_source, "degraded": False}
    if settings.data_source == "project_one":
        try:
            return project_one.tickets(limit=limit), meta
        except Exception as exc:  # noqa: BLE001 - 外部服务异常统一降级到快照

            meta = {"source": "snapshot", "degraded": True, "reason": type(exc).__name__}
    return dashboard.get_anomalies(limit), meta


def ticket_detail(ticket_id: str) -> tuple[dict | None, dict]:
    """full 模式下读项目一的权威工单；返回的 meta 显式说明来源与降级。"""
    if settings.data_source != "project_one":
        return None, {"source": "snapshot", "degraded": False, "reason": "snapshot_mode"}
    try:
        return project_one.ticket(ticket_id), {"source": "project_one", "degraded": False}
    except Exception as exc:  # noqa: BLE001 - 外部服务异常由调用方显式标注降级
        return None, {
            "source": "project_one",
            "degraded": True,
            "reason": type(exc).__name__,
            "message": str(exc),
        }


def business_sla(ticket: dict) -> dict | None:
    """把项目一工单的 slaDeadline 转成统一的 SLA 结构。"""
    deadline_raw = ticket.get("slaDeadline")
    if not deadline_raw:
        return None
    try:
        deadline = datetime.fromisoformat(str(deadline_raw))
    except ValueError:
        return None
    now = datetime.now(deadline.tzinfo) if deadline.tzinfo else datetime.now()
    remaining = int((deadline - now).total_seconds())
    return {
        "priority": ticket.get("priority"),
        "due_at": deadline_raw,
        "remaining_seconds": remaining,
        "breached": remaining < 0,
    }
