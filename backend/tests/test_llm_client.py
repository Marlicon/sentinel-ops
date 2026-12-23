from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.llm import client as llm_client
from app.llm.client import LlmCallError


def _chunk(*, content=None, tool_calls=None):
    return SimpleNamespace(
        model="mock-model",
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=content, tool_calls=tool_calls or [])
            )
        ],
        usage=None,
    )


def test_streaming_chat_emits_text_and_assembles_tool_calls(monkeypatch):
    first_tool_delta = SimpleNamespace(
        index=0,
        id="call-1",
        function=SimpleNamespace(name="query_", arguments='{"metric_id":'),
    )
    second_tool_delta = SimpleNamespace(
        index=0,
        id=None,
        function=SimpleNamespace(name="metric", arguments='"ticket_count"}'),
    )
    chunks = iter([
        _chunk(content="正在"),
        _chunk(content="查询"),
        _chunk(tool_calls=[first_tool_delta]),
        _chunk(tool_calls=[second_tool_delta]),
    ])
    create_calls = []
    completions = SimpleNamespace(
        create=lambda **kwargs: create_calls.append(kwargs) or chunks
    )
    monkeypatch.setattr(
        llm_client,
        "_client",
        lambda: SimpleNamespace(chat=SimpleNamespace(completions=completions)),
    )
    monkeypatch.setattr(llm_client, "_candidate_models", lambda: ["mock-model"])
    deltas = []

    response = llm_client._create_streaming_with_fallback(
        lambda model, with_temperature: {"model": model},
        "agent",
        deltas.append,
    )

    assert create_calls[0]["stream"] is True
    assert deltas == ["正在", "查询"]
    assert response.text == "正在查询"
    assert response.tool_calls[0].id == "call-1"
    assert response.tool_calls[0].name == "query_metric"
    assert response.tool_calls[0].arguments == '{"metric_id":"ticket_count"}'


def test_streaming_failure_after_visible_text_does_not_retry(monkeypatch):
    calls = []

    def create(**kwargs):
        calls.append(kwargs)

        def partial():
            yield _chunk(content="部分内容")
            raise RuntimeError("connection lost")

        return partial()

    completions = SimpleNamespace(create=create)
    monkeypatch.setattr(
        llm_client,
        "_client",
        lambda: SimpleNamespace(chat=SimpleNamespace(completions=completions)),
    )
    monkeypatch.setattr(llm_client, "_candidate_models", lambda: ["primary", "fallback"])
    deltas = []

    with pytest.raises(LlmCallError, match="避免重复内容"):
        llm_client._create_streaming_with_fallback(
            lambda model, with_temperature: {"model": model},
            "agent",
            deltas.append,
        )

    assert deltas == ["部分内容"]
    assert len(calls) == 1


def test_opencode_go_client_sends_session_and_user_agent(monkeypatch):
    captured: dict = {}

    def fake_openai(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(llm_client, "OpenAI", fake_openai)
    monkeypatch.setattr(llm_client.settings, "llm_base_url", "https://opencode.ai/inference/go/v1")
    monkeypatch.setattr(llm_client.settings, "llm_session_id", "test-session")
    llm_client._client.cache_clear()
    try:
        llm_client._client()
    finally:
        llm_client._client.cache_clear()
    assert captured["default_headers"]["x-opencode-session"] == "test-session"
    assert captured["default_headers"]["User-Agent"]


def test_other_openai_compatible_provider_gets_no_opencode_headers(monkeypatch):
    captured: dict = {}

    def fake_openai(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(llm_client, "OpenAI", fake_openai)
    monkeypatch.setattr(llm_client.settings, "llm_base_url", "https://example.invalid/v1")
    llm_client._client.cache_clear()
    try:
        llm_client._client()
    finally:
        llm_client._client.cache_clear()
    assert captured["default_headers"] is None
