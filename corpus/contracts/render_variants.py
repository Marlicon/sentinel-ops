"""异构合同渲染：把 VariantDoc 写成 PDF / DOCX / 扫描件。

与 `render.py` 共用字体注册、页面样式和 DOCX 工具函数，保证两类语料看起来
出自同一套排版；区别只在**内容结构**——这里渲染的是编号体系混乱、带附件、
带内嵌表格、乃至没有文本层的合同。

页码同样由渲染事实给出（金标消费渲染结果，而不是解析器输出）：
- PDF 用 ReportLab 实际排版，页码即渲染页；
- DOCX 按显式分页符计逻辑页；
- 扫描件固定 2 页，只有图形没有文字。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Mm
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from corpus.contracts.model import TableSpec
from corpus.contracts.render import (
    B_PARTY,
    FONT,
    RenderResult,
    _add_paragraph,
    _add_table,
    _ContractTemplate,
    _ensure_font,
    _normalize_zip,
    _set_normal_style,
    _styles,
)
from corpus.contracts.variants import VariantDoc, VTable

_TEXT_WIDTH = A4[0] - 44 * mm


def _meta_pairs(doc: VariantDoc) -> tuple[tuple[str, str], ...]:
    return (
        ("合同编号", doc.contract_no),
        ("版本号", doc.version),
        ("文档类型", doc.doc_type_label),
        ("甲方", doc.customer_name),
        ("乙方", B_PARTY),
        ("生效日期", doc.effective_from),
        ("终止日期", doc.effective_to),
        ("密级", doc.confidentiality),
    )


def _variant_table(table: VTable) -> Table:
    rows = [list(row) for row in table.rows]
    columns = max(len(row) for row in rows)
    width = _TEXT_WIDTH / columns
    flowable = Table(rows, colWidths=[width] * columns, repeatRows=1)
    flowable.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#8a8a8a")),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eceff3")),
                ("FONTNAME", (0, 0), (-1, -1), FONT),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("LEADING", (0, 0), (-1, -1), 13),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return flowable


def _tables_after(section_tables: tuple[VTable, ...], clause_id: str) -> tuple[VTable, ...]:
    return tuple(table for table in section_tables if table.after_clause == clause_id)


def render_variant_pdf(doc: VariantDoc, path: Path) -> RenderResult:
    _ensure_font()
    styles = _styles()
    story: list = [Spacer(1, 42 * mm), Paragraph(doc.title, styles["title"]), Spacer(1, 14 * mm)]
    story.extend(Paragraph(f"{label}：{value}", styles["meta"]) for label, value in _meta_pairs(doc))
    story.append(PageBreak())

    for index, section in enumerate(doc.sections):
        if section.page_break_before and index:
            story.append(PageBreak())
        heading = Paragraph(section.heading, styles["article"])
        heading._article_no = section.no
        story.append(heading)
        for line in section.lines:
            paragraph = Paragraph(line.text, styles["body"])
            paragraph._clause_id = line.expect_clause
            story.append(paragraph)
            for table in _tables_after(section.tables, line.expect_clause):
                if table.caption:
                    caption = Paragraph(table.caption, styles["caption"])
                    caption._table_key = table.key
                    story.append(caption)
                flowable = _variant_table(table)
                flowable._table_key = table.key
                story.append(flowable)
                story.append(Spacer(1, 4 * mm))

    def body_page(pdf_canvas, template) -> None:  # noqa: ANN001 - ReportLab 回调签名
        pdf_canvas.saveState()
        pdf_canvas.setFont(FONT, 8)
        pdf_canvas.setFillColor(colors.HexColor("#666666"))
        pdf_canvas.drawString(22 * mm, A4[1] - 14 * mm, f"{doc.contract_no} / {doc.version}")
        pdf_canvas.drawCentredString(A4[0] / 2, 10 * mm, f"第 {pdf_canvas.getPageNumber()} 页")
        pdf_canvas.restoreState()

    template = _ContractTemplate(
        str(path),
        pagesize=A4,
        leftMargin=22 * mm,
        rightMargin=22 * mm,
        topMargin=24 * mm,
        bottomMargin=20 * mm,
        title=f"{doc.contract_no} {doc.title}",
        author=B_PARTY,
        subject=f"{doc.doc_type_label} {doc.version}",
    )
    template.build(story, onFirstPage=lambda pdf_canvas, tpl: None, onLaterPages=body_page)
    return RenderResult(
        path=path,
        page_count=template.page,
        article_pages=dict(template.article_pages),
        clause_pages=dict(template.clause_pages),
        table_pages=dict(template.table_pages),
    )


def render_variant_docx(doc: VariantDoc, path: Path) -> RenderResult:
    document = Document()
    section = document.sections[0]
    section.page_width = Mm(210)
    section.page_height = Mm(297)
    section.left_margin = Mm(22)
    section.right_margin = Mm(22)
    section.top_margin = Mm(24)
    section.bottom_margin = Mm(20)
    _set_normal_style(document)

    page = 1
    article_pages: dict[int, int] = {}
    clause_pages: dict[str, int] = {}
    table_pages: dict[str, int] = {}

    _add_paragraph(
        document, doc.title, size=22, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER,
        space_before=90, space_after=30,
    )
    for label, value in _meta_pairs(doc):
        paragraph = _add_paragraph(document, f"{label}：{value}", size=11, space_after=8)
        paragraph.paragraph_format.left_indent = Mm(30)
    document.add_page_break()
    page += 1

    for index, item in enumerate(doc.sections):
        if item.page_break_before and index:
            document.add_page_break()
            page += 1
        heading = _add_paragraph(
            document, item.heading, size=12.5, bold=True, space_before=12, space_after=6
        )
        heading.paragraph_format.keep_with_next = True
        article_pages.setdefault(item.no, page)
        for line in item.lines:
            _add_paragraph(document, line.text, space_after=5)
            clause_pages.setdefault(line.expect_clause, page)
            for table in _tables_after(item.tables, line.expect_clause):
                if table.caption:
                    _add_paragraph(
                        document, table.caption, size=9.5, space_before=6, space_after=3
                    )
                spec = TableSpec(
                    key=table.key,
                    caption=table.caption,
                    header=table.rows[0],
                    rows=table.rows[1:],
                )
                _add_table(document, spec, page, table_pages)

    props = document.core_properties
    props.author = B_PARTY
    props.last_modified_by = B_PARTY
    props.title = f"{doc.contract_no} {doc.title}"
    props.subject = f"{doc.doc_type_label} {doc.version}"
    props.created = datetime(2020, 1, 1)
    props.modified = datetime(2020, 1, 1)
    props.revision = 1
    document.save(str(path))
    _normalize_zip(path)

    return RenderResult(
        path=path,
        page_count=page,
        article_pages=article_pages,
        clause_pages=clause_pages,
        table_pages=table_pages,
    )


def render_scanned_pdf(doc: VariantDoc, path: Path) -> RenderResult:
    """模拟扫描件：只有底纹与横线，没有任何文本层。

    解析器必须显式报 ``SCANNED_PDF``，而不是交一份「解析成功但零条款」的空结果。
    """
    pdf = canvas.Canvas(str(path), pagesize=A4)
    pdf.setTitle(f"{doc.contract_no} {doc.title}")
    pdf.setAuthor(B_PARTY)
    pdf.setSubject(f"{doc.doc_type_label} {doc.version}")
    for _ in range(2):
        pdf.setFillColor(colors.HexColor("#f4f4f4"))
        pdf.rect(18 * mm, 20 * mm, A4[0] - 36 * mm, A4[1] - 40 * mm, fill=1, stroke=0)
        pdf.setStrokeColor(colors.HexColor("#9a9a9a"))
        pdf.setLineWidth(0.6)
        for row in range(20):
            y = A4[1] - 42 * mm - row * 9 * mm
            pdf.line(28 * mm, y, A4[0] - 28 * mm, y)
        pdf.showPage()
    pdf.save()
    return RenderResult(path=path, page_count=2)


def render_variant(doc: VariantDoc, out_dir: Path) -> RenderResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / doc.file_name
    if doc.scanned:
        return render_scanned_pdf(doc, path)
    if doc.file_format == "pdf":
        return render_variant_pdf(doc, path)
    return render_variant_docx(doc, path)
