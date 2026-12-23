"""核心检索 / 工具 / 归因 / 报告内核测试（单运行时收口后）。

旧确定性图与其测试已删除；此处只验证仍然保留的显式规则引擎、RAG 与工具。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.attribution.engine import AblationMode, attribute
from app.common import data_paths
from app.domain.anomaly import AnomalyEvent
from app.rag.retriever import reflect, retrieve
from app.tools.metrics import QueryMetricArgs, query_metric

ROOT = Path(__file__).resolve().parents[2]
# 历史回归：本文件验证的显式规则归因/旧 RAG 基线基于 v1 冻结语料（v2 新诊断走
# agentic 四终态契约，不在这里混用）。运行时默认路径已切 v2；本测试显式读 v1 历史数据。
ANOMALY_PATH = data_paths.DATA_ROOT / "baseline_v1" / "anomaly_events.jsonl"

pytestmark = pytest.mark.skipif(
    not (ROOT / "corpus" / "generated" / "corpus.jsonl").exists(),
    reason="历史 v1 回归语料未随公开仓库分发（旧检索/归因基线）；需要时由 v1 资产构建",
)


@pytest.fixture(autouse=True)
def _historical_v1_corpus(monkeypatch):
    from app.rag import store as rag_store

    monkeypatch.setattr(rag_store, "CORPUS_PATH", ROOT / "corpus" / "generated" / "corpus.jsonl")
    rag_store.load_docs.cache_clear()
    yield
    rag_store.load_docs.cache_clear()


def _cases() -> list[AnomalyEvent]:
    return [
        AnomalyEvent.model_validate_json(line)
        for line in ANOMALY_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------- 检索 ----------

def test_hybrid_retrieve_returns_hits():
    hits = retrieve("华南 IOT 工单激增 固件版本", top_n=5)
    assert hits and len(hits) <= 5
    assert all(h.rrf_score > 0 for h in hits)
    assert hits[0].rrf_score >= hits[-1].rrf_score


def test_reflection_reports_coverage():
    first = retrieve("SLA 超期率突增 客服积压 根因", top_n=6)
    _, coverage = reflect("SLA 超期率突增 客服积压 根因", first)
    assert "first_pass" in coverage and "final" in coverage
    assert coverage["final"] >= coverage["first_pass"]


def test_leave_one_family_out_filters_cases():
    anchors = _cases()[::9]
    for case in anchors[:2]:
        family = case.ground_truth.root_cause_family.value
        hits = retrieve(case.symptom_text, holdout_family=family, top_n=8)
        case_hits = [h for h in hits if h.kind == "anomaly_case" and h.root_cause_family == family]
        assert case_hits == [], f"{family} 案例未被留出"


# ---------- 工具 ----------

def test_query_metric_returns_reduced_summary():
    summary = query_metric(QueryMetricArgs(metric_id="ticket_count", group_by=["region"], limit=3))
    assert summary.total > 0
    assert len(summary.slices) <= 3
    assert summary.raw_ref.startswith("result#")


def test_query_metric_rejects_unknown_dimension():
    with pytest.raises(ValueError):
        QueryMetricArgs(metric_id="ticket_count", group_by=["nonexistent_dim"])


# ---------- 显式规则归因（离线基线） ----------

def test_three_ablation_modes_produce_distinct_results():
    case = _cases()[0]
    no = attribute(case, AblationMode.NO_RAG)
    tech = attribute(case, AblationMode.TECH_RAG)
    biz = attribute(case, AblationMode.BIZ_RAG)
    assert no["hypotheses"] == [] and no["frozen_plan"] is None
    assert tech["hypotheses"] or biz["hypotheses"]
    assert biz["evidence"]["evidence_hit_count"] > 0
    assert any(s.cross_subtree for s in biz["jump_path"])


def test_rule_baseline_hits_most_expected_root_causes_on_v1():
    """显式规则引擎只作离线基线/图谱兜底：v1 抽样 5 族中允许已知 1 条错族（CASE-106）。"""
    hits = 0
    sampled = _cases()[::10]
    for case in sampled:
        result = attribute(case, AblationMode.BIZ_RAG)
        assert result["hypotheses"], case.case_id
        matched = result["hypotheses"][0].family == case.ground_truth.root_cause_family.value
        hits += matched
        plan = result["frozen_plan"]
        assert plan is not None and plan.digest
        if matched:
            assert plan.owner_role == case.ground_truth.expected_owner
            assert plan.sop_ref == case.ground_truth.expected_sop
    assert hits >= len(sampled) - 1


def test_ground_truth_never_leaks_into_retrieval_query():
    case = _cases()[0]
    result = attribute(case, AblationMode.BIZ_RAG)
    labels = {case.ground_truth.root_cause_label, case.ground_truth.root_cause_text}
    for hit in result["retrieval_hits"]:
        assert hit.title not in labels or hit.kind == "anomaly_case"


def test_anomalies_have_complete_ground_truth():
    cases = _cases()
    assert len(cases) == 50
    for case in cases:
        gt = case.ground_truth
        assert gt.expected_owner and gt.expected_sop and gt.expected_drill_path
        assert gt.variant_axis.value in {
            "dimension_mask", "companion_noise", "precedent_availability",
            "propagation_depth", "window_overlap",
        }
