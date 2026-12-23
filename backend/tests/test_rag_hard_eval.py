"""R1 难例集与 hard evaluator 单测：结构约束、split 隔离、拒答判定、诊断输出。"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "eval") not in sys.path:
    sys.path.insert(0, str(ROOT / "eval"))

import rag_retrieval_eval as rag_eval
import rag_retrieval_hard_eval as hard_eval
from corpus.policy.specs import build_policy_docs


def fake_embed(texts):
    vectors = []
    for text in texts:
        vec = [0.0] * 64
        for index in range(max(1, len(text) - 1)):
            bucket = int(hashlib.md5(text[index:index + 2].encode("utf-8")).hexdigest()[:8], 16) % 64
            vec[bucket] += 1.0
        norm = math.sqrt(sum(value * value for value in vec)) or 1.0
        vectors.append([value / norm for value in vec])
    return vectors


def tiny_contract() -> dict:
    return {
        "contract_no": "CT-91001", "version": "V1.0", "doc_type": "MAIN",
        "effective_from": "2025-01-01", "effective_to": "2026-12-31",
        "customer_name": "测试客户", "confidentiality": "内部",
        "articles": [{"no": 6, "title": "赔付与减免", "page": 3}],
        "clauses": [
            {
                "id": "6.2", "clause_no": "6.2", "article_no": 6,
                "article_title": "赔付与减免", "page": 3,
                "text": "减免金额 = 当月服务费 × 对应减免比例；单次事故减免不超过当月服务费的 20%。",
            },
            {
                "id": "6.3", "clause_no": "6.3", "article_no": 6,
                "article_title": "赔付与减免", "page": 3,
                "text": "甲方应在服务级别报告送达后 10 个工作日内提出书面申请。",
            },
        ],
        "tables": [],
    }


def tiny_policies() -> list:
    return [
        doc for doc in build_policy_docs()
        if doc.policy_id in {"POL-DATA-HD", "POL-CHANGE-HD"}
        and doc.tenant == "default" and doc.version == "V2.0"
    ]


def sample_cases() -> list[dict]:
    return [
        {
            "id": "dev-1", "kind": "unseen_paraphrase", "doc_type": "contract",
            "tenant": "default", "clearance": "内部", "business_date": "2025-06-01",
            "contract_no": "CT-91001", "query": "单次事故减免金额上限是多少？",
            "expected": [{"doc_id": "CT-91001", "version": "V1.0", "source_unit": "6.2"}],
            "split": "dev",
        },
        {
            "id": "dev-ambig", "kind": "policy_domain_disambiguation", "doc_type": "policy",
            "tenant": "default", "clearance": "内部", "business_date": "2026-06-01",
            "query": "临时授权最长多久？", "expected": [], "ambiguous": True, "split": "dev",
        },
        {
            "id": "test-1", "kind": "unseen_paraphrase", "doc_type": "contract",
            "tenant": "default", "clearance": "内部", "business_date": "2025-06-01",
            "contract_no": "CT-91001", "query": "免赔额一个月最多是多少？",
            "expected": [{"doc_id": "CT-91001", "version": "V1.0", "source_unit": "6.2"}],
            "split": "test",
        },
        {
            "id": "test-noanswer", "kind": "no_answer", "doc_type": "contract",
            "tenant": "default", "clearance": "内部", "business_date": "2025-06-01",
            "contract_no": "CT-91001", "query": "合同是否约定了带薪年假天数？",
            "expected": [], "no_answer": True, "split": "test",
        },
    ]


CONFIG = {
    "name": "structured_w0.3_rerank", "vector_weight": 0.3,
    "rerank_mode": "lexical", "decompose": False, "table_routing": False,
    "answer_gate": False,
}


def _run(split, tmp_path):
    debug_path = tmp_path / f"debug-{split}.jsonl"
    report = hard_eval.run_hard_evaluation(
        cases=sample_cases(), split=split,
        contract_records=[tiny_contract()], policy_docs=tiny_policies(),
        embed_fn=fake_embed, work_dir=tmp_path / f"index-{split}",
        configs=[CONFIG], debug_jsonl=debug_path,
    )
    return report, [json.loads(line) for line in debug_path.read_text(encoding="utf-8").splitlines()]


def test_hard_case_set_meets_r1_coverage_constraints():
    cases = hard_eval.load_hard_cases()
    assert 80 <= len(cases) <= 100
    counts: dict[str, int] = {}
    for case in cases:
        counts[case["kind"]] = counts.get(case["kind"], 0) + 1
    assert counts["unseen_paraphrase"] >= 18
    assert counts["cross_contract_search"] >= 12
    assert counts["numeric_hard_negative"] >= 15
    assert counts["multi_hop"] >= 12
    assert counts["no_answer"] >= 10
    assert counts["table_plus_text"] >= 8
    assert counts["policy_domain_disambiguation"] >= 10
    assert len({case["id"] for case in cases}) == len(cases)
    assert len({case["query"] for case in cases}) / len(cases) >= 0.85
    without_filter = sum(1 for case in cases if not case.get("contract_no"))
    assert without_filter / len(cases) >= 0.25
    split_counts = {split: sum(c["split"] == split for c in cases) for split in ("dev", "test")}
    assert split_counts["dev"] > 0 and split_counts["test"] > 0
    assert abs(split_counts["dev"] / len(cases) - 0.6) < 0.1
    assert all(c.get("ambiguous") is not True or not c.get("expected") for c in cases)
    assert all(c["kind"] != "no_answer" or not c.get("expected") for c in cases)
    assert any(c.get("ambiguous") for c in cases)


def test_hard_case_expectations_resolve_and_split_is_fixed():
    cases = hard_eval.load_hard_cases()
    contract_records = rag_eval.load_contract_records()
    policy_docs = list(build_policy_docs())
    flats = rag_eval._flatten_all(contract_records, policy_docs)
    for case in cases:
        assert case["split"] in {"dev", "test"}
        for exp in (case.get("expected") or []) + (case.get("forbidden") or []):
            key = (case["doc_type"], exp["doc_id"], exp["version"])
            assert key in flats, (case["id"], key)
            assert exp["source_unit"] in flats[key].units, (case["id"], exp)
    # 同一 id 的 split 必须始终一致，且 dev/test 不相交
    dev_ids = {c["id"] for c in cases if c["split"] == "dev"}
    test_ids = {c["id"] for c in cases if c["split"] == "test"}
    assert not dev_ids & test_ids


def test_hard_evaluator_split_does_not_leak(tmp_path):
    dev_report, dev_debug = _run("dev", tmp_path)
    test_report, test_debug = _run("test", tmp_path)
    assert dev_report["split"] == "dev"
    assert test_report["split"] == "test"
    assert dev_report["cases"]["total"] == 2
    assert test_report["cases"]["total"] == 2
    assert dev_report["cases"]["ambiguous"] == 1
    assert test_report["cases"]["no_answer"] == 1
    assert {line["id"] for line in dev_debug} == {"dev-1", "dev-ambig"}
    assert {line["id"] for line in test_debug} == {"test-1", "test-noanswer"}
    assert all(line["split"] == "dev" for line in dev_debug)
    assert all(line["split"] == "test" for line in test_debug)
    assert {line["id"] for line in dev_debug}.isdisjoint({line["id"] for line in test_debug})
    # 诊断字段不只 top3；top causation 里有分项分、元数据与候选块
    line = next(item for item in dev_debug if item["id"] == "dev-1")
    assert line["hits"] and len(line["hits"][0]) >= 10
    assert "bm25_score" in line["hits"][0]
    assert "keyword_score" in line["hits"][0]
    assert "vector_score" in line["hits"][0]
    assert "rerank_score" in line["hits"][0]
    assert "retrieval_metadata" in line
    assert "query_target_overlap" in line["metrics"]
    assert "pool_size" in dev_report["cases"]
    assert "unique_query_ratio" in dev_report["cases"]
    assert "query_target_overlap" in dev_report["cases"]


def test_no_answer_refusal_decision():
    query = "合同是否约定了带薪年假多少天？"
    assert hard_eval.is_yes_no_question(query) is True
    assert hard_eval.decide_refusal([], query) is True
    assert hard_eval.decide_refusal(
        [{"title": "", "text": "与问题完全无关的条款"}], query
    ) is True
    assert hard_eval.decide_refusal(
        [{"title": "", "text": query}], query
    ) is False
    assert hard_eval.decide_refusal(
        [{"title": "单次事故减免金额上限", "text": "单次事故减免金额上限为 20%"}],
        "单次事故减免金额上限是多少？",
    ) is False
    # 是非问句的更严格阈值只影响 yes/no 问题，不影响普通开放问句
    assert hard_eval.is_yes_no_question("单次事故减免金额上限是多少？") is False


def test_no_answer_gate_reduces_false_answers(tmp_path):
    cases = sample_cases()
    gated = {**CONFIG, "name": "gated", "answer_gate": True}
    report = hard_eval.run_hard_evaluation(
        cases=cases, split="test",
        contract_records=[tiny_contract()], policy_docs=tiny_policies(),
        embed_fn=fake_embed, work_dir=tmp_path / "gated-index",
        configs=[CONFIG, gated],
    )
    configs = {item["name"]: item for item in report["configs"]}
    assert configs["structured_w0.3_rerank"]["metrics"]["false_answer_count"] == 1
    assert configs["gated"]["metrics"]["no_answer_count"] == 1
    assert configs["gated"]["metrics"]["no_answer_refusal_rate"] in {0.0, 1.0}
    assert configs["gated"]["metrics"]["false_answer_count"] <= 1
    assert "no_answer_refusal_rate" in report["metric_definitions"]
    assert "false_answer_count" in report["metric_definitions"]
    assert report["cases"]["unique_query_ratio"] == round(2 / 2, 4)


def test_hard_eval_markdown_has_failure_examples(tmp_path):
    report = hard_eval.run_hard_evaluation(
        cases=sample_cases(), split="test",
        contract_records=[tiny_contract()], policy_docs=tiny_policies(),
        embed_fn=fake_embed, work_dir=tmp_path / "md-index",
        configs=[CONFIG],
    )
    markdown = hard_eval._render_markdown(report)
    assert "# 块级检索难例评测报告" in markdown
    assert "分题型" in markdown
    assert "失败分布" in markdown
    assert "false answer" in markdown
