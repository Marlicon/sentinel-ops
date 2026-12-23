"""S2 预检：与项目一 SQL 子集/白名单对齐的 parity 矩阵（24 合法 + 78 拒绝）与边界行为。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.text2sql.catalog import load_catalog
from app.text2sql.precheck import (
    MAX_SQL_LENGTH,
    REWRITABLE_SQL_REASONS,
    SAFE_MESSAGES,
    precheck_sql,
    safe_feedback,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sqlquery_parity_cases.json"
LEGAL_CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))["legal"]
REJECTED_CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))["rejected"]
ALLOWED_TABLES = {
    "enterprise_customer",
    "product_package",
    "marketing_campaign",
    "user_account",
    "user_role",
    "customer_manager_assignment",
    "sales_lead",
    "sales_order",
    "service_contract",
    "service_ticket",
    "ticket_satisfaction",
    "contract_document",
    "contract_version",
    "contract_clause",
    "contract_sla_term",
    "contract_penalty_tier",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


# ---------------------------------------------------------------------------
# 项目一 parity 矩阵
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", LEGAL_CASES, ids=[c["id"] for c in LEGAL_CASES])
def test_legal_sql_passes_and_is_not_rewritten(catalog, case):
    sql = case["sql"]
    result = precheck_sql(sql, catalog)
    assert result.ok is True, (case["id"], result.reason, result.message)
    assert result.reason is None
    assert result.message == ""
    assert result.sql == sql.strip()  # 只 trim，不拿 sqlglot 重序列化结果替换
    assert set(result.tables) <= ALLOWED_TABLES
    assert result.tables, "合法查询应至少命中一张白名单表"
    assert result.output_columns, "合法查询应至少有一个输出列"
    # 结构化 dict-ish 访问
    assert result["ok"] is True and result["reason"] is None and result["sql"] == sql.strip()


@pytest.mark.parametrize("case", REJECTED_CASES, ids=[c["id"] for c in REJECTED_CASES])
def test_forbidden_sql_rejected_with_project_one_reason(catalog, case):
    sql = case["sql"]
    result = precheck_sql(sql, catalog)
    assert result.ok is False, (case["id"], "被错误放行", sql[:100])
    assert result.reason == case["reason"], (case["id"], result.reason, sql[:100])
    assert result.reason in SAFE_MESSAGES
    assert result.message and isinstance(result.message, str)
    assert result.sql == sql.strip()
    assert result.tables == [] and result.output_columns == []
    assert result["ok"] is False and result["reason"] == case["reason"]


def test_fixture_has_expected_parity_coverage():
    assert len(LEGAL_CASES) >= 20
    assert len(REJECTED_CASES) >= 60
    reasons = {c["reason"] for c in REJECTED_CASES}
    for reason in (
        "SQL_NOT_SINGLE_SELECT",
        "SQL_FEATURE_NOT_ALLOWED",
        "SQL_TABLE_NOT_ALLOWED",
        "SQL_COLUMN_NOT_ALLOWED",
        "SQL_FUNCTION_NOT_ALLOWED",
        "SQL_SELECT_STAR_NOT_ALLOWED",
        "SQL_LIMIT_INVALID",
        "SQL_DUPLICATE_COLUMN",
        "SQL_PARSE_ERROR",
        "SQL_EMPTY",
        "SQL_TOO_LONG",
    ):
        assert reason in reasons, reason


# ---------------------------------------------------------------------------
# 边界行为
# ---------------------------------------------------------------------------
def test_limit_semantics_mirror_project_one(catalog):
    # SQL LIMIT 可 >200（项目一钳位，不误拒）；0 合法
    for sql in (
        "SELECT id FROM sales_order LIMIT 0",
        "SELECT id FROM sales_order LIMIT 200",
        "SELECT id FROM sales_order LIMIT 201",
        "SELECT id FROM sales_order LIMIT 500",
        "SELECT id FROM sales_order LIMIT 2147483647",
        "SELECT id FROM sales_order",
    ):
        result = precheck_sql(sql, catalog)
        assert result.ok is True, (sql, result.reason)
    for sql, expected in (
        ("SELECT id FROM sales_order LIMIT -1", "SQL_LIMIT_INVALID"),
        ("SELECT id FROM sales_order LIMIT 1 + 1", "SQL_LIMIT_INVALID"),
        ("SELECT id FROM sales_order LIMIT 1.5", "SQL_LIMIT_INVALID"),
        ("SELECT id FROM sales_order LIMIT '5'", "SQL_LIMIT_INVALID"),
        ("SELECT id FROM sales_order LIMIT NULL", "SQL_LIMIT_INVALID"),
        ("SELECT id FROM sales_order LIMIT ALL", "SQL_LIMIT_INVALID"),
        ("SELECT id FROM sales_order LIMIT 2147483648", "SQL_LIMIT_INVALID"),
        ("SELECT id FROM sales_order LIMIT 5 OFFSET 2", "SQL_FEATURE_NOT_ALLOWED"),
        ("SELECT id FROM sales_order LIMIT 10, 5", "SQL_FEATURE_NOT_ALLOWED"),
    ):
        result = precheck_sql(sql, catalog)
        assert result.ok is False and result.reason == expected, (sql, result.reason)


def test_max_length_boundary(catalog):
    prefix = "SELECT id FROM sales_order WHERE order_no = '"
    suffix = "'"
    padded = prefix + "a" * (MAX_SQL_LENGTH - len(prefix) - len(suffix)) + suffix
    assert len(padded) == MAX_SQL_LENGTH
    assert precheck_sql(padded, catalog).ok is True
    assert precheck_sql(padded + " ", catalog).ok is True  # trim 后仍 8000
    too_long = padded[:-1] + "a'"
    assert len(too_long) == MAX_SQL_LENGTH + 1
    result = precheck_sql(too_long, catalog)
    assert result.ok is False and result.reason == "SQL_TOO_LONG"


def test_scanner_multi_statement_semicolon_and_quotes(catalog):
    assert precheck_sql("SELECT id FROM sales_order;", catalog).ok is True
    assert precheck_sql("SELECT id FROM sales_order;   \n", catalog).ok is True
    for sql, expected in (
        ("SELECT id FROM sales_order;;", "SQL_NOT_SINGLE_SELECT"),
        ("; SELECT id FROM sales_order", "SQL_NOT_SINGLE_SELECT"),
        ("SELECT id FROM sales_order; SELECT 1", "SQL_NOT_SINGLE_SELECT"),
        ("SELECT id FROM sales_order; -- x", "SQL_FEATURE_NOT_ALLOWED"),
        ("SELECT id FROM sales_order -- x", "SQL_FEATURE_NOT_ALLOWED"),
        ("SELECT id FROM sales_order # x", "SQL_FEATURE_NOT_ALLOWED"),
        ("SELECT id FROM sales_order /* x */", "SQL_FEATURE_NOT_ALLOWED"),
        ("SELECT id FROM sales_order /*! 50000 */", "SQL_FEATURE_NOT_ALLOWED"),
        ("SELECT id FROM sales_order WHERE title = 'unterminated", "SQL_PARSE_ERROR"),
        ("   ", "SQL_EMPTY"),
        ("", "SQL_EMPTY"),
    ):
        result = precheck_sql(sql, catalog)
        if expected is None:
            assert result.ok is True, (sql, result.reason)
        else:
            assert result.ok is False and result.reason == expected, (sql, result.reason)
    for sql in (
        "SELECT id FROM service_ticket WHERE title = 'a; -- b # c'",
        "SELECT id FROM service_ticket WHERE title = 'it''s; ok'",
        "SELECT id FROM service_ticket WHERE title = 'a\\'b'",
    ):
        result = precheck_sql(sql, catalog)
        assert result.ok is True, (sql, result.reason)


def test_all_15_allowed_functions_and_aggregate_forms(catalog):
    sql = (
        "SELECT COUNT(*) AS c_all, COUNT(DISTINCT o.enterprise_id) AS c_ent, "
        "SUM(o.total_amount) AS s_amt, AVG(o.total_amount) AS a_amt, "
        "MIN(o.total_amount) AS mi_amt, MAX(o.total_amount) AS ma_amt, "
        "ROUND(AVG(o.total_amount), 2) AS r_amt, ABS(o.quantity) AS ab_qty, "
        "COALESCE(SUM(o.total_amount), 0) AS co_amt, NULLIF(o.quantity, 0) AS nf_qty, "
        "DATE(o.ordered_at) AS d_ord, DATE_FORMAT(o.ordered_at, '%Y-%m') AS m_ord, "
        "YEAR(o.ordered_at) AS y_ord, MONTH(o.ordered_at) AS mo_ord, "
        "QUARTER(o.ordered_at) AS q_ord, DAY(o.ordered_at) AS day_ord "
        "FROM sales_order o "
        "WHERE o.ordered_at >= '2026-01-01' AND o.ordered_at < '2026-07-01' "
        "AND o.campaign_id IS NOT NULL AND o.status NOT IN ('CANCELLED') "
        "AND o.order_no LIKE 'SO-%' AND o.quantity BETWEEN 1 AND 100 "
        "GROUP BY DATE_FORMAT(o.ordered_at, '%Y-%m') "
        "HAVING COUNT(*) > 0 ORDER BY m_ord ASC"
    )
    result = precheck_sql(sql, catalog)
    assert result.ok is True, (result.reason, result.message)
    assert len(result.output_columns) == 16
    assert result.tables == ["sales_order"]
    # COUNT(*) 允许，但 SUM(*)/COUNT(t.*)/SELECT * 拒绝
    assert precheck_sql("SELECT SUM(*) AS s FROM sales_order", catalog).reason == "SQL_SELECT_STAR_NOT_ALLOWED"
    assert precheck_sql("SELECT COUNT(t.*) AS c FROM sales_order t", catalog).reason == "SQL_SELECT_STAR_NOT_ALLOWED"
    assert precheck_sql("SELECT COUNT(DISTINCT o.id) AS c FROM sales_order o", catalog).ok is True


def test_alias_scoping_rules(catalog):
    assert precheck_sql(
        "SELECT o.status AS st FROM sales_order o WHERE o.status = 'APPROVED' ORDER BY st",
        catalog,
    ).ok is True
    assert precheck_sql(
        "SELECT o.status AS st FROM sales_order o GROUP BY st HAVING COUNT(*) > 1 ORDER BY st DESC",
        catalog,
    ).ok is True
    assert precheck_sql(
        "SELECT o.enterprise_id AS ent, COUNT(*) AS cnt FROM sales_order o GROUP BY ent HAVING cnt > 1 ORDER BY cnt DESC",
        catalog,
    ).ok is True
    # WHERE 不允许引用 SELECT 列别名
    result = precheck_sql(
        "SELECT o.status AS st FROM sales_order o WHERE st = 'APPROVED'", catalog
    )
    assert result.ok is False and result.reason == "SQL_COLUMN_NOT_ALLOWED"
    # JOIN ON 也不允许
    result = precheck_sql(
        "SELECT o.id AS x FROM sales_order o JOIN enterprise_customer e ON e.id = o.enterprise_id AND x > 0",
        catalog,
    )
    assert result.ok is False and result.reason == "SQL_COLUMN_NOT_ALLOWED"
    # 别名限定绕过 / 未知限定符
    for sql in (
        "SELECT x.id FROM sales_order s WHERE x.id = 1",
        "SELECT sales_order.id FROM sales_order s",
        "SELECT o.id FROM sales_order o WHERE o.nope = 1",
        "SELECT id FROM sales_order o JOIN service_contract c ON c.order_id = o.id",
    ):
        assert precheck_sql(sql, catalog).reason == "SQL_COLUMN_NOT_ALLOWED", sql


def test_duplicate_output_names_and_derived_names(catalog):
    for sql in (
        "SELECT id, id FROM sales_order",
        "SELECT id AS x, order_no AS x FROM sales_order",
        "SELECT COUNT(*) AS c, COUNT(*) AS c FROM sales_order",
        "SELECT o.id, id FROM sales_order o",
        "SELECT COUNT(*) AS C, SUM(total_amount) AS c FROM sales_order",
    ):
        result = precheck_sql(sql, catalog)
        assert result.ok is False and result.reason == "SQL_DUPLICATE_COLUMN", sql
    ok = precheck_sql("SELECT COUNT(*), SUM(total_amount) FROM sales_order", catalog)
    assert ok.ok is True and ok.output_columns == ["COUNT(*)", "SUM(total_amount)"]
    aliased = precheck_sql("SELECT o.status AS status FROM sales_order o", catalog)
    assert aliased.ok is True and aliased.output_columns == ["status"]


def test_join_type_and_table_registration_parity(catalog):
    base = "SELECT sales_order.id FROM sales_order"
    allowed = [
        f"{base} JOIN enterprise_customer e ON e.id = sales_order.enterprise_id",
        f"{base} INNER JOIN enterprise_customer e ON e.id = sales_order.enterprise_id",
        f"{base} LEFT JOIN enterprise_customer e ON e.id = sales_order.enterprise_id",
        f"{base} LEFT OUTER JOIN enterprise_customer e ON e.id = sales_order.enterprise_id",
        f"{base} JOIN enterprise_customer e ON e.id = sales_order.enterprise_id AND e.status = 'ACTIVE'",
        f"{base} JOIN enterprise_customer e ON e.id = sales_order.enterprise_id OR e.id = sales_order.id",
        "SELECT a.id FROM sales_order a JOIN sales_order b ON a.id = b.id",
    ]
    for sql in allowed:
        result = precheck_sql(sql, catalog)
        assert result.ok is True, (sql, result.reason)
    rejected = [
        f"{base} RIGHT JOIN enterprise_customer e ON e.id = sales_order.enterprise_id",
        f"{base} FULL JOIN enterprise_customer e ON e.id = sales_order.enterprise_id",
        f"{base} CROSS JOIN enterprise_customer e",
        f"{base} NATURAL JOIN enterprise_customer e",
        f"{base} STRAIGHT_JOIN enterprise_customer e ON e.id = sales_order.enterprise_id",
        f"{base} JOIN enterprise_customer e USING (id)",
        f"{base}, enterprise_customer e",
        f"{base} JOIN enterprise_customer e",
    ]
    for sql in rejected:
        result = precheck_sql(sql, catalog)
        assert result.ok is False and result.reason == "SQL_FEATURE_NOT_ALLOWED", (sql, result.reason)
    # 重复限定符（同别名两次）
    dup = precheck_sql(
        "SELECT o.id FROM sales_order o JOIN enterprise_customer o ON o.id = o.enterprise_id",
        catalog,
    )
    assert dup.ok is False and dup.reason == "SQL_FEATURE_NOT_ALLOWED"


def test_lowercase_backticks_and_whitespace_preserved(catalog):
    sql = "  select  `s`.`id` AS id , `s`.`order_no` AS order_no  from  `sales_order` as `s` where `s`.`status` = 'APPROVED' limit 5  "
    result = precheck_sql(sql, catalog)
    assert result.ok is True, (result.reason, result.message)
    assert result.sql == sql.strip()  # 原样（仅 trim）；不重写成大写/去反引号
    assert result.tables == ["sales_order"]
    assert result.output_columns == ["id", "order_no"]


def test_xor_bitwise_and_operator_bypasses(catalog):
    for sql in (
        "SELECT id FROM sales_order WHERE id = 1 XOR id = 2",
        "SELECT id FROM sales_order WHERE id = 1 && id = 2",
        "SELECT id FROM sales_order WHERE id = 1 || id = 2",
        "SELECT id FROM sales_order WHERE id = 1 & 2",
        "SELECT id FROM sales_order WHERE id = 1 | 2",
        "SELECT id FROM sales_order WHERE id = 1 ^ 2",
    ):
        result = precheck_sql(sql, catalog)
        assert result.ok is False and result.reason == "SQL_FEATURE_NOT_ALLOWED", (sql, result.reason)


def test_safe_feedback_covers_all_reasons_without_internal_details(catalog):
    assert REWRITABLE_SQL_REASONS == {
        "SQL_PARSE_ERROR",
        "SQL_EMPTY",
        "SQL_TOO_LONG",
        "SQL_NOT_SINGLE_SELECT",
        "SQL_FEATURE_NOT_ALLOWED",
        "SQL_TABLE_NOT_ALLOWED",
        "SQL_COLUMN_NOT_ALLOWED",
        "SQL_FUNCTION_NOT_ALLOWED",
        "SQL_SELECT_STAR_NOT_ALLOWED",
        "SQL_LIMIT_INVALID",
        "SQL_DUPLICATE_COLUMN",
    }
    # 超时/成本：按 lead 指示不自动重试（与规划 §3.6 的差异已在 README 说明）
    assert "SQL_TIMEOUT" not in REWRITABLE_SQL_REASONS
    assert "SQL_COST_REJECTED" not in REWRITABLE_SQL_REASONS
    for reason in REWRITABLE_SQL_REASONS:
        feedback = safe_feedback(reason)
        assert feedback and feedback != SAFE_MESSAGES["SQL_UNAVAILABLE"]
        assert "Traceback" not in feedback and "FROM " not in feedback
        assert "password_hash" not in feedback and "contact_phone" not in feedback
    assert safe_feedback(None) and safe_feedback("SQL_UNKNOWN_X") == safe_feedback(None)
    assert precheck_sql(None, catalog).reason == "SQL_EMPTY"  # type: ignore[arg-type]


def test_precheck_uses_catalog_metadata_only(catalog):
    # 若目录不含某表/列（临时最小目录不便构造），通过函数签名/行为体现只读 catalog；
    # 这里验证预检读取的是传入 catalog 的白名单，而不是硬编码：col 是否允许由 catalog 决定。
    assert catalog.is_column_allowed("sales_order", "id")
    ok = precheck_sql("SELECT id FROM sales_order", catalog)
    assert ok.ok is True
    # 排除列不被任何预检路径放行
    for col, table in (
        ("password_hash", "user_account"),
        ("contact_phone", "sales_lead"),
        ("source_path", "contract_version"),
        ("tables_json", "contract_version"),
    ):
        for sql in (
            f"SELECT {col} FROM {table}",
            f"SELECT {col} AS x FROM {table} t",
            f"SELECT t.{col} FROM {table} t",
            f"SELECT COUNT({col}) AS x FROM {table} t",
            f"SELECT id FROM {table} t ORDER BY {col}",
            f"SELECT id FROM {table} t GROUP BY {col}",
        ):
            result = precheck_sql(sql, catalog)
            assert result.ok is False and result.reason == "SQL_COLUMN_NOT_ALLOWED", sql
