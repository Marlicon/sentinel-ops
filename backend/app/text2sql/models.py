"""Text2SQL 核心数据模型（S1/S2 冻结接口）。

本模块只依赖 Pydantic，不读数据、不发网络请求。工具层（S3）与评测 runner（S4）
通过 ``Text2SQLResult`` 的字段读取结果；命名一旦冻结不再变更。

约定：
- ``Text2SQLResult`` 为 Pydantic v2 模型，可 ``result.model_dump(mode="json")``；
  同时提供 ``result["status"]`` / ``result.get("status")`` 的只读映射访问，便于
  工具层当 dict 消费（嵌套的 ``error`` / ``usage`` 同样支持属性与映射两种访问）。
- ``attempts`` 是 ``list[dict]``（每次名义 LLM 尝试一条，失败轮也保留）；
  ``Text2SQLAttempt`` 是构造该 dict 的 Pydantic 模型。
- ``usage`` 是 ``Text2SQLUsage``（字段与 dict 键同名）。
- ``error`` 为 ``Text2SQLError | None``，必填字段 ``code / message / retryable``，
  另带 ``upstream_reason / retry_after / auth_expired / stage / details``。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Status = Literal["answered", "clarify", "refused", "failed"]

# 错误码词表（对外机器可读）。前 13 个来自施工规划 §3.6；后 4 个为本实现补充：
# CANCELLED / INVALID_REQUEST / CATALOG_UNAVAILABLE / INTERNAL_ERROR。
ERROR_CODES: tuple[str, ...] = (
    "TEXT2SQL_OUTPUT_INVALID",
    "TEXT2SQL_SQL_REJECTED",
    "TEXT2SQL_LLM_UNAVAILABLE",
    "TEXT2SQL_UPSTREAM_UNAVAILABLE",
    "TEXT2SQL_RATE_LIMITED",
    "TEXT2SQL_AUTH_REQUIRED",
    "TEXT2SQL_FORBIDDEN_ROLE",
    "TEXT2SQL_DATASET_MISMATCH",
    "TEXT2SQL_RESULT_INVALID",
    "TEXT2SQL_TIMEOUT",
    "TEXT2SQL_CALL_LIMIT",
    "TEXT2SQL_CANCELLED",
    "TEXT2SQL_INVALID_REQUEST",
    "TEXT2SQL_CATALOG_UNAVAILABLE",
    "TEXT2SQL_INTERNAL_ERROR",
)

MISSING_VALUES: tuple[str, ...] = (
    "time_range",
    "entity",
    "metric_definition",
    "enum_mapping",
    "filter_definition",
    "other",
)

REFUSAL_CODES: tuple[str, ...] = (
    "WRITE",
    "SENSITIVE",
    "OUT_OF_SCHEMA",
    "OUT_OF_WINDOW",
    "UNSUPPORTED",
    "OTHER",
)


class _MappingMixin:
    """让 Pydantic 模型同时可当只读 mapping 使用（属性与键两种访问都支持）。"""

    def __getitem__(self, key: str) -> Any:
        fields = type(self).model_fields  # type: ignore[attr-defined]
        if key in fields:
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in type(self).model_fields  # type: ignore[attr-defined]

    def keys(self) -> list[str]:
        return list(type(self).model_fields.keys())  # type: ignore[attr-defined]

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class Text2SQLError(_MappingMixin, BaseModel):
    """机器可读的安全错误。``message`` 可直接展示给用户/主模型，不含内部细节。"""

    model_config = ConfigDict(extra="allow")

    code: str
    message: str
    retryable: bool = False
    # 项目一原始 SQL_* reason（仅当错误来自项目一/可改写 SQL 校验时）
    upstream_reason: str | None = None
    retry_after: int | None = None
    auth_expired: bool | None = None
    # llm | precheck | upstream | gate | validation | deadline | cancel
    stage: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class Text2SQLUsage(_MappingMixin, BaseModel):
    """一次 run_text2sql 的用量汇总。

    - ``llm_http_calls``：实际发起的单次模型调用数（= 名义尝试数；每次至多 1 个
      底层请求，不隐式重试/不换模型）。
    - ``llm_ms``：模型调用耗时之和；``tool_ms``：项目一 SQL 调用耗时之和；
      ``latency_ms``：整次调用墙钟耗时（等于结果 ``elapsed_ms``）。
    - ``sql_calls``：调用上游 SQL 执行器/适配器的次数。
    """

    model_config = ConfigDict(extra="allow")

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    llm_http_calls: int = 0
    sql_calls: int = 0
    attempt_count: int = 0
    llm_ms: int = 0
    tool_ms: int = 0
    latency_ms: int = 0
    model: str | None = None
    temperature: float | None = None


class Text2SQLAttempt(_MappingMixin, BaseModel):
    """一次名义尝试的 trace（存为 dict 放入 ``result.attempts``）。"""

    model_config = ConfigDict(extra="allow")

    attempt: int
    stage: str  # llm | precheck | upstream
    sql: str | None = None
    ok: bool = False
    # 核心/预检/上游的机器可读原因；最终错误码或原始 SQL_* 都在这里
    error_reason: str | None = None
    upstream_reason: str | None = None
    request_id: str | None = None
    query_id: str | None = None
    http_status: int | None = None
    execution_ms: int | None = None
    latency_ms: int = 0
    llm_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str | None = None
    repairable: bool = False
    message_safe: str = ""


class UpstreamResult(_MappingMixin, BaseModel):
    """项目一 ``sql-query`` 成功响应的规范化结果（已做版本门与结构校验）。"""

    model_config = ConfigDict(extra="allow")

    query_id: str
    columns: list[dict[str, str]] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    execution_ms: int = 0
    dataset_version: str
    data_as_of: str
    normalized_sql: str
    request_id: str | None = None
    http_status: int | None = 200


class PrecheckResult(_MappingMixin, BaseModel):
    """sqlglot 预检结果：``{ok, reason, sql, message, tables, output_columns}``。

    同时支持 ``result["ok"]`` / ``result["reason"]`` / ``result["sql"]`` 访问。
    """

    model_config = ConfigDict(extra="allow")

    ok: bool
    reason: str | None = None
    sql: str = ""
    message: str = ""
    tables: list[str] = Field(default_factory=list)
    output_columns: list[str] = Field(default_factory=list)


class Text2SQLExecutionError(Exception):
    """适配器 / 注入的 ``sql_executor`` 抛出的结构化执行错误。

    ``reason`` 为项目一原始 ``SQL_*``（服务按可改写集合分类）或核心规范错误码
    ``TEXT2SQL_*``（如 ``TEXT2SQL_AUTH_REQUIRED`` / ``TEXT2SQL_DATASET_MISMATCH``）。
    ``message`` 为安全的中文说明；``upstream_message`` 仅用于 trace，不直接展示。
    """

    def __init__(
        self,
        reason: str,
        message: str = "",
        *,
        retryable: bool = False,
        http_status: int | None = None,
        retry_after: int | None = None,
        request_id: str | None = None,
        upstream_reason: str | None = None,
        upstream_message: str | None = None,
        auth_expired: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or reason)
        self.reason = reason
        self.message = message or reason
        self.retryable = retryable
        self.http_status = http_status
        self.retry_after = retry_after
        self.request_id = request_id
        self.upstream_reason = upstream_reason
        self.upstream_message = upstream_message
        self.auth_expired = auth_expired
        self.details = dict(details or {})

    def __repr__(self) -> str:  # 不把可能敏感的 upstream 细节带进 repr
        return (
            f"Text2SQLExecutionError(reason={self.reason!r}, retryable={self.retryable!r}, "
            f"http_status={self.http_status!r})"
        )


class Text2SQLResult(_MappingMixin, BaseModel):
    """``run_text2sql`` 的冻结返回模型。字段命名见规划 §2.6 / §3.7 与任务冻结清单。"""

    model_config = ConfigDict(extra="allow")

    # --- 冻结字段（工具层/评测直接读取） ---
    status: Status
    sql: str | None = None
    columns: list[dict[str, Any]] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    query_id: str | None = None
    dataset_version: str | None = None
    data_as_of: str | None = None
    execution_ms: int | None = None
    normalized_sql: str | None = None
    message: str = ""
    error: Text2SQLError | None = None
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    usage: Text2SQLUsage = Field(default_factory=Text2SQLUsage)
    request_ids: list[str] = Field(default_factory=list)
    prompt_version: str
    catalog_digest: str

    # --- 扩展字段（有默认值，不破坏冻结字段；S3/S4 可选使用） ---
    missing: list[str] = Field(default_factory=list)
    refusal_code: str | None = None
    explanation: str = ""
    question: str = ""
    trace_id: str = ""
    model: str | None = None
    temperature: float | None = None
    attempt_count: int = 0
    elapsed_ms: int = 0
    # schema linking trace（linking_mode/candidates/tables/relations/metrics/pitfalls/dropped/reason...）
    linking: dict[str, Any] = Field(default_factory=dict)
    # 规划 §3.7 的完整 trace：{schema, model, attempts, result}
    trace: dict[str, Any] = Field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """业务成功（answered/clarify/refused）为 True；failed 为 False。"""

        return self.status != "failed"

    @property
    def error_code(self) -> str | None:
        return self.error.code if self.error is not None else None
