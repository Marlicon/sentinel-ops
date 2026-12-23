"""query_database 工具层：把 Text2SQL 核心结果收敛成模型可读的紧凑工具视图。

完整结果（rows/attempts/usage 等）只进 ``ToolContext.sql_results`` → ``TaskAnswer`` →
``sql_result`` 工件卡；主模型只看有界的预览，避免 4000 字符上限截坏 JSON。
"""

from __future__ import annotations

import json
from typing import Any

from app.common.errors import new_trace_id
from app.config import settings
from app.tools.schema import QueryDatabaseArgs

MAX_MODEL_PREVIEW_CHARS = 3000
MAX_PREVIEW_ROWS = 8
MAX_CELL_CHARS = 160


def _slim(value: Any, limit: int = MAX_CELL_CHARS) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _compact_preview(full: dict[str, Any]) -> dict[str, Any]:
    """只保留模型叙述需要的字段；完整数据留在 sql_results。"""
    status = str(full.get("status") or "failed")
    columns = [
        {"name": str(col.get("name") or ""), "type": str(col.get("type") or "")}
        for col in (full.get("columns") or [])
        if isinstance(col, dict)
    ]
    preview_rows = [
        [_slim(cell) for cell in row]
        for row in (full.get("rows") or [])[:MAX_PREVIEW_ROWS]
        if isinstance(row, list)
    ]
    error = full.get("error") if isinstance(full.get("error"), dict) else None
    payload: dict[str, Any] = {
        "ok": status in {"answered", "clarify", "refused"},
        "status": status,
        "sql": _slim(full.get("sql") or "", 900),
        "columns": columns,
        "preview_rows": preview_rows,
        "preview_row_count": len(preview_rows),
        "row_count": int(full.get("row_count") or 0),
        "truncated": bool(full.get("truncated")),
        "query_id": full.get("query_id"),
        "dataset_version": full.get("dataset_version"),
        "data_as_of": full.get("data_as_of"),
        "execution_ms": full.get("execution_ms"),
        "attempt_count": len(full.get("attempts") or []),
        "message": str(full.get("message") or ""),
        "question": str(full.get("question") or ""),
        "traceId": new_trace_id(),
    }
    if error:
        payload["error_code"] = error.get("code")
        payload["reason"] = error.get("code")
        payload["retryable"] = bool(error.get("retryable"))
    if status == "answered":
        payload["note"] = (
            "完整结果已写入 sql_result 工件；你只看到前若干行预览。"
            "回答要基于这些返回数据并写清口径，不要编造未返回的行；"
            "若 truncated=true 请说明结果被截断。"
        )
    elif status == "clarify":
        payload["note"] = "Text2SQL 需要澄清；请把 message/question 转述给用户，不要换说法反复调用。"
    elif status == "refused":
        payload["note"] = "Text2SQL 拒绝了该问题；请向用户说明边界，不要绕过或编造结果。"
    else:
        payload["note"] = "查询服务未完成（技术失败）；不要编造结果，也不要自行降级到本地快照。"
    return payload


def _fit_chars(payload: dict[str, Any], limit: int = MAX_MODEL_PREVIEW_CHARS) -> dict[str, Any]:
    """迭代收缩预览，保证 json.dumps 不越过上限（不把 JSON 截坏）。"""
    def size(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False))

    out = dict(payload)
    while size(out) > limit:
        rows = list(out.get("preview_rows") or [])
        if len(rows) > 2:
            out["preview_rows"] = rows[:-1]
            out["preview_row_count"] = len(out["preview_rows"])
            continue
        if rows:
            trimmed = [[str(c)[:60] if isinstance(c, str) else c for c in row] for row in rows]
            if trimmed != rows:
                out["preview_rows"] = trimmed
                continue
        if len(str(out.get("message") or "")) > 240:
            out["message"] = str(out["message"])[:239] + "…"
            continue
        if len(str(out.get("note") or "")) > 120:
            out["note"] = str(out["note"])[:119] + "…"
            continue
        break
    return out


def execute_query_database(args: QueryDatabaseArgs, context: Any) -> dict:
    """调用 Text2SQL 核心并把完整结果写入上下文；不自行访问项目一。"""
    from app.text2sql.service import run_text2sql

    token = getattr(context, "project_one_token", None) or ""
    try:
        result = run_text2sql(
            question=args.question,
            limit=args.limit,
            token=token,
            model_fn=getattr(context, "text2sql_model_fn", None),
            sql_executor=getattr(context, "text2sql_sql_executor", None),
            deadline_seconds=settings.text2sql_deadline_seconds,
            cancel_probe=getattr(context, "cancel_probe", None),
        )
        full = result.model_dump(mode="json") if hasattr(result, "model_dump") else dict(result)
    except Exception as exc:  # noqa: BLE001 - 工具层永不向主循环抛异常
        return {
            "ok": False,
            "status": "failed",
            "reason": f"TEXT2SQL_INTERNAL_ERROR: {type(exc).__name__}",
            "message": "数据查询服务暂时不可用，请稍后重试或改用指标查询工具。",
            "retryable": False,
            "attempt_count": 0,
            "traceId": new_trace_id(),
        }
    # 完整结果（含 rows/attempts/usage）供工件卡展示；技术失败不产卡。
    if full.get("status") in {"answered", "clarify", "refused"}:
        context.sql_results.append(full)
        usage = full.get("usage") if isinstance(full.get("usage"), dict) else {}
        context.inner_prompt_tokens = int(
            getattr(context, "inner_prompt_tokens", 0) or 0
        ) + int(usage.get("prompt_tokens") or 0)
        context.inner_completion_tokens = int(
            getattr(context, "inner_completion_tokens", 0) or 0
        ) + int(usage.get("completion_tokens") or 0)
    return _fit_chars(_compact_preview(full))
