"""把工具返回值压到模型上下文上限，同时保证吐给模型的是合法 JSON。

旧实现是 ``json.dumps(result)[:limit]``：一旦超限就会截在中途，模型拿到半个
字符串，既无法稳定解析，也容易把残缺字段当成事实。这里按字段递归收缩字符串
与列表，始终返回可解析对象；原始结果仍由工具层/hook 用于证据校验。
"""

from __future__ import annotations

import json
from typing import Any


def _shrink(value: Any, *, max_str: int, max_items: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= max_str else value[: max_str - 1] + "…"
    if isinstance(value, dict):
        return {key: _shrink(item, max_str=max_str, max_items=max_items) for key, item in value.items()}
    if isinstance(value, list):
        return [_shrink(item, max_str=max_str, max_items=max_items) for item in value[:max_items]]
    return value


def fit_tool_result(result: Any, limit: int) -> str:
    """返回长度不超过 limit 的 JSON 文本；超限时带 ``_truncated=True``。

    优先保留全部顶层结构、逐步缩短长字符串/长列表；极端小的预算下只保留关键
    元数据和一个预览字段。任何情况下返回值都可被 ``json.loads`` 解析。
    """
    limit = max(160, int(limit))
    full = json.dumps(result, ensure_ascii=False)
    if len(full) <= limit:
        return full

    for max_str, max_items in ((1000, 20), (500, 10), (240, 5), (120, 3), (60, 2)):
        shrunk = _shrink(result, max_str=max_str, max_items=max_items)
        if isinstance(shrunk, dict):
            shrunk["_truncated"] = True
        text = json.dumps(shrunk, ensure_ascii=False)
        if len(text) <= limit:
            return text

    metadata_keys = (
        "ok", "status", "reason", "traceId", "raw_ref", "row_count", "hit_count",
        "total", "error_code", "error_reason", "query_id",
    )
    compact: dict[str, Any] = {"_truncated": True}
    if isinstance(result, dict):
        for key in metadata_keys:
            if key in result:
                compact[key] = _shrink(result[key], max_str=160, max_items=5)
    text = _pack_preview(full, compact, limit)
    if text is not None:
        return text
    # 最后保底：哪怕元数据字段也过长，至少输出一个可解析的截断标记。
    return _pack_preview(full, {"_truncated": True}, limit) or json.dumps(
        {"_truncated": True}, ensure_ascii=False
    )


def _pack_preview(full: str, payload: dict[str, Any], limit: int) -> str | None:
    """在 JSON 转义后仍不超 limit 的前提下，塞入最长的原文字符串前缀。"""
    candidate = {**payload, "preview": ""}
    if len(json.dumps(candidate, ensure_ascii=False)) > limit:
        return None
    low, high = 0, min(len(full), 2000)
    best = {**payload, "preview": ""}
    while low <= high:
        mid = (low + high) // 2
        trial = {**payload, "preview": full[:mid]}
        if len(json.dumps(trial, ensure_ascii=False)) <= limit:
            best = trial
            low = mid + 1
        else:
            high = mid - 1
    return json.dumps(best, ensure_ascii=False)
