"""经验回流有/无经验对照 runner 的纯逻辑与无 Key/skip 语义测试。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from app.agent.loop import LoopResult
from app.domain.agent import DiagnosisConclusion, DiagnosisDisposition
from app.llm.client import LlmResponse, ToolCall

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("experience_eval", ROOT / "eval" / "experience_eval.py")
experience_eval = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(experience_eval)


def _case() -> dict:
    return experience_eval.locked_cases()[0]


def test_locked_cases_are_60_and_exclude_robustness():
    cases = experience_eval.locked_cases()
    assert len(cases) == 60
    ids = [c["case_id"] for c in cases]
    assert len(set(ids)) == 60
    for case in cases:
        gt = case["ground_truth"]
        assert gt["split"] == "locked_test"
        assert gt["expected_behavior"] == "ATTRIBUTE"
        assert gt["primary_mechanism_id"]
        assert gt["expected_actions"]
        # prompt 构建不泄露答案：机制 ID / expected action / SOP 不进入 user 文本
        user = experience_eval.build_user(case)
        assert gt["primary_mechanism_id"] not in user
        assert gt["expected_sop"] not in user
        assert gt["expected_actions"][0] not in user
        assert "root_cause" not in user.lower()


def test_judge_requires_draft_and_primary_sufficient_set_and_action_coverage():
    case = _case()
    gt = case["ground_truth"]
    refs = gt["expected_evidence_refs"]
    sufficient = gt["evidence"]["primary_sufficient_sets"][0]
    actions = list(gt["expected_actions"])
    result = LoopResult(
        answer_text="总结",
        stop_reason="final_answer",
        usage={"prompt_tokens": 100, "completion_tokens": 20, "latency_ms": 30},
        returned_evidence_refs=list(dict.fromkeys(sufficient + refs)),
        draft={"plan": {
            "root_cause_label": gt["primary_mechanism_id"],
            "actions": actions,
            "evidence_refs": list(sufficient),
        }},
        diagnosis=DiagnosisConclusion(
            disposition=DiagnosisDisposition.ATTRIBUTE,
            mechanism_id=gt["primary_mechanism_id"],
            evidence_refs=list(sufficient),
        ),
    )
    row = experience_eval.judge(case, result)
    assert row["primary_hit"] == 1
    assert row["evidence_sufficient"] == 1
    assert row["action_coverage"] == 1.0
    assert row["strict_action_match"] == 1

    # 证据只包含 support/未覆盖任一 primary set → 不算证据充分
    bad = LoopResult(
        answer_text="", stop_reason="final_answer",
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        returned_evidence_refs=list(refs),
        draft={"plan": {
            "root_cause_label": gt["primary_mechanism_id"],
            "actions": actions[:1],
            "evidence_refs": [refs[-1]],
        }},
        diagnosis=DiagnosisConclusion(
            disposition=DiagnosisDisposition.ATTRIBUTE,
            mechanism_id=gt["primary_mechanism_id"],
        ),
    )
    row2 = experience_eval.judge(case, bad)
    assert row2["evidence_sufficient"] == 0
    assert row2["action_coverage"] == round(1 / len(actions), 6)
    assert row2["primary_hit"] == 1

    # 非 ATTRIBUTE 一律计 0，不读回答正文/不按族名放水
    abstain = LoopResult(
        answer_text=f"{gt['primary_mechanism_id']} 可能就是原因", stop_reason="final_answer",
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        diagnosis=DiagnosisConclusion(disposition=DiagnosisDisposition.ABSTAIN, reason="证据不足"),
    )
    row3 = experience_eval.judge(case, abstain)
    assert row3["primary_hit"] == 0
    assert row3["evidence_sufficient"] == 0
    assert row3["action_coverage"] == 0.0

    # 草案 refs 必须全部来自本轮工具实际返回
    not_returned = LoopResult(
        answer_text="", stop_reason="final_answer",
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        returned_evidence_refs=[],
        draft={"plan": {
            "root_cause_label": gt["primary_mechanism_id"],
            "actions": actions,
            "evidence_refs": list(sufficient),
        }},
        diagnosis=DiagnosisConclusion(
            disposition=DiagnosisDisposition.ATTRIBUTE,
            mechanism_id=gt["primary_mechanism_id"],
        ),
    )
    row4 = experience_eval.judge(case, not_returned)
    assert row4["evidence_sufficient"] == 0
    assert row4["evidence_refs_all_returned"] == 0


def test_aggregate_and_failure_samples():
    def row(case_id: str, arm: str, hit: int, ev: int, cov: float, tokens: int = 100, calls: int = 2) -> dict:
        return {
            "case_id": case_id, "arm": arm, "expected_mechanism_id": "M", "primary_hit": hit,
            "evidence_sufficient": ev, "action_coverage": cov, "strict_action_match": hit,
            "draft_created": hit, "total_tokens": tokens, "prompt_tokens": tokens - 10,
            "completion_tokens": 10, "tool_call_count": calls, "iterations": 2,
            "latency_ms": 50, "search_experience_called": 0, "experience_cards_returned": 0,
            "disposition": "ATTRIBUTE" if hit else "ABSTAIN", "stop_reason": "final_answer",
        }
    rows = [
        row("C1", "no_experience", 1, 0, 0.5), row("C1", "with_experience", 0, 0, 0.0),
        row("C2", "no_experience", 0, 0, 0.0), row("C2", "with_experience", 1, 1, 1.0),
        row("C3", "no_experience", 0, 0, 0.0), row("C3", "with_experience", 0, 0, 0.0),
    ]
    a = experience_eval.aggregate([r for r in rows if r["arm"] == "no_experience"])
    b = experience_eval.aggregate([r for r in rows if r["arm"] == "with_experience"])
    assert a["n"] == b["n"] == 3
    assert a["primary_hit_rate"] == round(1 / 3, 4)
    assert b["evidence_sufficient_rate"] == round(1 / 3, 4)
    assert a["avg_tool_calls"] == 2.0
    fails = experience_eval.failure_samples(rows)
    assert fails["counts"] == {
        "no_experience_only": 1, "with_experience_only": 1, "both": 0, "neither": 1,
    }
    assert fails["samples"]["no_experience_only"][0]["case_id"] == "C1"
    assert fails["samples"]["with_experience_only"][0]["case_id"] == "C2"


def test_skipped_artifacts_when_no_model_key(tmp_path, monkeypatch):
    monkeypatch.setattr(experience_eval, "enabled", lambda feature: False)
    monkeypatch.setattr(experience_eval, "load_active_cards", lambda *a, **k: [])
    rc = experience_eval.main(["--output-dir", str(tmp_path), "--limit", "2"], model_fn=None)
    assert rc == 0
    summary = json.loads((tmp_path / "experience_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "skipped"
    assert summary["arms"] == {}
    assert summary["locked_cases"]["n"] == 2
    assert "未配置" in summary["reason"] or "agent 模型" in summary["reason"]
    assert (tmp_path / "experience_metrics.jsonl").read_text(encoding="utf-8") == ""
    report = (tmp_path / "experience_report.md").read_text(encoding="utf-8")
    assert "未形成可报告" in report and "skipped" in report


def test_skipped_when_no_active_cards(tmp_path, monkeypatch):
    monkeypatch.setattr(experience_eval, "enabled", lambda feature: True)
    monkeypatch.setattr(experience_eval, "load_active_cards", lambda *a, **k: [])
    rc = experience_eval.main(["--output-dir", str(tmp_path), "--limit", "2"], model_fn=lambda *a, **k: None)
    assert rc == 0
    summary = json.loads((tmp_path / "experience_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "skipped"
    assert "NO_ACTIVE_EXPERIENCE_CARDS" in summary["reason"]


def test_run_case_abstain_without_experience_scores_zero_and_never_reads_gt():
    case = _case()

    def model(messages, **kwargs):
        # 系统提示包含通用 15 机制目录（允许的机制先验）；但 user/tool 消息不得含本题答案。
        blob = json.dumps([m for m in messages if m.get("role") != "system"], ensure_ascii=False)
        assert case["ground_truth"]["primary_mechanism_id"] not in blob
        assert case["ground_truth"]["expected_evidence_refs"][0] not in blob
        assert case["ground_truth"]["expected_sop"] not in blob
        return LlmResponse(
            text='{"disposition":"ABSTAIN","reason":"本轮没有取得足够证据"}',
            model="mock", prompt_tokens=5, completion_tokens=3, latency_ms=2,
        )

    row = experience_eval.run_case(case, "no_experience", model_fn=model)
    assert row["disposition"] == "ABSTAIN"
    assert row["primary_hit"] == 0
    assert row["evidence_sufficient"] == 0
    assert row["search_experience_called"] == 0


def _call(name: str, args: dict, call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))


def _resp(text: str = "", tool_calls: tuple = ()) -> LlmResponse:
    return LlmResponse(
        text=text, model="mock", prompt_tokens=20, completion_tokens=8, latency_ms=2,
        tool_calls=tool_calls,
    )


def test_experience_and_no_experience_arms_share_loop_and_only_differ_by_flag(tmp_path, monkeypatch):
    """端到端：真实 search_experience + fetch_evidence_doc + 证据校验 + 四终态 + 判分。

    两臂同题、同 prompt、同工具、同脚本模型；只有 experience_disabled 标志不同，因此
    有经验臂收到卡（并记录返回卡号），无经验臂 search_experience 为空。
    """
    from app.experience import service

    db = tmp_path / "experience.sqlite"
    monkeypatch.setenv("SENTINEL_EXPERIENCE_DB_PATH", str(db))
    service.rebuild_cards(db_path=db)
    for item in service.list_cards(status="draft", db_path=db)["items"]:
        service.publish_card(item["id"], item["version"], "tester", "test publish", db_path=db)

    case = experience_eval.locked_cases()[0]
    gt = case["ground_truth"]
    sufficient = list(gt["evidence"]["primary_sufficient_sets"][0])
    assert 1 <= len(sufficient) <= 3
    plan = {
        "case_id": case["case_id"],
        "root_cause_label": gt["primary_mechanism_id"],
        "owner_role": gt["expected_owner"],
        "sop_ref": gt["expected_sop"],
        "actions": list(gt["expected_actions"]),
        "evidence_refs": sufficient,
        "impact": {},
    }
    seen_systems = []

    def make_model():
        calls = {"n": 0}

        def model(messages, **kwargs):
            if calls["n"] == 0:
                seen_systems.append(messages[0]["content"])
            calls["n"] += 1
            tool_msgs = [m for m in messages if m["role"] == "tool"]
            if not tool_msgs:
                tcs = [_call("search_experience", {"query": case["symptom_text"][:80], "metric_id": case["metric_id"], "top_k": 3}, "e1")]
                tcs += [_call("fetch_evidence_doc", {"ref": ref}, f"f{i}") for i, ref in enumerate(sufficient)]
                return _resp(tool_calls=tuple(tcs))
            if not any(m.get("name") == "create_ticket_draft" for m in tool_msgs):
                return _resp(tool_calls=(_call("create_ticket_draft", {"plan": plan, "case_id": case["case_id"]}, "d1"),))
            return _resp(text="根因已定位，草案已提交。")

        return model

    with_row = experience_eval.run_case(case, "with_experience", model_fn=make_model())
    no_row = experience_eval.run_case(case, "no_experience", model_fn=make_model())
    assert with_row["primary_hit"] == 1 and no_row["primary_hit"] == 1
    assert with_row["evidence_sufficient"] == 1 and no_row["evidence_sufficient"] == 1
    assert with_row["action_coverage"] == 1.0 and no_row["action_coverage"] == 1.0
    assert with_row["search_experience_called"] == 1
    assert no_row["search_experience_called"] == 1
    assert with_row["experience_cards_returned"] >= 1
    assert no_row["experience_cards_returned"] == 0
    # 同一 prompt（两臂共用同一系统提示）
    assert len(seen_systems) == 2 and seen_systems[0] == seen_systems[1]
    # 离线评测不写业务使用计数（record_usage=False）
    card = service.get_card(f"{gt['primary_mechanism_id']}:v1", db_path=db)
    assert card["usage"] == []


def test_main_requires_all_15_active_cards(tmp_path, monkeypatch):
    monkeypatch.setattr(experience_eval, "enabled", lambda feature: True)
    monkeypatch.setattr(
        experience_eval, "load_active_cards",
        lambda *a, **k: [{"card_id": "FW_RELEASE_REGRESSION", "mechanism_id": "FW_RELEASE_REGRESSION",
                          "version": 1, "content_hash": "x"}],
    )
    rc = experience_eval.main(["--output-dir", str(tmp_path)], model_fn=lambda *a, **k: None)
    assert rc == 0
    summary = json.loads((tmp_path / "experience_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "skipped"
    assert "ACTIVE_EXPERIENCE_INCOMPLETE" in summary["reason"]
    assert summary["all_mechanisms_active"] is False
    assert "content_sha256" in summary["locked_cases"]
    assert len(summary["locked_cases"]["content_sha256"]) == 64


def test_main_refuses_to_overwrite_official_summary_with_subset(tmp_path, monkeypatch):
    monkeypatch.setattr(experience_eval, "EVAL_DIR", tmp_path)
    rc = experience_eval.main(["--limit", "2"], model_fn=lambda *a, **k: None)
    assert rc == 2
    assert not (tmp_path / "experience_summary.json").exists()


def test_wrong_card_anchored_metric_flags_wrong_returned_card():
    case = _case()
    gt = case["ground_truth"]
    wrong = "FW_RELEASE_REGRESSION" if gt["primary_mechanism_id"] != "FW_RELEASE_REGRESSION" else "ONBOARDING_WAVE"
    result = LoopResult(
        answer_text="", stop_reason="final_answer",
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        returned_evidence_refs=list(gt["evidence"]["primary_sufficient_sets"][0]),
        draft={"plan": {
            "root_cause_label": wrong,
            "actions": list(gt["expected_actions"]),
            "evidence_refs": list(gt["evidence"]["primary_sufficient_sets"][0]),
        }},
        diagnosis=DiagnosisConclusion(
            disposition=DiagnosisDisposition.ATTRIBUTE,
            mechanism_id=wrong,
        ),
        tool_calls=[{
            "name": "search_experience",
            "experience_usage": {"returned_cards": [{"card_id": wrong, "version": 1}]},
        }],
    )
    row = experience_eval.judge(case, result)
    assert row["wrong_card_anchored"] == 1
    assert row["primary_hit"] == 0
    agg = experience_eval.aggregate([{**row, "arm": "with_experience"}])
    assert agg["wrong_card_anchored_rate"] == 1.0
