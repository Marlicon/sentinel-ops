"""监控快照采集器（批次三 T013）。

报告内容只来自这里采到的快照：一次采集、算 digest、渲染器不再查库。
同一时间窗重复采集得到同一份快照（采集时刻除外），导出幂等与版本回溯才站得住。

采集范围对应月度报告七章的数据来源：

- KPI 与趋势：``data/baseline_v2/sentinelops_data_v2.sqlite`` 的 ``agent_metric_daily``，
  口径取自 ``data/baseline_v2/catalog/metric_catalog.json``；
- 异常事件：``data/baseline_v2/runtime_anomalies.jsonl``（评测标注另存，不进入运行态报告）；
- 合同 SLA 与赔付：合同库 + 快照工单，条款引用走既有 ACL 检索，不绕过权限；
- 整改进展：``data/actions.db`` 的整改单与有效性四闸门。

拿不到的东西一律显式标成缺口（例如没有经确认的不可用时长就不测算赔付），
不用近似值顶替——报告里一个编出来的金额比少一个数字危险得多。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.actions import store as action_store
from app.common import data_paths
from app.common.anomalies import runtime_events
from app.config import settings
from app.contracts import service as contract_service
from app.contracts.calculator import calculate_contract_compensation
from app.contracts.data_source import ContractNotFoundError, get_contract_activity
from app.contracts.retrieval import (
    ContractPrincipal,
    configured_demo_principal,
    search_contract_clauses,
)
from app.integrations import project_one
from app.services.dashboard import KPI_METRICS, agg_of

ROOT = Path(__file__).resolve().parents[3]
SNAPSHOT_DB = data_paths.PACK_DB
CATALOG = data_paths.METRIC_CATALOG_PATH
METRIC_TABLE = "agent_metric_daily"

CORPUS_VERSION = "v1"
SLA_QUERY = "月度可用性目标值 不可用分钟 服务费 减免比例 单次事故 年度累计"
MAX_CLAUSE_REFS_PER_CONTRACT = 3


def _as_date(value: str, field: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)") from exc


def default_period(today: date | None = None) -> tuple[str, str]:
    """默认取上一个完整自然月。"""
    day = today or date.today()
    first_this_month = day.replace(day=1)
    last_prev = first_this_month - timedelta(days=1)
    return last_prev.replace(day=1).isoformat(), last_prev.isoformat()


def load_catalog() -> dict[str, dict[str, Any]]:
    if not CATALOG.exists():
        return {}
    return {item["metricId"]: item for item in json.loads(CATALOG.read_text(encoding="utf-8"))}


def _connect(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise FileNotFoundError(f"数据包不存在：{path}，请检查 data/baseline_v2/sentinelops_data_v2.sqlite")
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _metric_value(
    conn: sqlite3.Connection, metric_id: str, agg: str, start: str, end: str
) -> float | None:
    row = conn.execute(
        f"SELECT {agg}(value) AS value FROM {METRIC_TABLE} "
        "WHERE metric_id=? AND stat_date BETWEEN ? AND ?",
        (metric_id, start, end),
    ).fetchone()
    return float(row["value"]) if row and row["value"] is not None else None


def _daily_series(
    conn: sqlite3.Connection, metric_id: str, agg: str, start: str, end: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"SELECT stat_date, {agg}(value) AS value FROM {METRIC_TABLE} "
        "WHERE metric_id=? AND stat_date BETWEEN ? AND ? GROUP BY stat_date ORDER BY stat_date",
        (metric_id, start, end),
    ).fetchall()
    return [{"date": row["stat_date"], "value": round(float(row["value"]), 4)} for row in rows]


def _kpis(conn: sqlite3.Connection, catalog: dict[str, dict], start: str, end: str) -> list[dict]:
    """本期值 + 环比。上一期取等长窗口，口径与本期一致。"""
    span = (_as_date(end, "end") - _as_date(start, "start")).days + 1
    prev_end = _as_date(start, "start") - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span - 1)

    items: list[dict[str, Any]] = []
    for metric_id, label, unit in KPI_METRICS:
        agg = agg_of(metric_id)
        current = _metric_value(conn, metric_id, agg, start, end)
        previous = _metric_value(conn, metric_id, agg, prev_start.isoformat(), prev_end.isoformat())
        scale = 100 if unit == "%" else 1
        value = round(current * scale, 4) if current is not None else None
        prev_value = round(previous * scale, 4) if previous is not None else None
        delta = None
        if value is not None and prev_value not in (None, 0):
            delta = round((value - prev_value) / abs(prev_value), 4)
        meta = catalog.get(metric_id, {})
        items.append({
            "metric_id": metric_id,
            "label": label,
            "unit": unit,
            "value": value,
            "previous_value": prev_value,
            "delta_ratio": delta,
            "agg": agg.lower(),
            "definition": meta.get("definition", ""),
            "metric_version": meta.get("version"),
            "owner": meta.get("owner", ""),
            "ref": metric_ref(metric_id, meta.get("version")),
        })
    return items


def _trends(conn: sqlite3.Connection, start: str, end: str) -> dict[str, list[dict]]:
    """日序列；比率型指标与 KPI 卡同口径放大到百分数，避免图和卡对不上。"""
    series: dict[str, list[dict]] = {}
    for metric_id, _, unit in KPI_METRICS:
        scale = 100 if unit == "%" else 1
        points = _daily_series(conn, metric_id, agg_of(metric_id), start, end)
        series[metric_id] = [
            {"date": point["date"], "value": round(point["value"] * scale, 4)} for point in points
        ]
    return series


def _project_one_value(metric_id: str, start: str, end: str) -> float | None:
    rows = project_one.query_metric(metric_id, start, end, group_by=[], filters=[], limit=1)
    if not rows:
        return None
    value = rows[0].get("total")
    if isinstance(value, (int, float)):
        return float(value)
    for key, item in rows[0].items():
        if key != "1" and isinstance(item, (int, float)) and not isinstance(item, bool):
            return float(item)
    return None


def _kpis_project_one(catalog: dict[str, dict], start: str, end: str) -> list[dict]:
    span = (_as_date(end, "end") - _as_date(start, "start")).days + 1
    prev_end = _as_date(start, "start") - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span - 1)
    items: list[dict[str, Any]] = []
    for metric_id, label, unit in KPI_METRICS:
        current = _project_one_value(metric_id, start, end)
        previous = _project_one_value(metric_id, prev_start.isoformat(), prev_end.isoformat())
        scale = 100 if unit == "%" else 1
        value = round(current * scale, 4) if current is not None else None
        prev_value = round(previous * scale, 4) if previous is not None else None
        delta = None
        if value is not None and prev_value not in (None, 0):
            delta = round((value - prev_value) / abs(prev_value), 4)
        meta = catalog.get(metric_id, {})
        items.append({
            "metric_id": metric_id,
            "label": label,
            "unit": unit,
            "value": value,
            "previous_value": prev_value,
            "delta_ratio": delta,
            "agg": agg_of(metric_id).lower(),
            "definition": meta.get("definition", ""),
            "metric_version": meta.get("version"),
            "owner": meta.get("owner", ""),
            "ref": metric_ref(metric_id, meta.get("version")),
            "data_source": "project_one",
        })
    return items


def _trends_project_one(start: str, end: str) -> dict[str, list[dict]]:
    series: dict[str, list[dict]] = {}
    for metric_id, _, unit in KPI_METRICS:
        scale = 100 if unit == "%" else 1
        rows = project_one.query_metric(
            metric_id, start, end, group_by=["stat_date"], filters=[], limit=10000
        )
        points = []
        for row in rows:
            value = row.get("total")
            if not isinstance(value, (int, float)):
                continue
            points.append({"date": str(row.get("stat_date", "")), "value": round(float(value) * scale, 4)})
        points.sort(key=lambda point: point["date"])
        series[metric_id] = points
    return series


def load_anomalies(start: str | None = None, end: str | None = None) -> list[dict]:
    events = runtime_events()
    if start or end:
        events = [
            event for event in events
            if (start is None or event["detected_at"][:10] >= start)
            and (end is None or event["detected_at"][:10] <= end)
        ]
    events.sort(key=lambda event: event["detected_at"])
    return events


def _contract_clause_refs(
    contract_no: str,
    business_date: str,
    principal: ContractPrincipal | None,
    *,
    store,
    snapshot_path: Path | None,
) -> tuple[list[str], str]:
    """按既有 ACL 检索取条款引用；未配置授权时返回空列表并说明原因。"""
    if principal is None:
        return [], "合同演示授权未配置，本章不含合同条款引用"
    result = search_contract_clauses(
        SLA_QUERY,
        business_date,
        principal,
        contract_no=contract_no,
        top_n=MAX_CLAUSE_REFS_PER_CONTRACT,
        store=store,
        snapshot_path=snapshot_path,
        use_vector=False,
    )
    if result["status"] != "OK":
        return [], f"条款检索未返回依据：{result['status']}"
    refs: list[str] = []
    for citation in result["citations"]:
        if citation.get("source_type") == "clause" and citation.get("clause_no"):
            refs.append(
                clause_ref(citation["contract_no"], citation["version"], citation["clause_no"])
            )
    return list(dict.fromkeys(refs)), ""


def _contract_penalty(
    contract_no: str,
    business_date: str,
    principal: ContractPrincipal | None,
    unavailable_minutes: int | None,
    *,
    store,
    snapshot_path: Path | None,
) -> dict[str, Any]:
    if unavailable_minutes is None:
        return {
            "status": "NOT_CALCULATED",
            "reason": "缺少经确认的系统不可用分钟数；SLA 超时不能替代不可用时长",
        }
    if principal is None:
        return {"status": "NOT_CALCULATED", "reason": "合同演示授权未配置，无法测算赔付"}
    result = calculate_contract_compensation(
        contract_no,
        business_date,
        unavailable_minutes,
        principal,
        store=store,
        snapshot_path=snapshot_path,
    )
    return {
        "status": result["status"],
        "message": result.get("message", ""),
        "inputs": result.get("inputs"),
        "calculations": result.get("calculations"),
        "notes": result.get("notes", []),
    }


def _contracts(
    start: str,
    end: str,
    *,
    principal: ContractPrincipal | None,
    store,
    snapshot_path: Path | None,
    unavailable_minutes: dict[str, int] | None,
) -> list[dict[str, Any]]:
    documents = store.list_documents(limit=200)
    items: list[dict[str, Any]] = []
    for document in documents:
        contract_no = document["contract_no"]
        try:
            activity = get_contract_activity(
                contract_no, start_date=start, end_date=end, snapshot_path=snapshot_path
            )
        except ContractNotFoundError:
            activity = None
            link_note = "快照中没有这份合同，工单联动缺失"
        except (FileNotFoundError, ValueError) as exc:
            activity = None
            link_note = f"快照联动失败：{exc}"
        else:
            link_note = ""

        clause_refs, ref_note = _contract_clause_refs(
            contract_no, end, principal, store=store, snapshot_path=snapshot_path
        )
        penalty = _contract_penalty(
            contract_no,
            end,
            principal,
            (unavailable_minutes or {}).get(contract_no),
            store=store,
            snapshot_path=snapshot_path,
        )
        items.append({
            "contract_no": contract_no,
            "customer_name": document.get("customer_name", ""),
            "confidentiality": document.get("confidentiality", ""),
            "latest_version": document.get("latest_version"),
            "linked": activity is not None,
            "link_note": link_note,
            "contract": activity["contract"] if activity else None,
            "ticket_summary": activity["summary"] if activity else None,
            "tickets": [
                {
                    "ticket_no": ticket["ticket_no"],
                    "created_at": ticket["created_at"],
                    "status": ticket["status"],
                    "priority": ticket["priority"],
                    "category": ticket["category"],
                    "sla_state": ticket["sla_state"],
                    "sla_breached": ticket["sla_breached"],
                }
                for ticket in (activity["tickets"] if activity else [])
            ],
            "ticket_refs": [
                ticket_ref(ticket["ticket_no"]) for ticket in (activity["tickets"] if activity else [])
            ],
            "clause_refs": clause_refs,
            "clause_note": ref_note,
            "penalty": penalty,
        })
    return items


def _rectification(start: str, end: str) -> list[dict[str, Any]]:
    """本期整改单 + 有效性判定。

    SLA 只记到期时间，不记「此刻是否已超期」：后者依赖采集时刻，写进快照会让
    同一时间窗的两次采集 digest 不一样，导出幂等和版本回溯就都废了。
    """
    from app.governance.rectification import SLA_HOURS, effectiveness

    items: list[dict[str, Any]] = []
    for ticket in action_store.list_tickets(limit=200):
        created = (ticket.get("created_at") or "")[:10]
        if not created or not (start <= created <= end):
            continue
        try:
            verdict = effectiveness(ticket["ticket_id"])
        except Exception as exc:  # noqa: BLE001 - 判定链路失败不能拖垮整份报告
            verdict = {"verdict": "unknown", "reason": f"有效性判定失败：{exc}"}
        priority = (ticket.get("impact") or {}).get("priority", "HIGH")
        hours = SLA_HOURS.get(priority, 8)
        due_at = datetime.fromisoformat(ticket["created_at"]) + timedelta(hours=hours)
        items.append({
            "ticket_id": ticket["ticket_id"],
            "case_id": ticket.get("case_id"),
            "status": ticket.get("status"),
            "created_at": ticket.get("created_at"),
            "root_cause_label": ticket.get("root_cause_label"),
            "owner_role": ticket.get("owner_role"),
            "sop_ref": ticket.get("sop_ref"),
            "sla": {
                "priority": priority,
                "sla_hours": hours,
                "due_at": due_at.isoformat(timespec="seconds"),
            },
            "verdict": verdict.get("verdict"),
            "failure_categories": verdict.get("failure_categories", []),
            "ref": rectification_ref(ticket["ticket_id"]),
        })
    return items


def _contract_store_digest(store) -> str:
    """合同库内容指纹：合同号 + 版本 + 文件哈希，库变了 digest 就变。"""
    parts: list[str] = []
    for document in store.list_documents(limit=10_000):
        for version in store.list_versions(document["document_id"]):
            parts.append(f"{document['contract_no']}|{version['version']}|{version['sha256']}")
    return hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:16]


def _catalog_digest(catalog: dict[str, dict]) -> str:
    payload = json.dumps(catalog, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def metric_ref(metric_id: str, version: Any) -> str:
    return f"metric#{metric_id}@v{version if version is not None else 'unknown'}"


def ticket_ref(ticket_no: str) -> str:
    return f"service_ticket#{ticket_no}"


def anomaly_ref(case_id: str) -> str:
    return f"anomaly#{case_id}"


def clause_ref(contract_no: str, version: str, clause_no: str) -> str:
    return f"contract_clause#{contract_no}/{version}/{clause_no}"


def rectification_ref(ticket_id: str) -> str:
    return f"rectification#{ticket_id}"


def collect_snapshot(
    period_start: str,
    period_end: str,
    *,
    store=None,
    snapshot_path: str | Path | None = None,
    principal: ContractPrincipal | None = None,
    unavailable_minutes: dict[str, int] | None = None,
) -> dict[str, Any]:
    """采集一期监控快照。``unavailable_minutes`` 缺省时赔付一律标为未测算。"""
    start_date = _as_date(period_start, "period_start")
    end_date = _as_date(period_end, "period_end")
    if start_date > end_date:
        raise ValueError("period_start must be on or before period_end")

    start, end = start_date.isoformat(), end_date.isoformat()
    path = Path(snapshot_path) if snapshot_path else SNAPSHOT_DB
    contract_snapshot_path = (
        Path(snapshot_path)
        if snapshot_path
        else (None if settings.data_source == "project_one" else SNAPSHOT_DB)
    )
    contract_source = "project_one" if contract_snapshot_path is None else "snapshot"
    store = store or contract_service.get_store()
    if principal is None:
        principal = configured_demo_principal()
    catalog = load_catalog()

    if settings.data_source == "project_one" and snapshot_path is None:
        kpis = _kpis_project_one(catalog, start, end)
        trends = _trends_project_one(start, end)
        dates = [point["date"] for points in trends.values() for point in points]
        latest_stat_date = max(dates) if dates else None
        metric_source = "project_one"
    else:
        conn = _connect(path)
        try:
            kpis = _kpis(conn, catalog, start, end)
            trends = _trends(conn, start, end)
            latest_stat_date = conn.execute(
                f"SELECT MAX(stat_date) FROM {METRIC_TABLE}"
            ).fetchone()[0]
        finally:
            conn.close()
        metric_source = "snapshot"

    rectification = _rectification(start, end)
    anomalies = [
        {
            "case_id": event["case_id"],
            "detected_at": event["detected_at"],
            "window_start": event.get("window_start"),
            "window_end": event.get("window_end"),
            "metric_id": event["metric_id"],
            "metric_name": event["metric_name"],
            "scope": event.get("scope", {}),
            "symptom_text": event["symptom_text"],
            "observed_value": event.get("observed_value"),
            "baseline_value": event.get("baseline_value"),
            "deviation_ratio": event.get("deviation_ratio"),
            "zscore": event.get("zscore"),
            # 根因字段只能在运行态整改/诊断结果存在时填充，不能用评测标签补齐。
            "root_cause_family": None,
            "expected_owner": None,
            "expected_sop": None,
            "diagnosis_source": "pending",
            "ref": anomaly_ref(event["case_id"]),
        }
        for event in load_anomalies(start, end)
    ]
    diagnosis_by_case: dict[str, dict] = {}
    for item in rectification:
        case_id = item.get("case_id")
        if not case_id:
            continue
        current = diagnosis_by_case.get(case_id)
        if current is None or (item.get("created_at") or "") > (current.get("created_at") or ""):
            diagnosis_by_case[case_id] = item
    for anomaly in anomalies:
        diagnosis = diagnosis_by_case.get(anomaly["case_id"])
        if diagnosis:
            anomaly["root_cause_family"] = diagnosis.get("root_cause_label")
            anomaly["expected_owner"] = diagnosis.get("owner_role")
            anomaly["expected_sop"] = diagnosis.get("sop_ref")
            anomaly["diagnosis_source"] = "rectification"

    snapshot: dict[str, Any] = {
        "period": {"start": start, "end": end},
        "kpis": kpis,
        "trends": trends,
        "anomalies": anomalies,
        "contracts": _contracts(
            start,
            end,
            principal=principal,
            store=store,
            snapshot_path=contract_snapshot_path,
            unavailable_minutes=unavailable_minutes,
        ),
        "rectification": rectification,
        "metric_catalog": {
            metric_id: {
                "name": meta.get("metricName", ""),
                "definition": meta.get("definition", ""),
                "aggregation": meta.get("aggregation", ""),
                "version": meta.get("version"),
                "owner": meta.get("owner", ""),
            }
            for metric_id, meta in catalog.items()
        },
        "versions": {
            "corpus": CORPUS_VERSION,
            "metric_catalog": _catalog_digest(catalog),
            "contract_store": _contract_store_digest(store),
            "snapshot_latest_date": latest_stat_date or "",
        },
        "contract_principal_configured": principal is not None,
        "metric_source": metric_source,
        "contract_source": contract_source,
        "anomaly_source": "project_one" if settings.data_source == "project_one" else "snapshot",
        "collected_at": datetime.now().isoformat(timespec="seconds"),
    }
    snapshot["snapshot_digest"] = snapshot_digest(snapshot)
    return snapshot


def snapshot_digest(snapshot: dict[str, Any]) -> str:
    """覆盖快照全量但排除采集时刻：同一时间窗重复采集 digest 不变。"""
    payload = {key: value for key, value in snapshot.items() if key not in {"collected_at", "snapshot_digest"}}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
