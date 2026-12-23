"""sentinelops_data_v2 corpus_v2 生成：证据文档、案例卡、指标/SOP 卡 + evidence_catalog。

只读 core 业务表与 full_events；所有标题/正文/keywords 做防泄漏设计：
- 证据文档 = 真实业务记录的原文摘要（不含机制名/族名/根因标签）；
- 案例卡 = 中性 symptom_text + 指标窗口（不含机制/族/预期证据/模板 id）；
- metric_def / sop 卡 = 目录信息，标题/正文/keywords 也不写 mechanism_id / root_cause_family / 根因文本。
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import MECHANISM_IDS
from .mechanisms import ACTIONS_BY_CODE, DRILL_PATHS, FAMILIES, MECH_BY_ID, MECHANISMS

ROOT = Path(__file__).resolve().parents[2]
AS_OF = "2026-09-30"
EXTRACTED_AT = "2026-12-21"
REF_KINDS = {
    "service_ticket": "service_ticket", "ticket_satisfaction": "ticket_satisfaction",
    "sales_order": "sales_order", "service_contract": "service_contract",
    "sales_lead": "sales_lead", "marketing_campaign": "marketing_campaign",
}


def _f(v: Any) -> float:
    return float(v) if v is not None else 0.0


def _money(v: Any) -> str:
    return f"{Decimal(str(v)):.2f}"


def _date_part(s: Any) -> str:
    return str(s)[:10]


def build_lookup(core: dict) -> dict:
    tickets_by_no = {t["ticket_no"]: t for t in core["service_ticket"]}
    tickets_by_id = {int(t["id"]): t for t in core["service_ticket"]}
    sats_by_ticket_id = {int(s["ticket_id"]): s for s in core["ticket_satisfaction"]}
    orders_by_no = {o["order_no"]: o for o in core["sales_order"]}
    contracts_by_no = {c["contract_no"]: c for c in core["service_contract"]}
    leads_by_id = {int(l["id"]): l for l in core["sales_lead"]}
    campaigns_by_id = {int(c["id"]): c for c in core["marketing_campaign"]}
    enterprises_by_id = {int(c["id"]): c for c in core["enterprise_customer"]}
    products_by_id = {int(p["id"]): p for p in core["product_package"]}
    return {
        "tickets_by_no": tickets_by_no, "tickets_by_id": tickets_by_id,
        "sats_by_ticket_id": sats_by_ticket_id, "orders_by_no": orders_by_no,
        "contracts_by_no": contracts_by_no, "leads_by_id": leads_by_id,
        "campaigns_by_id": campaigns_by_id, "enterprises_by_id": enterprises_by_id,
        "products_by_id": products_by_id,
    }


def ref_kind(ref: str) -> str:
    prefix = ref.split("#", 1)[0]
    if prefix not in REF_KINDS:
        raise ValueError(f"unknown evidence ref prefix: {ref}")
    return REF_KINDS[prefix]


def _record_for_ref(ref: str, lk: dict) -> tuple[str, dict, dict | None]:
    """返回 (kind, primary_record, secondary_record_or_None)。"""
    kind = ref_kind(ref)
    key = ref.split("#", 1)[1]
    if kind == "service_ticket":
        t = lk["tickets_by_no"].get(key)
        if not t:
            raise KeyError(ref)
        return kind, t, None
    if kind == "ticket_satisfaction":
        t = lk["tickets_by_no"].get(key)
        if not t:
            raise KeyError(ref)
        s = lk["sats_by_ticket_id"].get(int(t["id"]))
        if not s:
            raise KeyError(ref)
        return kind, t, s
    if kind == "sales_order":
        o = lk["orders_by_no"].get(key)
        if not o:
            raise KeyError(ref)
        return kind, o, None
    if kind == "service_contract":
        c = lk["contracts_by_no"].get(key)
        if not c:
            raise KeyError(ref)
        return kind, c, None
    if kind == "sales_lead":
        l = lk["leads_by_id"].get(int(key))
        if not l:
            raise KeyError(ref)
        return kind, l, None
    if kind == "marketing_campaign":
        c = lk["campaigns_by_id"].get(int(key))
        if not c:
            raise KeyError(ref)
        return kind, c, None
    raise KeyError(ref)


def evidence_attributes(ref: str, lk: dict) -> dict:
    kind, rec, sec = _record_for_ref(ref, lk)
    if kind == "service_ticket":
        t = rec
        return {
            "ticket_no": t["ticket_no"], "enterprise_id": t["enterprise_id"], "contract_id": t["contract_id"],
            "category": t["category"], "priority": t["priority"], "status": t["status"],
            "assignee_id": t["assignee_id"], "created_at": t["created_at"], "resolved_at": t["resolved_at"],
            "sla_deadline": t["sla_deadline"], "title": t["title"], "description": t["description"],
        }
    if kind == "ticket_satisfaction":
        t, s = rec, sec
        return {
            "ticket_no": t["ticket_no"], "ticket_id": t["id"], "enterprise_id": t["enterprise_id"],
            "score": s["score"], "comment": s["comment"], "created_at": s["created_at"],
            "ticket_status": t["status"], "ticket_resolved_at": t["resolved_at"],
            "ticket_sla_deadline": t["sla_deadline"], "ticket_assignee_id": t["assignee_id"],
        }
    if kind == "sales_order":
        o = rec
        return {
            "order_no": o["order_no"], "enterprise_id": o["enterprise_id"], "product_id": o["product_id"],
            "campaign_id": o["campaign_id"], "status": o["status"], "quantity": o["quantity"],
            "total_amount": _f(o["total_amount"]), "ordered_at": o["ordered_at"], "manager_id": o["manager_id"],
        }
    if kind == "service_contract":
        c = rec
        return {
            "contract_no": c["contract_no"], "enterprise_id": c["enterprise_id"], "order_id": c["order_id"],
            "start_date": c["start_date"], "end_date": c["end_date"], "amount": _f(c["amount"]),
            "status": c["status"],
        }
    if kind == "sales_lead":
        l = rec
        return {
            "lead_id": l["id"], "enterprise_id": l["enterprise_id"], "manager_id": l["manager_id"],
            "source": l["source"], "stage": l["stage"], "created_at": l["created_at"],
            "updated_at": l["updated_at"],
        }
    if kind == "marketing_campaign":
        c = rec
        return {
            "campaign_id": c["id"], "campaign_name": c["campaign_name"], "campaign_type": c["campaign_type"],
            "region": c["region"], "start_at": c["start_at"], "end_at": c["end_at"], "status": c["status"],
            "discount_rate": (None if c["discount_rate"] is None else _f(c["discount_rate"])),
        }
    raise KeyError(ref)


# ---------------------------------------------------------------------------
# evidence_catalog.jsonl
# ---------------------------------------------------------------------------

def build_evidence_catalog(full_events: list[dict], core: dict) -> list[dict]:
    lk = build_lookup(core)
    entries: list[dict] = []
    seen: set[tuple] = set()

    def add(case_id: str, split: str, mechanism_id: str | None, role: str, ref: str,
            set_index: int | None, causes: list[str]) -> None:
        key = (case_id, mechanism_id, role, ref, set_index)
        if key in seen:
            return
        seen.add(key)
        entries.append({
            "evidence_id": f"EVC-{len(entries) + 1:06d}",
            "ref": ref, "kind": ref_kind(ref), "case_id": case_id, "case_ids": [case_id],
            "mechanism_id": mechanism_id, "cause_mechanism_ids": causes, "role": role,
            "split": split, "set_index": set_index,
            "key_attributes": evidence_attributes(ref, lk),
        })

    for e in sorted(full_events, key=lambda x: int(x["case_id"].split("-")[1])):
        gt = e["ground_truth"]; ev = gt.get("evidence", {}); cid = e["case_id"]
        split = gt.get("split", "")
        cause_ids = [c["mechanism_id"] for c in gt.get("causes", [])]
        primary = gt.get("primary_mechanism_id")
        if gt.get("expected_behavior") == "AMBIGUOUS" or "ambiguous_sufficient_sets" in ev:
            for block in ev.get("ambiguous_sufficient_sets", []):
                m = block["mechanism_id"]
                for si, s in enumerate(block.get("sets", [])):
                    for ref in s:
                        add(cid, split, m, "ambiguous_sufficient", ref, si, cause_ids)
        else:
            for si, s in enumerate(ev.get("primary_sufficient_sets", [])):
                for ref in s:
                    add(cid, split, primary, "primary_sufficient", ref, si, cause_ids)
            sec_mech = cause_ids[1] if len(cause_ids) > 1 else None
            for si, s in enumerate(ev.get("secondary_sufficient_sets", [])):
                for ref in s:
                    add(cid, split, sec_mech, "secondary_sufficient", ref, si, cause_ids)
        for ref in ev.get("support_refs", []):
            add(cid, split, primary, "support", ref, None, cause_ids)
        for ref in ev.get("distractor_refs", []):
            add(cid, split, primary, "distractor", ref, None, cause_ids)
    # 确保全部 ref 可回查真实业务表
    for ent in entries:
        evidence_attributes(ent["ref"], lk)
    return entries


# ---------------------------------------------------------------------------
# corpus documents
# ---------------------------------------------------------------------------

def _doc_scope(domain: str = "*", *, region: str = "*", industry: str = "*", product_id: str = "*",
               ticket_category: str = "*", metric_names: Any = "*", valid_from: str = "2025-07-01",
               valid_to: str | None = None, metric_version: int | None = None) -> dict:
    return {
        "domain": domain, "region": region, "industry": industry, "product_id": product_id,
        "ticket_category": ticket_category, "metric_names": metric_names,
        "valid_from": valid_from, "valid_to": valid_to, "metric_version": metric_version,
    }


def _generic_guard() -> dict:
    return {
        "leakage_group": "*", "root_cause_family": "*", "variant_axis": "base", "difficulty_tier": 1,
        "origin": "project1", "split": "train", "is_generic": True, "exclude_case_ids": [],
    }


def evidence_doc_for_ref(ref: str, lk: dict) -> dict:
    kind, rec, sec = _record_for_ref(ref, lk)
    attrs = evidence_attributes(ref, lk)
    if kind == "service_ticket":
        t = rec
        title = f"工单 {t['ticket_no']}：{t['title']}"
        body = (f"工单号 {t['ticket_no']}；企业ID {t['enterprise_id']}；合同ID {t['contract_id']}；"
                f"类别 {t['category']}；优先级 {t['priority']}；处理人ID {t['assignee_id']}；状态 {t['status']}；"
                f"创建时间 {t['created_at']}；SLA 截止 {t['sla_deadline']}；解决时间 {t['resolved_at'] or '未解决'}；"
                f"标题：{t['title']}；描述：{t['description']}")
        keywords = [t["ticket_no"], t["category"], t["priority"], t["status"]]
        scope = _doc_scope("SERVICE", ticket_category=[t["category"]], valid_from=_date_part(t["created_at"]))
        payload = {"doc_id": f"EVID:{ref}@v2", "source_ref": ref, "chunk_type": "phenomenon",
                   "chunk_text": f"{t['title']}：{t['description']}", "redacted": False,
                   "valid_from": _date_part(t["created_at"]), "enterprise_id": t["enterprise_id"]}
    elif kind == "ticket_satisfaction":
        t, s = rec, sec
        title = f"满意度评价 {t['ticket_no']}（{s['score']} 分）"
        comment_text = (s["comment"] or "").rstrip("。")
        body = (f"评价记录：工单号 {t['ticket_no']}；企业ID {t['enterprise_id']}；评分 {s['score']} / 5；"
                f"评价时间 {s['created_at']}；评价内容：{comment_text}。"
                f"对应工单类别 {t['category']}；优先级 {t['priority']}；处理人ID {t['assignee_id']}；"
                f"状态 {t['status']}；解决时间 {t['resolved_at'] or '未解决'}；SLA 截止 {t['sla_deadline']}。")
        keywords = [t["ticket_no"], "满意度评价", f"{s['score']}分"]
        scope = _doc_scope("SERVICE", ticket_category=[t["category"]], valid_from=_date_part(s["created_at"]))
        payload = {"doc_id": f"EVID:{ref}@v2", "source_ref": ref, "chunk_type": "phenomenon",
                   "chunk_text": f"{t['ticket_no']} 评价 {s['score']} 分：{s['comment']}", "redacted": False,
                   "valid_from": _date_part(s["created_at"]), "enterprise_id": t["enterprise_id"]}
    elif kind == "sales_order":
        o = rec
        title = f"销售订单 {o['order_no']}（{o['status']}）"
        body = (f"订单号 {o['order_no']}；企业ID {o['enterprise_id']}；产品ID {o['product_id']}；"
                f"客户经理ID {o['manager_id']}；关联活动ID {o['campaign_id'] if o['campaign_id'] is not None else '无'}；"
                f"数量 {o['quantity']}；订单金额 {_money(o['total_amount'])} 元；状态 {o['status']}；"
                f"下单时间 {o['ordered_at']}；更新时间 {o['updated_at']}。")
        keywords = [o["order_no"], o["status"], "销售订单"]
        scope = _doc_scope("SALES", product_id=[str(o["product_id"])], valid_from=_date_part(o["ordered_at"]))
        payload = {"doc_id": f"EVID:{ref}@v2", "source_ref": ref, "chunk_type": "phenomenon",
                   "chunk_text": f"订单 {o['order_no']}，状态 {o['status']}，金额 {_money(o['total_amount'])} 元，"
                                 f"下单时间 {o['ordered_at']}，活动ID {o['campaign_id']}。",
                   "redacted": False, "valid_from": _date_part(o["ordered_at"])}
    elif kind == "service_contract":
        c = rec
        title = f"服务合同 {c['contract_no']}（{c['status']}）"
        body = (f"合同号 {c['contract_no']}；企业ID {c['enterprise_id']}；关联订单ID {c['order_id']}；"
                f"生效日期 {c['start_date']}；到期日期 {c['end_date']}；合同金额 {_money(c['amount'])} 元；"
                f"状态 {c['status']}。")
        keywords = [c["contract_no"], c["status"], "服务合同", _date_part(c["end_date"])]
        scope = _doc_scope("CONTRACT", valid_from=_date_part(c["start_date"]))
        payload = {"doc_id": f"EVID:{ref}@v2", "source_ref": ref, "chunk_type": "phenomenon",
                   "chunk_text": f"合同 {c['contract_no']}，状态 {c['status']}，{c['start_date']} 至 {c['end_date']}，"
                                 f"金额 {_money(c['amount'])} 元。",
                   "redacted": False, "valid_from": _date_part(c["start_date"])}
    elif kind == "sales_lead":
        l = rec
        title = f"销售线索 LEAD-{l['id']}（来源 {l['source']}，阶段 {l['stage']}）"
        body = (f"线索ID {l['id']}；企业ID {l['enterprise_id']}；客户经理ID {l['manager_id']}；"
                f"来源 {l['source']}；阶段 {l['stage']}；创建时间 {l['created_at']}；"
                f"更新时间 {l['updated_at']}；下次跟进时间 {l['next_follow_up_at'] or '无'}。")
        keywords = [f"LEAD-{l['id']}", l["source"], l["stage"]]
        scope = _doc_scope("SALES", valid_from=_date_part(l["created_at"]))
        payload = {"doc_id": f"EVID:{ref}@v2", "source_ref": ref, "chunk_type": "phenomenon",
                   "chunk_text": f"线索 {l['id']}，来源 {l['source']}，阶段 {l['stage']}，创建时间 {l['created_at']}。",
                   "redacted": False, "valid_from": _date_part(l["created_at"])}
    elif kind == "marketing_campaign":
        c = rec
        title = f"营销活动 {c['id']}：{c['campaign_name']}"
        body = (f"活动ID {c['id']}；活动名称 {c['campaign_name']}；类型 {c['campaign_type']}；区域 {c['region']}；"
                f"开始时间 {c['start_at']}；结束时间 {c['end_at']}；状态 {c['status']}；"
                f"折扣率 {c['discount_rate'] if c['discount_rate'] is not None else '无'}；创建时间 {c['created_at']}。")
        keywords = [str(c["id"]), c["region"], c["campaign_type"], c["status"]]
        scope = _doc_scope("SALES", region=[c["region"]], valid_from=_date_part(c["start_at"]))
        payload = {"doc_id": f"EVID:{ref}@v2", "source_ref": ref, "chunk_type": "phenomenon",
                   "chunk_text": f"活动 {c['id']} {c['campaign_name']}，区域 {c['region']}，{c['start_at']} 至 {c['end_at']}，"
                                 f"状态 {c['status']}。",
                   "redacted": False, "valid_from": _date_part(c["start_at"])}
    else:
        raise KeyError(ref)
    return {
        "id": f"EVID:{ref}@v2", "kind": "evidence_doc", "title": title, "body": body,
        "keywords": keywords, "scope": scope,
        "provenance": {"source": f"project1_{kind}", "ref": ref, "ref_type": "table_row",
                       "extracted_at": EXTRACTED_AT, "annotated_by": None, "reviewed_by": None,
                       "confidence": "high"},
        "eval_guard": _generic_guard(), "payload": payload,
    }


def _case_scope_from_event(e: dict) -> dict:
    sc = e.get("scope", {})
    scope = _doc_scope("SERVICE" if e["metric_id"] in (
        "ticket_count", "ticket_sla_breach_rate", "ticket_backlog_count", "ticket_satisfaction_avg") else (
        "CONTRACT" if e["metric_id"] in ("active_contract_amount", "contract_expiring_amount", "renewal_amount") else "SALES"),
        metric_names=[e["metric_name"]], valid_from=_date_part(e["window_start"]),
        valid_to=_date_part(e["window_end"]), metric_version=2)
    if "region" in sc:
        scope["region"] = [sc["region"]]
    if "industry" in sc:
        scope["industry"] = [sc["industry"]]
    if "product" in sc:
        scope["product_id"] = [str(sc["product"])]
    if "category" in sc:
        scope["ticket_category"] = [sc["category"]]
    return scope


def anomaly_case_doc(e: dict) -> dict:
    gt = e["ground_truth"]
    difficulty = {"easy": 1, "medium": 2, "hard": 3}.get(gt.get("difficulty_tier"), 1)
    guard = {
        "leakage_group": gt.get("leakage_group", "*"),
        "root_cause_family": gt.get("root_cause_family") or "*",
        "variant_axis": gt.get("variant_axis", "base"), "difficulty_tier": difficulty,
        "origin": "annotation", "split": gt.get("split", "test_robustness"),
        "is_generic": False, "exclude_case_ids": [],
    }
    payload = {
        "case_id": e["case_id"], "metric_id": e["metric_id"], "metric_name": e["metric_name"],
        "window_start": e["window_start"], "window_end": e["window_end"], "scope": e["scope"],
        "observed_value": e["observed_value"], "baseline_value": e["baseline_value"],
        "deviation_ratio": e["deviation_ratio"], "zscore": e["zscore"], "symptom_text": e["symptom_text"],
        "split": gt.get("split"), "variant_axis": gt.get("variant_axis"), "variant_value": gt.get("variant_value"),
        "difficulty_tier": gt.get("difficulty_tier"),
    }
    keywords = [e["case_id"], e["metric_name"]]
    for k in ("region", "industry", "category", "priority", "product"):
        if k in e.get("scope", {}):
            v = str(e["scope"][k])
            if v not in keywords:
                keywords.append(v)
    return {
        "id": f"CASE:{e['case_id']}@v2", "kind": "anomaly_case", "title": f"异常案例 {e['case_id']}",
        "body": e["symptom_text"], "keywords": keywords, "scope": _case_scope_from_event(e),
        "provenance": {"source": "annotation", "ref": f"data/baseline_v2/anomaly_events.jsonl#{e['case_id']}",
                       "ref_type": "human_annotation", "extracted_at": EXTRACTED_AT,
                       "annotated_by": "sentinelops-data-v2-generator", "reviewed_by": None,
                       "confidence": "high"},
        "eval_guard": guard, "payload": payload,
    }


def metric_def_docs(metric_catalog: list[dict]) -> list[dict]:
    docs = []
    for m in sorted(metric_catalog, key=lambda x: x["metricId"]):
        body = (f"{m['businessDefinition']} 时间维度 {m['timeDimension']}，粒度「{m['grain']}」，"
                f"聚合 {m['aggregation']}，允许维度：{', '.join(m['allowedDimensions'])}。")
        docs.append({
            "id": f"METRIC:{m['metricId']}@v2", "kind": "metric_def",
            "title": f"{m['metricName']} 指标口径", "body": body,
            "keywords": [m["metricName"], m["metricId"], "指标口径", m["aggregation"], *m["allowedDimensions"]],
            "scope": _doc_scope(m.get("domain", "*"), metric_names=[m["metricName"]], valid_from="2025-07-01",
                                metric_version=2),
            "provenance": {"source": "project1_metric", "ref": f"data/baseline_v2/catalog/metric_catalog.json#{m['metricName']}",
                           "ref_type": "sql_seed", "extracted_at": EXTRACTED_AT, "annotated_by": None,
                           "reviewed_by": None, "confidence": "high"},
            "eval_guard": _generic_guard(),
            "payload": {k: m[k] for k in ("metricId", "metricName", "domain", "definition", "businessDefinition",
                                          "grain", "aggregation", "allowedDimensions", "timeDimension",
                                          "eventTimeBasis", "unit", "version") if k in m},
        })
    return docs


def sop_docs() -> list[dict]:
    docs = []
    for m in sorted(MECHANISMS, key=lambda x: x["sop"]):
        action = m["action"]; act = ACTIONS_BY_CODE[action]
        sop_ref = m["sop"]; owner = m["owner"]
        body = (f"流程编号 {sop_ref}；责任团队 {owner}；推荐动作「{act['name']}」（{action}）。"
                f"处置要点：先核对异常窗口、影响范围与相关业务记录，保留原始证据；由 {owner} 按本流程组织处置并执行"
                f"「{act['name']}」；在 1–7 天内回看指标恢复与复发情况并记录结果，未恢复则升级复盘。"
                f"流程不要求先猜测原因，应以可回查的业务记录为准。")
        docs.append({
            "id": f"SOP:{sop_ref}@v2", "kind": "sop", "title": f"{sop_ref} 处置流程", "body": body,
            "keywords": [sop_ref, action, act["name"], owner],
            "scope": _doc_scope("*", metric_names="*", valid_from="2025-07-01"),
            "provenance": {"source": "v2_mechanism_catalog", "ref": f"data/baseline_v2/eval/mechanism_catalog.json#{sop_ref}",
                           "ref_type": "derived", "extracted_at": EXTRACTED_AT, "annotated_by": None,
                           "reviewed_by": None, "confidence": "high"},
            "eval_guard": _generic_guard(),
            "payload": {"sop_ref": sop_ref, "owner": owner, "recommended_action_codes": [action],
                        "action_names": [act["name"]]},
        })
    return docs


def build_corpus(core: dict, full_events: list[dict], evidence_catalog: list[dict],
                 metric_catalog: list[dict]) -> tuple[list[dict], dict]:
    lk = build_lookup(core)
    refs = sorted({e["ref"] for e in evidence_catalog}, key=lambda r: (ref_kind(r), r))
    ev_docs = [evidence_doc_for_ref(r, lk) for r in refs]
    case_docs = [anomaly_case_doc(e) for e in sorted(full_events, key=lambda x: int(x["case_id"].split("-")[1]))]
    metric_docs = metric_def_docs(metric_catalog)
    sops = sop_docs()
    docs = metric_docs + sops + ev_docs + case_docs
    by_kind = Counter(d["kind"] for d in docs)
    # “全部充分集 ref 都有 evidence_doc”不是常量：从事件 GT 的实际引用现算。
    required_refs: set[str] = set()
    for e in full_events:
        ev = e.get("ground_truth", {}).get("evidence", {})
        for block in ev.get("ambiguous_sufficient_sets", []):
            for s in block.get("sets", []):
                required_refs.update(s)
        for key in ("primary_sufficient_sets", "secondary_sufficient_sets"):
            for s in ev.get(key, []):
                required_refs.update(s)
    stats = {
        "total_docs": len(docs), "by_kind": dict(by_kind),
        "evidence_refs_unique": len(refs), "evidence_docs": len(ev_docs),
        "anomaly_case_docs": len(case_docs), "metric_def_docs": len(metric_docs),
        "sop_docs": len(sops),
        "evidence_catalog_rows": len(evidence_catalog),
        "evidence_catalog_unique_refs": len({e["ref"] for e in evidence_catalog}),
        "all_primary_refs_covered": required_refs <= set(refs),
        "corpus_kinds": sorted(by_kind),
    }
    return docs, stats


def leak_terms(full_events: list[dict]) -> list[str]:
    terms = list(MECHANISM_IDS) + list(FAMILIES)
    # root cause text 整句也检查（案例卡绝不应出现）
    terms += [e["ground_truth"].get("root_cause_text") for e in full_events if e["ground_truth"].get("root_cause_text")]
    return [t for t in terms if t]


def check_docs_for_leaks(docs: list[dict], full_events: list[dict]) -> list[dict]:
    """检查 evidence_doc / anomaly_case 的标题、正文、keywords 是否含 GT 标签、机制名、族名、根因文本。"""
    terms = leak_terms(full_events)
    findings = []
    for d in docs:
        if d["kind"] not in ("evidence_doc", "anomaly_case"):
            continue
        hay = "\n".join([d.get("title", ""), d.get("body", ""), " ".join(d.get("keywords", []))])
        hay_low = hay.lower()
        for t in terms:
            if t and (t in hay or t.lower() in hay_low):
                findings.append({"doc_id": d["id"], "kind": d["kind"], "term": t})
        # 粗查“需排查/根因/机制名/root_cause”
        for bad in ("需排查", "根因是", "root_cause", "mechanism_id"):
            if bad in hay:
                findings.append({"doc_id": d["id"], "kind": d["kind"], "term": bad})
    return findings
