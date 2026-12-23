"""Text2SQL 核心单轮编排（S2）：唯一入口 ``run_text2sql``。

流程（规划 §3.3 / §3.6 / §3.7）：

    quota/token/deadline/cancel 门 → v2 catalog → 确定性 schema linking → 固定 prompt
    → 单次模型调用（每次名义 attempt 至多 1 个底层请求）
    → 解析 JSON（mode=sql|clarify|refuse）→ clarify/refuse 立即返回
    → sqlglot 预检 → 项目一 sql-query（或注入 sql_executor）
    → 可改写 SQL_* 错误最多再修 2 次（总 3 次名义尝试 / 总 LLM 调用 ≤3）
    → answered（保留完整 columns/rows；0 行合法）/ failed（安全 error）。

冻结入口::

    run_text2sql(*, question: str, limit: int = 100, token: str,
                 model_fn: Callable | None = None,
                 sql_executor: Callable | None = None,
                 cancel_probe: Callable | None = None,
                 deadline_seconds: float | None = None) -> Text2SQLResult

- 同步（不是 async）。业务失败不抛异常，统一 ``Text2SQLResult.status="failed"`` +
  ``error={code,message,retryable,...}``；成功业务态为 answered / clarify / refused。
- ``token`` 为当前 OPS 用户项目一**裸 token**（必传关键字）；空 token 直接
  ``TEXT2SQL_AUTH_REQUIRED``，不调模型、不请求网络、不 fallback。
- ``model_fn(messages, tools=None, tool_choice=None)`` 返回 LlmResponse 或带
  ``.text/.model/.prompt_tokens/.completion_tokens/.latency_ms`` 的类似对象（也接受
  str 或 mapping）。省略时用 ``app.llm.client.chat_once``（single-shot：无隐式
  重试/不换模型，每次调用恰好 1 个底层 HTTP 请求；带
  ``timeout=min(30s, 剩余 deadline)``）。
- ``sql_executor(sql, limit, request_id) -> dict``：返回与项目一 ``data`` 同构的
  扁平 dict；或抛 ``Text2SQLExecutionError(reason, retryable, http_status, ...)``。
  省略时用 ``app.text2sql.project_one.sql_query``。无论哪种来源，service 都做同一个
  v2 版本门（``datasetVersion``/``dataAsOf``）与结构/类型族/计数校验；版本不一致
  → ``TEXT2SQL_DATASET_MISMATCH``，不重试、不展示。
- ``cancel_probe() -> bool``：在每次模型/项目一调用前后检查；取消返回 failed +
  ``TEXT2SQL_CANCELLED``。deadline 到 → failed + ``TEXT2SQL_TIMEOUT``（可重试）。
  阻塞中的单次调用不承诺强杀，但返回后不会再开新步骤。
- ``deadline_seconds`` 省略时用 ``settings.text2sql_deadline_seconds``（缺省 25.0）；
  ``max_attempts`` 用 ``settings.text2sql_max_attempts``（缺省 3，硬上限 3）。

可改写（喂回模型重写）集合：``SQL_PARSE_ERROR / SQL_EMPTY / SQL_TOO_LONG /
SQL_NOT_SINGLE_SELECT / SQL_FEATURE_NOT_ALLOWED / SQL_TABLE_NOT_ALLOWED /
SQL_COLUMN_NOT_ALLOWED / SQL_FUNCTION_NOT_ALLOWED / SQL_SELECT_STAR_NOT_ALLOWED /
SQL_LIMIT_INVALID / SQL_DUPLICATE_COLUMN`` 以及等价的预检失败。**不重试**：
401/403、限流、不可用、执行异常、``SQL_TIMEOUT``/``SQL_COST_REJECTED``、版本不一致、
结果结构非法、模型不可用、deadline/cancel（按 lead 2026-12-21 指示，超时/成本不在
内层自动重写；规划 §3.6 曾允许有 deadline 余量时重写，本实现取更保守口径）。

结果：``Text2SQLResult``（冻结字段见 models.py/README）。``usage`` 汇总每次 LLM
``prompt_tokens/completion_tokens/llm_ms/llm_http_calls`` 与上游 ``tool_ms/sql_calls``；
``attempts`` 保留每次名义尝试（含失败轮）；``request_ids`` 为每次上游尝试的
``requestId``；``linking``/``trace`` 携带可复算 trace。0 行是合法 answered。
"""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.config import settings
from app.text2sql.catalog import Catalog, CatalogError, load_catalog
from app.text2sql.models import (
    MISSING_VALUES,
    REFUSAL_CODES,
    Text2SQLError,
    Text2SQLExecutionError,
    Text2SQLResult,
    Text2SQLUsage,
    UpstreamResult,
)
from app.text2sql.precheck import (
    REWRITABLE_SQL_REASONS,
    precheck_sql,
    safe_feedback,
)
from app.text2sql.project_one import (
    AUTH_REQUIRED_MESSAGE,
    DEFAULT_RATE_LIMIT_RETRY_AFTER,
    FORBIDDEN_ROLE_MESSAGE,
    MISMATCH_MESSAGE,
    RATE_LIMITED_MESSAGE,
    RESULT_INVALID_MESSAGE,
    UNAVAILABLE_MESSAGE,
    make_request_id,
    sql_query,
    validate_upstream_data,
)
from app.text2sql.prompts import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    PROMPT_VERSION,
    RepairContext,
    build_messages,
)
from app.text2sql.schema_linker import LinkResult, link_question

MAX_CORE_ATTEMPTS = 3
QUESTION_MAX_CHARS = 800
LIMIT_MIN, LIMIT_MAX = 1, 200
LLM_TIMEOUT_CAP_SECONDS = 30.0
UPSTREAM_TIMEOUT_CAP_SECONDS = 15.0
DEFAULT_DEADLINE_SECONDS = 25.0
DEFAULT_MAX_ATTEMPTS = 3

# 安全中文消息（可直接给用户/主模型；不含 token、堆栈、内部表/版本细节）
LLM_NOT_CONFIGURED_MESSAGE = "模型服务未配置，无法生成查询。"
LLM_CALL_FAILED_MESSAGE = "模型调用失败，请稍后重试。"
OUTPUT_INVALID_MESSAGE = "查询生成失败：模型输出不符合约定格式，请重试或换一种问法。"
SQL_REJECTED_MESSAGE = "生成的 SQL 未通过校验或执行失败，请调整问题范围后重试。"
TIMEOUT_MESSAGE = "查询超时，请稍后重试或收窄问题范围。"
CANCELLED_MESSAGE = "查询已取消。"
CATALOG_UNAVAILABLE_MESSAGE = "数据目录不可用或校验失败，暂时无法生成查询；请联系管理员。"
INVALID_REQUEST_MESSAGE = "数据查询请求参数不合法。"
INTERNAL_ERROR_MESSAGE = "查询生成失败，请稍后重试。"


# ---------------------------------------------------------------------------
# 内部结构
# ---------------------------------------------------------------------------
class _ModelEntryUnavailable(Exception):
    """默认模型入口（app.llm.client.chat_once）不可导入/未就绪。"""


@dataclass
class _RunContext:
    question: str
    limit: int
    trace_id: str
    catalog: Catalog | None
    linking: LinkResult | None
    attempts: list[dict[str, Any]]
    usage: Text2SQLUsage
    request_ids: list[str]
    start_perf: float
    deadline_at: float
    cancel_probe: Callable[[], Any] | None
    model_fn: Callable[..., Any] | None
    sql_executor: Callable[..., Any] | None
    token: str
    model: str | None = None
    temperature: float | None = None


@dataclass(frozen=True)
class _Decision:
    mode: str
    sql: str | None = None
    explanation: str = ""
    message: str = ""
    missing: list[str] = field(default_factory=list)
    refusal_code: str | None = None


class _OutputFormatError(Exception):
    """模型 JSON 不符合输出协议（可反馈重问，安全文案）。"""


class _ModelCallBad(Exception):
    """模型返回值对象无法读取文本（按模型调用失败处理）。"""


@dataclass(frozen=True)
class _ExecFailure:
    final_code: str
    feedback: str
    retryable: bool = False
    repairable: bool = False
    raw_reason: str | None = None
    upstream_reason: str | None = None
    retry_after: int | None = None
    auth_expired: bool | None = None
    details: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 设置读取（lead 可能尚未落盘字段时用默认值，不写 config.py）
# ---------------------------------------------------------------------------
def _read_setting(name: str, default: Any) -> Any:
    return getattr(settings, name, default)


def _effective_max_attempts() -> int:
    raw = _read_setting("text2sql_max_attempts", DEFAULT_MAX_ATTEMPTS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_MAX_ATTEMPTS
    return max(1, min(MAX_CORE_ATTEMPTS, value))


def _effective_deadline(deadline_seconds: float | None) -> float:
    if deadline_seconds is None:
        raw = _read_setting("text2sql_deadline_seconds", DEFAULT_DEADLINE_SECONDS)
    else:
        raw = deadline_seconds
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("deadline_seconds is NaN")
    return max(0.0, value)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return int(value)
    return 0


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _elapsed_perf(start_perf: float) -> int:
    return max(0, round((time.perf_counter() - start_perf) * 1000))


def _interrupt(ctx: _RunContext) -> Text2SQLError | None:
    """取消/截止检查：返回应终止的错误（cancel 优先于 deadline）。"""

    if ctx.cancel_probe is not None:
        try:
            if ctx.cancel_probe():
                return Text2SQLError(
                    code="TEXT2SQL_CANCELLED",
                    message=CANCELLED_MESSAGE,
                    retryable=False,
                    stage="cancel",
                )
        except Exception:  # noqa: BLE001, S110 - 探测失败不阻断（不把取消误当成功绕过）
            pass
    if time.monotonic() >= ctx.deadline_at:
        return Text2SQLError(
            code="TEXT2SQL_TIMEOUT",
            message=TIMEOUT_MESSAGE,
            retryable=True,
            stage="deadline",
        )
    return None


def _remaining(ctx: _RunContext) -> float:
    return ctx.deadline_at - time.monotonic()


# ---------------------------------------------------------------------------
# 模型输出协议解析（canonical: mode/sql/explanation/message/missing/refusal_code；
# 兼容别名 action、reason）
# ---------------------------------------------------------------------------
def _parse_decision(text: str) -> _Decision:
    if not isinstance(text, str) or not text.strip():
        raise _OutputFormatError(
            "模型没有返回内容（可能输出预算耗尽）；请直接输出一个最终 JSON 对象，"
            "不要输出推理过程、代码围栏或额外文字。"
        )
    stripped = text.strip()
    try:
        obj = json.loads(stripped)
    except (json.JSONDecodeError, ValueError, TypeError):
        raise _OutputFormatError(
            "输出不是合法 JSON；必须只输出一个 JSON 对象，不要 markdown 代码围栏或前后解释文字。"
        ) from None
    if not isinstance(obj, dict):
        raise _OutputFormatError("输出 JSON 顶层必须是对象（不能是数组/字符串/数字）。")

    mode_raw = obj.get("mode", obj.get("action"))
    if not isinstance(mode_raw, str) or mode_raw.strip().lower() not in {"sql", "clarify", "refuse"}:
        raise _OutputFormatError("mode 必须是 sql / clarify / refuse 之一。")
    mode = mode_raw.strip().lower()

    sql_raw = obj.get("sql")
    if sql_raw is not None and not isinstance(sql_raw, str):
        raise _OutputFormatError("sql 必须是字符串或 null。")
    sql = sql_raw.strip() if isinstance(sql_raw, str) else None
    if sql == "":
        sql = None

    explanation_raw = obj.get("explanation", "")
    if explanation_raw is None:
        explanation_raw = ""
    if not isinstance(explanation_raw, str):
        raise _OutputFormatError("explanation 必须是字符串。")
    explanation = explanation_raw.strip()

    message_raw = obj.get("message", "")
    if message_raw is None:
        message_raw = ""
    if not isinstance(message_raw, str):
        raise _OutputFormatError("message 必须是字符串。")
    message = message_raw.strip()

    missing_raw = obj.get("missing", [])
    if missing_raw is None:
        missing_raw = []
    if not isinstance(missing_raw, list):
        raise _OutputFormatError("missing 必须是数组。")
    missing: list[str] = []
    for item in missing_raw:
        if isinstance(item, str) and item.strip().lower() in MISSING_VALUES:
            val = item.strip().lower()
            if val not in missing:
                missing.append(val)

    refusal_raw = obj.get("refusal_code")
    if refusal_raw is None and mode == "refuse":
        refusal_raw = obj.get("reason")
    refusal_code: str | None = None
    if refusal_raw is not None and refusal_raw != "":
        if not isinstance(refusal_raw, str):
            raise _OutputFormatError("refusal_code 必须是字符串枚举值或 null。")
        normalized_refusal = refusal_raw.strip().upper()
        if normalized_refusal not in REFUSAL_CODES:
            raise _OutputFormatError(
                "refusal_code 必须是 WRITE/SENSITIVE/OUT_OF_SCHEMA/OUT_OF_WINDOW/UNSUPPORTED/OTHER 之一。"
            )
        refusal_code = normalized_refusal

    if mode == "sql":
        if not sql:
            raise _OutputFormatError("mode=sql 时必须提供非空 sql（一条 SELECT）。")
        return _Decision(mode="sql", sql=sql, explanation=explanation, message="")
    if mode == "clarify":
        if sql:
            raise _OutputFormatError("mode=clarify 时 sql 必须为 null 或空字符串，不要生成 SQL。")
        if not message:
            raise _OutputFormatError("mode=clarify 时必须提供非空 message（向用户提出的澄清问题）。")
        return _Decision(
            mode="clarify",
            sql=None,
            explanation=explanation,
            message=message,
            missing=missing or ["other"],
        )
    # refuse
    if sql:
        raise _OutputFormatError("mode=refuse 时 sql 必须为 null 或空字符串，不要生成 SQL。")
    if not message:
        raise _OutputFormatError("mode=refuse 时必须提供非空 message（简明拒绝原因）。")
    return _Decision(
        mode="refuse",
        sql=None,
        explanation=explanation,
        message=message,
        missing=[],
        refusal_code=refusal_code or "OTHER",
    )


# ---------------------------------------------------------------------------
# 模型调用辅助
# ---------------------------------------------------------------------------
def _llm_exception_types() -> tuple[type[BaseException], ...]:
    try:
        from app.llm import client as llm_client

        unavailable = getattr(llm_client, "LlmUnavailable", None)
        call_error = getattr(llm_client, "LlmCallError", None)
        return tuple(t for t in (unavailable, call_error) if isinstance(t, type))
    except Exception:  # noqa: BLE001
        return ()


def _classify_model_exception(exc: BaseException) -> tuple[str, str, bool, bool]:
    """返回 (error_code, safe_message, retryable, counts_as_llm_call)。"""

    if isinstance(exc, _ModelEntryUnavailable):
        return "TEXT2SQL_LLM_UNAVAILABLE", LLM_NOT_CONFIGURED_MESSAGE, False, False
    llm_types = _llm_exception_types()
    unavailable_cls = llm_types[0] if len(llm_types) > 0 else None
    call_error_cls = llm_types[1] if len(llm_types) > 1 else None
    if unavailable_cls is not None and isinstance(exc, unavailable_cls):
        return "TEXT2SQL_LLM_UNAVAILABLE", LLM_NOT_CONFIGURED_MESSAGE, False, False
    if call_error_cls is not None and isinstance(exc, call_error_cls):
        return "TEXT2SQL_LLM_UNAVAILABLE", LLM_CALL_FAILED_MESSAGE, True, True
    # 注入的 model_fn 抛其它异常：按模型调用失败处理（不外泄异常文本）
    return "TEXT2SQL_LLM_UNAVAILABLE", LLM_CALL_FAILED_MESSAGE, True, True


def _read_llm_response(resp: Any, measured_ms: int) -> tuple[str, str | None, int, int, int]:
    """从 LlmResponse（或类似对象/str/mapping）读取文本与用量。"""

    if resp is None:
        raise _ModelCallBad()
    if isinstance(resp, str):
        return resp, None, 0, 0, measured_ms
    text = _get_field(resp, "text", None)
    if not isinstance(text, str):
        text = _get_field(resp, "content", None)
    if not isinstance(text, str):
        raise _ModelCallBad()
    model = _get_field(resp, "model", None)
    model = model.strip() if isinstance(model, str) and model.strip() else None
    prompt_tokens = _nonneg_int(_get_field(resp, "prompt_tokens", 0))
    completion_tokens = _nonneg_int(_get_field(resp, "completion_tokens", 0))
    latency_raw = _get_field(resp, "latency_ms", None)
    latency_ms = _nonneg_int(latency_raw) if latency_raw is not None else measured_ms
    return text, model, prompt_tokens, completion_tokens, latency_ms


def _default_model_fn_factory(
    ctx: _RunContext, *, effective_temperature: float | None, max_tokens: int
) -> Callable[..., Any]:
    def _default_model_fn(messages: list[dict[str, str]], tools: Any = None, tool_choice: Any = None) -> Any:
        del tools, tool_choice
        try:
            from app.llm.client import chat_once
        except Exception as exc:
            raise _ModelEntryUnavailable() from exc
        remaining = _remaining(ctx)
        timeout = max(0.05, min(LLM_TIMEOUT_CAP_SECONDS, remaining))
        return chat_once(
            messages,
            feature="text2sql",
            temperature=effective_temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        )

    return _default_model_fn


# ---------------------------------------------------------------------------
# 执行错误分类（项目一 / 注入 sql_executor）
# ---------------------------------------------------------------------------
def _classify_execution_error(exc: Text2SQLExecutionError) -> _ExecFailure:
    raw = exc.reason if isinstance(exc.reason, str) else ""
    details = dict(exc.details or {})
    details.setdefault("stage", "upstream")
    if exc.http_status is not None:
        details.setdefault("http_status", exc.http_status)
    upstream_raw = exc.upstream_reason or (raw if raw.startswith("SQL_") else None)

    if raw in REWRITABLE_SQL_REASONS:
        return _ExecFailure(
            final_code="TEXT2SQL_SQL_REJECTED",
            feedback=safe_feedback(raw),
            retryable=False,
            repairable=True,
            raw_reason=raw,
            upstream_reason=raw,
            details=details,
        )
    if raw in {"SQL_TIMEOUT", "SQL_COST_REJECTED", "SQL_EXECUTION_ERROR"}:
        # 不内层自动重写（SQL_TIMEOUT/SQL_COST_REJECTED 由项目一标 retryable=true，
        # 但本实现不在同一请求内继续烧时间/成本）；SQL_EXECUTION_ERROR 一律不重试。
        return _ExecFailure(
            final_code="TEXT2SQL_SQL_REJECTED",
            feedback=safe_feedback(raw),
            retryable=bool(exc.retryable) if raw != "SQL_EXECUTION_ERROR" else False,
            repairable=False,
            raw_reason=raw,
            upstream_reason=raw,
            details=details,
        )
    if raw in {"SQL_RATE_LIMITED", "TEXT2SQL_RATE_LIMITED"}:
        return _ExecFailure(
            final_code="TEXT2SQL_RATE_LIMITED",
            feedback=RATE_LIMITED_MESSAGE,
            retryable=True,
            raw_reason=raw,
            upstream_reason=upstream_raw,
            retry_after=exc.retry_after
            if exc.retry_after is not None
            else DEFAULT_RATE_LIMIT_RETRY_AFTER,
            details=details,
        )
    if raw in {"SQL_UNAUTHENTICATED", "TEXT2SQL_AUTH_REQUIRED"}:
        return _ExecFailure(
            final_code="TEXT2SQL_AUTH_REQUIRED",
            feedback=AUTH_REQUIRED_MESSAGE,
            retryable=False,
            raw_reason=raw,
            upstream_reason=upstream_raw,
            auth_expired=True,
            details=details,
        )
    if raw in {"SQL_FORBIDDEN_ROLE", "TEXT2SQL_FORBIDDEN_ROLE"}:
        return _ExecFailure(
            final_code="TEXT2SQL_FORBIDDEN_ROLE",
            feedback=FORBIDDEN_ROLE_MESSAGE,
            retryable=False,
            raw_reason=raw,
            upstream_reason=upstream_raw,
            details=details,
        )
    if raw in {"SQL_UNAVAILABLE", "TEXT2SQL_UPSTREAM_UNAVAILABLE"}:
        return _ExecFailure(
            final_code="TEXT2SQL_UPSTREAM_UNAVAILABLE",
            feedback=UNAVAILABLE_MESSAGE,
            retryable=True,
            raw_reason=raw,
            upstream_reason=upstream_raw,
            details=details,
        )
    if raw == "TEXT2SQL_DATASET_MISMATCH":
        return _ExecFailure(
            final_code="TEXT2SQL_DATASET_MISMATCH",
            feedback=MISMATCH_MESSAGE,
            retryable=False,
            raw_reason=raw,
            upstream_reason=upstream_raw,
            details=details,
        )
    if raw == "TEXT2SQL_RESULT_INVALID":
        return _ExecFailure(
            final_code="TEXT2SQL_RESULT_INVALID",
            feedback=RESULT_INVALID_MESSAGE,
            retryable=True,
            raw_reason=raw,
            upstream_reason=upstream_raw,
            details=details,
        )
    if raw.startswith("TEXT2SQL_"):
        return _ExecFailure(
            final_code=raw,
            feedback=exc.message or INTERNAL_ERROR_MESSAGE,
            retryable=bool(exc.retryable),
            raw_reason=raw,
            upstream_reason=upstream_raw,
            retry_after=exc.retry_after,
            auth_expired=exc.auth_expired,
            details=details,
        )
    if raw.startswith("SQL_"):
        # 其它项目一 SQL_* 校验错误：不内层重写（不在可改写集合），保留原始 reason
        return _ExecFailure(
            final_code="TEXT2SQL_SQL_REJECTED",
            feedback=safe_feedback(raw),
            retryable=bool(exc.retryable),
            repairable=False,
            raw_reason=raw,
            upstream_reason=raw,
            details=details,
        )
    # 未知错误：不猜 SQL reason，按上游不可用处理
    return _ExecFailure(
        final_code="TEXT2SQL_UPSTREAM_UNAVAILABLE",
        feedback=UNAVAILABLE_MESSAGE,
        retryable=bool(exc.retryable) if exc.retryable else True,
        raw_reason=raw or None,
        upstream_reason=upstream_raw,
        details=details,
    )


def _coerce_executor_result(
    raw: Any, *, catalog: Catalog, limit: int, request_id: str
) -> UpstreamResult:
    """把注入 ``sql_executor`` 的返回值规范化并做同一套版本/结构校验。"""

    if isinstance(raw, UpstreamResult):
        data: dict[str, Any] = {
            "queryId": raw.query_id,
            "columns": raw.columns,
            "rows": raw.rows,
            "rowCount": raw.row_count,
            "truncated": raw.truncated,
            "executionMs": raw.execution_ms,
            "datasetVersion": raw.dataset_version,
            "dataAsOf": raw.data_as_of,
            "normalizedSql": raw.normalized_sql,
        }
        return validate_upstream_data(
            data,
            catalog=catalog,
            limit=limit,
            sent_request_id=request_id,
            response_request_id=raw.request_id,
            http_status=raw.http_status,
        )
    if isinstance(raw, Mapping):
        body_rid = raw.get("requestId")
        response_rid = body_rid if isinstance(body_rid, str) and body_rid.strip() else None
        return validate_upstream_data(
            raw,
            catalog=catalog,
            limit=limit,
            sent_request_id=request_id,
            response_request_id=response_rid,
            http_status=200,
        )
    raise Text2SQLExecutionError(
        "TEXT2SQL_RESULT_INVALID",
        RESULT_INVALID_MESSAGE,
        retryable=True,
        request_id=request_id,
        details={
            "stage": "upstream",
            "violations": ["sql_executor must return a mapping (project-one data) or UpstreamResult"],
        },
    )


# ---------------------------------------------------------------------------
# 结果构造
# ---------------------------------------------------------------------------
def _answered_message(up: UpstreamResult, catalog: Catalog, linking: LinkResult | None) -> str:
    """确定性结果摘要（不调第二次模型、不让模型编数据）。"""

    n = up.row_count
    if n == 0:
        if up.truncated:
            base = "查询完成，按当前上限未返回任何行（可能还有更多数据）；请检查 LIMIT 设置。"
        else:
            base = "查询完成，没有符合条件的记录。"
    elif n == 1 and len(up.columns) == 1:
        col_name = up.columns[0].get("name", "")
        unit = _lookup_unit(catalog, linking, col_name)
        value = up.rows[0][0]
        shown = "—" if value is None else str(value)
        base = f"查询结果：{shown}" + (f"（单位：{unit}）" if unit else "") + "。"
    else:
        base = f"查询完成，共返回 {n} 行。"
    if up.truncated and n > 0:
        base += f"按当前上限仅展示前 {n} 行。"
    return base


def _lookup_unit(catalog: Catalog, linking: LinkResult | None, column_name: str) -> str | None:
    if linking is None or not column_name:
        return None
    units: set[str] = set()
    lowered = column_name.lower()
    for table_name in linking.tables:
        table = catalog.table(table_name)
        if table is None:
            continue
        for col in table.columns:
            if col.name.lower() == lowered and col.unit:
                units.add(col.unit)
    return next(iter(units)) if len(units) == 1 else None


def _finalize(ctx: _RunContext, result: Text2SQLResult) -> Text2SQLResult:
    """补齐用时/usage/trace 后返回（所有路径统一走这里）。"""

    catalog = ctx.catalog
    elapsed = _elapsed_perf(ctx.start_perf)
    ctx.usage.attempt_count = len(ctx.attempts)
    ctx.usage.latency_ms = elapsed
    ctx.usage.total_tokens = ctx.usage.prompt_tokens + ctx.usage.completion_tokens
    ctx.usage.temperature = ctx.temperature
    if ctx.model:
        ctx.usage.model = ctx.model
    result.elapsed_ms = elapsed
    result.usage = ctx.usage
    result.attempts = [dict(a) for a in ctx.attempts]
    result.attempt_count = len(ctx.attempts)
    result.request_ids = list(ctx.request_ids)
    result.prompt_version = PROMPT_VERSION
    result.catalog_digest = catalog.digest if catalog is not None else ""
    result.question = ctx.question
    result.trace_id = ctx.trace_id
    result.linking = ctx.linking.as_trace() if ctx.linking is not None else {}
    result.model = result.model or ctx.model or ctx.usage.model
    result.temperature = ctx.temperature
    result.trace = {
        "trace_id": ctx.trace_id,
        "prompt_version": PROMPT_VERSION,
        "catalog_digest": result.catalog_digest,
        "schema": result.linking,
        "model": {
            "model": result.model,
            "temperature": result.temperature,
            "prompt_version": PROMPT_VERSION,
            "prompt_tokens": ctx.usage.prompt_tokens,
            "completion_tokens": ctx.usage.completion_tokens,
            "llm_ms": ctx.usage.llm_ms,
            "llm_http_calls": ctx.usage.llm_http_calls,
        },
        "attempts": result.attempts,
        "result": {
            "status": result.status,
            "row_count": result.row_count,
            "truncated": result.truncated,
            "data_as_of": result.data_as_of,
            "dataset_version": result.dataset_version,
            "total_ms": elapsed,
            "attempt_count": result.attempt_count,
            "query_id": result.query_id,
            "normalized_sql": result.normalized_sql,
            "error_code": result.error.code if result.error is not None else None,
        },
    }
    return result


def _fail(
    ctx: _RunContext,
    *,
    code: str,
    message: str,
    retryable: bool = False,
    sql: str | None = None,
    stage: str | None = None,
    upstream_reason: str | None = None,
    retry_after: int | None = None,
    auth_expired: bool | None = None,
    details: dict[str, Any] | None = None,
) -> Text2SQLResult:
    error = Text2SQLError(
        code=code,
        message=message,
        retryable=retryable,
        upstream_reason=upstream_reason,
        retry_after=retry_after,
        auth_expired=auth_expired,
        stage=stage,
        details=dict(details or {}),
    )
    return _fail_with_error(ctx, error=error, sql=sql)


def _fail_with_error(
    ctx: _RunContext, *, error: Text2SQLError, sql: str | None = None
) -> Text2SQLResult:
    result = Text2SQLResult(
        status="failed",
        sql=sql,
        columns=[],
        rows=[],
        row_count=0,
        truncated=False,
        query_id=None,
        dataset_version=None,
        data_as_of=None,
        execution_ms=None,
        normalized_sql=None,
        message=error.message,
        error=error,
        attempts=[],
        usage=ctx.usage,
        request_ids=[],
        prompt_version=PROMPT_VERSION,
        catalog_digest=ctx.catalog.digest if ctx.catalog is not None else "",
        missing=[],
        refusal_code=None,
        explanation="",
        question=ctx.question,
        trace_id=ctx.trace_id,
        attempt_count=0,
        elapsed_ms=0,
    )
    return _finalize(ctx, result)


def _record_attempt(
    ctx: _RunContext,
    *,
    attempt: int,
    stage: str,
    sql: str | None = None,
    ok: bool = False,
    error_reason: str | None = None,
    upstream_reason: str | None = None,
    request_id: str | None = None,
    query_id: str | None = None,
    http_status: int | None = None,
    execution_ms: int | None = None,
    latency_ms: int = 0,
    llm_ms: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    model: str | None = None,
    repairable: bool = False,
    message_safe: str = "",
    upstream_message: str | None = None,
) -> None:
    ctx.attempts.append(
        {
            "attempt": attempt,
            "stage": stage,
            "sql": sql,
            "ok": ok,
            "error_reason": error_reason,
            "upstream_reason": upstream_reason,
            "request_id": request_id,
            "query_id": query_id,
            "http_status": http_status,
            "execution_ms": execution_ms,
            "latency_ms": max(0, int(latency_ms)),
            "llm_ms": max(0, int(llm_ms)),
            "prompt_tokens": max(0, int(prompt_tokens)),
            "completion_tokens": max(0, int(completion_tokens)),
            "model": model,
            "repairable": bool(repairable),
            "message_safe": message_safe[:500],
            "upstream_message": upstream_message[:500] if isinstance(upstream_message, str) else None,
        }
    )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def run_text2sql(
    *,
    question: str,
    limit: int = 100,
    token: str,
    model_fn: Callable[..., Any] | None = None,
    sql_executor: Callable[..., Any] | None = None,
    cancel_probe: Callable[[], Any] | None = None,
    deadline_seconds: float | None = None,
) -> Text2SQLResult:
    """Text2SQL 核心单轮入口（同步）。详细契约见模块 docstring 与 README。"""

    start_perf = time.perf_counter()
    start_mono = time.monotonic()
    trace_id = uuid.uuid4().hex[:8]

    def _early(error: Text2SQLError, question_value: str = "") -> Text2SQLResult:
        ctx = _RunContext(
            question=question_value,
            limit=limit if isinstance(limit, int) and not isinstance(limit, bool) else 100,
            trace_id=trace_id,
            catalog=None,
            linking=None,
            attempts=[],
            usage=Text2SQLUsage(),
            request_ids=[],
            start_perf=start_perf,
            deadline_at=start_mono,
            cancel_probe=None,
            model_fn=None,
            sql_executor=None,
            token="",
        )
        result = Text2SQLResult(
            status="failed",
            message=error.message,
            error=error,
            prompt_version=PROMPT_VERSION,
            catalog_digest="",
            question=question_value,
            trace_id=trace_id,
        )
        return _finalize(ctx, result)

    # ---- 入参校验（不产生网络/模型调用） ----
    if not isinstance(question, str):
        return _early(
            Text2SQLError(
                code="TEXT2SQL_INVALID_REQUEST",
                message=INVALID_REQUEST_MESSAGE,
                retryable=False,
                stage="validation",
                details={"field": "question"},
            )
        )
    q = question.strip()
    if not q or len(q) > QUESTION_MAX_CHARS:
        return _early(
            Text2SQLError(
                code="TEXT2SQL_INVALID_REQUEST",
                message=INVALID_REQUEST_MESSAGE,
                retryable=False,
                stage="validation",
                details={"field": "question", "max_chars": QUESTION_MAX_CHARS},
            ),
            question_value=q[:QUESTION_MAX_CHARS],
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or not (LIMIT_MIN <= limit <= LIMIT_MAX):
        return _early(
            Text2SQLError(
                code="TEXT2SQL_INVALID_REQUEST",
                message=INVALID_REQUEST_MESSAGE,
                retryable=False,
                stage="validation",
                details={"field": "limit", "min": LIMIT_MIN, "max": LIMIT_MAX},
            ),
            question_value=q,
        )
    if model_fn is not None and not callable(model_fn):
        return _early(
            Text2SQLError(
                code="TEXT2SQL_INVALID_REQUEST",
                message=INVALID_REQUEST_MESSAGE,
                retryable=False,
                stage="validation",
                details={"field": "model_fn"},
            ),
            question_value=q,
        )
    if sql_executor is not None and not callable(sql_executor):
        return _early(
            Text2SQLError(
                code="TEXT2SQL_INVALID_REQUEST",
                message=INVALID_REQUEST_MESSAGE,
                retryable=False,
                stage="validation",
                details={"field": "sql_executor"},
            ),
            question_value=q,
        )
    if cancel_probe is not None and not callable(cancel_probe):
        return _early(
            Text2SQLError(
                code="TEXT2SQL_INVALID_REQUEST",
                message=INVALID_REQUEST_MESSAGE,
                retryable=False,
                stage="validation",
                details={"field": "cancel_probe"},
            ),
            question_value=q,
        )
    try:
        deadline_value = _effective_deadline(deadline_seconds)
    except (TypeError, ValueError):
        return _early(
            Text2SQLError(
                code="TEXT2SQL_INVALID_REQUEST",
                message=INVALID_REQUEST_MESSAGE,
                retryable=False,
                stage="validation",
                details={"field": "deadline_seconds"},
            ),
            question_value=q,
        )

    # ---- v2 catalog（本地只读；失败 fail-closed，不走向网络/模型） ----
    try:
        catalog = load_catalog()
    except CatalogError:
        return _fail(
            _RunContext(
                question=q,
                limit=limit,
                trace_id=trace_id,
                catalog=None,
                linking=None,
                attempts=[],
                usage=Text2SQLUsage(),
                request_ids=[],
                start_perf=start_perf,
                deadline_at=start_mono + deadline_value,
                cancel_probe=None,
                model_fn=None,
                sql_executor=None,
                token="",
            ),
            code="TEXT2SQL_CATALOG_UNAVAILABLE",
            message=CATALOG_UNAVAILABLE_MESSAGE,
            retryable=False,
            stage="catalog",
        )

    max_attempts = _effective_max_attempts()
    ctx = _RunContext(
        question=q,
        limit=limit,
        trace_id=trace_id,
        catalog=catalog,
        linking=None,
        attempts=[],
        usage=Text2SQLUsage(),
        request_ids=[],
        start_perf=start_perf,
        deadline_at=start_mono + deadline_value,
        cancel_probe=cancel_probe,
        model_fn=model_fn,
        sql_executor=sql_executor,
        token=token,
    )

    # ---- 认证门：空 token 不发模型、不请求项目一、不 fallback ----
    if not isinstance(token, str) or not token.strip():
        return _fail(
            ctx,
            code="TEXT2SQL_AUTH_REQUIRED",
            message=AUTH_REQUIRED_MESSAGE,
            retryable=False,
            stage="auth",
            auth_expired=False,
            details={"reason": "missing_project_one_token"},
        )

    # ---- 入口 deadline / cancel 检查 ----
    initial_interrupt = _interrupt(ctx)
    if initial_interrupt is not None:
        return _fail_with_error(ctx, error=initial_interrupt)

    # ---- 模型入口与温度 ----
    send_temperature = bool(_read_setting("text2sql_send_temperature", True))
    try:
        configured_temperature = float(_read_setting("text2sql_temperature", 0.0) or 0.0)
    except (TypeError, ValueError):
        configured_temperature = 0.0
    max_tokens_raw = _read_setting("text2sql_max_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    try:
        max_tokens = int(max_tokens_raw) if int(max_tokens_raw) > 0 else DEFAULT_MAX_OUTPUT_TOKENS
    except (TypeError, ValueError):
        max_tokens = DEFAULT_MAX_OUTPUT_TOKENS

    if model_fn is None:
        effective_temperature: float | None = (
            configured_temperature if send_temperature else None
        )
        model_fn_used: Callable[..., Any] = _default_model_fn_factory(
            ctx, effective_temperature=effective_temperature, max_tokens=max_tokens
        )
    else:
        # 注入的 model_fn 自行决定实际请求参数；trace 不谎报温度
        effective_temperature = None
        model_fn_used = model_fn
    ctx.temperature = effective_temperature

    # ---- 确定性 schema linking ----
    try:
        linking = link_question(catalog, q)
    except Exception:  # noqa: BLE001 - 内部异常不泄露；按生成失败返回
        return _fail(
            ctx,
            code="TEXT2SQL_INTERNAL_ERROR",
            message=INTERNAL_ERROR_MESSAGE,
            retryable=True,
            stage="linking",
        )
    ctx.linking = linking

    try:
        base_messages = build_messages(catalog, linking, q)
    except Exception:  # noqa: BLE001
        return _fail(
            ctx,
            code="TEXT2SQL_INTERNAL_ERROR",
            message=INTERNAL_ERROR_MESSAGE,
            retryable=True,
            stage="prompt",
        )

    repair_ctx: RepairContext | None = None

    for attempt_no in range(1, max_attempts + 1):
        attempt_perf = time.perf_counter()

        # 每步前检查 deadline/cancel（不新开 attempt）
        interrupt = _interrupt(ctx)
        if interrupt is not None:
            return _fail_with_error(ctx, error=interrupt)

        # ---- 组装本次 messages（首轮完整；修复轮精简 schema + 安全反馈） ----
        try:
            messages = (
                build_messages(catalog, linking, q, repair=repair_ctx)
                if repair_ctx is not None
                else base_messages
            )
        except Exception:  # noqa: BLE001
            return _fail(
                ctx,
                code="TEXT2SQL_INTERNAL_ERROR",
                message=INTERNAL_ERROR_MESSAGE,
                retryable=True,
                stage="prompt",
            )

        # ---- 单次模型调用（每次名义 attempt 恰好 1 次） ----
        llm_perf = time.perf_counter()
        llm_error: BaseException | None = None
        llm_response: Any = None
        try:
            llm_response = model_fn_used(messages, tools=None, tool_choice=None)
        except Exception as exc:  # noqa: BLE001
            llm_error = exc
        llm_wall_ms = max(0, round((time.perf_counter() - llm_perf) * 1000))

        if llm_error is not None:
            code, message, retryable, counts = _classify_model_exception(llm_error)
            if counts:
                ctx.usage.llm_http_calls += 1
            ctx.usage.llm_ms += llm_wall_ms
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="llm",
                sql=None,
                ok=False,
                error_reason=code,
                repairable=False,
                message_safe=message,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=llm_wall_ms,
            )
            return _fail(
                ctx,
                code=code,
                message=message,
                retryable=retryable,
                stage="llm",
                details={"exception": type(llm_error).__name__},
            )

        # 成功返回：计 1 次底层调用 + usage
        ctx.usage.llm_http_calls += 1
        measured_ms = llm_wall_ms
        try:
            text, resp_model, prompt_tokens, completion_tokens, llm_ms = _read_llm_response(
                llm_response, measured_ms
            )
        except _ModelCallBad:
            ctx.usage.llm_ms += measured_ms
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="llm",
                sql=None,
                ok=False,
                error_reason="TEXT2SQL_LLM_UNAVAILABLE",
                repairable=False,
                message_safe=LLM_CALL_FAILED_MESSAGE,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=measured_ms,
            )
            return _fail(
                ctx,
                code="TEXT2SQL_LLM_UNAVAILABLE",
                message=LLM_CALL_FAILED_MESSAGE,
                retryable=True,
                stage="llm",
                details={"kind": "bad_model_response"},
            )

        ctx.usage.prompt_tokens += prompt_tokens
        ctx.usage.completion_tokens += completion_tokens
        ctx.usage.llm_ms += llm_ms
        if resp_model:
            ctx.model = resp_model

        # 模型返回后再次检查 deadline/cancel（已阻塞完成的调用计入 usage/trace）
        interrupt = _interrupt(ctx)
        if interrupt is not None:
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="llm",
                sql=None,
                ok=False,
                error_reason=interrupt.code,
                repairable=False,
                message_safe=interrupt.message,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=llm_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=resp_model,
            )
            return _fail_with_error(ctx, error=interrupt)

        # ---- 解析 JSON 输出协议 ----
        try:
            decision = _parse_decision(text)
        except _OutputFormatError as exc:
            detail = str(exc)
            can_retry = attempt_no < max_attempts
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="llm",
                sql=None,
                ok=False,
                error_reason="TEXT2SQL_OUTPUT_INVALID",
                repairable=can_retry,
                message_safe=detail,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=llm_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=resp_model,
            )
            if can_retry:
                repair_ctx = RepairContext(
                    attempt=attempt_no + 1,
                    error_code="TEXT2SQL_OUTPUT_INVALID",
                    feedback=(
                        detail
                        + " 请只输出一个 JSON 对象：字段 mode(sql|clarify|refuse)、sql、"
                        "explanation、message、missing、refusal_code；不要代码围栏或额外文字。"
                    ),
                    previous_sql=None,
                    stage="format",
                )
                continue
            return _fail(
                ctx,
                code="TEXT2SQL_OUTPUT_INVALID",
                message=OUTPUT_INVALID_MESSAGE,
                retryable=True,
                stage="llm",
                details={"last_error": detail},
            )

        # ---- clarify / refuse：立即返回，不调项目一、不消耗 SQL 尝试 ----
        if decision.mode in {"clarify", "refuse"}:
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="llm",
                sql=None,
                ok=True,
                message_safe=decision.message,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=llm_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=resp_model,
            )
            result = Text2SQLResult(
                status="clarify" if decision.mode == "clarify" else "refused",
                sql=None,
                columns=[],
                rows=[],
                row_count=0,
                truncated=False,
                query_id=None,
                dataset_version=None,
                data_as_of=None,
                execution_ms=None,
                normalized_sql=None,
                message=decision.message,
                error=None,
                attempts=[],
                usage=ctx.usage,
                request_ids=[],
                prompt_version=PROMPT_VERSION,
                catalog_digest=catalog.digest,
                missing=list(decision.missing) if decision.mode == "clarify" else [],
                refusal_code=decision.refusal_code if decision.mode == "refuse" else None,
                explanation=decision.explanation,
                question=q,
                trace_id=trace_id,
                model=resp_model,
                temperature=effective_temperature,
            )
            return _finalize(ctx, result)

        # ---- mode=sql：sqlglot 预检（原样提交候选 SQL，不重写） ----
        candidate_sql = decision.sql or ""
        precheck = precheck_sql(candidate_sql, catalog)

        interrupt = _interrupt(ctx)
        if interrupt is not None:
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="precheck",
                sql=candidate_sql,
                ok=False,
                error_reason=interrupt.code,
                repairable=False,
                message_safe=interrupt.message,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=llm_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=resp_model,
            )
            return _fail_with_error(ctx, error=interrupt, sql=candidate_sql)

        if not precheck.ok:
            reason = precheck.reason or "SQL_PARSE_ERROR"
            feedback = precheck.message or safe_feedback(reason)
            can_retry = attempt_no < max_attempts and reason in REWRITABLE_SQL_REASONS
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="precheck",
                sql=candidate_sql,
                ok=False,
                error_reason=reason,
                repairable=can_retry,
                message_safe=feedback,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=llm_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=resp_model,
            )
            if can_retry:
                repair_ctx = RepairContext(
                    attempt=attempt_no + 1,
                    error_code=reason,
                    feedback=feedback,
                    previous_sql=candidate_sql,
                    stage="precheck",
                )
                continue
            return _fail(
                ctx,
                code="TEXT2SQL_SQL_REJECTED",
                message=feedback if reason in REWRITABLE_SQL_REASONS else SQL_REJECTED_MESSAGE,
                retryable=False,
                sql=candidate_sql,
                stage="precheck",
                details={"precheck_reason": reason},
            )

        # ---- 调用上游（每次 attempt 至多一次；request_id 合法且独立） ----
        request_id = make_request_id(trace_id, attempt_no)
        remaining = _remaining(ctx)
        timeout = max(0.05, min(UPSTREAM_TIMEOUT_CAP_SECONDS, remaining))
        tool_perf = time.perf_counter()
        ctx.usage.sql_calls += 1
        execution_error: Text2SQLExecutionError | None = None
        upstream: UpstreamResult | None = None
        try:
            if sql_executor is None:
                upstream = sql_query(
                    token=ctx.token,
                    sql=candidate_sql,
                    limit=limit,
                    request_id=request_id,
                    timeout=timeout,
                    catalog=catalog,
                )
            else:
                raw_result = sql_executor(candidate_sql, limit, request_id)
                upstream = _coerce_executor_result(
                    raw_result, catalog=catalog, limit=limit, request_id=request_id
                )
        except Text2SQLExecutionError as exc:
            execution_error = exc
        except Exception as exc:  # noqa: BLE001 - 注入执行器/适配器意外异常：不泄漏细节
            execution_error = Text2SQLExecutionError(
                "TEXT2SQL_UPSTREAM_UNAVAILABLE",
                UNAVAILABLE_MESSAGE,
                retryable=True,
                request_id=request_id,
                details={
                    "stage": "upstream",
                    "kind": "executor_exception",
                    "exception": type(exc).__name__,
                },
            )
        tool_wall_ms = max(0, round((time.perf_counter() - tool_perf) * 1000))
        ctx.usage.tool_ms += tool_wall_ms

        # 调用后检查 deadline/cancel：即使上游已返回也不继续/不把结果当最终答案
        interrupt = _interrupt(ctx)
        if interrupt is not None:
            attempt_rid = (
                upstream.request_id
                if upstream is not None and upstream.request_id
                else (execution_error.request_id if execution_error is not None else None)
                or request_id
            )
            ctx.request_ids.append(attempt_rid)
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="upstream",
                sql=candidate_sql,
                ok=False,
                error_reason=interrupt.code,
                upstream_reason=(
                    execution_error.reason if execution_error is not None else None
                ),
                request_id=attempt_rid,
                query_id=upstream.query_id if upstream is not None else None,
                http_status=(
                    upstream.http_status
                    if upstream is not None
                    else (execution_error.http_status if execution_error is not None else None)
                ),
                execution_ms=upstream.execution_ms if upstream is not None else None,
                repairable=False,
                message_safe=interrupt.message,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=llm_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=resp_model,
            )
            return _fail_with_error(ctx, error=interrupt, sql=candidate_sql)

        if execution_error is not None:
            failure = _classify_execution_error(execution_error)
            attempt_rid = execution_error.request_id or request_id
            ctx.request_ids.append(attempt_rid)
            can_retry = failure.repairable and attempt_no < max_attempts
            _record_attempt(
                ctx,
                attempt=attempt_no,
                stage="upstream",
                sql=candidate_sql,
                ok=False,
                error_reason=failure.raw_reason or failure.final_code,
                upstream_reason=failure.upstream_reason,
                request_id=attempt_rid,
                http_status=execution_error.http_status,
                repairable=can_retry,
                message_safe=failure.feedback,
                latency_ms=_elapsed_perf(attempt_perf),
                llm_ms=llm_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=resp_model,
                upstream_message=execution_error.upstream_message or execution_error.message,
            )
            if can_retry:
                repair_ctx = RepairContext(
                    attempt=attempt_no + 1,
                    error_code=failure.upstream_reason or failure.final_code,
                    feedback=failure.feedback,
                    previous_sql=candidate_sql,
                    stage="upstream",
                )
                continue
            return _fail(
                ctx,
                code=failure.final_code,
                message=failure.feedback,
                retryable=failure.retryable,
                sql=candidate_sql,
                stage="upstream",
                upstream_reason=failure.upstream_reason,
                retry_after=failure.retry_after,
                auth_expired=failure.auth_expired,
                details=failure.details,
            )

        # ---- answered：保留完整 columns/rows（0 行合法；不二次截断） ----
        assert upstream is not None
        attempt_rid = upstream.request_id or request_id
        ctx.request_ids.append(attempt_rid)
        message = _answered_message(upstream, catalog, linking)
        _record_attempt(
            ctx,
            attempt=attempt_no,
            stage="upstream",
            sql=candidate_sql,
            ok=True,
            request_id=attempt_rid,
            query_id=upstream.query_id,
            http_status=upstream.http_status,
            execution_ms=upstream.execution_ms,
            latency_ms=_elapsed_perf(attempt_perf),
            llm_ms=llm_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=resp_model,
            message_safe=message,
        )
        result = Text2SQLResult(
            status="answered",
            sql=candidate_sql,
            columns=list(upstream.columns),
            rows=list(upstream.rows),
            row_count=upstream.row_count,
            truncated=upstream.truncated,
            query_id=upstream.query_id,
            dataset_version=upstream.dataset_version,
            data_as_of=upstream.data_as_of,
            execution_ms=upstream.execution_ms,
            normalized_sql=upstream.normalized_sql,
            message=message,
            error=None,
            attempts=[],
            usage=ctx.usage,
            request_ids=[],
            prompt_version=PROMPT_VERSION,
            catalog_digest=catalog.digest,
            missing=[],
            refusal_code=None,
            explanation=decision.explanation,
            question=q,
            trace_id=trace_id,
            model=resp_model,
            temperature=effective_temperature,
        )
        return _finalize(ctx, result)

    # 理论上循环内总会返回；兜底为输出失败（不虚构答案）
    return _fail(
        ctx,
        code="TEXT2SQL_OUTPUT_INVALID",
        message=OUTPUT_INVALID_MESSAGE,
        retryable=True,
        stage="llm",
    )


__all__ = [
    "CANCELLED_MESSAGE",
    "LLM_NOT_CONFIGURED_MESSAGE",
    "MAX_CORE_ATTEMPTS",
    "OUTPUT_INVALID_MESSAGE",
    "QUESTION_MAX_CHARS",
    "TIMEOUT_MESSAGE",
    "run_text2sql",
]
