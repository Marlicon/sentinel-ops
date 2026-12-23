"""合同文件渲染：同一份 ContractDoc 输出 PDF 或 DOCX。

两个渲染器都返回「条款 → 页码」「表格 → 页码」映射，金标直接消费这份映射，
因此金标的页码来自渲染事实，而不是解析器的输出。

分页约定：
- PDF 由 ReportLab 实际排版，页码即渲染页；
- DOCX 无法在不渲染的情况下预知 Word 的分页，按显式分页符计「逻辑页」；
  含表格的条款单独起页，保证表格不会被分页切开、金标可复现。
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Mm, Pt
from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from corpus.contracts.model import ContractDoc, TableSpec

FONT = "STSong-Light"
B_PARTY = "启元数字服务有限公司"
rl_config.invariant = 1  # 固定 PDF 元数据时间戳，保证重复生成字节一致

_font_ready = False


@dataclass
class RenderResult:
    path: Path
    page_count: int
    article_pages: dict[int, int] = field(default_factory=dict)
    clause_pages: dict[str, int] = field(default_factory=dict)
    table_pages: dict[str, int] = field(default_factory=dict)


def _ensure_font() -> None:
    global _font_ready
    if not _font_ready:
        pdfmetrics.registerFont(UnicodeCIDFont(FONT))
        _font_ready = True


def _styles() -> dict[str, ParagraphStyle]:
    return {
        "title": ParagraphStyle(
            "contract-title", fontName=FONT, fontSize=24, leading=34,
            alignment=1, wordWrap="CJK",
        ),
        "meta": ParagraphStyle(
            "contract-meta", fontName=FONT, fontSize=11, leading=22,
            leftIndent=30 * mm, wordWrap="CJK",
        ),
        "article": ParagraphStyle(
            "contract-article", fontName=FONT, fontSize=12.5, leading=19,
            spaceBefore=14, spaceAfter=6, wordWrap="CJK",
        ),
        "body": ParagraphStyle(
            "contract-body", fontName=FONT, fontSize=10.5, leading=18,
            spaceAfter=4, wordWrap="CJK",
        ),
        "caption": ParagraphStyle(
            "contract-caption", fontName=FONT, fontSize=9.5, leading=14,
            spaceBefore=6, spaceAfter=3, wordWrap="CJK",
        ),
    }


class _ContractTemplate(SimpleDocTemplate):
    """记录每个条款/表格落在哪一页，作为金标页码来源。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.article_pages: dict[int, int] = {}
        self.clause_pages: dict[str, int] = {}
        self.table_pages: dict[str, int] = {}

    def afterFlowable(self, flowable) -> None:  # noqa: N802 - ReportLab 钩子
        article_no = getattr(flowable, "_article_no", None)
        if article_no is not None and article_no not in self.article_pages:
            self.article_pages[article_no] = self.page
        clause_id = getattr(flowable, "_clause_id", None)
        if clause_id and clause_id not in self.clause_pages:
            self.clause_pages[clause_id] = self.page
        table_key = getattr(flowable, "_table_key", None)
        if table_key and table_key not in self.table_pages:
            self.table_pages[table_key] = self.page


def _table_flowable(spec: TableSpec) -> Table:
    data = [list(spec.header), *[list(row) for row in spec.rows]]
    if len(spec.header) == 4:
        widths = [46 * mm, 34 * mm, 32 * mm, 54 * mm]
    else:
        widths = [56 * mm, 40 * mm, 70 * mm]
    table = Table(data, colWidths=widths, repeatRows=1)
    table.setStyle(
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
    return table


def _cover_story(doc: ContractDoc, styles: dict[str, ParagraphStyle]) -> list:
    meta = (
        ("合同编号", doc.contract_no),
        ("版本号", doc.version),
        ("文档类型", doc.doc_type_label),
        ("甲方", doc.customer_name),
        ("乙方", f"{B_PARTY}"),
        ("生效日期", doc.effective_from),
        ("终止日期", doc.effective_to),
        ("密级", doc.confidentiality),
    )
    story: list = [Spacer(1, 42 * mm), Paragraph(doc.title, styles["title"]), Spacer(1, 14 * mm)]
    story.extend(Paragraph(f"{label}：{value}", styles["meta"]) for label, value in meta)
    story.append(PageBreak())
    return story


def render_pdf(doc: ContractDoc, path: Path) -> RenderResult:
    _ensure_font()
    styles = _styles()
    story = _cover_story(doc, styles)

    for article in doc.articles:
        if article.page_break_before and article is not doc.articles[0]:
            story.append(PageBreak())
        heading = Paragraph(f"第{_cn_number(article.no)}条　{article.title}", styles["article"])
        heading._article_no = article.no
        story.append(heading)
        for clause in article.clauses:
            paragraph = Paragraph(f"{clause.clause_id}　{clause.text}", styles["body"])
            paragraph._clause_id = clause.clause_id
            story.append(paragraph)
            if article.table and article.table_after == clause.clause_id:
                caption = Paragraph(article.table.caption, styles["caption"])
                caption._table_key = article.table.key
                story.append(caption)
                table = _table_flowable(article.table)
                table._table_key = article.table.key
                story.append(table)
                story.append(Spacer(1, 4 * mm))

    def body_page(canvas, template) -> None:
        canvas.saveState()
        canvas.setFont(FONT, 8)
        canvas.setFillColor(colors.HexColor("#666666"))
        canvas.drawString(22 * mm, A4[1] - 14 * mm, f"{doc.contract_no} / {doc.version}")
        canvas.drawCentredString(A4[0] / 2, 10 * mm, f"第 {canvas.getPageNumber()} 页")
        canvas.restoreState()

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
    template.build(story, onFirstPage=lambda canvas, tpl: None, onLaterPages=body_page)
    return RenderResult(
        path=path,
        page_count=template.page,
        article_pages=dict(template.article_pages),
        clause_pages=dict(template.clause_pages),
        table_pages=dict(template.table_pages),
    )


def _cn_number(value: int) -> str:
    if value <= 10:
        return "一二三四五六七八九十"[value - 1]
    if value < 20:
        return "十" + "一二三四五六七八九"[value - 11]
    tens, ones = divmod(value, 10)
    return "一二三四五六七八九"[tens - 1] + "十" + ("一二三四五六七八九"[ones - 1] if ones else "")


def _set_normal_style(document: Document) -> None:
    style = document.styles["Normal"]
    style.font.name = "宋体"
    style.font.size = Pt(10.5)
    style.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    style.paragraph_format.line_spacing = 1.5
    style.paragraph_format.space_after = Pt(4)


def _add_paragraph(document: Document, text: str, *, size: float = 10.5, bold: bool = False,
                   align=None, space_before: float = 0, space_after: float = 4):
    paragraph = document.add_paragraph()
    if align is not None:
        paragraph.alignment = align
    paragraph.paragraph_format.space_before = Pt(space_before)
    paragraph.paragraph_format.space_after = Pt(space_after)
    run = paragraph.add_run(text)
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.name = "宋体"
    run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    return paragraph


def _add_table(document: Document, spec: TableSpec, page: int, pages: dict[str, int]) -> None:
    table = document.add_table(rows=1, cols=len(spec.header))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    for index, title in enumerate(spec.header):
        cell = table.rows[0].cells[index]
        cell.text = ""
        run = cell.paragraphs[0].add_run(title)
        run.font.bold = True
        run.font.size = Pt(9)
        run.font.name = "宋体"
        run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    for row in spec.rows:
        cells = table.add_row().cells
        for index, value in enumerate(row):
            cells[index].text = ""
            run = cells[index].paragraphs[0].add_run(value)
            run.font.size = Pt(9)
            run.font.name = "宋体"
            run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    pages.setdefault(spec.key, page)


def _normalize_zip(path: Path) -> None:
    """重写 zip 时间戳，保证同一份规格重复生成的 DOCX 字节一致。"""
    with zipfile.ZipFile(path) as source:
        entries = [(item.filename, source.read(item.filename)) for item in source.infolist()]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in entries:
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            target.writestr(info, data)


def render_docx(doc: ContractDoc, path: Path) -> RenderResult:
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

    _add_paragraph(document, doc.title, size=22, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER,
                   space_before=90, space_after=30)
    meta = (
        ("合同编号", doc.contract_no),
        ("版本号", doc.version),
        ("文档类型", doc.doc_type_label),
        ("甲方", doc.customer_name),
        ("乙方", B_PARTY),
        ("生效日期", doc.effective_from),
        ("终止日期", doc.effective_to),
        ("密级", doc.confidentiality),
    )
    for label, value in meta:
        paragraph = _add_paragraph(document, f"{label}：{value}", size=11, space_after=8)
        paragraph.paragraph_format.left_indent = Mm(30)
    document.add_page_break()
    page += 1

    for article in doc.articles:
        if article.page_break_before and article is not doc.articles[0]:
            document.add_page_break()
            page += 1
        heading = _add_paragraph(
            document, f"第{_cn_number(article.no)}条　{article.title}",
            size=12.5, bold=True, space_before=12, space_after=6,
        )
        heading.paragraph_format.keep_with_next = True
        article_pages.setdefault(article.no, page)
        for clause in article.clauses:
            _add_paragraph(document, f"{clause.clause_id}　{clause.text}", space_after=5)
            clause_pages.setdefault(clause.clause_id, page)
            if article.table and article.table_after == clause.clause_id:
                _add_paragraph(document, article.table.caption, size=9.5, space_before=6, space_after=3)
                _add_table(document, article.table, page, table_pages)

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


def render_document(doc: ContractDoc, out_dir: Path) -> RenderResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / doc.file_name
    if doc.file_format == "pdf":
        return render_pdf(doc, path)
    return render_docx(doc, path)
