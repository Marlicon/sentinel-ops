"""证据解析与附录（批次三 T015）。

报告里的每个引用都要能在附录里落成一条人能核对的定位：指标口径版本、异常案例、
工单、合同条款页码、整改单。解析不到就进 ``unresolved_refs``——门禁会因此判失败，
而不是让一条悬空引用跟着报告发出去。

解析只读冻结快照和合同库，不重新检索：引用是采集时按 ACL 取到的，
附录只负责把同一批引用翻译成定位信息。
"""

from __future__ import annotations

from typing import Any

from app.contracts import service as contract_service
from app.report.schema import EvidenceEntry, ReportDoc, citation_coverage

MAX_LABEL_TEXT = 60


def _clip(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= MAX_LABEL_TEXT else text[:MAX_LABEL_TEXT] + "…"


def _entry(ref: str, kind: str, label: str, locator: dict[str, Any], resolved: bool = True) -> EvidenceEntry:
    return EvidenceEntry(ref=ref, kind=kind, label=label, locator=locator, resolved=resolved)


def _unresolved(ref: str, kind: str, reason: str) -> EvidenceEntry:
    return _entry(ref, kind, f"未解析：{reason}", {"reason": reason}, resolved=False)


def _resolve_metric(ref: str, body: str, snapshot: dict) -> EvidenceEntry:
    metric_id, _, version = body.partition("@v")
    meta = snapshot["metric_catalog"].get(metric_id)
    if meta is None:
        return _unresolved(ref, "metric", f"指标目录中没有 {metric_id}")
    if str(meta.get("version")) != version:
        return _unresolved(
            ref, "metric", f"口径版本不一致：引用 v{version}，目录为 v{meta.get('version')}"
        )
    return _entry(
        ref,
        "metric",
        f"{meta.get('name') or metric_id}（v{meta.get('version')}）",
        {
            "metric_id": metric_id,
            "version": meta.get("version"),
            "aggregation": meta.get("aggregation"),
            "definition": meta.get("definition"),
            "owner": meta.get("owner"),
            "source": (
        "data/baseline_v2/catalog/metric_catalog.json"
                if snapshot.get("metric_source", "snapshot") == "snapshot"
                else "project_one:metric_catalog"
            ),
        },
    )


def _resolve_anomaly(ref: str, body: str, snapshot: dict) -> EvidenceEntry:
    case = next((item for item in snapshot["anomalies"] if item["case_id"] == body), None)
    if case is None:
        return _unresolved(ref, "anomaly", f"本期快照中没有案例 {body}")
    return _entry(
        ref,
        "anomaly",
        f"{case['case_id']} {case['metric_name']} {case['detected_at'][:10]}",
        {
            "case_id": case["case_id"],
            "detected_at": case["detected_at"],
            "metric_id": case["metric_id"],
            "scope": case["scope"],
            "root_cause_family": case.get("root_cause_family"),
            "diagnosis_source": case.get("diagnosis_source", "pending"),
            "source": (
        "data/baseline_v2/runtime_anomalies.jsonl"
                if snapshot.get("anomaly_source", "snapshot") == "snapshot"
                else "project_one:runtime_anomalies"
            ),
        },
    )


def _resolve_ticket(ref: str, body: str, snapshot: dict) -> EvidenceEntry:
    for contract in snapshot["contracts"]:
        for ticket in contract["tickets"]:
            if ticket["ticket_no"] == body:
                return _entry(
                    ref,
                    "service_ticket",
                    f"{ticket['ticket_no']}（{contract['contract_no']}）{ticket['created_at'][:10]}",
                    {
                        "ticket_no": ticket["ticket_no"],
                        "contract_no": contract["contract_no"],
                        "created_at": ticket["created_at"],
                        "status": ticket["status"],
                        "priority": ticket["priority"],
                        "sla_state": ticket["sla_state"],
                        "source": (
        "data/baseline_v2/sentinelops_data_v2.sqlite:service_ticket"
                            if snapshot.get("contract_source", "snapshot") == "snapshot"
                            else "project_one:service_ticket"
                        ),
                    },
                )
    return _unresolved(ref, "service_ticket", f"本期快照中没有工单 {body}")


def _resolve_clause(ref: str, body: str, snapshot: dict, store) -> EvidenceEntry:
    parts = body.split("/")
    if len(parts) != 3:
        return _unresolved(ref, "contract_clause", "引用格式应为 contract_clause#合同号/版本/条款号")
    contract_no, version, clause_no = parts
    if not snapshot.get("contract_principal_configured"):
        return _unresolved(ref, "contract_clause", "合同演示授权未配置，不解析条款引用")
    if store is None:
        return _unresolved(ref, "contract_clause", "合同库不可用")
    clause = store.get_clause(contract_no, version, clause_no)
    if clause is None:
        return _unresolved(ref, "contract_clause", f"合同库中没有 {contract_no} {version} 第 {clause_no} 条")
    return _entry(
        ref,
        "contract_clause",
        f"{contract_no} {version} 第 {clause_no} 条：{_clip(clause.get('text', ''))}",
        {
            "contract_no": contract_no,
            "version": version,
            "clause_no": clause_no,
            "page": clause.get("page"),
            "article_title": clause.get("article_title"),
            "confidentiality": clause.get("confidentiality"),
        "source": "data/runtime_v2/contracts.sqlite:contract_clause",
        },
    )


def _resolve_rectification(ref: str, body: str, snapshot: dict) -> EvidenceEntry:
    item = next((row for row in snapshot["rectification"] if row["ticket_id"] == body), None)
    if item is None:
        return _unresolved(ref, "rectification", f"本期快照中没有整改单 {body}")
    return _entry(
        ref,
        "rectification",
        f"{item['ticket_id']}（{item['case_id'] or '无关联案例'}）{item['status']}",
        {
            "ticket_id": item["ticket_id"],
            "case_id": item["case_id"],
            "status": item["status"],
            "created_at": item["created_at"],
            "verdict": item["verdict"],
            "source": "data/actions.db:rectification_ticket",
        },
    )


def _resolve_process(ref: str, kind: str, doc: ReportDoc) -> EvidenceEntry:
    if not (doc.session_id or doc.trace_id):
        return _unresolved(ref, kind, "报告未关联会话或链路，过程引用无法定位")
    return _entry(
        ref,
        kind,
        f"过程引用（会话 {doc.session_id or '—'}）",
        {
            "session_id": doc.session_id,
            "trace_id": doc.trace_id,
            "ref": ref,
            "source": "会话检查点",
        },
    )


def resolve_ref(ref: str, snapshot: dict, doc: ReportDoc, *, store=None) -> EvidenceEntry:
    """单条引用 → 附录条目。未知命名空间一律判未解析，不做乐观兜底。"""
    kind, _, body = ref.partition("#")
    if not body:
        return _unresolved(ref, kind or "unknown", "引用缺少主体")
    if kind == "metric":
        return _resolve_metric(ref, body, snapshot)
    if kind == "anomaly":
        return _resolve_anomaly(ref, body, snapshot)
    if kind == "service_ticket":
        return _resolve_ticket(ref, body, snapshot)
    if kind == "contract_clause":
        return _resolve_clause(ref, body, snapshot, store)
    if kind == "rectification":
        return _resolve_rectification(ref, body, snapshot)
    if kind in {"plan", "trace", "result"}:
        return _resolve_process(ref, kind, doc)
    return _unresolved(ref, kind, f"不支持的引用命名空间 {kind}")


def resolve_evidence(doc: ReportDoc, snapshot: dict, *, store=None) -> ReportDoc:
    """填充附录并回写未解析引用；返回同一个 doc 便于链式调用。"""
    if store is None:
        store = contract_service.get_store()
    entries = [resolve_ref(ref, snapshot, doc, store=store) for ref in doc.cited_refs()]
    doc.evidence_appendix = entries
    doc.unresolved_refs = [entry.ref for entry in entries if not entry.resolved]
    doc.citation_coverage = citation_coverage(doc.all_conclusions())
    return doc
