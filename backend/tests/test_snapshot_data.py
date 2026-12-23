"""sentinelops_data_v2 数据契约测试。

验证 260 条异常（240 主 case + 20 鲁棒），覆盖 5 根因族与 5 条变体轴，
主 case ground truth 字段齐备；并核对 v2 冻结包的核心表与行数。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.common import data_paths

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = data_paths.PACK_DB
ANOMALIES = data_paths.LABELED_ANOMALIES_PATH


@pytest.fixture(scope="module")
def anomalies() -> list[dict]:
    if not ANOMALIES.exists():
        pytest.skip("sentinelops_data_v2 异常事件缺失")
    return [json.loads(line) for line in ANOMALIES.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_case_count_and_families(anomalies: list[dict]) -> None:
    assert len(anomalies) == 260
    main = [e for e in anomalies if e["ground_truth"].get("expected_behavior") == "ATTRIBUTE"]
    robust = [e for e in anomalies if e["ground_truth"].get("expected_behavior") != "ATTRIBUTE"]
    assert len(main) == 240 and len(robust) == 20
    families = {e["ground_truth"]["root_cause_family"] for e in main}
    assert families == {
        "FIRMWARE_ONBOARDING", "CAMPAIGN_EXPIRY", "SLA_BREACH",
        "SATISFACTION_DROP", "CONTRACT_RISK",
    }
    counts = {family: sum(e["ground_truth"]["root_cause_family"] == family for e in main) for family in families}
    # 15 个机制 × 每机制 16 条主 case；各家族机制数为 3/4/2/3/3，因此按 16 的倍数分布。
    assert sum(counts.values()) == 240
    assert sorted(counts.values()) == [32, 48, 48, 48, 64]


def test_all_variant_axes_covered(anomalies: list[dict]) -> None:
    main = [e for e in anomalies if e["ground_truth"].get("expected_behavior") == "ATTRIBUTE"]
    axes = {e["ground_truth"]["variant_axis"] for e in main}
    assert axes == {
        "dimension_mask", "companion_noise", "precedent_availability",
        "propagation_depth", "window_overlap",
    }


def test_ground_truth_fields_complete(anomalies: list[dict]) -> None:
    required = {
        "case_id", "root_cause_family", "root_cause_label", "root_cause_text",
        "expected_drill_path", "expected_owner", "expected_sop",
        "expected_evidence_refs", "cross_subtree_jump",
        "variant_axis", "variant_value", "difficulty_tier",
    }
    for event in [e for e in anomalies if e["ground_truth"].get("expected_behavior") == "ATTRIBUTE"]:
        gt = event["ground_truth"]
        assert required <= set(gt), f"{event['case_id']} 缺字段: {required - set(gt)}"
        assert gt["expected_evidence_refs"], f"{event['case_id']} 缺证据引用"
        assert gt["expected_drill_path"], f"{event['case_id']} 缺跳转路径"
        assert event["leakage_group"] == gt["mechanism_id"]
    for event in [e for e in anomalies if e["ground_truth"].get("expected_behavior") != "ATTRIBUTE"]:
        assert event["ground_truth"]["expected_behavior"] in {"ABSTAIN", "CLARIFY", "FLAG_PREMISE"}


def test_v2_pack_tables_and_rows() -> None:
    if not SNAPSHOT.exists():
        pytest.skip("sentinelops_data_v2 数据包不存在")
    conn = sqlite3.connect(SNAPSHOT)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "enterprise_customer", "user_account", "product_package", "marketing_campaign",
            "sales_order", "service_contract", "service_ticket", "ticket_satisfaction",
            "agent_metric_daily", "agent_runtime_anomaly", "contract_document",
            "contract_version", "contract_clause", "contract_sla_term", "contract_penalty_tier",
        } <= tables
        assert conn.execute("SELECT COUNT(*) FROM enterprise_customer").fetchone()[0] == 144
        assert conn.execute("SELECT COUNT(*) FROM agent_metric_daily").fetchone()[0] == 1929692
        assert conn.execute("SELECT COUNT(*) FROM agent_runtime_anomaly").fetchone()[0] == 260
        assert conn.execute("SELECT COUNT(*) FROM contract_version").fetchone()[0] == 37
        assert conn.execute("SELECT COUNT(*) FROM contract_clause").fetchone()[0] == 5151
        assert conn.execute("SELECT COUNT(*) FROM contract_document").fetchone()[0] == 24
        assert conn.execute("SELECT COUNT(*) FROM contract_version").fetchone()[0] == 37
    finally:
        conn.close()
