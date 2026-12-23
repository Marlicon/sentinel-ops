"""块级检索评测器测试：脚本化假模型，不写正式产物路径。"""

from __future__ import annotations

import hashlib
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "eval") not in sys.path:
    sys.path.insert(0, str(ROOT / "eval"))

import rag_retrieval_eval as rag_eval
from corpus.policy.specs import build_policy_docs

from app.rag.chunking import flatten_contract, flatten_policy


def fake_embed(texts):
    """字符二元组哈希到 64 维的确定性假编码器，不依赖模型文件。"""
    vectors = []
    for text in texts:
        vec = [0.0] * 64
        for index in range(max(1, len(text) - 1)):
            piece = text[index:index + 2]
            bucket = int(hashlib.md5(piece.encode("utf-8")).hexdigest()[:8], 16) % 64
            vec[bucket] += 1.0
        norm = math.sqrt(sum(value * value for value in vec)) or 1.0
        vectors.append([value / norm for value in vec])
    return vectors


def tiny_contract() -> dict:
    return {
        "contract_no": "CT-91001",
        "version": "V1.0",
        "doc_type": "MAIN",
        "effective_from": "2025-01-01",
        "effective_to": "2026-12-31",
        "customer_name": "测试客户",
        "confidentiality": "内部",
        "articles": [{"no": 6, "title": "赔付与减免", "page": 3}],
        "clauses": [
            {
                "id": "6.2",
                "clause_no": "6.2",
                "article_no": 6,
                "article_title": "赔付与减免",
                "page": 3,
                "text": "减免金额 = 当月服务费 × 对应减免比例；单次事故减免不超过当月服务费的 20%。",
            },
            {
                "id": "6.3",
                "clause_no": "6.3",
                "article_no": 6,
                "article_title": "赔付与减免",
                "page": 3,
                "text": "甲方应在服务级别报告送达后 10 个工作日内提出书面申请。",
            },
        ],
        "tables": [],
    }


def tiny_policies() -> list:
    docs = build_policy_docs()
    return [
        doc for doc in docs
        if doc.policy_id in {"POL-DATA-HD", "POL-DATA-HN"} and doc.version == "V2.0"
    ]


def tiny_cases() -> list[dict]:
    return [
        {
            "id": "c-1", "kind": "clause_fact", "doc_type": "contract", "tenant": "default",
            "clearance": "内部", "business_date": "2025-06-01", "contract_no": "CT-91001",
            "query": "单次事故减免金额上限是多少？",
            "expected": [{"doc_id": "CT-91001", "version": "V1.0", "source_unit": "6.2"}],
        },
        {
            "id": "p-1", "kind": "policy_version_override", "doc_type": "policy",
            "tenant": "default", "clearance": "内部", "business_date": "2026-06-01",
            "query": "常规数据导出与共享单次阈值不超过多少，由谁审批？",
            "expected": [{"doc_id": "POL-DATA-HD", "version": "V2.0", "source_unit": "5.1"}],
            "forbidden": [{"doc_id": "POL-DATA-HD", "version": "V1.0", "source_unit": "5.1"}],
        },
        {
            "id": "p-2", "kind": "policy_retention", "doc_type": "policy", "tenant": "tenant-south",
            "clearance": "内部", "business_date": "2026-06-01",
            "query": "数据导出审批单、审批意见与操作日志至少留存多少天？",
            "expected": [{"doc_id": "POL-DATA-HN", "version": "V2.0", "source_unit": "5.4"}],
        },
    ]


def test_runner_contract_on_scripted_embedder(tmp_path):
    report = rag_eval.run_evaluation(
        cases=tiny_cases(),
        contract_records=[tiny_contract()],
        policy_docs=tiny_policies(),
        embed_fn=fake_embed,
        work_dir=tmp_path,
    )
    assert report["status"] == "ok"
    assert report["model"] == "injected_embed_fn"
    assert report["backend"] in {"sqlite_vec", "numpy"}
    names = [config["name"] for config in report["configs"]]
    assert names == [config["name"] for config in rag_eval.CONFIGS]
    metrics = {config["name"]: config["metrics"] for config in report["configs"]}
    assert metrics["structured_w0.3"]["count"] == 3
    assert metrics["structured_w0.3"]["scope_violations"] == 0
    assert metrics["structured_w0.3"]["recall@5"] == 1.0
    assert metrics["structured_w0.3"]["citation_accuracy"] == 1.0
    assert metrics["structured_w0.3"]["version_override_pass_rate"] == 1.0
    assert report["incremental_resync"]["embedded"] == 0
    assert report["corpus"]["structured"]["chunk_count"] > 0
    assert report["corpus"]["fixed_window"]["chunk_count"] > 0
    assert set(report["answers"]) == {"怎么切块", "什么向量库", "效果怎么评"}
    assert report["ablation"]["chunking"]["fixed_window"]["count"] == 3
    assert isinstance(report["failures"], list)


def test_fixed_window_citation_uses_unit_coverage():
    flat = flatten_contract(tiny_contract())
    expected = {"doc_id": "CT-91001", "version": "V1.0", "source_unit": "6.2"}
    exp_start, exp_end = flat.units["6.2"]
    covered = {
        "doc_id": "CT-91001", "version": "V1.0", "doc_type": "contract",
        "source_unit": "", "char_start": exp_start - 50, "char_end": exp_end + 50,
    }
    partial = {
        "doc_id": "CT-91001", "version": "V1.0", "doc_type": "contract",
        "source_unit": "", "char_start": exp_start, "char_end": exp_start + max(1, (exp_end - exp_start) // 2),
    }
    assert rag_eval._citation_correct(covered, expected, flat) is True
    assert rag_eval._citation_correct(partial, expected, flat) is False


def test_default_case_file_is_well_formed_and_resolvable():
    cases = rag_eval.load_cases()
    assert len(cases) == 136
    assert {case["doc_type"] for case in cases} == {"contract", "policy"}
    assert {case["tenant"] for case in cases} == {
        "default", "tenant-south", "tenant-finance", "tenant-gov"
    }
    contract_records = rag_eval.load_contract_records()
    policy_docs = list(build_policy_docs())
    flats = rag_eval._flatten_all(contract_records, policy_docs)
    for case in cases:
        assert case["query"].strip()
        for expected in case["expected"]:
            key = (case["doc_type"], expected["doc_id"], expected["version"])
            assert key in flats
            assert expected["source_unit"] in flats[key].units
        for forbidden in case.get("forbidden") or []:
            key = (case["doc_type"], forbidden["doc_id"], forbidden["version"])
            assert forbidden["source_unit"] in flats[key].units
    # 合同与制度两种来源的引用单元都覆盖到
    contract_units = set().union(*(flatten_contract(record).units for record in contract_records))
    policy_units = set().union(*(flatten_policy(doc).units for doc in policy_docs))
    assert "6.2" in contract_units
    assert "5.1" in policy_units
