"""会话管理 API：搜索分页、重命名、软删除、并发互斥与租户隔离。"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.agent import session_registry
from app.agent.conversation import ConversationStore
from app.agent.run_lock import run_lock
from app.agent.run_state import run_state_store
from app.api import chat as chat_api
from app.config import settings
from app.domain.agent import AgentState, RunStatus, TaskAnswer
from app.domain.router import TaskType
from app.security import sessions

API = "/api/v1/chat"


@pytest.fixture
def chat_store(tmp_path):
    store = ConversationStore(tmp_path / "conversations.sqlite")
    chat_api.set_store(store)
    run_lock.reset()
    try:
        yield store
    finally:
        run_lock.reset()
        chat_api.set_store(None)
        store.close()


def _create(client: TestClient, title: str = "测试会话", **kwargs) -> dict:
    response = client.post(f"{API}/conversations", json={"title": title}, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _set_times(
    store: ConversationStore, conversation_id: str, updated_at: str, created_at: str | None = None
) -> None:
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE conversation SET updated_at=?, created_at=? WHERE conversation_id=?",
            (updated_at, created_at or updated_at, conversation_id),
        )


def _state(session_id: str) -> AgentState:
    return AgentState(
        session_id=session_id,
        trace_id="trace-1",
        turn_id=1,
        user_text="查一下华南工单",
        status=RunStatus.DONE,
        task_type=TaskType.DIAGNOSE,
        answer=TaskAnswer(
            task_type=TaskType.DIAGNOSE,
            headline="已定位根因",
            narrative="根因：固件版本缺陷",
        ),
    )


def test_list_conversations_returns_pagination_metadata(client: TestClient, chat_store):
    created_ids: list[str] = []
    for index in range(5):
        conversation = _create(client, f"分页会话{index}")
        created_ids.append(conversation["conversation_id"])
        _set_times(chat_store, conversation["conversation_id"], f"2026-03-0{index + 1}T10:00:00")
    expected = list(reversed(created_ids))

    first = client.get(f"{API}/conversations", params={"limit": 2, "offset": 0})
    assert first.status_code == 200, first.text
    payload = first.json()["data"]
    assert set(payload) == {"items", "total", "limit", "offset", "has_more"}
    assert [item["conversation_id"] for item in payload["items"]] == expected[0:2]
    assert payload["total"] == 5
    assert payload["limit"] == 2
    assert payload["offset"] == 0
    assert payload["has_more"] is True

    second = client.get(f"{API}/conversations", params={"limit": 2, "offset": 2}).json()["data"]
    assert [item["conversation_id"] for item in second["items"]] == expected[2:4]
    assert second["total"] == 5
    assert second["offset"] == 2
    assert second["has_more"] is True

    last = client.get(f"{API}/conversations", params={"limit": 2, "offset": 4}).json()["data"]
    assert [item["conversation_id"] for item in last["items"]] == expected[4:5]
    assert last["has_more"] is False

    beyond = client.get(f"{API}/conversations", params={"limit": 2, "offset": 5}).json()["data"]
    assert beyond["items"] == []
    assert beyond["total"] == 5
    assert beyond["has_more"] is False

    # 旧调用方式（不带参数）保持兼容，默认第一页 limit=20
    default = client.get(f"{API}/conversations").json()["data"]
    assert default["limit"] == 20
    assert default["offset"] == 0
    assert default["total"] == 5
    assert default["has_more"] is False
    assert [item["conversation_id"] for item in default["items"]] == expected


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": -1},
        {"offset": -1},
        {"q": "x" * 81},
    ],
)
def test_list_conversations_rejects_out_of_range_params(
    client: TestClient, chat_store, params
):
    response = client.get(f"{API}/conversations", params=params)
    assert response.status_code == 422


def test_list_search_matches_title_and_message_and_hides_deleted(client: TestClient, chat_store):
    by_title = _create(client, "Firmware 升级排查")
    by_message = _create(client, "普通会话")
    chat_store.append_message(by_message["conversation_id"], "user", "请查 FIRMWARE 版本分布")
    chat_store.append_message(by_message["conversation_id"], "assistant", "固件版本集中在 V2.3")
    deleted = _create(client, "待删除 Firmware 会话")
    chat_store.append_message(
        deleted["conversation_id"], "user", "待删除会话里的固件版本关键词"
    )
    assert client.delete(f"{API}/conversations/{deleted['conversation_id']}").status_code == 200
    percent = _create(client, "折扣 100% 达成")
    underscore = _create(client, "file_name 报表")

    found = client.get(f"{API}/conversations", params={"q": "firmware"}).json()["data"]
    assert {item["conversation_id"] for item in found["items"]} == {
        by_title["conversation_id"],
        by_message["conversation_id"],
    }
    assert found["total"] == 2
    assert found["has_more"] is False

    # 消息内容命中；搜索词大小写不敏感
    content_hit = client.get(f"{API}/conversations", params={"q": "固件版本"}).json()["data"]
    assert [item["conversation_id"] for item in content_hit["items"]] == [
        by_message["conversation_id"]
    ]
    assert content_hit["total"] == 1

    # 删除后的标题与消息内容都不再被搜到
    for keyword in ("待删除", "固件版本关键词"):
        gone = client.get(f"{API}/conversations", params={"q": keyword}).json()["data"]
        assert gone["items"] == []
        assert gone["total"] == 0

    # % / _ 按字面量匹配，不退化成通配所有会话
    pct_hit = client.get(f"{API}/conversations", params={"q": "100%"}).json()["data"]
    assert [item["conversation_id"] for item in pct_hit["items"]] == [percent["conversation_id"]]
    underscore_hit = client.get(f"{API}/conversations", params={"q": "_"}).json()["data"]
    assert [item["conversation_id"] for item in underscore_hit["items"]] == [
        underscore["conversation_id"]
    ]
    assert client.get(f"{API}/conversations", params={"q": "不存在%"}).json()["data"]["total"] == 0

    # 分页与搜索共用 total 口径
    page = client.get(
        f"{API}/conversations", params={"q": "firmware", "limit": 1, "offset": 1}
    ).json()["data"]
    assert len(page["items"]) == 1
    assert page["total"] == 2
    assert page["has_more"] is False

    # q 只有空白时等同未搜索；已删会话仍不计入
    blank = client.get(f"{API}/conversations", params={"q": "   "}).json()["data"]
    assert blank["total"] == 4
    assert {item["conversation_id"] for item in blank["items"]} == {
        by_title["conversation_id"],
        by_message["conversation_id"],
        percent["conversation_id"],
        underscore["conversation_id"],
    }


def test_rename_conversation_trims_title_and_validates(client: TestClient, chat_store):
    conversation = _create(client, "旧标题")
    cid = conversation["conversation_id"]

    response = client.patch(f"{API}/conversations/{cid}", json={"title": "  新标题  "})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["error"] is None
    data = body["data"]
    assert data["conversation_id"] == cid
    assert data["title"] == "新标题"
    assert data["status"] == "active"
    assert data["tenant"] == conversation["tenant"]
    restored = client.get(f"{API}/conversations/{cid}").json()["data"]["conversation"]
    assert restored["title"] == "新标题"

    exact = "标" * 60
    accepted = client.patch(f"{API}/conversations/{cid}", json={"title": f"  {exact}  "})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["data"]["title"] == exact

    for payload in (
        {"title": ""},
        {"title": "   "},
        {"title": "超" * 61},
        {"title": None},
        {"title": 123},
        {},
    ):
        bad = client.patch(f"{API}/conversations/{cid}", json=payload)
        assert bad.status_code == 400, (payload, bad.text)
        error = bad.json()["error"]
        assert error["reason"] == "INVALID_TITLE"
        assert error["layer"] == "会话"
    # 非法标题不落库
    assert chat_store.get_conversation(cid)["title"] == exact

    missing = client.patch(f"{API}/conversations/conv-missing", json={"title": "合法标题"})
    assert missing.status_code == 404
    assert missing.json()["error"]["reason"] == "CONVERSATION_NOT_FOUND"

    assert client.delete(f"{API}/conversations/{cid}").status_code == 200
    deleted = client.patch(f"{API}/conversations/{cid}", json={"title": "合法标题"})
    assert deleted.status_code == 404
    assert deleted.json()["error"]["reason"] == "CONVERSATION_NOT_FOUND"


def test_delete_conversation_soft_deletes_and_blocks_all_read_paths(
    client: TestClient, chat_store
):
    conversation = _create(client, "将被删除")
    cid = conversation["conversation_id"]
    user_message = chat_store.append_message(cid, "user", "查一下华南工单")
    chat_store.append_message(cid, "assistant", "已定位", meta={"trace_id": "trace-1"})
    artifact = chat_store.append_artifact(
        cid, user_message["message_id"], "evidence", "证据", payload={"k": "v"}
    )
    run_state_store.save(_state(cid))
    assert client.get(f"{API}/conversations/{cid}").status_code == 200
    assert client.get(f"/api/v1/tasks/sessions/{cid}/trace").json()["data"]["found"] is True
    assert client.get(f"/api/v1/tasks/sessions/{cid}/state").status_code == 200

    response = client.delete(f"{API}/conversations/{cid}")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"conversation_id": cid, "deleted": True}
    assert run_lock.active(cid) is None

    # 软删只改状态，消息/工件历史仍保留
    assert chat_store.get_conversation(cid) is None
    assert chat_store.is_deleted(cid) is True
    assert len(chat_store.list_messages(cid)) == 2
    assert chat_store.list_artifacts(cid)[0]["artifact_id"] == artifact["artifact_id"]
    with sqlite3.connect(chat_store.path) as conn:
        status = conn.execute(
            "SELECT status FROM conversation WHERE conversation_id=?", (cid,)
        ).fetchone()[0]
    assert status == "deleted"

    for response in (
        client.get(f"{API}/conversations/{cid}"),
        client.get(
            f"{API}/conversations/{cid}/events", params={"message_id": user_message["message_id"]}
        ),
        client.patch(f"{API}/conversations/{cid}", json={"title": "不能复活"}),
        client.delete(f"{API}/conversations/{cid}"),
        client.post(f"{API}/conversations/{cid}/cancel"),
        client.post(f"{API}/conversations/{cid}/resume", json={"approved": True}),
        client.post(
            f"{API}/messages", json={"text": "查一下", "conversation_id": cid}
        ),
        client.post(
            f"{API}/messages/stream", json={"text": "查一下", "conversation_id": cid}
        ),
    ):
        assert response.status_code == 404, response.text
        assert response.json()["error"]["reason"] == "CONVERSATION_NOT_FOUND"
    assert run_lock.active(cid) is None

    # 已删会话不进入列表/搜索/total，/tasks 入口也一并关闭
    listing = client.get(f"{API}/conversations").json()["data"]
    assert listing["items"] == []
    assert listing["total"] == 0
    assert client.get(f"{API}/conversations", params={"q": "将被删除"}).json()["data"]["total"] == 0
    for path in (
        f"/api/v1/tasks/sessions/{cid}/trace",
        f"/api/v1/tasks/sessions/{cid}/state",
    ):
        blocked = client.get(path)
        assert blocked.status_code == 404, blocked.text
        assert blocked.json()["error"]["reason"] == "SESSION_NOT_FOUND"


def test_delete_conflicts_when_run_lock_is_held(client: TestClient, chat_store):
    cid = _create(client, "锁占用会话")["conversation_id"]
    assert run_lock.acquire(cid, "other-run") is True
    try:
        response = client.delete(f"{API}/conversations/{cid}")
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["reason"] == "CONVERSATION_BUSY"
        assert "取消" in error["message"] or "等待" in error["message"]
        assert chat_store.get_conversation(cid) is not None
        assert chat_store.is_deleted(cid) is False
        # 锁仍归原持有者，删除失败没有误解锁
        assert run_lock.active(cid) == "other-run"
    finally:
        run_lock.release(cid, "other-run")

    ok = client.delete(f"{API}/conversations/{cid}")
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"] == {"conversation_id": cid, "deleted": True}
    assert run_lock.active(cid) is None


def test_delete_conflicts_with_awaiting_approval_message(client: TestClient, chat_store):
    cid = _create(client, "活跃会话")["conversation_id"]
    chat_store.append_message(cid, "user", "查一下华南工单")
    message = chat_store.append_message(cid, "assistant", "", status="awaiting_approval")

    response = client.delete(f"{API}/conversations/{cid}")
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["reason"] == "CONVERSATION_BUSY"
    assert "取消" in error["message"]
    assert "审批" in error["message"]
    # 待审批不能被孤儿收口改写：仍保持 awaiting_approval、不能软删、不能泄漏锁
    assert chat_store.get_conversation(cid) is not None
    assert chat_store.is_deleted(cid) is False
    assert chat_store.get_message(message["message_id"])["status"] == "awaiting_approval"
    assert run_lock.active(cid) is None
    assert chat_store.list_conversations()[0]["conversation_id"] == cid


@pytest.mark.parametrize("status", ["running", "cancelling"])
def test_live_run_message_conflicts_while_lock_is_held(
    client: TestClient, chat_store, status: str
):
    """有活跃锁时不能把正在执行的消息当孤儿收口，删除必须 409 且不改消息状态。"""
    cid = _create(client, "活跃运行会话")["conversation_id"]
    message = chat_store.append_message(cid, "assistant", "", status=status)
    assert run_lock.acquire(cid, "live-run") is True
    try:
        response = client.delete(f"{API}/conversations/{cid}")
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["reason"] == "CONVERSATION_BUSY"
        assert "取消" in error["message"] or "等待" in error["message"]
        assert chat_store.get_message(message["message_id"])["status"] == status
        assert chat_store.get_conversation(cid) is not None
        assert chat_store.is_deleted(cid) is False
        assert run_lock.active(cid) == "live-run"
    finally:
        run_lock.release(cid, "live-run")

    # 锁释放后若消息仍停在 running/cancelling，说明是遗留孤儿：DELETE 可收口并删除
    deleted = client.delete(f"{API}/conversations/{cid}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"] == {"conversation_id": cid, "deleted": True}
    assert chat_store.is_deleted(cid) is True
    assert chat_store.get_message(message["message_id"])["status"] == "cancelled"
    events = [event["event"] for event in chat_store.list_events(cid, message["message_id"])]
    assert events[:2] == ["cancelled", "done"]


@pytest.mark.parametrize("status", ["running", "cancelling"])
def test_orphaned_running_or_cancelling_message_does_not_block_delete(
    client: TestClient, chat_store, status: str
):
    """重启后遗留的 running/cancelling（无活跃锁）应被收口为 cancelled 后允许删除。"""
    cid = _create(client, "孤儿消息会话")["conversation_id"]
    message = chat_store.append_message(cid, "assistant", "", status=status)

    deleted = client.delete(f"{API}/conversations/{cid}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"] == {"conversation_id": cid, "deleted": True}
    assert chat_store.is_deleted(cid) is True
    assert chat_store.get_message(message["message_id"])["status"] == "cancelled"
    events = [event["event"] for event in chat_store.list_events(cid, message["message_id"])]
    assert events[:2] == ["cancelled", "done"]
    assert run_lock.active(cid) is None


@pytest.mark.parametrize("status", ["done", "failed", "cancelled", "rejected", "clarify"])
def test_delete_allows_conversation_with_only_terminal_messages(
    client: TestClient, chat_store, status: str
):
    cid = _create(client, "已结束会话")["conversation_id"]
    chat_store.append_message(cid, "user", "查一下华南工单")
    chat_store.append_message(cid, "assistant", "已定位", status=status)

    response = client.delete(f"{API}/conversations/{cid}")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"conversation_id": cid, "deleted": True}


def test_conversation_management_is_tenant_scoped(client: TestClient, chat_store, monkeypatch):
    # tenant 隔离由 current_enterprise_tenant 决定；这里直接切换租户，避免写真实登记表
    monkeypatch.setattr(chat_api, "register_session", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_api, "current_enterprise_tenant", lambda: "1")
    own = _create(client, "企业一会话")
    monkeypatch.setattr(chat_api, "current_enterprise_tenant", lambda: "2")
    other = _create(client, "企业二会话")
    assert chat_store.get_conversation(own["conversation_id"])["tenant"] == "1"
    assert chat_store.get_conversation(other["conversation_id"])["tenant"] == "2"

    monkeypatch.setattr(chat_api, "current_enterprise_tenant", lambda: "1")
    listing = client.get(f"{API}/conversations").json()["data"]
    assert [item["conversation_id"] for item in listing["items"]] == [own["conversation_id"]]
    assert listing["total"] == 1
    search = client.get(f"{API}/conversations", params={"q": "企业二"}).json()["data"]
    assert search["items"] == []
    assert search["total"] == 0

    assert client.get(f"{API}/conversations/{other['conversation_id']}").status_code == 404
    rename = client.patch(
        f"{API}/conversations/{other['conversation_id']}", json={"title": "越权重命名"}
    )
    assert rename.status_code == 404
    assert rename.json()["error"]["reason"] == "CONVERSATION_NOT_FOUND"
    delete = client.delete(f"{API}/conversations/{other['conversation_id']}")
    assert delete.status_code == 404
    assert delete.json()["error"]["reason"] == "CONVERSATION_NOT_FOUND"
    assert run_lock.active(other["conversation_id"]) is None
    assert chat_store.get_conversation(other["conversation_id"])["title"] == "企业二会话"

    renamed = client.patch(
        f"{API}/conversations/{own['conversation_id']}", json={"title": "企业一新标题"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["data"]["title"] == "企业一新标题"

    monkeypatch.setattr(chat_api, "current_enterprise_tenant", lambda: "2")
    listing2 = client.get(f"{API}/conversations").json()["data"]
    assert [item["conversation_id"] for item in listing2["items"]] == [other["conversation_id"]]
    assert client.delete(f"{API}/conversations/{own['conversation_id']}").status_code == 404
    assert chat_store.get_conversation(own["conversation_id"]) is not None


def test_full_auth_conversation_isolation_and_deleted_session_hidden(
    client: TestClient, chat_store, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(sessions, "DB_PATH", tmp_path / "auth_sessions.sqlite")
    monkeypatch.setattr(session_registry, "DB_PATH", tmp_path / "agent_sessions.sqlite")
    token1, _ = sessions.create_session(
        {
            "user_id": "1",
            "username": "user1",
            "display_name": "企业一用户",
            "enterprise_id": "1",
            "roles": ["ENTERPRISE_USER"],
        },
        ttl_seconds=3600,
    )
    token2, _ = sessions.create_session(
        {
            "user_id": "2",
            "username": "user2",
            "display_name": "企业二用户",
            "enterprise_id": "2",
            "roles": ["ENTERPRISE_USER"],
        },
        ttl_seconds=3600,
    )
    user1 = {"Authorization": f"Bearer {token1}"}
    user2 = {"Authorization": f"Bearer {token2}"}

    unauthenticated = client.get(f"{API}/conversations")
    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["error"]["reason"] == "AUTH_REQUIRED"

    created1 = _create(client, "企业一会话", headers=user1)
    created2 = _create(client, "企业二会话", headers=user2)
    cid1 = created1["conversation_id"]
    cid2 = created2["conversation_id"]
    assert created1["tenant"] == "1"
    assert created2["tenant"] == "2"

    list1 = client.get(f"{API}/conversations", headers=user1).json()["data"]
    assert [item["conversation_id"] for item in list1["items"]] == [cid1]
    assert list1["total"] == 1
    list2 = client.get(f"{API}/conversations", headers=user2).json()["data"]
    assert [item["conversation_id"] for item in list2["items"]] == [cid2]
    assert list2["total"] == 1

    # 跨租户读取/重命名/删除统一 404
    assert client.get(f"{API}/conversations/{cid2}", headers=user1).status_code == 404
    cross_patch = client.patch(
        f"{API}/conversations/{cid2}", json={"title": "越权"}, headers=user1
    )
    assert cross_patch.status_code == 404
    assert cross_patch.json()["error"]["reason"] == "CONVERSATION_NOT_FOUND"
    cross_delete = client.delete(f"{API}/conversations/{cid2}", headers=user1)
    assert cross_delete.status_code == 404
    assert cross_delete.json()["error"]["reason"] == "CONVERSATION_NOT_FOUND"
    assert chat_store.get_conversation(cid2)["title"] == "企业二会话"

    renamed = client.patch(
        f"{API}/conversations/{cid1}", json={"title": "企业一改名"}, headers=user1
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["data"]["title"] == "企业一改名"
    assert client.get(f"{API}/conversations/{cid1}", headers=user2).status_code == 404

    # 已登记会话软删后：同租户的 /tasks trace|state 也不能再读到
    run_state_store.save(_state(cid1))
    assert client.get(f"/api/v1/tasks/sessions/{cid1}/trace", headers=user1).status_code == 200
    assert client.get(f"/api/v1/tasks/sessions/{cid1}/state", headers=user1).status_code == 200
    deleted = client.delete(f"{API}/conversations/{cid1}", headers=user1)
    assert deleted.status_code == 200, deleted.text
    assert session_registry.owner(cid1) == "1"

    for path in (
        f"/api/v1/tasks/sessions/{cid1}/trace",
        f"/api/v1/tasks/sessions/{cid1}/state",
    ):
        blocked = client.get(path, headers=user1)
        assert blocked.status_code == 404, blocked.text
        assert blocked.json()["error"]["reason"] == "SESSION_NOT_FOUND"
    assert client.get(f"{API}/conversations/{cid1}", headers=user1).status_code == 404
    assert client.get(f"{API}/conversations", headers=user1).json()["data"]["total"] == 0
