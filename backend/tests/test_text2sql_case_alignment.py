"""Text2SQL 评测题卡与 schema linking 的对齐回归。

这些断言来自实验设计审查：D07 的参考 SQL 需要 contract_sla_term、E10 的
“销售业绩”题需要让销售表可见；31 条 reference SQL 引用的表必须全部被
link_question 覆盖，否则核心分数会混入 linking 缺口。
"""

from __future__ import annotations

from pathlib import Path

import sqlglot
import yaml
from sqlglot import exp

from app.text2sql.catalog import load_catalog
from app.text2sql.prompts import build_user_prompt
from app.text2sql.schema_linker import link_question

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "eval" / "text2sql_cases.yaml"


def _cases() -> dict[str, dict]:
    return {c["id"]: c for c in yaml.safe_load(CASES.read_text(encoding="utf-8"))["cases"]}


def _reference_tables(sql: str | None) -> set[str]:
    out: set[str] = set()
    if not sql:
        return out
    for statement in sqlglot.parse(sql, read="mysql"):
        for table in statement.find_all(exp.Table):
            if table.name:
                out.add(str(table.name).lower())
    return out


def test_reference_sql_tables_are_all_linked_in_all_40_cases() -> None:
    cat = load_catalog()
    cases = _cases()
    checked = 0
    missing: list[tuple[str, list[str]]] = []
    for case_id, case in cases.items():
        ref = _reference_tables(case.get("reference_sql"))
        if not ref:
            continue
        checked += 1
        linked = set(link_question(cat, case["question"]).tables)
        if not ref <= linked:
            missing.append((case_id, sorted(ref - linked)))
    assert checked == 31
    assert missing == []


def test_d07_links_contract_sla_term_and_prompt_exposes_penalty_annual_cap() -> None:
    cat = load_catalog()
    case = _cases()["D07"]
    link = link_question(cat, case["question"])
    assert "contract_sla_term" in link.tables
    prompt = build_user_prompt(cat, link, case["question"])
    assert "contract_sla_term" in prompt
    assert "penalty_annual_cap" in prompt
    assert "年度累计减免上限" in prompt


def test_e10_links_sales_tables_for_ambiguous_sales_performance_question() -> None:
    cat = load_catalog()
    case = _cases()["E10"]
    link = link_question(cat, case["question"])
    assert "sales_order" in link.tables
    assert "sales_lead" in link.tables
    assert link.linking_mode == "linked"
