"""会话存储单测（批次 1）。

被测模块只用标准库，数据库落在 tmp_path，不触碰 data/ 下的运行产物。
"""

from __future__ import annotations

import sqlite3

import pytest

from app.agent.conversation import ConversationStore


def _set_times(store: ConversationStore, conversation_id: str, updated_at: str, created_at: str):
    """直接改时间戳，验证按 updated_at/created_at 的确定性排序。"""
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE conversation SET updated_at=?, created_at=? WHERE conversation_id=?",
            (updated_at, created_at, conversation_id),
        )


def _ids(items: list[dict]) -> list[str]:
    return [item["conversation_id"] for item in items]


def test_create_conversation_and_list(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")

    conv = store.create_conversation("华南工单排查")

    assert conv["conversation_id"].startswith("conv-")
    # 会话 ID 同时作为 agent session_id，跨轮状态靠它串起来
    assert conv["session_id"] == conv["conversation_id"]
    assert conv["turn"] == 0
    assert store.list_conversations()[0]["title"] == "华南工单排查"


def test_conversations_are_scoped_by_tenant(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    own = store.create_conversation("企业一", tenant="1")
    other = store.create_conversation("企业二", tenant="2")

    assert [item["conversation_id"] for item in store.list_conversations(tenant="1")] == [
        own["conversation_id"]
    ]
    assert store.get_conversation(other["conversation_id"], tenant="1") is None
    assert store.get_conversation(other["conversation_id"], tenant=None) is not None


def test_existing_conversation_table_gets_tenant_column(tmp_path):
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE conversation (conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL, "
            "session_id TEXT NOT NULL, thread_id TEXT, turn INTEGER NOT NULL DEFAULT 0, "
            "status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO conversation VALUES('conv-old','old','conv-old',NULL,0,'active','2025-01-01','2025-01-01')"
        )
    store = ConversationStore(db)
    assert store.get_conversation("conv-old")["tenant"] == "platform"


def test_messages_keep_order_and_survive_reopen(tmp_path):
    db = tmp_path / "conv.sqlite"
    store = ConversationStore(db)
    cid = store.create_conversation()["conversation_id"]
    store.append_message(cid, "user", "为什么华南工单激增")
    store.append_message(cid, "assistant", "已定位到固件版本", meta={"execution_mode": "agentic"})
    store.close()

    reopened = ConversationStore(db)
    messages = reopened.list_messages(cid)

    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert [m["seq"] for m in messages] == [1, 2]
    assert messages[1]["meta"] == {"execution_mode": "agentic"}
    assert messages[0]["status"] == "done"


def test_next_turn_allocates_thread_id(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    cid = store.create_conversation()["conversation_id"]

    assert store.next_turn(cid) == 1
    assert store.next_turn(cid) == 2

    conv = store.get_conversation(cid)
    assert conv["turn"] == 2
    # thread_id 格式必须与 agentic_graph.thread_id_for 一致，否则 HITL 恢复找不到中断线程
    assert conv["thread_id"] == f"{cid}-turn2"


def test_next_turn_on_unknown_conversation_raises(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")

    with pytest.raises(KeyError):
        store.next_turn("conv-not-exist")


def test_update_message_status_and_content(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    cid = store.create_conversation()["conversation_id"]
    message = store.append_message(cid, "assistant", "", status="running")

    updated = store.update_message(message["message_id"], content="已完成", status="done")

    assert updated["content"] == "已完成"
    assert updated["status"] == "done"
    assert store.get_message(message["message_id"])["status"] == "done"


def test_artifacts_linked_to_message(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    cid = store.create_conversation()["conversation_id"]
    message = store.append_message(cid, "assistant", "草案已生成", status="awaiting_approval")

    store.append_artifact(
        cid, message["message_id"], "plan", "整改草案",
        payload={"digest": "abc123", "actions": ["核对固件版本"]},
        evidence_refs=["service_ticket#TK-1"],
    )

    artifacts = store.list_artifacts(cid)
    assert len(artifacts) == 1
    assert artifacts[0]["type"] == "plan"
    assert artifacts[0]["message_id"] == message["message_id"]
    assert artifacts[0]["payload"]["digest"] == "abc123"
    assert artifacts[0]["evidence_refs"] == ["service_ticket#TK-1"]


def test_list_conversations_is_isolated_per_store(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    first = store.create_conversation("第一条")["conversation_id"]
    store.append_message(first, "user", "消息只属于第一条")

    assert store.list_messages(first)
    assert store.list_conversations()[0]["conversation_id"] == first


def test_list_conversations_paginates_with_stable_order(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    for cid in ("conv-a", "conv-b", "conv-c", "conv-d", "conv-e"):
        store.create_conversation(f"会话 {cid}", conversation_id=cid)
    _set_times(store, "conv-a", "2026-01-01T00:00:00", "2026-01-01T00:00:00")
    _set_times(store, "conv-b", "2026-01-03T00:00:00", "2026-01-01T00:00:00")
    _set_times(store, "conv-c", "2026-01-02T00:00:00", "2026-01-03T00:00:00")
    _set_times(store, "conv-d", "2026-01-02T00:00:00", "2026-01-02T00:00:00")
    _set_times(store, "conv-e", "2026-01-02T00:00:00", "2026-01-02T00:00:00")

    expected = ["conv-b", "conv-c", "conv-e", "conv-d", "conv-a"]
    assert _ids(store.list_conversations()) == expected
    assert _ids(store.list_conversations(limit=2, offset=0)) == expected[0:2]
    assert _ids(store.list_conversations(limit=2, offset=2)) == expected[2:4]
    assert _ids(store.list_conversations(limit=2, offset=4)) == expected[4:5]
    assert store.list_conversations(limit=2, offset=5) == []
    assert store.count_conversations() == 5


def test_search_matches_title_and_message_content_case_insensitively(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    by_title = store.create_conversation("Firmware 升级排查", tenant="1")["conversation_id"]
    by_message = store.create_conversation("普通会话", tenant="1")["conversation_id"]
    store.append_message(by_message, "user", "请查 FIRMWARE 版本分布")
    store.append_message(by_message, "assistant", "固件版本集中在 V2.3")
    other_tenant = store.create_conversation("Firmware 别家会话", tenant="2")["conversation_id"]
    deleted = store.create_conversation("待删 Firmware 会话", tenant="1")["conversation_id"]
    store.append_message(deleted, "user", "待删会话里的固件版本关键词")
    assert store.delete_conversation(deleted) is True

    assert set(_ids(store.list_conversations(query="firmware", tenant="1"))) == {
        by_title, by_message,
    }
    assert store.count_conversations(query="firmware", tenant="1") == 2
    assert store.count_conversations(query="firmware") == 3
    assert other_tenant not in _ids(store.list_conversations(query="firmware", tenant="1"))
    # 消息内容命中；删除会话的标题与消息都不再被搜到
    assert _ids(store.list_conversations(query="固件版本", tenant="1")) == [by_message]
    assert store.count_conversations(query="固件版本", tenant="1") == 1
    assert store.list_conversations(query="待删", tenant="1") == []
    assert store.count_conversations(query="待删", tenant="1") == 0
    assert store.list_conversations(query="固件版本关键词", tenant="1") == []
    assert store.list_conversations(query="不存在的关键词") == []
    assert store.count_conversations(query="不存在的关键词") == 0


def test_search_escapes_like_wildcards(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    pct = store.create_conversation("折扣 100% 达成")["conversation_id"]
    underscore = store.create_conversation("file_name 报表")["conversation_id"]
    backslash = store.create_conversation(r"路径 C:\temp\a")["conversation_id"]
    message_only = store.create_conversation("普通会话")["conversation_id"]
    store.append_message(message_only, "user", "命中率 50% 以及 a_b")
    plain = store.create_conversation("别的标题")["conversation_id"]
    store.append_message(plain, "user", "没有特殊字符")

    assert _ids(store.list_conversations(query="100%")) == [pct]
    assert _ids(store.list_conversations(query="50%")) == [message_only]
    assert set(_ids(store.list_conversations(query="%"))) == {pct, message_only}
    assert store.count_conversations(query="%") == 2
    assert set(_ids(store.list_conversations(query="_"))) == {underscore, message_only}
    assert store.count_conversations(query="_") == 2
    assert _ids(store.list_conversations(query="a_b")) == [message_only]
    assert _ids(store.list_conversations(query="\\")) == [backslash]
    assert _ids(store.list_conversations(query="C:\\temp")) == [backslash]
    assert store.count_conversations(query="\\") == 1
    # 带通配符的字面量不能退化成匹配所有会话
    assert store.list_conversations(query="不存在%") == []
    assert store.list_conversations(query="不存在_") == []


def test_soft_delete_hides_conversation_but_keeps_history(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    keep = store.create_conversation("保留会话")["conversation_id"]
    gone = store.create_conversation("待删 100% 会话")["conversation_id"]
    message = store.append_message(gone, "user", "待删消息关键词")
    artifact = store.append_artifact(
        gone, message["message_id"], "evidence", "证据", payload={"k": "v"}
    )
    store.append_event(gone, message["message_id"], "done", {"status": "done"})

    # 跨租户删除不生效
    assert store.delete_conversation(gone, tenant="other") is False
    assert store.is_deleted(gone) is False
    assert store.delete_conversation(gone) is True
    assert store.delete_conversation(gone) is False
    assert store.get_conversation(gone) is None
    assert store.is_deleted(gone) is True
    assert store.is_deleted(keep) is False
    assert store.is_deleted("conv-not-exist") is False
    assert _ids(store.list_conversations()) == [keep]
    assert store.count_conversations() == 1
    assert store.list_conversations(query="待删") == []
    assert store.list_conversations(query="待删消息关键词") == []
    assert store.count_conversations(query="待删消息关键词") == 0
    assert store.rename_conversation(gone, "复活") is None
    assert store.get_conversation(gone) is None
    with pytest.raises(KeyError):
        store.next_turn(gone)

    # 软删只改状态：消息、工件、事件历史都还在，原始行也保留标题
    assert [m["message_id"] for m in store.list_messages(gone)] == [message["message_id"]]
    assert store.list_artifacts(gone)[0]["artifact_id"] == artifact["artifact_id"]
    assert [event["event"] for event in store.list_events(gone, message["message_id"])] == ["done"]
    with sqlite3.connect(store.path) as conn:
        row = conn.execute(
            "SELECT status, title FROM conversation WHERE conversation_id=?", (gone,)
        ).fetchone()
    assert row == ("deleted", "待删 100% 会话")


def test_rename_conversation_updates_title_and_scopes_by_tenant(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    own = store.create_conversation("旧标题", tenant="1")["conversation_id"]
    other = store.create_conversation("别家会话", tenant="2")["conversation_id"]
    _set_times(store, own, "2025-01-01T00:00:00", "2025-01-01T00:00:00")

    renamed = store.rename_conversation(own, "新标题", tenant="1")

    assert renamed is not None
    assert renamed["conversation_id"] == own
    assert renamed["title"] == "新标题"
    assert renamed["created_at"] == "2025-01-01T00:00:00"
    assert renamed["updated_at"] != "2025-01-01T00:00:00"
    assert store.get_conversation(own)["title"] == "新标题"

    # 跨租户/不存在都返回 None 且不改数据
    assert store.rename_conversation(own, "越权修改", tenant="2") is None
    assert store.get_conversation(own)["title"] == "新标题"
    assert store.rename_conversation(other, "越权修改", tenant="1") is None
    assert store.get_conversation(other)["title"] == "别家会话"
    assert store.rename_conversation("conv-missing", "无此会话") is None

    # set_title 保持兼容
    store.set_title(own, "自动生成的标题")
    assert store.get_conversation(own)["title"] == "自动生成的标题"


def test_list_and_count_respect_safe_pagination_bounds(tmp_path):
    store = ConversationStore(tmp_path / "conv.sqlite")
    for index in range(105):
        store.create_conversation(f"批量会话{index}")

    assert store.count_conversations() == 105
    assert len(store.list_conversations(limit=1000)) == 100
    assert len(store.list_conversations(limit=100)) == 100
    assert store.list_conversations(limit=0) == []
    assert store.list_conversations(limit=-3) == []
    first_page = store.list_conversations(limit=2)
    assert len(first_page) == 2
    assert store.list_conversations(limit=2, offset=-5) == first_page
    assert store.list_conversations(limit=2, offset=105) == []
    assert store.list_conversations(limit=2, offset=1000) == []
