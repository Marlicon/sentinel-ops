"""把项目二的合成分析数据集导出到项目一（P1-1 迁移工具）。

输出：
- 项目一 sql/agent-metric-daily-seed.sql.gz
- 项目一 sql/agent-runtime-anomaly-seed.sql

迁移后项目一持有派生分析数据集；项目二在 full 模式通过项目一 API 读取。
运行时异常按 region 归属企业 1/2，其余区域标记 enterprise_id=0（平台可见）。
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "data" / "snapshot.db"
RUNTIME = ROOT / "data" / "runtime_anomalies.jsonl"
PROJECT_ONE = ROOT.parents[1] / "项目一"
METRIC_OUTPUT = PROJECT_ONE / "sql" / "agent-metric-daily-seed.sql.gz"
ANOMALY_OUTPUT = PROJECT_ONE / "sql" / "agent-runtime-anomaly-seed.sql"

ENTERPRISE_BY_REGION = {"华东": 1, "华南": 2}


def _sql(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace("\\", "\\\\").replace("'", "''")
    return f"'{text}'"


def _enterprise(region: object) -> int:
    return ENTERPRISE_BY_REGION.get(str(region or ""), 0)


def export_metrics() -> int:
    if not SNAPSHOT.exists():
        raise FileNotFoundError(f"missing snapshot: {SNAPSHOT}")
    columns = [
        "metric_id", "stat_date", "region", "industry", "category", "product_code",
        "campaign_id", "priority", "assignee_id", "value", "anomaly_case_id",
    ]
    con = sqlite3.connect(SNAPSHOT)
    con.row_factory = sqlite3.Row
    rows = con.execute(f"SELECT {', '.join(columns)} FROM metric_daily ORDER BY id").fetchall()
    con.close()
    insert_head = (
        "INSERT INTO agent_metric_daily "
        "(enterprise_id, metric_id, stat_date, region, industry, category, product_code, "
        "campaign_id, priority, assignee_id, value, anomaly_case_id) VALUES "
    )
    METRIC_OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(METRIC_OUTPUT, "wt", encoding="utf-8", newline="\n", compresslevel=9) as handle:
        handle.write("SET NAMES utf8mb4;\n")
        for start in range(0, len(rows), 1000):
            values = []
            for row in rows[start:start + 1000]:
                values.append("(" + ", ".join([
                    _sql(_enterprise(row["region"])),
                    *(
                        _sql(row[column] if column != "anomaly_case_id" else (row[column] or "-"))
                        for column in columns
                    ),
                ]) + ")")
            handle.write(insert_head + ",\n".join(values) + ";\n")
    return len(rows)


def export_anomalies() -> int:
    if not RUNTIME.exists():
        raise FileNotFoundError(f"missing runtime anomalies: {RUNTIME}")
    events = [json.loads(line) for line in RUNTIME.read_text(encoding="utf-8").splitlines() if line.strip()]
    columns = [
        "enterprise_id", "case_id", "detected_at", "window_start", "window_end", "metric_id",
        "metric_name", "scope_json", "observed_value", "baseline_value", "deviation_ratio",
        "zscore", "symptom_text",
    ]
    insert_head = (
        "INSERT INTO agent_runtime_anomaly "
        "(" + ", ".join(columns) + ") VALUES "
    )
    values = []
    for event in events:
        scope = event.get("scope") or {}
        values.append("(" + ", ".join([
            _sql(_enterprise(scope.get("region"))),
            _sql(event.get("case_id")),
            _sql(event.get("detected_at")),
            _sql(event.get("window_start")),
            _sql(event.get("window_end")),
            _sql(event.get("metric_id")),
            _sql(event.get("metric_name")),
            _sql(json.dumps(scope, ensure_ascii=False)),
            _sql(event.get("observed_value")),
            _sql(event.get("baseline_value")),
            _sql(event.get("deviation_ratio")),
            _sql(event.get("zscore")),
            _sql(event.get("symptom_text")),
        ]) + ")")
    ANOMALY_OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    ANOMALY_OUTPUT.write_text(
        "-- 项目一运行态异常数据（由项目二 scripts/export_project_one_analytics.py 生成）。\n"
        "SET NAMES utf8mb4;\n"
        "DELETE FROM agent_runtime_anomaly;\n"
        + insert_head + ",\n".join(values) + ";\n",
        encoding="utf-8",
    )
    return len(values)


def main() -> int:
    metrics = export_metrics()
    anomalies = export_anomalies()
    print(f"exported metrics={metrics} anomalies={anomalies} -> {PROJECT_ONE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
