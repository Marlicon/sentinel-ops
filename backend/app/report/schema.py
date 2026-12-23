"""报告结构化 schema（批次三 T013）。

报告只描述「冻结快照里有什么」，渲染器不再查库：章节、块、结论三层，
每条结论必须挂 ``evidence_refs``，附录负责把引用解析成可定位条目。
``snapshot_digest`` 覆盖快照全量（不含采集时刻），同一快照重导出逐字节稳定。

模板版本与快照版本分开记：模板改了要能看出旧报告是按哪一版排的。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

ConclusionKind = Literal["fact", "inference", "pending"]
BlockKind = Literal["paragraph", "table", "kpi_cards", "bullets"]

MONTHLY_TEMPLATE_ID = "monthly_service"
ATTRIBUTION_TEMPLATE_ID = "single_attribution"

# 月度服务监控报告的七章，顺序即文档顺序（v2 §4）
MONTHLY_CHAPTERS: tuple[tuple[str, str], ...] = (
    ("executive_summary", "执行摘要"),
    ("kpi_overview", "KPI 概览"),
    ("incidents", "异常事件与根因"),
    ("contract_sla", "合同 SLA 履约与赔付风险"),
    ("rectification", "整改进展"),
    ("next_month", "下月建议"),
    ("evidence_appendix", "证据附录"),
)

# 单异常归因报告的六章：比月度少掉全局 KPI，多出根因与影响
ATTRIBUTION_CHAPTERS: tuple[tuple[str, str], ...] = (
    ("case_summary", "异常概述"),
    ("metric_evidence", "指标证据"),
    ("root_cause", "根因判定"),
    ("contract_impact", "合同与赔付影响"),
    ("rectification", "整改与有效性"),
    ("evidence_appendix", "证据附录"),
)

TEMPLATE_VERSIONS: dict[str, str] = {
    MONTHLY_TEMPLATE_ID: "v1",
    ATTRIBUTION_TEMPLATE_ID: "v1",
}


def chapters_for(template_id: str) -> tuple[tuple[str, str], ...]:
    """模板 → 章节骨架。未知模板直接报错，避免渲染出一份缺章的报告。"""
    if template_id == MONTHLY_TEMPLATE_ID:
        return MONTHLY_CHAPTERS
    if template_id == ATTRIBUTION_TEMPLATE_ID:
        return ATTRIBUTION_CHAPTERS
    raise ValueError(f"unknown report template: {template_id}")


class Conclusion(BaseModel):
    """一条可被质疑的结论：说什么、凭什么、有多确定。"""

    text: str
    kind: ConclusionKind = "fact"
    confidence: float | None = None
    evidence_refs: list[str] = Field(default_factory=list)


class Block(BaseModel):
    """章节正文块。四种形态够用：段落、表格、指标卡、要点。"""

    kind: BlockKind
    title: str | None = None
    text: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)
    items: list[str] = Field(default_factory=list)
    cards: list[dict[str, Any]] = Field(default_factory=list)
    source_ref: str | None = Field(default=None, description="整块数据的来源引用")


class Chapter(BaseModel):
    key: str
    title: str
    blocks: list[Block] = Field(default_factory=list)
    conclusions: list[Conclusion] = Field(default_factory=list)


class EvidenceEntry(BaseModel):
    """附录条目：引用 → 人能核对的定位。"""

    ref: str
    kind: str
    label: str
    locator: dict[str, Any] = Field(default_factory=dict)
    resolved: bool = True


class ReportDoc(BaseModel):
    report_id: str
    template_id: str
    template_version: str
    title: str
    period_start: str | None = None
    period_end: str | None = None
    generated_at: str
    generated_by: str
    session_id: str | None = None
    trace_id: str | None = None
    snapshot_digest: str
    chapters: list[Chapter]
    evidence_appendix: list[EvidenceEntry] = Field(default_factory=list)
    unresolved_refs: list[str] = Field(default_factory=list)
    versions: dict[str, str] = Field(default_factory=dict)
    citation_coverage: float = 0.0

    def all_conclusions(self) -> list[Conclusion]:
        return [item for chapter in self.chapters for item in chapter.conclusions]

    def cited_refs(self) -> list[str]:
        """结论与块引用到的全部引用，去重且保持首次出现顺序。"""
        refs: list[str] = []
        for chapter in self.chapters:
            for block in chapter.blocks:
                if block.source_ref:
                    refs.append(block.source_ref)
            for conclusion in chapter.conclusions:
                refs.extend(conclusion.evidence_refs)
        return list(dict.fromkeys(refs))


def citation_coverage(conclusions: list[Conclusion]) -> float:
    """有引用支撑的结论占比；没有结论时记 1.0（空报告不制造红灯）。"""
    if not conclusions:
        return 1.0
    covered = sum(1 for item in conclusions if item.evidence_refs)
    return round(covered / len(conclusions), 4)
