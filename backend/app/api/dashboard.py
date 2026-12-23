"""驾驶舱数据 API。

GET /api/v1/dashboard/kpis      指标卡
GET /api/v1/dashboard/trend     趋势（query metric_id）
GET /api/v1/dashboard/anomalies 异常事件流
GET /api/v1/dashboard/heatmap   区域热力
GET /api/v1/dashboard/subscriptions 订阅渠道
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response

from app.api.envelope import envelope
from app.common.errors import ApiError
from app.services import dashboard, data_source

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/source")
async def source(request: Request) -> dict:
    return envelope(data_source.status(), request)


@router.get("/kpis")
async def kpis(request: Request, response: Response) -> dict:
    try:
        data, meta = data_source.kpis()
        response.headers["X-Data-Source"] = meta["source"]
        if meta.get("degraded_metrics"):
            response.headers["X-Degraded-Metrics"] = ",".join(meta["degraded_metrics"])
        return envelope(data, request)
    except FileNotFoundError as exc:
        raise ApiError("snapshot_missing", str(exc), layer="tool", status_code=503)
    except Exception as exc:
        raise ApiError(
            "project_one_unavailable",
            f"项目一 KPI 数据源不可用：{type(exc).__name__}",
            retryable=True,
            layer="interface",
            status_code=503,
        ) from exc


@router.get("/trend")
async def trend(request: Request, response: Response, metric_id: str = Query(default="ticket_count"), days: int = Query(default=30, ge=1, le=180)) -> dict:
    try:
        data, meta = data_source.trend(metric_id, days)
        response.headers["X-Data-Source"] = meta["source"]
        return envelope(data, request)
    except FileNotFoundError as exc:
        raise ApiError("snapshot_missing", str(exc), layer="tool", status_code=503)


@router.get("/anomalies")
async def anomalies(request: Request, limit: int = Query(default=20, ge=1, le=100)) -> dict:
    return envelope(dashboard.get_anomalies(limit), request)


@router.get("/heatmap")
async def heatmap(request: Request, response: Response, metric_id: str = Query(default="ticket_count")) -> dict:
    try:
        data, meta = data_source.heatmap(metric_id)
        response.headers["X-Data-Source"] = meta["source"]
        return envelope(data, request)
    except FileNotFoundError as exc:
        raise ApiError("snapshot_missing", str(exc), layer="tool", status_code=503)


@router.get("/subscriptions")
async def subscriptions(request: Request) -> dict:
    return envelope(dashboard.get_subscription_channels(), request)
