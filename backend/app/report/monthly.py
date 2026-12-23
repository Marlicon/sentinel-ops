"""月度服务监控报告装配（批次三 T014）。

装配器只做一件事：把冻结快照翻译成章节、块和结论。它不查库、不补数、不润色结论——
「报告里出现的每个数都能在快照里找到」是这一层唯一的纪律。

结论分三类：``fact`` 是快照里直接读到的，``inference`` 是由快照推导的建议，
``pending`` 是数据缺口（例如没有经确认的不可用时长，赔付只能挂起）。
三类都必须挂 ``evidence_refs``，否则门禁会判引用覆盖不足。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.report.formatting import fmt_delta, fmt_ratio, fmt_value, fmt_with_unit, scope_text
from app.report.schema import (
    MONTHLY_CHAPTERS,
    MONTHLY_TEMPLATE_ID,
    TEMPLATE_VERSIONS,
    Block,
    Chapter,
    Conclusion,
    ReportDoc,
    citation_coverage,
)

MAX_REFS_PER_CONCLUSION = 6


def _conclusion(text: str, refs: list[str], kind: str = "fact", confidence: float | None = None) -> Conclusion:
    return Conclusion(
        text=text,
        kind=kind,  # type: ignore[arg-type]
        confidence=confidence,
        evidence_refs=list(dict.fromkeys(refs))[:MAX_REFS_PER_CONCLUSION],
    )


def _chapter(key: str, title: str, blocks: list[Block], conclusions: list[Conclusion]) -> Chapter:
    return Chapter(key=key, title=title, blocks=blocks, conclusions=conclusions)


def _kpi_cards(kpis: list[dict]) -> list[dict[str, Any]]:
    return [
        {
            "label": item["label"],
            "value": fmt_value(item["value"], item["unit"]),
            "unit": item["unit"],
            "delta": fmt_delta(item["delta_ratio"]),
            "ref": item["ref"],
        }
        for item in kpis
    ]


def _executive_summary(snapshot: dict) -> Chapter:
    kpis = snapshot["kpis"]
    anomalies = snapshot["anomalies"]
    contracts = snapshot["contracts"]
    linked = [item for item in contracts if item["linked"]]
    rectifications = snapshot["rectification"]

    blocks = [
        Block(
            kind="paragraph",
            text=(
                f"本期统计区间 {snapshot['period']['start']} 至 {snapshot['period']['end']}，"
                f"覆盖 {len(kpis)} 项核心指标、{len(anomalies)} 起异常事件、"
                f"{len(linked)} 份有工单联动的合同与 {len(rectifications)} 张整改单。"
            ),
        ),
        Block(kind="kpi_cards", title="核心指标", cards=_kpi_cards(kpis)),
    ]

    conclusions: list[Conclusion] = []
    up = [item for item in kpis if isinstance(item["delta_ratio"], (int, float)) and item["delta_ratio"] > 0]
    down = [item for item in kpis if isinstance(item["delta_ratio"], (int, float)) and item["delta_ratio"] < 0]
    if up or down:
        conclusions.append(
            _conclusion(
                f"本期 {len(up)} 项指标环比上升、{len(down)} 项环比下降。",
                [item["ref"] for item in kpis],
            )
        )
    if anomalies:
        conclusions.append(
            _conclusion(
                f"本期识别异常事件 {len(anomalies)} 起，涉及指标 "
                f"{'、'.join(sorted({item['metric_name'] for item in anomalies}))}。",
                [item["ref"] for item in anomalies],
            )
        )
    return _chapter("executive_summary", "执行摘要", blocks, conclusions)


def _kpi_overview(snapshot: dict) -> Chapter:
    kpis = snapshot["kpis"]
    rows = [
        [
            item["label"],
            fmt_with_unit(item["value"], item["unit"]),
            fmt_with_unit(item["previous_value"], item["unit"]),
            fmt_delta(item["delta_ratio"]),
            f"{item['agg']} / v{item['metric_version']}" if item["metric_version"] else item["agg"],
        ]
        for item in kpis
    ]
    blocks = [
        Block(kind="kpi_cards", title="指标卡", cards=_kpi_cards(kpis)),
        Block(
            kind="table",
            title="本期与上期对比",
            columns=["指标", "本期", "上期", "环比", "口径"],
            rows=rows,
        ),
        Block(
            kind="paragraph",
            text="上期为与本期等长的紧邻时间窗；聚合口径取自指标目录，与驾驶舱一致。",
        ),
    ]
    conclusions = [
        _conclusion(
            f"{item['label']}本期 {fmt_with_unit(item['value'], item['unit'])}，"
            f"环比 {fmt_delta(item['delta_ratio'])}。",
            [item["ref"]],
        )
        for item in kpis
        if item["value"] is not None
    ]
    return _chapter("kpi_overview", "KPI 概览", blocks, conclusions)


def _incidents(snapshot: dict) -> Chapter:
    anomalies = snapshot["anomalies"]
    if not anomalies:
        return _chapter(
            "incidents",
            "异常事件与根因",
            [Block(kind="paragraph", text="本期快照中没有检出异常事件。")],
            [],
        )

    rows = [
        [
            item["detected_at"][:10],
            item["case_id"],
            item["metric_name"],
            scope_text(item["scope"]),
            fmt_ratio(item["deviation_ratio"]),
            item.get("root_cause_family") or "待研判",
            item.get("expected_owner") or "—",
        ]
        for item in anomalies
    ]
    blocks = [
        Block(
            kind="table",
            title="异常事件清单",
            columns=["检出日期", "案例号", "指标", "范围", "偏离倍数", "根因族", "责任角色"],
            rows=rows,
        ),
        Block(
            kind="bullets",
            title="现象描述",
            items=[f"{item['case_id']}：{item['symptom_text']}" for item in anomalies],
        ),
    ]
    conclusions: list[Conclusion] = []
    for item in anomalies:
        conclusions.append(
            _conclusion(f"{item['case_id']} 现象：{item['symptom_text']}", [item["ref"]])
        )
        if item.get("root_cause_family"):
            conclusions.append(
                _conclusion(
                    f"{item['case_id']} 运行时诊断根因为 {item['root_cause_family']}，"
                    f"责任角色 {item.get('expected_owner') or '待定'}。",
                    [item["ref"]],
                )
            )
    return _chapter("incidents", "异常事件与根因", blocks, conclusions)


def _contract_sla(snapshot: dict) -> Chapter:
    contracts = snapshot["contracts"]
    linked = [item for item in contracts if item["linked"]]
    unlinked = [item for item in contracts if not item["linked"]]

    blocks: list[Block] = []
    conclusions: list[Conclusion] = []

    if linked:
        rows = []
        for item in linked:
            summary = item["ticket_summary"] or {}
            rows.append([
                item["contract_no"],
                item["customer_name"] or "—",
                str(summary.get("ticket_count", 0)),
                str(summary.get("sla_breach_count", 0)),
                str(summary.get("unresolved_count", 0)),
                "、".join(ref.split("#", 1)[1] for ref in item["clause_refs"]) or "—",
            ])
        blocks.append(
            Block(
                kind="table",
                title="合同履约与工单联动",
                columns=["合同号", "客户", "本期工单", "SLA 超期", "未解决", "条款依据"],
                rows=rows,
            )
        )
    else:
        blocks.append(Block(kind="paragraph", text="本期没有与快照工单成功联动的合同。"))

    if unlinked:
        blocks.append(
            Block(
                kind="paragraph",
                text=(
                    f"另有 {len(unlinked)} 份合同在快照中找不到对应记录，"
                    "本期不参与履约统计：" + "、".join(item["contract_no"] for item in unlinked[:10]) + "。"
                ),
            )
        )

    for item in linked:
        summary = item["ticket_summary"] or {}
        refs = item["ticket_refs"][:4] + item["clause_refs"][:2]
        if not refs:
            continue
        conclusions.append(
            _conclusion(
                f"{item['contract_no']}（{item['customer_name'] or '客户未登记'}）本期工单 "
                f"{summary.get('ticket_count', 0)} 单，SLA 超期 {summary.get('sla_breach_count', 0)} 单，"
                f"未解决 {summary.get('unresolved_count', 0)} 单。",
                refs,
            )
        )

    pending = [item for item in contracts if item["penalty"]["status"] == "NOT_CALCULATED"]
    if pending:
        reason = pending[0]["penalty"]["reason"]
        blocks.append(
            Block(kind="paragraph", title="赔付测算", text=f"本期赔付未测算：{reason}。")
        )
        clause_refs = [ref for item in pending for ref in item["clause_refs"]]
        if clause_refs:
            conclusions.append(
                _conclusion(
                    f"{len(pending)} 份合同赔付金额未测算：{reason}。",
                    clause_refs,
                    kind="pending",
                )
            )

    calculated = [item for item in contracts if item["penalty"]["status"] not in {"NOT_CALCULATED"}]
    for item in calculated:
        penalty = item["penalty"]
        blocks.append(
            Block(
                kind="paragraph",
                title=f"{item['contract_no']} 赔付测算",
                text=f"状态 {penalty['status']}：{penalty.get('message', '')}",
            )
        )
        if item["clause_refs"]:
            conclusions.append(
                _conclusion(
                    f"{item['contract_no']} 赔付测算状态为 {penalty['status']}。",
                    item["clause_refs"],
                    kind="pending" if penalty["status"] != "OK" else "fact",
                )
            )

    if not snapshot.get("contract_principal_configured"):
        blocks.append(
            Block(
                kind="paragraph",
                text="合同演示授权未配置，本章不含合同条款引用与赔付测算。",
            )
        )

    return _chapter("contract_sla", "合同 SLA 履约与赔付风险", blocks, conclusions)


def _rectification(snapshot: dict) -> Chapter:
    items = snapshot["rectification"]
    if not items:
        return _chapter(
            "rectification",
            "整改进展",
            [Block(kind="paragraph", text="本期没有新建整改单。")],
            [],
        )

    rows = [
        [
            item["ticket_id"],
            item["case_id"] or "—",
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
            title="整改单与有效性判定",
            columns=["整改单", "案例", "状态", "根因", "责任角色", "SLA 到期", "有效性"],
            rows=rows,
        ),
        Block(
            kind="paragraph",
            text="有效性按结果验证、业务确认、归因一致、标注完整四道闸门判定；任一未过即判无效。",
        ),
    ]
    conclusions = [
        _conclusion(
            f"{item['ticket_id']}（{item['case_id'] or '无关联案例'}）状态 {item['status']}，"
            f"有效性判定 {item['verdict'] or '未知'}"
            + (f"，未通过闸门：{'、'.join(item['failure_categories'])}。" if item["failure_categories"] else "。"),
            [item["ref"]],
        )
        for item in items
    ]
    return _chapter("rectification", "整改进展", blocks, conclusions)


def _next_month(snapshot: dict) -> Chapter:
    anomalies = snapshot["anomalies"]
    rectifications = snapshot["rectification"]
    contracts = snapshot["contracts"]

    items: list[str] = []
    conclusions: list[Conclusion] = []

    families: dict[str, list[dict]] = {}
    for anomaly in anomalies:
        family = anomaly.get("root_cause_family")
        if family:
            families.setdefault(family, []).append(anomaly)
    for family, group in sorted(families.items()):
        owner = group[0].get("expected_owner") or "待定"
        items.append(
            f"复核 {family} 根因族（责任角色 {owner}）涉及的 {len(group)} 起异常是否闭环。"
        )
        conclusions.append(
            _conclusion(
                f"建议优先复核 {family} 根因族涉及的 {len(group)} 起异常。",
                [item["ref"] for item in group],
                kind="inference",
            )
        )

    ineffective = [item for item in rectifications if item["verdict"] == "ineffective"]
    if ineffective:
        items.append(
            "对判定无效的整改单补齐未通过闸门："
            + "、".join(item["ticket_id"] for item in ineffective[:5])
            + "。"
        )
        conclusions.append(
            _conclusion(
                f"{len(ineffective)} 张整改单有效性判定未通过，需要补齐证据后重判。",
                [item["ref"] for item in ineffective],
                kind="inference",
            )
        )

    pending = [item for item in contracts if item["penalty"]["status"] == "NOT_CALCULATED"]
    clause_refs = [ref for item in pending for ref in item["clause_refs"]]
    if pending:
        items.append("补齐经确认的系统不可用分钟数后重算本期赔付，避免用 SLA 超时替代不可用时长。")
        if clause_refs:
            conclusions.append(
                _conclusion(
                    "补齐不可用时长后，可按已定位的赔付条款重算本期赔付。",
                    clause_refs,
                    kind="inference",
                )
            )

    if not items:
        items.append("本期没有需要跟进的事项。")

    return _chapter(
        "next_month",
        "下月建议",
        [Block(kind="bullets", title="建议事项", items=items)],
        conclusions,
    )


def build_monthly_report(
    snapshot: dict[str, Any],
    *,
    report_id: str | None = None,
    generated_by: str = "system",
    session_id: str | None = None,
    trace_id: str | None = None,
    generated_at: str | None = None,
) -> ReportDoc:
    """把一期快照装配成月度报告。附录由 ``report.evidence`` 填充。"""
    period = snapshot["period"]
    digest = snapshot["snapshot_digest"]
    builders = {
        "executive_summary": _executive_summary,
        "kpi_overview": _kpi_overview,
        "incidents": _incidents,
        "contract_sla": _contract_sla,
        "rectification": _rectification,
        "next_month": _next_month,
    }
    chapters = [
        builders[key](snapshot) if key in builders else Chapter(key=key, title=title)
        for key, title in MONTHLY_CHAPTERS
    ]
    doc = ReportDoc(
        report_id=report_id or f"RPT-M-{period['end'].replace('-', '')}-{digest[:6]}",
        template_id=MONTHLY_TEMPLATE_ID,
        template_version=TEMPLATE_VERSIONS[MONTHLY_TEMPLATE_ID],
        title=f"{period['start']} 至 {period['end']} 服务监控月报",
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
