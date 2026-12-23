"""外部方法基线 runner 测试：判定逻辑、产物写出与 skipped 语义，不依赖真实密钥。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.llm.client import LlmResponse

SPEC = importlib.util.spec_from_file_location(
    "external_baseline_eval", ROOT / "eval" / "external_baseline_eval.py"
)
external_baseline_eval = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(external_baseline_eval)


def _response(text: str) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock", prompt_tokens=10, completion_tokens=5, latency_ms=1
    )


def test_judge_scores_family_and_abstain():
    case = external_baseline_eval.load_cases()[0]
    gt = case.ground_truth
    hit = external_baseline_eval.judge(
        case,
        {
            "root_cause_family": gt.root_cause_family.value.lower(),
            "owner_role": gt.expected_owner.upper(),
            "sop_ref": gt.expected_sop.lower(),
        },
    )
    assert hit["accuracy@1"] == 1
    assert hit["owner_hit"] == 1
    assert hit["sop_hit"] == 1
    assert hit["abstain"] == 0

    missed = external_baseline_eval.judge(
        case, {"root_cause_family": "UNKNOWN", "owner_role": "unknown"}
    )
    assert missed["accuracy@1"] == 0
    assert missed["abstain"] == 1


def test_generic_retrieve_excludes_case_cards():
    hits = external_baseline_eval.generic_retrieve("华南 大区 IOT 工单 固件版本 异常")
    assert hits
    assert all(hit["kind"] in external_baseline_eval.GENERIC_RAG_KINDS for hit in hits)
    assert all(hit["kind"] != "anomaly_case" for hit in hits)


def test_run_with_fake_model_writes_metrics_and_summary(tmp_path, monkeypatch):
    gold = {
        case.case_id: case.ground_truth.root_cause_family.value
        for case in external_baseline_eval.load_cases()
    }

    def fake_model(messages, **kwargs):
        user = messages[-1]["content"]
        case_id = next((cid for cid in gold if cid in user), "")
        return _response(json.dumps(
            {"root_cause_family": gold.get(case_id, "UNKNOWN"), "reason": "fake"},
            ensure_ascii=False,
        ))

    metrics_path = tmp_path / "metrics.jsonl"
    summary_path = tmp_path / "summary.json"
    monkeypatch.setattr(external_baseline_eval, "METRICS_PATH", metrics_path)
    monkeypatch.setattr(external_baseline_eval, "SUMMARY_PATH", summary_path)
    monkeypatch.setattr(external_baseline_eval, "BASELINE_METRICS", tmp_path / "missing.jsonl")

    summary = external_baseline_eval.run(
        methods=["llm_direct", "generic_rag"], limit=3, model_fn=fake_model
    )

    assert summary["status"] == "ok"
    assert summary["methods"]["llm_direct"]["n"] == 3
    assert summary["methods"]["generic_rag"]["n"] == 3
    assert summary["methods"]["llm_direct"]["accuracy@1"] == 1.0
    assert summary["methods"]["generic_rag"]["accuracy@1"] == 1.0
    assert summary["comparison"]["biz_rag"] == {"available": False}
    lines = [line for line in metrics_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 6
    assert json.loads(summary_path.read_text(encoding="utf-8"))["total_records"] == 6


def test_main_writes_skipped_without_model(tmp_path, monkeypatch):
    summary_path = tmp_path / "summary.json"
    monkeypatch.setattr(external_baseline_eval, "SUMMARY_PATH", summary_path)
    monkeypatch.setattr(external_baseline_eval, "enabled", lambda feature: False)

    assert external_baseline_eval.main([]) == 0
    payload = json.loads(summary_path.read_text(encoding="utf-8"))
    assert payload["status"] == "skipped"
    assert "reason" in payload
