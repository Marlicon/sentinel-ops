"""驾驶舱数据聚合：从 lite 快照读取指标卡、趋势、异常事件流与区域热力。

读操作，不写业务数据；数据源由 config.data_source 决定，full 模式后续接项目一 API。
当前实现统一走快照（lite 与 full 的 snapshot 数据源一致）。

聚合口径来自指标目录：计数/金额类求和，比率/均值类取平均。
切片化之后同一指标每天有多行，一律 AVG 会把「总量」显示成「每片均值」。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.common import data_paths
from app.common.anomalies import runtime_events

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT_DB = data_paths.PACK_DB
CATALOG = data_paths.METRIC_CATALOG_PATH
METRIC_TABLE = "agent_metric_daily"

# 驾驶舱四个指标卡对应的指标与展示名
KPI_METRICS = [
    ("sales_order_count", "销售订单数", "笔"),
    ("ticket_count", "服务工单量", "单"),
    ("ticket_sla_breach_rate", "SLA 超期率", "%"),
    ("ticket_satisfaction_avg", "满意度均分", "分"),
]


def agg_of(metric_id: str) -> str:
    """按指标目录取聚合口径；目录缺失时退回 AVG（最保守，不会把比率加错）。

    公开出来给报告快照复用：驾驶舱和报告必须用同一条口径规则，
    否则同一个指标在两处会算出不同的数。
    """
    if not CATALOG.exists():
        return "AVG"
    for m in json.loads(CATALOG.read_text(encoding="utf-8")):
        if m["metricId"] == metric_id:
            return "AVG" if m.get("aggregation") == "avg" else "SUM"
    return "AVG"


_agg_of = agg_of


def _connect() -> sqlite3.Connection:
    if not SNAPSHOT_DB.exists():
        raise FileNotFoundError(f"快照不存在：{SNAPSHOT_DB}，先运行 python scripts/generate_snapshot.py")
    conn = sqlite3.connect(SNAPSHOT_DB)
    conn.row_factory = sqlite3.Row
    return conn


def get_kpis() -> list[dict]:
    conn = _connect()
    try:
        result = []
        for metric_id, label, unit in KPI_METRICS:
            agg = _agg_of(metric_id)
            # v1 的指标是由业务事实逐行观测的，不同指标的最新观测日可能不同
            # （如满意度停在 09-18、工单数到 09-29）；KPI 必须按各自的最新日期取窗口。
            latest = conn.execute(
                f"SELECT MAX(stat_date) FROM {METRIC_TABLE} WHERE metric_id=?", (metric_id,)
            ).fetchone()[0]
            if latest is None:
                result.append({"metric_id": metric_id, "label": label, "value": 0, "unit": unit})
                continue
            row = conn.execute(
                f"SELECT {agg}(value) AS value FROM {METRIC_TABLE} "
                "WHERE metric_id=? AND stat_date>?",
                (metric_id, _days_before(latest, 7)),
            ).fetchone()
            value = round(row["value"], 4) if row["value"] is not None else 0
            if unit == "%":
                value = round(value * 100, 2)
            result.append({"metric_id": metric_id, "label": label, "value": value, "unit": unit})
        return result
    finally:
        conn.close()


def get_trend(metric_id: str, days: int = 30) -> list[dict]:
    conn = _connect()
    try:
        agg = _agg_of(metric_id)
        rows = conn.execute(
            f"SELECT stat_date, {agg}(value) AS value FROM {METRIC_TABLE} "
            "WHERE metric_id=? GROUP BY stat_date ORDER BY stat_date DESC LIMIT ?",
            (metric_id, days),
        ).fetchall()
        return [{"date": r["stat_date"], "value": round(r["value"], 4)} for r in reversed(rows)]
    finally:
        conn.close()


def get_anomalies(limit: int = 20) -> list[dict]:
    events = runtime_events()
    events.sort(key=lambda e: e["detected_at"], reverse=True)
    return [
        {
            "case_id": e["case_id"],
            "detected_at": e["detected_at"],
            "metric_id": e.get("metric_id", ""),
            "metric_name": e["metric_name"],
            "symptom_text": e["symptom_text"],
            "scope": e["scope"],
            "deviation_ratio": e["deviation_ratio"],
            "zscore": e["zscore"],
        }
        for e in events[:limit]
    ]


def get_heatmap(metric_id: str = "ticket_count") -> list[dict]:
    conn = _connect()
    try:
        latest = conn.execute(f"SELECT MAX(stat_date) FROM {METRIC_TABLE}").fetchone()[0]
        agg = _agg_of(metric_id)
        rows = conn.execute(
            f"SELECT region, {agg}(value) AS value FROM {METRIC_TABLE} "
            "WHERE metric_id=? AND stat_date>? GROUP BY region",
            (metric_id, _days_before(latest, 30)),
        ).fetchall()
        return [{"region": r["region"], "value": round(r["value"], 2)} for r in rows]
    finally:
        conn.close()


def get_subscription_channels() -> list[dict]:
    """驾驶舱的「我的关注」摘要：读取整改台账里的订阅规则，不再返回示例占位。"""
    from app.actions import store

    frequency_label = {"daily": "每日", "weekly": "每周", "realtime": "实时"}
    items: list[dict] = []
    for rule in store.list_subscriptions():
        scope = rule.get("scope") or {}
        region = scope.get("region") or "全域"
        values = " / ".join(str(v) for v in scope.values()) or "全域"
        items.append({
            "id": rule["rule_id"],
            "name": f"{region}异常关注",
            "scope": values,
            "frequency": frequency_label.get(rule.get("frequency", "daily"), "每日"),
            "enabled": bool(rule.get("active")),
        })
    return items


def _days_before(date_str: str, days: int) -> str:
    from datetime import datetime, timedelta

    dt = datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=days)
    return dt.strftime("%Y-%m-%d")
