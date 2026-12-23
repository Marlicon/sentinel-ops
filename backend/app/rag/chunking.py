"""结构化分块：合同与制度文档按章节、条款、表格与版本切块，保留可引用定位。

切块是检索的前置步骤，不是评测专用逻辑：

- **条款/条块**：一条条款或一节制度原文一个 chunk；超长文本按句子边界再切，带重叠句，
  子块沿用父条款号并记录在原文中的字符区间，引用仍能指回具体条款。
- **表格块**：整表原子保留，不把 SLA 指标表或审批权限表拆散；正文附带所属条款/章节上下文。
- **版本**：每块携带文档版本与生效区间；查询时由作用域过滤（生效日期）决定用哪一版，
  旧版与新版的定位互不混用。
- **引用定位**：`locator` 给出合同号/制度编号、版本、条款号或章节号、表题、页码、
  原文区间与父级上下文；`char_start/char_end` 指向同一套扁平化原文坐标，
  便于评估「引用的块是否确实落在目标条款内」。

另外提供 ``fixed_window_chunks`` 作为朴素定长滑窗基线：只保留文档级与字符区间，
用于消融实验对照结构化分块在引用定位上的差异。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

CLEARANCE_RANK = {"公开": 0, "内部": 1, "机密": 2, "绝密": 3}
DEFAULT_MAX_CHARS = 360
FIXED_WINDOW_SIZE = 220
FIXED_WINDOW_OVERLAP = 40

_SENTENCE_RE = re.compile(r"[^。；！？\n]+[。；！？\n]?", re.DOTALL)
_TABLE_REF_RE = re.compile(r"表\s*([0-9一二三四五六七八九十]+)")


def clearance_rank(value: str) -> int:
    return CLEARANCE_RANK.get(value, 1)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _chunk_hash(
    embed_text: str,
    locator: dict[str, Any],
    char_start: int,
    char_end: int,
) -> str:
    """内容哈希同时覆盖向量文本与引用定位。

    只哈希正文会让正文不变但页码/条款号/原文区间变化的块被增量同步误判为
    「未变化」，索引里留下过期 locator 与 char span，引用正确率会被悄悄污染。
    """
    payload = json.dumps(
        {
            "embed_text": embed_text,
            "locator": locator,
            "char_start": char_start,
            "char_end": char_end,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return _sha256(payload)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    doc_id: str
    doc_type: str  # contract | policy
    version: str
    tenant: str
    confidentiality: str
    clearance_rank: int
    effective_from: str
    effective_to: str
    title: str
    text: str
    embed_text: str
    keywords: tuple[str, ...]
    locator: dict[str, Any]
    chunking: str
    content_hash: str
    char_start: int
    char_end: int
    source_unit: str
    section_path: str
    clause_no: str | None = None
    article_no: int | None = None
    article_title: str = ""
    table_caption: str = ""
    page: int | None = None
    contract_no: str | None = None
    policy_id: str | None = None
    policy_no: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["keywords"] = list(self.keywords)
        return data


@dataclass
class FlattenedDoc:
    """扁平化原文与各结构单元在原文中的字符区间，供分块与评测共用同一坐标系。"""

    doc_id: str
    doc_type: str
    version: str
    title: str
    text: str
    units: dict[str, tuple[int, int]] = field(default_factory=dict)
    unit_order: list[str] = field(default_factory=list)

    def unit_span(self, source_unit: str) -> tuple[int, int] | None:
        return self.units.get(source_unit)


class _FlatBuilder:
    def __init__(self) -> None:
        self.parts: list[str] = []
        self.pos = 0

    def add(self, text: str) -> tuple[int, int]:
        if self.parts:
            self.pos += 1  # 行间换行
        start = self.pos
        self.parts.append(text)
        self.pos += len(text)
        return start, start + len(text)

    def text(self) -> str:
        return "\n".join(self.parts)


def _table_rows_text(rows: list[list[str]] | tuple[tuple[str, ...], ...]) -> str:
    return "\n".join(" | ".join(str(cell) for cell in row) for row in rows)


def _table_parent_clause(
    clauses: list[dict[str, Any]], caption: str, article_titles: dict[int, str]
) -> tuple[str | None, int | None, str]:
    match = _TABLE_REF_RE.search(caption or "")
    if not match:
        return None, None, ""
    token = f"表 {match.group(1)}"
    for clause in clauses:
        if token in (clause.get("text") or ""):
            clause_no = str(clause.get("clause_no") or clause.get("id") or "")
            article_no = clause.get("article_no")
            if article_no is None and "." in clause_no:
                article_no = int(clause_no.split(".", 1)[0])
            article_no = int(article_no) if article_no is not None else None
            return clause_no or None, article_no, article_titles.get(article_no or 0, "")
    return None, None, ""


def flatten_contract(record: dict[str, Any]) -> FlattenedDoc:
    """把合同金标/解析记录扁平化，条款与表格各占一个连续区间。"""
    contract_no = record["contract_no"]
    version = record["version"]
    clauses = list(record.get("clauses", []))
    tables = list(record.get("tables", []))
    article_titles = {
        int(item["no"]): item.get("title", "") for item in record.get("articles", [])
    }
    builder = _FlatBuilder()
    doc_title = f"{contract_no} {version} {record.get('doc_type', 'MAIN')} {record.get('customer_name', '')}".strip()
    builder.add(doc_title)
    units: dict[str, tuple[int, int]] = {}
    order: list[str] = []
    grouped: dict[int, list[dict[str, Any]]] = {}
    for clause in clauses:
        clause_no = str(clause.get("clause_no") or clause.get("id") or "")
        article_no = clause.get("article_no")
        if article_no is None:
            article_no = int(clause_no.split(".", 1)[0]) if "." in clause_no else 0
        grouped.setdefault(int(article_no), []).append({**clause, "clause_no": clause_no})

    tables_by_article: dict[int, list[dict[str, Any]]] = {}
    for table in tables:
        caption = table.get("caption") or ""
        parent_clause, article_no, parent_title = _table_parent_clause(
            clauses, caption, article_titles
        )
        table["_parent_clause"] = parent_clause
        table["_parent_article_no"] = article_no
        table["_parent_article_title"] = parent_title
        tables_by_article.setdefault(int(article_no or 0), []).append(table)

    def add_tables(article_no: int) -> None:
        for table in tables_by_article.get(article_no, []):
            caption = table.get("caption") or "表格"
            body = "\n".join(part for part in (caption, _table_rows_text(table.get("rows", []))) if part)
            span = builder.add(body)
            unit = f"table:{caption}"
            units[unit] = span
            order.append(unit)

    for article_no in sorted(grouped):
        title = article_titles.get(article_no, "")
        builder.add(f"第{article_no}条 {title}".strip())
        for clause in grouped[article_no]:
            clause_no = clause["clause_no"]
            span = builder.add(f"{clause_no} {(clause.get('text') or '').strip()}")
            units[clause_no] = span
            order.append(clause_no)
        add_tables(article_no)
    for article_no in sorted(tables_by_article):
        if article_no not in grouped:
            add_tables(article_no)

    return FlattenedDoc(
        doc_id=contract_no,
        doc_type="contract",
        version=version,
        title=doc_title,
        text=builder.text(),
        units=units,
        unit_order=order,
    )


def flatten_policy(doc: Any) -> FlattenedDoc:
    """制度文档（PolicyDoc 或同构 dict）扁平化，章节正文与表格各自成区间。"""
    def get(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    policy_id = get(doc, "policy_id")
    version = get(doc, "version")
    title = get(doc, "title", policy_id)
    builder = _FlatBuilder()
    builder.add(f"{get(doc, 'policy_no', '')} {title} {version}".strip())
    units: dict[str, tuple[int, int]] = {}
    order: list[str] = []
    for chapter in get(doc, "chapters", ()) or ():
        builder.add(f"第{get(chapter, 'no')}章 {get(chapter, 'title', '')}".strip())
        for section in get(chapter, "sections", ()) or ():
            section_no = get(section, "no")
            section_title = get(section, "title", "")
            paragraphs = list(get(section, "paragraphs", ()) or ())
            body = "\n".join(paragraphs)
            span = builder.add(f"{section_no} {section_title}\n{body}".strip())
            units[section_no] = span
            order.append(section_no)
            table = get(section, "table")
            if table:
                caption = get(table, "caption", "表格")
                rows = get(table, "rows", ()) or ()
                header = get(table, "header", ()) or ()
                rows_text = _table_rows_text([list(header), *[list(row) for row in rows]])
                span = builder.add(f"{caption}\n{rows_text}")
                unit = f"table:{caption}"
                units[unit] = span
                order.append(unit)
    return FlattenedDoc(
        doc_id=policy_id,
        doc_type="policy",
        version=version,
        title=title,
        text=builder.text(),
        units=units,
        unit_order=order,
    )


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in _SENTENCE_RE.finditer(text):
        if match.group(0).strip():
            spans.append((match.start(), match.end()))
    if not spans and text.strip():
        spans.append((0, len(text)))
    return spans


def split_text_with_spans(
    text: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    *,
    overlap_sentences: int = 1,
) -> list[tuple[str, int, int]]:
    """按句子边界切分超长文本，返回 (片段, 相对起点, 相对终点)。"""
    if len(text) <= max_chars:
        return [(text, 0, len(text))]
    sentences = _sentence_spans(text)
    hard: list[tuple[int, int]] = []
    for start, end in sentences:
        while end - start > max_chars:
            hard.append((start, start + max_chars))
            start += max_chars
        if start < end:
            hard.append((start, end))
    parts: list[tuple[str, int, int]] = []
    index = 0
    while index < len(hard):
        start = hard[index][0]
        end = hard[index][1]
        index += 1
        while index < len(hard) and hard[index][1] - start <= max_chars:
            end = hard[index][1]
            index += 1
        parts.append((text[start:end], start, end))
        if index < len(hard) and overlap_sentences > 0 and index - overlap_sentences > 0:
            index -= min(overlap_sentences, index - 1)
            if hard[index][0] <= start:
                index += 1
    return parts


def _make_chunk(
    *,
    chunk_id: str,
    doc_id: str,
    doc_type: str,
    version: str,
    tenant: str,
    confidentiality: str,
    effective_from: str,
    effective_to: str,
    title: str,
    text: str,
    context: str,
    keywords: list[str],
    locator: dict[str, Any],
    chunking: str,
    char_start: int,
    char_end: int,
    source_unit: str,
    section_path: str,
    **extra: Any,
) -> Chunk:
    embed_text = f"{context}\n{text}".strip() if context else text.strip()
    return Chunk(
        chunk_id=chunk_id,
        doc_id=doc_id,
        doc_type=doc_type,
        version=version,
        tenant=tenant,
        confidentiality=confidentiality,
        clearance_rank=clearance_rank(confidentiality),
        effective_from=effective_from,
        effective_to=effective_to,
        title=title,
        text=text.strip(),
        embed_text=embed_text,
        keywords=tuple(dict.fromkeys(str(item) for item in keywords if item)),
        locator=locator,
        chunking=chunking,
        content_hash=_chunk_hash(embed_text, locator, char_start, char_end),
        char_start=char_start,
        char_end=char_end,
        source_unit=source_unit,
        section_path=section_path,
        **extra,
    )


def chunk_contract(
    record: dict[str, Any],
    *,
    tenant: str = "default",
    max_chars: int = DEFAULT_MAX_CHARS,
) -> list[Chunk]:
    """合同按「条款/表格 × 版本」切块；单条超长时按句切分并保留条款定位。"""
    contract_no = record["contract_no"]
    version = record["version"]
    doc_type = record.get("doc_type", "MAIN")
    effective_from = record.get("effective_from") or ""
    effective_to = record.get("effective_to") or ""
    confidentiality = record.get("confidentiality", "内部")
    customer_name = record.get("customer_name", "")
    flattened = flatten_contract(record)
    article_titles = {
        int(item["no"]): item.get("title", "") for item in record.get("articles", [])
    }
    clauses = list(record.get("clauses", []))
    tables = list(record.get("tables", []))
    clauses_by_no = {
        str(clause.get("clause_no") or clause.get("id")): clause for clause in clauses
    }
    doc_title = f"{contract_no} {version} {'主合同' if doc_type == 'MAIN' else '补充协议'}"
    chunks: list[Chunk] = []

    def article_of(clause_no: str) -> int:
        raw = clause_no.split(".", 1)[0]
        return int(raw) if raw.isdigit() else 0

    for clause in clauses:
        clause_no = str(clause.get("clause_no") or clause.get("id"))
        article_no = clause.get("article_no")
        if article_no is None:
            article_no = article_of(clause_no)
        article_title = clause.get("article_title") or article_titles.get(int(article_no), "")
        article_label = f"第{article_no}条 {article_title}".strip()
        body = (clause.get("text") or "").strip()
        page = clause.get("page")
        base_id = f"{contract_no}:{version}:clause:{clause_no}"
        unit_span = flattened.units.get(clause_no)
        parts = split_text_with_spans(body, max_chars)
        for part_index, (part_text, rel_start, rel_end) in enumerate(parts, start=1):
            chunk_id = base_id if len(parts) == 1 else f"{base_id}:part{part_index}"
            char_start = (unit_span[0] if unit_span else 0) + rel_start
            char_end = (unit_span[0] if unit_span else 0) + rel_end
            locator = {
                "doc_type": "contract",
                "contract_no": contract_no,
                "version": version,
                "doc_type_version": doc_type,
                "article_no": int(article_no),
                "article_title": article_title,
                "clause_no": clause_no,
                "page": page,
                "source_unit": clause_no,
                "table_caption": "",
                "parent_context": article_label,
                "part": part_index if len(parts) > 1 else None,
                "part_total": len(parts) if len(parts) > 1 else None,
                "effective_from": effective_from,
                "effective_to": effective_to,
                "char_start": char_start,
                "char_end": char_end,
            }
            chunks.append(
                _make_chunk(
                    chunk_id=chunk_id,
                    doc_id=contract_no,
                    doc_type="contract",
                    version=version,
                    tenant=tenant,
                    confidentiality=confidentiality,
                    effective_from=effective_from,
                    effective_to=effective_to,
                    title=f"{doc_title} {article_label} {clause_no}",
                    text=part_text,
                    context=f"{doc_title}｜{article_label}｜第{clause_no}条",
                    keywords=[
                        contract_no, version, clause_no, article_title, customer_name,
                        "合同", "条款",
                    ],
                    locator=locator,
                    chunking="structured",
                    char_start=char_start,
                    char_end=char_end,
                    source_unit=clause_no,
                    section_path=article_label,
                    clause_no=clause_no,
                    article_no=int(article_no),
                    article_title=article_title,
                    page=int(page) if page is not None else None,
                    contract_no=contract_no,
                )
            )

    for index, table in enumerate(tables):
        caption = table.get("caption") or f"表格 {index + 1}"
        parent_clause = table.get("_parent_clause") if table.get("_parent_clause") else None
        if parent_clause is None:
            parent_clause, _, _ = _table_parent_clause(clauses, caption, article_titles)
        parent = clauses_by_no.get(parent_clause or "")
        if parent is None and table.get("clause_no"):
            parent = clauses_by_no.get(str(table.get("clause_no")))
        parent_clause_no = (
            str(parent.get("clause_no") or parent.get("id"))
            if parent
            else table.get("clause_no")
        )
        article_no = (
            parent.get("article_no")
            if parent
            else table.get("article_no")
        )
        if article_no is None and parent_clause_no and "." in str(parent_clause_no):
            article_no = article_of(str(parent_clause_no))
        article_no = int(article_no) if article_no is not None else 0
        article_title = (
            (parent or {}).get("article_title")
            or table.get("article_title")
            or article_titles.get(article_no, "")
        )
        article_label = f"第{article_no}条 {article_title}".strip()
        parent_context = (parent or {}).get("text", "")
        rows_text = _table_rows_text(table.get("rows", []))
        body = "\n".join(part for part in (caption, rows_text) if part)
        unit_span = flattened.units.get(f"table:{caption}")
        char_start, char_end = unit_span if unit_span else (0, len(body))
        chunk_id = f"{contract_no}:{version}:table:{index}"
        locator = {
            "doc_type": "contract",
            "contract_no": contract_no,
            "version": version,
            "doc_type_version": doc_type,
            "article_no": article_no,
            "article_title": article_title,
            "clause_no": parent_clause_no,
            "page": table.get("page"),
            "source_unit": f"table:{caption}",
            "table_caption": caption,
            "parent_context": parent_context or article_label,
            "effective_from": effective_from,
            "effective_to": effective_to,
            "char_start": char_start,
            "char_end": char_end,
        }
        chunks.append(
            _make_chunk(
                chunk_id=chunk_id,
                doc_id=contract_no,
                doc_type="contract",
                version=version,
                tenant=tenant,
                confidentiality=confidentiality,
                effective_from=effective_from,
                effective_to=effective_to,
                title=f"{doc_title} {caption}",
                text=body,
                context="｜".join(
                    part
                    for part in (doc_title, article_label, parent_context, caption)
                    if part
                ),
                keywords=[
                    contract_no, version, caption, article_title, parent_clause_no or "",
                    customer_name, "合同", "表格",
                ],
                locator=locator,
                chunking="structured",
                char_start=char_start,
                char_end=char_end,
                source_unit=f"table:{caption}",
                section_path=article_label,
                clause_no=str(parent_clause_no) if parent_clause_no else None,
                article_no=article_no or None,
                article_title=article_title,
                table_caption=caption,
                page=int(table["page"]) if table.get("page") is not None else None,
                contract_no=contract_no,
            )
        )
    return chunks


def chunk_policy(doc: Any, *, max_chars: int = DEFAULT_MAX_CHARS) -> list[Chunk]:
    """制度文档按「章 → 节」切块，表格随节成块；每块带章节引用与版本区间。"""
    def get(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    policy_id = get(doc, "policy_id")
    policy_no = get(doc, "policy_no", policy_id)
    version = get(doc, "version")
    title = get(doc, "title", policy_id)
    tenant = get(doc, "tenant", "default")
    confidentiality = get(doc, "confidentiality", "内部")
    effective_from = get(doc, "effective_from") or ""
    effective_to = get(doc, "effective_to") or ""
    org_name = get(doc, "org_name", "")
    dept = get(doc, "dept", "")
    flattened = flatten_policy(doc)
    doc_title = f"{policy_no} {title} {version}".strip()
    chunks: list[Chunk] = []

    for chapter in get(doc, "chapters", ()) or ():
        chapter_no = get(chapter, "no")
        chapter_title = get(chapter, "title", "")
        for section in get(chapter, "sections", ()) or ():
            section_no = get(section, "no")
            section_title = get(section, "title", "")
            paragraphs = list(get(section, "paragraphs", ()) or ())
            body = "\n".join(paragraphs).strip()
            section_path = f"第{chapter_no}章 {chapter_title} {section_no} {section_title}".strip()
            base_id = f"{policy_id}:{version}:section:{section_no}"
            unit_span = flattened.units.get(section_no)
            # 原文区间含节标题行；正文 chunk 的区间从标题行之后起算
            heading = f"{section_no} {section_title}\n"
            body_offset = len(heading) if unit_span else 0
            parts = split_text_with_spans(body, max_chars)
            for part_index, (part_text, rel_start, rel_end) in enumerate(parts, start=1):
                chunk_id = base_id if len(parts) == 1 else f"{base_id}:part{part_index}"
                if unit_span:
                    unit_len = unit_span[1] - unit_span[0]
                    char_start = unit_span[0] + min(body_offset + rel_start, unit_len)
                    char_end = unit_span[0] + min(body_offset + rel_end, unit_len)
                else:
                    char_start, char_end = rel_start, rel_end
                locator = {
                    "doc_type": "policy",
                    "policy_id": policy_id,
                    "policy_no": policy_no,
                    "version": version,
                    "chapter_no": int(chapter_no),
                    "chapter_title": chapter_title,
                    "section_no": section_no,
                    "section_title": section_title,
                    "clause_no": None,
                    "page": None,
                    "source_unit": section_no,
                    "table_caption": "",
                    "parent_context": section_path,
                    "part": part_index if len(parts) > 1 else None,
                    "part_total": len(parts) if len(parts) > 1 else None,
                    "effective_from": effective_from,
                    "effective_to": effective_to,
                    "char_start": char_start,
                    "char_end": char_end,
                }
                chunks.append(
                    _make_chunk(
                        chunk_id=chunk_id,
                        doc_id=policy_id,
                        doc_type="policy",
                        version=version,
                        tenant=tenant,
                        confidentiality=confidentiality,
                        effective_from=effective_from,
                        effective_to=effective_to,
                        title=f"{title} {section_path}",
                        text=part_text,
                        context=f"{doc_title}｜{section_path}",
                        keywords=[
                            policy_id, policy_no, org_name, dept, section_no,
                            section_title, chapter_title, "制度",
                        ],
                        locator=locator,
                        chunking="structured",
                        char_start=char_start,
                        char_end=char_end,
                        source_unit=section_no,
                        section_path=section_path,
                        policy_id=policy_id,
                        policy_no=policy_no,
                    )
                )
            table = get(section, "table")
            if table:
                caption = get(table, "caption", "表格")
                header = list(get(table, "header", ()) or ())
                rows = [list(row) for row in (get(table, "rows", ()) or ())]
                rows_text = _table_rows_text([header, *rows] if header else rows)
                table_text = f"{caption}\n{rows_text}".strip()
                unit_key = f"table:{caption}"
                unit_span = flattened.units.get(unit_key)
                char_start, char_end = unit_span if unit_span else (0, len(table_text))
                chunk_id = f"{policy_id}:{version}:table:{section_no}"
                locator = {
                    "doc_type": "policy",
                    "policy_id": policy_id,
                    "policy_no": policy_no,
                    "version": version,
                    "chapter_no": int(chapter_no),
                    "chapter_title": chapter_title,
                    "section_no": section_no,
                    "section_title": section_title,
                    "clause_no": section_no,
                    "page": None,
                    "source_unit": unit_key,
                    "table_caption": caption,
                    "parent_context": section_path,
                    "effective_from": effective_from,
                    "effective_to": effective_to,
                    "char_start": char_start,
                    "char_end": char_end,
                }
                chunks.append(
                    _make_chunk(
                        chunk_id=chunk_id,
                        doc_id=policy_id,
                        doc_type="policy",
                        version=version,
                        tenant=tenant,
                        confidentiality=confidentiality,
                        effective_from=effective_from,
                        effective_to=effective_to,
                        title=f"{title} {caption}",
                        text=table_text,
                        context=f"{doc_title}｜{section_path}｜{caption}",
                        keywords=[
                            policy_id, policy_no, org_name, dept, section_no,
                            section_title, caption, "制度", "表格",
                        ],
                        locator=locator,
                        chunking="structured",
                        char_start=char_start,
                        char_end=char_end,
                        source_unit=unit_key,
                        section_path=section_path,
                        clause_no=section_no,
                        table_caption=caption,
                        policy_id=policy_id,
                        policy_no=policy_no,
                    )
                )
    return chunks


def fixed_window_chunks(
    flattened: FlattenedDoc,
    *,
    doc_id: str,
    doc_type: str,
    version: str,
    tenant: str,
    confidentiality: str,
    effective_from: str,
    effective_to: str,
    title: str,
    keywords: list[str] | None = None,
    contract_no: str | None = None,
    policy_id: str | None = None,
    policy_no: str | None = None,
    size: int = FIXED_WINDOW_SIZE,
    overlap: int = FIXED_WINDOW_OVERLAP,
) -> list[Chunk]:
    """朴素定长滑窗基线：不识别章节/表格边界，只带文档级与字符区间定位。"""
    text = flattened.text
    if not text.strip():
        return []
    step = max(1, size - overlap)
    chunks: list[Chunk] = []
    starts = list(range(0, max(1, len(text)), step))
    for index, start in enumerate(starts):
        if start >= len(text):
            break
        end = min(len(text), start + size)
        window = text[start:end]
        if not window.strip():
            continue
        chunk_id = f"{doc_id}:{version}:fixed:{index:04d}"
        locator = {
            "doc_type": doc_type,
            "contract_no": contract_no,
            "policy_id": policy_id,
            "policy_no": policy_no,
            "version": version,
            "clause_no": None,
            "section_no": None,
            "page": None,
            "source_unit": "",
            "table_caption": "",
            "parent_context": "",
            "effective_from": effective_from,
            "effective_to": effective_to,
            "char_start": start,
            "char_end": end,
        }
        chunks.append(
            _make_chunk(
                chunk_id=chunk_id,
                doc_id=doc_id,
                doc_type=doc_type,
                version=version,
                tenant=tenant,
                confidentiality=confidentiality,
                effective_from=effective_from,
                effective_to=effective_to,
                title=title,
                text=window,
                context=title,
                keywords=list(keywords or []),
                locator=locator,
                chunking="fixed_window",
                char_start=start,
                char_end=end,
                source_unit="",
                section_path="",
                contract_no=contract_no,
                policy_id=policy_id,
                policy_no=policy_no,
            )
        )
    return chunks


def fixed_window_contract(
    record: dict[str, Any], *, tenant: str = "default", **kwargs: Any
) -> list[Chunk]:
    flattened = flatten_contract(record)
    contract_no = record["contract_no"]
    version = record["version"]
    doc_type = record.get("doc_type", "MAIN")
    return fixed_window_chunks(
        flattened,
        doc_id=contract_no,
        doc_type="contract",
        version=version,
        tenant=tenant,
        confidentiality=record.get("confidentiality", "内部"),
        effective_from=record.get("effective_from") or "",
        effective_to=record.get("effective_to") or "",
        title=f"{contract_no} {version} {'主合同' if doc_type == 'MAIN' else '补充协议'}",
        keywords=[contract_no, version, "合同", record.get("customer_name", "")],
        contract_no=contract_no,
        **kwargs,
    )


def fixed_window_policy(doc: Any, **kwargs: Any) -> list[Chunk]:
    def get(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    flattened = flatten_policy(doc)
    policy_id = get(doc, "policy_id")
    return fixed_window_chunks(
        flattened,
        doc_id=policy_id,
        doc_type="policy",
        version=get(doc, "version"),
        tenant=get(doc, "tenant", "default"),
        confidentiality=get(doc, "confidentiality", "内部"),
        effective_from=get(doc, "effective_from") or "",
        effective_to=get(doc, "effective_to") or "",
        title=f"{get(doc, 'policy_no', policy_id)} {get(doc, 'title', policy_id)} {get(doc, 'version')}",
        keywords=[
            policy_id, get(doc, "policy_no", ""), get(doc, "org_name", ""),
            get(doc, "dept", ""), "制度",
        ],
        policy_id=policy_id,
        policy_no=get(doc, "policy_no"),
        **kwargs,
    )
