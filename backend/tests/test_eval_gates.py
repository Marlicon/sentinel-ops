"""B4-2 评测台与门禁四连测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.eval import gates, service

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    not (ROOT / "eval" / "run_metrics.jsonl").exists(),
    reason="历史 v1 运行明细 eval/run_metrics.jsonl 未随公开仓库分发；需要时由 v1 资产生成",
)


def test_summary_exposes_three_numbers():
    data = service.summary()
    assert data["available"] is True
    assert data["three_numbers"]["in_distribution_accuracy"] == 1.0
    assert data["three_numbers"]["out_of_distribution_accuracy"] == 0.2
    assert data["three_numbers"]["avg_jump_steps"] == 3.6
    assert data["by_mode"]["no_rag"]["in_distribution"]["accuracy@1"] == 0.0


def test_gates_all_pass_when_nothing_changed(monkeypatch):
    """digest 与基线一致时四连全绿；用固定状态驱动，不依赖仓库当前产物。"""
    summary = service.summary()
    baseline = gates._raw_baseline()
    records = service.load_records()
    monkeypatch.setattr(gates, "leakage_check", lambda: {
        "passed": True, "build_errors": [], "runtime_leaks": [], "docs_checked": 288,
    })
    monkeypatch.setattr(gates.service, "summary", lambda *a, **k: summary)
    monkeypatch.setattr(gates.service, "load_records", lambda *a, **k: records)
    monkeypatch.setattr(gates.service, "current_digest", lambda *a, **k: baseline["digest"])
    monkeypatch.setattr(gates, "_raw_baseline", lambda: baseline)

    result = gates.check_all(record_decision=False)
    assert result["passed"] is True
    assert [g["gate"] for g in result["gates"]] == [
        "leakage", "regression_zero", "new_pass_at_least_one", "cost_and_steps"
    ]
    assert all(g["passed"] for g in result["gates"])


def test_new_pass_requires_added_case(monkeypatch):
    """有变更但没有新增通过 case 时，new_pass 必须判失败（不能静默放行）。"""
    baseline = gates._raw_baseline()
    records = service.load_records()
    monkeypatch.setattr(gates, "_raw_baseline", lambda: baseline)
    monkeypatch.setattr(gates.service, "load_records", lambda *a, **k: records)
    monkeypatch.setattr(gates.service, "current_digest", lambda *a, **k: "digest-changed")

    result = gates.new_pass_check()
    assert result["passed"] is False
    assert result["count"] == 0


def test_current_repo_gates_have_no_regression():
    """当前仓库状态：防泄漏 / 零退步 / 成本三连必须通过；新增通过一连如实反映。"""
    result = gates.check_all(record_decision=False)
    by_gate = {g["gate"]: g for g in result["gates"]}
    assert by_gate["leakage"]["passed"] is True
    assert by_gate["regression_zero"]["passed"] is True
    assert by_gate["cost_and_steps"]["passed"] is True
    new_pass = by_gate["new_pass_at_least_one"]
    assert new_pass["passed"] is (new_pass.get("count", 0) >= 1 or bool(new_pass.get("no_change")))


def test_regression_detects_drop():
    fake = service.summary()
    fake["by_mode"]["biz_rag"]["in_distribution"]["accuracy@1"] = 0.5
    result = gates.regression_check(fake)
    assert result["passed"] is False
    assert any(r["metric"] == "accuracy@1" for r in result["regressions"])


def test_gate_reasons_and_decision_record(tmp_path, monkeypatch):
    """落盘字段齐备：四连理由、基线/当前 digest、采纳决定。"""
    summary = service.summary()
    baseline = gates._raw_baseline()
    records = service.load_records()
    monkeypatch.setattr(gates, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(gates, "leakage_check", lambda: {
        "passed": True, "build_errors": [], "runtime_leaks": [], "docs_checked": 288,
    })
    monkeypatch.setattr(gates.service, "summary", lambda *a, **k: summary)
    monkeypatch.setattr(gates.service, "load_records", lambda *a, **k: records)
    monkeypatch.setattr(gates.service, "current_digest", lambda *a, **k: baseline["digest"])
    monkeypatch.setattr(gates, "_raw_baseline", lambda: baseline)

    result = gates.check_all(record_decision=True)
    assert result["decision"] == "采纳变更"
    assert result["baseline_digest"] == result["current_digest"]
    assert all(g.get("reason") for g in result["gates"])
    lines = gates.DECISIONS_PATH.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["gates"][0]["gate"] == "leakage"


def test_regression_report_written_on_drop(tmp_path, monkeypatch):
    """退步时生成书面说明，且内容含模式/split/指标/delta。"""
    monkeypatch.setattr(gates, "REGRESSION_REPORT_PATH", tmp_path / "regression_report.md")
    result = {
        "checked_at": "2026-12-09T00:00:00",
        "baseline_digest": "base1",
        "current_digest": "curr1",
        "gates": [{"gate": "regression_zero", "passed": False, "regressions": [
            {"mode": "biz_rag", "split": "in_distribution", "metric": "accuracy@1", "delta": -0.5}
        ]}],
    }
    path = gates._write_regression_report(result)
    assert path is not None
    text = gates.REGRESSION_REPORT_PATH.read_text(encoding="utf-8")
    assert "biz_rag" in text and "accuracy@1" in text and "-0.5" in text
    assert "必须填写" in text


def test_failure_distribution_counts_evidence_gap():
    records = [
        {"evidence_coverage": 0.2, "jump_steps": 2},
        {"evidence_coverage": 1.0, "jump_steps": 9},
    ]
    data = gates.failure_distribution(records)
    assert data["counts"]["insufficient_retrieval"] == 1
    assert data["counts"]["drill_non_convergence"] == 1


def test_eval_api(client: TestClient):
    response = client.get("/api/v1/eval/summary")
    assert response.status_code == 200
    assert response.json()["data"]["available"] is True
    gates_response = client.get("/api/v1/eval/gates")
    assert gates_response.status_code == 200
    payload = gates_response.json()["data"]
    by_gate = {g["gate"]: g for g in payload["gates"]}
    assert by_gate["leakage"]["passed"] is True
    assert by_gate["regression_zero"]["passed"] is True
    assert by_gate["cost_and_steps"]["passed"] is True


def test_external_and_refusal_eval_api(client: TestClient):
    external = client.get("/api/v1/eval/external")
    assert external.status_code == 200
    ext = external.json()["data"]
    assert ext["available"] is True
    assert set(ext["methods"]) >= {"llm_direct", "generic_rag"}
    assert ext["comparison"]["biz_rag"]["available"] is True

    refusal = client.get("/api/v1/eval/refusal")
    assert refusal.status_code == 200
    ref = refusal.json()["data"]
    assert ref["available"] is True
    assert ref["totals"]["count"] == 12
    assert ref["llm_reference"]["status"] == "ok"


def test_rag_retrieval_eval_api(client: TestClient):
    rag = client.get("/api/v1/eval/rag")
    assert rag.status_code == 200
    data = rag.json()["data"]
    assert data["available"] is True
    assert data["backend"] in {"sqlite_vec", "numpy"}
    assert len(data["configs"]) == 5
    assert set(data["answers"]) == {"怎么切块", "什么向量库", "效果怎么评"}
    baseline = next(c for c in data["configs"] if c["name"] == "structured_w0.3")
    assert baseline["metrics"]["scope_violations"] == 0
    assert baseline["metrics"]["citation_accuracy"] > 0.8
