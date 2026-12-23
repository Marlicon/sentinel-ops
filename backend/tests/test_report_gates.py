"""报告门禁单测（批次三 T020）。

门禁是导出前的最后一道闸：章节骨架、模板与口径版本、每条结论的引用、
附录的可解析性。测试既验证正常报告能通过，也验证每一种破坏都会被拦下——
否则门禁只是装饰。
"""

from __future__ import annotations

import pytest

from app.report.attribution import build_attribution_report
from app.report.evidence import resolve_evidence, resolve_ref
from app.report.gates import ReportGateError, assert_gates, failed_gates, run_gates
from app.report.monthly import build_monthly_report
from app.report.schema import (
    ATTRIBUTION_CHAPTERS,
    MONTHLY_CHAPTERS,
    Conclusion,
    citation_coverage,
)
from tests.report_fixture import GENERATED_AT, FakeContractStore, build_snapshot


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


def names(doc) -> list[str]:
    return [item.name for item in failed_gates(doc)]


def test_monthly_passes_all_gates(monthly_doc) -> None:
    assert [item.passed for item in run_gates(monthly_doc)] == [True] * 5
    assert [chapter.key for chapter in monthly_doc.chapters] == [key for key, _ in MONTHLY_CHAPTERS]
    assert monthly_doc.citation_coverage == 1.0
    assert monthly_doc.unresolved_refs == []


def test_attribution_passes_all_gates(attribution_doc) -> None:
    assert failed_gates(attribution_doc) == []
    assert [chapter.key for chapter in attribution_doc.chapters] == [
        key for key, _ in ATTRIBUTION_CHAPTERS
    ]
    assert attribution_doc.citation_coverage == 1.0
    assert attribution_doc.unresolved_refs == []


def test_attribution_rejects_case_outside_period(snapshot: dict) -> None:
    with pytest.raises(ValueError):
        build_attribution_report(snapshot, "CASE-999")


def test_every_cited_ref_is_resolved_in_appendix(monthly_doc) -> None:
    appended = {entry.ref: entry for entry in monthly_doc.evidence_appendix}
    assert set(monthly_doc.cited_refs()) == set(appended)
    for ref in monthly_doc.cited_refs():
        entry = appended[ref]
        assert entry.resolved, ref
        assert entry.locator, ref


def test_gate_detects_bare_conclusion(monthly_doc) -> None:
    monthly_doc.chapters[0].conclusions[0].evidence_refs = []
    monthly_doc.citation_coverage = citation_coverage(monthly_doc.all_conclusions())
    assert "citations" in names(monthly_doc)


def test_gate_detects_stored_coverage_drift(monthly_doc) -> None:
    monthly_doc.citation_coverage = 0.5
    assert "citations" in names(monthly_doc)


def test_gate_detects_missing_chapter(monthly_doc) -> None:
    monthly_doc.chapters.pop(1)
    assert "structure" in names(monthly_doc)


def test_gate_detects_reordered_chapters(monthly_doc) -> None:
    monthly_doc.chapters[0], monthly_doc.chapters[1] = (
        monthly_doc.chapters[1],
        monthly_doc.chapters[0],
    )
    assert "structure" in names(monthly_doc)


def test_gate_detects_template_version_drift(monthly_doc) -> None:
    monthly_doc.template_version = "v0"
    assert "template_version" in names(monthly_doc)


def test_gate_detects_missing_versions(monthly_doc) -> None:
    monthly_doc.versions.pop("corpus")
    assert "versions" in names(monthly_doc)


def test_gate_detects_unresolved_ref(snapshot: dict, monthly_doc) -> None:
    monthly_doc.chapters[0].conclusions.append(
        Conclusion(text="未经核实的说法", kind="fact", evidence_refs=["service_ticket#TK-9999"])
    )
    resolve_evidence(monthly_doc, snapshot, store=FakeContractStore())
    assert monthly_doc.unresolved_refs == ["service_ticket#TK-9999"]
    assert "appendix" in names(monthly_doc)


def test_gate_detects_appendix_gap(monthly_doc) -> None:
    dropped = monthly_doc.evidence_appendix.pop().ref
    assert "appendix" in names(monthly_doc)
    assert dropped in monthly_doc.cited_refs()


def test_gate_detects_empty_locator(monthly_doc) -> None:
    monthly_doc.evidence_appendix[0].locator = {}
    assert "appendix" in names(monthly_doc)


def test_assert_gates_raises_with_failures(monthly_doc) -> None:
    monthly_doc.citation_coverage = 0.2
    with pytest.raises(ReportGateError) as excinfo:
        assert_gates(monthly_doc)
    assert [item.name for item in excinfo.value.failures] == ["citations"]


def test_unknown_namespace_is_unresolved(snapshot: dict, monthly_doc) -> None:
    entry = resolve_ref("weather#sunny", snapshot, monthly_doc, store=FakeContractStore())
    assert entry.resolved is False
    assert entry.kind == "weather"


def test_clause_ref_refused_without_principal(snapshot: dict, monthly_doc) -> None:
    snapshot["contract_principal_configured"] = False
    entry = resolve_ref(
        "contract_clause#HT-2026-001/v1/8.2", snapshot, monthly_doc, store=FakeContractStore()
    )
    assert entry.resolved is False
