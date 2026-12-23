"""多轮上下文构建单测（批次 1）。被测模块只用标准库。"""

from __future__ import annotations

from app.agent.context_builder import build_context, estimate_tokens, merge_scope, summarize


def _msg(role: str, content: str) -> dict:
    return {"role": role, "content": content}


def test_empty_history_returns_empty_block():
    result = build_context([])

    assert result["block"] == ""
    assert result["recent"] == []
    assert result["dropped"] == 0


def test_recent_turns_verbatim_and_older_summarized():
    messages = [
        _msg("user", "查一下华南工单数量"),
        _msg("assistant", "华南工单 120 单"),
        _msg("user", "那华东呢"),
        _msg("assistant", "华东工单 80 单"),
    ]

    result = build_context(messages, recent_turns=2)

    assert result["recent"] == messages[2:]
    assert len(result["summaries"]) == 2
    assert "查一下华南工单数量" in result["summaries"][0]
    assert "最近对话：" in result["block"]
    assert "更早轮次摘要：" in result["block"]


def test_scope_and_confirmed_are_carried():
    result = build_context(
        [_msg("user", "那华东呢")],
        scope={"region": "华南"},
        confirmed=["根因是固件版本缺陷"],
    )

    assert "当前会话范围：region=华南" in result["block"]
    assert "已确认结论：根因是固件版本缺陷" in result["block"]


def test_merge_scope_updates_and_clears_selected_values():
    scope = merge_scope(
        {"contract_no": "CT-00001", "business_date": "2026-03-01", "region": "华南"},
        {"contract_no": "CT-00002", "business_date": None},
    )

    assert scope == {"contract_no": "CT-00002", "region": "华南"}


def test_budget_drops_oldest_recent_turns():
    messages = [_msg("user", "很长的历史消息" * 40) for _ in range(4)]

    result = build_context(messages, recent_turns=4, budget_tokens=60)

    assert result["dropped"] >= 1
    assert len(result["recent"]) < 4
    assert result["tokens"] <= result["budget"]


def test_long_message_is_clipped_and_flagged():
    result = build_context([_msg("user", "问" * 5000)], message_chars=100)

    assert result["truncated"] is True
    assert len(result["recent"][0]["content"]) <= 100


def test_unknown_roles_and_blank_content_are_ignored():
    result = build_context([
        _msg("system", "不应进入历史"),
        _msg("user", "   "),
        _msg("user", "有效问题"),
    ])

    assert len(result["recent"]) == 1
    assert result["recent"][0]["content"] == "有效问题"


def test_estimate_tokens_counts_cjk_higher_than_ascii():
    assert estimate_tokens("中文四个字") == 5
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("") == 0


def test_summarize_collapses_whitespace_and_truncates():
    assert summarize("a   b\n c") == "a b c"
    long_text = summarize("字" * 200, limit=10)
    assert len(long_text) == 10
    assert long_text.endswith("…")


def test_runtime_without_model_key_fails_explicitly():
    """单运行时收口后无密钥必须显式失败，不再返回确定性规则拼装的答案。"""
    import pytest

    from app.agent.runtime import LLM_NOT_CONFIGURED_REASON, run_task
    from app.common.errors import ApiError

    with pytest.raises(ApiError) as exc_info:
        run_task("查一下华南的工单数量")
    assert exc_info.value.reason == LLM_NOT_CONFIGURED_REASON
    assert exc_info.value.status_code == 503
