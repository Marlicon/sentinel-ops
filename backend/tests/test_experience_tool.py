"""search_experience 工具层测试：active-only、安全投影、禁用臂、参数边界、用量留痕。"""

from __future__ import annotations

import json

import pytest

from app.experience import service
from app.tools.executor import ToolContext, execute_tool


@pytest.fixture
def exp_ready(tmp_path, monkeypatch):
    db = tmp_path / "experience.sqlite"
    monkeypatch.setenv("SENTINEL_EXPERIENCE_DB_PATH", str(db))
    rebuilt = service.rebuild_cards(db_path=db)
    assert len(rebuilt["created"]) == 15
    for item in service.list_cards(status="draft", db_path=db)["items"]:
        service.publish_card(item["id"], item["version"], "tester", "test publish", db_path=db)
    return db


def test_search_experience_returns_active_safe_cards(exp_ready):
    ctx = ToolContext(session_id="s-tool", turn_id=2, trace_id="tr-tool", experience_record_usage=False)
    res = execute_tool(
        "search_experience",
        {"query": "固件版本 回滚 升级后异常 工单激增", "metric_id": "ticket_count", "top_k": 3},
        context=ctx,
    )
    assert res["ok"] is True
    assert res["disabled"] is False
    assert res["is_evidence"] is False
    assert list(res.keys())[-1] == "is_evidence"
    assert 1 <= res["count"] <= 3
    assert res["count"] == len(res["items"])
    blob = json.dumps(res, ensure_ascii=False)
    assert len(blob) <= 3880
    assert "sources" not in blob and "CASE-" not in blob and "service_ticket#" not in blob
    for item in res["items"]:
        assert item["is_evidence"] is False
        assert "sources" not in item and "evidence_refs" not in item
        assert item["card_id"] and item["version"] and item["mechanism_id"]
        assert item["recommended_actions"]
        assert "preferred_action_code" in item["action_stats"]
        # 效应统计以 approved 为分母的口径说明必须保留
        assert "approved" in item["action_stats"].get("denominator_note", "")
    event = ctx.experience_events[-1]
    assert event["disabled"] is False
    assert len(event["returned_cards"]) == res["count"]
    assert event["recorded_usage"] is False


def test_search_experience_disabled_arm_returns_empty_without_db_usage(exp_ready):
    before = service.get_card("FW_RELEASE_REGRESSION:v1")["usage"]
    ctx = ToolContext(session_id="s-disabled", experience_disabled=True, experience_record_usage=True)
    res = execute_tool("search_experience", {"query": "固件 回滚 工单激增"}, context=ctx)
    assert res["ok"] is True
    assert res["items"] == [] and res["count"] == 0 and res["disabled"] is True
    assert res["is_evidence"] is False
    assert ctx.experience_events[-1]["disabled"] is True
    assert ctx.experience_events[-1]["returned_cards"] == []
    after = service.get_card("FW_RELEASE_REGRESSION:v1")["usage"]
    assert len(after) == len(before)


def test_search_experience_only_active_and_usage_written_when_enabled(exp_ready):
    ctx = ToolContext(session_id="s-usage", turn_id=3, trace_id="tr-usage", experience_record_usage=True)
    res = execute_tool(
        "search_experience", {"query": "固件版本 回滚 升级后异常 工单激增"},
        context=ctx,
    )
    assert res["ok"] and res["items"]
    assert ctx.experience_events[-1]["recorded_usage"] is True
    card_id = res["items"][0]["card_id"]
    version = res["items"][0]["version"]
    card = service.get_card(f"{card_id}:v{version}")
    assert card["usage"], "在线调用应写入使用记录"
    assert card["usage"][0]["session_id"] == "s-usage"
    # 停用当前 active 后，下一次查询查不到该卡；其他 active 也不会“顶替”成停用卡。
    service.disable_card(f"{card_id}:v{version}", "tester", "停用", db_path=exp_ready)
    res2 = execute_tool("search_experience", {"query": "固件版本 回滚 升级后异常 工单激增", "metric_id": "ticket_count"}, context=ctx)
    assert all(i["card_id"] != card_id for i in res2["items"])
    # 精准按机制 id 查询且已停用：若 metric 只匹配停用卡，应返回空
    only = execute_tool("search_experience", {"query": "ticket_count", "metric_id": "ticket_count"}, context=ctx)
    assert all(i["mechanism_id"] != card_id for i in only["items"])


def test_search_experience_validation_rejects_extra_and_bounds(exp_ready):
    ctx = ToolContext(experience_record_usage=False)
    for bad in [
        {"query": "x", "card_id": "FW_RELEASE_REGRESSION"},
        {"query": "x", "version": 1},
        {"query": "x", "status": "active"},
        {"query": "x", "sql": "SELECT 1"},
        {"query": "", "top_k": 3},
        {"query": "x", "top_k": 4},
        {"query": "x", "top_k": 0},
    ]:
        res = execute_tool("search_experience", bad, context=ctx)
        assert res["ok"] is False, bad
        assert "参数校验失败" in res["reason"] or "可调用" in res["reason"]


def test_search_experience_missing_db_is_empty_not_error(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_EXPERIENCE_DB_PATH", str(tmp_path / "no-such-dir" / "none.sqlite"))
    ctx = ToolContext(experience_record_usage=False)
    res = execute_tool("search_experience", {"query": "固件 升级 异常"}, context=ctx)
    assert res["ok"] is True and res["items"] == [] and res["count"] == 0
    assert res["is_evidence"] is False
