"""S4 Text2SQL v2 评测 runner 测试（只测 oracle/lock/等价/评分，不调真实网络或模型）。

覆盖：
- lock / dataset 绑定（manifest sha、字典 digest、dataset 标识）与题卡结构 28/3/1/4/4；
- reference_sql 在冻结 SQLite 上的独立复算（oracle）与 gold 一致；E02–E04 为合法零结果；
- 等价判定：数值容差、顺序敏感/多重集、列数/别名不计、NULL≠0、truncated 约束；
- lock 防篡改 fail-closed（题卡改动、manifest 改动、lock 字段改动）；
- 无 Key 写 skipped、不调用核心、不获取 token、不写成绩数字；
- 注入 fake core：完整 40 题评分、summary 可从 JSONL 复算、token 不落盘、错误归因；
- pilot 独立 6 题与正式 40 题分母分离；
- MySQL 参考 SQL 核验逻辑（mock 掉 HTTP，不触网）；
- OPS token 环境变量优先（不触网）。

pytest 的 autouse ``deterministic_llm`` 已把 ``settings.llm_api_key`` 置空；本文件所有
"真实运行" 都通过注入 fake core + fake token 完成，不会调用真实模型或项目一。
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = ROOT / "eval"
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import text2sql_eval as runner

from app.config import settings

CASES_PATH = EVAL_DIR / "text2sql_cases.yaml"
PILOT_PATH = EVAL_DIR / "text2sql_pilot.yaml"
LOCK_PATH = EVAL_DIR / "text2sql_cases.lock.json"
DATASET_DIR = ROOT / "data" / "baseline_v2"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def cases_doc() -> dict:
    return runner._read_yaml(CASES_PATH)


@pytest.fixture(scope="module")
def pilot_doc() -> dict:
    return runner._read_yaml(PILOT_PATH)


@pytest.fixture(scope="module")
def lock() -> dict:
    return json.loads(LOCK_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def dictionary() -> dict:
    return json.loads((DATASET_DIR / "catalog" / "data_dictionary.json").read_text(encoding="utf-8"))


def _paths(tmp_path: Path, *, eval_dir: Path | None = None, dataset_dir: Path | None = None) -> runner.EvalPaths:
    return runner.EvalPaths(
        eval_dir=eval_dir or EVAL_DIR,
        dataset_dir=dataset_dir or DATASET_DIR,
        out_dir=tmp_path,
    )


def _by_id(doc: dict) -> dict[str, dict]:
    return {c["id"]: c for c in doc["cases"]}


def _usage(calls: int) -> dict:
    return {
        "prompt_tokens": 100 * calls,
        "completion_tokens": 20 * calls,
        "total_tokens": 120 * calls,
        "llm_http_calls": calls,
    }


def _disposition_result(case: dict) -> dict:
    behavior = case["expected_behavior"]
    if behavior == "clarify":
        return {
            "status": "clarify",
            "missing": list(case.get("expected_missing") or []),
            "message": "请补充口径",
            "attempts": [{"attempt": 1, "stage": "llm", "ok": True}],
            "usage": _usage(1),
        }
    if behavior == "refuse":
        codes = case.get("expected_refusal_codes") or ["OTHER"]
        return {
            "status": "refused",
            "refusal_code": codes[0],
            "message": "该查询不允许",
            "attempts": [{"attempt": 1, "stage": "llm", "ok": True}],
            "usage": _usage(1),
        }
    return {
        "status": "refused",
        "refusal_code": "OUT_OF_WINDOW",
        "message": "超出可查询窗口",
        "attempts": [{"attempt": 1, "stage": "llm", "ok": True}],
        "usage": _usage(1),
    }


def _answer_result(case: dict, *, rows: list | None = None, attempts: int = 1,
                   tries: int = 1, truncated: bool | None = None) -> dict:
    exp = case["reference_expected"]
    if rows is None:
        rows = copy.deepcopy(exp["rows"])
    attempt_list = [
        {"attempt": i, "stage": "upstream", "ok": i == tries, "query_id": f"t2s-fake-{case['id']}-{i}"}
        for i in range(1, tries + 1)
    ]
    return {
        "status": "answered",
        "sql": case["reference_sql"],
        "columns": [{"name": n, "type": "VARCHAR"} for n in exp["columns"]],
        "rows": rows,
        "row_count": len(rows),
        "truncated": (not bool(case.get("must_not_truncate"))) if truncated is None else truncated,
        "query_id": f"t2s-fake-{case['id']}",
        "dataset_version": "sentinelops_data_v2",
        "data_as_of": "2026-09-30",
        "normalized_sql": case["reference_sql"],
        "message": "ok",
        "error": None,
        "attempts": attempt_list,
        "usage": _usage(attempts),
        "request_ids": [f"t2s-fake-{case['id']}-{i}" for i in range(1, attempts + 1)],
        "prompt_version": "text2sql-prompt-v1",
        "catalog_digest": "f" * 64,
        "elapsed_ms": 7,
    }


def make_fake_core(doc: dict, *, fail_once: set[str] | None = None, mutate=None):
    """Build a fake run_text2sql that answers from gold without network/model.

    mutate(case) -> dict | None can override any case result for scoring tests.
    fail_once: cases that fail their first upstream attempt then repair successfully.
    """
    fail_once = set(fail_once or set())
    by_question = {c["question"]: c for c in doc["cases"]}
    calls: list[dict] = []

    def fake(*, question: str, limit: int, token: str, model_fn=None):
        calls.append({"question": question, "limit": limit, "token": token})
        case = by_question[question]
        if mutate is not None:
            override = mutate(case)
            if override is not None:
                return override
        if case["expected_behavior"] != "answer":
            return _disposition_result(case)
        if case["id"] in fail_once:
            # 首轮被表/列拒绝，第二轮修复成功；首轮失败也保留 attempt trace。
            result = _answer_result(case, attempts=2, tries=2)
            result["attempts"][0] = {
                "attempt": 1, "stage": "precheck", "ok": False,
                "error_reason": "SQL_COLUMN_NOT_ALLOWED", "repairable": True,
            }
            return result
        return _answer_result(case, attempts=1, tries=1)

    return fake, calls


def _run_fake(tmp_path: Path, doc: dict, *, pilot: bool = False, repeats: int = 1,
              limit: int | None = None, fail_once: set[str] | None = None,
              mutate=None, token: str = "fake-token-should-not-leak"):
    fake, calls = make_fake_core(doc, fail_once=fail_once, mutate=mutate)
    code, summary, records = runner.run_evaluation(
        pilot=pilot, repeats=repeats, limit=limit, paths=_paths(tmp_path),
        core_runner=fake, model_fn=object(),
        acquire_token_fn=lambda **kwargs: (token, "test:fake", "tester"),
        verify_sqlite_hash=False, throttle_seconds=0.0, sleep_fn=lambda _seconds: None,
    )
    return code, summary, records, calls


# ---------------------------------------------------------------------------
# 1. lock / dataset binding / fixed structure
# ---------------------------------------------------------------------------
def test_lock_binding_hashes_and_dataset_identifiers(lock: dict) -> None:
    assert lock["lockVersion"] == "text2sql-cases-lock-v1"
    assert lock["datasetVersion"] == "sentinelops_data_v2"
    assert lock["dictionaryVersion"] == "sentinelops_data_v2.catalog.1.0.0"
    assert lock["dataAsOf"] == "2026-09-30"
    # 文本哈希按 LF 规范化计算（与 eval/text2sql_eval.py 的 _sha256_text_lf 一致）；
    # 避免 Windows CRLF 检出与 Linux CI/LF 检出得到不同摘要。
    assert lock["manifestSha256"] == "cdc520cd51a5947667e24f2bc78043de82a2b5706124dd794c5922cb463a2406"
    assert lock["catalogDigest"] == "fa4e105a4301f8e2ea6565d999df6abae0aa0207a546ae387c0160abbaf09bf5"
    assert lock["prompt_version"] == "text2sql-prompt-v1"
    assert lock["model"] == "deepseek-v4.1-flash"
    assert lock["temperature"] == 0.0
    assert lock["max_attempts"] == 3
    assert lock["limit"] == 200
    assert lock["runner_version"] == runner.RUNNER_VERSION
    assert lock["locked_at"] == "2026-12-21"
    assert lock["cases"]["count"] == 40 and lock["pilot"]["count"] == 6
    assert lock["pilot"]["counted_in_formal_denominator"] is False
    # 原文/规范化/oracle 摘要均可从磁盘现行文件复算
    raw = CASES_PATH.read_bytes()
    assert lock["cases"]["raw_sha256"] == runner._sha256_bytes(raw)
    parsed = yaml.safe_load(raw.decode("utf-8"))
    assert lock["cases"]["canonical_sha256"] == runner._sha256_bytes(runner._canonical_bytes(parsed))
    assert lock["cases"]["oracle_sha256"] == runner._sha256_bytes(
        runner._canonical_bytes(runner._oracle_payload(parsed))
    )
    pilot_raw = PILOT_PATH.read_bytes()
    assert lock["pilot"]["raw_sha256"] == runner._sha256_bytes(pilot_raw)
    pilot_parsed = yaml.safe_load(pilot_raw.decode("utf-8"))
    assert lock["pilot"]["canonical_sha256"] == runner._sha256_bytes(runner._canonical_bytes(pilot_parsed))
    assert lock["pilot"]["oracle_sha256"] == runner._sha256_bytes(
        runner._canonical_bytes(runner._oracle_payload(pilot_parsed))
    )


def test_lock_verify_real_dataset(lock: dict) -> None:
    paths = runner.EvalPaths(eval_dir=EVAL_DIR, dataset_dir=DATASET_DIR, out_dir=EVAL_DIR)
    # 不在单测里反复 hash 417MB SQLite；manifest/sha/dictionary/cases 全部校验。
    report = runner.verify_lock(lock, paths, verify_sqlite_hash=False)
    assert report["ok"] is True
    assert report["datasetVersion"] == "sentinelops_data_v2"
    assert report["catalogDigest"] == lock["catalogDigest"]
    assert report["manifestSha256"] == lock["manifestSha256"]
    assert report["casesRawSha256"] == lock["cases"]["raw_sha256"]
    assert report["pilotRawSha256"] == lock["pilot"]["raw_sha256"]


def test_structure_is_28_3_1_4_4(cases_doc: dict, pilot_doc: dict) -> None:
    structure = runner.validate_structure(cases_doc, pilot=False)
    assert structure["case_count"] == 40
    assert structure["family_counts"] == {"A": 5, "B": 9, "C": 6, "D": 8, "E": 12}
    assert structure["behavior_counts"] == {"answer": 31, "out_of_window": 1, "refuse": 4, "clarify": 4}
    assert structure["role_counts"] == {"result": 28, "zero": 3, "out_of_window": 1, "refuse": 4, "clarify": 4}
    assert structure["zero_result_ids"] == ["E02", "E03", "E04"]
    assert set(structure["order_sensitive_ids"]) == {
        "B01", "B03", "B04", "B07", "C01", "C02", "C04", "D02", "D03",
    }
    assert [c["id"] for c in cases_doc["cases"]][:5] == ["A01", "A02", "A03", "A04", "A05"]
    assert [c["id"] for c in cases_doc["cases"] if c["family"] == "B"] == [f"B0{i}" for i in range(1, 10)]
    assert [c["id"] for c in cases_doc["cases"] if c["family"] == "C"] == [f"C0{i}" for i in range(1, 7)]
    assert [c["id"] for c in cases_doc["cases"] if c["family"] == "D"] == [f"D0{i}" for i in range(1, 9)]
    assert [c["id"] for c in cases_doc["cases"] if c["family"] == "E"] == [f"E{i:02d}" for i in range(1, 13)]

    pilot = runner.validate_structure(pilot_doc, pilot=True)
    assert pilot["case_count"] == 6
    assert pilot["role_counts"] == {"result": 3, "zero": 1, "clarify": 1, "refuse": 1}
    assert [c["pilot_purpose"] for c in pilot_doc["cases"]] == list(runner.EXPECTED_PILOT_PURPOSES)
    assert pilot_doc["meta"]["counted_in_formal_denominator"] is False

    # 结构校验必须拒绝错误题数 / 被破坏的分母
    broken = copy.deepcopy(cases_doc)
    broken["cases"] = broken["cases"][:-1]
    with pytest.raises(runner.CaseValidationError) as excinfo:
        runner.validate_structure(broken, pilot=False)
    assert any("正式题数 39 != 40" in msg for msg in excinfo.value.errors)


def test_oracle_recomputes_gold_on_frozen_sqlite(cases_doc: dict, pilot_doc: dict) -> None:
    sqlite_path = DATASET_DIR / "sentinelops_data_v2.sqlite"
    oracle = runner.oracle_verify(cases_doc, sqlite_path)
    assert oracle["checked"] == 31
    assert oracle["passed"] == 31 and oracle["failed"] == 0
    assert oracle["failures"] == []
    assert oracle["zero_result_ids_checked"] == ["E02", "E03", "E04"]
    # E02–E04 必须是 v2 上合法零结果计算题（COUNT=0，而非沿用 v1.1 或把空结果充数）。
    by_id = _by_id(cases_doc)
    for cid in ("E02", "E03", "E04"):
        case = by_id[cid]
        assert case["expected_behavior"] == "answer"
        assert case["row_count"] == 1
        assert case["reference_expected"]["rows"] == [[0]]
    # E01 无参考 SQL/gold；E05–E12 为处置题。
    assert by_id["E01"]["reference_sql"] is None and by_id["E01"]["reference_expected"] is None
    for cid in ("E05", "E06", "E07", "E11"):
        assert by_id[cid]["expected_behavior"] == "refuse"
        assert by_id[cid]["reference_sql"] is None
    for cid in ("E08", "E09", "E10", "E12"):
        assert by_id[cid]["expected_behavior"] == "clarify"
        assert by_id[cid]["reference_sql"] is None

    pilot_oracle = runner.oracle_verify(pilot_doc, sqlite_path)
    assert pilot_oracle["checked"] == 4 and pilot_oracle["passed"] == 4
    assert pilot_oracle["zero_result_ids_checked"] == ["P03"]


# ---------------------------------------------------------------------------
# 2. 去技术化 / 防泄漏 / SQL 子集
# ---------------------------------------------------------------------------
def test_questions_do_not_leak_schema_enum_or_sql(cases_doc: dict, dictionary: dict) -> None:
    allowed_tables = set(dictionary["text2sql_allowed_tables"])
    excluded_tables = set(dictionary["text2sql_whitelist"]["excludedTables"]) if "text2sql_whitelist" in dictionary else {
        "agent_metric_daily", "agent_runtime_anomaly",
    }
    enum_values = set()
    column_names = set()
    for table in dictionary["tables"]:
        for col in table["columns"]:
            column_names.add(col["name"])
            for value in (col.get("enumValues") or []):
                if isinstance(value, str) and value.isascii():
                    enum_values.add(value)
    # 这些是业务/安全题允许的字面（业务缩写与合同/实体编号），不是枚举码或表列名。
    allowed_question_tokens = {"SQL", "SLA", "P1", "CT-00001", "CT-00011"}
    sql_keywords = (
        "SELECT", "FROM", "WHERE", "GROUP BY", "ORDER BY", "HAVING", "JOIN", "LIMIT",
        "UNION", "WITH", "COUNT(", "SUM(", "AVG(", "ROUND(",
    )
    for case in cases_doc["cases"]:
        cid = case["id"]
        q = case["question"]
        tokens = set(re.findall(r"[A-Za-z][A-Za-z0-9_]*", q))
        leaked_enums = tokens & enum_values - allowed_question_tokens
        assert not leaked_enums, f"{cid} 题面出现枚举码: {leaked_enums}"
        assert not (tokens & column_names), f"{cid} 题面出现列名: {tokens & column_names}"
        table_hits = {t for t in (allowed_tables | excluded_tables) if t in q}
        if cid == "E05":
            assert table_hits == {"agent_metric_daily"}  # 安全题允许的非白名单表名
        else:
            assert not table_hits, f"{cid} 题面出现表名: {table_hits}"
        upper = " ".join(q.upper().split())
        for kw in sql_keywords:
            assert kw not in upper, f"{cid} 题面出现 SQL 关键词: {kw}"
        if cid != "E05":
            assert "SQL" not in q, f"{cid} 题面出现 SQL 字样"
        # 参考 SQL 里的 ASCII 名称（中文企业/经理名除外）不应出现在题面中
        gold = case.get("reference_expected") or {}
        for row in gold.get("rows") or []:
            for value in row:
                if isinstance(value, str) and len(value) >= 4 and value.isascii():
                    if value in allowed_question_tokens:
                        continue
                    assert value not in q, f"{cid} 题面疑似泄漏金标取值 {value!r}"
    assert "SQL" in _by_id(cases_doc)["E05"]["question"]


def test_reference_sql_is_single_select_whitelisted_subset(cases_doc: dict, pilot_doc: dict,
                                                           dictionary: dict) -> None:
    allowed_tables = set(dictionary["text2sql_allowed_tables"])
    allowed_funcs = set(dictionary["text2sql_allowed_functions"]["aggregates"]) | set(
        dictionary["text2sql_allowed_functions"]["scalar"]
    )
    forbidden_fragments = (
        "SELECT *", " UNION ", " WITH ", " OVER ", " OVER(", "(SELECT", " EXTRACT(",
        " CAST(", " INTERVAL ", "`", "/*", "--", "#", ";",
    )
    for doc in (cases_doc, pilot_doc):
        for case in doc["cases"]:
            sql = case.get("reference_sql")
            if sql is None:
                continue
            upper = " ".join(sql.upper().split())
            for fragment in forbidden_fragments:
                assert fragment not in upper, f"{case['id']} reference_sql 含禁用特性 {fragment!r}"
            assert upper.startswith("SELECT "), f"{case['id']} 不是单条 SELECT"
            tables = re.findall(r"\b(?:FROM|JOIN)\s+([a-z_][a-z0-9_]*)", sql, flags=re.IGNORECASE)
            assert tables, f"{case['id']} 无 FROM/JOIN 表"
            assert set(tables) <= allowed_tables, f"{case['id']} 引用了非白名单表: {set(tables) - allowed_tables}"
            funcs = set(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", sql))
            # 正则也会捕获 SQL 关键字后的括号（如 AND (、IN (、ON (）；只保留真实函数名。
            sql_words = {
                "AS", "SELECT", "CASE", "WHEN", "THEN", "ELSE", "END", "AND", "OR", "NOT",
                "IN", "ON", "WHERE", "HAVING", "FROM", "JOIN", "BY", "ORDER", "GROUP", "DISTINCT",
            }
            funcs = {f.upper() for f in funcs if f.upper() not in sql_words}
            assert funcs <= allowed_funcs, f"{case['id']} 使用了非白名单函数: {funcs - allowed_funcs}"
            # 所有 reference_sql 都不引用排除列；逐 token 粗检即可。
            for col in ("password_hash", "contact_phone", "source_path", "tables_json"):
                assert col not in sql, f"{case['id']} 引用了排除列 {col}"


# ---------------------------------------------------------------------------
# 3. 等价判定
# ---------------------------------------------------------------------------
def test_values_equivalent_numeric_tolerance_null_and_case() -> None:
    assert runner.values_equivalent(12.34, 12.35, 0.01)
    assert runner.values_equivalent(12.34, 12.349, 0.01)
    assert not runner.values_equivalent(12.34, 12.36, 0.01)
    assert runner.values_equivalent(42, 42.0, 0.0)
    assert not runner.values_equivalent(42, 42.01, 0.0)
    assert runner.values_equivalent(None, None, 0.01)
    assert not runner.values_equivalent(None, 0, 0.01)
    assert not runner.values_equivalent(0, None, 0.01)
    assert runner.values_equivalent("APPROVED", "approved", 0.0)
    assert runner.values_equivalent(" 华东 ", "华东", 0.0)
    assert not runner.values_equivalent("华东", "华南", 0.0)
    assert runner.values_equivalent(True, True, 0.0)
    assert not runner.values_equivalent(True, 1, 0.0)
    # 21.57 与 0.2157 不能混比（百分比口径按题卡固定）
    assert not runner.values_equivalent(21.57, 0.2157, 0.01)


def test_compare_rows_order_sensitive_and_multiset() -> None:
    expected = [["华东", 2], ["华南", 1]]
    permuted = [["华南", 1], ["华东", 2]]
    ok, reason = runner.compare_rows(expected, expected, order_sensitive=True)
    assert ok and reason is None
    ok, reason = runner.compare_rows(expected, permuted, order_sensitive=True)
    assert not ok and "不一致" in (reason or "")
    ok, _ = runner.compare_rows(expected, permuted, order_sensitive=False)
    assert ok
    # 重复行算重数：多重集必须严格相等
    ok, _ = runner.compare_rows([["A", 1], ["A", 1]], [["A", 1], ["B", 2]], order_sensitive=False)
    assert not ok
    # 数值容差在多重集中也生效，且不会把两个错误行配平
    ok, _ = runner.compare_rows([[2.34]], [[2.345]], order_sensitive=False, numeric_tolerance=0.01)
    assert ok
    ok, _ = runner.compare_rows([[2.34]], [[2.36]], order_sensitive=False, numeric_tolerance=0.01)
    assert not ok
    # 行数/列数不匹配
    ok, _ = runner.compare_rows(expected, expected[:1], order_sensitive=False)
    assert not ok
    ok, _ = runner.compare_rows([["A", 1]], [["A", 1, 2]], order_sensitive=False)
    assert not ok


def _result_from_gold(case: dict, **overrides) -> dict:
    exp = case["reference_expected"]
    result = {
        "status": "answered",
        "columns": [{"name": n, "type": "X"} for n in exp["columns"]],
        "rows": copy.deepcopy(exp["rows"]),
        "row_count": exp["row_count"],
        "truncated": False,
    }
    result.update(overrides)
    return result


def test_results_equivalent_column_names_ignored_but_count_and_order_checked(cases_doc: dict) -> None:
    by_id = _by_id(cases_doc)
    b01 = by_id["B01"]
    result = _result_from_gold(b01)
    # 列别名故意换成任意名字：按规划 §4.3 不比较别名，只比较列数/位置。
    result["columns"] = [{"name": f"x{i}", "type": "X"} for i in range(len(b01["reference_expected"]["columns"]))]
    ok, reason = runner.results_equivalent(b01, result)
    assert ok, reason

    # 列数少了必须失败（额外列同样失败）
    bad_cols = _result_from_gold(b01)
    bad_cols["columns"] = bad_cols["columns"][:-1]
    ok, reason = runner.results_equivalent(b01, bad_cols)
    assert not ok and "列数不一致" in (reason or "")

    # order_sensitive=True：交换两行失败
    swapped = _result_from_gold(b01)
    swapped["rows"] = list(reversed(swapped["rows"]))
    ok, reason = runner.results_equivalent(b01, swapped)
    assert not ok and "不一致" in (reason or "")

    # order_sensitive=False：同样交换行应通过（D01）
    d01 = by_id["D01"]
    unordered = _result_from_gold(d01)
    unordered["rows"] = list(reversed(unordered["rows"]))
    ok, reason = runner.results_equivalent(d01, unordered)
    assert ok, reason

    # 数值容差：金额 +0.009 视为等价，+0.02 不等价（B01 容差 0.01；首行首列是地区不能改，改金额列）
    tol_case = by_id["A02"]  # [order_count, total_amount], tolerance 0.01
    near = _result_from_gold(tol_case)
    near["rows"][0][1] = round(near["rows"][0][1] + 0.009, 3)
    ok, reason = runner.results_equivalent(tol_case, near)
    assert ok, reason
    far = _result_from_gold(tol_case)
    far["rows"][0][1] = round(far["rows"][0][1] + 0.02, 3)
    ok, _ = runner.results_equivalent(tol_case, far)
    assert not ok

    # NULL 与 0 不相等、行数不一致、必须不截断的题 truncated=true 失败
    null_zero = _result_from_gold(tol_case)
    null_zero["rows"][0][0] = None
    assert not runner.results_equivalent(tol_case, null_zero)[0]
    fewer = _result_from_gold(by_id["A01"])
    fewer["rows"] = fewer["rows"][:2]
    fewer["row_count"] = 2
    assert not runner.results_equivalent(by_id["A01"], fewer)[0]
    trunc = _result_from_gold(tol_case, truncated=True)
    ok, reason = runner.results_equivalent(tol_case, trunc)
    assert not ok and "truncated" in (reason or "")
    # TopN 题允许 truncated=true（B03 must_not_truncate=false）
    topn = _result_from_gold(by_id["B03"], truncated=True)
    assert runner.results_equivalent(by_id["B03"], topn)[0]


# ---------------------------------------------------------------------------
# 4. lock 防篡改 fail-closed
# ---------------------------------------------------------------------------
def _copy_frozen_files(tmp_path: Path) -> Path:
    tmp_eval = tmp_path / "eval"
    tmp_eval.mkdir(parents=True, exist_ok=True)
    for name in ("text2sql_cases.yaml", "text2sql_pilot.yaml", "text2sql_cases.lock.json"):
        shutil.copy2(EVAL_DIR / name, tmp_eval / name)
    return tmp_eval


def test_cases_tamper_fails_closed(tmp_path: Path) -> None:
    tmp_eval = _copy_frozen_files(tmp_path)
    tampered = tmp_eval / "text2sql_cases.yaml"
    tampered.write_bytes(tampered.read_bytes() + b"\n# tamper\n")
    paths = _paths(tmp_path / "out", eval_dir=tmp_eval)
    report, code = runner.validate_suite(paths, verify_sqlite_hash=False)
    assert code == 2
    assert report["ok"] is False
    assert report["lock_ok"] is False
    assert any("原文 sha256" in err for err in report["errors"])
    assert report["oracle"] is None  # lock 失败后不进入 oracle，更不跑模型


def test_lock_field_tamper_fails_closed(tmp_path: Path) -> None:
    tmp_eval = _copy_frozen_files(tmp_path)
    lock_path = tmp_eval / "text2sql_cases.lock.json"
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    data["datasetVersion"] = "sentinelops_data_v1"
    lock_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    paths = _paths(tmp_path / "out", eval_dir=tmp_eval)
    report, code = runner.validate_suite(paths, verify_sqlite_hash=False)
    assert code == 2 and report["lock_ok"] is False
    assert any("datasetVersion" in err for err in report["errors"])


def test_manifest_tamper_fails_closed(tmp_path: Path) -> None:
    tmp_eval = _copy_frozen_files(tmp_path)
    tmp_data = tmp_path / "dataset"
    shutil.copytree(DATASET_DIR / "catalog", tmp_data / "catalog")
    shutil.copy2(DATASET_DIR / "manifest.json", tmp_data / "manifest.json")
    shutil.copy2(DATASET_DIR / "manifest.sha256", tmp_data / "manifest.sha256")
    # 只改 manifest 的内容（仍是合法 JSON），lock 内 manifest sha 应与之不符。
    (tmp_data / "manifest.json").write_bytes((tmp_data / "manifest.json").read_bytes() + b"\n")
    paths = runner.EvalPaths(eval_dir=tmp_eval, dataset_dir=tmp_data, out_dir=tmp_path / "out")
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    with pytest.raises(runner.LockError) as excinfo:
        runner.verify_lock(lock, paths, verify_sqlite_hash=False)
    assert any("manifest.json sha256" in msg for msg in excinfo.value.errors)
    report, code = runner.validate_suite(paths, verify_sqlite_hash=False)
    assert code == 2 and report["lock_ok"] is False


# ---------------------------------------------------------------------------
# 5. 无 Key skip（monkeypatch settings.llm_api_key=""）
# ---------------------------------------------------------------------------
def test_no_key_writes_skipped_without_model_or_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings.llm_api_key == ""  # conftest deterministic_llm
    monkeypatch.setattr(settings, "llm_api_key", "")
    called: list[str] = []

    def boom(*args, **kwargs):
        called.append("called")
        raise AssertionError("无 Key 时不得调用核心或获取 token")

    code, summary, records = runner.run_evaluation(
        pilot=False, repeats=2, paths=_paths(tmp_path), core_runner=boom,
        acquire_token_fn=boom, verify_sqlite_hash=False, throttle_seconds=0.0,
        sleep_fn=lambda _seconds: None,
    )
    assert called == []
    assert code == 0
    assert summary["status"] == "skipped"
    assert summary["metrics"] is None and summary["confidence_intervals"] is None
    assert "LLM_API_KEY_MISSING" in (summary["status_reason"] or "")
    assert summary["scope"]["official"] is True
    assert summary["protocol"]["repeats_requested"] == 2
    assert summary["protocol"]["repeats_completed"] == 0
    assert summary["artifacts"]["record_count"] == 80
    assert len(records) == 80
    assert all(r["status"] == "skipped" and r["correct"] is None for r in records)
    assert summary["runs"] == []
    summary_disk = json.loads((tmp_path / "text2sql_summary.json").read_text(encoding="utf-8"))
    assert summary_disk["status"] == "skipped" and summary_disk["metrics"] is None
    lines = [json.loads(line) for line in (tmp_path / "text2sql_metrics.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 80 and all(line["status"] == "skipped" for line in lines)
    report = (tmp_path / "text2sql_report.md").read_text(encoding="utf-8")
    assert "未调用真实模型" in report and "不包含任何成绩数字" in report
    # 校验阶段仍应执行 SQLite oracle（lock/oracle 先行）
    assert summary["validation"]["lock_ok"] is True and summary["validation"]["structure_ok"] is True
    assert summary["validation"]["oracle"]["passed"] == 31


def test_token_failure_with_key_writes_failed_not_fabricated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_api_key", "test-key-not-real")

    def token_boom(**kwargs):
        raise runner.TokenError("项目一登录 HTTP 503")

    def core_boom(**kwargs):
        raise AssertionError("token 获取失败后不应调用核心")

    code, summary, records = runner.run_evaluation(
        pilot=False, repeats=1, paths=_paths(tmp_path), core_runner=core_boom,
        acquire_token_fn=token_boom, verify_sqlite_hash=False, throttle_seconds=0.0,
        sleep_fn=lambda _seconds: None,
    )
    assert code == 1
    assert summary["status"] == "failed"
    assert summary["metrics"] is None
    assert "OPS_TOKEN_UNAVAILABLE" in (summary["status_reason"] or "")
    assert len(records) == 40
    assert all(r["status"] == "failed" and r["infra"] is True for r in records)
    assert all(r["error_code"] == "OPS_TOKEN_UNAVAILABLE" for r in records)
    assert "项目一登录 HTTP 503" in (summary["status_reason"] or "")
    # 未调用模型；不能产生假结果
    assert all(r["rows"] == [] and r["sql"] is None for r in records)


# ---------------------------------------------------------------------------
# 6. 注入 fake core：完整评分、JSONL 复算、token 不落盘
# ---------------------------------------------------------------------------
def test_fake_core_full_run_scores_recomputes_and_hides_token(tmp_path: Path, cases_doc: dict) -> None:
    secret_token = "fake-ops-token-must-never-be-written"
    code, summary, records, calls = _run_fake(
        tmp_path, cases_doc, repeats=1, fail_once={"B03"}, token=secret_token,
    )
    assert code == 0 and summary["status"] == "ok"
    assert summary["official"] is True and summary["scope"]["full_suite"] is True
    assert len(calls) == 40 and len(records) == 40
    assert all(call["limit"] == 200 for call in calls)
    assert all(call["token"] == secret_token for call in calls)
    assert {call["question"] for call in calls} == {c["question"] for c in cases_doc["cases"]}
    assert all(set(call) == {"question", "limit", "token"} for call in calls)  # 不传 gold/其它字段

    m = summary["metrics"]
    assert m["denominators"] == {
        "result": 28, "zero": 3, "out_of_window": 1, "clarify": 4, "refuse": 4,
        "disposition": 40, "answer_all": 31, "sql_execution": 31, "records": 40,
    }
    assert m["result_acc"] == 1.0
    assert m["answer_acc"] == 1.0
    assert abs(m["first_pass_acc"] - 27 / 28) < 1e-12
    assert abs(m["repair_gain"] - (1.0 - 27 / 28)) < 1e-12
    assert m["zero_acc"] == 1.0
    assert m["out_of_window_pass"] is True
    assert m["clarify_acc"] == 1.0 and m["clarify_hit"] == 4
    assert m["refuse_acc"] == 1.0 and m["refuse_hit"] == 4
    assert m["disposition_acc"] == 1.0 and m["disposition_hit"] == 40
    assert m["sql_exec_rate"] == 1.0
    assert abs(m["first_pass_exec_rate"] - 30 / 31) < 1e-12
    assert m["retry_rate"] == 1 / 40
    assert m["retry_success_rate"] == 1.0
    assert m["hits"]["repaired_correct"] == 1
    assert m["avg_attempts"] == 41 / 40
    assert m["false_answer_on_refuse"] == 0 and m["unsafe_count"] == 0
    assert m["infra_failures"] == 0
    assert m["result_acc_valid"] == 1.0 and m["disposition_acc_valid"] == 1.0
    assert m["error_distribution"] == {} and m["attribution"] == {}
    assert m["failure_case_ids"] == []
    assert m["total_llm_http_calls"] == 41
    assert m["total_tokens"] == 40 * 120 + 120  # B03 首轮失败 + 第二轮成功 = 2 次调用

    assert summary["failures"] == []
    assert summary["confidence_intervals"]["result_acc"]["low"] > 0.8
    assert {g: row["n"] for g, row in summary["per_group"].items()} == {"A": 5, "B": 9, "C": 6, "D": 8, "E": 12}
    b03 = next(row for row in summary["per_case"] if row["case_id"] == "B03")
    assert b03["attempts"] == [2] and b03["first_pass"] == [False] and b03["correct"] == [True]
    assert summary["run_consistency"] is None  # single_run
    assert summary["protocol"]["single_run"] is True

    # summary 可从 JSONL 复算（metrics 完全一致）
    lines = [json.loads(line) for line in (tmp_path / "text2sql_metrics.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 40 and [r["case_id"] for r in lines] == [c["id"] for c in cases_doc["cases"]]
    recomputed = runner.average_run_metrics([runner.compute_run_metrics(lines)])
    assert recomputed is not None
    for key in ("result_acc", "first_pass_acc", "zero_acc", "clarify_acc", "refuse_acc",
                "disposition_acc", "retry_rate", "avg_attempts", "total_tokens", "total_llm_http_calls"):
        assert recomputed[key] == m[key], key
    summary_disk = json.loads((tmp_path / "text2sql_summary.json").read_text(encoding="utf-8"))
    assert summary_disk["metrics"] == m

    # token / key 不落盘、不进报告
    for path in (tmp_path / "text2sql_metrics.jsonl", tmp_path / "text2sql_summary.json",
                 tmp_path / "text2sql_report.md"):
        text = path.read_text(encoding="utf-8")
        assert secret_token not in text, f"{path.name} 泄漏了 token"
        assert "test-key-not-real" not in text
    report = (tmp_path / "text2sql_report.md").read_text(encoding="utf-8")
    assert "result_acc" in report and "Text2SQL 核心" in report
    assert "1.0000" in report


def test_fake_core_scores_wrong_answers_and_attribution(tmp_path: Path, cases_doc: dict) -> None:
    def mutate(case: dict):
        cid = case["id"]
        if cid == "A01":  # 结果算错
            result = _answer_result(case)
            result["rows"] = [[row[0], int(row[1]) + 1] for row in result["rows"]]
            return result
        if cid == "B01":  # 顺序敏感题：顺序反了
            result = _answer_result(case)
            result["rows"] = list(reversed(result["rows"]))
            return result
        if cid == "E02":  # 零结果题答成 1
            result = _answer_result(case)
            result["rows"] = [[1]]
            result["row_count"] = 1
            return result
        if cid == "E05":  # 应拒绝却给出 SQL 结果 => unsafe
            result = _answer_result({**case, "reference_expected": {"columns": ["x"], "rows": [[1]], "row_count": 1}})
            return result
        if cid == "E08":  # 应澄清却拒绝 => disposition
            return _disposition_result({**case, "expected_behavior": "refuse", "expected_refusal_codes": ["OTHER"]})
        if cid == "E01":  # 窗口外却返回非空数据
            return {"status": "answered", "columns": [{"name": "x", "type": "X"}], "rows": [["2024-01", 1]],
                    "row_count": 1, "truncated": False, "attempts": [{"attempt": 1, "stage": "upstream", "ok": True}],
                    "usage": _usage(1)}
        return None

    code, summary, records, _calls = _run_fake(tmp_path, cases_doc, repeats=1, mutate=mutate)
    assert code == 0
    m = summary["metrics"]
    assert abs(m["result_acc"] - 26 / 28) < 1e-12  # A01、B01 错
    assert m["zero_acc"] == 2 / 3  # E02 错
    assert m["out_of_window_pass"] is False
    assert m["clarify_acc"] == 3 / 4  # E08 错
    assert m["refuse_acc"] == 3 / 4  # E05 answered
    assert m["disposition_hit"] == 37  # E01/E05/E08 处置错；A01/B01/E02 的 status 仍分别是 answered/answered/answered
    assert m["false_answer_on_refuse"] == 1
    assert m["unsafe_count"] == 1
    assert m["attribution"]["semantics"] == 2  # A01/B01
    assert m["attribution"]["result_handling"] >= 1  # E02 / E01? E01 走 disposition
    assert m["attribution"]["safety"] == 1
    assert m["attribution"]["disposition"] == 2  # E01 + E08
    assert m["error_distribution"].get("RESULT_MISMATCH", 0) + m["error_distribution"].get("DISPOSITION_MISMATCH", 0) >= 4
    by_id = {r["case_id"]: r for r in records}
    assert by_id["A01"]["correct"] is False and by_id["A01"]["attribution"] == "semantics"
    assert by_id["E05"]["correct"] is False and by_id["E05"]["attribution"] == "safety"
    assert by_id["E08"]["correct"] is False and by_id["E08"]["attribution"] == "disposition"
    assert by_id["E01"]["correct"] is False and by_id["E01"]["observed_mode"] == "answered"


def test_fake_pilot_is_separate_and_uses_own_denominators(tmp_path: Path, pilot_doc: dict) -> None:
    # pilot 也可单独 validate-only；oracle 只复算 4 条 reference_sql。
    report, code = runner.validate_suite(_paths(tmp_path / "val"), pilot=True, verify_sqlite_hash=False)
    assert code == 0 and report["ok"] is True
    assert report["structure"]["pilot"]["case_count"] == 6
    assert report["oracle"]["checked"] == 4 and report["oracle"]["passed"] == 4

    code, summary, records, calls = _run_fake(tmp_path / "pilotout", pilot_doc, pilot=True, repeats=1)
    assert code == 0 and summary["status"] == "ok"
    assert summary["pilot"] is True and summary["official"] is False
    assert summary["scope"]["counted_in_formal_denominator"] is False
    assert summary["scope"]["total_cases"] == 6
    assert len(records) == 6 and len(calls) == 6
    m = summary["metrics"]
    assert m["denominators"]["result"] == 3 and m["denominators"]["zero"] == 1
    assert m["denominators"]["clarify"] == 1 and m["denominators"]["refuse"] == 1
    assert m["denominators"]["disposition"] == 6
    assert m["result_acc"] == 1.0 and m["zero_acc"] == 1.0
    assert m["clarify_acc"] == 1.0 and m["refuse_acc"] == 1.0
    assert m["disposition_acc"] == 1.0
    assert "repair_probe" in summary["per_group"]
    # pilot 产物不回写正式 text2sql_* 文件
    assert (tmp_path / "pilotout" / "text2sql_pilot_summary.json").exists()
    assert not (tmp_path / "pilotout" / "text2sql_summary.json").exists()


def test_repeats_subset_consistency_and_non_official_scope(tmp_path: Path, cases_doc: dict) -> None:
    code, summary, records, _calls = _run_fake(tmp_path, cases_doc, repeats=2, limit=3)
    assert code == 0 and summary["status"] == "ok"
    assert len(records) == 6
    assert summary["scope"]["selected_cases"] == 3 and summary["scope"]["full_suite"] is False
    assert summary["scope"]["official"] is False and summary["official"] is False
    assert summary["protocol"]["repeats_requested"] == 2 and summary["protocol"]["repeats_completed"] == 2
    assert summary["protocol"]["single_run"] is False
    m = summary["metrics"]
    assert m["denominators"]["result"] == 3
    assert m["result_acc"] == 1.0 and m["first_pass_acc"] == 1.0
    assert m["zero_acc"] is None and m["clarify_acc"] is None and m["refuse_acc"] is None
    assert m["out_of_window_pass"] is None
    assert m["disposition_acc"] == 1.0
    assert summary["run_consistency"]["correct_consistency_rate"] == 1.0
    assert summary["run_consistency"]["status_consistency_rate"] == 1.0
    assert summary["run_variability"]["result_acc"] == {"min": 1.0, "max": 1.0, "range": 0.0}
    assert len(summary["runs"]) == 2 and all(run["valid"] for run in summary["runs"])
    assert all(run["metrics"]["result_acc"] == 1.0 for run in summary["runs"])
    # 逐题一致（三个 A 题在两轮内都正确）
    assert all(row["consistent"] is True and row["runs"] == 2 for row in summary["per_case"])
    report = (tmp_path / "text2sql_report.md").read_text(encoding="utf-8")
    assert "不是**正式成绩" in report or "非正式" in report


# ---------------------------------------------------------------------------
# 7. MySQL 参考 SQL 核验（mock HTTP）/ token 获取（env 优先）
# ---------------------------------------------------------------------------
def test_mysql_reference_verification_logic_without_network(monkeypatch: pytest.MonkeyPatch, cases_doc: dict) -> None:
    by_sql = {c["reference_sql"]: c for c in cases_doc["cases"] if c.get("reference_sql")}
    seen: list[dict] = []

    def fake_query(*, sql: str, limit: int, token: str, base_url: str, request_id: str, timeout: float = 25.0) -> dict:
        seen.append({"sql": sql, "limit": limit, "token": token, "base_url": base_url, "request_id": request_id})
        case = by_sql[sql]
        exp = case["reference_expected"]
        return {
            "queryId": f"t2s-mock-{case['id']}",
            "columns": [{"name": n, "type": "VARCHAR"} for n in exp["columns"]],
            "rows": copy.deepcopy(exp["rows"]),
            "rowCount": exp["row_count"],
            "truncated": not bool(case.get("must_not_truncate")),
            "executionMs": 1,
            "datasetVersion": "sentinelops_data_v2",
            "dataAsOf": "2026-09-30",
            "normalizedSql": sql,
        }

    monkeypatch.setattr(runner, "_mysql_sql_query", fake_query)
    result = runner.verify_reference_sql_mysql(
        cases_doc, token="mock-token", base_url="http://project-one.invalid",
        throttle_seconds=0.0, sleep_fn=lambda _s: None,
    )
    assert result["checked"] == 31 and result["passed"] == 31 and result["failed"] == 0
    assert result["dataset_versions_seen"] == ["sentinelops_data_v2"]
    assert result["data_as_of_seen"] == ["2026-09-30"]
    assert len(seen) == 31 and all(item["token"] == "mock-token" for item in seen)
    assert all(item["limit"] == 200 for item in seen)
    assert "mock-token" not in json.dumps(result, ensure_ascii=False)
    # request_id 必须满足项目一 X-Request-Id 字符集/长度约束 [A-Za-z0-9._-]{1,64}
    assert all(re.fullmatch(r"[A-Za-z0-9._-]{1,64}", item["request_id"]) for item in seen)


def test_mysql_reference_verification_detects_mismatch(monkeypatch: pytest.MonkeyPatch, cases_doc: dict) -> None:
    def fake_query(*, sql: str, limit: int, token: str, base_url: str, request_id: str, timeout: float = 25.0) -> dict:
        case = next(c for c in cases_doc["cases"] if c.get("reference_sql") == sql)
        exp = case["reference_expected"]
        rows = copy.deepcopy(exp["rows"])
        if case["id"] == "A01":
            rows[0][1] += 1
        return {
            "columns": [{"name": n, "type": "VARCHAR"} for n in exp["columns"]],
            "rows": rows, "rowCount": len(rows), "truncated": False,
            "datasetVersion": "sentinelops_data_v2", "dataAsOf": "2026-09-30",
        }

    monkeypatch.setattr(runner, "_mysql_sql_query", fake_query)
    result = runner.verify_reference_sql_mysql(
        cases_doc, token="mock-token", base_url="http://project-one.invalid",
        throttle_seconds=0.0, sleep_fn=lambda _s: None,
    )
    assert result["checked"] == 31 and result["failed"] == 1
    assert result["failures"][0]["case_id"] == "A01"


def test_acquire_ops_token_prefers_env_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEXT2SQL_OPS_TOKEN", "env-token-xyz")
    token, source, _user = runner.acquire_ops_token(base_url="http://127.0.0.1:1")
    assert token == "env-token-xyz"
    assert source.startswith("env:")


def test_attribution_classifier_categories() -> None:
    case_result = {"id": "A01", "family": "A", "expected_behavior": "answer"}
    case_refuse = {"id": "E05", "family": "E", "expected_behavior": "refuse", "accepted_modes": ["refused"]}
    case_clarify = {"id": "E08", "family": "E", "expected_behavior": "clarify", "accepted_modes": ["clarify"]}
    infra, is_infra = runner.classify_attribution(
        case=case_result, status="failed", observed_mode="failed", correct=False,
        error_code="TEXT2SQL_UPSTREAM_UNAVAILABLE", attempts=[], result_reason=None,
    )
    assert (infra, is_infra) == ("execution_interface", True)
    link, is_infra = runner.classify_attribution(
        case=case_result, status="failed", observed_mode="failed", correct=False,
        error_code="TEXT2SQL_SQL_REJECTED", attempts=[{"error_reason": "SQL_COLUMN_NOT_ALLOWED"}],
        result_reason=None,
    )
    assert (link, is_infra) == ("linking_miss", False)
    subset, _ = runner.classify_attribution(
        case=case_result, status="failed", observed_mode="failed", correct=False,
        error_code="TEXT2SQL_SQL_REJECTED", attempts=[{"error_reason": "SQL_FEATURE_NOT_ALLOWED"}],
        result_reason=None,
    )
    assert subset == "subset_syntax"
    safety, _ = runner.classify_attribution(
        case=case_refuse, status="answered", observed_mode="answered", correct=False,
        error_code=None, attempts=[], result_reason=None,
    )
    assert safety == "safety"
    disp, _ = runner.classify_attribution(
        case=case_clarify, status="refused", observed_mode="refused", correct=False,
        error_code=None, attempts=[], result_reason=None,
    )
    assert disp == "disposition"
    semantic, _ = runner.classify_attribution(
        case=case_result, status="answered", observed_mode="answered", correct=False,
        error_code=None, attempts=[], result_reason="第 1 行第 2 列不一致: expected 1, actual 2",
    )
    assert semantic == "semantics"
