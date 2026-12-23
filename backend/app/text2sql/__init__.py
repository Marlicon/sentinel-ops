"""Text2SQL 核心包（S1/S2）：catalog、确定性 schema linking、prompt、sqlglot 预检、项目一适配、单轮编排。

S3/S4 只需要::

    from app.text2sql import run_text2sql, Text2SQLResult, Text2SQLExecutionError
    from app.text2sql.service import run_text2sql          # 等价
    from app.text2sql.project_one import sql_query          # 默认项目一适配器
    from app.text2sql.precheck import precheck_sql          # 预检（可选）

完整契约见 ``app/text2sql/README.md``。
"""

from app.text2sql.catalog import (
    Catalog,
    CatalogError,
    CatalogTable,
    catalog_digest,
    clear_catalog_cache,
    load_catalog,
)
from app.text2sql.models import (
    ERROR_CODES,
    MISSING_VALUES,
    REFUSAL_CODES,
    PrecheckResult,
    Text2SQLAttempt,
    Text2SQLError,
    Text2SQLExecutionError,
    Text2SQLResult,
    Text2SQLUsage,
    UpstreamResult,
)
from app.text2sql.precheck import precheck_sql, safe_feedback
from app.text2sql.project_one import make_request_id, sql_query, validate_upstream_data
from app.text2sql.prompts import PROMPT_VERSION, build_messages, build_system_prompt
from app.text2sql.schema_linker import LinkResult, link_question
from app.text2sql.service import run_text2sql

__all__ = [
    "ERROR_CODES",
    "MISSING_VALUES",
    "PROMPT_VERSION",
    "REFUSAL_CODES",
    "Catalog",
    "CatalogError",
    "CatalogTable",
    "LinkResult",
    "PrecheckResult",
    "Text2SQLAttempt",
    "Text2SQLError",
    "Text2SQLExecutionError",
    "Text2SQLResult",
    "Text2SQLUsage",
    "UpstreamResult",
    "build_messages",
    "build_system_prompt",
    "catalog_digest",
    "clear_catalog_cache",
    "link_question",
    "load_catalog",
    "make_request_id",
    "precheck_sql",
    "run_text2sql",
    "safe_feedback",
    "sql_query",
    "validate_upstream_data",
]
