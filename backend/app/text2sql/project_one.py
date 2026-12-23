"""项目一 ``POST /api/v1/agent/sql-query`` 严格适配器（S2）。

契约（规划 §1.3 / §3.5，项目一 M6 实测）：

- 显式传入当前用户 token；``Authorization: <裸 token>``（**不加 Bearer**）；空 token
  直接结构化失败，绝不回退到服务账号/静态 token/``current_project_one_token()``。
  token 只进请求头，不进日志/异常/trace/错误 message。
- 每次尝试一个合法 ``X-Request-Id``（``t2s-<trace8>-a<n>``，匹配
  ``[A-Za-z0-9._-]{1,64}``）；响应顶层 ``requestId`` 为对账键（成功时 ``traceId=null``）。
- 请求体只 ``{"sql": candidate_sql, "limit": limit}``，不传 tenant/role/user/datasetVersion。
- 扁平 ``Result``：HTTP 2xx 且 ``code==0`` 且 ``data`` 为对象才算成功；失败读顶层
  ``reason``/``message``/``retryable``/``requestId``。``code=15000`` 不能当成功。
- 失败映射：401/``SQL_UNAUTHENTICATED`` → ``TEXT2SQL_AUTH_REQUIRED``（不重试）；
  403/``SQL_FORBIDDEN_ROLE`` → ``TEXT2SQL_FORBIDDEN_ROLE``；429/``SQL_RATE_LIMITED``
  → ``TEXT2SQL_RATE_LIMITED`` + ``retry_after``；503/``SQL_UNAVAILABLE``/连接失败/
  HTTP 超时 → ``TEXT2SQL_UPSTREAM_UNAVAILABLE``；其余 ``SQL_*`` 保留原始 reason
  （交 service 按可改写集合决策，401/403/429/版本不一致/结果非法永不改写）。
- 版本硬门：``data.datasetVersion == catalog.datasetVersion`` 且
  ``data.dataAsOf == catalog.asOfDate``，否则 ``TEXT2SQL_DATASET_MISMATCH``（非重试，
  fail-closed，不展示结果）。v1.0/v1.1 一律不匹配。
- 结果硬校验：``columns``/``rows``/``rowCount == len(rows)``/``rowCount <= limit``/
  ``truncated``/``executionMs``/``queryId``/``normalizedSql``；列类型只做**族级**
  校验（允许响应类型名与字典不同：DATETIME↔TIMESTAMP、BIT↔bool、DECIMAL↔number、
  时间字符串等），**不拿字典 type 做严格相等**；不转换/不丢弃原始值（NULL 保留）。
- 不缓存、不重试、不换 token、不读 SQLite；只用短生命周期 ``httpx.Client``。
- 可注入 ``transport``（``httpx.MockTransport``）与 ``base_url`` 供单测；生产不传。
- 异常：统一抛 ``Text2SQLExecutionError``（``reason`` 为项目一 ``SQL_*`` 或核心
  ``TEXT2SQL_*``；带 ``retryable/http_status/retry_after/request_id/details``）。

服务层的注入接口（供测试/S3/S4 fake）：
``sql_executor(sql, limit, request_id) -> dict`` 返回与项目一 ``data`` 同构的 dict；
service 会调用本模块的 ``validate_upstream_data`` 做同样的版本门与结构校验。
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

import httpx

from app.config import settings
from app.text2sql.catalog import Catalog, load_catalog
from app.text2sql.models import Text2SQLExecutionError, UpstreamResult

SQL_QUERY_PATH = "/api/v1/agent/sql-query"
DEFAULT_TIMEOUT_SECONDS = 15.0
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
QUERY_ID_PATTERN = re.compile(r"^t2s-[A-Za-z0-9._-]{1,64}$")

# 安全中文消息（可直接给用户/主模型；不含内部版本细节/token/堆栈）
AUTH_REQUIRED_MESSAGE = "项目一登录已失效，请退出后重新登录。"
FORBIDDEN_ROLE_MESSAGE = "仅平台运营（OPS_ADMIN）角色可使用数据查询。"
RATE_LIMITED_MESSAGE = "查询过于频繁，请稍后重试。"
UNAVAILABLE_MESSAGE = "当前查询服务不可用，请稍后重试。"
MISMATCH_MESSAGE = "数据版本与当前查询目录不一致，已停止展示结果；请联系管理员核对查询服务部署。"
RESULT_INVALID_MESSAGE = "查询服务返回的结果结构不符合约定，已停止展示；请稍后重试。"
INVALID_REQUEST_MESSAGE = "数据查询请求参数不合法。"
DEFAULT_RATE_LIMIT_RETRY_AFTER = 60

# 响应列类型族（按基础类型名归类；允许响应与字典类型名不同，如 DATETIME→TIMESTAMP）
_TYPE_FAMILIES: dict[str, str] = {
    # string
    "VARCHAR": "string",
    "CHAR": "string",
    "TEXT": "string",
    "TINYTEXT": "string",
    "MEDIUMTEXT": "string",
    "LONGTEXT": "string",
    "ENUM": "string",
    "SET": "string",
    "JSON": "string",
    # integer
    "TINYINT": "integer",
    "SMALLINT": "integer",
    "MEDIUMINT": "integer",
    "INT": "integer",
    "INTEGER": "integer",
    "BIGINT": "integer",
    # decimal / floating
    "DECIMAL": "numeric",
    "NUMERIC": "numeric",
    "FLOAT": "numeric",
    "DOUBLE": "numeric",
    "REAL": "numeric",
    # boolean
    "BIT": "boolean",
    "BOOL": "boolean",
    "BOOLEAN": "boolean",
    # temporal
    "DATE": "temporal",
    "DATETIME": "temporal",
    "TIMESTAMP": "temporal",
    "TIME": "temporal",
    "YEAR": "temporal",
    # binary / other scalars (e.g. SHA-256 或 JSON 文本被返回为字符串)
    "BINARY": "string",
    "VARBINARY": "string",
    "BLOB": "string",
    "TINYBLOB": "string",
    "MEDIUMBLOB": "string",
    "LONGBLOB": "string",
}


def type_family(type_name: str) -> str | None:
    """把响应列类型名归一为族：string/integer/numeric/boolean/temporal；未知 → None。"""

    if not isinstance(type_name, str):
        return None
    base = type_name.strip().upper()
    if not base:
        return None
    base = re.sub(r"\s*\(.*\)\s*$", "", base).strip()
    base = re.sub(r"\b(UNSIGNED|ZEROFILL)\b", "", base).strip()
    return _TYPE_FAMILIES.get(base)


def make_request_id(trace_id: str, attempt: int) -> str:
    """生成合法的 per-attempt ``X-Request-Id``：``t2s-<trace8>-a<n>``。"""

    clean = re.sub(r"[^A-Za-z0-9]", "", trace_id or "")[:8] or "00000000"
    rid = f"t2s-{clean}-a{max(1, int(attempt))}"
    assert REQUEST_ID_PATTERN.fullmatch(rid), "request id must match [A-Za-z0-9._-]{1,64}"
    return rid


def _validate_request(token: Any, sql: Any, limit: Any, request_id: Any) -> None:
    if not isinstance(token, str) or not token.strip():
        raise Text2SQLExecutionError(
            "TEXT2SQL_AUTH_REQUIRED",
            AUTH_REQUIRED_MESSAGE,
            retryable=False,
            auth_expired=False,
            details={"stage": "auth"},
        )
    if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(request_id):
        raise Text2SQLExecutionError(
            "TEXT2SQL_INVALID_REQUEST", INVALID_REQUEST_MESSAGE, retryable=False
        )
    if not isinstance(sql, str) or not sql.strip():
        raise Text2SQLExecutionError(
            "TEXT2SQL_INVALID_REQUEST", INVALID_REQUEST_MESSAGE, retryable=False
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 200:
        raise Text2SQLExecutionError(
            "TEXT2SQL_INVALID_REQUEST", INVALID_REQUEST_MESSAGE, retryable=False
        )


def _safe_str(value: Any, max_len: int = 200) -> str | None:
    """仅保留短字符串用于 details/trace；不把未知对象/大字段塞进 trace。"""

    if isinstance(value, str):
        return value[:max_len]
    return None


def _parse_retry_after(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _error(
    reason: str,
    message: str,
    *,
    retryable: bool = False,
    http_status: int | None = None,
    retry_after: int | None = None,
    request_id: str | None = None,
    upstream_reason: str | None = None,
    upstream_message: str | None = None,
    auth_expired: bool | None = None,
    details: dict[str, Any] | None = None,
) -> Text2SQLExecutionError:
    return Text2SQLExecutionError(
        reason,
        message,
        retryable=retryable,
        http_status=http_status,
        retry_after=retry_after,
        request_id=request_id,
        upstream_reason=upstream_reason,
        upstream_message=_safe_str(upstream_message, 500),
        auth_expired=auth_expired,
        details=details or {},
    )


def _map_failure(
    *,
    http_status: int,
    body: Mapping[str, Any] | None,
    retry_after: int | None,
    sent_request_id: str,
) -> Text2SQLExecutionError:
    """把 HTTP 非 2xx / 业务 code!=0 的扁平失败映射为核心错误（不猜 reason）。"""

    body = body if isinstance(body, Mapping) else None
    raw_reason = body.get("reason") if body is not None else None
    reason = raw_reason if isinstance(raw_reason, str) and raw_reason.strip() else None
    raw_message = body.get("message") if body is not None else None
    body_request_id = body.get("requestId") if body is not None else None
    request_id = (
        body_request_id
        if isinstance(body_request_id, str) and body_request_id.strip()
        else sent_request_id
    )
    raw_retryable = body.get("retryable") if body is not None else None
    body_retryable = raw_retryable if isinstance(raw_retryable, bool) else None

    def make(
        core_reason: str,
        message: str,
        *,
        retryable: bool,
        retry: int | None = None,
        auth_expired: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> Text2SQLExecutionError:
        return _error(
            core_reason,
            message,
            retryable=retryable,
            http_status=http_status,
            retry_after=retry,
            request_id=request_id,
            upstream_reason=reason,
            upstream_message=raw_message if isinstance(raw_message, str) else None,
            auth_expired=auth_expired,
            details=details,
        )

    # 1) 认证 / 角色 / 限流 / 不可用：先于 SQL_* 判断（401/403/429 状态优先）
    if http_status == 401 or reason == "SQL_UNAUTHENTICATED":
        return make(
            "TEXT2SQL_AUTH_REQUIRED",
            AUTH_REQUIRED_MESSAGE,
            retryable=False,
            auth_expired=True,
            details={"stage": "auth"},
        )
    if http_status == 403 or reason == "SQL_FORBIDDEN_ROLE":
        return make(
            "TEXT2SQL_FORBIDDEN_ROLE",
            FORBIDDEN_ROLE_MESSAGE,
            retryable=False,
            details={"stage": "auth"},
        )
    if http_status == 429 or reason == "SQL_RATE_LIMITED":
        return make(
            "TEXT2SQL_RATE_LIMITED",
            RATE_LIMITED_MESSAGE,
            retryable=True,
            retry=retry_after if retry_after is not None else DEFAULT_RATE_LIMIT_RETRY_AFTER,
            details={"stage": "upstream"},
        )
    if reason == "SQL_UNAVAILABLE":
        return make(
            "TEXT2SQL_UPSTREAM_UNAVAILABLE",
            UNAVAILABLE_MESSAGE,
            retryable=True,
            details={"stage": "upstream"},
        )

    # 2) 项目一 SQL_* 失败（含 504 SQL_TIMEOUT）：保留原始 reason 供 service 分类。
    #    注意 SQL_TIMEOUT 的 HTTP 状态是 504，不能先按 5xx 泛化成 UPSTREAM_UNAVAILABLE。
    if reason is not None and reason.startswith("SQL_"):
        from app.text2sql.precheck import safe_feedback

        return make(
            reason,
            safe_feedback(reason),
            retryable=body_retryable if body_retryable is not None else False,
            details={"stage": "upstream"},
        )

    # 3) 无 SQL_* reason 的 502/503/504：按上游不可用处理
    if http_status in (502, 503, 504):
        return make(
            "TEXT2SQL_UPSTREAM_UNAVAILABLE",
            UNAVAILABLE_MESSAGE,
            retryable=True,
            details={"stage": "upstream"},
        )

    # 4) 未识别的响应（非 JSON / 非 SQL reason / 字段缺失）：不猜 reason
    return make(
        "TEXT2SQL_UPSTREAM_UNAVAILABLE",
        UNAVAILABLE_MESSAGE,
        retryable=body_retryable if body_retryable is not None else (http_status >= 500),
        details={"stage": "upstream", "kind": "unexpected_response", "http_status": http_status},
    )


def _check_version(data: Mapping[str, Any], catalog: Catalog, request_id: str | None) -> None:
    actual_version = data.get("datasetVersion")
    actual_as_of = data.get("dataAsOf")
    if actual_version == catalog.dataset_version and actual_as_of == catalog.as_of_date:
        return
    raise _error(
        "TEXT2SQL_DATASET_MISMATCH",
        MISMATCH_MESSAGE,
        retryable=False,
        request_id=request_id,
        details={
            "stage": "upstream",
            "expected_dataset_version": catalog.dataset_version,
            "actual_dataset_version": _safe_str(actual_version),
            "expected_data_as_of": catalog.as_of_date,
            "actual_data_as_of": _safe_str(actual_as_of),
            "catalog_digest": catalog.digest,
        },
    )


def _cell_compatible(family: str, value: Any) -> bool:
    """行值类型与列类型族的宽松兼容检查（不转换值；NULL 永远允许）。"""

    if value is None:
        return True
    if family == "string":
        return isinstance(value, str)
    if family == "temporal":
        return isinstance(value, str)
    if family == "integer":
        # 允许 bool：少数 JDBC/序列化会把 TINYINT(1) 映射为布尔（不强行转换）
        return (isinstance(value, int) and not isinstance(value, bool)) or isinstance(value, bool)
    if family == "numeric":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if family == "boolean":
        return isinstance(value, bool) or (
            isinstance(value, int) and not isinstance(value, bool) and value in (0, 1)
        )
    return False


def _validate_structure(
    data: Mapping[str, Any], *, limit: int
) -> tuple[str, list[dict[str, str]], list[list[Any]], int, bool, int, str]:
    """成功响应 data 的结构/类型族/计数硬校验；失败抛 TEXT2SQL_RESULT_INVALID。"""

    violations: list[str] = []

    query_id = data.get("queryId")
    if not isinstance(query_id, str) or not QUERY_ID_PATTERN.fullmatch(query_id):
        violations.append("queryId must be a string matching t2s-...")

    normalized_sql = data.get("normalizedSql")
    if not isinstance(normalized_sql, str) or not normalized_sql.strip():
        violations.append("normalizedSql must be a non-empty string")

    execution_ms_raw = data.get("executionMs")
    execution_ms: int | None = None
    if (
        isinstance(execution_ms_raw, bool)
        or not isinstance(execution_ms_raw, (int, float))
        or not math.isfinite(float(execution_ms_raw))
        or execution_ms_raw < 0
    ):
        violations.append("executionMs must be a non-negative number")
    else:
        execution_ms = int(execution_ms_raw)

    columns_raw = data.get("columns")
    columns: list[dict[str, str]] = []
    families: list[str] = []
    if not isinstance(columns_raw, list) or not columns_raw:
        violations.append("columns must be a non-empty list")
    else:
        for ci, col in enumerate(columns_raw):
            if not isinstance(col, Mapping):
                violations.append(f"columns[{ci}] must be an object")
                families.append("")
                continue
            cname = col.get("name")
            ctype = col.get("type")
            if not isinstance(cname, str) or not cname.strip() or len(cname) > 128:
                violations.append(f"columns[{ci}].name must be a non-empty string (<=128)")
            if not isinstance(ctype, str) or not ctype.strip():
                violations.append(f"columns[{ci}].type must be a non-empty string")
                families.append("")
                continue
            fam = type_family(ctype)
            if fam is None:
                violations.append(f"columns[{ci}].type is not a known type family")
                families.append("")
                continue
            families.append(fam)
            if isinstance(cname, str):
                columns.append({"name": cname, "type": ctype})

    rows_raw = data.get("rows")
    rows: list[list[Any]] = []
    if not isinstance(rows_raw, (list, tuple)):
        violations.append("rows must be a two-dimensional array")
    else:
        ncols = len(columns_raw) if isinstance(columns_raw, list) else 0
        for ri, row in enumerate(rows_raw):
            if not isinstance(row, (list, tuple)):
                violations.append(f"rows[{ri}] must be an array")
                continue
            if len(row) != ncols:
                violations.append(f"rows[{ri}] has {len(row)} values, expected {ncols}")
                continue
            normalized_row: list[Any] = []
            row_ok = True
            for ci, value in enumerate(row):
                if value is None or isinstance(value, (bool, int, float, str)):
                    if isinstance(value, float) and not math.isfinite(value):
                        violations.append(f"rows[{ri}][{ci}] is non-finite number")
                        row_ok = False
                        continue
                    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > 2**63 - 1:
                        violations.append(f"rows[{ri}][{ci}] integer out of range")
                        row_ok = False
                        continue
                    fam = families[ci] if ci < len(families) else ""
                    if fam and not _cell_compatible(fam, value):
                        violations.append(
                            f"rows[{ri}][{ci}] value type is incompatible with column family {fam}"
                        )
                        row_ok = False
                        continue
                    normalized_row.append(value)
                else:
                    violations.append(f"rows[{ri}][{ci}] must be a JSON scalar or null")
                    row_ok = False
            if row_ok:
                rows.append(normalized_row)

    row_count_raw = data.get("rowCount")
    row_count: int | None = None
    if isinstance(row_count_raw, bool) or not isinstance(row_count_raw, int) or row_count_raw < 0:
        violations.append("rowCount must be a non-negative integer")
    else:
        row_count = row_count_raw
        if isinstance(rows_raw, (list, tuple)) and row_count != len(rows_raw):
            violations.append("rowCount must equal len(rows)")
        if row_count > limit:
            violations.append("rowCount must not exceed requested limit")

    truncated_raw = data.get("truncated")
    if not isinstance(truncated_raw, bool):
        violations.append("truncated must be a boolean")

    if violations:
        raise _error(
            "TEXT2SQL_RESULT_INVALID",
            RESULT_INVALID_MESSAGE,
            retryable=True,
            details={"stage": "upstream", "violations": violations[:20]},
        )

    assert isinstance(query_id, str) and execution_ms is not None and row_count is not None
    assert isinstance(normalized_sql, str) and isinstance(truncated_raw, bool)
    return query_id, columns, rows, row_count, truncated_raw, execution_ms, normalized_sql


def validate_upstream_data(
    data: Any,
    *,
    catalog: Catalog,
    limit: int,
    sent_request_id: str | None = None,
    response_request_id: str | None = None,
    http_status: int | None = 200,
) -> UpstreamResult:
    """版本门 + 结构校验（项目一适配器与注入的 ``sql_executor`` 共用）。

    先做版本门（v1.0/v1.1 返回 → ``TEXT2SQL_DATASET_MISMATCH``，非重试），再做
    ``TEXT2SQL_RESULT_INVALID`` 结构/类型族校验；错误均抛 ``Text2SQLExecutionError``。
    """

    request_id = response_request_id or sent_request_id
    if not isinstance(data, Mapping):
        raise _error(
            "TEXT2SQL_RESULT_INVALID",
            RESULT_INVALID_MESSAGE,
            retryable=True,
            http_status=http_status,
            request_id=request_id,
            details={"stage": "upstream", "violations": ["data must be an object"]},
        )
    _check_version(data, catalog, request_id)
    try:
        (
            query_id,
            columns,
            rows,
            row_count,
            truncated,
            execution_ms,
            normalized_sql,
        ) = _validate_structure(data, limit=limit)
    except Text2SQLExecutionError as exc:
        if exc.request_id is None and request_id is not None:
            exc.request_id = request_id
        if exc.http_status is None and http_status is not None:
            exc.http_status = http_status
        raise
    return UpstreamResult(
        query_id=query_id,
        columns=columns,
        rows=rows,
        row_count=row_count,
        truncated=truncated,
        execution_ms=execution_ms,
        dataset_version=catalog.dataset_version,
        data_as_of=catalog.as_of_date,
        normalized_sql=normalized_sql,
        request_id=request_id,
        http_status=http_status,
    )


def sql_query(
    *,
    token: str,
    sql: str,
    limit: int,
    request_id: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
    base_url: str | None = None,
    catalog: Catalog | None = None,
) -> UpstreamResult:
    """调用项目一 ``sql-query`` 并返回已校验的 ``UpstreamResult``。

    - ``transport``/``base_url`` 仅用于单测（``httpx.MockTransport``）；生产用默认值。
    - 版本不一致 / 结果非法 / 401 / 403 / 429 / 5xx / 网络错误均抛
      ``Text2SQLExecutionError``（不打印 token，不自动重试）。
    """

    _validate_request(token, sql, limit, request_id)
    catalog = catalog or load_catalog()
    effective_base = (base_url or settings.project_one_base_url or "").rstrip("/") + "/"
    effective_timeout = max(0.001, float(timeout))

    headers = {
        "Authorization": token,  # 裸 token；不加 Bearer
        "X-Request-Id": request_id,
        "Accept": "application/json",
    }
    payload = {"sql": sql, "limit": limit}

    try:
        with httpx.Client(
            base_url=effective_base,
            timeout=httpx.Timeout(effective_timeout),
            transport=transport,
            follow_redirects=False,
        ) as client:
            response = client.post(SQL_QUERY_PATH, json=payload, headers=headers)
    except httpx.TimeoutException as exc:
        raise _error(
            "TEXT2SQL_UPSTREAM_UNAVAILABLE",
            UNAVAILABLE_MESSAGE,
            retryable=True,
            request_id=request_id,
            details={"stage": "upstream", "kind": "timeout", "exception": type(exc).__name__},
        ) from None
    except httpx.HTTPError as exc:
        raise _error(
            "TEXT2SQL_UPSTREAM_UNAVAILABLE",
            UNAVAILABLE_MESSAGE,
            retryable=True,
            request_id=request_id,
            details={"stage": "upstream", "kind": "network", "exception": type(exc).__name__},
        ) from None

    status = response.status_code
    try:
        body_any: Any = response.json()
    except ValueError:
        body_any = None
    body = body_any if isinstance(body_any, Mapping) else None

    if body is None:
        # 非 JSON（HTML/截断等）：按 HTTP 状态映射认证/限流/不可用；不猜 SQL reason
        if status in (401, 403, 429) or status >= 500:
            raise _map_failure(
                http_status=status,
                body=None,
                retry_after=_parse_retry_after(response.headers.get("Retry-After")),
                sent_request_id=request_id,
            )
        raise _error(
            "TEXT2SQL_UPSTREAM_UNAVAILABLE",
            UNAVAILABLE_MESSAGE,
            retryable=False,
            http_status=status,
            request_id=request_id,
            details={"stage": "upstream", "kind": "non_json", "http_status": status},
        )

    body_request_id = body.get("requestId")
    response_request_id = (
        body_request_id
        if isinstance(body_request_id, str) and body_request_id.strip()
        else None
    )
    code = body.get("code")
    is_http_ok = 200 <= status < 300
    is_business_ok = isinstance(code, int) and not isinstance(code, bool) and code == 0

    if is_http_ok and is_business_ok:
        data = body.get("data")
        if not isinstance(data, Mapping):
            raise _error(
                "TEXT2SQL_UPSTREAM_UNAVAILABLE",
                UNAVAILABLE_MESSAGE,
                retryable=False,
                http_status=status,
                request_id=response_request_id or request_id,
                details={"stage": "upstream", "kind": "missing_data", "http_status": status},
            )
        return validate_upstream_data(
            data,
            catalog=catalog,
            limit=limit,
            sent_request_id=request_id,
            response_request_id=response_request_id,
            http_status=status,
        )

    raise _map_failure(
        http_status=status,
        body=body,
        retry_after=_parse_retry_after(response.headers.get("Retry-After")),
        sent_request_id=request_id,
    )


# 便于 S3/S4 从本模块直接 import 注入错误类型（定义在 models.py）
__all__ = [
    "AUTH_REQUIRED_MESSAGE",
    "DEFAULT_TIMEOUT_SECONDS",
    "MISMATCH_MESSAGE",
    "REQUEST_ID_PATTERN",
    "SQL_QUERY_PATH",
    "Text2SQLExecutionError",
    "UpstreamResult",
    "make_request_id",
    "sql_query",
    "type_family",
    "validate_upstream_data",
]
