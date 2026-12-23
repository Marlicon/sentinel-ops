"""项目一 API 适配器（full 模式数据源开关）。

只读查询与工单写入都走项目一通用接口；状态机、SLA、投递机制仍归属项目一。
失败不抛到前端：调用方降级到快照并标注 source=snapshot/degraded。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from threading import Lock
from time import monotonic
from urllib.parse import quote
from uuid import uuid4

import httpx

from app.common.trace import get_trace_id
from app.config import settings
from app.security.auth import current_project_one_token

KPI_METRICS = [
    ("sales_order_count", "销售订单数", "笔"),
    ("ticket_count", "服务工单量", "单"),
    ("ticket_sla_breach_rate", "SLA 超期率", "%"),
    ("ticket_satisfaction_avg", "满意度均分", "分"),
]

_SERVICE_TOKENS: dict[str, tuple[str, float]] = {}
_SERVICE_TOKEN_LOCK = Lock()


def _service_credentials(service: str) -> tuple[str, str]:
    if service == "write":
        return (
            settings.project_one_agent_writer_username.strip(),
            settings.project_one_agent_writer_password,
        )
    return (
        settings.project_one_agent_reader_username.strip(),
        settings.project_one_agent_reader_password,
    )


def _service_token(service: str) -> str | None:
    """服务账号登录与缓存；配置了凭据就 fail-closed，不静默回退静态 token。"""
    username, password = _service_credentials(service)
    if not username or not password:
        return None
    now = monotonic()
    with _SERVICE_TOKEN_LOCK:
        cached = _SERVICE_TOKENS.get(service)
        if cached and cached[1] > now:
            return cached[0]
        data = login(username, password)
        token = str(data.get("token") or "").strip()
        if not token:
            raise ValueError("project one service login returned no token")
        _SERVICE_TOKENS[service] = (
            token,
            now + max(60, settings.project_one_service_token_ttl_seconds),
        )
        return token


def _clear_service_tokens() -> None:
    with _SERVICE_TOKEN_LOCK:
        _SERVICE_TOKENS.clear()


def _client(token: str | None = None, *, service: str = "read") -> httpx.Client:
    # 浏览器会话优先使用项目一签发的用户令牌，让项目一按真实操作者做 RBAC/租户校验；
    # 后台任务或 lite 模式才回退到配置里的服务令牌。
    effective = current_project_one_token()
    if not effective:
        effective = _service_token(service)
    if not effective:
        fallback = (
            settings.project_one_write_token if service == "write"
            else settings.project_one_read_token
        )
        effective = token or fallback
    effective = (effective or "").strip()
    # 项目一 Sa-Token 的 tokenName=Authorization，值为裸 token；空 token 不拼非法 header。
    headers = {"X-Request-Id": get_trace_id()}
    if effective:
        headers["Authorization"] = effective
    return httpx.Client(
        base_url=settings.project_one_base_url.rstrip("/"),
        timeout=15.0,
        headers=headers,
    )


def _data(response: httpx.Response) -> object:
    response.raise_for_status()
    payload = response.json()
    return payload.get("data", payload)


def health() -> dict:
    """项目一 API 网关健康端点是 Spring Boot Actuator 的 /actuator/health。"""
    with _client() as client:
        response = client.get("/actuator/health")
        response.raise_for_status()
        payload = response.json()
        return {"ok": payload.get("status") == "UP", "detail": payload}


def login(username: str, password: str) -> dict:
    """项目一账号登录；返回 token 与用户身份供项目二建立服务端会话。"""
    headers = {"X-Request-Id": get_trace_id()}
    with httpx.Client(
        base_url=settings.project_one_base_url.rstrip("/"),
        timeout=10.0,
        headers=headers,
    ) as client:
        response = client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": password},
        )
        response.raise_for_status()
        payload = response.json()
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        raise TypeError("invalid project one login response")
    return data


def list_metrics() -> list[dict]:
    with _client() as client:
        return list(_data(client.get("/api/v1/metrics")) or [])


def query_metric(
    metric_id: str,
    start: str,
    end: str,
    group_by: list[str] | None = None,
    filters: list[dict] | None = None,
    limit: int = 1000,
) -> list[dict]:
    """项目一 /api/v1/queries：返回降维后的 rows 与口径版本。"""
    body = {
        "requestId": uuid4().hex,
        "metricId": metric_id,
        "groupBy": group_by or [],
        "filters": filters or [],
        "timeRange": {"start": start, "end": end},
        "limit": limit,
    }
    with _client() as client:
        result = _data(client.post("/api/v1/queries", json=body))
    return list(result.get("rows", [])) if isinstance(result, dict) else []


def runtime_anomalies() -> list[dict]:
    """项目一持有的运行态异常事件；返回结构与项目二 runtime_anomalies 对齐。"""
    with _client() as client:
        result = _data(client.get("/api/v1/agent/runtime-anomalies"))
    return list(result) if isinstance(result, list) else []


def analytics_latest_date() -> str:
    """项目一部分析数据集最新指标日期（YYYY-MM-DD）。"""
    with _client() as client:
        result = _data(client.get("/api/v1/agent/analytics/latest-date"))
    if not isinstance(result, dict):
        return ""
    return str(result.get("latest_stat_date") or "")


def metric_series(metric_id: str, days: int = 30) -> list[dict]:
    """项目一指标日序列；只保留最近 days 个有数据的日期。"""
    latest = analytics_latest_date()
    if not latest:
        return []
    start = (date.fromisoformat(latest) - timedelta(days=max(days - 1, 0))).isoformat()
    rows = query_metric(
        metric_id, start, latest, group_by=["stat_date"], limit=10000
    )
    points = []
    for row in rows:
        value = row.get("total")
        if isinstance(value, (int, float)):
            points.append({"date": str(row.get("stat_date", "")), "value": round(float(value), 4)})
    points.sort(key=lambda item: item["date"])
    return points[-days:]


def metric_heatmap(metric_id: str = "ticket_count") -> list[dict]:
    """按项目一最新数据日期取最近 30 天的区域热力。"""
    latest = analytics_latest_date()
    if not latest:
        return []
    start = (date.fromisoformat(latest) - timedelta(days=29)).isoformat()
    region_rows = query_metric(metric_id, start, latest, group_by=["region"], limit=1000)
    return [
        {"region": row.get("region"), "value": round(float(row.get("total") or 0.0), 2)}
        for row in region_rows
    ]


def _metric_value(rows: list[dict]) -> float:
    """从项目一结果行中提取数值列；指标 SQL 的聚合别名不固定。"""
    total = 0.0
    count = 0
    for row in rows:
        picked = False
        for key in ("value", "total", "metric_value", "amount", "cnt"):
            value = row.get(key)
            if isinstance(value, (int, float)):
                total += float(value)
                count += 1
                picked = True
                break
        if picked:
            continue
        # 项目一原生指标使用 order_count / ticket_count / contract_amount 等别名。
        for key, value in row.items():
            # 无分组时模板 SELECT 1, ... GROUP BY 1，跳过这个占位列。
            if key == "1":
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total += float(value)
                count += 1
                break
    return round(total / count, 4) if count else 0.0


def kpi_rows() -> tuple[list[dict], list[str]]:
    """逐指标读取项目一；缺失指标单独列出，由调用方按指标降级。"""
    end = datetime.now().date()
    start = end - timedelta(days=7)
    result = []
    failed = []
    for metric_id, label, unit in KPI_METRICS:
        try:
            rows = query_metric(metric_id, start.isoformat(), end.isoformat())
        except Exception:  # noqa: BLE001 - 单个指标失败只降级该指标
            failed.append(metric_id)
            continue
        value = _metric_value(rows)
        if unit == "%" and value <= 1:
            value = round(value * 100, 2)
        result.append({"metric_id": metric_id, "label": label, "value": value, "unit": unit})
    return result, failed


def kpis() -> list[dict]:
    rows, failed = kpi_rows()
    if failed:
        raise RuntimeError(f"project one KPI metrics unavailable: {failed}")
    return rows


def tickets(status: str | None = None, limit: int = 20) -> list[dict]:
    params = {"page": 1, "pageSize": min(limit, 100)}
    if status:
        params["status"] = status
    with _client() as client:
        result = _data(client.get("/api/v1/tickets", params=params))
    if isinstance(result, dict):
        return list(result.get("records") or result.get("list") or result.get("items") or [])
    return list(result or [])


def all_tickets(
    *,
    enterprise_id: int | None = None,
    contract_id: int | None = None,
    status: str | None = None,
    max_pages: int = 50,
) -> list[dict]:
    """分页读取项目一工单；合同联动/报告需要完整集合时使用。"""
    items: list[dict] = []
    for page in range(1, max_pages + 1):
        params: dict[str, object] = {"page": page, "pageSize": 100}
        if enterprise_id is not None:
            params["enterpriseId"] = enterprise_id
        if contract_id is not None:
            params["contractId"] = contract_id
        if status:
            params["status"] = status
        with _client() as client:
            result = _data(client.get("/api/v1/tickets", params=params))
        if isinstance(result, dict):
            batch = list(result.get("records") or result.get("list") or result.get("items") or [])
            total = result.get("total")
        else:
            batch = list(result or [])
            total = None
        items.extend(batch)
        if not batch or len(batch) < 100:
            break
        if total is not None and len(items) >= int(total):
            break
    return items


def contract(contract_no: str) -> dict:
    """按合同号读取项目一合同，供合同成本/报告联动切换数据源。"""
    value = str(contract_no).strip()
    if not value:
        raise ValueError("contract_no must not be empty")
    with _client() as client:
        result = _data(client.get(f"/api/v1/contracts/by-no/{quote(value, safe='')}"))
    return result if isinstance(result, dict) else {}


def ticket(ticket_id: str) -> dict:
    """项目一单张工单详情：状态、SLA、满意度等业务事实以项目一为准。"""
    value = str(ticket_id).strip()
    if not value.isdigit() or len(value) > 20:
        raise ValueError("invalid project one ticket id")
    with _client() as client:
        result = _data(client.get(f"/api/v1/tickets/{value}"))
    return result if isinstance(result, dict) else {}


def create_ticket(payload: dict, idempotency_key: str) -> str:
    with _client(service="write") as client:
        result = _data(client.post(
            "/api/v1/tickets",
            json=payload,
            headers={"Idempotency-Key": idempotency_key},
        ))
    ticket_id = (result.get("id") or result.get("ticketId")) if isinstance(result, dict) else None
    if not ticket_id:
        raise ValueError("project one ticket create returned no ticket id")
    return str(ticket_id)
