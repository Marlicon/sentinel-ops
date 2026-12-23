"""会话内报告卡片的统一载荷（报告正文仍以 /reports 为准）。"""

from __future__ import annotations

from typing import Any


def report_card_payload(doc: Any) -> dict[str, Any]:
    chapters = []
    for chapter in doc.chapters:
        if chapter.key == "evidence_appendix":
            continue
        lead = next((b.text for b in chapter.blocks if b.kind == "paragraph" and b.text), "")
        chapters.append({
            "key": chapter.key,
            "title": chapter.title,
            "summary": lead[:160],
            "conclusion_count": len(chapter.conclusions),
        })
    conclusions = doc.all_conclusions()
    return {
        "report_id": doc.report_id,
        "template_id": doc.template_id,
        "template_version": doc.template_version,
        "title": doc.title,
        "period_start": doc.period_start,
        "period_end": doc.period_end,
        "snapshot_digest": doc.snapshot_digest,
        "citation_coverage": doc.citation_coverage,
        "unresolved_refs": list(doc.unresolved_refs),
        "conclusion_count": len(conclusions),
        "chapters": chapters,
        "highlights": [c.text for c in conclusions if c.kind == "fact"][:3],
        "export_formats": ["docx", "markdown"],
        "detail_url": f"/api/v1/reports/{doc.report_id}",
    }
