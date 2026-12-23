"""合同文档解析：PDF / DOCX → 结构化条款。

三个关键设计：

1. PDF 先取表格包围盒，把落在框内的字符从文字层过滤掉，再解析正文，
   避免单元格文本混进条款；表格按行列单独还原。
2. PDF 按行坐标把「正文行 / 表格」交错排序，表格标题才能和表格正确配对，
   表格之后的条款也不会被错误地排到表格前面。
3. DOCX 按 body 子元素顺序遍历段落与表格；页码按显式分页符计逻辑页。
   Word 的真实分页依赖字体与渲染环境，这里不假装能算出来。

异构合同支持（真实合同不会都长成同一个模板）：

- **编号体系**：`第X条 + N.M`（合成语料用的十进制体系）、`一、` 章节、
  `第X章`、`（一）`/`1、`/`1.` 条款。无法归入十进制体系的条款不会丢，
  而是按「容器号 + 序号」合成条款号，原文标签保留在 ``raw_label``，
  并在 ``source`` 里标明是合成出来的。
- **附件**：`附件一 xxx` 视为独立容器（``kind="attachment"``），条款照常解析，
  附件里的表格同样入库。
- **无条款号段落**：免责/备注/说明这类没有编号的段落建成 ``implicit`` 条款，
  置信度显著低于显式编号条款，并写解析告警，供人工校正而不是静默吞掉。
- **条款内嵌表格**：没有 caption 的表格照样入库，置信度下调并告警。
- **扫描件**：整份 PDF 抽不出文本层时显式报 ``SCANNED_PDF``，不伪装成「解析成功但没条款」。
  传了 ``ocr=True`` 且装了 OCR 引擎时，抽不出文字的页会栅格化后识别，识别出的行按
  PDF 点坐标走同一条链路；这些条款带 ``OCR_DERIVED`` 告警，置信度封顶在
  ``CONF_OCR_CAP``——识别结果永远需要人看一眼。

每条条款带 ``confidence``（显式编号 0.95 / 合成编号 0.80 / 隐式 0.55，
再按文本过短、页码缺失下调）与 PDF 原文 ``bbox``，前端据此做原文页高亮，
人工校正时也有据可依。

解析失败不抛异常：返回 ok=False 与 errors，由调用方决定拒答还是降级。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pdfplumber
from docx import Document as open_docx
from docx.oxml.ns import qn
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph

from app.contracts import ocr as ocr_module

# ---- 容器（第X条 / 第X章 / 一、/ 附件X）----
ARTICLE_RE = re.compile(r"^第([一二三四五六七八九十]+)条[\s　]*(.+)$")
CHAPTER_RE = re.compile(r"^第([一二三四五六七八九十]+)章[\s　]*(.+)$")
SECTION_RE = re.compile(r"^([一二三四五六七八九十]+)[、．.][\s　]*(.+)$")
ATTACHMENT_RE = re.compile(r"^附件[\s　]*([一二三四五六七八九十\d]+)[\s　]*[：:、．.]?[\s　]*(.*)$")

# ---- 条款 ----
CLAUSE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\s+(.+)$")
CLAUSE_PAREN_RE = re.compile(r"^[（(]([一二三四五六七八九十\d]+)[)）][\s　]*(.+)$")
CLAUSE_CN_ARABIC_RE = re.compile(r"^(\d{1,2})[、．][\s　]*(.+)$")
CLAUSE_DOT_RE = re.compile(r"^(\d{1,2})\.(?!\d)[\s　]+(.+)$")
PARAGRAPH_LEAD_RE = re.compile(r"^(免责条款|免责约定|特别约定|补充说明|备注|说明|注|提示)[：:][\s　]*(.+)$")

META_RE = re.compile(r"^(合同编号|版本号|文档类型|甲方|乙方|生效日期|终止日期|密级)[：:]\s*(.+)$")
CAPTION_RE = re.compile(r"^(表|附表)\s*([0-9一二三四五六七八九十]+|[A-Z])\s*[：:、．.]?\s*\S.*$")
HEADER_RE = re.compile(r"^[A-Z]{2}-\d{5}\s*[/·•]\s*V\d+\.\d+$")
FOOTER_RE = re.compile(r"^第\s*\d+\s*页$")
CONFIDENTIALITY_RE = re.compile(r"^密级：(内部|机密)$")

_CN_DIGITS = {char: index + 1 for index, char in enumerate("一二三四五六七八九")}
_TERMINATORS = "。；？！"

CONF_EXPLICIT = 0.95
CONF_SYNTHESIZED = 0.80
CONF_MISMATCH = 0.70
CONF_IMPLICIT = 0.55
CONF_TABLE = 0.90
CONF_TABLE_NO_CAPTION = 0.60
# OCR 读出来的条款一律封顶：识别得再准，编号也可能错一个字符，不能给到「置信度高」
CONF_OCR_CAP = 0.65

_SOURCE_SCHEME = {
    "explicit": "decimal",
    "decimal_mismatch": "decimal",
    "paren": "cn_paren",
    "arabic": "arabic",
    "implicit": "implicit",
}


@dataclass
class ParsedArticle:
    no: int
    title: str
    page: int
    kind: str = "article"  # article | chapter | section | attachment


@dataclass
class ParsedClause:
    clause_id: str
    article_no: int
    article_title: str
    text: str
    page: int
    raw_label: str = ""
    source: str = "explicit"
    confidence: float = CONF_EXPLICIT
    bbox: list[float] | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class ParsedTable:
    caption: str
    page: int
    rows: list[list[str]]
    article_no: int = 0
    article_title: str = ""
    clause_no: str | None = None
    confidence: float = CONF_TABLE
    bbox: list[float] | None = None


@dataclass
class ParsedDocument:
    path: str
    ok: bool = False
    contract_no: str | None = None
    version: str | None = None
    doc_type: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    customer_name: str | None = None
    confidentiality: str | None = None
    page_count: int = 0
    articles: list[ParsedArticle] = field(default_factory=list)
    clauses: list[ParsedClause] = field(default_factory=list)
    tables: list[ParsedTable] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    scanned: bool = False
    ocr_pages: list[int] = field(default_factory=list)
    numbering: str = "none"
    quality: float = 0.0


def _cn_number(value: str) -> int | None:
    if not value:
        return None
    if value == "十":
        return 10
    if value.startswith("十"):
        return 10 + _CN_DIGITS.get(value[1:], 0)
    if "十" in value:
        tens, _, ones = value.partition("十")
        return _CN_DIGITS.get(tens, 0) * 10 + (_CN_DIGITS.get(ones, 0) if ones else 0)
    return _CN_DIGITS.get(value)


def _clean(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip()


def _join_lines(lines: list[str]) -> str:
    return "".join(line.strip() for line in lines).strip()


def _looks_like_clause(text: str) -> bool:
    """合成编号的条款必须像一段完整条文，避免把 PDF 折行碎片当成新条款。"""
    return len(text) >= 8 and (text[-1] in _TERMINATORS or len(text) >= 20)


def _is_sentence(text: str) -> bool:
    """隐式段落（无编号）要求更严：够长且以句末标点收尾。"""
    return len(text) >= 12 and text[-1] in _TERMINATORS


def _union_box(boxes: list[tuple[float, float, float, float] | None]) -> list[float] | None:
    valid = [box for box in boxes if box]
    if not valid:
        return None
    return [
        round(min(box[0] for box in valid), 1),
        round(min(box[1] for box in valid), 1),
        round(max(box[2] for box in valid), 1),
        round(max(box[3] for box in valid), 1),
    ]


def _line_bbox(line: dict) -> tuple[float, float, float, float] | None:
    try:
        return (
            float(line["x0"]),
            float(line["top"]),
            float(line["x1"]),
            float(line["bottom"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


class _Builder:
    """把逐行文本与表格按出现顺序装配成条款结构。"""

    def __init__(self) -> None:
        self.meta: dict[str, str] = {}
        self.articles: list[ParsedArticle] = []
        self.clauses: list[ParsedClause] = []
        self.tables: list[ParsedTable] = []
        self.warnings: list[str] = []
        self._container: tuple[int, str, int, str] | None = None
        self._clause: ParsedClause | None = None
        self._buffer: list[str] = []
        self._boxes: list[tuple[float, float, float, float] | None] = []
        self._pending_caption = ""
        self._used_container_nos: set[int] = set()
        self._used_clause_ids: set[str] = set()
        self._sub_index = 0

    # ---------- 容器 ----------

    def _open_container(self, no: int, title: str, page: int, kind: str) -> None:
        self._flush()
        if no in self._used_container_nos:
            # 混用编号体系时容器号可能撞车：条款号在版本内必须唯一，撞了就顺延并告警
            bumped = max(self._used_container_nos) + 1
            self.warnings.append(f"CONTAINER_NO_REUSED:{no}->{bumped}")
            no = bumped
        self._used_container_nos.add(no)
        self._container = (no, title, page, kind)
        self._sub_index = 0
        self.articles.append(ParsedArticle(no=no, title=title, page=page, kind=kind))

    # ---------- 条款 ----------

    def _next_clause_id(self) -> str:
        container_no = self._container[0] if self._container else 0
        while True:
            self._sub_index += 1
            candidate = f"{container_no}.{self._sub_index}"
            if candidate not in self._used_clause_ids:
                self._used_clause_ids.add(candidate)
                return candidate

    def _start_clause(
        self,
        clause_id: str,
        raw_label: str,
        first_text: str,
        page: int,
        source: str,
        confidence: float,
        bbox: tuple[float, float, float, float] | None,
    ) -> None:
        self._flush()
        no, title, _, _ = self._container or (0, "", 0, "article")
        self._clause = ParsedClause(
            clause_id=clause_id,
            article_no=no,
            article_title=title,
            text="",
            page=page,
            raw_label=raw_label,
            source=source,
            confidence=confidence,
        )
        self.clauses.append(self._clause)
        self._used_clause_ids.add(clause_id)
        self._buffer = [first_text]
        self._boxes = [bbox]

    def _start_synthesized(
        self,
        raw_label: str,
        text: str,
        page: int,
        bbox: tuple[float, float, float, float] | None,
        *,
        source: str,
        confidence: float,
    ) -> None:
        clause_id = self._next_clause_id()
        self._start_clause(clause_id, raw_label, text, page, source, confidence, bbox)
        if source == "implicit":
            self.warnings.append(f"IMPLICIT_CLAUSE:{clause_id}")

    # ---------- 行 ----------

    def add_line(
        self, raw: str, page: int, bbox: tuple[float, float, float, float] | None = None
    ) -> None:
        text = raw.strip()
        if not text:
            return

        # 表格标题永远不进条款正文：留给下一个表格，表格没跟上也只记告警
        if CAPTION_RE.match(text):
            self._pending_caption = text
            return

        for pattern, kind in (
            (ARTICLE_RE, "article"),
            (CHAPTER_RE, "chapter"),
            (SECTION_RE, "section"),
        ):
            match = pattern.match(text)
            if match:
                no = _cn_number(match.group(1))
                title = match.group(2).strip()
                if no is None or not title:
                    return
                self._open_container(no, title, page, kind)
                return

        attachment = ATTACHMENT_RE.match(text)
        if attachment:
            title = attachment.group(2).strip() or f"附件{attachment.group(1)}"
            no = (max(self._used_container_nos) + 1) if self._used_container_nos else 1
            self._open_container(no, title, page, "attachment")
            self.warnings.append(f"ATTACHMENT_SECTION:{title}")
            return

        if self._container is None:
            meta_match = META_RE.match(text)
            if meta_match:
                self.meta.setdefault(meta_match.group(1), meta_match.group(2).strip())
            return

        # 显式十进制编号：只有条号与当前容器一致才采信，否则可能属于别的编号体系
        clause_match = CLAUSE_RE.match(text)
        if clause_match:
            clause_id = f"{clause_match.group(1)}.{clause_match.group(2)}"
            if (
                int(clause_match.group(1)) == self._container[0]
                and clause_id not in self._used_clause_ids
            ):
                self._start_clause(
                    clause_id, clause_id, clause_match.group(3), page,
                    "explicit", CONF_EXPLICIT, bbox,
                )
                return
            self.warnings.append(f"CLAUSE_NO_MISMATCH:{clause_id}")
            if _looks_like_clause(clause_match.group(3)):
                self._start_synthesized(
                    clause_id, clause_match.group(3), page, bbox,
                    source="decimal_mismatch", confidence=CONF_MISMATCH,
                )
                return

        for pattern, source, label in (
            (CLAUSE_PAREN_RE, "paren", "（{}）"),
            (CLAUSE_CN_ARABIC_RE, "arabic", "{}、"),
            (CLAUSE_DOT_RE, "arabic", "{}."),
        ):
            match = pattern.match(text)
            if match and _looks_like_clause(match.group(2)):
                self._start_synthesized(
                    label.format(match.group(1)), match.group(2), page, bbox,
                    source=source, confidence=CONF_SYNTHESIZED,
                )
                return

        # 「免责条款：」「备注：」这类前缀本身就是新段落的信号，折行后的首行未必以句号收尾，
        # 所以这里只要求长度，不要求句末标点
        if PARAGRAPH_LEAD_RE.match(text) and len(text) >= 12:
            self._start_synthesized(
                "", text, page, bbox, source="implicit", confidence=CONF_IMPLICIT
            )
            return

        if self._clause is None:
            # 容器里还没有条款：能独立成句的建成隐式条款，其余只记告警，不静默丢弃
            if _is_sentence(text):
                self._start_synthesized(
                    "", text, page, bbox, source="implicit", confidence=CONF_IMPLICIT
                )
            else:
                self.warnings.append(f"UNRECOGNIZED_LINE:p{page}:{text[:24]}")
            return

        self._buffer.append(text)
        self._boxes.append(bbox)

    # ---------- 表格 ----------

    def add_table(
        self,
        page: int,
        rows: list[list[str]],
        bbox: tuple[float, float, float, float] | None = None,
    ) -> None:
        if not rows:
            return
        caption = self._pending_caption
        self._pending_caption = ""
        confidence = CONF_TABLE
        if not caption:
            confidence = CONF_TABLE_NO_CAPTION
            self.warnings.append(f"TABLE_WITHOUT_CAPTION:p{page}")
        # 不在这里 flush：表格之后若还有同一 clause 的续写，仍应归入原条款
        article_no, article_title, _, _ = self._container or (0, "", 0, "article")
        self.tables.append(
            ParsedTable(
                caption=_clean(caption),
                page=page,
                rows=rows,
                article_no=article_no,
                article_title=article_title,
                clause_no=self._clause.clause_id if self._clause else None,
                confidence=confidence,
                bbox=_union_box([bbox]),
            )
        )

    def _flush(self) -> None:
        if self._clause is not None:
            text = _join_lines(self._buffer)
            self._clause.text = text
            self._clause.bbox = _union_box(self._boxes)
            confidence = self._clause.confidence
            if len(text) < 12:
                confidence -= 0.15
                self._clause.warnings.append("SHORT_TEXT")
            if self._clause.page <= 0:
                confidence -= 0.10
                self._clause.warnings.append("UNKNOWN_PAGE")
            self._clause.confidence = round(max(0.05, min(0.99, confidence)), 2)
        self._clause = None
        self._buffer = []
        self._boxes = []

    def finish(self) -> None:
        self._flush()
        if self._pending_caption:
            self.warnings.append(f"ORPHAN_CAPTION:{self._pending_caption[:24]}")


def _is_pdf_chrome(text: str, page: int) -> bool:
    if page == 1:
        return False
    return bool(HEADER_RE.match(text) or FOOTER_RE.match(text) or CONFIDENTIALITY_RE.match(text))


def _inside(bbox: tuple[float, float, float, float], item: dict) -> bool:
    x0, top, x1, bottom = bbox
    return (
        item["x0"] >= x0 - 1
        and item["x1"] <= x1 + 1
        and item["top"] >= top - 1
        and item["bottom"] <= bottom + 1
    )


def _ocr_page(
    page: Any,
    page_no: int,
    attempted: list[int],
    skipped: list[int],
    notes: list[str],
) -> list[ocr_module.OcrLine]:
    """对一页做 OCR。不可用、超限或识别失败都只记一笔并返回空列表，不连累整份合同。

    页数上限按「尝试过的页」计数，不按「识别出字的页」：一份 60 页的扫描件如果每页
    都识别失败，不能因此把 60 页都跑一遍。
    """
    from app.config import settings

    if len(attempted) >= settings.ocr_max_pages:
        skipped.append(page_no)
        notes.append(f"OCR_SKIPPED:p{page_no}:超过 {settings.ocr_max_pages} 页上限")
        return []
    attempted.append(page_no)
    try:
        return ocr_module.recognize_page(
            page, dpi=settings.ocr_dpi, min_score=settings.ocr_min_score
        )
    except ocr_module.OcrUnavailable as exc:
        skipped.append(page_no)
        notes.append(f"OCR_UNAVAILABLE:{exc}")
    except Exception as exc:  # noqa: BLE001 - 单页识别失败退回「这页没有文字」
        skipped.append(page_no)
        notes.append(f"OCR_FAILED:p{page_no}:{type(exc).__name__}: {exc}")
    return []


def _parse_pdf(path: Path, *, ocr: bool = False) -> ParsedDocument:
    builder = _Builder()
    text_chars = 0
    thin_pages: list[int] = []
    ocr_pages: list[int] = []
    ocr_attempted: list[int] = []
    ocr_skipped: list[int] = []
    ocr_notes: list[str] = []
    with pdfplumber.open(path) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            tables = page.find_tables()
            bboxes = [table.bbox for table in tables]
            if bboxes:
                filtered = page.filter(
                    lambda item, boxes=bboxes: not any(_inside(bbox, item) for bbox in boxes)
                )
            else:
                filtered = page

            lines = filtered.extract_text_lines()
            page_chars = sum(len(str(line.get("text") or "").strip()) for line in lines)

            ocr_lines: list[ocr_module.OcrLine] = []
            if page_chars < 10:
                # 这一页几乎没有文本层：扫描页，或夹在文本页之间的图片页
                if ocr:
                    ocr_lines = _ocr_page(
                        page, page_no, ocr_attempted, ocr_skipped, ocr_notes
                    )
                if ocr_lines:
                    ocr_pages.append(page_no)
                else:
                    thin_pages.append(page_no)

            # 三类块交错排序：文本层行（0）、表格（1）、OCR 行（2）。同一 top 时
            # 文本层优先，OCR 只在它抽不出字时才有内容。
            blocks: list[tuple[float, int, object]] = [
                (line["top"], 0, line) for line in lines
            ]
            blocks.extend((item.bbox[1], 2, item) for item in ocr_lines)
            blocks.extend((table.bbox[1], 1, table) for table in tables)
            blocks.sort(key=lambda item: (item[0], item[1]))

            for _, kind, payload in blocks:
                if kind == 0:
                    line = payload  # type: ignore[assignment]
                    text = str(line.get("text") or "").strip()  # type: ignore[union-attr]
                    if not text or _is_pdf_chrome(text, page_no):
                        continue
                    text_chars += len(text)
                    builder.add_line(text, page_no, _line_bbox(line))  # type: ignore[arg-type]
                elif kind == 2:
                    item = payload  # type: ignore[assignment]
                    text = item.text  # type: ignore[union-attr]
                    if not text or _is_pdf_chrome(text, page_no):
                        continue
                    text_chars += len(text)
                    builder.add_line(text, page_no, item.bbox)  # type: ignore[union-attr]
                else:
                    rows = payload.extract()  # type: ignore[union-attr]
                    cleaned = [
                        [_clean(cell) for cell in row]
                        for row in rows or []
                        if any(_clean(cell) for cell in row)
                    ]
                    builder.add_table(page_no, cleaned, tuple(payload.bbox))  # type: ignore[union-attr]
        page_count = len(pdf.pages)
    builder.finish()
    if ocr_pages:
        recognized_pages = set(ocr_pages)
        for clause in builder.clauses:
            if clause.page in recognized_pages:
                clause.warnings.append("OCR_DERIVED")
                clause.confidence = round(min(clause.confidence, CONF_OCR_CAP), 2)
        builder.warnings.append("OCR_PAGE:" + ",".join(str(item) for item in ocr_pages))
        builder.warnings.append(f"OCR_ENGINE:{ocr_module.ENGINE_NAME}")
        # 扫描页里没有矢量表格线，OCR 只能给出文字行，表格结构还原不出来
        builder.warnings.append("OCR_TABLE_STRUCTURE_LOST")
    builder.warnings.extend(ocr_notes)
    doc = _assemble(path, builder, page_count)
    doc.ocr_pages = ocr_pages
    if page_count and text_chars < 20:
        # 扫描件：页面有内容但没有文本层。显式拒答，别让人以为是「解析成功但没条款」
        doc.scanned = True
        hint = ""
        if not ocr_pages:
            if ocr_notes:
                hint = f"；OCR 未能识别出文字（{ocr_notes[0]}）"
            else:
                hint = "；未启用 OCR（安装 rapidocr-onnxruntime 后可识别扫描页）"
        doc.errors.insert(0, f"SCANNED_PDF: {page_count} 页均无可提取文本层{hint}")
    elif thin_pages:
        doc.warnings.append("THIN_TEXT_PAGE:" + ",".join(str(item) for item in thin_pages))
    doc.ok = not doc.errors
    return doc


def _parse_docx(path: Path) -> ParsedDocument:
    document = open_docx(str(path))
    builder = _Builder()
    page = 1

    for child in document.element.body.iterchildren():
        if child.tag == qn("w:p"):
            paragraph = DocxParagraph(child, document)
            breaks = sum(
                1 for br in child.findall(".//" + qn("w:br")) if br.get(qn("w:type")) == "page"
            )
            page += breaks
            text = paragraph.text.strip()
            if text:
                builder.add_line(text, page)
        elif child.tag == qn("w:tbl"):
            table = DocxTable(child, document)
            rows = [[_clean(cell.text) for cell in row.cells] for row in table.rows]
            builder.add_table(page, [row for row in rows if any(row)])

    builder.finish()
    return _assemble(path, builder, page)


def _numbering(clauses: list[ParsedClause]) -> str:
    schemes = {_SOURCE_SCHEME.get(item.source, "other") for item in clauses}
    if not schemes:
        return "none"
    if len(schemes) == 1:
        return next(iter(schemes))
    return "mixed"


def _assemble(path: Path, builder: _Builder, page_count: int) -> ParsedDocument:
    meta = builder.meta
    doc = ParsedDocument(
        path=str(path),
        page_count=page_count,
        contract_no=meta.get("合同编号"),
        version=meta.get("版本号"),
        doc_type=_doc_type(meta.get("文档类型")),
        effective_from=meta.get("生效日期"),
        effective_to=meta.get("终止日期"),
        customer_name=meta.get("甲方"),
        confidentiality=meta.get("密级"),
        articles=builder.articles,
        clauses=builder.clauses,
        tables=builder.tables,
        warnings=builder.warnings,
        numbering=_numbering(builder.clauses),
        quality=(
            round(sum(item.confidence for item in builder.clauses) / len(builder.clauses), 2)
            if builder.clauses
            else 0.0
        ),
    )
    missing = [
        label
        for label, value in (
            ("合同编号", doc.contract_no),
            ("版本号", doc.version),
            ("文档类型", doc.doc_type),
            ("生效日期", doc.effective_from),
        )
        if not value
    ]
    if missing:
        doc.errors.append(f"MISSING_METADATA: {','.join(missing)}")
    if not doc.clauses:
        doc.errors.append("NO_CLAUSES")
    doc.ok = not doc.errors
    return doc


def _doc_type(label: str | None) -> str | None:
    if not label:
        return None
    if "补充" in label:
        return "SUPPLEMENT"
    if "主合同" in label:
        return "MAIN"
    return label


def _failed(path: Path, reason: str) -> ParsedDocument:
    return ParsedDocument(path=str(path), ok=False, errors=[reason])


def parse_document(path: str | Path, *, ocr: bool = False) -> ParsedDocument:
    """解析一份合同文件。

    ``ocr=True`` 时，抽不出文本层的页会走 OCR（需要 ``rapidocr-onnxruntime``）。
    默认关闭：语料生成、检索评测、异构回归这些要求逐字节可复现的链路不传这个参数，
    识别结果会随模型版本变化，不能进金标。
    """
    target = Path(path)
    if not target.exists():
        return _failed(target, "FILE_NOT_FOUND")
    suffix = target.suffix.lower()
    if suffix not in {".pdf", ".docx"}:
        return _failed(target, f"UNSUPPORTED_FORMAT: {suffix or 'unknown'}")
    try:
        if suffix == ".pdf":
            return _parse_pdf(target, ocr=ocr)
        return _parse_docx(target)
    except Exception as exc:  # noqa: BLE001 - 解析失败必须转成可读结果，不能中断批量处理
        return _failed(target, f"PARSE_FAILED: {type(exc).__name__}: {exc}")
