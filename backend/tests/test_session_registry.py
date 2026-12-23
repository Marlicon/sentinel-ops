"""Agent task session 归属：平台可见全部，企业会话只允许本企业；软删会话不可访问。"""

from __future__ import annotations

import pytest

from app.agent import session_registry
from app.agent.conversation import ConversationStore
from app.api import chat as chat_api


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(session_registry, "DB_PATH", tmp_path / "sessions.sqlite")
    store = ConversationStore(tmp_path / "conversations.sqlite")
    chat_api.set_store(store)
    try:
        yield store
    finally:
        chat_api.set_store(None)
        store.close()


def test_session_registry_scopes_enterprise_sessions(isolated_store):
    session_registry.register("s-1", "1")
    session_registry.register("s-1", "2")
    assert session_registry.owner("s-1") == "1"
    assert session_registry.can_access("s-1", None) is True
    assert session_registry.can_access("s-1", "1") is True
    assert session_registry.can_access("s-1", "2") is False


def test_deleted_conversation_is_denied_even_when_registered(isolated_store):
    store = isolated_store
    conversation = store.create_conversation("企业会话", tenant="1")
    cid = conversation["conversation_id"]
    store.append_message(cid, "user", "历史消息")
    session_registry.register(cid, "1")
    assert session_registry.can_access(cid, "1") is True
    assert session_registry.can_access(cid, None) is True

    assert store.delete_conversation(cid) is True

    assert session_registry.can_access(cid, "1") is False
    assert session_registry.can_access(cid, None) is False
    # 历史数据仍在，只是入口关闭
    assert len(store.list_messages(cid)) == 1


def test_tasks_only_session_is_not_mistaken_for_deleted_conversation(isolated_store):
    store = isolated_store
    deleted = store.create_conversation("已删会话", tenant="1")["conversation_id"]
    assert store.delete_conversation(deleted) is True
    session_registry.register("task-only", "1")

    # 纯 tasks 会话在 conversation 表查不到，不应被当作已删会话
    assert session_registry.can_access("task-only", None) is True
    assert session_registry.can_access("task-only", "1") is True
    assert session_registry.can_access("task-only", "2") is False
    assert session_registry.can_access(deleted, "1") is False


def test_active_unregistered_conversation_falls_back_to_tenant(isolated_store):
    store = isolated_store
    cid = store.create_conversation("企业会话", tenant="2")["conversation_id"]

    assert session_registry.can_access(cid, "2") is True
    assert session_registry.can_access(cid, "1") is False
    assert session_registry.can_access(cid, None) is True
