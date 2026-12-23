"""DOCX 渲染（批次三 T017）。

和 Markdown 渲染器读同一份 ``ReportDoc``，块级结构一一对应：
段落、要点、指标卡、表格、结论、附录索引。页眉写报告号与模板版本，
页脚写页码与快照指纹——客户手里的 Word 和版本库里的 Markdown 能对上号。

只做排版：不查库、不改结论、不补字段。
"""

from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from app.report.schema import Block, Chapter, Conclusion, EvidenceEntry, ReportDoc

KIND_LABELS = {"fact": "事实", "inference": "推断", "pending": "待补"}
BODY_FONT = "微软雅黑"
MUTED = RGBColor(0x66, 0x66, 0x66)


def _set_font(run, size: float | None = None, bold: bool | None = None, color=None) -> None:
    """中文字体必须同时写 ascii 与 eastAsia，否则 Word 会回退成宋体。"""
    run.font.name = BODY_FONT
    run._element.rPr.rFonts.set(qn("w:eastAsia"), BODY_FONT)
    if size is not None:
        run.font.size = Pt(size)
    if bold is not None:
        run.font.bold = bold
    if color is not None:
        run.font.color.rgb = color


def _add_page_number(paragraph) -> None:
    """页脚页码用域代码，Word 打开时自动计算，不写死数字。"""
    run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = "PAGE"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.append(begin)
    run._r.append(instr)
    run._r.append(end)
    _set_font(run, size=9, color=MUTED)


def _fill_cell(cell, text: str, *, bold: bool = False, size: float = 9.5) -> None:
    cell.text = ""
    paragraph = cell.paragraphs[0]
    run = paragraph.add_run(text)
    _set_font(run, size=size, bold=bold)


def _add_table(document, columns: list[str], rows: list[list[str]]) -> None:
    table = document.add_table(rows=1, cols=len(columns))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    for index, column in enumerate(columns):
        _fill_cell(table.rows[0].cells[index], column, bold=True)
    for row in rows:
        cells = table.add_row().cells
        for index in range(len(columns)):
            _fill_cell(cells[index], str(row[index]) if index < len(row) else "")
    document.add_paragraph()


def _add_block(document, block: Block) -> None:
    if block.title:
        paragraph = document.add_paragraph()
        run = paragraph.add_run(block.title)
        _set_font(run, size=10.5, bold=True)

    if block.kind == "paragraph":
        paragraph = document.add_paragraph()
        _set_font(paragraph.add_run(block.text or ""), size=10.5)
    elif block.kind == "bullets":
        for item in block.items:
            paragraph = document.add_paragraph(style="List Bullet")
            _set_font(paragraph.add_run(item), size=10.5)
    elif block.kind == "kpi_cards":
        rows = []
        for card in block.cards:
            unit = card.get("unit", "")
            value = card.get("value", "—")
            value_text = f"{value}{unit}" if unit == "%" else f"{value} {unit}".strip()
            rows.append([str(card.get("label", "")), value_text, str(card.get("delta", "—"))])
        _add_table(document, ["指标", "本期", "环比"], rows)
    elif block.kind == "table":
        _add_table(document, block.columns, block.rows)

    if block.source_ref:
        paragraph = document.add_paragraph()
        _set_font(paragraph.add_run(f"数据来源：{block.source_ref}"), size=9, color=MUTED)


def _add_conclusions(document, conclusions: list[Conclusion]) -> None:
    if not conclusions:
        return
    paragraph = document.add_paragraph()
    _set_font(paragraph.add_run("结论"), size=10.5, bold=True)
    for item in conclusions:
        label = KIND_LABELS.get(item.kind, item.kind)
        paragraph = document.add_paragraph(style="List Bullet")
        _set_font(paragraph.add_run(f"【{label}】{item.text}"), size=10.5)
        refs = "、".join(item.evidence_refs) or "无依据"
        _set_font(paragraph.add_run(f"（依据：{refs}）"), size=9, color=MUTED)


def _add_chapter(document, index: int, chapter: Chapter) -> None:
    document.add_heading(f"{index}. {chapter.title}", level=1)
    for block in chapter.blocks:
        _add_block(document, block)
    _add_conclusions(document, chapter.conclusions)


LOCATOR_LABELS: tuple[tuple[str, str], ...] = (
    ("source", "来源"),
    ("page", "页"),
    ("version", "版本"),
    ("created_at", "创建"),
    ("detected_at", "检出"),
)


def _locator_text(entry: EvidenceEntry) -> str:
    """与 Markdown 渲染器逐字对齐：定位写成「来源=…，页=7」。"""
    locator = entry.locator
    parts = [
        f"{label}={locator[key]}"
        for key, label in LOCATOR_LABELS
        if locator.get(key) not in (None, "")
    ]
    return "，".join(parts) or "—"


def _add_appendix(document, entries: list[EvidenceEntry]) -> None:
    document.add_heading("附录：证据索引", level=1)
    if not entries:
        paragraph = document.add_paragraph()
        _set_font(paragraph.add_run("本报告没有引用。"), size=10.5)
        return
    rows = [
        [entry.ref, entry.kind, entry.label, _locator_text(entry), "是" if entry.resolved else "否"]
        for entry in entries
    ]
    _add_table(document, ["引用", "类型", "说明", "定位", "已解析"], rows)


def _add_meta(document, doc: ReportDoc) -> None:
    rows = [
        ["报告号", doc.report_id],
        ["模板", f"{doc.template_id} {doc.template_version}"],
        ["统计区间", f"{doc.period_start or '—'} 至 {doc.period_end or '—'}"],
        ["生成时间", f"{doc.generated_at}（{doc.generated_by}）"],
        ["快照指纹", doc.snapshot_digest],
        ["引用覆盖率", f"{doc.citation_coverage:.0%}"],
    ]
    if doc.session_id:
        rows.append(["会话", doc.session_id])
    if doc.trace_id:
        rows.append(["链路", doc.trace_id])
    for key, value in sorted(doc.versions.items()):
        rows.append([f"版本·{key}", value])
    _add_table(document, ["项目", "内容"], rows)


def render_docx(doc: ReportDoc, path: str | Path) -> Path:
    """ReportDoc → .docx 文件，返回写入路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    document = Document()

    normal = document.styles["Normal"]
    normal.font.name = BODY_FONT
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), BODY_FONT)
    normal.font.size = Pt(10.5)

    section = document.sections[0]
    header = section.header.paragraphs[0]
    header.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    _set_font(
        header.add_run(f"{doc.report_id} · {doc.template_id} {doc.template_version}"),
        size=9,
        color=MUTED,
    )
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _set_font(footer.add_run(f"快照指纹 {doc.snapshot_digest} · 第 "), size=9, color=MUTED)
    _add_page_number(footer)
    _set_font(footer.add_run(" 页"), size=9, color=MUTED)

    document.add_heading(doc.title, level=0)
    _add_meta(document, doc)

    body = [chapter for chapter in doc.chapters if chapter.key != "evidence_appendix"]
    for index, chapter in enumerate(body, start=1):
        _add_chapter(document, index, chapter)
    _add_appendix(document, doc.evidence_appendix)

    if doc.unresolved_refs:
        document.add_heading("未解析引用", level=1)
        for ref in doc.unresolved_refs:
            paragraph = document.add_paragraph(style="List Bullet")
            _set_font(paragraph.add_run(ref), size=10.5)

    document.save(str(target))
    return target
