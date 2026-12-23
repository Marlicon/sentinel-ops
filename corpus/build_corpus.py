"""合成统一语料信封：source + annotations + 异常事件 → generated/corpus.jsonl。

对应 L2 §6.3 构建第一步。六类语料：
  metric_def / dimension_node / anomaly_case / sop / owner_policy / evidence_doc
每个 anomaly_case 的 leakage_group=case_id，root_cause_family 来自 ground truth；
按族生成 splits.yaml 供 leave-one-root-cause-out 使用。

运行：python corpus/build_corpus.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.corpus import (
    CorpusDoc,
    CorpusKind,
    CorpusProvenance,
    CorpusScope,
    EvalGuard,
)
from app.common import data_paths

CORPUS = ROOT / "corpus"
SOURCE = CORPUS / "source"
ANN = CORPUS / "annotations"
GENERATED = CORPUS / "generated"
DATA = ROOT / "data"
EXTRACTED_AT = "2026-12-21"
VERSION = 1

TIER_MAP = {"easy": 1, "medium": 2, "hard": 3}


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def generic_guard() -> dict:
    return {
        "leakage_group": "*", "root_cause_family": "*", "variant_axis": "base",
        "difficulty_tier": 1, "origin": "project1", "split": "train",
        "is_generic": True, "exclude_case_ids": [],
    }


def build_metric_defs(disambig: dict) -> list[CorpusDoc]:
    docs = []
    for row in read_jsonl(SOURCE / "metrics.jsonl"):
        name = row["metric_name"]
        notes = next((m for m in disambig.get("metrics", []) if m["metric_name"] == name), {})
        docs.append(
            CorpusDoc(
                id=f"METRIC:{name}@v{VERSION}",
                kind=CorpusKind.METRIC_DEF,
                title=f"{name} 指标口径",
                body=f"{row['business_definition']} 时间维度 {row['time_dimension']}，粒度「{row['grain']}」。",
                keywords=[name, row["domain"], row["time_dimension"], *row["allowed_dimensions"]],
                scope=CorpusScope(domain=row["domain"], metric_names=[name], metric_version=row["version"]),
                provenance=CorpusProvenance(
                    source="project1_metric", ref=row["provenance_ref"], ref_type="sql_seed",
                    extracted_at=EXTRACTED_AT, confidence="high",
                ),
                eval_guard=EvalGuard(**generic_guard()),
                payload={
                    "metric_name": name,
                    "business_definition": row["business_definition"],
                    "grain": row["grain"],
                    "time_dimension": row["time_dimension"],
                    "aggregation": row.get("aggregation", "sum"),
                    "aggregation_note": (
                        "比率/均值类跨切片取平均，不可相加"
                        if row.get("aggregation") == "avg" else "计数/金额类跨切片求和"
                    ),
                    "allowed_dimensions": row["allowed_dimensions"],
                    "owner": row["owner"],
                    "version": row["version"],
                    "disambiguation": notes.get("disambiguation", []),
                    "common_misuse": notes.get("common_misuse", []),
                },
            )
        )
    return docs


def build_dimension_nodes(hierarchy: dict) -> list[CorpusDoc]:
    docs = []
    for subtree, nodes in hierarchy.get("subtrees", {}).items():
        for node in nodes:
            key = node["node"]
            docs.append(
                CorpusDoc(
                    id=f"DIM:{subtree}.{key}@v{VERSION}",
                    kind=CorpusKind.DIMENSION_NODE,
                    title=f"{subtree}/{key} 维度层级",
                    body=f"{key} 维度位于 {subtree} 子树第 {node['level']} 层，来源列 {node['source_column']}。",
                    keywords=[key, subtree, node["source_column"], *node.get("typical_drill_order", [])],
                    scope=CorpusScope(metric_names="*"),
                    provenance=CorpusProvenance(
                        source="project1_schema", ref=f"business-schema.sql#{node['source_column']}",
                        ref_type="schema_column", extracted_at=EXTRACTED_AT,
                        annotated_by=hierarchy.get("annotated_by"), reviewed_by=hierarchy.get("reviewed_by"),
                        confidence="high",
                    ),
                    eval_guard=EvalGuard(**generic_guard()),
                    payload={
                        "path": [key], "level": node["level"], "parent": node["parent"],
                        "children": node.get("children", []), "subtree": subtree,
                        "source_column": node["source_column"],
                        "allowed_group_by": node.get("allowed_group_by", []),
                        "cardinality": 0,
                        "drill_hint": node.get("drill_hint", []),
                        "irrelevant_dimensions": node.get("irrelevant_dimensions", []),
                        "typical_drill_order": node.get("typical_drill_order", []),
                    },
                )
            )
    return docs


def _sop_id_for(family: str, sops: dict) -> str | None:
    for sop in sops.get("sops", []):
        if family in sop.get("applies_to", {}).get("root_cause_families", []):
            return sop["sop_id"]
    return None


def build_anomaly_cases(sops: dict, owners: dict) -> list[CorpusDoc]:
    docs = []
    for event in read_jsonl(data_paths.LABELED_ANOMALIES_PATH):
        gt = event["ground_truth"]
        family = gt["root_cause_family"]
        sop_id = _sop_id_for(family, sops) or gt["expected_sop"]
        body = (
            f"异常现象：{event['symptom_text']}。"
            f"观测指标 {event['metric_name']}，相对基线偏离 {event['deviation_ratio']}。"
        )
        # 根因 label 原文只出现在 payload.root_cause_label（假设排序通道），
        # ground_truth 仅在 payload.ground_truth 且构建期标记不进索引。
        docs.append(
            CorpusDoc(
                id=f"CASE:{event['case_id']}@v{VERSION}",
                kind=CorpusKind.ANOMALY_CASE,
                title=f"{family} 历史异常案例 {event['case_id']}",
                body=body,
                keywords=[family, event["metric_name"], *event["scope"].values()],
                scope=CorpusScope(domain="SERVICE", region=[event["scope"].get("region", "*")]),
                provenance=CorpusProvenance(
                    source="annotation", ref=f"data/baseline_v1/anomaly_events.jsonl#{event['case_id']}",
                    ref_type="human_annotation", extracted_at=EXTRACTED_AT,
                    annotated_by="sentinel-ops-annotation", confidence="high",
                ),
                eval_guard=EvalGuard(
                    leakage_group=event["case_id"], root_cause_family=family,
                    variant_axis=gt["variant_axis"], difficulty_tier=TIER_MAP.get(gt["difficulty_tier"], 2),
                    origin="annotation", split="train", is_generic=False, exclude_case_ids=[],
                ),
                payload={
                    "case_id": event["case_id"],
                    "root_cause_family": family,
                    "variant_axis": gt["variant_axis"],
                    "difficulty_tier": TIER_MAP.get(gt["difficulty_tier"], 2),
                    "observed": {
                        "metric_name": event["metric_name"],
                        "window": {"start": event["window_start"], "end": event["window_end"]},
                        "scope": event["scope"],
                        "value": event["observed_value"],
                        "baseline": event["baseline_value"],
                        "deviation_ratio": event["deviation_ratio"],
                        "detector": "rolling_7d_zscore>3",
                    },
                    "evidence_refs": gt["expected_evidence_refs"],
                    "root_cause_label": gt["root_cause_label"],
                    "root_cause_text": gt["root_cause_text"],
                    "drill_path": [
                        {"step": i + 1, "group_by": step, "subtree": "ticket" if i == 0 else "order",
                         "observation": "现象收敛", "decision": "继续下钻"}
                        for i, step in enumerate(gt["expected_drill_path"])
                    ],
                    "cross_subtree_jump": gt["cross_subtree_jump"],
                    "resolution": {"sop_ref": sop_id, "actions": [], "duration": None, "verification": None},
                    "owner_ref": f"OWNER:{gt['expected_owner']}@v{VERSION}",
                    "outcome": {"sla_met": None, "satisfaction_score": None, "recurred": False},
                    "ground_truth": gt,
                    "origin": "annotation",
                },
            )
        )
    return docs


def build_sops(sops: dict) -> list[CorpusDoc]:
    docs = []
    for sop in sops.get("sops", []):
        sid = sop["sop_id"]
        docs.append(
            CorpusDoc(
                id=f"SOP:{sid}@v{VERSION}",
                kind=CorpusKind.SOP,
                title=sop["title"],
                body="；".join(f"{s['order']}. {s['action']}" for s in sop["steps"]),
                keywords=[sid, *sop.get("applies_to", {}).get("root_cause_families", [])],
                scope=CorpusScope(metric_names="*"),
                provenance=CorpusProvenance(
                    source="annotation", ref=f"corpus/annotations/sops.yaml#{sid}",
                    ref_type="human_annotation", extracted_at=EXTRACTED_AT,
                    annotated_by=sops.get("annotated_by"), reviewed_by=sops.get("reviewed_by"),
                    confidence="high",
                ),
                eval_guard=EvalGuard(**{**generic_guard(), "origin": "annotation", "is_generic": sop.get("is_generic", True)}),
                payload=sop,
            )
        )
    return docs


def build_owner_policies(owners: dict) -> list[CorpusDoc]:
    docs = []
    for pol in owners.get("policies", []):
        oid = pol["owner_id"]
        docs.append(
            CorpusDoc(
                id=oid,
                kind=CorpusKind.OWNER_POLICY,
                title=f"责任人映射 {pol['role']}",
                body=pol["assignment_rule"],
                keywords=[pol["role"], oid, *pol.get("scope", {}).get("region", [])],
                scope=CorpusScope(
                    domain=pol.get("scope", {}).get("domain", "*"),
                    region=pol.get("scope", {}).get("region", "*"),
                ),
                provenance=CorpusProvenance(
                    source="annotation", ref=f"corpus/annotations/owner_policies.yaml#{oid}",
                    ref_type="human_annotation", extracted_at=EXTRACTED_AT,
                    annotated_by=owners.get("annotated_by"), confidence="high",
                ),
                eval_guard=EvalGuard(**{**generic_guard(), "origin": "annotation"}),
                payload=pol,
            )
        )
    return docs


def build_evidence_docs() -> list[CorpusDoc]:
    """证据通道：工单现象段与满意度客户原话，redacted 段不进索引。

    留出族必须来自该工单所属异常的 ground truth，不能按 category 猜：
    IOT 类工单横跨 4 个根因族，按 category 映射会让留出某族时其证据仍然可见。
    """
    docs = []
    tickets = read_jsonl(SOURCE / "tickets_resolved.jsonl")

    # ref → 根因族：证据引用的真实归属，只用于 eval_guard 过滤，不进索引字段
    ref_family: dict[str, str] = {}
    for event in read_jsonl(data_paths.LABELED_ANOMALIES_PATH):
        family = event["ground_truth"]["root_cause_family"]
        for ref in event["ground_truth"]["expected_evidence_refs"]:
            ref_family[ref] = family

    for ticket in tickets:
        tno = ticket["ticket_no"]
        chunk_text = f"{ticket['title']}：{ticket['description']}"
        family = ref_family.get(ticket["provenance_ref"], "*")
        docs.append(
            CorpusDoc(
                id=f"EVID:service_ticket#{tno}@v{VERSION}",
                kind=CorpusKind.EVIDENCE_DOC,
                title=f"工单现象 {tno}",
                body=chunk_text,
                keywords=[ticket["category"], ticket["priority"], tno],
                scope=CorpusScope(domain="SERVICE", ticket_category=[ticket["category"]]),
                provenance=CorpusProvenance(
                    source="project1_ticket", ref=ticket["provenance_ref"], ref_type="table_row",
                    extracted_at=EXTRACTED_AT, confidence="high",
                ),
                eval_guard=EvalGuard(**{**generic_guard(), "root_cause_family": family}),
                payload={
                    "doc_id": f"EVID:service_ticket#{tno}@v{VERSION}",
                    "source_ref": ticket["provenance_ref"],
                    "chunk_type": "phenomenon", "chunk_text": chunk_text,
                    "redacted": False, "valid_from": ticket["created_at"][:10],
                },
            )
        )
        if ticket.get("satisfaction_comment"):
            voice = ticket["satisfaction_comment"]
            sat_ref = f"ticket_satisfaction#{tno}"
            docs.append(
                CorpusDoc(
                    id=f"EVID:{sat_ref}@v{VERSION}",
                    kind=CorpusKind.EVIDENCE_DOC,
                    title=f"客户原话 {tno}",
                    body=voice,
                    keywords=[ticket["category"], "满意度", tno],
                    scope=CorpusScope(domain="SERVICE", ticket_category=[ticket["category"]]),
                    provenance=CorpusProvenance(
                        source="project1_ticket", ref=sat_ref,
                        ref_type="table_row", extracted_at=EXTRACTED_AT, confidence="high",
                    ),
                    eval_guard=EvalGuard(**{**generic_guard(), "root_cause_family": ref_family.get(sat_ref, family)}),
                    payload={
                        "doc_id": f"EVID:{sat_ref}@v{VERSION}",
                        "source_ref": sat_ref,
                        "chunk_type": "customer_voice", "chunk_text": voice,
                        "redacted": False, "valid_from": ticket["created_at"][:10],
                    },
                )
            )
    return docs


def main() -> int:
    GENERATED.mkdir(parents=True, exist_ok=True)
    sops = yaml.safe_load((ANN / "sops.yaml").read_text(encoding="utf-8"))
    owners = yaml.safe_load((ANN / "owner_policies.yaml").read_text(encoding="utf-8"))
    hierarchy = yaml.safe_load((ANN / "dimension_hierarchy.yaml").read_text(encoding="utf-8"))
    disambig = yaml.safe_load((ANN / "metric_disambiguation.yaml").read_text(encoding="utf-8"))

    docs: list[CorpusDoc] = []
    docs += build_metric_defs(disambig)
    docs += build_dimension_nodes(hierarchy)
    docs += build_anomaly_cases(sops, owners)
    docs += build_sops(sops)
    docs += build_owner_policies(owners)
    docs += build_evidence_docs()

    with (GENERATED / "corpus.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for doc in docs:
            fh.write(doc.model_dump_json() + "\n")

    # leakage_groups：case_id → family，供留出划分
    leakage = {
        d.payload["case_id"]: d.eval_guard.root_cause_family
        for d in docs if d.kind == CorpusKind.ANOMALY_CASE
    }
    (GENERATED / "leakage_groups.json").write_text(
        json.dumps(leakage, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )

    # splits：每个族一个留出分组；in=其余族案例，out=该族案例
    families = sorted(set(leakage.values()))
    splits = {
        "strategy": "leave-one-root-cause-out",
        "families": families,
        "groups": {
            family: {
                "holdout_case_ids": [c for c, f in leakage.items() if f == family],
                "training_case_ids": [c for c, f in leakage.items() if f != family],
            }
            for family in families
        },
    }
    (GENERATED / "splits.yaml").write_text(
        yaml.safe_dump(splits, allow_unicode=True, sort_keys=False), encoding="utf-8", newline="\n"
    )

    counts: dict[str, int] = {}
    for d in docs:
        counts[d.kind.value] = counts.get(d.kind.value, 0) + 1
    print(f"corpus written: {GENERATED / 'corpus.jsonl'}  total={len(docs)}")
    print("by kind:", counts)
    print("families:", families)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
