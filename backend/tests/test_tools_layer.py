"""工具层测试：A/B 工具清单、证据回查、只读 SQL 白名单与写动作边界。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.actions import store
from app.common import data_paths
from app.domain.agent import FrozenPlan
from app.main import app
from app.tools.actions import (
    CreateDraftArgs,
    RecordOutcomeArgs,
    create_ticket_draft,
    record_outcome,
)
from app.tools.evidence import FetchEvidenceArgs, fetch_evidence_doc
from app.tools.registry import manifest, tool_spec
from app.tools.sql import run_sql


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "actions.db")
    return tmp_path


def test_manifest_has_sixteen_a_and_two_b():
    m = manifest()
    # 现口径：16 个 A 类（13 + search_experience + query_database + generate_report）+ 2 个 B 类。
    assert m["counts"]["a"] == 16
    assert m["counts"]["b"] == 2
    assert m["counts"]["internal"] == 9
    assert tool_spec("run_sql_readonly").layer == "A"
    assert tool_spec("submit_ticket").layer == "B"
    assert tool_spec("submit_ticket").mcp_exposed is False


def _any_evidence_ref() -> str:
    """从语料取真实证据 ref，避免硬编码工单号随数据重建漂移。"""
    import json
    corpus = data_paths.CORPUS_PATH
    for line in corpus.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        doc = json.loads(line)
        if doc["kind"] == "evidence_doc":
            return doc["provenance"]["ref"]
    pytest.skip("语料未构建")


def test_fetch_evidence_doc():
    r = fetch_evidence_doc(FetchEvidenceArgs(ref=_any_evidence_ref()))
    assert r["found"] is True
    assert r["channel"] == "evidence"
    assert r["text"]
    miss = fetch_evidence_doc(FetchEvidenceArgs(ref="service_ticket#TK-NOT-EXIST"))
    assert miss["found"] is False and miss["reason"] == "ref_not_found"


def test_readonly_sql_blocks_writes_and_union():
    assert run_sql("DELETE FROM agent_metric_daily")["ok"] is False
    assert "校验失败" in run_sql("DELETE FROM agent_metric_daily")["reason"]
    assert run_sql(
        "SELECT * FROM agent_metric_daily UNION SELECT * FROM agent_metric_daily"
    )["ok"] is False
    assert run_sql("SELECT * FROM secret_table")["ok"] is False


def test_readonly_sql_injects_scope_and_limit():
    r = run_sql(
        "SELECT region, value FROM agent_metric_daily WHERE metric_id='ticket_count'",
        scope_region="华南", limit=3,
    )
    assert r["ok"] is True
    assert len(r["rows"]) <= 3
    assert "华南" in r["sql"]
    assert r["explain"]
    # EXPLAIN 双阈值：无过滤条件的全表扫描必须拒绝
    scan = run_sql("SELECT region, value FROM agent_metric_daily")
    assert scan["ok"] is False and "全表扫描" in scan["reason"]


def test_a_draft_and_b_outcome(isolated_store):
    plan = FrozenPlan(
        case_id="CASE-FIRM-01", root_cause_label="固件版本回滚", owner_role="service-ops",
        sop_ref="SOP-FIRMWARE-ROLLBACK", actions=["回滚固件"], evidence_refs=["EVD-1"],
        impact={"region": "华南", "priority": "HIGH"}, digest="tool-d1",
    )
    draft = create_ticket_draft(CreateDraftArgs(plan=plan, case_id="CASE-FIRM-01"))
    assert draft["status"] == "PENDING_APPROVAL"
    again = create_ticket_draft(CreateDraftArgs(plan=plan, case_id="CASE-FIRM-01"))
    assert again["duplicate"] is True
    outcome = record_outcome(RecordOutcomeArgs(
        ticket_id=draft["ticket_id"], actual_root_cause="固件版本回滚",
        satisfaction=4.5, closed=True, actor="tester", note="已复测",
    ))
    assert outcome["after"] is not None
    assert outcome["eligible_for_experience"] in (True, False)


def test_tools_api_manifest(isolated_store):
    with TestClient(app) as client:
        r = client.get("/api/v1/tools/manifest")
        assert r.status_code == 200
        assert r.json()["data"]["counts"] == {"a": 16, "b": 2, "internal": 9}
        r = client.post("/api/v1/tools/sql-readonly", json={"sql": "SELECT 1", "limit": 1})
        assert r.status_code == 200
