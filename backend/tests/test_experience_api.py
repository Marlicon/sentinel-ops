"""经验回流 API 测试：REST 形状、权限、状态机、错误码、审计与验收。

lite 模式测试使用临时 SQLite（``SENTINEL_EXPERIENCE_DB_PATH``）与临时验收目录
（``SENTINEL_EXPERIENCE_EVAL_DIR``），不触碰 ``data/experience`` / ``eval/`` 生产路径；
full 模式认证复用 ``test_auth`` 的 monkeypatch 方式（临时 sessions DB + fake 项目一登录）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.experience import service
from app.integrations import project_one
from app.main import app
from app.security import sessions

REPO_ROOT = Path(__file__).resolve().parents[2]
PACK_DIR = REPO_ROOT / "data" / "baseline_v2"
API = "/api/v1/experience"

pytestmark = pytest.mark.skipif(
    not (PACK_DIR / "eval" / "experience_outcomes.jsonl").exists(),
    reason="需要冻结的 data/baseline_v2 经验来源数据",
)


# ---------------------------------------------------------------------------
# 夹具 / 断言辅助
# ---------------------------------------------------------------------------


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    """lite 模式 + 临时治理库/验收目录；env 由 service 动态读取。"""

    db = tmp_path / "experience.sqlite"
    eval_dir = tmp_path / "eval"
    monkeypatch.setenv("SENTINEL_EXPERIENCE_DB_PATH", str(db))
    monkeypatch.setenv("SENTINEL_EXPERIENCE_EVAL_DIR", str(eval_dir))
    monkeypatch.setattr(settings, "auth_required", False)
    return {"db": db, "eval_dir": eval_dir, "tmp": tmp_path}


@pytest.fixture
def client(api_env):
    with TestClient(app) as test_client:
        yield test_client


def _ok(response) -> dict:
    assert response.status_code == 200, f"HTTP {response.status_code}: {response.text[:800]}"
    payload = response.json()
    assert set(payload) == {"data", "trace_id", "error"}
    assert payload["error"] is None
    assert payload["trace_id"]
    return payload["data"]


def _err(response, status_code: int, reason: str) -> dict:
    assert response.status_code == status_code, (
        f"期望 HTTP {status_code}，实际 {response.status_code}: {response.text[:800]}"
    )
    payload = response.json()
    assert payload["data"] is None
    error = payload["error"]
    assert error["reason"] == reason, f"期望 {reason}，实际 {error}"
    assert error["message"]
    assert error["trace_id"]
    assert payload["trace_id"]
    return payload


def _rebuild(client: TestClient, actor: str | None = None) -> dict:
    body = {} if actor is None else {"actor": actor}
    return _ok(client.post(f"{API}/rebuild", json=body))


# ---------------------------------------------------------------------------
# 列表 / 重建 / 详情形状
# ---------------------------------------------------------------------------


def test_cards_empty_rebuild_and_detail_shape(client, api_env):
    # 空库（尚未 rebuild）：GET 不建库、不报错，仍返回目录与 15 个机制概览。
    empty = _ok(client.get(f"{API}/cards"))
    assert set(empty) == {"items", "counts", "mechanisms", "action_catalog", "pack"}
    assert empty["items"] == []
    assert empty["counts"] == {"draft": 0, "active": 0, "disabled": 0, "archived": 0, "total": 0}
    assert len(empty["mechanisms"]) == 15
    assert empty["mechanisms"][0]["mechanism_id"] == "FW_RELEASE_REGRESSION"
    assert empty["mechanisms"][0]["current_status"] is None
    assert empty["mechanisms"][0]["active_version"] is None
    assert empty["mechanisms"][0]["draft_version"] is None
    assert empty["mechanisms"][0]["latest_version"] is None
    assert empty["mechanisms"][0]["data_insufficient"] is True
    assert len(empty["action_catalog"]) == 20
    assert all(set(entry) == {"code", "name"} for entry in empty["action_catalog"])
    assert empty["action_catalog"][0] == {
        "code": "ACT_FW_VERSION_ROLLBACK",
        "name": "回滚问题固件版本",
    }
    assert empty["pack"] == {"dataset_version": "sentinelops_data_v2", "as_of": "2026-09-30"}
    assert not api_env["db"].exists()

    # POST /rebuild {} → 15 created。
    rebuilt = _rebuild(client)
    assert {"created", "skipped", "unchanged", "items", "counts"} <= set(rebuilt)
    assert len(rebuilt["created"]) == 15
    assert rebuilt["skipped"] == [] and rebuilt["unchanged"] == []
    assert rebuilt["counts"] == {
        "draft": 15,
        "active": 0,
        "disabled": 0,
        "archived": 0,
        "total": 15,
    }
    assert len(rebuilt["items"]) == 15 and len(rebuilt["mechanisms"]) == 15
    assert rebuilt["created"][0]["id"] == "FW_RELEASE_REGRESSION:v1"
    assert rebuilt["created"][0]["status"] == "draft"
    assert api_env["db"].exists()

    # 列表摘要字段（含前端用的 preferred_* 便捷字段）。
    listed = _ok(client.get(f"{API}/cards"))
    assert len(listed["items"]) == 15
    assert listed["counts"] == rebuilt["counts"]
    summary = listed["items"][0]
    required_summary = {
        "id",
        "card_id",
        "mechanism_id",
        "title",
        "applicable_scenario",
        "version",
        "status",
        "recommended_actions",
        "updated_at",
        "published_at",
        "source_case_count",
        "outcome_count",
        "preferred_action_code",
        "preferred_action_name",
        "preferred_success_rate",
        "preferred_n_approved",
        "data_insufficient",
    }
    assert required_summary <= set(summary)
    assert summary["id"] == "FW_RELEASE_REGRESSION:v1"
    assert summary["card_id"] == summary["mechanism_id"] == "FW_RELEASE_REGRESSION"
    assert summary["version"] == 1 and summary["status"] == "draft"
    assert summary["published_at"] is None
    assert summary["source_case_count"] == 8 and summary["outcome_count"] == 80
    assert summary["recommended_actions"][0]["action_code"] == "ACT_FW_VERSION_ROLLBACK"
    assert summary["recommended_actions"][0]["is_primary"] is True
    assert summary["preferred_action_code"] == "ACT_FW_VERSION_ROLLBACK"
    assert summary["preferred_action_name"] == "回滚问题固件版本"
    assert 0 < summary["preferred_success_rate"] <= 1
    assert summary["preferred_n_approved"] >= 5
    assert summary["data_insufficient"] is False
    assert "sources" not in summary and "action_stats" not in summary
    overview = next(m for m in listed["mechanisms"] if m["mechanism_id"] == "FW_RELEASE_REGRESSION")
    assert overview["current_status"] == "draft"
    assert overview["draft_version"] == 1 and overview["latest_version"] == 1
    assert overview["active_version"] is None and overview["data_insufficient"] is False

    # status 过滤：counts 始终是全局计数；支持逗号分隔/all。
    draft_only = _ok(client.get(f"{API}/cards", params={"status": "draft"}))
    assert len(draft_only["items"]) == 15 and draft_only["counts"]["total"] == 15
    active_only = _ok(client.get(f"{API}/cards", params={"status": "active"}))
    assert active_only["items"] == [] and active_only["counts"]["draft"] == 15
    assert len(_ok(client.get(f"{API}/cards", params={"status": "draft,active"}))["items"]) == 15
    assert len(_ok(client.get(f"{API}/cards", params={"status": "all"}))["items"]) == 15
    _err(client.get(f"{API}/cards", params={"status": "bogus"}), 400, "EXPERIENCE_INVALID_STATUS")

    # 详情：完整卡（含 sources/action_stats）+ 机制级 history + 版本 usage + 完整动作目录。
    detail = _ok(client.get(f"{API}/cards/{summary['id']}"))
    assert set(detail) == {"card", "history", "usage", "action_catalog"}
    card = detail["card"]
    assert card["id"] == summary["id"]
    assert card["sources"]["case_count"] == 8 and card["sources"]["outcome_count"] == 80
    assert len(card["sources"]["cases"]) == 8 and len(card["sources"]["outcomes"]) == 80
    assert card["sources"]["split"] == "experience_source"
    assert card["action_stats"]["single_cause"]["n_cases"] == 5
    assert card["action_stats"]["dual_cause"]["n_cases"] == 3
    assert card["action_stats"]["single_cause"]["preferred_action_code"] == "ACT_FW_VERSION_ROLLBACK"
    assert card["content_hash"] and len(card["content_hash"]) == 64
    assert "diagnosis_hints" in card and len(card["diagnosis_hints"]) == 4
    assert card["data_version"] == "sentinelops_data_v2" and card["as_of"] == "2026-09-30"
    assert len(detail["action_catalog"]) == 20
    assert {"code", "name", "description", "cost", "is_recommended", "covers_mechanism_id"} <= set(
        detail["action_catalog"][0]
    )
    assert detail["usage"] == []
    assert len(detail["history"]) == 1
    event = detail["history"][0]
    assert event["action"] == "rebuild"
    assert event["actor"] == "operator"  # lite 默认 actor
    assert event["reason"] == ""
    assert event["from_status"] is None and event["to_status"] == "draft"
    assert event["from_version"] is None and event["to_version"] == 1
    assert event["version_id"] == summary["id"] and event["version"] == 1
    assert event["card_id"] == event["mechanism_id"] == "FW_RELEASE_REGRESSION"
    assert event["detail"]["reason"] == "new" and event["detail"]["content_hash"] == card["content_hash"]
    assert isinstance(event["detail"], dict) and event["detail_json"]
    assert event["created_at"].endswith("Z")

    # 重复 rebuild：skipped 15、不新增事件、不覆盖草稿。
    second = _rebuild(client, actor="cli_operator")
    assert second["created"] == [] and second["unchanged"] == []
    assert len(second["skipped"]) == 15
    assert {entry["reason"] for entry in second["skipped"]} == {"draft_exists"}
    assert second["counts"] == rebuilt["counts"]
    detail_after = _ok(client.get(f"{API}/cards/{summary['id']}"))
    assert len(detail_after["history"]) == 1  # skip 不写事件
    assert detail_after["card"]["content_hash"] == card["content_hash"]

    # 404：GET/PATCH/publish/disable/rollback 不存在的版本。
    invalid_id = "NOT_A_MECHANISM:v1"
    _err(client.get(f"{API}/cards/{invalid_id}"), 404, "EXPERIENCE_CARD_NOT_FOUND")
    _err(
        client.patch(
            f"{API}/cards/{invalid_id}",
            json={"patch": {"applicable_scenario": "x"}, "reason": ""},
        ),
        404,
        "EXPERIENCE_CARD_NOT_FOUND",
    )
    _err(
        client.post(
            f"{API}/cards/{invalid_id}/publish", json={"version": 1, "reason": "发布"}
        ),
        404,
        "EXPERIENCE_CARD_NOT_FOUND",
    )
    _err(
        client.post(f"{API}/cards/{invalid_id}/disable", json={"reason": "停用"}),
        404,
        "EXPERIENCE_CARD_NOT_FOUND",
    )
    _err(
        client.post(f"{API}/cards/{invalid_id}/rollback", json={"reason": "回滚"}),
        404,
        "EXPERIENCE_CARD_NOT_FOUND",
    )


# ---------------------------------------------------------------------------
# 完整管理闭环：PATCH draft → publish → PATCH active → publish → disable → rollback
# ---------------------------------------------------------------------------


def test_patch_publish_disable_rollback_flow(client, api_env):
    _rebuild(client)
    mid = "FW_RELEASE_REGRESSION"
    v1, v2, v3 = f"{mid}:v1", f"{mid}:v2", f"{mid}:v3"
    original = _ok(client.get(f"{API}/cards/{v1}"))["card"]

    # PATCH draft（带 actor/reason，lite 走 body.actor）。
    patch_body = {
        "patch": {
            "applicable_scenario": "人工修订场景：固件升级后多企业设备类工单异常。",
            "diagnosis_hints": ["先看固件版本簇", "再看多企业工单", "先看固件版本簇"],
            "recommended_actions": [
                {
                    "action_code": "ACT_FW_VERSION_ROLLBACK",
                    "is_primary": True,
                    "reason": "人工确认：单因成功率最高",
                },
                "ACT_WAIT_ESCALATION",
            ],
            "precautions": ["注意区分回访活动"],
        },
        "reason": "人工修订",
        "actor": "alice",
    }
    response = client.patch(f"{API}/cards/{v1}", json=patch_body)
    assert response.status_code == 200, response.text
    data = _ok(response)
    assert set(data) == {"card", "action"} and data["action"] == "edit"
    edited = data["card"]
    assert edited["id"] == v1 and edited["version"] == 1
    assert edited["status"] == "draft" and edited["revision"] == 2
    assert edited["applicable_scenario"] == patch_body["patch"]["applicable_scenario"]
    assert edited["diagnosis_hints"] == ["先看固件版本簇", "再看多企业工单"]
    assert edited["precautions"] == ["注意区分回访活动"]
    assert [a["action_code"] for a in edited["recommended_actions"]] == [
        "ACT_FW_VERSION_ROLLBACK",
        "ACT_WAIT_ESCALATION",
    ]
    assert edited["recommended_actions"][0]["is_primary"] is True
    assert edited["recommended_actions"][0]["action_name"] == "回滚问题固件版本"
    assert edited["recommended_actions"][1]["is_primary"] is False
    assert edited["recommended_actions"][1]["action_name"] == "超时等待升级与排队处理"
    assert edited["recommended_actions"][1]["reason"]  # 自动理由
    assert edited["content_hash"] != original["content_hash"]
    assert edited["title"] == original["title"]
    assert edited["action_stats"] == original["action_stats"]
    assert edited["sources"] == original["sources"]
    detail = _ok(client.get(f"{API}/cards/{v1}"))
    assert len(detail["history"]) == 2
    edit_event = detail["history"][0]
    assert edit_event["action"] == "edit" and edit_event["actor"] == "alice"
    assert edit_event["reason"] == "人工修订"
    assert edit_event["from_status"] == "draft" and edit_event["to_status"] == "draft"
    assert edit_event["from_version"] == 1 and edit_event["to_version"] == 1

    # 不可编辑字段 → 400；不产生事件/修改。
    _err(
        client.patch(f"{API}/cards/{v1}", json={"patch": {"title": "改标题"}, "reason": "坏请求"}),
        400,
        "EXPERIENCE_FIELD_NOT_EDITABLE",
    )
    assert len(_ok(client.get(f"{API}/cards/{v1}"))["history"]) == 2

    # publish 的版本/理由校验。
    _err(
        client.post(f"{API}/cards/{v1}/publish", json={"version": 1, "reason": "   "}),
        422,
        "EXPERIENCE_REASON_REQUIRED",
    )
    _err(
        client.post(f"{API}/cards/{v1}/publish", json={"reason": "缺少版本"}),
        422,
        "EXPERIENCE_VERSION_REQUIRED",
    )
    _err(
        client.post(f"{API}/cards/{v1}/publish", json={"version": 2, "reason": "版本不对"}),
        409,
        "EXPERIENCE_VERSION_MISMATCH",
    )
    assert _ok(client.get(f"{API}/cards/{v1}"))["card"]["status"] == "draft"

    # 发布 v1。
    published = _ok(
        client.post(
            f"{API}/cards/{v1}/publish",
            json={"version": 1, "reason": "审核通过", "actor": "reviewer"},
        )
    )
    assert set(published) == {"card"}
    active = published["card"]
    assert active["status"] == "active" and active["version"] == 1
    assert active["published_by"] == "reviewer" and active["published_at"]
    assert active["content_hash"] == edited["content_hash"]
    assert active["revision"] == 2
    list_after_publish = _ok(client.get(f"{API}/cards"))
    assert list_after_publish["counts"] == {
        "draft": 14,
        "active": 1,
        "disabled": 0,
        "archived": 0,
        "total": 15,
    }
    _err(
        client.post(f"{API}/cards/{v1}/publish", json={"version": 1, "reason": "重复发布"}),
        409,
        "EXPERIENCE_INVALID_STATE",
    )

    # PATCH active → 基于 active 深拷贝下一版本 draft；active 不变。
    derived = _ok(
        client.patch(
            f"{API}/cards/{v1}",
            json={
                "patch": {"applicable_scenario": "第二版场景：固件升级异常联合处置。"},
                "reason": "上线后补充",
                "actor": "bob",
            },
        )
    )
    assert derived["action"] == "edit"
    draft_v2 = derived["card"]
    assert draft_v2["id"] == v2 and draft_v2["version"] == 2
    assert draft_v2["status"] == "draft" and draft_v2["revision"] == 1
    assert draft_v2["created_by"] == "bob" and draft_v2["published_by"] is None
    assert draft_v2["published_at"] is None
    assert draft_v2["applicable_scenario"] == "第二版场景：固件升级异常联合处置。"
    assert draft_v2["recommended_actions"] == edited["recommended_actions"]
    assert draft_v2["content_hash"] != edited["content_hash"]
    v1_still = _ok(client.get(f"{API}/cards/{v1}"))["card"]
    assert v1_still["status"] == "active"
    assert v1_still["applicable_scenario"] == edited["applicable_scenario"]
    assert v1_still["content_hash"] == edited["content_hash"]
    v2_detail = _ok(client.get(f"{API}/cards/{v2}"))
    assert len(v2_detail["history"]) == 4
    edit_v2_event = v2_detail["history"][0]
    assert edit_v2_event["action"] == "edit" and edit_v2_event["actor"] == "bob"
    assert edit_v2_event["reason"] == "上线后补充"
    assert edit_v2_event["from_status"] == "active" and edit_v2_event["to_status"] == "draft"
    assert edit_v2_event["from_version"] == 1 and edit_v2_event["to_version"] == 2
    assert edit_v2_event["detail"]["created_draft"] is True
    list_after_derive = _ok(client.get(f"{API}/cards"))
    assert list_after_derive["counts"] == {
        "draft": 15,
        "active": 1,
        "disabled": 0,
        "archived": 0,
        "total": 16,
    }

    # 已有 draft 时再次 PATCH active → 409 EXPERIENCE_DRAFT_EXISTS，不覆盖草稿。
    conflict = _err(
        client.patch(
            f"{API}/cards/{v1}",
            json={"patch": {"applicable_scenario": "不应创建第三版"}, "reason": "重复"},
        ),
        409,
        "EXPERIENCE_DRAFT_EXISTS",
    )
    error = conflict["error"]
    assert error["details"]["draft_id"] == v2
    assert error["details"]["draft_version"] == 2
    _err(client.get(f"{API}/cards/{v3}"), 404, "EXPERIENCE_CARD_NOT_FOUND")
    assert _ok(client.get(f"{API}/cards/{v2}"))["card"]["applicable_scenario"] == "第二版场景：固件升级异常联合处置。"
    assert _ok(client.get(f"{API}/cards/{v1}"))["card"]["status"] == "active"

    # 发布 v2：旧 active v1 → archived。
    pub_v2 = _ok(
        client.post(
            f"{API}/cards/{v2}/publish",
            json={"version": 2, "reason": "发布第二版", "actor": "reviewer"},
        )
    )
    assert pub_v2["card"]["status"] == "active" and pub_v2["card"]["version"] == 2
    v1_archived = _ok(client.get(f"{API}/cards/{v1}"))["card"]
    assert v1_archived["status"] == "archived"
    assert v1_archived["published_by"] == "reviewer"
    assert v1_archived["content_hash"] == edited["content_hash"]
    counts_v2 = _ok(client.get(f"{API}/cards"))["counts"]
    assert counts_v2 == {"draft": 14, "active": 1, "disabled": 0, "archived": 1, "total": 16}

    # 停用：理由必填；成功后 active=0、disabled=1，并且不再可 PATCH。
    _err(
        client.post(f"{API}/cards/{v2}/disable", json={"reason": "  ", "actor": "ops"}),
        422,
        "EXPERIENCE_REASON_REQUIRED",
    )
    disabled = _ok(
        client.post(
            f"{API}/cards/{v2}/disable", json={"reason": "试用不适用", "actor": "ops"}
        )
    )
    assert set(disabled) == {"card"}
    assert disabled["card"]["status"] == "disabled"
    assert _ok(client.get(f"{API}/cards", params={"status": "active"}))["items"] == []
    assert len(_ok(client.get(f"{API}/cards", params={"status": "disabled"}))["items"]) == 1
    _err(
        client.patch(f"{API}/cards/{v2}", json={"patch": {"applicable_scenario": "停用后编辑"}}),
        409,
        "EXPERIENCE_INVALID_STATE",
    )

    # 回滚到 archived v1：当前 disabled v2 也 → archived。
    rolled = _ok(
        client.post(
            f"{API}/cards/{v1}/rollback", json={"reason": "回滚到 v1", "actor": "ops"}
        )
    )
    assert set(rolled) == {"card"}
    assert rolled["card"]["status"] == "active" and rolled["card"]["version"] == 1
    assert rolled["card"]["published_by"] == "ops"
    assert _ok(client.get(f"{API}/cards/{v2}"))["card"]["status"] == "archived"
    restored_v1 = _ok(client.get(f"{API}/cards/{v1}"))["card"]
    assert restored_v1["applicable_scenario"] == edited["applicable_scenario"]
    assert restored_v1["content_hash"] == edited["content_hash"]
    counts_rolled = _ok(client.get(f"{API}/cards"))["counts"]
    assert counts_rolled == {"draft": 14, "active": 1, "disabled": 0, "archived": 1, "total": 16}

    # 回滚/停用的非法状态：active 不能回滚、archived 不能 PATCH/发布、draft 不能回滚。
    _err(
        client.post(f"{API}/cards/{v1}/rollback", json={"reason": "回滚当前 active"}),
        409,
        "EXPERIENCE_INVALID_STATE",
    )
    _err(
        client.patch(f"{API}/cards/{v2}", json={"patch": {"applicable_scenario": "归档后编辑"}}),
        409,
        "EXPERIENCE_INVALID_STATE",
    )
    _err(
        client.post(f"{API}/cards/{v2}/publish", json={"version": 2, "reason": "归档后发布"}),
        409,
        "EXPERIENCE_INVALID_STATE",
    )

    # PATCH active v1 → v3 draft；draft 不能 rollback，也不能再次派生。
    derived_v3 = _ok(
        client.patch(
            f"{API}/cards/{v1}",
            json={
                "patch": {"applicable_scenario": "第三版草稿场景"},
                "reason": "准备 v3",
                "actor": "carol",
            },
        )
    )
    assert derived_v3["card"]["id"] == v3 and derived_v3["card"]["status"] == "draft"
    _err(
        client.post(f"{API}/cards/{v3}/rollback", json={"reason": "草稿不能回滚"}),
        409,
        "EXPERIENCE_INVALID_STATE",
    )
    _err(
        client.patch(f"{API}/cards/{v1}", json={"patch": {"applicable_scenario": "再次派生"}}),
        409,
        "EXPERIENCE_DRAFT_EXISTS",
    )
    assert _ok(client.get(f"{API}/cards/{v1}"))["card"]["status"] == "active"
    final_counts = _ok(client.get(f"{API}/cards"))["counts"]
    assert final_counts == {"draft": 15, "active": 1, "disabled": 0, "archived": 1, "total": 17}

    # 机制级 history 覆盖该机制所有版本操作，最新在前；每条都有 actor/reason。
    final_history = _ok(client.get(f"{API}/cards/{v1}"))["history"]
    assert [e["action"] for e in final_history] == [
        "edit",
        "rollback",
        "disable",
        "publish",
        "edit",
        "publish",
        "edit",
        "rebuild",
    ]
    assert [e["actor"] for e in final_history] == [
        "carol",
        "ops",
        "ops",
        "reviewer",
        "bob",
        "reviewer",
        "alice",
        "operator",
    ]
    assert [e["reason"] for e in final_history] == [
        "准备 v3",
        "回滚到 v1",
        "试用不适用",
        "发布第二版",
        "上线后补充",
        "审核通过",
        "人工修订",
        "",
    ]
    rollback_event = final_history[1]
    assert rollback_event["from_status"] == "archived" and rollback_event["to_status"] == "active"
    assert rollback_event["from_version"] is None and rollback_event["to_version"] == 1
    assert rollback_event["version_id"] == v1 and rollback_event["version"] == 1
    assert {e["card_id"] for e in final_history} == {mid}
    assert [e["event_id"] for e in final_history] == sorted(
        [e["event_id"] for e in final_history], reverse=True
    )
    # v2 详情拿到的是同一份机制级 history。
    assert [e["event_id"] for e in _ok(client.get(f"{API}/cards/{v2}"))["history"]] == [
        e["event_id"] for e in final_history
    ]

    # usage：service.record_usage 写入后，详情按版本返回最近记录（最新在前）。
    assert service.record_usage(
        mid,
        1,
        session_id="session-api",
        turn_id=7,
        trace_id="trace-api",
        query="固件版本回滚",
        returned=True,
        db_path=api_env["db"],
    ) is None
    service.record_usage(
        mid,
        2,
        session_id="session-v2",
        turn_id=1,
        trace_id="trace-v2",
        query="第二版",
        returned=True,
        source="eval",
        db_path=api_env["db"],
    )
    usage_v1 = _ok(client.get(f"{API}/cards/{v1}"))["usage"]
    assert len(usage_v1) == 1
    assert usage_v1[0]["session_id"] == "session-api"
    assert usage_v1[0]["turn_id"] == 7 and usage_v1[0]["trace_id"] == "trace-api"
    assert usage_v1[0]["query"] == "固件版本回滚"
    assert usage_v1[0]["returned"] is True and usage_v1[0]["disabled"] is False
    assert usage_v1[0]["source"] == "online" and usage_v1[0]["version"] == 1
    assert usage_v1[0]["card_id"] == mid
    usage_v2 = _ok(client.get(f"{API}/cards/{v2}"))["usage"]
    assert [u["session_id"] for u in usage_v2] == ["session-v2"]
    assert usage_v2[0]["source"] == "eval" and usage_v2[0]["version"] == 2


# ---------------------------------------------------------------------------
# 输入校验 / 空推荐动作 / 业务错误码
# ---------------------------------------------------------------------------


def test_api_validation_errors_and_empty_recommendations(client, api_env):
    _rebuild(client)
    mid = "FW_RELEASE_REGRESSION"
    v1 = f"{mid}:v1"

    invalid_patches = [
        ({}, 400, "EXPERIENCE_PATCH_EMPTY"),
        ({"title": "改标题"}, 400, "EXPERIENCE_FIELD_NOT_EDITABLE"),
        ({"action_stats": {}}, 400, "EXPERIENCE_FIELD_NOT_EDITABLE"),
        ({"recommended_actions": ["ACT_NOT_IN_CATALOG"]}, 400, "EXPERIENCE_UNKNOWN_ACTION"),
        (
            {
                "recommended_actions": [
                    {"action_code": "ACT_FW_VERSION_ROLLBACK", "is_primary": True},
                    {"action_code": "ACT_WAIT_ESCALATION", "is_primary": True},
                ]
            },
            400,
            "EXPERIENCE_MULTIPLE_PRIMARY_ACTIONS",
        ),
        ({"diagnosis_hints": "not-a-list"}, 400, "EXPERIENCE_INVALID_PATCH"),
        ({"applicable_scenario": "   "}, 400, "EXPERIENCE_INVALID_PATCH"),
    ]
    for patch, status_code, reason in invalid_patches:
        _err(
            client.patch(f"{API}/cards/{v1}", json={"patch": patch, "reason": "坏请求"}),
            status_code,
            reason,
        )
    # 缺 body / patch=None 也走结构化 400（而不是裸 FastAPI 422）。
    _err(client.patch(f"{API}/cards/{v1}"), 400, "EXPERIENCE_INVALID_PATCH")
    _err(client.patch(f"{API}/cards/{v1}", json={}), 400, "EXPERIENCE_INVALID_PATCH")
    assert _ok(client.get(f"{API}/cards/{v1}"))["card"]["revision"] == 1
    assert len(_ok(client.get(f"{API}/cards/{v1}"))["history"]) == 1

    # 空列表允许保存；发布前必须非空。
    cleared = _ok(
        client.patch(
            f"{API}/cards/{v1}",
            json={"patch": {"recommended_actions": []}, "reason": "清空待补", "actor": "alice"},
        )
    )
    assert cleared["card"]["recommended_actions"] == []
    assert cleared["card"]["revision"] == 2
    _err(
        client.post(f"{API}/cards/{v1}/publish", json={"version": 1, "reason": "尝试发布"}),
        422,
        "EXPERIENCE_RECOMMENDED_ACTIONS_REQUIRED",
    )
    assert _ok(client.get(f"{API}/cards/{v1}"))["card"]["status"] == "draft"

    # 字符串列表（无 primary）允许保存；重复 code 去重；发布前必须恰有 1 个 primary。
    strings = _ok(
        client.patch(
            f"{API}/cards/{v1}",
            json={
                "patch": {
                    "recommended_actions": [
                        "ACT_FW_VERSION_ROLLBACK",
                        "ACT_FW_VERSION_ROLLBACK",
                        "ACT_WAIT_ESCALATION",
                    ]
                },
                "reason": "候选两个",
            },
        )
    )
    assert [a["action_code"] for a in strings["card"]["recommended_actions"]] == [
        "ACT_FW_VERSION_ROLLBACK",
        "ACT_WAIT_ESCALATION",
    ]
    assert all(a["is_primary"] is False for a in strings["card"]["recommended_actions"])
    assert all(a["reason"] for a in strings["card"]["recommended_actions"])
    _err(
        client.post(f"{API}/cards/{v1}/publish", json={"version": 1, "reason": "没有主推荐"}),
        422,
        "EXPERIENCE_PRIMARY_ACTION_REQUIRED",
    )

    # 补齐 primary（含自动统计理由）→ 发布成功。
    fixed = _ok(
        client.patch(
            f"{API}/cards/{v1}",
            json={
                "patch": {
                    "recommended_actions": [
                        {"action_code": "ACT_FW_VERSION_ROLLBACK", "is_primary": True}
                    ]
                },
                "reason": "修复主推荐",
                "actor": "alice",
            },
        )
    )
    assert fixed["card"]["recommended_actions"][0]["is_primary"] is True
    assert fixed["card"]["recommended_actions"][0]["action_name"] == "回滚问题固件版本"
    assert "成功率" in fixed["card"]["recommended_actions"][0]["reason"]
    published = _ok(
        client.post(
            f"{API}/cards/{v1}/publish",
            json={"version": 1, "reason": "校验通过后发布", "actor": "reviewer"},
        )
    )
    assert published["card"]["status"] == "active"

    # 发布后的非法状态转换。
    _err(
        client.post(f"{API}/cards/{v1}/publish", json={"version": 1, "reason": "再发布"}),
        409,
        "EXPERIENCE_INVALID_STATE",
    )
    _err(
        client.post(f"{API}/cards/{v1}/rollback", json={"reason": "当前 active 不能回滚"}),
        409,
        "EXPERIENCE_INVALID_STATE",
    )
    # 停用：缺 reason → 422；非 active 不能停用（这里仍 active，用不存在状态由 flow 覆盖）。
    _err(
        client.post(f"{API}/cards/{v1}/disable", json={}),
        422,
        "EXPERIENCE_REASON_REQUIRED",
    )
    # rollback 的 reason 可空（缺 body 时默认空），但当前 active 仍 409。
    _err(client.post(f"{API}/cards/{v1}/rollback"), 409, "EXPERIENCE_INVALID_STATE")

    # 事件审计：rebuild + 3 次成功 edit + publish = 5；失败请求不写事件。
    history = _ok(client.get(f"{API}/cards/{v1}"))["history"]
    assert [e["action"] for e in history] == ["publish", "edit", "edit", "edit", "rebuild"]
    assert [e["actor"] for e in history] == ["reviewer", "alice", "operator", "alice", "operator"]
    assert history[1]["reason"] == "修复主推荐"
    assert history[2]["reason"] == "候选两个"
    assert history[3]["reason"] == "清空待补"
    # 只有成功的写操作才有事件；错误码响应均为 envelope。
    assert len(history) == 5


# ---------------------------------------------------------------------------
# full 模式认证与权限
# ---------------------------------------------------------------------------


def test_full_auth_permissions_and_actor_resolution(api_env, monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(sessions, "DB_PATH", api_env["tmp"] / "auth_sessions.sqlite")

    def fake_login(username: str, password: str) -> dict:
        is_admin = username == "ops_admin"
        return {
            "token": f"project-one-{username}",
            "userId": 1 if is_admin else 2,
            "displayName": "运营管理员" if is_admin else "客户经理",
            "enterpriseId": None,
            "roles": ["OPS_ADMIN"] if is_admin else ["CUSTOMER_MANAGER"],
        }

    monkeypatch.setattr(project_one, "login", fake_login)

    with TestClient(app) as client:
        # 未登录：GET 也要求 full 登录（认证中间件）。
        unauth = client.get(f"{API}/cards")
        assert unauth.status_code == 401
        assert unauth.json()["error"]["reason"] == "AUTH_REQUIRED"

        login = client.post(
            "/api/v1/auth/login", json={"username": "customer_manager", "password": "demo-only"}
        )
        assert login.status_code == 200
        csrf = login.json()["data"]["csrf_token"]
        headers = {"X-CSRF-Token": csrf}
        assert login.json()["data"]["user"]["roles"] == ["CUSTOMER_MANAGER"]

        # GET 不要求 knowledge 权限：普通已登录角色可读。
        readable = client.get(f"{API}/cards")
        assert readable.status_code == 200
        assert readable.json()["data"]["items"] == []
        assert client.get(f"{API}/acceptance").status_code == 200

        # 非 OPS_ADMIN 写操作一律 403 ACCESS_DENIED（带合法 CSRF，排除 CSRF 干扰）。
        write_cases = [
            ("post", f"{API}/rebuild", {}),
            (
                "patch",
                f"{API}/cards/FW_RELEASE_REGRESSION:v1",
                {"patch": {"applicable_scenario": "越权修改"}},
            ),
            (
                "post",
                f"{API}/cards/FW_RELEASE_REGRESSION:v1/publish",
                {"version": 1, "reason": "越权发布"},
            ),
            (
                "post",
                f"{API}/cards/FW_RELEASE_REGRESSION:v1/disable",
                {"reason": "越权停用"},
            ),
            (
                "post",
                f"{API}/cards/FW_RELEASE_REGRESSION:v1/rollback",
                {"reason": "越权回滚"},
            ),
        ]
        for method, url, body in write_cases:
            response = getattr(client, method)(url, json=body, headers=headers)
            assert response.status_code == 403, f"{method} {url}: {response.text[:400]}"
            payload = response.json()
            assert payload["data"] is None
            assert payload["error"]["reason"] == "ACCESS_DENIED"
            assert payload["error"]["layer"] == "auth"
        # 403 请求没有产生任何卡或事件（库甚至没有被写操作创建）。
        assert not api_env["db"].exists()
        assert service.list_cards()["counts"]["total"] == 0

        client.post("/api/v1/auth/logout")

    # OPS_ADMIN：写操作放行，actor 以服务端会话身份为准（忽略 body.actor）。
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login", json={"username": "ops_admin", "password": "demo-only"}
        )
        assert login.status_code == 200
        csrf = login.json()["data"]["csrf_token"]
        headers = {"X-CSRF-Token": csrf}

        rebuilt = _ok(client.post(f"{API}/rebuild", json={"actor": "spoofed"}, headers=headers))
        assert len(rebuilt["created"]) == 15
        detail = _ok(client.get(f"{API}/cards/FW_RELEASE_REGRESSION:v1"))
        assert detail["history"][0]["actor"] == "ops_admin"
        assert detail["history"][0]["action"] == "rebuild"

        patched = _ok(
            client.patch(
                f"{API}/cards/FW_RELEASE_REGRESSION:v1",
                json={
                    "patch": {"applicable_scenario": "以会话身份写入"},
                    "reason": "身份校验",
                    "actor": "spoofed",
                },
                headers=headers,
            )
        )
        assert patched["card"]["revision"] == 2
        detail2 = _ok(client.get(f"{API}/cards/FW_RELEASE_REGRESSION:v1"))
        assert detail2["history"][0]["action"] == "edit"
        assert detail2["history"][0]["actor"] == "ops_admin"
        assert detail2["history"][0]["reason"] == "身份校验"

        # Cookie 写请求缺 CSRF → 403 CSRF_FAILED（认证中间件先于权限）。
        no_csrf = client.post(f"{API}/rebuild", json={})
        assert no_csrf.status_code == 403
        assert no_csrf.json()["error"]["reason"] == "CSRF_FAILED"

        # 有 CSRF 的 OPS_ADMIN 可发布。
        published = _ok(
            client.post(
                f"{API}/cards/FW_RELEASE_REGRESSION:v1/publish",
                json={"version": 1, "reason": "管理员发布"},
                headers=headers,
            )
        )
        assert published["card"]["status"] == "active"
        assert published["card"]["published_by"] == "ops_admin"


# ---------------------------------------------------------------------------
# 验收 API
# ---------------------------------------------------------------------------


def test_acceptance_api_missing_skipped_ok_failed(client, api_env):
    missing = _ok(client.get(f"{API}/acceptance"))
    assert set(missing) == {"status", "summary", "report_md", "message", "artifacts"}
    assert missing["status"] == "missing"
    assert missing["summary"] is None and missing["report_md"] is None
    assert missing["artifacts"] == []
    assert missing["message"]

    eval_dir = api_env["eval_dir"]
    eval_dir.mkdir()
    skipped_summary = {"status": "skipped", "reason": "no_api_key", "message": "无 Key，未运行"}
    (eval_dir / "experience_summary.json").write_text(
        json.dumps(skipped_summary, ensure_ascii=False), encoding="utf-8"
    )
    (eval_dir / "experience_report.md").write_text("# 经验验收\n\n未运行。\n", encoding="utf-8")
    skipped = _ok(client.get(f"{API}/acceptance"))
    assert skipped["status"] == "skipped"
    assert skipped["summary"] == skipped_summary  # 原样透传，不编造数字
    assert skipped["report_md"] == "# 经验验收\n\n未运行。\n"
    assert skipped["message"] == "无 Key，未运行"
    assert set(skipped["artifacts"]) == {"experience_summary.json", "experience_report.md"}

    ok_summary = {
        "status": "ok",
        "with_experience": {"mechanism_top1": 0.6},
        "without_experience": {"mechanism_top1": 0.5},
    }
    (eval_dir / "experience_summary.json").write_text(
        json.dumps(ok_summary, ensure_ascii=False), encoding="utf-8"
    )
    ok = _ok(client.get(f"{API}/acceptance"))
    assert ok["status"] == "ok" and ok["summary"] == ok_summary

    (eval_dir / "experience_summary.json").write_text("{broken json", encoding="utf-8")
    malformed = _ok(client.get(f"{API}/acceptance"))
    assert malformed["status"] == "failed"
    assert malformed["summary"] is None
    assert malformed["report_md"] == "# 经验验收\n\n未运行。\n"
    assert "解析失败" in malformed["message"]

    (eval_dir / "experience_summary.json").write_text(
        json.dumps({"status": "failed", "message": "runner 失败"}, ensure_ascii=False),
        encoding="utf-8",
    )
    failed = _ok(client.get(f"{API}/acceptance"))
    assert failed["status"] == "failed" and failed["summary"]["status"] == "failed"
    assert failed["message"] == "runner 失败"
