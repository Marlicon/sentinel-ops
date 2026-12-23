"""R4 真实结构样本与制度去模板化的轻量回归（不加载向量模型）。"""

from __future__ import annotations

from pathlib import Path

from corpus.policy.specs import build_policy_docs

from app.contracts.parser import parse_document
from app.rag.chunking import chunk_contract, flatten_contract

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "corpus" / "real_samples"


def test_self_authored_samples_parse_with_distinct_numbering():
    expected = {
        "RS-21001_V1.0_multilevel.docx": ("RS-21001", "V1.0", 14, 2, "mixed"),
        "RS-21002_V2.0_article_numbering.docx": ("RS-21002", "V2.0", 13, 2, "mixed"),
        "RS-21003_V1.0_section_numbering.docx": ("RS-21003", "V1.0", 14, 1, "mixed"),
    }
    for filename, (contract_no, version, clauses, tables, numbering) in expected.items():
        parsed = parse_document(SAMPLES / filename)
        assert parsed.ok, (filename, parsed.errors)
        assert parsed.contract_no == contract_no
        assert parsed.version == version
        assert len(parsed.clauses) == clauses
        assert len(parsed.tables) == tables
        assert parsed.numbering == numbering
        assert parsed.page_count >= 2
        assert not any("MISSING_METADATA" in err for err in parsed.errors)


def test_sample_chunks_keep_units_inside_flattened_document():
    parsed = parse_document(SAMPLES / "RS-21001_V1.0_multilevel.docx")
    assert parsed.ok
    record = {
        "contract_no": parsed.contract_no, "version": parsed.version,
        "doc_type": parsed.doc_type, "effective_from": parsed.effective_from,
        "effective_to": parsed.effective_to, "customer_name": parsed.customer_name,
        "confidentiality": parsed.confidentiality or "内部",
        "articles": [
            {"no": item.no, "title": item.title, "page": item.page} for item in parsed.articles
        ],
        "clauses": [
            {
                "clause_no": item.clause_id, "article_no": item.article_no,
                "article_title": item.article_title, "text": item.text, "page": item.page,
            }
            for item in parsed.clauses
        ],
        "tables": [
            {
                "caption": item.caption, "page": item.page, "rows": item.rows,
                "article_no": item.article_no, "article_title": item.article_title,
                "clause_no": item.clause_no,
            }
            for item in parsed.tables
        ],
    }
    flat = flatten_contract(record)
    chunks = chunk_contract(record)
    assert any(chunk.source_unit == "table:表 A 服务级别与响应时限" for chunk in chunks)
    assert any(chunk.source_unit == "table:表 A 服务级别与响应时限（续）" for chunk in chunks)
    for chunk in chunks:
        unit = flat.units[chunk.source_unit]
        assert unit[0] <= chunk.char_start < chunk.char_end <= unit[1]


def test_policy_7_2_carries_domain_difference_sentence():
    docs = [d for d in build_policy_docs() if d.version == "V2.0" and d.tenant == "default"]
    assert len(docs) == 8
    texts = {
        d.policy_id: next(
            section.paragraphs[0]
            for chapter in d.chapters for section in chapter.sections if section.no == "7.2"
        )
        for d in docs
    }
    assert len(set(texts.values())) == 8
    assert "数据安全领域" in texts["POL-DATA-HD"]
    assert "账号权限领域" in texts["POL-ACCESS-HD"]
    assert "计费结算领域" in texts["POL-BILLING-HD"]
    # 模糊样本仍保留：不写领域词时 7.2 条首句仍同构可比较
    for text in texts.values():
        assert "临时授权有效期最长不超过" in text
