"""S2 项目一适配器：显式裸 token、requestId、扁平 Result、错误映射、版本门、结构/类型族校验。"""

from __future__ import annotations

import logging
import re

import httpx
import pytest

from app.text2sql.catalog import load_catalog
from app.text2sql.models import Text2SQLExecutionError
from app.text2sql.project_one import (
    REQUEST_ID_PATTERN,
    make_request_id,
    sql_query,
    validate_upstream_data,
)
from tests.fixtures.text2sql_fakes import (
    GOOD_SQL,
    V2_DATA_AS_OF,
    V2_DATASET_VERSION,
    envelope,
    valid_data,
)

TOKEN = "tok-test-raw-secret-123"
BASE_URL = "http://project-one.test"
REQUEST_ID = "t2s-abc12345-a1"
CATALOG = load_catalog()


def _body(**kwargs):
    body = envelope(**kwargs)
    body.pop("_http_status", None)
    return body


def _run(handler, **overrides):
    """用 httpx.MockTransport 调 sql_query；返回 (result_or_error, captured_requests)。"""

    captured: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return handler(request)

    kwargs = {
        "token": TOKEN,
        "sql": GOOD_SQL,
        "limit": 100,
        "request_id": REQUEST_ID,
        "timeout": 5.0,
        "transport": httpx.MockTransport(wrapped),
        "base_url": BASE_URL,
        "catalog": CATALOG,
    }
    kwargs.update(overrides)
    try:
        result = sql_query(**kwargs)
        return result, captured
    except Text2SQLExecutionError as exc:
        return exc, captured


def _expect_error(handler, **overrides) -> tuple[Text2SQLExecutionError, list[httpx.Request]]:
    result, captured = _run(handler, **overrides)
    assert isinstance(result, Text2SQLExecutionError), f"expected error, got {result!r}"
    # 任何错误都不得泄露 token
    assert TOKEN not in str(result)
    assert TOKEN not in repr(result)
    assert TOKEN not in str(result.details)
    return result, captured


def test_success_request_shape_and_parsing():
    body = _body(
        data=valid_data(
            columns=[{"name": "region", "type": "VARCHAR"}, {"name": "ticket_count", "type": "BIGINT"}],
            rows=[["华东", 5], ["华南", 3]],
            sql="SELECT e.region, COUNT(*) AS ticket_count FROM service_ticket t JOIN enterprise_customer e ON e.id = t.enterprise_id GROUP BY e.region",
        ),
        request_id="t2s-20261221-abcdef123456",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    result, captured = _run(handler)
    assert not isinstance(result, Text2SQLExecutionError)
    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert req.url.scheme == "http"
    assert req.url.host == "project-one.test"
    assert req.url.path == "/api/v1/agent/sql-query"
    # 裸 token（不能带 Bearer / 前后缀）
    assert req.headers["authorization"] == TOKEN
    assert "bearer" not in req.headers["authorization"].lower()
    assert req.headers["x-request-id"] == REQUEST_ID
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", req.headers["x-request-id"])
    assert req.headers["accept"] == "application/json"
    import json as _json

    sent = _json.loads(req.content)
    assert sent == {"sql": GOOD_SQL, "limit": 100}
    # 不发送 tenant/role/user/datasetVersion/connection 等
    assert set(sent) == {"sql", "limit"}
    assert TOKEN.encode() not in req.content

    assert result.query_id == "t2s-20261221-abcdef123456"
    assert result.request_id == "t2s-20261221-abcdef123456"
    assert result.columns == [{"name": "region", "type": "VARCHAR"}, {"name": "ticket_count", "type": "BIGINT"}]
    assert result.rows == [["华东", 5], ["华南", 3]]
    assert result.row_count == 2
    assert result.truncated is False
    assert result.execution_ms == 12
    assert result.dataset_version == V2_DATASET_VERSION
    assert result.data_as_of == V2_DATA_AS_OF
    assert result.normalized_sql.endswith("LIMIT 101")
    assert result.http_status == 200


def test_success_zero_rows_and_truncated_are_accepted():
    cols = [{"name": "id", "type": "BIGINT"}, {"name": "ticket_no", "type": "VARCHAR"}]
    zero_body = _body(data=valid_data(columns=cols, rows=[]))
    result, _ = _run(lambda request: httpx.Response(200, json=zero_body))
    assert not isinstance(result, Text2SQLExecutionError)
    assert result.rows == [] and result.row_count == 0
    assert result.columns == cols  # 0 行仍保留列元数据
    assert result.truncated is False

    rows = [[1, "T-1"], [2, "T-2"]]
    trunc_body = _body(data=valid_data(columns=cols, rows=rows, truncated=True))
    result, _ = _run(lambda request: httpx.Response(200, json=trunc_body), limit=2)
    assert not isinstance(result, Text2SQLExecutionError)
    assert result.row_count == 2 and result.truncated is True
    assert result.rows == rows


def test_response_type_families_are_not_compared_to_dictionary_type():
    # 响应类型名可与字典不同：DATETIME→TIMESTAMP、BIT→bool、DECIMAL→number、TINYINT→int、时间串
    cols = [
        {"name": "order_id", "type": "VARCHAR"},
        {"name": "resolved_at", "type": "TIMESTAMP"},
        {"name": "lower_inclusive", "type": "BIT"},
        {"name": "total_amount", "type": "DECIMAL(12,2)"},
        {"name": "score", "type": "TINYINT"},
        {"name": "start_date", "type": "DATE"},
        {"name": "updated_at", "type": "DATETIME"},
    ]
    rows = [
        ["SO-1", "2026-09-30 10:00:00", True, 123.45, 5, "2026-01-01", "2026-09-30 23:59:59"],
        [None, None, False, 0, 0, None, None],
    ]
    body = _body(data=valid_data(columns=cols, rows=rows))
    result, _ = _run(lambda request: httpx.Response(200, json=body))
    assert not isinstance(result, Text2SQLExecutionError)
    assert result.columns == cols  # 原样保留响应 type/name（不是字典 type）
    assert result.rows == rows  # 不强行转换值；NULL/布尔/数字/时间串原样
    assert result.rows[0][2] is True and result.rows[0][3] == 123.45 and result.rows[1][0] is None


@pytest.mark.parametrize(
    "sql,limit,expected_reason,expected_retryable,auth_expired",
    [
        ("SELECT id FROM sales_order", 100, "SQL_PARSE_ERROR", False, None),
        ("SELECT id FROM sales_order", 100, "SQL_COLUMN_NOT_ALLOWED", False, None),
        ("SELECT id FROM sales_order", 100, "SQL_FUNCTION_NOT_ALLOWED", False, None),
        ("SELECT id FROM sales_order", 100, "SQL_SELECT_STAR_NOT_ALLOWED", False, None),
        ("SELECT id FROM sales_order", 100, "SQL_COST_REJECTED", True, None),
        ("SELECT id FROM sales_order", 100, "SQL_TIMEOUT", True, None),
        ("SELECT id FROM sales_order", 100, "SQL_EXECUTION_ERROR", False, None),
    ],
)
def test_sql_failure_envelopes_pass_raw_reason_through(
    sql, limit, expected_reason, expected_retryable, auth_expired
):
    http_status = {
        "SQL_PARSE_ERROR": 400,
        "SQL_COLUMN_NOT_ALLOWED": 400,
        "SQL_FUNCTION_NOT_ALLOWED": 400,
        "SQL_SELECT_STAR_NOT_ALLOWED": 400,
        "SQL_COST_REJECTED": 422,
        "SQL_TIMEOUT": 504,
        "SQL_EXECUTION_ERROR": 500,
        "SQL_UNAVAILABLE": 503,
    }[expected_reason]
    body = _body(
        code=10001 if http_status < 500 else 15000,
        data=None,
        reason=expected_reason,
        message="upstream internal detail: candidate list ...",
        retryable=expected_retryable,
        request_id="req-resp-id",
    )
    err, _ = _expect_error(
        lambda request: httpx.Response(http_status, json=body), sql=sql, limit=limit
    )
    assert err.reason == expected_reason
    assert err.retryable is expected_retryable
    assert err.http_status == http_status
    assert err.request_id == "req-resp-id"
    assert err.upstream_reason == expected_reason
    # 安全 message 不含 upstream 原文/堆栈
    assert "candidate list" not in err.message
    assert "Traceback" not in err.message


def test_auth_forbidden_rate_limit_mapping():
    # 401 JSON → AUTH_REQUIRED（不重试，auth_expired=True）
    body = _body(code=15001, data=None, reason="SQL_UNAUTHENTICATED", retryable=False, request_id="req-401")
    err, captured = _expect_error(lambda request: httpx.Response(401, json=body))
    assert err.reason == "TEXT2SQL_AUTH_REQUIRED"
    assert err.retryable is False and err.auth_expired is True
    assert err.upstream_reason == "SQL_UNAUTHENTICATED"
    assert err.request_id == "req-401" and len(captured) == 1  # 不自动重试

    # 401 非 JSON（网关/HTML）也按状态映射
    err, _ = _expect_error(
        lambda request: httpx.Response(401, text="<html>unauthorized</html>", headers={"content-type": "text/html"})
    )
    assert err.reason == "TEXT2SQL_AUTH_REQUIRED" and err.retryable is False

    # 403
    body = _body(code=15003, data=None, reason="SQL_FORBIDDEN_ROLE", retryable=False)
    err, _ = _expect_error(lambda request: httpx.Response(403, json=body))
    assert err.reason == "TEXT2SQL_FORBIDDEN_ROLE" and err.retryable is False
    assert err.auth_expired is None

    # 429 + Retry-After
    body = _body(code=15029, data=None, reason="SQL_RATE_LIMITED", retryable=True, request_id="req-429")
    err, captured = _expect_error(
        lambda request: httpx.Response(429, json=body, headers={"Retry-After": "60"})
    )
    assert err.reason == "TEXT2SQL_RATE_LIMITED"
    assert err.retryable is True and err.retry_after == 60
    assert err.upstream_reason == "SQL_RATE_LIMITED"
    assert len(captured) == 1

    # 429 无 Retry-After → 默认 60
    err, _ = _expect_error(lambda request: httpx.Response(429, json=body))
    assert err.retry_after == 60

    # 503 SQL_UNAVAILABLE → UPSTREAM_UNAVAILABLE（retryable）
    body = _body(code=15000, data=None, reason="SQL_UNAVAILABLE", retryable=True)
    err, _ = _expect_error(lambda request: httpx.Response(503, json=body))
    assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE" and err.retryable is True
    assert err.upstream_reason == "SQL_UNAVAILABLE"


def test_code_15000_or_200_without_clean_success_is_not_success():
    # HTTP 200 但 code!=0（15000 同时有执行失败/不可用）→ 不能当成功
    body = _body(code=15000, data=None, reason="SQL_EXECUTION_ERROR", retryable=False)
    err, _ = _expect_error(lambda request: httpx.Response(200, json=body))
    assert err.reason == "SQL_EXECUTION_ERROR" and err.retryable is False

    # HTTP 200 code!=0 且无 reason → 不猜 SQL reason
    body = _body(code=15000, data=None, reason=None, message="opaque")
    err, _ = _expect_error(lambda request: httpx.Response(200, json=body))
    assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE"

    # HTTP 200 code=0 但 data 缺失/非对象 → UPSTREAM_UNAVAILABLE（非成功）
    for bad_data in (None, [], "oops", 3):
        body = _body(code=0, data=bad_data)
        err, _ = _expect_error(lambda request, d=bad_data: httpx.Response(200, json=_body(code=0, data=d)))
        assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE", bad_data

    # HTTP 2xx 但非 JSON
    err, _ = _expect_error(
        lambda request: httpx.Response(200, text="<html>ok</html>", headers={"content-type": "text/html"})
    )
    assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE" and err.retryable is False

    # 400 / 500 非 JSON
    err, _ = _expect_error(lambda request: httpx.Response(400, text="bad request"))
    assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE" and err.retryable is False
    err, _ = _expect_error(lambda request: httpx.Response(500, text="oops"))
    assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE" and err.retryable is True

    # 未知非 SQL reason → 不猜，UNPUBLISHED
    body = _body(code=12345, data=None, reason="SOME_INTERNAL_REASON", retryable=False)
    err, _ = _expect_error(lambda request: httpx.Response(400, json=body))
    assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE"
    assert err.upstream_reason == "SOME_INTERNAL_REASON"


@pytest.mark.parametrize(
    "overrides",
    [
        {"datasetVersion": "sentinelops_data_v1.1"},
        {"datasetVersion": "sentinelops_data_v1"},
        {"datasetVersion": None},
        {"datasetVersion": ""},
        {"dataAsOf": "2026-06-30"},
        {"dataAsOf": None},
    ],
)
def test_version_gate_fails_closed_before_structure(overrides):
    data = valid_data(**overrides)
    body = _body(data=data)
    err, captured = _expect_error(lambda request: httpx.Response(200, json=body))
    assert err.reason == "TEXT2SQL_DATASET_MISMATCH"
    assert err.retryable is False
    assert len(captured) == 1
    details = err.details
    assert details["expected_dataset_version"] == "sentinelops_data_v2"
    assert details["expected_data_as_of"] == "2026-09-30"
    assert details["catalog_digest"] == CATALOG.digest
    # 不把内部版本细节泄露给用户 message
    assert "sentinelops_data_v1" not in err.message
    assert "2026-06-30" not in err.message
    # 版本不符时即便结构有问题也先报版本不一致（不展示结果）
    assert "expected_dataset_version" in details


def test_version_gate_direct_helper():
    data = valid_data()
    res = validate_upstream_data(data, catalog=CATALOG, limit=100, sent_request_id="req-a")
    assert res.row_count == 1 and res.request_id == "req-a"
    with pytest.raises(Text2SQLExecutionError) as excinfo:
        validate_upstream_data(valid_data(datasetVersion="sentinelops_data_v1.1"), catalog=CATALOG, limit=100)
    assert excinfo.value.reason == "TEXT2SQL_DATASET_MISMATCH"
    with pytest.raises(Text2SQLExecutionError) as excinfo:
        validate_upstream_data(["not", "a", "dict"], catalog=CATALOG, limit=100)
    assert excinfo.value.reason == "TEXT2SQL_RESULT_INVALID"


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda d: d.update(rows=[[1], [2]], rowCount=1), "rowCount"),
        (lambda d: d.update(columns=[{"name": "a", "type": "BIGINT"}, {"name": "b", "type": "BIGINT"}], rows=[[1]], rowCount=1), "rows[0]"),
        (lambda d: d.update(rows=[[3]] * 101, rowCount=101), "limit"),
        (lambda d: d.update(truncated="yes"), "truncated"),
        (lambda d: d.update(executionMs=-1), "executionMs"),
        (lambda d: d.update(executionMs="12"), "executionMs"),
        (lambda d: d.update(columns=[]), "columns"),
        (lambda d: d.update(columns=[{"name": "x", "type": "GEOMETRY"}]), "type"),
        (lambda d: d.update(columns=[{"name": "", "type": "BIGINT"}]), "name"),
        (lambda d: d.update(queryId="not-a-query-id"), "queryId"),
        (lambda d: d.update(queryId=None), "queryId"),
        (lambda d: d.update(normalizedSql=""), "normalizedSql"),
        (lambda d: d.update(rows=[[None]], rowCount=1), None),  # NULL 合法，不报错
        (lambda d: d.update(columns=[{"name": "x", "type": "VARCHAR"}], rows=[[123]], rowCount=1), "family"),
        (lambda d: d.update(columns=[{"name": "x", "type": "DECIMAL"}], rows=[["12.3"]], rowCount=1), "family"),
        (lambda d: d.update(columns=[{"name": "x", "type": "DATE"}], rows=[[20260101]], rowCount=1), "family"),
        (lambda d: d.update(rows=[[{"nested": 1}]], rowCount=1), "scalar"),
    ],
)
def test_structure_and_type_family_validation(mutate, needle):
    data = valid_data()
    mutate(data)
    body = _body(data=data)
    if needle is None:
        result, _ = _run(lambda request: httpx.Response(200, json=body))
        assert not isinstance(result, Text2SQLExecutionError)
        assert result.rows == [[None]]
        return
    err, _ = _expect_error(lambda request: httpx.Response(200, json=body))
    assert err.reason == "TEXT2SQL_RESULT_INVALID"
    assert err.retryable is True  # 平台错误可在外层重试（内层不重试）
    assert err.details.get("stage") == "upstream"
    violations = " ".join(err.details.get("violations", []))
    assert needle in violations, (needle, violations)
    assert "Traceback" not in err.message


def test_network_errors_and_timeouts_are_upstream_unavailable():
    def raise_connect(request: httpx.Request):
        raise httpx.ConnectError("connection refused", request=request)

    err, captured = _expect_error(raise_connect)
    assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE"
    assert err.retryable is True
    assert err.details.get("kind") == "network"
    assert len(captured) == 1  # 请求已交给 transport，但连接失败（未得到响应）

    def raise_timeout(request: httpx.Request):
        raise httpx.ReadTimeout("timed out", request=request)

    err, _ = _expect_error(raise_timeout)
    assert err.reason == "TEXT2SQL_UPSTREAM_UNAVAILABLE"
    assert err.retryable is True
    assert err.details.get("kind") == "timeout"


def test_explicit_token_required_no_network_on_empty_token():
    called: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request)
        return httpx.Response(200, json=_body(data=valid_data()))

    for bad_token in ("", "   ", None, 123):
        with pytest.raises(Text2SQLExecutionError) as excinfo:
            sql_query(
                token=bad_token,  # type: ignore[arg-type]
                sql=GOOD_SQL,
                limit=100,
                request_id=REQUEST_ID,
                transport=httpx.MockTransport(handler),
                base_url=BASE_URL,
                catalog=CATALOG,
            )
        exc = excinfo.value
        assert exc.reason == "TEXT2SQL_AUTH_REQUIRED"
        assert exc.retryable is False
        assert exc.auth_expired is False
    assert called == [], "空 token 不得请求项目一（也不得走服务账号/静态 token）"


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"request_id": "bad id!"}, "TEXT2SQL_INVALID_REQUEST"),
        ({"request_id": ""}, "TEXT2SQL_INVALID_REQUEST"),
        ({"request_id": "x" * 65}, "TEXT2SQL_INVALID_REQUEST"),
        ({"sql": ""}, "TEXT2SQL_INVALID_REQUEST"),
        ({"limit": 0}, "TEXT2SQL_INVALID_REQUEST"),
        ({"limit": 201}, "TEXT2SQL_INVALID_REQUEST"),
        ({"limit": True}, "TEXT2SQL_INVALID_REQUEST"),
        ({"limit": "100"}, "TEXT2SQL_INVALID_REQUEST"),
    ],
)
def test_request_validation_happens_before_network(overrides, expected):
    called: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request)
        return httpx.Response(200, json=_body(data=valid_data()))

    result, _captured = _run(handler, **overrides)
    assert isinstance(result, Text2SQLExecutionError)
    assert result.reason == expected
    assert called == []


def test_make_request_id_is_valid_and_derived_from_trace():
    rid = make_request_id("abcdef12", 2)
    assert rid == "t2s-abcdef12-a2"
    assert REQUEST_ID_PATTERN.fullmatch(rid)
    assert len(rid) <= 64
    # 非法字符被清洗，仍合法
    rid2 = make_request_id("zz-!@#12_xx", 1)
    assert REQUEST_ID_PATTERN.fullmatch(rid2)
    assert rid2.startswith("t2s-")
    # 默认/空 trace 仍合法
    assert REQUEST_ID_PATTERN.fullmatch(make_request_id("", 3))


def test_token_never_logged(caplog):
    body = _body(code=15001, data=None, reason="SQL_UNAUTHENTICATED", retryable=False)

    caplog.set_level(logging.DEBUG)
    err, _ = _expect_error(lambda request: httpx.Response(401, json=body))
    assert err.reason == "TEXT2SQL_AUTH_REQUIRED"
    assert TOKEN not in caplog.text

    ok_body = _body(data=valid_data())
    result, _ = _run(lambda request: httpx.Response(200, json=ok_body))
    assert not isinstance(result, Text2SQLExecutionError)
    assert TOKEN not in caplog.text
    assert TOKEN not in str(result)
    assert TOKEN not in repr(result)
