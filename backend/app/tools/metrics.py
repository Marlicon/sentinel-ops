"""指标查数工具集（L1 §2.2 A 类 1/3/4/5 + 结果降维 §1.2）。

全部读 lite 快照 SQLite；不接受 SQL 片段（run_sql_readonly 作为高风险兜底）。
每次调用写入 trace 由调用方负责，工具本身返回结构化摘要 + traceId。

两条口径硬约束：
- 维度按指标校验：某指标未物化的维度不能 group_by / filter，否则分组键全是 NULL，
  模型会把「没有数据」读成「该维度为零」。
- 聚合按指标口径：计数/金额求和，比率/均值取平均。比率跨切片相加量纲就是错的。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

from pydantic import BaseModel, Field, model_validator

from app.common import data_paths
from app.common.errors import new_trace_id
from app.config import settings
from app.domain.agent import ResultSummary
from app.integrations import project_one

ROOT = Path(__file__).resolve().parents[3]
DB_PATH = data_paths.PACK_DB
CATALOG_PATH = data_paths.METRIC_CATALOG_PATH
METRIC_TABLE = "agent_metric_daily"

METRIC_COLUMNS = {
    "region": "region",
    "industry": "industry",
    "category": "category",
    "priority": "priority",
    "assignee_id": "assignee_id",
    "product": "product_code",
    "product_code": "product_code",
    "campaign": "campaign_id",
    "campaign_id": "campaign_id",
    "stat_date": "stat_date",
}
DIM_SUBTREE = {
    "region": "customer", "industry": "customer", "enterprise": "customer",
    "category": "ticket", "priority": "ticket", "assignee_id": "ticket",
    "product": "order", "campaign": "order",
    "stat_date": "time",
}


def _catalog() -> list[dict]:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _catalog_ids() -> list[str]:
    return [m["metricId"] for m in _catalog()]


def _metric_entry(metric_id: str) -> dict | None:
    return next((m for m in _catalog() if m["metricId"] == metric_id), None)


def queryable_dimensions(metric_id: str | None = None) -> list[str]:
    """快照真正物化了的维度；能力发现与参数校验都以它为唯一口径。

    传入 metric_id 时只回该指标物化的维度：不同指标的物化维度不同，
    用全局并集校验会让模型对合同类指标按 category 分组、拿到全 NULL 的分组键。
    """
    catalog = _catalog()
    if metric_id:
        entry = _metric_entry(metric_id)
        if entry is None:
            return []
        return [d for d in entry["allowedDimensions"] if d in METRIC_COLUMNS]
    dims: set[str] = set()
    for m in catalog:
        dims |= {d for d in m["allowedDimensions"] if d in METRIC_COLUMNS}
    return sorted(dims)


def _validate_metric_id(metric_id: str) -> str:
    """指标 ID 必须命中目录；否则返回空结果会被模型误读为「该指标为零」。"""
    ids = _catalog_ids()
    if metric_id not in ids:
        raise ValueError(f"未知指标 ID: {metric_id}；可用: {ids}")
    return metric_id


# 供 schema 层复用同一份校验，避免两个入口各写一套规则
validate_metric_id = _validate_metric_id


def _check_dims(metric_id: str, group_by: list[str], filters: dict[str, str]) -> None:
    allowed = queryable_dimensions(metric_id)
    unknown = [x for x in group_by if x not in allowed]
    if unknown:
        raise ValueError(f"维度 {unknown} 在指标 {metric_id} 的快照中未物化，无法分组；可用: {allowed}")
    bad_filters = [k for k in filters if k not in allowed]
    if bad_filters:
        raise ValueError(f"过滤维度 {bad_filters} 在指标 {metric_id} 的快照中未物化；可用: {allowed}")


class QueryMetricArgs(BaseModel):
    metric_id: str
    group_by: list[str] = Field(default_factory=list)
    filters: dict[str, str] = Field(default_factory=dict)
    start: str | None = None
    end: str | None = None
    limit: int = Field(default=5, ge=1, le=20)
    metric_version: int | None = None

    @model_validator(mode="after")
    def valid_args(self) -> QueryMetricArgs:
        _validate_metric_id(self.metric_id)
        _check_dims(self.metric_id, self.group_by, self.filters)
        return self


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def list_dimensions(
    scope: str | None = None,
    level: int | None = None,
    metric_id: str | None = None,
) -> dict:
    """能力发现：返回可用 groupBy 维度、子树与层级路径（L1 §2.2 #4）。

    维度可用性按指标给出：同名字段在不同指标上可能一个物化、一个没物化。
    """
    if metric_id:
        _validate_metric_id(metric_id)
    catalog = _catalog()
    dims: dict[str, dict] = {}
    unavailable: dict[str, dict] = {}
    for m in catalog:
        if scope and m["domain"] != scope:
            continue
        if metric_id and m["metricId"] != metric_id:
            continue
        for d in m["allowedDimensions"]:
            target = dims if d in METRIC_COLUMNS else unavailable
            entry = target.setdefault(
                d,
                {
                    "dimension": d,
                    "subtree": DIM_SUBTREE.get(d, "other"),
                    "column": METRIC_COLUMNS.get(d),
                    "metrics": [],
                },
            )
            if m["metricId"] not in entry["metrics"]:
                entry["metrics"].append(m["metricId"])
    items = [v for k, v in sorted(dims.items()) if level is None or DIM_SUBTREE.get(k) == level]
    blocked = [
        {**v, "reason": "目录已声明但 agent_metric_daily 快照未物化，不能用于 group_by/filters"}
        for k, v in sorted(unavailable.items())
        if level is None or DIM_SUBTREE.get(k) == level
    ]
    return {
        "dimensions": items,
        "unavailable": blocked,
        "hint": "只能对 dimensions 里的维度分组或过滤，且必须是该指标 metrics 列表里的指标；跨子树跳转由业务先验触发",
    }


def get_metric_definition(metric_id: str | None = None, metric_name: str | None = None) -> dict:
    """返回口径语义、消歧与常见误用（L1 §2.2 #5）。

    metric_name 同时接受指标中文名与指标 ID：异常事件与用户表述里两者都会出现，
    只按中文名匹配会让「ticket_count」这类 ID 查询静默落空。
    """
    for m in _catalog():
        by_id = bool(metric_id) and m["metricId"] == metric_id
        by_name = bool(metric_name) and metric_name in (m["metricName"], m["metricId"])
        if by_id or by_name:
            aggregation = m.get("aggregation", "sum")
            return {
                "metric_id": m["metricId"],
                "metric_name": m["metricName"],
                "definition": m["definition"],
                "allowed_dimensions": m["allowedDimensions"],
                "queryable_dimensions": queryable_dimensions(m["metricId"]),
                "aggregation": aggregation,
                "aggregation_note": (
                    "比率/均值类跨切片取平均，不可相加" if aggregation == "avg" else "计数/金额类跨切片求和"
                ),
                "owner": m["owner"],
                "version": m["version"],
                "disambiguation": [],
                "common_misuse": ["比率类指标不可跨维度求和再相除"],
                "evidence_ref": f"METRIC:{m['metricName']}@v{m['version']}",
            }
    return {
        "error": "未找到指标",
        "reason": f"metric_id={metric_id} metric_name={metric_name} 均未命中指标目录",
        "available_metric_ids": _catalog_ids(),
    }


def query_metric(args: QueryMetricArgs) -> ResultSummary:
    """按指标/维度/过滤/时间窗取数，返回降维摘要（L1 §1.2）。"""
    if settings.data_source == "project_one":
        return _query_project_one(args)
    entry = _metric_entry(args.metric_id) or {}
    agg = "AVG" if entry.get("aggregation") == "avg" else "SUM"

    clauses = ["metric_id = ?"]
    params: list[object] = [args.metric_id]
    if args.start:
        clauses.append("stat_date >= ?")
        params.append(args.start)
    if args.end:
        clauses.append("stat_date <= ?")
        params.append(args.end)
    for key, value in args.filters.items():
        col = METRIC_COLUMNS.get(key)
        if col:
            clauses.append(f"{col} = ?")
            params.append(value)

    group_cols = [METRIC_COLUMNS[g] for g in args.group_by if g in METRIC_COLUMNS]
    select_cols = ", ".join(group_cols) + ", " if group_cols else ""
    group_clause = f"GROUP BY {', '.join(group_cols)}" if group_cols else ""
    where = " AND ".join(clauses)
    sql = (
        f"SELECT {select_cols}{agg}(value) AS total FROM {METRIC_TABLE} "
        f"WHERE {where} {group_clause}"
    )

    with _conn() as conn:
        rows = conn.execute(sql, params).fetchall()
        overall = conn.execute(
            f"SELECT {agg}(value) FROM {METRIC_TABLE} WHERE {where}", params
        ).fetchone()[0]

    total = float(overall or 0.0)
    slices = []
    for r in rows:
        key = "/".join(str(r[c]) for c in group_cols) if group_cols else "ALL"
        value = float(r["total"])
        slices.append({"key": key, "value": round(value, 4), "share": 0.0})
    slices.sort(key=lambda s: s["value"], reverse=True)
    if agg == "SUM":
        for s in slices:
            s["share"] = round(s["value"] / total, 4) if total else 0.0
    top = slices[: args.limit]
    others = round(sum(s["share"] for s in slices[args.limit :]), 4) if agg == "SUM" else 0.0
    values = [s["value"] for s in slices]
    stats = {
        "max": round(max(values), 2) if values else 0.0,
        "median": round(sorted(values)[len(values) // 2], 2) if values else 0.0,
        "concentration": round(top[0]["share"], 4) if top else 0.0,
    }
    if agg == "AVG":
        # 比率类没有可加占比，改报切片相对整体的偏离，模型才能判断哪片异常
        stats["overall"] = round(total, 4)
        stats["max_deviation"] = round(max(values) - total, 4) if values else 0.0
    stats["data_source"] = "snapshot"
    return ResultSummary(
        metric_id=args.metric_id,
        total=round(total, 4),
        slices=top,
        others_share=others,
        stats=stats,
        agg="avg" if agg == "AVG" else "sum",
        raw_ref=f"result#{new_trace_id()[:8]}/slice",
    )


def _query_project_one(args: QueryMetricArgs) -> ResultSummary:
    """项目一数据源：调用受控查询网关，不在本地读取分析快照。"""
    entry = _metric_entry(args.metric_id) or {}
    agg = "AVG" if entry.get("aggregation") == "avg" else "SUM"
    start = args.start or "2000-01-01"
    end = args.end or "2099-12-31"
    filters = [
        {"field": key, "op": "EQ", "value": str(value)}
        for key, value in args.filters.items()
    ]
    total_rows = project_one.query_metric(
        args.metric_id, start, end, group_by=[], filters=filters, limit=1
    )
    total = float(total_rows[0].get("total") or 0.0) if total_rows else 0.0
    if args.group_by:
        rows = project_one.query_metric(
            args.metric_id, start, end, group_by=list(args.group_by), filters=filters, limit=10000
        )
    else:
        rows = total_rows
    slices = []
    for row in rows:
        if args.group_by:
            key = "/".join(str(row.get(column, "")) for column in args.group_by)
        else:
            key = "ALL"
        value = row.get("total")
        if not isinstance(value, (int, float)):
            value = next(
                (
                    item for key, item in row.items()
                    if key != "1" and isinstance(item, (int, float)) and not isinstance(item, bool)
                ),
                0.0,
            )
        slices.append({"key": key, "value": round(float(value), 4), "share": 0.0})
    slices.sort(key=lambda item: item["value"], reverse=True)
    if agg == "SUM":
        for item in slices:
            item["share"] = round(item["value"] / total, 4) if total else 0.0
    top = slices[: args.limit]
    others = round(sum(item["share"] for item in slices[args.limit :]), 4) if agg == "SUM" else 0.0
    values = [item["value"] for item in slices]
    stats = {
        "max": round(max(values), 2) if values else 0.0,
        "median": round(sorted(values)[len(values) // 2], 2) if values else 0.0,
        "concentration": round(top[0]["share"], 4) if top else 0.0,
        "data_source": "project_one",
    }
    if agg == "AVG":
        stats["overall"] = round(total, 4)
        stats["max_deviation"] = round(max(values) - total, 4) if values else 0.0
    return ResultSummary(
        metric_id=args.metric_id,
        total=round(total, 4),
        slices=top,
        others_share=others,
        stats=stats,
        agg="avg" if agg == "AVG" else "sum",
        raw_ref=f"result#{new_trace_id()[:8]}/slice",
    )


def compare_period(
    metric_id: str,
    base_start: str,
    base_end: str,
    cmp_start: str,
    cmp_end: str,
    group_by: list[str] | None = None,
    limit: int = 5,
) -> dict:
    """同期/环比对比，返回差异矩阵 + 显著项（L1 §2.2 #3）。"""
    group_by = group_by or []
    common = QueryMetricArgs(metric_id=metric_id, group_by=group_by, start=base_start, end=base_end, limit=limit)
    cmp = QueryMetricArgs(metric_id=metric_id, group_by=group_by, start=cmp_start, end=cmp_end, limit=limit)
    base_summary = query_metric(common)
    cmp_summary = query_metric(cmp)
    base_map = {s["key"]: s["value"] for s in base_summary.slices}
    cmp_map = {s["key"]: s["value"] for s in cmp_summary.slices}
    rows = []
    for key in set(base_map) | set(cmp_map):
        b, c = base_map.get(key, 0.0), cmp_map.get(key, 0.0)
        delta = round((c - b) / b, 4) if b else None
        rows.append({"key": key, "base": b, "current": c, "delta_pct": delta})
    rows.sort(key=lambda r: abs(r["delta_pct"] or 0), reverse=True)
    significant = [r for r in rows if r["delta_pct"] is not None and abs(r["delta_pct"]) >= 0.2]
    return {
        "metric_id": metric_id,
        "agg": base_summary.agg,
        "base_window": [base_start, base_end],
        "current_window": [cmp_start, cmp_end],
        "rows": rows[:limit],
        "significant": significant[:limit],
        "raw_ref": f"result#compare/{metric_id}",
    }


def drill_dimension(args: QueryMetricArgs, parent_path: dict[str, str]) -> dict:
    """按维度分解贡献度，返回贡献 top-N 与建议下一层（L1 §2.2 #2）。"""
    summary = query_metric(args)
    contributions = [
        {
            "key": s["key"],
            "value": s["value"],
            "share": s["share"],
            "suggest_next": DIM_SUBTREE.get(s["key"].split("/")[0], "evidence"),
        }
        for s in summary.slices
    ]
    return {
        "parent_path": parent_path,
        "metric_id": args.metric_id,
        "agg": summary.agg,
        "contributions": contributions,
        "others_share": summary.others_share,
        "raw_ref": summary.raw_ref,
    }


def recent_window(anchor: str, days: int = 30) -> tuple[str, str]:
    end = date.fromisoformat(anchor[:10])
    return (end - timedelta(days=days)).isoformat(), end.isoformat()
