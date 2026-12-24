"""agentic 评测 runner 测试（整改 R4）。

用脚本化假模型验证评测链路本身：判定逻辑、防泄漏上下文透传、skip 语义。
不依赖真实密钥，也不写 eval/ 下的正式产物。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.llm.client import LlmResponse, ToolCall

SPEC = importlib.util.spec_from_file_location("agentic_eval", ROOT / "eval" / "agentic_eval.py")
agentic_eval = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(agentic_eval)


def resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock", prompt_tokens=12, completion_tokens=6, latency_ms=1,
        tool_calls=tool_calls,
    )


def call(name: str, args: dict, call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))


@pytest.fixture
def case():
    return agentic_eval.load_cases()[0]


def scripted_model(plan: dict):
    """第一轮检索，第二轮产出草案，第三轮给结论。"""

    def fn(messages, **kwargs):
        tool_messages = [m for m in messages if m["role"] == "tool"]
        if not tool_messages:
            return resp(tool_calls=(call("search_knowledge", {"query": "工单激增 固件"}, "c1"),))
        if len(tool_messages) == 1:
            return resp(tool_calls=(call("create_ticket_draft", {
                "plan": plan, "case_id": plan["case_id"],
            }, "c2"),))
        return resp(text=f"根因：{plan['root_cause_label']}，证据已核对。")

    return fn


def test_build_user_excludes_ground_truth(case):
    text = agentic_eval.build_user(case)
    gt = case.ground_truth
    assert gt.root_cause_label not in text
    assert gt.expected_sop not in text
    assert case.symptom_text in text


def test_run_case_scores_correct_draft(case, monkeypatch):
    gt = case.ground_truth
    plan = {
        "case_id": case.case_id,
        "root_cause_label": gt.root_cause_label,
        "owner_role": gt.expected_owner,
        "sop_ref": gt.expected_sop,
        "actions": ["回滚固件"],
        "evidence_refs": gt.expected_evidence_refs[:2],
        "impact": {},
    }
    monkeypatch.setattr(
        "app.tools.actions.create_ticket_draft",
        lambda args: {"ticket_id": "RECT-TEST-0001", "duplicate": False},
    )
    record = agentic_eval.run_case(case, "in_distribution", model_fn=scripted_model(plan))
    assert record["accuracy@1"] == 1
    assert record["owner_hit"] == 1
    assert record["sop_hit"] == 1
    assert record["evidence_hit"] == 1
    assert record["draft_created"] == 1
    assert record["tool_call_count"] == 2
    assert record["stop_reason"] == "final_answer"
    assert record["schema_fail_count"] == 0


def test_run_case_marks_wrong_label(case, monkeypatch):
    plan = {
        "case_id": case.case_id,
        "root_cause_label": "TOTALLY_UNRELATED_LABEL",
        "owner_role": "WRONG-ROLE",
        "sop_ref": "SOP-NONE",
        "actions": [],
        "evidence_refs": [],
        "impact": {},
    }
    monkeypatch.setattr(
        "app.tools.actions.create_ticket_draft",
        lambda args: {"ticket_id": "RECT-TEST-0002", "duplicate": False},
    )
    record = agentic_eval.run_case(case, "in_distribution", model_fn=scripted_model(plan))
    assert record["accuracy@1"] == 0
    assert record["owner_hit"] == 0
    assert record["sop_hit"] == 0
    assert record["evidence_hit"] == 0


def test_out_of_distribution_passes_holdout_to_tools(case, monkeypatch):
    seen: dict = {}

    def fake_search(args, holdout_family=None, exclude_case_ids=None):
        seen["holdout"] = holdout_family
        seen["exclude"] = exclude_case_ids
        return {"ok": True, "hits": [], "coverage": 0.0}

    monkeypatch.setattr("app.tools.executor.search_knowledge", fake_search)
    monkeypatch.setattr("app.tools.executor.actions.create_ticket_draft", lambda args: {"ticket_id": "T"})
    model = scripted_model({
        "case_id": case.case_id, "root_cause_label": "X", "owner_role": "service-ops",
        "sop_ref": "SOP-X", "actions": [], "evidence_refs": [], "impact": {},
    })
    agentic_eval.run_case(case, "out_of_distribution", model_fn=model)
    assert seen["holdout"] == case.ground_truth.root_cause_family.value
    # 自身案例卡在两种 split 下都必须剔除，否则 in-distribution 等于读答案
    assert seen["exclude"] == {case.case_id}


def test_schema_failure_counted(case, monkeypatch):
    def fn(messages, **kwargs):
        if not any(m["role"] == "tool" for m in messages):
            # 非法参数：缺 query，触发 Pydantic 校验失败
            return resp(tool_calls=(call("search_knowledge", {"top_n": 3}, "bad"),))
        return resp(text="无法检索，给出保守结论。")

    record = agentic_eval.run_case(case, "in_distribution", model_fn=fn)
    assert record["schema_fail_count"] == 1
    assert record["tool_fail_count"] == 1
    assert record["draft_created"] == 0


def test_main_skips_without_model(monkeypatch, tmp_path):
    monkeypatch.setattr(agentic_eval, "enabled", lambda feature: False)
    monkeypatch.setattr(agentic_eval, "SUMMARY_PATH", tmp_path / "agentic_summary.json")
    assert agentic_eval.main([]) == 0
    payload = json.loads((tmp_path / "agentic_summary.json").read_text(encoding="utf-8"))
    assert payload["status"] == "skipped"


def test_router_eval_reports_source(case):
    def router_model(system: str, user: str):
        return resp(text=json.dumps({
            "task_type": "knowledge", "complexity": "single", "confidence": 0.9, "reason": "测试",
        }))

    metrics = agentic_eval.run_router(model_fn=router_model)
    assert metrics["total"] > 0
    assert metrics["sources"].get("llm") == metrics["total"]
    assert 0.0 <= metrics["overall_pass_rate"] <= 1.0


@pytest.mark.skipif(
    not (ROOT / "eval" / "run_metrics.jsonl").exists(),
    reason="历史 v1 运行明细 eval/run_metrics.jsonl 未随公开仓库分发；需要时由 v1 资产生成",
)
def test_baseline_reference_reads_biz_rag():
    reference = agentic_eval.baseline_reference()
    assert reference["available"] is True
    assert "in_distribution" in reference


def test_agentic_summary_api_reports_real_status(client):
    """评测台 agentic 区块如实透出状态，不把确定性数字冒充 agentic 结果。"""
    response = client.get("/api/v1/eval/agentic")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] in {"ok", "skipped", "not_run"}
    if data["status"] != "ok":
        assert data["available"] is False
        assert data.get("reason") or data.get("message")


def test_agentic_summary_not_run(tmp_path, monkeypatch):
    from app.eval import service

    monkeypatch.setattr(service, "AGENTIC_SUMMARY_PATH", tmp_path / "missing.json")
    data = service.agentic_summary()
    assert data["available"] is False
    assert data["status"] == "not_run"


# ---------- 批次 2：扩样、前后对照与失败分布 ----------


def test_fixed_sample_is_20_cases_balanced_across_families_and_axes():
    from collections import Counter

    cases = agentic_eval.load_cases()
    sample = agentic_eval.load_sample()
    assert sample["name"] == "agentic_v1_stratified"
    assert len(cases) == 20
    assert len({case.case_id for case in cases}) == 20
    families = Counter(case.ground_truth.root_cause_family.value for case in cases)
    assert len(families) == 5 and set(families.values()) == {4}
    by_family: dict[str, set[str]] = {}
    for case in cases:
        gt = case.ground_truth
        by_family.setdefault(gt.root_cause_family.value, set()).add(gt.variant_axis.value)
    assert all(len(axes) == 4 for axes in by_family.values())
    assert len(agentic_eval.load_all_cases()) == 50
    assert len(agentic_eval.load_cases()) == 20


def test_answer_text_mention_does_not_count_as_label_hit(case):
    """判分纠正：最终回答提到正确族名但冻结草案缺失/错标时，label_acc 仍为 0。"""
    from app.agent.loop import LoopResult

    gt = case.ground_truth
    result = LoopResult(
        answer_text=f"根因是 {gt.root_cause_label}（{gt.root_cause_family.value}）。",
        stop_reason="final_answer",
    )
    record = agentic_eval.judge(case, result)
    assert record["accuracy@1"] == 0
    assert record["label_acc"] == 0
    assert record["draft_created"] == 0
    assert record["evidence_hit"] == 0
    assert record["owner_hit"] == 0
    assert record["sop_hit"] == 0
    assert record["answer_mentions_label"] == 1


def test_fixed_sample_rejects_unknown_case_id(monkeypatch):
    monkeypatch.setattr(
        agentic_eval, "load_sample", lambda: {"case_ids": ["CASE-027", "CASE-NOT-EXIST"]}
    )
    with pytest.raises(ValueError, match="CASE-NOT-EXIST"):
        agentic_eval.load_cases()


def test_protocol_freezes_model_and_budget():
    proto = agentic_eval.protocol()
    assert proto["model"]
    assert proto["max_iterations"] == agentic_eval.settings.agent_max_iterations
    assert proto["max_tool_calls"] == agentic_eval.settings.agent_max_tool_calls
    assert proto["token_budget"] == agentic_eval.settings.token_budget
    assert proto["temperature"] == agentic_eval.settings.llm_temperature
    assert proto["max_tokens"] == agentic_eval.settings.llm_max_tokens


def test_judge_records_recovery_and_failure_diagnostics(case):
    from app.agent.loop import LoopResult

    result = LoopResult(
        answer_text="",
        stop_reason="final_answer",
        iterations=3,
        tool_calls=[
            {"name": "search_knowledge", "ok": True, "empty": True, "reason": None},
            {"name": "query_metric", "ok": False, "empty": False, "reason": "参数校验失败：bad"},
        ],
        recoveries=[
            {"type": "empty_result", "action": "retry_once"},
            {"type": "schema_error", "action": "feedback_compressed_error"},
        ],
    )
    record = agentic_eval.judge(case, result)
    assert record["empty_result_count"] == 1
    assert record["schema_fail_count"] == 1
    assert record["recovery_event_count"] == 2
    assert record["recovery_types"] == ["empty_result", "schema_error"]
    assert record["limit_hit"] == 0


def test_aggregate_reports_failure_distribution_and_by_family():
    records = [
        {
            "case_id": "C1", "family": "F1", "difficulty": "easy", "split": "in_distribution",
            "mode": "agentic", "accuracy@1": 1, "owner_hit": 1, "sop_hit": 1, "evidence_hit": 0,
            "draft_created": 1, "tool_call_count": 10, "iterations": 6,
            "prompt_tokens": 1000, "completion_tokens": 100, "schema_fail_count": 1,
            "tool_fail_count": 1, "empty_result_count": 2, "limit_hit": 0,
            "recovery_events": [{"type": "empty_result"}, {"type": "budget_near"}],
            "recovery_event_count": 2, "stop_reason": "final_answer",
        },
        {
            "case_id": "C2", "family": "F1", "difficulty": "hard", "split": "in_distribution",
            "mode": "agentic", "accuracy@1": 0, "owner_hit": 0, "sop_hit": 0, "evidence_hit": 0,
            "draft_created": 0, "tool_call_count": 16, "iterations": 8,
            "prompt_tokens": 2000, "completion_tokens": 200, "schema_fail_count": 0,
            "tool_fail_count": 0, "empty_result_count": 0, "limit_hit": 1,
            "recovery_events": [{"type": "budget_near"}],
            "recovery_event_count": 1, "stop_reason": "tool_call_limit",
        },
    ]
    agg = agentic_eval.aggregate(records)
    assert agg["limit_hits"] == 1
    assert agg["limit_hit_rate"] == 0.5
    assert agg["empty_result_count"] == 2
    assert agg["recovery_event_count"] == 3
    assert agg["recovery_by_type"] == {"empty_result": 1, "budget_near": 2}
    assert agg["stop_reasons"] == {"final_answer": 1, "tool_call_limit": 1}
    assert agg["by_family"]["F1"]["n"] == 2
    assert agg["by_family"]["F1"]["accuracy@1"] == 0.5
    assert agg["by_difficulty"]["hard"]["draft_created"] == 0


def test_compare_summaries_reports_delta_and_protocol_match():
    def summary(acc, iters, tools, tokens, model="mock-go"):
        return {
            "status": "ok", "generated_at": "t", "model": model,
            "protocol": {"model": "mock-go", "max_iterations": 8, "max_tool_calls": 16, "token_budget": 120000},
            "recoveries": {"total": 0},
            "attribution": {
                "in_distribution": {
                    "n": 20, "accuracy@1": acc, "draft_created": acc, "iterations": iters,
                    "tool_call_count": tools, "avg_total_tokens": tokens, "limit_hit_rate": 0.2,
                    "schema_fail_rate": 0.0, "tool_fail_rate": 0.0, "empty_result_count": 0,
                    "recovery_event_count": 0, "stop_reasons": {"final_answer": 18, "tool_call_limit": 2},
                },
            },
        }

    before = summary(0.8, 7.5, 15.0, 75000)
    after = summary(0.85, 6.0, 11.0, 60000)
    cmp = agentic_eval.compare_summaries(before, after)
    assert cmp["available"] is True
    assert cmp["same_protocol"] is True
    row = cmp["by_split"]["in_distribution"]
    assert row["before"]["accuracy@1"] == 0.8
    assert row["after"]["accuracy@1"] == 0.85
    assert row["delta"]["accuracy@1"] == 0.05
    assert row["delta"]["iterations"] == -1.5
    assert row["delta"]["tool_call_count"] == -4.0
    assert row["delta"]["avg_total_tokens"] == -15000.0
    assert "out_of_distribution" not in cmp["by_split"]


def test_compare_summaries_flags_protocol_mismatch():
    before = {"status": "ok", "protocol": {"model": "a"}, "attribution": {}}
    after = {"status": "ok", "protocol": {"model": "b"}, "attribution": {}}
    assert agentic_eval.compare_summaries(before, after)["same_protocol"] is False
    assert agentic_eval.compare_summaries(before, after)["by_split"] == {}


def test_recovery_summary_splits_by_type_and_split():
    records = [
        {"split": "in_distribution", "recovery_events": [{"type": "empty_result"}, {"type": "budget_near"}]},
        {"split": "out_of_distribution", "recovery_events": [{"type": "budget_near"}]},
        {"split": "in_distribution", "recovery_events": []},
    ]
    out = agentic_eval.recovery_summary(records)
    assert out["total"] == 3
    assert out["by_type"] == {"empty_result": 1, "budget_near": 2}
    assert out["by_split"]["in_distribution"] == {"empty_result": 1, "budget_near": 1}
    assert out["by_split"]["out_of_distribution"] == {"budget_near": 1}
    assert out["records_with_recovery"] == 2


def test_tagged_run_writes_before_artifacts_without_touching_official_paths(tmp_path, monkeypatch):
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    monkeypatch.setattr(agentic_eval, "ROOT", tmp_path)
    calls: list[tuple[str, str]] = []

    def fake_run_case(case, split, *, model_fn=None, recovery_enabled=True):
        calls.append((case.case_id, split))
        assert recovery_enabled is True
        return {
            "case_id": case.case_id, "family": case.ground_truth.root_cause_family.value,
            "variant_axis": case.ground_truth.variant_axis.value,
            "difficulty": case.ground_truth.difficulty_tier.value, "split": split,
            "mode": "agentic", "accuracy@1": 1, "owner_hit": 1, "sop_hit": 1,
            "evidence_hit": 1, "draft_created": 1, "tool_call_count": 3, "iterations": 2,
            "prompt_tokens": 100, "completion_tokens": 10, "latency_ms": 1,
            "schema_fail_count": 0, "tool_fail_count": 0, "empty_result_count": 0,
            "limit_hit": 0, "recovery_events": [], "recovery_event_count": 0,
            "recovery_types": [], "stop_reason": "final_answer", "error": "", "converged": 1,
            "model": "mock-go", "tool_names": [],
        }

    monkeypatch.setattr(agentic_eval, "run_case", fake_run_case)
    rc = agentic_eval.main(["--no-router", "--tag", "before"], model_fn=lambda *a, **k: None)
    assert rc == 0
    assert len(calls) == 40  # 20 case × 2 split
    before_summary = json.loads((eval_dir / "agentic_before_summary.json").read_text(encoding="utf-8"))
    assert before_summary["status"] == "ok"
    assert before_summary["sample"]["n_cases"] == 20
    assert before_summary["sample"]["total_records"] == 40
    assert before_summary["protocol"]["model"] == agentic_eval.settings.llm_model
    assert before_summary["recoveries"]["total"] == 0
    assert "comparison" not in before_summary
    assert (eval_dir / "agentic_before_metrics.jsonl").exists()
    assert not (eval_dir / "agentic_summary.json").exists()
    assert not (eval_dir / "agentic_metrics.jsonl").exists()


def test_agentic_summary_exposes_before_baseline(tmp_path, monkeypatch):
    from app.eval import service

    after = {
        "status": "ok", "generated_at": "2026-12-18T11:00:00", "model": "after-model",
        "attribution": {"in_distribution": {"n": 20}},
        "comparison": {"available": True, "same_protocol": True, "by_split": {}},
    }
    before = {
        "status": "ok", "generated_at": "2026-12-18T10:00:00", "model": "before-model",
        "protocol": {"model": "mock"},
        "attribution": {"in_distribution": {"n": 20}},
        "recoveries": {"total": 0},
    }
    (tmp_path / "agentic_summary.json").write_text(json.dumps(after), encoding="utf-8")
    (tmp_path / "agentic_before_summary.json").write_text(json.dumps(before), encoding="utf-8")
    (tmp_path / "agentic_metrics.jsonl").write_text(
        json.dumps({"case_id": "CASE-027", "split": "in_distribution"}) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(service, "AGENTIC_SUMMARY_PATH", tmp_path / "agentic_summary.json")
    monkeypatch.setattr(service, "AGENTIC_BEFORE_SUMMARY_PATH", tmp_path / "agentic_before_summary.json")
    monkeypatch.setattr(service, "AGENTIC_METRICS_PATH", tmp_path / "agentic_metrics.jsonl")

    data = service.agentic_summary()
    assert data["available"] is True
    assert data["before"]["model"] == "before-model"
    assert data["before"]["recoveries"] == {"total": 0}
    assert data["comparison"]["same_protocol"] is True
    assert data["records"] == 1


def test_agentic_summary_before_is_none_when_baseline_missing(tmp_path, monkeypatch):
    from app.eval import service

    (tmp_path / "agentic_summary.json").write_text(
        json.dumps({"status": "ok", "attribution": {}}), encoding="utf-8"
    )
    monkeypatch.setattr(service, "AGENTIC_SUMMARY_PATH", tmp_path / "agentic_summary.json")
    monkeypatch.setattr(service, "AGENTIC_BEFORE_SUMMARY_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(service, "AGENTIC_METRICS_PATH", tmp_path / "missing.jsonl")
    assert service.agentic_summary()["before"] is None
