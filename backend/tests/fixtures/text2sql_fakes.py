"""Text2SQL 单测公共 fake（不触网、不读 SQLite、不调真实模型）。"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from types import SimpleNamespace
from typing import Any

V2_DATASET_VERSION = "sentinelops_data_v2"
V2_DATA_AS_OF = "2026-09-30"
DEFAULT_QUERY_ID = "t2s-20261221-abcdef123456"

GOOD_SQL = "SELECT COUNT(*) AS cnt FROM sales_order"
GOOD_SQL_ALT = "SELECT COUNT(*) AS order_count FROM sales_order"
BAD_SQL_SYNTAX = "SELEC COUNT(*) AS cnt FROM sales_order"
BAD_SQL_STAR = "SELECT * FROM sales_order"
BAD_SQL_COLUMN = "SELECT password_hash AS x FROM user_account"
BAD_SQL_FUNCTION = "SELECT SLEEP(1) AS x FROM sales_order"


def llm_response(
    text: str,
    *,
    model: str = "fake-model",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    latency_ms: int = 7,
) -> SimpleNamespace:
    """与 ``app.llm.client.LlmResponse`` 字段兼容的 fake 响应。"""

    return SimpleNamespace(
        text=text,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
        degraded_retry=False,
        tool_calls=(),
    )


def sql_decision(sql: str = GOOD_SQL, explanation: str = "按白名单口径统计。") -> dict[str, Any]:
    return {
        "mode": "sql",
        "sql": sql,
        "explanation": explanation,
        "message": "",
        "missing": [],
        "refusal_code": None,
    }


def clarify_decision(
    message: str = "请明确要查询的时间范围。", missing: list[str] | None = None
) -> dict[str, Any]:
    return {
        "mode": "clarify",
        "sql": None,
        "explanation": "",
        "message": message,
        "missing": missing if missing is not None else ["time_range"],
        "refusal_code": None,
    }


def refuse_decision(
    message: str = "该字段属于敏感信息，不能导出。", refusal_code: str = "SENSITIVE"
) -> dict[str, Any]:
    return {
        "mode": "refuse",
        "sql": None,
        "explanation": "",
        "message": message,
        "missing": [],
        "refusal_code": refusal_code,
    }


def _as_model_output(item: Any) -> Any:
    if isinstance(item, (dict, list)):
        return llm_response(json.dumps(item, ensure_ascii=False))
    return item


def model_script(script: Iterable[Any]) -> Callable[..., Any]:
    """按脚本返回模型输出；记录每次 messages。

    脚本项可为：dict/list（自动 JSON 序列化）、str（原样文本）、
    Exception（抛出）、callable(messages) -> 上述任意、LlmResponse-like 对象。
    """

    items = list(script)
    calls: list[list[dict[str, str]]] = []

    def model_fn(messages, tools=None, tool_choice=None):
        del tools, tool_choice
        calls.append(messages)
        if not items:
            raise AssertionError("model_fn 调用次数超过脚本（疑似隐式重试/超出 attempts）")
        item = items.pop(0)
        if callable(item) and not isinstance(item, BaseException):
            item = item(messages)
        if isinstance(item, BaseException):
            raise item
        return _as_model_output(item)

    model_fn.calls = calls  # type: ignore[attr-defined]
    model_fn.remaining = items  # type: ignore[attr-defined]
    return model_fn


def executor_script(script: Iterable[Any]) -> Callable[..., Any]:
    """按脚本返回项目一 data dict 或抛异常；记录每次 (sql, limit, request_id)。"""

    items = list(script)
    calls: list[dict[str, Any]] = []

    def sql_executor(sql, limit, request_id):
        calls.append({"sql": sql, "limit": limit, "request_id": request_id})
        if not items:
            raise AssertionError("sql_executor 调用次数超过脚本（疑似不应重试的错误被重试）")
        item = items.pop(0)
        if callable(item) and not isinstance(item, BaseException):
            item = item(sql=sql, limit=limit, request_id=request_id)
        if isinstance(item, BaseException):
            raise item
        return item

    sql_executor.calls = calls  # type: ignore[attr-defined]
    sql_executor.remaining = items  # type: ignore[attr-defined]
    return sql_executor


def valid_data(
    *,
    sql: str | None = None,
    columns: list[dict[str, str]] | None = None,
    rows: list[list[Any]] | None = None,
    truncated: bool = False,
    query_id: str = DEFAULT_QUERY_ID,
    execution_ms: int = 12,
    **overrides: Any,
) -> dict[str, Any]:
    """构造一份合法项目一 data（默认单行 BIGINT count=3）。"""

    cols = columns if columns is not None else [{"name": "cnt", "type": "BIGINT"}]
    row_values = rows if rows is not None else [[3]]
    data: dict[str, Any] = {
        "queryId": query_id,
        "columns": cols,
        "rows": row_values,
        "rowCount": len(row_values),
        "truncated": truncated,
        "executionMs": execution_ms,
        "datasetVersion": V2_DATASET_VERSION,
        "dataAsOf": V2_DATA_AS_OF,
        "normalizedSql": (sql or GOOD_SQL) + " LIMIT 101",
    }
    data.update(overrides)
    return data


def envelope(
    data: Any = None,
    *,
    code: int = 0,
    message: str = "success",
    request_id: str = "t2s-test-a1",
    retryable: bool = False,
    reason: str | None = None,
    http_status: int = 200,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """项目一扁平 Result 响应体（成功/失败同壳）。"""

    return {
        "code": code,
        "message": message,
        "requestId": request_id,
        "snapshotId": None,
        "data": data,
        "costMs": 5,
        "metricVersion": None,
        "traceId": trace_id,
        "retryable": retryable,
        "reason": reason,
        "_http_status": http_status,
    }


class FakeClock:
    """可控单调整时钟（替代 service.time.monotonic/perf_counter）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def monotonic(self) -> float:
        return self.t

    def perf_counter(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds
