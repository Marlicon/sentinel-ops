"""Markdown 渲染（批次三 T016）。

纯 Python 排版，不引模板引擎：报告结构是固定的七章，模板语言只会多一层
「改这里会不会影响那里」的隐患，而且两个渲染器必须逐块对齐，手写反而更可控。
输出只依赖 ``ReportDoc``，同一份 doc 渲染结果逐字节相同，golden-file 测试才站得住。
"""

from __future__ import annotations

from app.report.schema import Block, Chapter, Conclusion, EvidenceEntry, ReportDoc

KIND_LABELS = {"fact": "事实", "inference": "推断", "pending": "待补"}


def _cell(value: object) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _table(columns: list[str], rows: list[list[str]]) -> list[str]:
    lines = [
        "| " + " | ".join(_cell(column) for column in columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    for row in rows:
        cells = [_cell(item) for item in row]
        cells += [""] * (len(columns) - len(cells))
        lines.append("| " + " | ".join(cells[: len(columns)]) + " |")
    return lines


def _block(block: Block) -> list[str]:
    lines: list[str] = []
    if block.title:
        lines.append(f"**{block.title}**")
        lines.append("")
    if block.kind == "paragraph":
        lines.append(block.text or "")
    elif block.kind == "bullets":
        lines.extend(f"- {item}" for item in block.items)
    elif block.kind == "kpi_cards":
        for card in block.cards:
            unit = card.get("unit", "")
            value = card.get("value", "—")
            value_text = f"{value}{unit}" if unit == "%" else f"{value} {unit}".strip()
            lines.append(f"- **{card.get('label', '')}**：{value_text}（环比 {card.get('delta', '—')}）")
    elif block.kind == "table":
        lines.extend(_table(block.columns, block.rows))
    if block.source_ref:
        lines.append("")
        lines.append(f"数据来源：`{block.source_ref}`")
    lines.append("")
    return lines


def _conclusion(conclusion: Conclusion) -> str:
    label = KIND_LABELS.get(conclusion.kind, conclusion.kind)
    refs = "、".join(f"`{ref}`" for ref in conclusion.evidence_refs)
    suffix = f"（依据：{refs}）" if refs else "（无依据）"
    return f"- [{label}] {conclusion.text}{suffix}"


def _chapter(index: int, chapter: Chapter) -> list[str]:
    lines = [f"## {index}. {chapter.title}", ""]
    for block in chapter.blocks:
        lines.extend(_block(block))
    if chapter.conclusions:
        lines.append("**结论**")
        lines.append("")
        lines.extend(_conclusion(item) for item in chapter.conclusions)
        lines.append("")
    return lines


LOCATOR_LABELS: tuple[tuple[str, str], ...] = (
    ("source", "来源"),
    ("page", "页"),
    ("version", "版本"),
    ("created_at", "创建"),
    ("detected_at", "检出"),
)


def _locator_text(entry: EvidenceEntry) -> str:
    """附录定位写成「来源=…，页=7」，读者不用猜第二列那个 7 是什么。"""
    locator = entry.locator
    parts = [
        f"{label}={locator[key]}"
        for key, label in LOCATOR_LABELS
        if locator.get(key) not in (None, "")
    ]
    return "，".join(parts) or "—"


def _appendix(entries: list[EvidenceEntry]) -> list[str]:
    lines = ["## 附录：证据索引", ""]
    if not entries:
        lines.append("本报告没有引用。")
        lines.append("")
        return lines
    rows = [
        [
            f"`{entry.ref}`",
            entry.kind,
            entry.label,
            _locator_text(entry),
            "是" if entry.resolved else "否",
        ]
        for entry in entries
    ]
    lines.extend(_table(["引用", "类型", "说明", "定位", "已解析"], rows))
    lines.append("")
    return lines


def _header(doc: ReportDoc) -> list[str]:
    versions = "，".join(f"{key}={value}" for key, value in sorted(doc.versions.items()))
    lines = [
        f"# {doc.title}",
        "",
        f"- 报告号：`{doc.report_id}`",
        f"- 模板：{doc.template_id} {doc.template_version}",
        f"- 统计区间：{doc.period_start or '—'} 至 {doc.period_end or '—'}",
        f"- 生成时间：{doc.generated_at}（{doc.generated_by}）",
        f"- 快照指纹：`{doc.snapshot_digest}`",
        f"- 引用覆盖率：{doc.citation_coverage:.0%}",
    ]
    if doc.session_id:
        lines.append(f"- 会话：`{doc.session_id}`")
    if doc.trace_id:
        lines.append(f"- 链路：`{doc.trace_id}`")
    if versions:
        lines.append(f"- 版本：{versions}")
    lines.append("")
    return lines


def render_markdown(doc: ReportDoc) -> str:
    """ReportDoc → Markdown 文本。附录单独成章，不占正文编号。"""
    lines = _header(doc)
    body = [chapter for chapter in doc.chapters if chapter.key != "evidence_appendix"]
    for index, chapter in enumerate(body, start=1):
        lines.extend(_chapter(index, chapter))
    lines.extend(_appendix(doc.evidence_appendix))
    if doc.unresolved_refs:
        lines.append("## 未解析引用")
        lines.append("")
        lines.extend(f"- `{ref}`" for ref in doc.unresolved_refs)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
