"""单异常归因报告装配（批次三 T014）。

输入是一期快照加一个案例号；合同影响章只有显式指定合同时才写，
否则只说明「未指定合同，不做赔付测算」——不猜客户、不顺手套一份合同上去。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.report.formatting import fmt_ratio, fmt_value, scope_text
from app.report.schema import (
    ATTRIBUTION_TEMPLATE_ID,
    TEMPLATE_VERSIONS,
    Block,
    Chapter,
    Conclusion,
    ReportDoc,
    citation_coverage,
)

MAX_REFS_PER_CONCLUSION = 6


def _conclusion(text: str, refs: list[str], kind: str = "fact") -> Conclusion:
    return Conclusion(
        text=text,
        kind=kind,  # type: ignore[arg-type]
        evidence_refs=list(dict.fromkeys(refs))[:MAX_REFS_PER_CONCLUSION],
    )


def _case_summary(case: dict) -> Chapter:
    blocks = [
        Block(
            kind="paragraph",
            text=(
                f"{case['case_id']} 于 {case['detected_at'][:16].replace('T', ' ')} 检出，"
                f"指标 {case['metric_name']}，范围 {scope_text(case['scope'])}。"
            ),
        ),
        Block(
            kind="table",
            title="异常概况",
            columns=["案例号", "指标", "范围", "观测值", "基线", "偏离倍数", "Z 分数"],
            rows=[[
                case["case_id"],
                case["metric_name"],
                scope_text(case["scope"]),
                fmt_ratio(case["observed_value"]),
                fmt_ratio(case["baseline_value"]),
                fmt_ratio(case["deviation_ratio"]),
                fmt_ratio(case["zscore"]),
            ]],
        ),
        Block(kind="paragraph", title="现象", text=case["symptom_text"]),
    ]
    conclusions = [_conclusion(f"{case['case_id']} 现象：{case['symptom_text']}", [case["ref"]])]
    return Chapter(key="case_summary", title="异常概述", blocks=blocks, conclusions=conclusions)


def _metric_evidence(snapshot: dict, case: dict) -> Chapter:
    catalog = snapshot["metric_catalog"].get(case["metric_id"], {})
    metric_ref = f"metric#{case['metric_id']}@v{catalog.get('version', 'unknown')}"
    series = snapshot["trends"].get(case["metric_id"], [])
    window_start = (case.get("window_start") or "")[:10]
    window_end = (case.get("window_end") or "")[:10]
    in_window = [
        point for point in series if window_start and window_end and window_start <= point["date"] <= window_end
    ]

    blocks = [
        Block(
            kind="paragraph",
            text=(
                f"指标口径：{catalog.get('definition') or '指标目录未登记'}；"
                f"聚合方式 {catalog.get('aggregation') or '—'}，口径版本 v{catalog.get('version', '—')}。"
            ),
        )
    ]
    if in_window:
        blocks.append(
            Block(
                kind="table",
                title="异常窗口内日值",
                columns=["日期", "数值"],
                rows=[[point["date"], fmt_value(point["value"])] for point in in_window],
            )
        )
    else:
        blocks.append(
            Block(
                kind="paragraph",
                text="本期快照的日序列未覆盖该异常窗口，报告不补录窗口外数据。",
            )
        )

    conclusions = [
        _conclusion(
            f"{case['metric_name']} 在 {scope_text(case['scope'])} 范围偏离基线 "
            f"{fmt_ratio(case['deviation_ratio'])} 倍。",
            [case["ref"], metric_ref],
        )
    ]
    return Chapter(key="metric_evidence", title="指标证据", blocks=blocks, conclusions=conclusions)


def _root_cause(case: dict) -> Chapter:
    family = case.get("root_cause_family")
    owner = case.get("expected_owner")
    sop = case.get("expected_sop")
    blocks = [
        Block(
            kind="paragraph",
            text=(
                f"运行时诊断根因：{family or '尚未产出'}；责任角色：{owner or '待定'}"
                + (f"；建议 SOP：{sop}。" if sop else "。")
            ),
        )
    ]
    conclusions = [
        _conclusion(
            f"{case['case_id']} 运行时诊断根因为 {family or '尚未产出'}，责任角色 {owner or '待定'}。",
            [case["ref"]],
        )
    ]
    return Chapter(key="root_cause", title="根因判定", blocks=blocks, conclusions=conclusions)


def _contract_impact(snapshot: dict, contract_no: str | None) -> Chapter:
    if not contract_no:
        return Chapter(
            key="contract_impact",
            title="合同与赔付影响",
            blocks=[Block(kind="paragraph", text="未指定合同，本章不做履约与赔付测算。")],
            conclusions=[],
        )

    item = next((c for c in snapshot["contracts"] if c["contract_no"] == contract_no), None)
    if item is None:
        return Chapter(
            key="contract_impact",
            title="合同与赔付影响",
            blocks=[Block(kind="paragraph", text=f"本期快照中没有合同 {contract_no}，本章不写履约结论。")],
            conclusions=[],
        )

    summary = item["ticket_summary"] or {}
    blocks = [
        Block(
            kind="table",
            title="合同履约",
            columns=["合同号", "客户", "本期工单", "SLA 超期", "未解决"],
            rows=[[
                item["contract_no"],
                item["customer_name"] or "—",
                str(summary.get("ticket_count", 0)),
                str(summary.get("sla_breach_count", 0)),
                str(summary.get("unresolved_count", 0)),
            ]],
        ),
        Block(
            kind="paragraph",
            title="赔付测算",
            text=f"状态 {item['penalty']['status']}：{item['penalty'].get('reason') or item['penalty'].get('message', '')}",
        ),
    ]
    conclusions = []
    refs = item["ticket_refs"][:4] + item["clause_refs"][:2]
    if refs:
        conclusions.append(
            _conclusion(
                f"{item['contract_no']} 本期工单 {summary.get('ticket_count', 0)} 单，"
                f"SLA 超期 {summary.get('sla_breach_count', 0)} 单。",
                refs,
            )
        )
    if item["clause_refs"]:
        conclusions.append(
            _conclusion(
                f"{item['contract_no']} 赔付测算状态为 {item['penalty']['status']}。",
                item["clause_refs"],
                kind="pending",
            )
        )
    return Chapter(key="contract_impact", title="合同与赔付影响", blocks=blocks, conclusions=conclusions)


def _rectification(snapshot: dict, case: dict) -> Chapter:
    items = [item for item in snapshot["rectification"] if item["case_id"] == case["case_id"]]
    if not items:
        return Chapter(
            key="rectification",
            title="整改与有效性",
            blocks=[Block(kind="paragraph", text=f"本期没有关联 {case['case_id']} 的整改单。")],
            conclusions=[],
        )
    rows = [
        [
            item["ticket_id"],
            item["status"] or "—",
            item["root_cause_label"] or "—",
            item["owner_role"] or "—",
            item["sla"]["due_at"][:16].replace("T", " "),
            item["verdict"] or "—",
        ]
        for item in items
    ]
    blocks = [
        Block(
            kind="table",
            title="关联整改单",
            columns=["整改单", "状态", "根因", "责任角色", "SLA 到期", "有效性"],
            rows=rows,
        )
    ]
    conclusions = [
        _conclusion(
            f"{item['ticket_id']} 状态 {item['status']}，有效性判定 {item['verdict'] or '未知'}。",
            [item["ref"]],
        )
        for item in items
    ]
    return Chapter(key="rectification", title="整改与有效性", blocks=blocks, conclusions=conclusions)


def build_attribution_report(
    snapshot: dict[str, Any],
    case_id: str,
    *,
    contract_no: str | None = None,
    report_id: str | None = None,
    generated_by: str = "system",
    session_id: str | None = None,
    trace_id: str | None = None,
    generated_at: str | None = None,
) -> ReportDoc:
    """按案例号装配单异常归因报告；案例不在本期快照时直接报错。"""
    case = next((item for item in snapshot["anomalies"] if item["case_id"] == case_id), None)
    if case is None:
        raise ValueError(f"case {case_id} not in snapshot period {snapshot['period']}")

    period = snapshot["period"]
    digest = snapshot["snapshot_digest"]
    chapters = [
        _case_summary(case),
        _metric_evidence(snapshot, case),
        _root_cause(case),
        _contract_impact(snapshot, contract_no),
        _rectification(snapshot, case),
    ]
    chapters.append(Chapter(key="evidence_appendix", title="证据附录"))

    doc = ReportDoc(
        report_id=report_id or f"RPT-A-{case_id}-{digest[:6]}",
        template_id=ATTRIBUTION_TEMPLATE_ID,
        template_version=TEMPLATE_VERSIONS[ATTRIBUTION_TEMPLATE_ID],
        title=f"{case_id} 异常归因报告",
        period_start=period["start"],
        period_end=period["end"],
        generated_at=generated_at or datetime.now().isoformat(timespec="seconds"),
        generated_by=generated_by,
        session_id=session_id,
        trace_id=trace_id,
        snapshot_digest=digest,
        chapters=chapters,
        versions={
            "corpus": snapshot["versions"]["corpus"],
            "metric_catalog": snapshot["versions"]["metric_catalog"],
            "contract_store": snapshot["versions"]["contract_store"],
            "snapshot_latest_date": snapshot["versions"]["snapshot_latest_date"],
        },
    )
    doc.citation_coverage = citation_coverage(doc.all_conclusions())
    return doc
