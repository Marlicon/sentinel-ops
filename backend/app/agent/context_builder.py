"""多轮上下文构建（批次 1）。

把会话历史压成一段可放进 prompt 的上下文块：
- 最近 N 轮保留原文（每条按字符上限截断）；
- 更早的轮次压成一行摘要；
- 会话 scope 与已确认结论单独列出，供模型做指代与口径延续；
- 整体按 token 预算从旧到新丢弃，预算不够时优先牺牲更早的原文轮。

纯标准库实现，便于在没有安装项目依赖的环境里单测。
预算口径是粗估（CJK 1 字 ≈ 1 token，其余 4 字符 ≈ 1 token），
只用于"别把上下文撑爆"，不用于计费或精确裁剪。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

DEFAULT_RECENT_TURNS = 6
DEFAULT_BUDGET_TOKENS = 1800
DEFAULT_MESSAGE_CHARS = 600
DEFAULT_SUMMARY_CHARS = 80

ROLE_LABEL = {"user": "用户", "assistant": "助手", "tool": "工具"}


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：CJK 按 1 token/字，其余按 4 字符/token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def summarize(text: str, limit: int = DEFAULT_SUMMARY_CHARS) -> str:
    """压成一行：折叠空白，超长截断并加省略号。"""
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _clip(text: str, limit: int) -> str:
    flat = (text or "").strip()
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _format_scope(scope: Mapping[str, Any] | None) -> str:
    if not scope:
        return ""
    parts = [f"{k}={v}" for k, v in scope.items() if v]
    return "、".join(parts)


def merge_scope(
    scope: Mapping[str, str] | None,
    updates: Mapping[str, str | None] | None,
) -> dict[str, str]:
    """Apply explicit session scope updates; ``None`` removes a selected value."""
    merged = dict(scope or {})
    for key, value in (updates or {}).items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def build_context(
    messages: Sequence[Mapping[str, Any]] | None,
    *,
    scope: Mapping[str, Any] | None = None,
    confirmed: Iterable[str] | None = None,
    recent_turns: int = DEFAULT_RECENT_TURNS,
    budget_tokens: int = DEFAULT_BUDGET_TOKENS,
    message_chars: int = DEFAULT_MESSAGE_CHARS,
) -> dict[str, Any]:
    """构建上下文块。

    messages 按时间升序，元素至少含 role / content；空内容与未知角色会被忽略。
    返回 dict 而非字符串，便于测试与前端展示丢弃情况：
    block（可直接拼进 prompt）、recent、summaries、dropped、summaries_dropped、
    tokens、budget、truncated。

    预算约束分三层：
    1. 固定块（scope / 已确认结论 / 更早轮次摘要）最多占预算一半，给最近原文留空间；
    2. 最近轮次按 600 字截断后从新到旧装入剩余预算；
    3. 最后再按组装后的真实估算做一次兜底裁剪，保证 ``tokens <= budget``。
    """
    history = [
        {"role": m.get("role", ""), "content": (m.get("content") or "").strip()}
        for m in (messages or [])
        if m.get("role") in ROLE_LABEL and (m.get("content") or "").strip()
    ]

    if recent_turns > 0:
        older = history[:-recent_turns]
        recent = history[-recent_turns:]
    else:
        older, recent = history, []

    all_summaries = [
        f"{ROLE_LABEL[m['role']]}：{summarize(m['content'])}" for m in older
    ]
    budget = max(0, int(budget_tokens))
    fixed_cap = budget // 2
    scope_line = ""
    confirmed_lines: list[str] = []
    summary_lines: list[str] = []
    dropped = 0
    summaries_dropped = 0
    truncated = False

    scope_text = _format_scope(scope)
    if scope_text:
        candidate = f"当前会话范围：{scope_text}"
        # 极端小预算/超长 scope 时按字符裁到预算内。
        while candidate and estimate_tokens(candidate) > fixed_cap:
            candidate = candidate[:-1]
        if candidate:
            scope_line = candidate

    confirmed_list = [c for c in (confirmed or []) if c]
    for item in confirmed_list:
        candidate = "已确认结论：" + summarize(item, 60)
        if estimate_tokens("\n".join([scope_line, *confirmed_lines, candidate])) <= fixed_cap:
            confirmed_lines.append(candidate)
        else:
            break

    if all_summaries:
        selected: list[str] = []
        for line in reversed(all_summaries):
            candidate = f"- {line}"
            trial = _compose_fixed_lines(scope_line, confirmed_lines, [*selected, candidate])
            if estimate_tokens("\n".join(trial)) <= fixed_cap:
                selected.append(candidate)
            else:
                # 最新一条都装不下时直接放弃所有摘要；否则较老的自然也装不下。
                break
        selected.reverse()
        if selected:
            summary_lines = selected
        summaries_dropped = len(all_summaries) - len(selected)

    kept_reversed: list[dict[str, str]] = []
    # 先裁剪所有 recent 文本并记录是否截断，再按「最新→更早」试探装入。
    clipped_recent: list[dict[str, str]] = []
    for item in reversed(recent):
        clipped = _clip(item["content"], message_chars)
        if len(clipped) < len(item["content"]):
            truncated = True
        clipped_recent.append({"role": item["role"], "content": clipped})

    for item in clipped_recent:
        trial_reversed = [*kept_reversed, item]
        fixed = _compose_fixed_lines(scope_line, confirmed_lines, summary_lines)
        trial_block = _assemble_context_block(fixed, list(reversed(trial_reversed)))
        if estimate_tokens(trial_block) > budget:
            dropped += 1
            continue
        kept_reversed = trial_reversed
    kept = list(reversed(kept_reversed))

    fixed = _compose_fixed_lines(scope_line, confirmed_lines, summary_lines)
    block = _assemble_context_block(fixed, kept)
    # 兜底：真实估算仍超预算时，依次牺牲更早原文、更早摘要、确认结论、scope。
    while kept and estimate_tokens(block) > budget:
        kept_reversed.pop()
        kept = list(reversed(kept_reversed))
        dropped += 1
        fixed = _compose_fixed_lines(scope_line, confirmed_lines, summary_lines)
        block = _assemble_context_block(fixed, kept)
    while summary_lines and estimate_tokens(block) > budget:
        summary_lines.pop(0)
        summaries_dropped += 1
        fixed = _compose_fixed_lines(scope_line, confirmed_lines, summary_lines)
        block = _assemble_context_block(fixed, kept)
    while confirmed_lines and estimate_tokens(block) > budget:
        confirmed_lines.pop()
        fixed = _compose_fixed_lines(scope_line, confirmed_lines, summary_lines)
        block = _assemble_context_block(fixed, kept)
    while scope_line and estimate_tokens(block) > budget:
        scope_line = scope_line[:-1]
        fixed = _compose_fixed_lines(scope_line, confirmed_lines, summary_lines)
        block = _assemble_context_block(fixed, kept)
    if estimate_tokens(block) > budget:
        block = ""
        dropped += len(recent)
        summaries_dropped = len(all_summaries)
        kept = []

    return {
        "block": block,
        "recent": kept,
        "summaries": all_summaries,
        "dropped": dropped,
        "summaries_dropped": summaries_dropped,
        "truncated": truncated,
        "tokens": estimate_tokens(block),
        "budget": budget,
    }


def _compose_fixed_lines(
    scope_line: str,
    confirmed_lines: Sequence[str],
    summary_lines: Sequence[str],
) -> list[str]:
    lines: list[str] = []
    if scope_line:
        lines.append(scope_line)
    lines.extend(confirmed_lines)
    if summary_lines:
        lines.append("更早轮次摘要：")
        lines.extend(summary_lines)
    return lines


def _assemble_context_block(
    fixed_lines: Sequence[str], kept: Sequence[Mapping[str, str]]
) -> str:
    lines: list[str] = []
    if fixed_lines or kept:
        lines.append("【会话记忆】")
        lines.extend(fixed_lines)
    if kept:
        lines.append("最近对话：")
        lines.extend(f"{ROLE_LABEL[m['role']]}：{m['content']}" for m in kept)
    return "\n".join(lines)
