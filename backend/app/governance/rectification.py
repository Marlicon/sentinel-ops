"""整改看板与有效性复盘（L1 §4.6 / §5.2）。

有效性四闸门：指标恢复 + 无复发、业务确认、根因一致性、标注完整性。
全部通过才允许经验回流；任一道未过留档为失败案例。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from app.actions import store
from app.common import data_paths
from app.common.anomalies import runtime_events
from app.config import settings
from app.integrations import project_one
from app.services import data_source

ROOT = Path(__file__).resolve().parents[3]
SNAPSHOT = data_paths.PACK_DB
CATALOG = data_paths.METRIC_CATALOG_PATH
METRIC_TABLE = "agent_metric_daily"

SLA_HOURS = {"URGENT": 4, "HIGH": 8, "NORMAL": 24, "LOW": 72}


def _is_avg_metric(metric_id: str) -> bool:
    """比率/均值类指标跨切片只能取平均；目录缺失时按计数处理。"""
    if not CATALOG.exists():
        return False
    for m in json.loads(CATALOG.read_text(encoding="utf-8")):
        if m["metricId"] == metric_id:
            return m.get("aggregation") == "avg"
    return False


def _anomalies() -> list[dict]:
    return runtime_events()


def _datetime(value: str) -> datetime:
    return datetime.fromisoformat(value) if value else datetime.now()


def _sla(ticket: dict) -> dict:
    priority = (ticket.get("impact") or {}).get("priority", "HIGH")
    hours = SLA_HOURS.get(priority, 8)
    start = _datetime(ticket["created_at"])
    due = start + timedelta(hours=hours)
    remaining = int((due - datetime.now()).total_seconds())
    return {
        "priority": priority,
        "due_at": due.isoformat(timespec="seconds"),
        "remaining_seconds": remaining,
        "breached": remaining < 0,
    }


def sla_countdown(ticket: dict) -> dict:
    """A 类工具 get_ticket_status 的公开 SLA 入口（内部复用 _sla）。"""
    return _sla(ticket)


def board() -> dict:
    """工单进度 + SLA 倒计时 + 订阅规则。"""
    tickets = store.list_tickets(limit=100)
    items = [
        {
            **ticket,
            "sla": _sla(ticket),
            "progress": [e["action"] for e in store.events(ticket["ticket_id"])],
            "status_source": "agent_workflow",
            "sla_source": "agent_draft",
        }
        for ticket in tickets
    ]
    return {
        "items": items,
        "stats": {
            "total": len(items),
            "submitted": sum(1 for t in items if t["status"] == "SUBMITTED"),
            "closed": sum(1 for t in items if t["status"] == "CLOSED"),
            "sla_breached": sum(1 for t in items if t["sla"]["breached"]),
        },
        "subscriptions": store.list_subscriptions(),
    }


def _business_facts(ticket: dict) -> tuple[dict | None, dict]:
    """读取工单在项目一的权威业务事实；lite 模式或未提交时返回空。"""
    external_id = ticket.get("external_ticket_id")
    if not external_id:
        return None, {"source": "local", "degraded": False, "reason": "not_submitted"}
    business, meta = data_source.ticket_detail(str(external_id))
    return business or None, {**meta, "external_ticket_id": external_id}


def business_ticket(ticket_id: str) -> dict:
    """给整改看板读取单张工单的项目一业务状态，不影响本地 Agent 台账。"""
    ticket = store.get(ticket_id)
    if ticket is None:
        return {"found": False, "ticket_id": ticket_id, "reason": "ticket_not_found"}
    business, meta = _business_facts(ticket)
    if business:
        return {
            "found": True,
            "ticket_id": ticket_id,
            "external_ticket_id": meta.get("external_ticket_id"),
            "available": True,
            "business": {
                "ticket_no": business.get("ticketNo"),
                "status": business.get("status"),
                "priority": business.get("priority"),
                "sla_deadline": business.get("slaDeadline"),
                "resolved_at": business.get("resolvedAt"),
                "updated_at": business.get("updatedAt"),
                "satisfied": business.get("satisfied"),
                "satisfaction_score": business.get("satisfactionScore"),
            },
            "sla": data_source.business_sla(business),
            "source": "project_one",
            "degraded": False,
        }
    return {
        "found": True,
        "ticket_id": ticket_id,
        "external_ticket_id": meta.get("external_ticket_id"),
        "available": False,
        "reason": meta.get("reason", "not_submitted"),
        "source": meta.get("source", "local"),
        "degraded": bool(meta.get("degraded", False)),
    }


def _metric_recovered(case: dict, window_days: int = 7) -> tuple[bool, dict]:
    """观察窗后 N 天均值是否回到「异常前同 scope 均值」的 ±15% 带内。

    基线取快照中的实际观测而非生成期标签，避免两种量纲不一致。
    切片化之后同一天有多行：先按指标口径聚合成日值，再比较窗口均值；
    直接对原始行取平均会把「总量」算成「每片均值」。
    """
    if settings.data_source == "project_one":
        return _metric_recovered_project_one(case, window_days)
    if not SNAPSHOT.exists():
        return False, {"reason": "快照不存在"}
    start = _datetime(case["window_start"]).date()
    end = _datetime(case["window_end"]).date().isoformat()
    pre_start = (start - timedelta(days=14)).isoformat()
    pre_end = (start - timedelta(days=1)).isoformat()
    scope = case.get("scope", {})
    clauses = ["metric_id = ?", "region = ?"]
    params: list[object] = [case["metric_id"], scope.get("region", "")]
    if scope.get("category"):
        clauses.append("category = ?")
        params.append(scope["category"])
    if scope.get("priority"):
        clauses.append("priority = ?")
        params.append(scope["priority"])
    where = " AND ".join(clauses)
    agg = "AVG" if _is_avg_metric(case["metric_id"]) else "SUM"
    with sqlite3.connect(SNAPSHOT) as conn:
        pre_rows = conn.execute(
            f"SELECT stat_date, {agg}(value) FROM {METRIC_TABLE} WHERE {where} "
            "AND stat_date BETWEEN ? AND ? AND anomaly_case_id IS NULL GROUP BY stat_date",
            [*params, pre_start, pre_end],
        ).fetchall()
        post_rows = conn.execute(
            f"SELECT stat_date, {agg}(value) FROM {METRIC_TABLE} WHERE {where} "
            "AND stat_date > ? AND anomaly_case_id IS NULL GROUP BY stat_date ORDER BY stat_date LIMIT ?",
            [*params, end, window_days],
        ).fetchall()
    if not pre_rows or not post_rows:
        return False, {"reason": "基线或观察窗无数据"}
    baseline = sum(float(r[1]) for r in pre_rows) / len(pre_rows)
    observed = sum(float(r[1]) for r in post_rows) / len(post_rows)
    if baseline <= 0:
        return False, {"reason": "基线无效"}
    ratio = abs(observed - baseline) / baseline
    return ratio <= 0.15, {
        "baseline": round(baseline, 3), "observed_mean": round(observed, 3),
        "deviation": round(ratio, 4), "window_days": window_days, "agg": agg.lower(),
    }


def _metric_recovered_project_one(case: dict, window_days: int = 7) -> tuple[bool, dict]:
    start = _datetime(case["window_start"]).date()
    end = _datetime(case["window_end"]).date()
    pre_start = (start - timedelta(days=14)).isoformat()
    pre_end = (start - timedelta(days=1)).isoformat()
    post_start = (end + timedelta(days=1)).isoformat()
    post_end = (end + timedelta(days=window_days)).isoformat()
    scope = case.get("scope", {})
    filters = [{"field": "region", "op": "EQ", "value": scope.get("region", "")}]
    if scope.get("category"):
        filters.append({"field": "category", "op": "EQ", "value": scope["category"]})
    if scope.get("priority"):
        filters.append({"field": "priority", "op": "EQ", "value": scope["priority"]})
    filters.append({"field": "anomaly_case_id", "op": "EQ", "value": "-"})
    pre_rows = project_one.query_metric(
        case["metric_id"], pre_start, pre_end, group_by=["stat_date"], filters=filters, limit=10000
    )
    post_rows = project_one.query_metric(
        case["metric_id"], post_start, post_end, group_by=["stat_date"], filters=filters, limit=10000
    )
    pre_values = [
        float(row["total"]) for row in pre_rows
        if isinstance(row.get("total"), (int, float))
    ]
    post_values = [
        float(row["total"]) for row in post_rows
        if isinstance(row.get("total"), (int, float))
    ]
    if not pre_values or not post_values:
        return False, {"reason": "基线或观察窗无数据", "source": "project_one"}
    baseline = sum(pre_values) / len(pre_values)
    observed = sum(post_values) / len(post_values)
    if baseline <= 0:
        return False, {"reason": "基线无效", "source": "project_one"}
    ratio = abs(observed - baseline) / baseline
    return ratio <= 0.15, {
        "baseline": round(baseline, 3),
        "observed_mean": round(observed, 3),
        "deviation": round(ratio, 4),
        "window_days": window_days,
        "agg": "avg" if _is_avg_metric(case["metric_id"]) else "sum",
        "source": "project_one",
    }


def _recurrence(case: dict, window_days: int = 7) -> tuple[bool, dict]:
    """同指标 + 同 scope 在观察窗内再次出现异常。"""
    origin = _datetime(case["detected_at"])
    metric_id = case.get("metric_id")
    scope = case.get("scope", {})
    later = [
        item for item in _anomalies()
        if item["case_id"] != case["case_id"]
        and item.get("metric_id") == metric_id
        and item.get("scope", {}) == scope
        and origin < _datetime(item["detected_at"]) <= origin + timedelta(days=window_days)
    ]
    return bool(later), {
        "case_ids": [item["case_id"] for item in later[:5]],
        "count": len(later), "window_days": window_days,
    }


def _review_detail(ticket: dict) -> dict:
    for event in reversed(store.events(ticket["ticket_id"])):
        if event["action"] == "review":
            return json.loads(event["detail"])
    return {}


def effectiveness(ticket_id: str) -> dict:
    """四闸门判定；未通过时给出失败归因，供经验回流拦截。"""
    ticket = store.get(ticket_id)
    if ticket is None:
        return {"ticket_id": ticket_id, "found": False}
    case = next((c for c in _anomalies() if c["case_id"] == ticket["case_id"]), None)
    if case is None:
        return {"ticket_id": ticket_id, "found": True, "verdict": "insufficient", "reason": "归因案例缺失"}

    recovered, recovery_detail = _metric_recovered(case)
    recurring, recurrence_detail = _recurrence(case)
    review = _review_detail(ticket)
    business, business_meta = _business_facts(ticket)
    if business:
        # full 模式：业务确认以项目一的工单状态与满意度为准。
        satisfaction = business.get("satisfactionScore")
        closed = str(business.get("status") or "").upper() == "CLOSED"
        business_source = "project_one"
    elif settings.data_source == "project_one" and ticket.get("external_ticket_id"):
        # 项目一不可用时不能拿本地缓存冒充业务确认，门禁显式失败。
        satisfaction = None
        closed = False
        business_source = "project_one"
    else:
        satisfaction = ticket.get("satisfaction")
        closed = bool(ticket.get("closed_at"))
        business_source = "local"
    plan_complete = all([
        ticket.get("root_cause_label"), ticket.get("owner_role"),
        ticket.get("sop_ref"), ticket.get("actions"), ticket.get("evidence_refs"),
    ])
    actual_root_cause = review.get("actual_root_cause", "")
    consistent = bool(actual_root_cause) and (
        actual_root_cause == ticket["root_cause_label"]
        or actual_root_cause in ticket["root_cause_label"]
        or ticket["root_cause_label"] in actual_root_cause
    )

    gates = [
        {"gate": "result_verification", "passed": recovered and not recurring,
         "detail": {**recovery_detail, "recurrence": recurrence_detail}},
        {"gate": "business_confirmation", "passed": satisfaction is not None and satisfaction >= 4 and closed,
         "detail": {
             "satisfaction": satisfaction,
             "closed": closed,
             "source": business_source,
             "degraded": bool(business_meta.get("degraded", False)),
         }},
        {"gate": "consistency", "passed": consistent,
         "detail": {"actual_root_cause": actual_root_cause, "plan_root_cause": ticket["root_cause_label"]}},
        {"gate": "annotation_completeness", "passed": plan_complete, "detail": {}},
    ]
    passed = all(g["passed"] for g in gates)
    return {
        "ticket_id": ticket_id,
        "case_id": ticket["case_id"],
        "found": True,
        "verdict": "effective" if passed else "ineffective",
        "eligible_for_experience": passed,
        "gates": gates,
        "failure_categories": [g["gate"] for g in gates if not g["passed"]],
    }


def experience_candidates(limit: int = 50) -> dict:
    """仅列出通过四闸门的案例，作为经验回流候选。"""
    items = [effectiveness(t["ticket_id"]) for t in store.list_tickets(limit=limit)]
    passed = [item for item in items if item.get("eligible_for_experience")]
    return {
        "candidates": passed,
        "rate": round(len(passed) / len(items), 4) if items else 0.0,
        "note": f"语料版本基线 {settings.llm_model}，回流语料带 origin=experience 标记",
    }
