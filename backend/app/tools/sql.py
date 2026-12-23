"""run_sql_readonly（L1 §2.2 #9）：高风险面，约束写在工具内而非 prompt 里。

sqlglot AST 白名单：只读 / 单条 / 表列白名单 / 禁止 UNION 与写语句；
强制行级谓词注入（scope region）+ LIMIT 上限 + EXPLAIN QUERY PLAN 双阈值。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlglot
from pydantic import BaseModel, Field, field_validator
from sqlglot import exp

from app.common import data_paths
from app.common.errors import new_trace_id
from app.config import settings

ROOT = Path(__file__).resolve().parents[3]
DB_PATH = data_paths.PACK_DB

ALLOWED_TABLES = {
    "agent_metric_daily", "agent_runtime_anomaly", "service_ticket", "ticket_satisfaction",
    "enterprise_customer", "service_contract", "sales_order", "marketing_campaign",
    "product_package", "customer_manager_assignment", "sales_lead", "user_account",
    "user_role",
}
MAX_ROWS = 200


class ReadonlySqlArgs(BaseModel):
    sql: str = Field(min_length=6, max_length=2000)
    scope_region: str | None = None
    limit: int = Field(default=50, ge=1, le=MAX_ROWS)

    @field_validator("sql")
    @classmethod
    def no_comment_bypass(cls, v: str) -> str:
        lowered = v.lower()
        if "--" in v or "/*" in v:
            raise ValueError("禁止注释")
        if any(
            k in lowered
            for k in ("pragma", "attach", "load_extension", "insert ", "update ", "delete ", "drop ", "create ", "alter ")
        ):
            raise ValueError("仅允许 SELECT")
        return v.strip()


def _reject(reason: str) -> dict:
    return {"ok": False, "reason": reason, "retryable": False, "traceId": new_trace_id(), "layer": "tool"}


def run_sql(sql: str, scope_region: str | None = None, limit: int = 50) -> dict:
    """工具对外入口：Pydantic 校验失败也返回统一结构化 reason，不向模型抛异常。"""
    try:
        args = ReadonlySqlArgs(sql=sql, scope_region=scope_region, limit=limit)
    except ValueError as exc:
        return _reject(f"参数校验失败: {exc}")
    return run_sql_readonly(args)


def run_sql_readonly(args: ReadonlySqlArgs) -> dict:
    if settings.data_source == "project_one":
        return _reject("full 模式不开放本地 SQL 兜底，请改用 query_metric")
    try:
        statements = sqlglot.parse(args.sql, read="sqlite")
    except sqlglot.errors.SqlglotError:
        return _reject("SQL 解析失败")
    if len(statements) != 1 or statements[0] is None:
        return _reject("仅允许单条 SELECT")

    ast = statements[0]
    if not isinstance(ast, exp.Select):
        return _reject("仅允许 SELECT")
    if ast.find(exp.Union) or ast.find(exp.Insert) or ast.find(exp.Update) or ast.find(exp.Delete):
        return _reject("禁止集合与写操作")

    tables = {t.name for t in ast.find_all(exp.Table)}
    unknown = tables - ALLOWED_TABLES
    if unknown or not tables:
        return _reject(f"表不在白名单: {sorted(unknown) or '无表'}")

    with sqlite3.connect(str(DB_PATH)) as conn:
        known = set()
        for table in tables:
            known |= {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        columns = {c.name for c in ast.find_all(exp.Column)}
        unknown_cols = columns - known
        if unknown_cols:
            return _reject(f"列不在白名单: {sorted(unknown_cols)}")

        # 行级谓词注入：scope 明确时强制加 region 过滤，防止跨区读取
        if args.scope_region and "region" in known:
            ast = ast.where(
                exp.EQ(
                    this=exp.Column(this=exp.Identifier(this="region")),
                    expression=exp.Literal.string(args.scope_region),
                )
            )

        requested = int(ast.args["limit"].expression.this) if ast.args.get("limit") else args.limit
        if requested > MAX_ROWS:
            return _reject(f"LIMIT 超过上限 {MAX_ROWS}")
        ast = ast.limit(min(requested, args.limit))

        sql = ast.sql(dialect="sqlite")
        plan = conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
        detail = " ".join(str(row[3]) for row in plan).upper()
        if "SCAN" in detail and "SEARCH" not in detail:
            return _reject("EXPLAIN 阈值：全表扫描，需补过滤条件")

        cursor = conn.execute(sql)
        column_names = [d[0] for d in cursor.description] if cursor.description else []
        rows = [list(r) for r in cursor.fetchmany(MAX_ROWS)]

    return {
        "ok": True,
        "sql": sql,
        "columns": column_names,
        "rows": rows,
        "row_count": len(rows),
        "explain": plan[:3],
        "raw_ref": f"result#sql/{new_trace_id()[:8]}",
        "traceId": new_trace_id(),
        "layer": "tool",
    }
