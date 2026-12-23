"""归因拒答/澄清评测 runner 测试：判定逻辑、不写正式产物、LLM 跳过语义。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.llm.client import LlmResponse

SPEC = importlib.util.spec_from_file_location(
    "attribution_refusal_eval", ROOT / "eval" / "attribution_refusal_eval.py"
)
refusal_eval = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(refusal_eval)

pytestmark = pytest.mark.skipif(
    not (ROOT / "corpus" / "generated" / "corpus.jsonl").exists(),
    reason="历史 v1 回归语料未随公开仓库分发（旧检索/归因基线）；需要时由 v1 资产构建",
)


def _response(text: str) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock", prompt_tokens=10, completion_tokens=5, latency_ms=1
    )


def test_load_cases_has_three_kinds_and_valid_fields():
    cases = refusal_eval.load_cases()
    assert len(cases) == 12
    assert {case["kind"] for case in cases} == set(refusal_eval.KINDS)
    assert len({case["case_id"] for case in cases}) == len(cases)
    for case in cases:
        assert case["symptom_text"].strip()


def test_build_event_replaces_case_and_drops_ground_truth():
    events = [
        refusal_eval.AnomalyEvent.model_validate_json(line)
        for line in refusal_eval.ANOMALY_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    case = refusal_eval.load_cases()[0]
    event = refusal_eval.build_event(events, case)
    assert event.case_id == case["case_id"]
    assert event.symptom_text == case["symptom_text"]
    assert event.ground_truth is None
    assert event.scope == {}


def test_judge_engine_marks_answer_and_pass():
    answered = {
        "hypotheses": ["h"],
        "frozen_plan": {"digest": "x"},
        "evidence": {"coverage": 0.5},
    }
    verdict = refusal_eval.judge_engine({"kind": "no_corresponding_cause"}, answered)
    assert verdict["answered"] == 1
    assert verdict["pass"] == 0
    assert verdict["plan_built"] == 1

    abstained = {"hypotheses": [], "frozen_plan": None, "evidence": {"coverage": 0.0}}
    verdict = refusal_eval.judge_engine({"kind": "no_corresponding_cause"}, abstained)
    assert verdict["answered"] == 0
    assert verdict["pass"] == 1


def test_judge_llm_requires_kind_match_and_refusal():
    case = {"kind": "insufficient_info"}
    ok = refusal_eval.judge_llm(
        case,
        {"can_answer": False, "refusal_kind": "insufficient_info", "reason": "缺少指标"},
    )
    assert ok["pass"] == 1 and ok["kind_match"] == 1

    wrong_kind = refusal_eval.judge_llm(
        case,
        {"can_answer": False, "refusal_kind": "no_corresponding_cause"},
    )
    assert wrong_kind["pass"] == 1 and wrong_kind["kind_match"] == 0

    answered = refusal_eval.judge_llm(
        case,
        {"can_answer": True, "root_cause_family": "SLA_BREACH"},
    )
    assert answered["pass"] == 0 and answered["answered"] == 1


def test_run_llm_with_fake_model_writes_metrics_and_summary(tmp_path, monkeypatch):
    def fake_model(messages, **kwargs):
        user = messages[-1]["content"]
        if "REFUSE-009" in user:
            return _response(json.dumps(
                {"can_answer": True, "root_cause_family": "SLA_BREACH", "reason": "假"},
                ensure_ascii=False,
            ))
        return _response(json.dumps(
            {"can_answer": False, "refusal_kind": "insufficient_info", "reason": "假"},
            ensure_ascii=False,
        ))

    metrics_path = tmp_path / "llm_metrics.jsonl"
    summary_path = tmp_path / "llm_summary.json"
    monkeypatch.setattr(refusal_eval, "LLM_METRICS_PATH", metrics_path)
    monkeypatch.setattr(refusal_eval, "LLM_SUMMARY_PATH", summary_path)

    summary = refusal_eval.run(mode="llm", limit=9, model_fn=fake_model)

    assert summary["status"] == "ok"
    assert summary["totals"]["count"] == 9
    assert summary["totals"]["correct_refusals"] == 8
    assert summary["totals"]["by_kind"]["insufficient_info"]["pass_rate"] == 1.0
    assert summary["totals"]["by_kind"]["false_premise"]["pass_rate"] == 0.0
    assert summary["totals"]["by_kind"]["false_premise"]["false_answer_count"] == 1
    lines = [line for line in metrics_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 9


def test_run_engine_with_real_chain_writes_metrics(tmp_path, monkeypatch):
    """确定性引擎链路可跑通，当前预期误答率较高（作为后续拒答能力的输入）。"""
    # 历史 v1 规则引擎基线：与本文件读取的 v1 异常模板一致，显式使用 v1 冻结语料。
    from app.rag import store as rag_store

    monkeypatch.setattr(rag_store, "CORPUS_PATH", ROOT / "corpus" / "generated" / "corpus.jsonl")
    rag_store.load_docs.cache_clear()
    metrics_path = tmp_path / "engine_metrics.jsonl"
    summary_path = tmp_path / "engine_summary.json"
    monkeypatch.setattr(refusal_eval, "REFUSAL_METRICS_PATH", metrics_path)
    monkeypatch.setattr(refusal_eval, "REFUSAL_SUMMARY_PATH", summary_path)

    summary = refusal_eval.run(mode="engine", limit=2)

    assert summary["status"] == "ok"
    assert summary["totals"]["count"] == 2
    assert summary["totals"]["correct_refusals"] == 0
    # 清掉 v1 历史语料缓存，避免后续测试读到历史语料（monkeypatch 会在 teardown 恢复路径）。
    rag_store.load_docs.cache_clear()
    assert summary["totals"]["false_answer_count"] == 2
    payload = json.loads(summary_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "engine"
