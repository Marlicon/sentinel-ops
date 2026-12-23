"""合同解析金标回归。

金标（corpus/contracts/gold/*.json）由「规格 + 渲染结果」生成，不经过解析器。
这里解析生成出来的 PDF/DOCX，逐字段与金标比对；解析器一旦把表格文本混进
条款、丢页码、或把条款顺序搞错，都会在断言里直接暴露。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
from corpus.contracts.generate import generate_all
from corpus.contracts.specs import GOLD_SELECTION

from app.contracts.parser import parse_document

ROOT = Path(__file__).resolve().parents[2]
GOLD_DIR = ROOT / "corpus" / "contracts" / "gold"


def _norm(value: str | None) -> str:
    return re.sub(r"\s+", "", value or "")


@pytest.fixture(scope="session")
def generated(tmp_path_factory) -> dict[tuple[str, str], object]:
    out = tmp_path_factory.mktemp("contracts")
    return {(item.doc.contract_no, item.doc.version): item for item in generate_all(out)}


@pytest.mark.parametrize("contract_no,version", GOLD_SELECTION)
def test_parser_matches_gold(generated, contract_no: str, version: str) -> None:
    gold = json.loads((GOLD_DIR / f"{contract_no}_{version}.json").read_text(encoding="utf-8"))
    item = generated[(contract_no, version)]
    parsed = parse_document(item.result.path)

    assert parsed.ok, parsed.errors
    assert parsed.contract_no == gold["contract_no"]
    assert parsed.version == gold["version"]
    assert parsed.doc_type == gold["doc_type"]
    assert parsed.effective_from == gold["effective_from"]
    assert parsed.effective_to == gold["effective_to"]
    assert parsed.customer_name == gold["customer_name"]
    assert parsed.confidentiality == gold["confidentiality"]
    assert parsed.page_count == gold["page_count"]

    assert [(a.no, a.title, a.page) for a in parsed.articles] == [
        (a["no"], a["title"], a["page"]) for a in gold["articles"]
    ]
    assert [(c.clause_id, c.page) for c in parsed.clauses] == [
        (c["id"], c["page"]) for c in gold["clauses"]
    ]
    for parsed_clause, gold_clause in zip(parsed.clauses, gold["clauses"], strict=True):
        assert _norm(parsed_clause.text) == _norm(gold_clause["text"]), parsed_clause.clause_id

    assert len(parsed.tables) == len(gold["tables"])
    for parsed_table, gold_table in zip(parsed.tables, gold["tables"], strict=True):
        assert parsed_table.caption == gold_table["caption"]
        assert parsed_table.page == gold_table["page"]
        assert [[_norm(cell) for cell in row] for row in parsed_table.rows] == [
            [_norm(cell) for cell in row] for row in gold_table["rows"]
        ]


def test_pdf_table_text_is_kept_out_of_clause_body(generated) -> None:
    parsed = parse_document(generated[("CT-00001", "V1.0")].result.path)
    clause = next(item for item in parsed.clauses if item.clause_id == "4.1")

    assert "99.50%" not in clause.text
    assert "P1 响应时限" not in clause.text
    assert any(
        "99.50%" == cell for table in parsed.tables for row in table.rows for cell in row
    )


def test_clause_after_table_stays_after_it(generated) -> None:
    """表格之后还有条款时，行/表必须按纵坐标交错，而不是「先全部文字后全部表格」。"""
    parsed = parse_document(generated[("CT-00001", "V1.0")].result.path)
    ids = [item.clause_id for item in parsed.clauses if item.article_no == 4]

    assert ids[:4] == ["4.1", "4.2", "4.3", "4.4"]
    assert all(clause_id.startswith("4.") for clause_id in ids)
    assert parsed.tables[0].page == next(
        item.page for item in parsed.clauses if item.clause_id == "4.1"
    )
    assert (parsed.tables[0].article_no, parsed.tables[0].clause_no) == (4, "4.1")
    assert parsed.clauses[-1].article_no == parsed.articles[-1].no == 20
    assert parsed.articles[-1].title == "附件与清单"


def test_supplement_document_parses_change_clause(generated) -> None:
    parsed = parse_document(generated[("CT-00001", "V3.0")].result.path)
    change = parsed.clauses[0]

    assert parsed.doc_type == "SUPPLEMENT"
    assert change.clause_id == "1.1"
    assert "单次事故减免上限由20%调整为25%" in _norm(change.text)
    assert parsed.effective_from == "2026-05-25"


def test_generation_is_byte_stable(generated, tmp_path) -> None:
    """同一份规格重复生成，PDF 与 DOCX 都应逐字节一致，评测才可复现。"""
    second = generate_all(tmp_path / "second")

    assert len(second) == len(generated)
    for item in second:
        first_bytes = generated[(item.doc.contract_no, item.doc.version)].result.path.read_bytes()
        assert item.result.path.read_bytes() == first_bytes, item.doc.file_name


def test_unsupported_and_corrupt_files_are_reported(tmp_path) -> None:
    unsupported = tmp_path / "note.txt"
    unsupported.write_text("hello", encoding="utf-8")
    parsed = parse_document(unsupported)
    assert not parsed.ok
    assert any(error.startswith("UNSUPPORTED_FORMAT") for error in parsed.errors)

    corrupt = tmp_path / "broken.pdf"
    corrupt.write_bytes(b"%PDF-1.4 this is not a real pdf")
    parsed = parse_document(corrupt)
    assert not parsed.ok
    assert parsed.errors


def test_missing_file_is_reported(tmp_path) -> None:
    parsed = parse_document(tmp_path / "absent.docx")
    assert not parsed.ok
    assert parsed.errors == ["FILE_NOT_FOUND"]


def test_textless_pdf_is_rejected(tmp_path) -> None:
    """扫描件没有文本层：明确拒答，不把空解析伪装成成功。"""
    from reportlab.pdfgen import canvas

    path = tmp_path / "scan.pdf"
    pdf = canvas.Canvas(str(path))
    pdf.showPage()
    pdf.save()

    parsed = parse_document(path)
    assert not parsed.ok
    assert "NO_CLAUSES" in parsed.errors


def test_gold_files_exist_for_every_selection() -> None:
    for contract_no, version in GOLD_SELECTION:
        assert (GOLD_DIR / f"{contract_no}_{version}.json").exists()


def test_v1_contract_runtime_store_matches_pack_owners() -> None:
    """v1 运行时合同库（从 37 份原文重建）的客户归属与冻结包 contract_document 一致。"""
    from app.common import data_paths
    from app.contracts import service

    if not data_paths.PACK_DB.exists():
        pytest.skip("baseline_v1 数据包不存在")
    connection = sqlite3.connect(data_paths.PACK_DB)
    try:
        owners = dict(connection.execute(
            "select contract_no, enterprise_id from contract_document"
        ))
    finally:
        connection.close()
    docs = service.get_store().list_documents(limit=1000)
    assert len(docs) == 24
    for document in docs:
        assert document["contract_no"] in owners
        assert int(document["customer_id"]) == int(owners[document["contract_no"]])
