"""渲染器单测（批次三 T020）：golden-file、确定性、DOCX 回读与导出耗时。

Markdown 与 DOCX 读同一份 ``ReportDoc``，所以两边都要验证：Markdown 逐字节
对齐 golden，DOCX 重新打开后章节、结论、附录、页眉页脚都还在。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from docx import Document

from app.report.attribution import build_attribution_report
from app.report.evidence import resolve_evidence
from app.report.monthly import build_monthly_report
from app.report.render.docx import render_docx
from app.report.render.markdown import render_markdown
from app.report.schema import Conclusion
from tests.report_fixture import GENERATED_AT, FakeContractStore, build_snapshot

GOLDEN = Path(__file__).resolve().parent / "golden"
EXPORT_BUDGET_SECONDS = 3.0


@pytest.fixture
def snapshot() -> dict:
    return build_snapshot()


@pytest.fixture
def monthly_doc(snapshot: dict):
    doc = build_monthly_report(
        snapshot,
        report_id="RPT-M-20261130-012345",
        generated_by="test",
        generated_at=GENERATED_AT,
    )
    return resolve_evidence(doc, snapshot, store=FakeContractStore())


@pytest.fixture
def attribution_doc(snapshot: dict):
    doc = build_attribution_report(
        snapshot,
        "CASE-004",
        contract_no="HT-2026-001",
        report_id="RPT-A-CASE-004-012345",
        generated_by="test",
        generated_at=GENERATED_AT,
    )
    return resolve_evidence(doc, snapshot, store=FakeContractStore())


@pytest.mark.parametrize(
    ("fixture_name", "golden_name"),
    [("monthly_doc", "monthly_report.md"), ("attribution_doc", "attribution_report.md")],
)
def test_markdown_matches_golden(request, fixture_name: str, golden_name: str) -> None:
    doc = request.getfixturevalue(fixture_name)
    expected = (GOLDEN / golden_name).read_text(encoding="utf-8")
    assert render_markdown(doc) == expected


def test_markdown_is_deterministic(monthly_doc) -> None:
    assert render_markdown(monthly_doc) == render_markdown(monthly_doc)


def test_markdown_lists_unresolved_refs(snapshot: dict, monthly_doc) -> None:
    monthly_doc.chapters[0].conclusions.append(
        Conclusion(text="缺依据的说法", kind="fact", evidence_refs=["service_ticket#TK-9999"])
    )
    resolve_evidence(monthly_doc, snapshot, store=FakeContractStore())
    text = render_markdown(monthly_doc)
    assert "## 未解析引用" in text
    assert "`service_ticket#TK-9999`" in text


def test_markdown_escapes_pipes_in_tables(monthly_doc) -> None:
    table = next(block for block in monthly_doc.chapters[1].blocks if block.kind == "table")
    table.rows[0][0] = "含 | 竖线的指标"
    text = render_markdown(monthly_doc)
    assert "含 \\| 竖线的指标" in text


def test_docx_reopens_with_structure(tmp_path: Path, monthly_doc) -> None:
    path = render_docx(monthly_doc, tmp_path / "monthly.docx")
    document = Document(str(path))

    headings = [paragraph.text for paragraph in document.paragraphs if paragraph.style.name.startswith("Heading")]
    assert "1. 执行摘要" in headings
    assert "6. 下月建议" in headings
    assert "附录：证据索引" in headings

    body = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert monthly_doc.title in body
    assert "【事实】" in body
    assert "【推断】" in body
    assert "【待补】" in body

    section = document.sections[0]
    assert monthly_doc.report_id in section.header.paragraphs[0].text
    assert monthly_doc.snapshot_digest in section.footer.paragraphs[0].text
    # 元信息表 + 各章表格 + 附录表
    assert len(document.tables) >= 6


def test_docx_appendix_lists_every_ref(tmp_path: Path, monthly_doc) -> None:
    path = render_docx(monthly_doc, tmp_path / "monthly.docx")
    document = Document(str(path))
    appendix = document.tables[-1]
    cells = [cell.text for row in appendix.rows for cell in row.cells]
    for ref in monthly_doc.cited_refs():
        assert ref in cells


@pytest.mark.parametrize("fixture_name", ["monthly_doc", "attribution_doc"])
def test_export_within_budget(tmp_path: Path, request, fixture_name: str) -> None:
    doc = request.getfixturevalue(fixture_name)
    started = time.perf_counter()
    render_markdown(doc)
    render_docx(doc, tmp_path / f"{fixture_name}.docx")
    assert time.perf_counter() - started < EXPORT_BUDGET_SECONDS
