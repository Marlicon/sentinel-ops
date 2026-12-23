"""多跳查询分解：先规则切分，配置了模型时允许 LLM 分解并从规则兜底。

检索侧只需要「若干独立子查询」；合并与覆盖约束在 ``chunk_retriever`` 内完成。
规则刻意保守：只在问号/分号或明确的联合连接词处拆分，避免把
“数据导出与共享”这类术语拆坏。
"""

from __future__ import annotations

import json
import re
from typing import Any

_SPLIT_RE = re.compile(r"[?？]+|[;；]+|\n+")
_QUESTION_CUES = ("多少", "什么", "哪些", "如何", "怎么", "多久", "几天", "是否", "有没有", "能否", "为什么", "哪里", "谁", "哪份")
_CONNECTORS = ("以及", "并且", "另外", "此外", "同时")
_LLM_SYSTEM = """你是检索查询分解器。用户的问题可能同时问了多件事，请把它拆成 2-4 个可独立检索的子问题。
要求：保留原问题的领域词、合同/制度名称、版本日期、数值与专有名词；不要回答问题；不要添加新事实。
只输出 JSON：{"subqueries": ["子问题 1", "子问题 2"]}。如果本来只有一个问题，输出 {"subqueries": ["原问题"]}。"""


def _clean(part: str) -> str:
    return part.strip().strip("，,。.!！?？ ").strip()


def rule_decompose(query: str, *, max_subqueries: int = 4) -> list[str]:
    """按问句边界/明确连接词拆分；不足两个有意义子句时返回空列表。"""
    q = " ".join(str(query or "").split())
    if not q:
        return []
    raw = [_clean(part) for part in _SPLIT_RE.split(q)]
    parts = [part for part in raw if len(part) >= 5]
    if len(parts) <= 1:
        # “X 以及 Y 分别是什么”这类单一问号联合问句：仅在有明确疑问词且
        # 两侧都足够长时拆。老评测里“合同服务费总额以及收费安排是什么？”
        # 左侧只有 7 个字符，因此不会被误拆。
        for connector in _CONNECTORS:
            if connector not in q:
                continue
            left, right = q.split(connector, 1)
            left, right = _clean(left), _clean(right)
            if (
                len(left) >= 8
                and len(right) >= 8
                and any(cue in right for cue in _QUESTION_CUES)
            ):
                parts = [left, right]
                break
    if len(parts) <= 1:
        return []
    if len(parts) > max_subqueries:
        parts = parts[: max_subqueries - 1] + [" ".join(parts[max_subqueries - 1 :])]
    return parts


def llm_decompose(query: str, *, model_fn: Any | None = None) -> list[str] | None:
    """可选 LLM 分解；未配置密钥/被关闭/输出非法时返回 None，调用方退回规则。"""
    if model_fn is None:
        try:
            from app.llm.client import chat_or_none
        except Exception:  # noqa: BLE001 - pragma: no cover - 可选依赖
            return None
        response = chat_or_none(
            _LLM_SYSTEM,
            json.dumps({"query": query}, ensure_ascii=False),
            feature="rerank",
            json_mode=True,
            max_tokens=500,
        )
    else:
        try:
            response = model_fn(_LLM_SYSTEM, query)
        except Exception:  # noqa: BLE001 - 分解失败必须退回规则
            return None
    if response is None:
        return None
    text = getattr(response, "text", response if isinstance(response, str) else "")
    try:
        data = json.loads(text[text.find("{"): text.rfind("}") + 1]) if isinstance(text, str) else {}
    except (ValueError, TypeError):
        return None
    parts = data.get("subqueries") if isinstance(data, dict) else None
    if not isinstance(parts, list):
        return None
    cleaned = [_clean(str(part)) for part in parts if str(part).strip()]
    cleaned = [part for part in cleaned if len(part) >= 4]
    # 单子句等价于原问题：视为没有分解，交给调用方走单查询路径
    if len(cleaned) < 2 or len(cleaned) > 4:
        return None
    return cleaned


def decompose_query(
    query: str,
    *,
    use_llm: bool = False,
    model_fn: Any | None = None,
) -> tuple[list[str], str]:
    """返回 (子查询列表, 方式)。方式取 rule / llm / none。"""
    if use_llm:
        llm_parts = llm_decompose(query, model_fn=model_fn)
        if llm_parts:
            return llm_parts, "llm"
    rule_parts = rule_decompose(query)
    if rule_parts:
        return rule_parts, "rule"
    return [], "none"
