"""S2 核心编排：fake model + fake sql_executor 覆盖成功/修复/耗尽/澄清/拒答/错误分类/预算/取消/用量。"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import settings
from app.text2sql import service as service_mod
from app.text2sql.catalog import load_catalog
from app.text2sql.models import Text2SQLExecutionError, Text2SQLResult, UpstreamResult
from app.text2sql.service import run_text2sql
from tests.fixtures.text2sql_fakes import (
    BAD_SQL_COLUMN,
    BAD_SQL_FUNCTION,
    BAD_SQL_STAR,
    BAD_SQL_SYNTAX,
    DEFAULT_QUERY_ID,
    GOOD_SQL,
    GOOD_SQL_ALT,
    FakeClock,
    clarify_decision,
    executor_script,
    llm_response,
    model_script,
    refuse_decision,
    sql_decision,
    valid_data,
)

TOKEN = "tok-svc-raw-secret-xyz"
QUESTION = "2026 年上半年各订单状态分别有多少笔？"
CATALOG = load_catalog()
TEXT2SQL_DIR = Path(service_mod.__file__).parent


def _run(model, executor=None, **kwargs):
    kwargs.setdefault("question", QUESTION)
    kwargs.setdefault("limit", 100)
    kwargs.setdefault("token", TOKEN)
    kwargs["model_fn"] = model
    kwargs["sql_executor"] = executor if executor is not None else executor_script([])
    return run_text2sql(**kwargs)


def _ids(attempts):
    return [a["attempt"] for a in attempts]


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------
def test_answered_success_fields_trace_and_usage():
    cols = [{"name": "status", "type": "VARCHAR"}, {"name": "cnt", "type": "BIGINT"}]
    rows = [["APPROVED", 3]]
    model = model_script([sql_decision(GOOD_SQL, "按订单状态统计，四态全部计入。")])
    executor = executor_script([valid_data(sql=GOOD_SQL, columns=cols, rows=rows)])
    r = _run(model, executor)

    assert isinstance(r, Text2SQLResult)
    assert r.status == "answered" and r.ok is True and r.error is None and r.error_code is None
    assert r.sql == GOOD_SQL
    assert r.columns == cols and r.rows == rows and r.row_count == 1
    assert r.truncated is False and r.query_id == DEFAULT_QUERY_ID
    assert r.dataset_version == "sentinelops_data_v2" and r.data_as_of == "2026-09-30"
    assert r.execution_ms == 12 and r.normalized_sql == GOOD_SQL + " LIMIT 101"
    assert r.message == "查询完成，共返回 1 行。"
    assert r.explanation == "按订单状态统计，四态全部计入。"
    assert r.prompt_version == "text2sql-prompt-v1"
    assert r.catalog_digest == CATALOG.digest
    assert r.missing == [] and r.refusal_code is None
    assert r.question == QUESTION

    # 每次名义尝试只调 1 次模型；只调 1 次上游；request_id 合法且由 trace 派生
    assert len(model.calls) == 1
    assert len(executor.calls) == 1
    exec_call = executor.calls[0]
    assert exec_call["sql"] == GOOD_SQL and exec_call["limit"] == 100
    assert re.fullmatch(r"t2s-[a-z0-9]{8}-a1", exec_call["request_id"])
    assert r.request_ids == [exec_call["request_id"]]
    assert r.attempt_count == len(r.attempts) == 1
    att = r.attempts[0]
    assert att["attempt"] == 1 and att["stage"] == "upstream" and att["ok"] is True
    assert att["sql"] == GOOD_SQL and att["query_id"] == DEFAULT_QUERY_ID
    assert att["request_id"] == exec_call["request_id"]
    assert att["error_reason"] is None and att["upstream_reason"] is None
    assert att["execution_ms"] == 12 and att["llm_ms"] == 7
    assert att["prompt_tokens"] == 10 and att["completion_tokens"] == 5
    assert att["model"] == "fake-model"

    u = r.usage
    assert (u.prompt_tokens, u.completion_tokens, u.total_tokens) == (10, 5, 15)
    assert u.llm_http_calls == 1 and u.sql_calls == 1
    assert u.llm_ms == 7 and u.attempt_count == 1
    assert u.latency_ms == r.elapsed_ms >= 0
    assert u.model == "fake-model" and u.temperature is None  # 注入的 model_fn 不谎报温度

    # prompt 中不含 token；用户问题在 user message 内
    assert len(model.calls[0]) == 2
    assert model.calls[0][0]["role"] == "system" and model.calls[0][1]["role"] == "user"
    joined = "\n".join(m["content"] for m in model.calls[0])
    assert TOKEN not in joined and QUESTION in model.calls[0][1]["content"]

    # trace 完整、可序列化
    assert r.linking["linking_mode"] == "linked"
    assert r.trace["trace_id"] == r.trace_id
    assert r.trace["schema"]["linking_mode"] == "linked"
    assert r.trace["model"]["llm_http_calls"] == 1
    assert r.trace["model"]["prompt_tokens"] == 10
    assert r.trace["attempts"] == r.attempts
    assert r.trace["result"]["status"] == "answered"
    assert r.trace["result"]["query_id"] == DEFAULT_QUERY_ID
    assert r.trace["result"]["total_ms"] == r.elapsed_ms
    payload = r.model_dump(mode="json")
    assert payload["status"] == "answered"
    assert payload["usage"]["llm_http_calls"] == 1
    assert payload["error"] is None
    assert json.dumps(payload, ensure_ascii=False)
    # 映射访问（工具层可当 dict 用）
    assert r["status"] == "answered" and r["row_count"] == 1
    assert r.usage["prompt_tokens"] == 10 and r.attempts[0]["attempt"] == 1
    assert TOKEN not in json.dumps(payload, ensure_ascii=False)


def test_zero_rows_is_legal_answered_not_failed():
    cols = [{"name": "status", "type": "VARCHAR"}, {"name": "cnt", "type": "BIGINT"}]
    model = model_script([sql_decision(GOOD_SQL)])
    executor = executor_script([valid_data(sql=GOOD_SQL, columns=cols, rows=[])])
    r = _run(model, executor)
    assert r.status == "answered" and r.ok is True and r.error is None
    assert r.rows == [] and r.row_count == 0 and r.truncated is False
    assert r.columns == cols  # 0 行仍保留列元数据
    assert r.message == "查询完成，没有符合条件的记录。"
    assert r.query_id == DEFAULT_QUERY_ID
    assert r.attempts[0]["ok"] is True


def test_truncated_flag_and_deterministic_messages():
    cols = [{"name": "id", "type": "BIGINT"}, {"name": "order_no", "type": "VARCHAR"}]
    rows = [[1, "SO-1"], [2, "SO-2"]]
    model = model_script([sql_decision(GOOD_SQL)])
    executor = executor_script([valid_data(sql=GOOD_SQL, columns=cols, rows=rows, truncated=True)])
    r = _run(model, executor, limit=2)
    assert r.status == "answered" and r.truncated is True and r.row_count == 2
    assert r.message == "查询完成，共返回 2 行。按当前上限仅展示前 2 行。"

    # 单行单列 → 确定性摘要；无单位时仅显示值
    model = model_script([sql_decision(GOOD_SQL)])
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r = _run(model, executor)
    assert r.message == "查询结果：3。"
    assert r.rows == [[3]]

    # 单行单列且列名对应带单位列 → 带单位
    cols = [{"name": "total_amount", "type": "DECIMAL(12,2)"}]
    model = model_script([sql_decision(GOOD_SQL)])
    executor = executor_script([valid_data(sql=GOOD_SQL, columns=cols, rows=[[123.45]])])
    r = _run(model, executor)
    assert r.message == "查询结果：123.45（单位：元）。"


def test_type_families_pass_through_service():
    cols = [
        {"name": "resolved_at", "type": "TIMESTAMP"},
        {"name": "lower_inclusive", "type": "BIT"},
        {"name": "total_amount", "type": "DECIMAL"},
        {"name": "score", "type": "TINYINT"},
    ]
    rows = [["2026-09-30 10:00:00", True, 123.45, 5], [None, False, 0, None]]
    model = model_script([sql_decision(GOOD_SQL)])
    executor = executor_script([valid_data(sql=GOOD_SQL, columns=cols, rows=rows)])
    r = _run(model, executor)
    assert r.status == "answered"
    assert r.columns == cols and r.rows == rows
    assert r.rows[0][1] is True and r.rows[1][0] is None


# ---------------------------------------------------------------------------
# 修复预算与耗尽
# ---------------------------------------------------------------------------
def test_repair_once_after_precheck_failure_then_success():
    model = model_script([sql_decision(BAD_SQL_SYNTAX), sql_decision(GOOD_SQL)])
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r = _run(model, executor)
    assert r.status == "answered" and r.sql == GOOD_SQL
    assert _ids(r.attempts) == [1, 2]
    first, second = r.attempts
    assert first["stage"] == "precheck" and first["ok"] is False
    assert first["error_reason"] == "SQL_PARSE_ERROR" and first["sql"] == BAD_SQL_SYNTAX
    assert first["repairable"] is True and first["request_id"] is None
    assert second["stage"] == "upstream" and second["ok"] is True
    assert len(model.calls) == 2 and len(executor.calls) == 1
    assert r.usage.llm_http_calls == 2 and r.usage.sql_calls == 1
    assert len(r.request_ids) == 1
    # 修复轮 messages 带上次 SQL/错误/安全反馈 + 精简 schema
    repair_user = model.calls[1][1]["content"]
    assert "上一次尝试失败" in repair_user and "SQL_PARSE_ERROR" in repair_user
    assert BAD_SQL_SYNTAX in repair_user and "修复要求" in repair_user
    assert "【指标口径" not in repair_user and "【注意事项" not in repair_user
    assert "上一次尝试失败" not in model.calls[0][1]["content"]


def test_repair_twice_then_success_and_total_llm_calls_three():
    model = model_script(
        [sql_decision(BAD_SQL_STAR), sql_decision(BAD_SQL_FUNCTION), sql_decision(GOOD_SQL)]
    )
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r = _run(model, executor)
    assert r.status == "answered" and r.sql == GOOD_SQL
    assert _ids(r.attempts) == [1, 2, 3]
    assert [a["error_reason"] for a in r.attempts[:2]] == [
        "SQL_SELECT_STAR_NOT_ALLOWED",
        "SQL_FUNCTION_NOT_ALLOWED",
    ]
    assert [a["repairable"] for a in r.attempts] == [True, True, False]
    assert len(model.calls) == 3 and len(executor.calls) == 1
    assert r.usage.llm_http_calls == 3 and r.usage.attempt_count == 3 and r.usage.sql_calls == 1
    assert len(r.request_ids) == 1


def test_precheck_exhausted_returns_safe_sql_rejected():
    model = model_script([sql_decision(BAD_SQL_COLUMN)] * 3)
    executor = executor_script([])
    r = _run(model, executor)
    assert r.status == "failed" and r.ok is False
    assert r.error is not None and r.error.code == "TEXT2SQL_SQL_REJECTED"
    assert r.error.retryable is False and r.error.stage == "precheck"
    assert r.error.upstream_reason is None
    assert r.error.details.get("precheck_reason") == "SQL_COLUMN_NOT_ALLOWED"
    assert r.sql == BAD_SQL_COLUMN
    assert r.columns == [] and r.rows == [] and r.row_count == 0
    assert r.query_id is None and r.dataset_version is None and r.data_as_of is None
    assert _ids(r.attempts) == [1, 2, 3]
    assert all(a["stage"] == "precheck" and a["ok"] is False for a in r.attempts)
    assert [a["repairable"] for a in r.attempts] == [True, True, False]
    assert len(model.calls) == 3 and executor.calls == []
    assert r.usage.llm_http_calls == 3 and r.usage.sql_calls == 0
    assert r.request_ids == []
    assert "password_hash" not in r.message  # 安全反馈不点名被拒列
    assert TOKEN not in json.dumps(r.model_dump(mode="json"), ensure_ascii=False)


def test_upstream_repairable_error_then_success_uses_safe_feedback():
    first_error = Text2SQLExecutionError(
        "SQL_COLUMN_NOT_ALLOWED",
        "upstream raw: password_hash not allowed; candidate columns ...",
        retryable=False,
        request_id="t2s-abcdef12-a1",
    )
    model = model_script([sql_decision(GOOD_SQL), sql_decision(GOOD_SQL_ALT)])
    executor = executor_script([first_error, valid_data(sql=GOOD_SQL_ALT, rows=[[7]])])
    r = _run(model, executor)
    assert r.status == "answered" and r.sql == GOOD_SQL_ALT and r.rows == [[7]]
    assert _ids(r.attempts) == [1, 2]
    first = r.attempts[0]
    assert first["stage"] == "upstream" and first["ok"] is False
    assert first["error_reason"] == "SQL_COLUMN_NOT_ALLOWED"
    assert first["upstream_reason"] == "SQL_COLUMN_NOT_ALLOWED"
    assert first["repairable"] is True
    assert first["request_id"] == "t2s-abcdef12-a1"
    assert first["upstream_message"].startswith("upstream raw:")
    assert len(model.calls) == 2 and len(executor.calls) == 2
    assert r.usage.llm_http_calls == 2 and r.usage.sql_calls == 2
    assert [c["request_id"][-2:] for c in executor.calls] == ["a1", "a2"]
    assert r.request_ids == ["t2s-abcdef12-a1", executor.calls[1]["request_id"]]
    # 修复反馈用安全中文，不把 upstream 原文/列清单喂给模型
    repair_user = model.calls[1][1]["content"]
    assert "SQL_COLUMN_NOT_ALLOWED" in repair_user
    assert "引用了不存在或不在允许列表的列" in repair_user
    assert "upstream raw" not in repair_user and "password_hash" not in repair_user
    assert "【指标口径" not in repair_user


def test_upstream_repairable_exhausted_after_three_attempts():
    exc = Text2SQLExecutionError("SQL_FUNCTION_NOT_ALLOWED", "raw detail", retryable=False)
    model = model_script([sql_decision(GOOD_SQL)] * 3)
    executor = executor_script([exc, exc, exc])
    r = _run(model, executor)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_SQL_REJECTED"
    assert r.error.upstream_reason == "SQL_FUNCTION_NOT_ALLOWED"
    assert r.error.retryable is False and r.error.stage == "upstream"
    assert r.sql == GOOD_SQL
    assert _ids(r.attempts) == [1, 2, 3]
    assert [a["repairable"] for a in r.attempts] == [True, True, False]
    assert all(a["stage"] == "upstream" for a in r.attempts)
    assert len(model.calls) == 3 and len(executor.calls) == 3
    assert r.usage.llm_http_calls == 3 and r.usage.sql_calls == 3
    assert len(r.request_ids) == 3 and len(set(r.request_ids)) == 3
    assert "raw detail" not in r.message
    payload = r.model_dump(mode="json")
    assert payload["error"]["code"] == "TEXT2SQL_SQL_REJECTED"
    assert payload["rows"] == [] and payload["columns"] == []


# ---------------------------------------------------------------------------
# 非可改写错误：一律不重试（auth / role / rate / unavailable / 版本 / 结果 / 超时 / 成本）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raised, expected_code, expected_retryable, extra_check",
    [
        (
            Text2SQLExecutionError("SQL_UNAUTHENTICATED", "raw", retryable=False),
            "TEXT2SQL_AUTH_REQUIRED",
            False,
            "auth_expired_true",
        ),
        (
            Text2SQLExecutionError("TEXT2SQL_AUTH_REQUIRED", "请重新登录", retryable=False),
            "TEXT2SQL_AUTH_REQUIRED",
            False,
            "auth_expired_true",
        ),
        (
            Text2SQLExecutionError("SQL_FORBIDDEN_ROLE", "raw", retryable=False),
            "TEXT2SQL_FORBIDDEN_ROLE",
            False,
            "forbidden",
        ),
        (
            Text2SQLExecutionError("SQL_RATE_LIMITED", "raw", retryable=True, retry_after=60),
            "TEXT2SQL_RATE_LIMITED",
            True,
            "rate_limited",
        ),
        (
            Text2SQLExecutionError("SQL_UNAVAILABLE", "raw", retryable=True),
            "TEXT2SQL_UPSTREAM_UNAVAILABLE",
            True,
            None,
        ),
        (
            Text2SQLExecutionError("SQL_EXECUTION_ERROR", "raw", retryable=False),
            "TEXT2SQL_SQL_REJECTED",
            False,
            "sql_rejected",
        ),
        (
            Text2SQLExecutionError("SQL_TIMEOUT", "raw", retryable=True),
            "TEXT2SQL_SQL_REJECTED",
            True,
            "sql_rejected",
        ),
        (
            Text2SQLExecutionError("SQL_COST_REJECTED", "raw", retryable=True),
            "TEXT2SQL_SQL_REJECTED",
            True,
            "sql_rejected",
        ),
        (
            Text2SQLExecutionError("TEXT2SQL_DATASET_MISMATCH", "版本不一致", retryable=False),
            "TEXT2SQL_DATASET_MISMATCH",
            False,
            None,
        ),
        (
            Text2SQLExecutionError("TEXT2SQL_RESULT_INVALID", "结果非法", retryable=True),
            "TEXT2SQL_RESULT_INVALID",
            True,
            None,
        ),
    ],
)
def test_non_repairable_upstream_errors_not_retried(
    raised, expected_code, expected_retryable, extra_check
):
    model = model_script([sql_decision(GOOD_SQL)])
    executor = executor_script([raised])
    r = _run(model, executor, cancel_probe=None)
    assert r.status == "failed"
    assert r.error.code == expected_code
    assert r.error.retryable is expected_retryable
    assert _ids(r.attempts) == [1]
    assert len(model.calls) == 1 and len(executor.calls) == 1
    assert r.usage.llm_http_calls == 1 and r.usage.sql_calls == 1
    assert r.rows == [] and r.columns == [] and r.query_id is None
    if extra_check == "auth_expired_true":
        assert r.error.auth_expired is True
    elif extra_check == "forbidden":
        assert r.error.auth_expired is None
    elif extra_check == "rate_limited":
        assert r.error.retry_after == 60
        assert r.error.upstream_reason == "SQL_RATE_LIMITED"
    elif extra_check == "sql_rejected":
        assert r.error.upstream_reason == raised.reason
    # message 安全，不含 raw 原文
    assert "raw detail" not in r.message
    if "raw" not in raised.message:
        assert raised.message not in r.message or expected_code in {
            "TEXT2SQL_DATASET_MISMATCH",
            "TEXT2SQL_RESULT_INVALID",
            "TEXT2SQL_AUTH_REQUIRED",
        }


def test_unexpected_executor_exception_is_safe_upstream_unavailable():
    def boom(sql, limit, request_id):
        raise RuntimeError("boom token=" + TOKEN)

    model = model_script([sql_decision(GOOD_SQL)])
    r = _run(model, boom)
    assert r.status == "failed" and r.error.code == "TEXT2SQL_UPSTREAM_UNAVAILABLE"
    assert r.error.retryable is True
    assert TOKEN not in json.dumps(r.model_dump(mode="json"), ensure_ascii=False)
    assert "boom" not in r.message
    assert _ids(r.attempts) == [1]
    assert len(model.calls) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"datasetVersion": "sentinelops_data_v1.1"},
        {"datasetVersion": "sentinelops_data_v1"},
        {"dataAsOf": "2026-06-30"},
        {"dataAsOf": None},
    ],
)
def test_version_mismatch_from_executor_is_fail_closed_and_not_retried(overrides):
    data = valid_data(sql=GOOD_SQL, **overrides)
    executor = executor_script([data, valid_data()])  # 第二次不应被消费
    model = model_script([sql_decision(GOOD_SQL), sql_decision(GOOD_SQL)])
    r = _run(model, executor)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_DATASET_MISMATCH"
    assert r.error.retryable is False
    assert r.error.details["expected_dataset_version"] == "sentinelops_data_v2"
    assert r.error.details["expected_data_as_of"] == "2026-09-30"
    assert "sentinelops_data_v1" not in r.message and "2026-06-30" not in r.message
    assert _ids(r.attempts) == [1]
    assert len(model.calls) == 1 and len(executor.calls) == 1
    assert executor.remaining == [valid_data()]  # 未重试
    # 不展示半截结果
    assert r.rows == [] and r.columns == [] and r.query_id is None
    assert r.dataset_version is None and r.data_as_of is None


def test_invalid_result_structure_not_retried_and_not_displayed():
    bad = valid_data(sql=GOOD_SQL, rowCount=99)
    executor = executor_script([bad, valid_data()])
    model = model_script([sql_decision(GOOD_SQL), sql_decision(GOOD_SQL)])
    r = _run(model, executor)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_RESULT_INVALID"
    assert r.error.retryable is True  # 平台错误可在外部重试
    assert r.error.details.get("violations")
    assert _ids(r.attempts) == [1]
    assert len(model.calls) == 1 and len(executor.calls) == 1
    assert executor.remaining  # 未重试
    assert r.rows == [] and r.columns == [] and r.row_count == 0
    assert r.query_id is None


# ---------------------------------------------------------------------------
# 模型输出协议 / 格式失败 / clarify / refuse
# ---------------------------------------------------------------------------
def test_output_format_failures_are_retried_within_budget_then_fail():
    model = model_script(["不是JSON", "", "[]"])
    executor = executor_script([])
    r = _run(model, executor)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_OUTPUT_INVALID" and r.error.retryable is True
    assert r.error.stage == "llm"
    assert _ids(r.attempts) == [1, 2, 3]
    assert all(a["stage"] == "llm" and a["error_reason"] == "TEXT2SQL_OUTPUT_INVALID" for a in r.attempts)
    assert all(a["sql"] is None for a in r.attempts)
    assert [a["repairable"] for a in r.attempts] == [True, True, False]
    assert len(model.calls) == 3 and executor.calls == []
    assert r.usage.llm_http_calls == 3 and r.usage.sql_calls == 0
    assert "不是JSON" not in r.message and "Traceback" not in r.message
    for idx in (1, 2):
        assert "上一次尝试失败" in model.calls[idx][1]["content"]
        assert "TEXT2SQL_OUTPUT_INVALID" in model.calls[idx][1]["content"]


def test_format_failure_then_success():
    fenced = "```json\n" + json.dumps(sql_decision(GOOD_SQL), ensure_ascii=False) + "\n```"
    model = model_script([fenced, sql_decision(GOOD_SQL)])
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r = _run(model, executor)
    assert r.status == "answered" and r.sql == GOOD_SQL
    assert _ids(r.attempts) == [1, 2]
    assert r.attempts[0]["error_reason"] == "TEXT2SQL_OUTPUT_INVALID"
    assert r.attempts[0]["stage"] == "llm" and r.attempts[0]["sql"] is None
    assert r.attempts[1]["ok"] is True
    assert len(model.calls) == 2 and len(executor.calls) == 1
    assert r.usage.llm_http_calls == 2


@pytest.mark.parametrize(
    "bad_output",
    [
        json.dumps({"explanation": "no mode"}, ensure_ascii=False),
        json.dumps({"mode": "sql", "sql": "", "explanation": "x"}, ensure_ascii=False),
        json.dumps({"mode": "clarify", "sql": GOOD_SQL, "message": "x", "missing": ["time_range"]}, ensure_ascii=False),
        json.dumps({"mode": "clarify", "sql": None, "message": "  ", "missing": ["time_range"]}, ensure_ascii=False),
        json.dumps({"mode": "refuse", "sql": None, "message": ""}, ensure_ascii=False),
        json.dumps({"mode": "refuse", "sql": None, "message": "x", "refusal_code": "NOT_A_CODE"}, ensure_ascii=False),
        json.dumps({"mode": "answer", "sql": GOOD_SQL}, ensure_ascii=False),
        json.dumps([sql_decision(GOOD_SQL)], ensure_ascii=False),
        "null",
    ],
)
def test_invalid_protocol_variants_rejected_as_output_invalid(monkeypatch, bad_output):
    monkeypatch.setattr(settings, "text2sql_max_attempts", 1)
    model = model_script([bad_output])
    executor = executor_script([])
    r = _run(model, executor)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_OUTPUT_INVALID"
    assert r.attempts[0]["stage"] == "llm" and r.attempts[0]["sql"] is None
    assert executor.calls == []
    assert r.usage.sql_calls == 0


def test_clarify_returns_immediately_without_sql():
    model = model_script([clarify_decision("请明确要统计的时间范围。", ["time_range"])])
    executor = executor_script([])
    r = _run(model, executor)
    assert r.status == "clarify" and r.ok is True and r.error is None
    assert r.message == "请明确要统计的时间范围。"
    assert r.missing == ["time_range"]
    assert r.sql is None and r.columns == [] and r.rows == [] and r.row_count == 0
    assert r.query_id is None and r.dataset_version is None and r.data_as_of is None
    assert r.refusal_code is None and r.explanation == ""
    assert _ids(r.attempts) == [1] and r.attempts[0]["ok"] is True
    assert r.attempts[0]["stage"] == "llm" and r.attempts[0]["error_reason"] is None
    assert len(model.calls) == 1 and executor.calls == []
    assert r.usage.llm_http_calls == 1 and r.usage.sql_calls == 0
    assert r.request_ids == []
    assert r.trace["result"]["status"] == "clarify"
    assert r.trace["result"]["error_code"] is None
    assert r.catalog_digest == CATALOG.digest


def test_refuse_returns_immediately_without_sql():
    model = model_script([refuse_decision("手机号属于敏感信息，不能导出。", "SENSITIVE")])
    executor = executor_script([])
    r = _run(model, executor)
    assert r.status == "refused" and r.ok is True and r.error is None
    assert r.refusal_code == "SENSITIVE" and r.missing == []
    assert r.message == "手机号属于敏感信息，不能导出。"
    assert r.sql is None and r.columns == [] and r.rows == [] and r.query_id is None
    assert _ids(r.attempts) == [1] and r.attempts[0]["ok"] is True
    assert len(model.calls) == 1 and executor.calls == []


def test_action_alias_and_permissive_optional_fields():
    # 兼容 lead 早期描述的 action 字段；clarify 缺 missing 默认 ["other"]；refuse 缺 code 默认 OTHER
    model = model_script(
        [
            {"action": "clarify", "message": "请补充时间范围"},
            {"action": "refuse", "message": "不能导出敏感字段", "reason": "sensitive"},
            {"action": "sql", "sql": GOOD_SQL},
        ]
    )
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r1 = _run(model, executor)
    assert r1.status == "clarify" and r1.missing == ["other"]
    r2 = _run(model, executor)
    assert r2.status == "refused" and r2.refusal_code == "SENSITIVE"
    r3 = _run(model, executor)
    assert r3.status == "answered" and r3.explanation == ""


# ---------------------------------------------------------------------------
# token / 无 key / 默认 chat_once 单次调用
# ---------------------------------------------------------------------------
def test_empty_or_blank_token_short_circuits_before_model_or_network():
    model = model_script([])
    executor = executor_script([])
    for token in ("", "   ", None):
        r = run_text2sql(question=QUESTION, token=token, model_fn=model, sql_executor=executor)  # type: ignore[arg-type]
        assert r.status == "failed"
        assert r.error.code == "TEXT2SQL_AUTH_REQUIRED" and r.error.retryable is False
        assert r.error.auth_expired is False and r.error.stage == "auth"
        assert r.attempts == [] and r.request_ids == []
        assert r.usage.llm_http_calls == 0 and r.usage.sql_calls == 0
        assert r.columns == [] and r.rows == [] and r.query_id is None
    assert model.calls == [] and executor.calls == []
    assert TOKEN not in r.message


def test_no_model_key_returns_llm_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "")
    executor = executor_script([])
    r = run_text2sql(question=QUESTION, token=TOKEN, sql_executor=executor)
    assert r.status == "failed" and r.ok is False
    assert r.error.code == "TEXT2SQL_LLM_UNAVAILABLE"
    assert r.error.retryable is False
    assert r.attempts and r.attempts[0]["error_reason"] == "TEXT2SQL_LLM_UNAVAILABLE"
    assert r.attempts[0]["stage"] == "llm"
    assert r.usage.llm_http_calls == 0 and r.usage.sql_calls == 0
    assert executor.calls == []
    assert r.error.details.get("exception") == "LlmUnavailable"
    assert r.message and TOKEN not in r.message


def test_default_model_fn_calls_chat_once_exactly_once_with_settings(monkeypatch):
    calls: list[dict[str, Any]] = []

    def fake_chat_once(messages, *, feature="text2sql", temperature=None, max_tokens=None, timeout=None):
        calls.append(
            {
                "messages": messages,
                "feature": feature,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "timeout": timeout,
            }
        )
        return llm_response(
            json.dumps(sql_decision(GOOD_SQL), ensure_ascii=False),
            model="deepseek-test",
            prompt_tokens=111,
            completion_tokens=22,
            latency_ms=33,
        )

    import app.llm.client as llm_client

    monkeypatch.setattr(llm_client, "chat_once", fake_chat_once)
    monkeypatch.setattr(settings, "text2sql_temperature", 0.0)
    monkeypatch.setattr(settings, "text2sql_send_temperature", True)
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r = run_text2sql(question=QUESTION, token=TOKEN, sql_executor=executor)
    assert r.status == "answered"
    assert len(calls) == 1, "single-shot：每次名义尝试只发 1 个底层请求，无隐式重试"
    call = calls[0]
    assert call["feature"] == "text2sql"
    assert call["temperature"] == 0.0
    assert call["max_tokens"] == 2400  # 推理模型空返回后由 1200 放宽到 2400
    assert call["timeout"] is not None and 0 < call["timeout"] <= 30.0
    assert [m["role"] for m in call["messages"]] == ["system", "user"]
    assert r.model == "deepseek-test"
    assert r.temperature == 0.0 and r.usage.temperature == 0.0
    assert r.usage.prompt_tokens == 111 and r.usage.completion_tokens == 22
    assert r.usage.llm_ms == 33 and r.usage.llm_http_calls == 1
    assert r.attempts[0]["llm_ms"] == 33 and r.attempts[0]["model"] == "deepseek-test"


def test_send_temperature_false_passes_none(monkeypatch):
    calls: list[dict[str, Any]] = []

    def fake_chat_once(messages, *, feature="text2sql", temperature=None, max_tokens=None, timeout=None):
        calls.append({"temperature": temperature, "max_tokens": max_tokens, "timeout": timeout})
        return llm_response(json.dumps(sql_decision(GOOD_SQL), ensure_ascii=False))

    import app.llm.client as llm_client

    monkeypatch.setattr(llm_client, "chat_once", fake_chat_once)
    monkeypatch.setattr(settings, "text2sql_send_temperature", False)
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r = run_text2sql(question=QUESTION, token=TOKEN, sql_executor=executor)
    assert r.status == "answered"
    assert len(calls) == 1 and calls[0]["temperature"] is None
    assert r.temperature is None and r.usage.temperature is None


def test_default_model_chat_once_call_error_is_not_retried(monkeypatch):
    calls: list[int] = []

    def fake_chat_once(messages, **kwargs):
        calls.append(1)
        raise llm_client_call_error("endpoint 500")

    import app.llm.client as llm_client

    monkeypatch.setattr(llm_client, "chat_once", fake_chat_once)
    executor = executor_script([])
    r = run_text2sql(question=QUESTION, token=TOKEN, sql_executor=executor)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_LLM_UNAVAILABLE" and r.error.retryable is True
    assert len(calls) == 1  # single-shot：不隐式重试
    assert _ids(r.attempts) == [1]
    assert r.usage.llm_http_calls == 1 and r.usage.sql_calls == 0
    assert r.error.details.get("exception") == "LlmCallError"
    assert "endpoint 500" not in r.message


def llm_client_call_error(message: str):
    from app.llm.client import LlmCallError

    return LlmCallError(message)


def test_generic_model_fn_exception_maps_to_llm_unavailable():
    def bad_model(messages, tools=None, tool_choice=None):
        raise RuntimeError("secret internal stack " + TOKEN)

    executor = executor_script([])
    r = run_text2sql(question=QUESTION, token=TOKEN, model_fn=bad_model, sql_executor=executor)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_LLM_UNAVAILABLE" and r.error.retryable is True
    assert _ids(r.attempts) == [1]
    assert r.usage.llm_http_calls == 1 and r.usage.sql_calls == 0
    assert "secret internal stack" not in r.message
    assert TOKEN not in json.dumps(r.model_dump(mode="json"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# deadline / cancel
# ---------------------------------------------------------------------------
def _patch_clock(monkeypatch, clock: FakeClock) -> None:
    fake_time = SimpleNamespace(
        monotonic=clock.monotonic,
        perf_counter=clock.perf_counter,
    )
    monkeypatch.setattr(service_mod, "time", fake_time)


def test_deadline_zero_returns_timeout_before_any_call():
    model = model_script([])
    executor = executor_script([])
    r = _run(model, executor, deadline_seconds=0.0)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_TIMEOUT" and r.error.retryable is True
    assert r.error.stage == "deadline"
    assert r.attempts == [] and r.request_ids == []
    assert model.calls == [] and executor.calls == []
    assert r.usage.llm_http_calls == 0 and r.usage.sql_calls == 0
    assert r.linking == {}  # deadline 在 linking 之前即到：不产生任何已执行步骤
    assert r.sql is None and r.rows == []


def test_deadline_exceeded_during_llm_call_stops_before_upstream(monkeypatch):
    clock = FakeClock()
    _patch_clock(monkeypatch, clock)

    def slow_model(messages, tools=None, tool_choice=None):
        clock.advance(30.0)
        return llm_response(json.dumps(sql_decision(GOOD_SQL), ensure_ascii=False))

    executor = executor_script([])
    r = _run(slow_model, executor, deadline_seconds=25.0)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_TIMEOUT" and r.error.stage == "deadline"
    assert executor.calls == []
    assert _ids(r.attempts) == [1]
    att = r.attempts[0]
    assert att["stage"] == "llm" and att["ok"] is False
    assert att["error_reason"] == "TEXT2SQL_TIMEOUT"
    assert att["prompt_tokens"] == 10 and att["completion_tokens"] == 5
    assert r.usage.llm_http_calls == 1 and r.usage.sql_calls == 0
    assert r.usage.prompt_tokens == 10 and r.usage.completion_tokens == 5
    assert r.elapsed_ms == 30000
    assert r.sql is None and r.query_id is None and r.rows == []


def test_deadline_exceeded_during_upstream_discards_result(monkeypatch):
    clock = FakeClock()
    _patch_clock(monkeypatch, clock)

    def slow_executor(sql, limit, request_id):
        clock.advance(30.0)
        return valid_data(sql=sql)

    model = model_script([sql_decision(GOOD_SQL)])
    r = _run(model, slow_executor, deadline_seconds=25.0)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_TIMEOUT" and r.error.retryable is True
    assert _ids(r.attempts) == [1]
    att = r.attempts[0]
    assert att["stage"] == "upstream" and att["ok"] is False
    assert att["error_reason"] == "TEXT2SQL_TIMEOUT" and att["request_id"] is not None
    assert att["query_id"] == DEFAULT_QUERY_ID
    assert r.sql == GOOD_SQL  # 最后候选 SQL 留在 trace
    # 不把未完成/超时结果当答案展示
    assert r.query_id is None and r.dataset_version is None and r.columns == [] and r.rows == []
    assert len(model.calls) == 1 and r.usage.sql_calls == 1
    assert len(r.request_ids) == 1
    assert r.elapsed_ms == 30000


def test_cancel_before_start_returns_cancelled_without_calls():
    model = model_script([])
    executor = executor_script([])
    r = _run(model, executor, cancel_probe=lambda: True)
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_CANCELLED" and r.error.retryable is False
    assert r.error.stage == "cancel"
    assert r.attempts == [] and model.calls == [] and executor.calls == []
    assert r.usage.llm_http_calls == 0


def test_cancel_during_llm_call_stops_before_precheck_and_upstream():
    flag = {"cancel": False}

    def cancelling_model(messages, tools=None, tool_choice=None):
        flag["cancel"] = True
        return llm_response(json.dumps(sql_decision(GOOD_SQL), ensure_ascii=False))

    executor = executor_script([])
    r = _run(cancelling_model, executor, cancel_probe=lambda: flag["cancel"])
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_CANCELLED"
    assert executor.calls == []
    assert _ids(r.attempts) == [1]
    assert r.attempts[0]["stage"] == "llm" and r.attempts[0]["error_reason"] == "TEXT2SQL_CANCELLED"
    assert r.usage.llm_http_calls == 1 and r.usage.prompt_tokens == 10
    assert r.sql is None and r.rows == []


def test_cancel_during_upstream_discards_result():
    flag = {"cancel": False}

    def cancelling_executor(sql, limit, request_id):
        flag["cancel"] = True
        return valid_data(sql=sql)

    model = model_script([sql_decision(GOOD_SQL)])
    r = _run(model, cancelling_executor, cancel_probe=lambda: flag["cancel"])
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_CANCELLED"
    assert _ids(r.attempts) == [1]
    att = r.attempts[0]
    assert att["stage"] == "upstream" and att["error_reason"] == "TEXT2SQL_CANCELLED"
    assert att["request_id"] is not None and len(r.request_ids) == 1
    assert r.query_id is None and r.rows == [] and r.columns == []
    assert r.usage.sql_calls == 1 and len(model.calls) == 1


def test_cancel_probe_exception_is_ignored_and_call_proceeds():
    def broken_probe():
        raise RuntimeError("probe broken")

    model = model_script([sql_decision(GOOD_SQL)])
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r = _run(model, executor, cancel_probe=broken_probe)
    assert r.status == "answered"


# ---------------------------------------------------------------------------
# 用量累加、设置、可注入 UpstreamResult
# ---------------------------------------------------------------------------
def test_usage_accumulates_over_three_llm_attempts():
    outputs = [
        llm_response(json.dumps(sql_decision(BAD_SQL_SYNTAX), ensure_ascii=False), prompt_tokens=10, completion_tokens=5, latency_ms=7, model="m1"),
        llm_response(json.dumps(sql_decision(BAD_SQL_STAR), ensure_ascii=False), prompt_tokens=20, completion_tokens=10, latency_ms=8, model="m2"),
        llm_response(json.dumps(sql_decision(GOOD_SQL), ensure_ascii=False), prompt_tokens=30, completion_tokens=15, latency_ms=9, model="m3"),
    ]
    model = model_script(outputs)
    executor = executor_script([valid_data(sql=GOOD_SQL)])
    r = _run(model, executor)
    assert r.status == "answered" and r.model == "m3"
    assert _ids(r.attempts) == [1, 2, 3]
    assert [a["prompt_tokens"] for a in r.attempts] == [10, 20, 30]
    assert [a["completion_tokens"] for a in r.attempts] == [5, 10, 15]
    assert [a["llm_ms"] for a in r.attempts] == [7, 8, 9]
    assert [a["model"] for a in r.attempts] == ["m1", "m2", "m3"]
    u = r.usage
    assert u.prompt_tokens == 60 and u.completion_tokens == 30 and u.total_tokens == 90
    assert u.llm_http_calls == 3 and u.sql_calls == 1 and u.llm_ms == 24
    assert u.attempt_count == 3 and r.attempt_count == 3
    assert u.latency_ms == r.elapsed_ms
    assert r.trace["model"]["prompt_tokens"] == 60 and r.trace["model"]["completion_tokens"] == 30
    assert r.trace["model"]["llm_ms"] == 24 and r.trace["model"]["model"] == "m3"
    assert len(model.calls) == 3 and len(executor.calls) == 1
    assert r.usage.tool_ms >= 0 and r.usage.sql_calls == 1


def test_max_attempts_setting_is_clamped_to_core_cap(monkeypatch):
    monkeypatch.setattr(settings, "text2sql_max_attempts", 1)
    model = model_script([sql_decision(BAD_SQL_SYNTAX)])
    r = _run(model, executor_script([]))
    assert r.status == "failed" and r.error.code == "TEXT2SQL_SQL_REJECTED"
    assert _ids(r.attempts) == [1] and len(model.calls) == 1

    monkeypatch.setattr(settings, "text2sql_max_attempts", 9)
    model = model_script([sql_decision(BAD_SQL_SYNTAX)] * 5)
    r = _run(model, executor_script([]))
    assert r.status == "failed"
    assert _ids(r.attempts) == [1, 2, 3]
    assert len(model.calls) == 3  # 硬上限 3，不允许 >3 次底层请求


@pytest.mark.parametrize(
    "question,limit",
    [
        ("", 100),
        ("   ", 100),
        ("x" * 801, 100),
        (None, 100),
        (123, 100),
        ("正常问题", 0),
        ("正常问题", 201),
        ("正常问题", True),
        ("正常问题", "100"),
    ],
)
def test_invalid_request_arguments_fail_without_calls(question, limit):
    model = model_script([])
    executor = executor_script([])
    r = run_text2sql(question=question, limit=limit, token=TOKEN, model_fn=model, sql_executor=executor)  # type: ignore[arg-type]
    assert r.status == "failed"
    assert r.error.code == "TEXT2SQL_INVALID_REQUEST" and r.error.retryable is False
    assert model.calls == [] and executor.calls == []
    assert r.usage.llm_http_calls == 0 and r.usage.sql_calls == 0
    assert r.attempts == []


def test_injected_upstream_result_is_accepted_and_validated():
    up = UpstreamResult(
        query_id=DEFAULT_QUERY_ID,
        columns=[{"name": "cnt", "type": "BIGINT"}],
        rows=[[9]],
        row_count=1,
        truncated=False,
        execution_ms=21,
        dataset_version="sentinelops_data_v2",
        data_as_of="2026-09-30",
        normalized_sql=GOOD_SQL + " LIMIT 101",
        request_id="resp-upstream-id",
    )

    def executor(sql, limit, request_id):
        return up

    model = model_script([sql_decision(GOOD_SQL)])
    r = _run(model, executor)
    assert r.status == "answered" and r.rows == [[9]] and r.query_id == DEFAULT_QUERY_ID
    assert r.request_ids == ["resp-upstream-id"]
    assert r.attempts[0]["request_id"] == "resp-upstream-id"

    # 版本不符的 UpstreamResult 同样被版本门拦截
    bad = up.model_copy(update={"dataset_version": "sentinelops_data_v1.1"})
    r2 = _run(model_script([sql_decision(GOOD_SQL)]), lambda *a: bad)
    assert r2.status == "failed" and r2.error.code == "TEXT2SQL_DATASET_MISMATCH"
    assert _ids(r2.attempts) == [1]

    # 返回非 mapping/UpstreamResult → RESULT_INVALID，不重试
    r3 = _run(model_script([sql_decision(GOOD_SQL)]), lambda *a: "not a dict")
    assert r3.status == "failed" and r3.error.code == "TEXT2SQL_RESULT_INVALID"
    assert _ids(r3.attempts) == [1]


def test_database_and_shared_layer_isolation_static():
    """核心不得 import sqlite3 / 读本地 DB / 使用服务账号或共享 _client。"""

    forbidden_modules = {"sqlite3", "sqlalchemy", "app.tools", "app.agent", "app.api", "app.integrations"}
    forbidden_names = {
        "PACK_DB",
        "sqlite3",
        "current_project_one_token",
        "project_one_read_token",
        "project_one_token",
        "run_sql_readonly",
        "_client",
    }
    files = sorted(TEXT2SQL_DIR.glob("*.py"))
    assert len(files) >= 8
    for path in files:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_modules, (path.name, alias.name)
                    assert not alias.name.startswith("app.integrations"), (path.name, alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod.split(".")[0] not in forbidden_modules, (path.name, mod)
                assert not mod.startswith("app.") or mod.startswith(("app.text2sql", "app.config", "app.common", "app.llm")), (path.name, mod)
            elif isinstance(node, ast.Name):
                assert node.id not in forbidden_names, (path.name, node.id)
            elif isinstance(node, ast.Attribute):
                assert node.attr not in {"current_project_one_token", "project_one_read_token", "PACK_DB"}, (path.name, node.attr)
        # 不直接拼本地 SQLite 文件路径；不出现 sqlite3.connect
        assert ".sqlite" not in src and "sqlite3.connect" not in src, path.name
        # 不打印 token / 不写日志（核心模块不配置 logging）
        assert "logging.getLogger" not in src and "print(" not in src, path.name
        # 不读取 eval 题卡 / gold 文件（仅允许在 docstring 中声明“不读取”）
        assert "text2sql_cases" not in src and "reference_sql" not in src, path.name


def test_adapter_source_does_not_use_service_account_token():
    src = (TEXT2SQL_DIR / "project_one.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "current_project_one_token" not in names | attrs
    assert "project_one_read_token" not in names | attrs
    assert "_client" not in names | attrs
    assert any(isinstance(n, ast.FunctionDef) and n.name == "sql_query" for n in ast.walk(tree))
    # Authorization 头来自显式 token 变量（不出现 "Bearer " 拼接）
    assert '"Bearer' not in src and "'Bearer" not in src
