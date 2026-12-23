"""报告门禁（批次三 T020）。

导出门禁回答一个问题：这份报告能不能发出去。能发的标准是硬性的——
章节骨架没缺没乱、每条结论都挂得住引用、每条引用都能在附录里落成可定位条目、
模板与口径版本都记全。任一条不满足就拒绝导出，而不是让一份带着悬空引用的
报告流到客户手里。

门禁只读 ``ReportDoc``，不查库、不重算业务：快照在采集时就冻结了，
门禁看的是「冻结后的文档是否自洽」，重新检索只会把结果和报告对不上。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.report.schema import TEMPLATE_VERSIONS, ReportDoc, chapters_for, citation_coverage


class ReportGateError(AssertionError):
    """门禁未通过。测试里直接抛，生产路径由调用方转成 409。"""

    def __init__(self, failures: list[GateResult]) -> None:
        self.failures = failures
        super().__init__("; ".join(f"{item.name}: {item.detail}" for item in failures))


@dataclass
class GateResult:
    name: str
    passed: bool
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)


def check_structure(doc: ReportDoc) -> GateResult:
    """章节骨架：键与顺序必须与模板一致，缺章/多章/乱序都算失败。"""
    try:
        expected = [key for key, _ in chapters_for(doc.template_id)]
    except ValueError as exc:
        return GateResult("structure", False, str(exc))
    actual = [chapter.key for chapter in doc.chapters]
    if actual != expected:
        return GateResult(
            "structure",
            False,
            f"章节与模板 {doc.template_id} 不一致",
            {"expected": expected, "actual": actual},
        )
    return GateResult("structure", True, data={"chapters": len(actual)})


def check_template_version(doc: ReportDoc) -> GateResult:
    expected = TEMPLATE_VERSIONS.get(doc.template_id)
    if expected is None:
        return GateResult("template_version", False, f"未知模板 {doc.template_id}")
    if doc.template_version != expected:
        return GateResult(
            "template_version",
            False,
            f"模板版本 {doc.template_version} 与当前登记的 {expected} 不一致",
        )
    return GateResult("template_version", True)


def check_versions(doc: ReportDoc) -> GateResult:
    """语料/口径/合同库/快照日期四个版本必须记全，否则无法回溯这份报告的数字来源。"""
    required = ("corpus", "metric_catalog", "contract_store", "snapshot_latest_date")
    missing = [key for key in required if not doc.versions.get(key)]
    if missing:
        return GateResult("versions", False, f"缺少版本信息：{'、'.join(missing)}", {"missing": missing})
    return GateResult("versions", True)


def check_citations(doc: ReportDoc) -> GateResult:
    """每条结论都要有引用支撑：覆盖率必须为 1.0，且以重算值为准（不信任存的值）。"""
    conclusions = doc.all_conclusions()
    coverage = citation_coverage(conclusions)
    bare = [
        f"{chapter.key}#{index}: {conclusion.text[:40]}"
        for chapter in doc.chapters
        for index, conclusion in enumerate(chapter.conclusions)
        if not conclusion.evidence_refs
    ]
    if bare:
        return GateResult(
            "citations",
            False,
            f"{len(bare)} 条结论没有证据引用",
            {"bare": bare, "coverage": coverage},
        )
    if abs(doc.citation_coverage - coverage) > 1e-6:
        return GateResult(
            "citations",
            False,
            f"引用覆盖率 {doc.citation_coverage} 与重算值 {coverage} 不一致",
            {"stored": doc.citation_coverage, "recomputed": coverage},
        )
    return GateResult("citations", True, data={"coverage": coverage, "conclusions": len(conclusions)})


def check_appendix(doc: ReportDoc) -> GateResult:
    """附录必须覆盖全部被引用的引用，且每条都能解析成定位信息。"""
    cited = doc.cited_refs()
    appended = {entry.ref for entry in doc.evidence_appendix}
    missing = [ref for ref in cited if ref not in appended]
    if missing:
        return GateResult("appendix", False, f"附录缺少 {len(missing)} 条引用", {"missing": missing})

    unresolved = [entry.ref for entry in doc.evidence_appendix if not entry.resolved]
    if unresolved or doc.unresolved_refs:
        refs = list(dict.fromkeys(unresolved + list(doc.unresolved_refs)))
        return GateResult("appendix", False, f"{len(refs)} 条引用无法解析", {"unresolved": refs})

    empty = [entry.ref for entry in doc.evidence_appendix if not entry.locator]
    if empty:
        return GateResult("appendix", False, f"{len(empty)} 条引用没有定位信息", {"empty": empty})
    return GateResult("appendix", True, data={"entries": len(doc.evidence_appendix)})


GATES = (
    check_structure,
    check_template_version,
    check_versions,
    check_citations,
    check_appendix,
)


def run_gates(doc: ReportDoc) -> list[GateResult]:
    return [gate(doc) for gate in GATES]


def failed_gates(doc: ReportDoc) -> list[GateResult]:
    return [result for result in run_gates(doc) if not result.passed]


def assert_gates(doc: ReportDoc) -> None:
    failures = failed_gates(doc)
    if failures:
        raise ReportGateError(failures)
