"""异构合同解析回归（variants）。

`test_contract_parser.py` 回归的是 23 份同模板合同——在那上面拿满分说明不了真实业务。
这里回归 4 份故意长得不一样的合同：编号体系混用、条款内嵌无标题表格、带附件、
无条款号的免责段落，以及一份没有文本层的扫描件。

期望值有两个来源，都不经过解析器：

- **规格本身**（`corpus/contracts/variants.py`）：条款号、来源、原始标签、正文；
- **金标**（`corpus/contracts/gold_variants/*.json`）：页码、置信度区间、告警集合。

金标缺失时页码类断言跳过并提示先生成，规格类断言照常跑——解析器把编号认错、
把免责段落吞进上一条、或把表格文本混进条款，都不需要金标就能暴露。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from corpus.contracts.render_variants import render_variant
from corpus.contracts.variants import VARIANT_GOLD_SELECTION, VariantDoc, build_variants

from app.contracts.parser import parse_document

ROOT = Path(__file__).resolve().parents[2]
GOLD_DIR = ROOT / "corpus" / "contracts" / "gold_variants"

# 解析器给各类来源的基础置信度：规格声明的来源必须落在对应档位上
_SOURCE_CONFIDENCE = {
    "explicit": 0.95,
    "paren": 0.80,
    "arabic": 0.80,
    "decimal_mismatch": 0.70,
    "implicit": 0.55,
}


def _norm(value: str | None) -> str:
    return re.sub(r"\s+", "", value or "")


@pytest.fixture(scope="session")
def variants(tmp_path_factory) -> dict[str, VariantDoc]:
    return {doc.contract_no: doc for doc in build_variants()}


@pytest.fixture(scope="session")
def variant_files(tmp_path_factory) -> dict[str, Path]:
    out = tmp_path_factory.mktemp("contract_variants")
    return {doc.contract_no: render_variant(doc, out).path for doc in build_variants()}


def _gold(contract_no: str, version: str) -> dict | None:
    path = GOLD_DIR / f"{contract_no}_{version}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("contract_no,version", VARIANT_GOLD_SELECTION)
def test_variant_clause_structure_follows_spec(
    variants, variant_files, contract_no: str, version: str
) -> None:
    """条款号、来源、原始标签与正文必须与规格一致（不依赖金标）。"""
    doc = variants[contract_no]
    if doc.scanned:
        pytest.skip("扫描件没有条款，结构断言无意义")

    parsed = parse_document(variant_files[contract_no])

    assert parsed.ok, parsed.errors
    assert parsed.contract_no == doc.contract_no
    assert parsed.version == doc.version
    assert parsed.customer_name == doc.customer_name
    assert parsed.confidentiality == doc.confidentiality

    expected = [line for section in doc.sections for line in section.lines]
    assert [clause.clause_id for clause in parsed.clauses] == [line.expect_clause for line in expected]
    for clause, line in zip(parsed.clauses, expected, strict=True):
        assert clause.source == line.source, clause.clause_id
        assert clause.raw_label == line.raw_label, clause.clause_id
        assert _norm(clause.text) == _norm(line.body), clause.clause_id
        base = _SOURCE_CONFIDENCE[line.source]
        # 短文本与未知页码会扣分，但不会让一条正常条款掉到「必须重看」以下太多
        assert 0.05 <= clause.confidence <= base + 0.02, clause.clause_id
        if clause.source == "implicit":
            assert clause.confidence < 0.8, "无编号段落必须标成低置信，交给人工确认"

    # 附件里的条款不能被当成正文丢掉，也不能并进上一个容器
    attachment = [section for section in doc.sections if section.kind == "attachment"]
    for section in attachment:
        assert any(clause.article_title == section.title for clause in parsed.clauses)


@pytest.mark.parametrize("contract_no,version", VARIANT_GOLD_SELECTION)
def test_variant_matches_gold(variants, variant_files, contract_no: str, version: str) -> None:
    gold = _gold(contract_no, version)
    if gold is None:
        pytest.skip("先运行 python -m corpus.contracts.generate --write-gold 生成异构合同金标")

    parsed = parse_document(variant_files[contract_no])

    assert parsed.ok == gold["expect_ok"], parsed.errors
    assert parsed.scanned == gold["expect_scanned"]
    for code in gold["expect_errors_contain"]:
        assert any(error.startswith(code) for error in parsed.errors), parsed.errors

    assert parsed.page_count == gold["page_count"]
    assert parsed.numbering == gold["numbering"]

    assert [(a.no, a.title, a.page, a.kind) for a in parsed.articles] == [
        (a["no"], a["title"], a["page"], a["kind"]) for a in gold["articles"]
    ]

    assert [(c.clause_id, c.page) for c in parsed.clauses] == [
        (c["id"], c["page"]) for c in gold["clauses"]
    ]
    for clause, expected in zip(parsed.clauses, gold["clauses"], strict=True):
        assert _norm(clause.text) == _norm(expected["text"]), clause.clause_id
        assert clause.source == expected["source"], clause.clause_id
        low, high = expected["confidence_range"]
        assert low <= clause.confidence <= high, (clause.clause_id, clause.confidence)

    assert len(parsed.tables) == len(gold["tables"])
    for table, expected in zip(parsed.tables, gold["tables"], strict=True):
        assert table.caption == expected["caption"]
        assert table.page == expected["page"]
        assert [[_norm(cell) for cell in row] for row in table.rows] == [
            [_norm(cell) for cell in row] for row in expected["rows"]
        ]

    for warning in gold["warnings_contain"]:
        assert any(item.startswith(warning) for item in parsed.warnings), parsed.warnings


def test_mismatched_clause_number_is_flagged_not_silently_renumbered(variant_files) -> None:
    """条号与所在容器对不上时给出告警，而不是悄悄改号或丢条款。"""
    parsed = parse_document(variant_files["HX-00002"])

    assert parsed.ok, parsed.errors
    ids = [clause.clause_id for clause in parsed.clauses]
    assert "3.1" in ids, "附件里的 3.1 不应被吞掉"
    mismatch = next(clause for clause in parsed.clauses if clause.source == "decimal_mismatch")
    assert mismatch.raw_label == "3.1"
    assert mismatch.clause_id != "3.1", "错位条号不能直接沿用，否则版本内条款号冲突"
    assert any(item.startswith("CLAUSE_NO_MISMATCH") for item in parsed.warnings)


def test_inline_table_without_caption_is_reported(variant_files) -> None:
    """内嵌无标题表格仍要入库，并提示「这张表没有标题」。"""
    parsed = parse_document(variant_files["HX-00001"])

    assert parsed.ok, parsed.errors
    assert any(not table.caption for table in parsed.tables)
    assert any(item.startswith("TABLE_WITHOUT_CAPTION") for item in parsed.warnings)
    for table in parsed.tables:
        if not table.caption:
            assert table.confidence < 0.9


def test_scanned_variant_is_rejected_with_reason(variant_files) -> None:
    """扫描件：显式拒答并给出根因，不能交一份「解析成功但零条款」的空结果。"""
    parsed = parse_document(variant_files["HX-00004"])

    assert not parsed.ok
    assert parsed.scanned is True
    assert any(error.startswith("SCANNED_PDF") for error in parsed.errors)
    assert "NO_CLAUSES" in parsed.errors
    assert parsed.clauses == []


def test_variant_gold_is_separate_from_retrieval_gold() -> None:
    """异构合同金标不能混进检索评测的金标目录：评测按目录 glob 读，混进去会破坏假设。"""
    assert GOLD_DIR.name == "gold_variants"
    assert (ROOT / "corpus" / "contracts" / "gold").exists()
    for path in GOLD_DIR.glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["variant"] is True
        assert payload["contract_no"].startswith("HX-")
