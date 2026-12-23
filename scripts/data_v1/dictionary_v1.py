"""D3：从冻结 schema/数据/指标目录导出 text2sql 数据字典（JSON，不含任何秘密值）。"""

from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal

from . import DATASET_VERSION, GENERATOR_VERSION, RANDOM_SEED, AS_OF_DATE, WINDOW_START, WINDOW_END
from .contracts_v1 import TERM_CYCLE, TERM_NAMES, TERM_ORDER, TERM_UNIT
from .metrics_v1 import metric_catalog_for_export
from .schema import COMMON_PITFALLS, RELATIONSHIPS, TABLES, TEXT2SQL_FUNCTIONS


def _sample_values(rows: list[dict] | list[tuple] | None, column: str, allowed: bool) -> list:
    """最多 3 个非空去重样例；敏感/非白名单列不输出实际值。"""
    if not rows or not allowed:
        return []
    out = []
    for row in rows:
        if isinstance(row, dict):
            if column not in row:
                continue
            value = row[column]
        else:
            continue
        if value is None:
            continue
        text = str(value).strip()
        if text in out or not text:
            continue
        out.append(text[:120])
        if len(out) >= 3:
            break
    return out


def _json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, tuple):
        return list(value)
    return value


def build_data_dictionary(core: dict[str, list], row_counts: dict[str, int]) -> dict:
    tables_out = []
    for table in TABLES:
        columns_out = []
        for col in table.columns:
            allowed = bool(table.text2sql_allowed and (col.allow if col.allow is not None else True))
            allowed = allowed and not col.sensitive
            example = col.example
            if example is None and allowed:
                samples = _sample_values(core.get(table.name), col.name, allowed)
                example = samples[0] if samples else None
            columns_out.append(OrderedDict([
                ("name", col.name),
                ("type", col.type),
                ("nullable", col.nullable),
                ("description", col.description),
                ("semanticType", col.semantic),
                ("enumValues", list(col.enum) if col.enum else None),
                ("unit", col.unit),
                ("example", _json_value(example)),
                ("sampleValues", _sample_values(core.get(table.name), col.name, allowed)),
                ("isTimeField", col.semantic == "time"),
                ("isMeasure", col.semantic == "measure"),
                ("text2sqlAllowed", allowed),
                ("text2sql_allowed", allowed),
                ("sensitive", col.sensitive),
                ("note", col.note),
            ]))
        tables_out.append(OrderedDict([
            ("name", table.name),
            ("businessName", table.business_name),
            ("description", table.description),
            ("grain", table.grain),
            ("primaryKey", list(table.primary_key)),
            ("timeColumn", table.time_column),
            ("rowCount", row_counts.get(table.name)),
            ("text2sqlAllowed", table.text2sql_allowed),
            ("text2sql_allowed", table.text2sql_allowed),
            ("sensitivity", "SENSITIVE" if any(c.sensitive for c in table.columns) else "INTERNAL"),
            ("note", table.note),
            ("columns", columns_out),
        ]))

    relationships = []
    for from_table, from_col, to_table, to_col, cardinality, desc in RELATIONSHIPS:
        relationships.append({
            "fromTable": from_table, "fromColumn": from_col,
            "toTable": to_table, "toColumn": to_col,
            "cardinality": cardinality, "description": desc,
            "joinSql": f"{from_table}.{from_col} = {to_table}.{to_col}",
            "usableInSqlV1": True,
        })

    allowed_tables = [t.name for t in TABLES if t.text2sql_allowed]
    excluded_tables = [t.name for t in TABLES if not t.text2sql_allowed]
    excluded_columns = []
    for t in TABLES:
        if not t.text2sql_allowed:
            continue
        for col in t.columns:
            allowed = (col.allow if col.allow is not None else True) and not col.sensitive
            if not allowed:
                excluded_columns.append({
                    "table": t.name, "column": col.name, "sensitive": col.sensitive,
                    "reason": col.note or ("敏感字段" if col.sensitive else "不在 text2sql 白名单"),
                })

    term_codes = []
    for code in TERM_ORDER:
        term_codes.append({
            "termCode": code, "termName": TERM_NAMES[code], "unit": TERM_UNIT[code],
            "cycle": TERM_CYCLE[code],
            "meaning": {
                "monthly_availability": "月度可用性目标（%）；数值 99.50 表示 99.50%",
                "p1_response": "P1 响应时限（分钟，原文可能以小时表述已换算）",
                "p1_recovery": "P1 恢复时限（分钟）",
                "p2_response": "P2 响应时限（分钟）",
                "p3_response": "P3 响应时限（分钟）",
                "penalty_single_incident_cap": "单次事故减免上限（当月服务费 %）",
                "penalty_annual_cap": "年度累计减免上限（%）",
            }[code],
        })

    return OrderedDict([
        ("dictionaryVersion", "sentinelops_data_v1.1.catalog.1.0.0"),
        ("datasetVersion", DATASET_VERSION),
        ("generatorVersion", GENERATOR_VERSION),
        ("randomSeed", RANDOM_SEED),
        ("asOfDate", AS_OF_DATE),
        ("window", {"start": WINDOW_START, "end": WINDOW_END}),
        ("conventions", {
            "time": "所有日期为业务日期；固定 as_of_date=2026-09-30。查询时间用字面量，不使用运行当天/NOW()。",
            "money": "金额单位元、DECIMAL(12,2)；total_amount 是订单金额快照，monthly_price 是产品月单价。",
            "ratio": "ticket_sla_breach_rate / lead_conversion_rate 的 value 为 0/1，AVG(value) 得 0–1 比率；展示为百分比时乘 100。",
            "contractVersion": "contract_sla_term / contract_penalty_tier 已按 version_id 存生效快照，直接 join 当前有效 version，不要跨版本重复累加。",
            "derivedMetrics": "agent_metric_daily 是 10 个指标的派生观测表，禁止 sql-query；指标查询走 POST /api/v1/queries。",
        }),
        ("tables", tables_out),
        ("relationships", relationships),
        ("metricCatalog", metric_catalog_for_export()),
        ("metricCatalogVersion", "sentinelops_metrics_v1.0.0"),
        ("metricDefinitionVersion", 2),
        ("contractTermCodes", term_codes),
        ("text2sqlWhitelist", {
            "tables": allowed_tables,
            "excludedTables": excluded_tables,
            "excludedColumns": excluded_columns,
            "functions": TEXT2SQL_FUNCTIONS,
            "sqlSubsetReference": "项目二_Text2SQL只读查询接口边界_20261218.md §4（单条 SELECT；允许 JOIN/WHERE/GROUP BY/HAVING/ORDER BY/LIMIT/聚合/DISTINCT；禁止 CTE/UNION/子查询/窗口函数/视图嵌套/注释绕过/多语句/SELECT *）。",
            "sensitiveNotExposed": ["user_account.password_hash", "sales_lead.contact_phone", "contract_version.source_path", "contract_version.tables_json"],
        }),
        # 接口边界文档 §4.1 使用的名字；与 text2sqlWhitelist.functions 完全同源。
        ("text2sql_allowed_functions", TEXT2SQL_FUNCTIONS),
        ("text2sql_allowed_tables", allowed_tables),
        ("commonPitfalls", COMMON_PITFALLS),
    ])
