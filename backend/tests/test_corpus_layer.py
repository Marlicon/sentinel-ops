"""语料 source 层与合成层契约测试（B1-3）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
from app.common import data_paths

GENERATED = data_paths.CORPUS_PATH.parent


def load_corpus() -> list[dict]:
    path = GENERATED / "corpus.jsonl"
    if not path.exists():
        pytest.skip("语料未构建，先运行 python corpus/build_corpus.py")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_v2_corpus_kinds_present() -> None:
    docs = load_corpus()
    kinds = {d["kind"] for d in docs}
    assert kinds == {"metric_def", "anomaly_case", "sop", "evidence_doc"}


def test_anomaly_cases_count_and_leakage() -> None:
    cases = [d for d in load_corpus() if d["kind"] == "anomaly_case"]
    assert len(cases) == 260
    main = [c for c in cases if c["eval_guard"].get("root_cause_family") != "*"]
    assert len(main) == 240
    families = {d["eval_guard"]["root_cause_family"] for d in main}
    assert len(families) == 5
    for case in cases:
        assert case["eval_guard"]["leakage_group"]


def test_splits_leave_one_family_out() -> None:
    """v2 拆分契约：source/dev/locked 互斥，locked 只用于验收。"""
    splits = json.loads((data_paths.PACK_DIR / "eval" / "splits.json").read_text(encoding="utf-8"))
    assert (splits["total_main"], splits["total_robustness"]) == (240, 20)
    key = splits["key_case_lists"]
    assert (
        len(key["experience_source_case_ids"]),
        len(key["dev_case_ids"]),
        len(key["locked_test_case_ids"]),
    ) == (120, 60, 60)
    source, dev, locked = (
        set(key[k]) for k in ("experience_source_case_ids", "dev_case_ids", "locked_test_case_ids")
    )
    assert not (source & dev) and not (source & locked) and not (dev & locked)


def test_ground_truth_not_in_index_text() -> None:
    for doc in load_corpus():
        if doc["kind"] != "anomaly_case":
            continue
        indexed = (doc["title"] + doc["body"] + " ".join(doc["keywords"])).lower()
        label = doc["eval_guard"].get("leakage_group", "").lower()
        assert not label or label == "*" or label not in indexed


def test_evidence_body_carries_no_root_cause_label() -> None:
    """工单证据正文与编号不得出现根因族名或标注语气。

    证据通道只供引用与核对；把根因写进工单正文会让 in-distribution 评测退化成
    「读工单抄根因」，并让 evidence_ref 里的编号成为答案泄漏口。
    """
    families = {
        "FIRMWARE_ONBOARDING", "SLA_BREACH", "SATISFACTION_DROP",
        "CAMPAIGN_EXPIRY", "CONTRACT_RISK",
    }
    for doc in load_corpus():
        if doc["kind"] != "evidence_doc":
            continue
        text = f"{doc['title']} {doc['body']} {doc['id']} {doc['provenance']['ref']}"
        assert not (families & set(text.split())) , f"{doc['id']} 证据正文含根因族名"
        assert "根因现象" not in text, f"{doc['id']} 证据正文含标注语气"


def test_holdout_removes_family_case_and_evidence() -> None:
    """留出族后，该族案例卡与证据文档整体不可见。"""
    from app.rag.store import docs_for_task

    visible = docs_for_task(holdout_family="FIRMWARE_ONBOARDING")
    for doc in visible:
        if doc["kind"] in {"anomaly_case", "evidence_doc"}:
            assert doc["eval_guard"]["root_cause_family"] != "FIRMWARE_ONBOARDING"


def test_holdout_removes_family_sop_mapping() -> None:
    """案例派生的 SOP（is_generic=false）随该族留出；通用 SOP 保留。

    L2 §3.4：is_generic=true 表示人工编写的通用处置规则，留出某族时不排除；
    is_generic=false 表示从某案例具体结论派生，随该族一并留出。
    L2 §394：留出某族后 biz_rag 依靠维度层级与通用 SOP 泛化。
    若把通用 SOP 也留出，真值族在候选假设中结构性不可达，OOD 准确率恒为 0。
    """
    from app.rag.store import docs_for_task

    visible = docs_for_task(holdout_family="FIRMWARE_ONBOARDING")
    sops = [d for d in visible if d["kind"] == "sop"]
    assert sops, "通用 SOP 仍应可见"
    for sop in sops:
        assert sop["eval_guard"].get("is_generic", True) is True, (
            "可见的只能是通用 SOP；案例派生卡必须随族留出"
        )

    # 派生卡（若有）必须随该族留出
    derived = [
        d for d in docs_for_task()
        if d["kind"] == "sop" and d["payload"].get("is_generic") is False
    ]
    for sop in derived:
        families = (sop["payload"].get("applies_to") or {}).get("root_cause_families") or []
        if "FIRMWARE_ONBOARDING" in families:
            assert sop not in visible, "案例派生 SOP 必须随该族留出"


def test_holdout_keeps_generic_priors() -> None:
    """口径与维度层级是通用先验，留出任何族都应保留。"""
    from app.rag.store import docs_for_task

    visible = docs_for_task(holdout_family="SLA_BREACH")
    kinds = {d["kind"] for d in visible}
    assert {"metric_def", "sop"} <= kinds


def test_exclude_case_ids_removes_only_own_case_card() -> None:
    """in-distribution 必须剔除案例自身卡，但同族其他先例与证据仍可见。

    案例卡正文由本 case 的现象与指标拼成，payload 直接带 root_cause_label 与
    drill_path；不剔除时 in-distribution 退化成「检索到自己读答案」。
    """
    from app.rag.store import docs_for_task

    case_id = next(
        d["payload"]["case_id"] for d in load_corpus() if d["kind"] == "anomaly_case"
    )
    baseline = docs_for_task()
    assert any(d["payload"].get("case_id") == case_id for d in baseline if d["kind"] == "anomaly_case")

    visible = docs_for_task(exclude_case_ids={case_id})
    assert not any(d["payload"].get("case_id") == case_id for d in visible)
    # 只少这一张卡：同族其他先例与全部证据文档都不受影响
    assert len(visible) == len(baseline) - 1
    assert any(d["kind"] == "anomaly_case" for d in visible)
    assert any(d["kind"] == "evidence_doc" for d in visible)


def test_attribute_never_retrieves_own_case_card() -> None:
    """归因入口默认剔除自身卡；关掉开关才会命中（用于对照，不是默认行为）。"""
    from app.attribution.engine import AblationMode, attribute
    from app.common import data_paths
    from app.domain.anomaly import AnomalyEvent

    path = data_paths.LABELED_ANOMALIES_PATH
    if not path.exists():
        pytest.skip("异常事件缺失，先检查 data/baseline_v1/anomaly_events.jsonl")
    case = AnomalyEvent.model_validate_json(path.read_text(encoding="utf-8").splitlines()[0])

    own_id = f"CASE:{case.case_id}@v2"
    default_hits = attribute(case, mode=AblationMode.BIZ_RAG)["retrieval_hits"]
    assert all(h.doc_id != own_id for h in default_hits)


def _evidence_ref_of(family: str) -> str:
    """从语料取某族真实证据 ref，避免硬编码工单号随数据重建漂移。"""
    for doc in load_corpus():
        if doc["kind"] == "evidence_doc" and doc["eval_guard"]["root_cause_family"] == family:
            return doc["provenance"]["ref"]
    pytest.skip(f"语料中没有 {family} 的证据卡")


def test_fetch_evidence_doc_respects_holdout() -> None:
    """证据回查必须与案例卡同样受留出约束，不能靠 prompt 自觉。"""
    from app.tools.evidence import FetchEvidenceArgs, fetch_evidence_doc

    args = FetchEvidenceArgs(ref=_evidence_ref_of("FIRMWARE_ONBOARDING"))
    assert fetch_evidence_doc(args)["found"] is True
    blocked = fetch_evidence_doc(args, holdout_family="FIRMWARE_ONBOARDING")
    assert blocked["found"] is False
    assert blocked["reason"] == "held_out_by_eval_guard"
