"""v2 卡片 RAG 优化后的业务口径评测（2026-12-22 第二轮；只读、不调用 LLM）。

相对首轮业务重评（rag_cards_v2_business_eval.py）的变化：
1. 向量检索时延修复：sqlite-vec 由「按 500 分块、每块带 doc_id IN 的 kNN」改为单次
   kNN + doc_id 回填；3,898 证据池向量打分 1,819ms → 热态中位 40.5ms（35–41ms；独立基准）。
2. 机制先例检索（Task A）：异常案例池启用 metric 软先验（同 metric 卡片融合分 ×1.3；
   不硬过滤，保留跨指标同机制案例）；候选池限定为卡片 kinds 时才启用。
3. 证据类型定向检索（Task C，新检索）：用 query 指标映射业务实体类型
   （合同金额→service_contract，满意度→ticket_satisfaction，工单→service_ticket，
   订单→sales_order + 来源活动/线索…），对 primary/secondary 类型的证据文档融合分
   ×3.0/×1.5；同时报告类型覆盖、scope 合规、精确 ref 与耗时。

对照臂（同一批 dev+locked case、同一脚本、同一优化镜像）：
  sparse_legacy        BM25+关键词，无先验（旧稀疏基线）
  hybrid_w0.3_legacy   向量权重 0.3，无先验（旧默认）
  sparse_prior         稀疏 + 业务先验（无向量）
  hybrid_w0.3_prior    向量 0.3 + 业务先验（卡片池生产默认）
  hybrid_w1.0_prior    向量 1.0 + 业务先验（灵敏度对照，不改默认）

注意：Task C 的「目标实体类型」由 primary_sufficient_sets 推导，是离线评分口径；
query 只用运行态字段，指标→实体类型先验是领域目录映射，不读取 GT/eval_guard。
锁定验证集 locked_test 已被此前实验使用；单轮；只评检索层，不证明归因/业务提升。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))
if str(ROOT / "eval") not in sys.path:
    sys.path.insert(0, str(ROOT / "eval"))

from app.common import data_paths  # noqa: E402
from app.config import settings  # noqa: E402
from app.rag.retriever import retrieve_with_metadata  # noqa: E402
from app.rag.vector_index import index_path, model_name, sqlite_vec_available  # noqa: E402
from rag_cards_v2_business_eval import (  # noqa: E402
    _chance_baseline,
    _chance_mrr,
    _chance_precision,
    _load_jsonl,
    _paired_delta,
    _scope_compatible,
    build_query,
    load_dataset,
)

TOP_N = 10
PRIOR_DEFAULTS = {"anomaly_metric_boost": 1.3, "evidence_type_boost_primary": 3.0,
                  "evidence_type_boost_secondary": 1.5}
ARMS: dict[str, dict[str, Any]] = {
    "sparse_legacy": {"use_vector": False, "weight": 0.0, "priors": False,
                      "label": "旧稀疏（BM25+关键词，无先验）"},
    "hybrid_w0.3_legacy": {"use_vector": True, "weight": 0.3, "priors": False,
                           "label": "旧默认 hybrid w=0.3（无先验）"},
    "sparse_prior": {"use_vector": False, "weight": 0.0, "priors": True,
                     "label": "稀疏 + 业务先验（无向量）"},
    "hybrid_w0.3_prior": {"use_vector": True, "weight": 0.3, "priors": True,
                          "label": "hybrid w=0.3 + 业务先验（卡片池默认）"},
    "hybrid_w1.0_prior": {"use_vector": True, "weight": 1.0, "priors": True,
                          "label": "hybrid w=1.0 + 业务先验（灵敏度对照）"},
}
DEFAULT_ARMS = tuple(ARMS)


def configure_arm(arm: str) -> dict[str, Any]:
    cfg = ARMS[arm]
    settings.vector_rrf_weight_cards = float(cfg["weight"]) if cfg["use_vector"] else 0.3
    if cfg["priors"]:
        settings.anomaly_metric_boost = PRIOR_DEFAULTS["anomaly_metric_boost"]
        settings.evidence_type_boost_primary = PRIOR_DEFAULTS["evidence_type_boost_primary"]
        settings.evidence_type_boost_secondary = PRIOR_DEFAULTS["evidence_type_boost_secondary"]
    else:
        settings.anomaly_metric_boost = 1.0
        settings.evidence_type_boost_primary = 1.0
        settings.evidence_type_boost_secondary = 1.0
    return cfg


def _restore_cfg() -> None:
    settings.vector_rrf_weight_cards = 0.3
    settings.anomaly_metric_boost = PRIOR_DEFAULTS["anomaly_metric_boost"]
    settings.evidence_type_boost_primary = PRIOR_DEFAULTS["evidence_type_boost_primary"]
    settings.evidence_type_boost_secondary = PRIOR_DEFAULTS["evidence_type_boost_secondary"]


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 1)


def _primary_targets(case: dict[str, Any]) -> tuple[list[set[str]], set[str]]:
    sets = [
        {str(x) for x in group}
        for group in ((case.get("ground_truth") or {}).get("evidence") or {}).get(
            "primary_sufficient_sets") or []
        if group
    ]
    union = set().union(*sets) if sets else set()
    return sets, union


def _entity_types(refs: list[str] | set[str]) -> set[str]:
    return {r.split("#", 1)[0] for r in refs if r}


def task_a_mechanism(
    events: list[dict[str, Any]], split_ids: dict[str, list[str]], split: str, arm: str,
    *, query_mode: str, limit: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    by_id = {str(e["case_id"]): e for e in events}
    selected = split_ids[split][:limit] if limit else split_ids[split]
    cfg = configure_arm(arm)
    records: list[dict[str, Any]] = []
    for case_id in selected:
        case = by_id[case_id]
        gt = case.get("ground_truth") or {}
        mech = str(gt.get("primary_mechanism_id") or gt.get("mechanism_id") or "")
        family = str(gt.get("root_cause_family") or "")
        started = time.perf_counter()
        hits, meta = retrieve_with_metadata(
            build_query(case, query_mode), allowed_kinds={"anomaly_case"},
            exclude_case_ids={case_id}, top_n=TOP_N, use_vector=bool(cfg["use_vector"]))
        elapsed_ms = (time.perf_counter() - started) * 1000
        if cfg["use_vector"] and not meta.get("vector"):
            raise RuntimeError(f"向量臂 {arm} 未启用向量通道：{meta.get('vector_reason') or 'unavailable'}")
        hit_ids: list[str] = []
        hit_mechs: list[str] = []
        hit_families: list[str] = []
        for hit in hits:
            other_id = str((hit.payload or {}).get("case_id") or "")
            if not other_id:
                continue
            hit_ids.append(other_id)
            other_gt = (by_id.get(other_id) or {}).get("ground_truth") or {}
            hit_mechs.append(str(other_gt.get("primary_mechanism_id")
                                  or other_gt.get("mechanism_id") or ""))
            hit_families.append(str(other_gt.get("root_cause_family") or ""))
        first_rank = next((i + 1 for i, m in enumerate(hit_mechs) if m == mech), None)
        first_family = next((i + 1 for i, f in enumerate(hit_families) if f == family), None)
        relevant_other = sum(
            1 for oid, other in by_id.items()
            if oid != case_id
            and str((other.get("ground_truth") or {}).get("primary_mechanism_id")
                    or (other.get("ground_truth") or {}).get("mechanism_id") or "") == mech)
        pool_size = len(by_id) - 1
        records.append({
            "task": "mechanism_precedent", "split": split, "arm": arm, "case_id": case_id,
            "metric_id": case.get("metric_id"), "primary_mechanism_id": mech,
            "query_mode": query_mode, "pool_size": pool_size,
            "target_same_mechanism_count": relevant_other,
            "chance_precision@5": round(_chance_precision(pool_size, relevant_other, 5), 6),
            "chance_any@5": round(_chance_baseline(pool_size, relevant_other, 5), 6),
            "chance_mrr@10": round(_chance_mrr(pool_size, relevant_other, 10), 6),
            "any_same_mechanism@5": int(first_rank is not None and first_rank <= 5),
            "any_same_mechanism@10": int(first_rank is not None and first_rank <= 10),
            "precision@5": round(sum(1 for m in hit_mechs[:5] if m == mech) / 5.0, 6),
            "same_family@5": int(first_family is not None and first_family <= 5),
            "first_same_mechanism_rank": first_rank,
            "mrr@10": round(1.0 / first_rank, 6) if first_rank and first_rank <= 10 else 0.0,
            "latency_ms": round(elapsed_ms, 2),
            "top10_doc_ids": [str(h.doc_id) for h in hits],
            "top10_case_ids": hit_ids, "top10_mechanisms": hit_mechs,
            "vector_used": bool(meta.get("vector")),
            "vector_weight": meta.get("vector_weight", 0.0),
            "prior": meta.get("prior") or {}, "doc_count": meta.get("doc_count"),
            "channel_count": meta.get("channel_count"),
        })
    return records, summarize_a(records)


def summarize_a(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {"n": 0}
    n = len(records)
    return {
        "n": n,
        "any_same_mechanism@5": round(statistics.mean(r["any_same_mechanism@5"] for r in records), 4),
        "any_same_mechanism@10": round(statistics.mean(r["any_same_mechanism@10"] for r in records), 4),
        "precision@5": round(statistics.mean(r["precision@5"] for r in records), 4),
        "same_family@5": round(statistics.mean(r["same_family@5"] for r in records), 4),
        "mrr@10": round(statistics.mean(r["mrr@10"] for r in records), 4),
        "chance_any@5": round(statistics.mean(r["chance_any@5"] for r in records), 4),
        "chance_precision@5": round(statistics.mean(r["chance_precision@5"] for r in records), 4),
        "chance_mrr@10": round(statistics.mean(r["chance_mrr@10"] for r in records), 4),
        "avg_latency_ms": round(statistics.mean(r["latency_ms"] for r in records), 1),
        "p95_latency_ms": _p95([r["latency_ms"] for r in records]),
        "vector_used_all": all(r["vector_used"] for r in records),
        "doc_count_mean": round(statistics.mean(r["doc_count"] for r in records), 1),
    }


def task_c_evidence(
    events: list[dict[str, Any]], split_ids: dict[str, list[str]], split: str, arm: str,
    *, docs_by_ref: dict[str, dict[str, Any]], ref_to_doc: dict[str, str],
    query_mode: str, limit: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    by_id = {str(e["case_id"]): e for e in events}
    selected = split_ids[split][:limit] if limit else split_ids[split]
    cfg = configure_arm(arm)
    records: list[dict[str, Any]] = []
    for case_id in selected:
        case = by_id[case_id]
        sets, target_refs = _primary_targets(case)
        target_types = _entity_types(target_refs)
        target_doc_ids = {ref_to_doc[r] for r in target_refs if r in ref_to_doc}
        case_scope = case.get("scope") or {}
        started = time.perf_counter()
        hits, meta = retrieve_with_metadata(
            build_query(case, query_mode), allowed_kinds={"evidence_doc"},
            exclude_case_ids={case_id}, top_n=TOP_N, use_vector=bool(cfg["use_vector"]))
        elapsed_ms = (time.perf_counter() - started) * 1000
        if cfg["use_vector"] and not meta.get("vector"):
            raise RuntimeError(f"向量臂 {arm} 未启用向量通道：{meta.get('vector_reason') or 'unavailable'}")
        top_refs = [str((h.payload or {}).get("source_ref") or "") for h in hits]
        top_doc_ids = [str(h.doc_id) for h in hits]
        top_types = [_entity_types([ref]).pop() if ref else "" for ref in top_refs]
        top5_types = set(top_types[:5])
        top10_types = set(top_types[:10])
        top_docs = [docs_by_ref.get(ref) for ref in top_refs]
        scoped5 = [d for d in top_docs[:5] if d and _scope_compatible(case_scope, d.get("scope") or {})]
        scoped10 = [d for d in top_docs if d and _scope_compatible(case_scope, d.get("scope") or {})]
        first_exact = next((i + 1 for i, doc_id in enumerate(top_doc_ids) if doc_id in target_doc_ids), None)
        full_exact_rank = next(
            (rank for rank in range(1, TOP_N + 1)
             if any(all(ref_to_doc.get(r) in set(top_doc_ids[:rank]) for r in group) for group in sets)),
            None)
        records.append({
            "task": "evidence_typed", "split": split, "arm": arm, "case_id": case_id,
            "metric_id": case.get("metric_id"), "query_mode": query_mode,
            "target_entity_types": sorted(target_types),
            "target_type_count": len(target_types), "target_ref_count": len(target_refs),
            "any_target_type@5": int(bool(target_types & top5_types)),
            "any_target_type@10": int(bool(target_types & top10_types)),
            "all_target_types@5": int(bool(target_types) and target_types.issubset(top5_types)),
            "all_target_types@10": int(bool(target_types) and target_types.issubset(top10_types)),
            "target_type_recall@10": round(
                len(target_types & top10_types) / len(target_types), 6) if target_types else 0.0,
            "target_type_precision@5": round(
                sum(1 for t in top_types[:5] if t in target_types) / 5.0, 6),
            "scope_match_rate@5": round(len(scoped5) / len(top_docs[:5]), 6) if top_docs[:5] else 0.0,
            "scope_match_rate@10": round(len(scoped10) / len(top_docs), 6) if top_docs else 0.0,
            "exact_any_ref@5": int(first_exact is not None and first_exact <= 5),
            "exact_any_ref@10": int(first_exact is not None and first_exact <= 10),
            "exact_full_set@5": int(full_exact_rank is not None and full_exact_rank <= 5),
            "exact_full_set@10": int(full_exact_rank is not None and full_exact_rank <= 10),
            "latency_ms": round(elapsed_ms, 2),
            "top10_refs": top_refs, "top10_entity_types": top_types,
            "top10_doc_ids": top_doc_ids,
            "vector_used": bool(meta.get("vector")),
            "vector_weight": meta.get("vector_weight", 0.0),
            "prior": meta.get("prior") or {}, "doc_count": meta.get("doc_count"),
            "channel_count": meta.get("channel_count"),
        })
    return records, summarize_c(records)


def summarize_c(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {"n": 0}
    fields = (
        "any_target_type@5", "any_target_type@10", "all_target_types@5", "all_target_types@10",
        "target_type_recall@10", "target_type_precision@5", "scope_match_rate@5",
        "scope_match_rate@10", "exact_any_ref@5", "exact_any_ref@10", "exact_full_set@5",
        "exact_full_set@10",
    )
    out = {"n": len(records)}
    for field in fields:
        out[field] = round(statistics.mean(float(r[field]) for r in records), 4)
    out["avg_latency_ms"] = round(statistics.mean(r["latency_ms"] for r in records), 1)
    out["p95_latency_ms"] = _p95([r["latency_ms"] for r in records])
    out["vector_used_all"] = all(r["vector_used"] for r in records)
    out["doc_count_mean"] = round(statistics.mean(r["doc_count"] for r in records), 1)
    return out


def _pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# SentinelOps v2 卡片 RAG 优化后业务评测（2026-12-22 第二轮）",
        "",
        f"- 生成时间：{report['generated_at']}；数据集：`{report['dataset_version']}`",
        f"- 索引：`{report['index_path']}`（backend={report['vector_backend']}，model={report['vector_model']}）",
        "- 范围：只评检索层，不调用 LLM、不含归因推理/工具选择；dev 用于设计/选择先验，"
        "locked_test 为此前已用过的复用验证集；单轮；不是盲测、不是生产收益证明。",
        "- 前序报告：[首轮精确-ref 负结果](rag_cards_v2_report.md)、[首轮业务重评](rag_cards_v2_business_report.md)。"
        "本报告是优化后（向量单次 kNN + 卡片池业务先验 + 指标→证据类型路由）的正式复核，旧文件与数字不改。",
        "",
        "## 0. 优化内容",
        "",
        "1. **向量打分时延修复**：`vector_index._sqlite_scores` 由分块 kNN + `doc_id IN (...)`（3,898 池 ~1.8s/查询）"
        "改为单次 kNN（k≤4096）+ doc_id 回填；本机热态向量打分中位 **40.5ms**（证据池，测 7 次 35–41ms），保留 dtype/哈希/overlay 语义。",
        "2. **卡片池融合与业务先验**（仅当 `search_knowledge`/`retrieve_with_metadata` 明确限定 `kinds` 为 "
        "`anomaly_case` / `evidence_doc` 时启用；通用/SOP/规则池仍保守 0.3，无先验）：",
        "   - 异常案例：推断运行态 `metric_id`，同指标案例融合分 ×1.3（软提升，不硬过滤）；",
        "   - 证据文档：按指标映射业务实体类型（如合同金额→service_contract、工单满意度→ticket_satisfaction+service_ticket、"
        "销售订单数→sales_order+活动/线索），primary 类型融合分 ×3.0、secondary ×1.5。",
        "3. **接入真实链路**：`search_knowledge(kinds=[...])` 自动走上述卡片池策略；诊断 prompt 已补充先例/证据检索的 kinds 建议。",
        "",
        "## A. 机制/先例检索（anomaly_case 池；目标=同 primary_mechanism_id）",
        "",
        "| split | arm | n | any@5 | any@10 | precision@5 | same_family@5 | MRR@10 | 随机 p@5 | avg ms | p95 ms |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for split in report["splits"]:
        for arm in report["arms"]:
            s = report["task_a"]["by_split"][split][arm]
            lines.append(
                f"| {split} | {arm} | {s['n']} | {_pct(s['any_same_mechanism@5'])} | "
                f"{_pct(s['any_same_mechanism@10'])} | {s['precision@5']:.3f} | "
                f"{_pct(s['same_family@5'])} | {s['mrr@10']:.3f} | {s['chance_precision@5']:.3f} | "
                f"{s['avg_latency_ms']:.1f} | {s['p95_latency_ms']:.1f} |"
            )
    lines += [
        "",
        "配对 bootstrap（同 case；2000 次、seed=20261222；描述性，非确证性检验）——重点看优化臂相对旧默认 `hybrid_w0.3_legacy`：",
        "",
        "| split | 对比 | precision@5 差 [95% CI] | MRR@10 差 [95% CI] | any@5 差 [95% CI] |",
        "| --- | --- | --- | --- | --- |",
    ]
    for split in report["splits"]:
        for name, cmp in report["task_a"]["paired_vs_legacy_default"].get(split, {}).items():
            p, m, a = cmp["precision@5"], cmp["mrr@10"], cmp["any_same_mechanism@5"]
            lines.append(
                f"| {split} | {name} | {p['delta']:+.3f} [{p['ci95_low']:+.3f}, {p['ci95_high']:+.3f}] | "
                f"{m['delta']:+.3f} [{m['ci95_low']:+.3f}, {m['ci95_high']:+.3f}] | "
                f"{a['delta']:+.3f} [{a['ci95_low']:+.3f}, {a['ci95_high']:+.3f}] |"
            )
    lines += [
        "",
        "### A 读法",
        "",
        "- 旧默认 `hybrid_w0.3_legacy` 的 dev/locked 数字与首轮业务重评一致（可复核）；"
        "`hybrid_w0.3_prior` 是卡片池生产默认（metrics 先验开）；`hybrid_w1.0_prior` 只作灵敏度对照。",
        "- **实际收益（hybrid_w0.3_prior 相对 hybrid_w0.3_legacy）**：dev 的 precision@5 **+0.017** "
        "（配对 bootstrap 95% CI `[+0.003,+0.033]`）、MRR **+0.016**（`[+0.007,+0.026]`）、any@5 +3.3pp；"
        "locked 的 precision@5 **+0.033**（`[+0.010,+0.060]`）、MRR **+0.011**（`[+0.003,+0.020]`）、"
        "any@5 +1.7pp（CI 跨 0）。两个 split 的精度/MRR 方向一致、区间不含 0，但幅度是小幅改善，"
        "且 any@5 的区间跨 0，不能写成“大幅提升/稳定显著”。`hybrid_w1.0_prior` 在 locked 更高"
        "（any@5 90.0%、p@5 0.287、MRR 0.452），但 dev MRR −0.018（CI 跨 0），故只作灵敏度，不改默认。",
        "- 结论以 **hybrid_w0.3_prior 相对旧默认的收益** 为准；若 dev 与 locked 方向不一致，"
        "只写“有方向性改善”，不能写“稳定显著”。`any@5` 受每个机制约 16–17 张同机制卡影响，"
        "随机 p@5 仅 0.058，应主要看 precision@5 / MRR 与配对区间。",
        "- 案例卡正文只有现象、不含根因/处置；同机制标签仅用于离线评分；不把检索命中当根因诊断正确率。",
        "",
        "## C. 证据类型定向检索（新检索；目标=所需证据实体类型/范围/精确 ref）",
        "",
        "| split | arm | n | 目标类型 any@5 | any@10 | 全部类型@5 | 全部类型@10 | 类型 recall@10 | 类型 precision@5 | scope@5 | scope@10 | 精确 ref@5 | 精确 ref@10 | avg ms |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for split in report["splits"]:
        for arm in report["arms"]:
            s = report["task_c"]["by_split"][split][arm]
            lines.append(
                f"| {split} | {arm} | {s['n']} | {_pct(s['any_target_type@5'])} | "
                f"{_pct(s['any_target_type@10'])} | {_pct(s['all_target_types@5'])} | "
                f"{_pct(s['all_target_types@10'])} | {s['target_type_recall@10']:.3f} | "
                f"{s['target_type_precision@5']:.3f} | {_pct(s['scope_match_rate@5'])} | "
                f"{_pct(s['scope_match_rate@10'])} | {_pct(s['exact_any_ref@5'])} | "
                f"{_pct(s['exact_any_ref@10'])} | {s['avg_latency_ms']:.1f} |"
            )
    lines += [
        "",
        "配对 bootstrap（相对旧默认 `hybrid_w0.3_legacy`；2000 次、seed=20261222；描述性）：",
        "",
        "| split | 对比 | 类型 any@5 差 [95% CI] | 全部类型@5 差 [95% CI] | 类型 recall@10 差 [95% CI] | scope@5 差 [95% CI] |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for split in report["splits"]:
        for name, cmp in report["task_c"]["paired_vs_legacy_default"].get(split, {}).items():
            if "prior" not in name:
                continue
            t, a, r, s = (cmp["any_target_type@5"], cmp["all_target_types@5"],
                          cmp["target_type_recall@10"], cmp["scope_match_rate@5"])
            lines.append(
                f"| {split} | {name} | {t['delta']:+.3f} [{t['ci95_low']:+.3f}, {t['ci95_high']:+.3f}] | "
                f"{a['delta']:+.3f} [{a['ci95_low']:+.3f}, {a['ci95_high']:+.3f}] | "
                f"{r['delta']:+.3f} [{r['ci95_low']:+.3f}, {r['ci95_high']:+.3f}] | "
                f"{s['delta']:+.3f} [{s['ci95_low']:+.3f}, {s['ci95_high']:+.3f}] |"
            )
    lines += [
        "",
        "### C 读法",
        "",
        "- 旧 trace 的 Task B（首轮业务重评）显示：精确 ref 三臂均 6.7%，但把口径改为证据类型后 locked "
        "`any_target_type@5` sparse 28.3% / w0.3 30.0% / w1.0 43.3%，scope@5 约 90–92%、scope@10 约 74–78%。"
        "本轮 Task C 是新检索（同样 5 个 arm），直接对比“旧融合 vs 业务先验”。",
        "- **实际收益（hybrid_w0.3_prior 相对 hybrid_w0.3_legacy）**：locked `any_target_type@5` "
        "30.0% → **95.0%**（+65.0pp，配对 95% CI `[+53.3,+76.7]pp`）、`all_target_types@5` 18.3% → **70.0%**"
        "（+51.7pp，`[+38.3,+65.0]pp`）、类型 recall@10 0.333 → **0.858**、scope@5 91.7% → **99.0%**；"
        "dev 同方向（类型@5 26.7%→100%，全部类型@5 20.0%→71.7%）。这些区间均远高于 0，是稳定的工程收益。",
        "- **但主要增益来自“指标→实体类型路由”这个结构化先验，而不是向量模型变强**：`sparse_prior` "
        "在 locked 的类型@5 98.3%、全部类型@5 71.7%、recall@10 0.875、scope@5 99.7%，甚至略高于 "
        "`hybrid_w0.3_prior` 的 95.0%/70.0%/0.858/99.0%，且平均 223ms vs 279ms；向量 w=0.3 在类型覆盖上"
        "没有额外稳定收益，只在机制先验任务上体现精度/MRR 的小幅贡献。若只做证据类型检索且对时延敏感，可用 "
        "`sparse_prior`；卡片池默认仍保留 hybrid（兼顾语义召回与机制先例），但报告不能写成“向量使证据类型覆盖提升”。",
        "- **精确 ref 仍未解决**：locked `exact_any_ref@5`：旧默认 6.7%、hybrid_prior 3.3%、sparse_prior 3.3%；"
        "`exact_any_ref@10` hybrid_prior 13.3% vs 旧默认 6.7%（n 小、非主指标，不据此宣称提升）。类型先验"
        "把对的实体类型带到前面，但同一类型里有数百到上千条具体记录，精确记录仍需结构化范围/时间过滤 + 按 ID 回查。",
        "- 类型先验使 `any_target_type@5` 显著上升是预期内的**结构化路由收益**（先按指标确定该看哪类实体记录），"
        "不是语义模型突然变强；因此必须同时看 `all_target_types@5`、类型 precision@5、scope@10 与精确 ref，"
        "避免把“先验映射对了”误写成“证据记录都找对了”。",
        "- 精确 ref 仍应很低：具体工单/合同/订单 ID 要靠 scope/metric/时间结构化过滤 + `fetch_evidence_doc` 按 ID 回查；"
        "RAG 在这里负责把“该看哪类证据 + 高相关候选线索”带进上下文，不负责猜具体 ID。",
        "- 时延：旧 hybrid（3,898 证据池）约 1.83–1.95s/查询；优化后向量单次 kNN，hybrid 约较 sparse 多几十至约 50ms，"
        "不再是秒级；BM25/关键词的 sparse 基线本身约 0.2s 仍是当前耗时主体。",
        "",
        "## 结论与边界",
        "",
        "- **机制先例**：用 `kinds=[\"anomaly_case\"]`（卡片池默认 hybrid w0.3 + metric 先验 ×1.3）；"
        "A 实测：dev/locked 的 precision@5 与 MRR 均小幅正向（配对区间不含 0），any@5 方向正向但区间跨 0；"
        "属于“小幅、可复核的改善”，不是大幅跃升。",
        "- **证据检索**：用 `kinds=[\"evidence_doc\"]` 触发类型定向；它把“该看哪类证据”的召回大幅做实，"
        "但**不等于精确证据已解决**，仍需结构化过滤/按 ID 回查。可复核数字见下。",
        "- 默认 `hybrid_w0.3_prior` 选择依据 dev（w1.0 对机制先例 MRR、全部类型覆盖无稳定增益），"
        "locked 只作复用验证；不据 locked 调权重。所有旧报告、旧 trace、旧向量基准保留。",
        "- 边界：单轮、n=60+60、locked 复用；类型先验来自指标目录/领域映射；未做线上流量、未做 LLM/端到端归因；"
        "不代表生产 SLA；不写“稳定显著提升/归因准确率提升”。",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--splits", default="dev,locked_test")
    parser.add_argument("--arms", default=",".join(DEFAULT_ARMS))
    parser.add_argument("--query-mode", choices=("symptom", "symptom_metric", "symptom_metric_scope"),
                        default="symptom_metric_scope")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output", type=Path, default=ROOT / "eval" / "rag_cards_v2_optimized_report.json")
    parser.add_argument("--markdown", type=Path, default=ROOT / "eval" / "rag_cards_v2_optimized_report.md")
    parser.add_argument("--metrics", type=Path, default=ROOT / "eval" / "rag_cards_v2_optimized_metrics.jsonl")
    args = parser.parse_args(argv)
    arms = [x.strip() for x in args.arms.split(",") if x.strip()]
    unknown = [a for a in arms if a not in ARMS]
    if unknown:
        raise SystemExit(f"未知 arm: {unknown}")
    splits = [x.strip() for x in args.splits.split(",") if x.strip()]
    if any(s not in {"dev", "locked_test"} for s in splits):
        raise SystemExit(f"未知 split: {splits}")
    events, split_ids, ref_to_doc = load_dataset()
    corpus_docs = _load_jsonl(data_paths.CORPUS_PATH)
    docs_by_ref = {
        str((doc.get("provenance") or {}).get("ref")): doc
        for doc in corpus_docs
        if doc.get("kind") == "evidence_doc" and (doc.get("provenance") or {}).get("ref")
    }
    manifest = json.loads((data_paths.PACK_DIR / "manifest.json").read_text(encoding="utf-8"))
    task_a_records: list[dict[str, Any]] = []
    task_c_records: list[dict[str, Any]] = []
    a_by_split: dict[str, dict[str, Any]] = {}
    c_by_split: dict[str, dict[str, Any]] = {}
    paired_a: dict[str, dict[str, Any]] = {}
    paired_c: dict[str, dict[str, Any]] = {}
    try:
        for split in splits:
            a_by_split[split] = {}
            c_by_split[split] = {}
            for arm in arms:
                a_records, a_summary = task_a_mechanism(
                    events, split_ids, split, arm, query_mode=args.query_mode, limit=args.limit)
                c_records, c_summary = task_c_evidence(
                    events, split_ids, split, arm, docs_by_ref=docs_by_ref,
                    ref_to_doc=ref_to_doc, query_mode=args.query_mode, limit=args.limit)
                task_a_records.extend(a_records)
                task_c_records.extend(c_records)
                a_by_split[split][arm] = a_summary
                c_by_split[split][arm] = c_summary
                print(
                    f"[{split}] {arm:20s} A any@5={a_summary.get('any_same_mechanism@5', 0):.1%} "
                    f"p@5={a_summary.get('precision@5', 0):.3f} mrr={a_summary.get('mrr@10', 0):.3f} "
                    f"| C type@5={c_summary.get('any_target_type@5', 0):.1%} "
                    f"all@5={c_summary.get('all_target_types@5', 0):.1%} "
                    f"scope@5={c_summary.get('scope_match_rate@5', 0):.1%} "
                    f"exact@5={c_summary.get('exact_any_ref@5', 0):.1%} "
                    f"| ms A/C {a_summary.get('avg_latency_ms', 0):.0f}/{c_summary.get('avg_latency_ms', 0):.0f}",
                    flush=True,
                )
            paired_a[split] = {}
            paired_c[split] = {}
            if "hybrid_w0.3_legacy" in arms:
                a_split_rows = [r for r in task_a_records if r["split"] == split]
                c_split_rows = [r for r in task_c_records if r["split"] == split]
                for arm in arms:
                    if arm == "hybrid_w0.3_legacy":
                        continue
                    paired_a[split][f"{arm} - hybrid_w0.3_legacy"] = {
                        field: _paired_delta(a_split_rows, "hybrid_w0.3_legacy", arm, field)
                        for field in ("any_same_mechanism@5", "precision@5", "mrr@10")
                    }
                    paired_c[split][f"{arm} - hybrid_w0.3_legacy"] = {
                        field: _paired_delta(c_split_rows, "hybrid_w0.3_legacy", arm, field)
                        for field in ("any_target_type@5", "all_target_types@5",
                                      "target_type_recall@10", "scope_match_rate@5")
                    }
    finally:
        _restore_cfg()
    report: dict[str, Any] = {
        "schema_version": "rag_cards_v2_optimized_eval.v1",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "status": "preview" if args.limit else "ok",
        "dataset_version": manifest.get("datasetVersion") or manifest.get("dataset_version"),
        "query_mode": args.query_mode,
        "splits": splits,
        "arms": arms,
        "top_n": TOP_N,
        "index_path": str(index_path()),
        "vector_backend": "sqlite_vec" if sqlite_vec_available() else "numpy",
        "vector_model": model_name(),
        "policy": {
            "card_pool_vector_weight": 0.3,
            "anomaly_metric_boost": PRIOR_DEFAULTS["anomaly_metric_boost"],
            "evidence_type_boost_primary": PRIOR_DEFAULTS["evidence_type_boost_primary"],
            "evidence_type_boost_secondary": PRIOR_DEFAULTS["evidence_type_boost_secondary"],
            "applied_only_when": "allowed_kinds subset of {anomaly_case,evidence_doc}; general/SOP pools unchanged (0.3, no prior)",
            "general_vector_weight": 0.3,
        },
        "task_a": {
            "name": "机制/先例检索（anomaly_case 池；目标同 primary_mechanism_id）",
            "n_total": len(task_a_records), "by_split": a_by_split,
            "overall": {arm: summarize_a([r for r in task_a_records if r["arm"] == arm]) for arm in arms},
            "paired_vs_legacy_default": paired_a,
        },
        "task_c": {
            "name": "证据类型定向检索（evidence_doc 池；指标→实体类型先验；新检索）",
            "n_total": len(task_c_records), "by_split": c_by_split,
            "overall": {arm: summarize_c([r for r in task_c_records if r["arm"] == arm]) for arm in arms},
            "paired_vs_legacy_default": paired_c,
        },
        "notes": [
            "类型先验/指标先验只来自运行态 query 文本与指标目录；未读取 ground_truth/eval_guard。",
            "Task C 的 any_target_type 反映指标→实体类型路由是否命中；不等于精确证据定位；exact_any_ref 仍单独报告。",
            "dev 用于选择先验与默认 arm；locked_test 为复用验证集，仅作复核；单轮。",
            "旧精确-ref 报告 rag_cards_v2_report.* 与首轮业务重评 rag_cards_v2_business_report.* 保留，不覆盖。",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.metrics.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in task_a_records + task_c_records) + "\n",
        encoding="utf-8",
    )
    args.markdown.write_text(render_markdown(report), encoding="utf-8")
    print(f"written: {args.output} / {args.metrics} / {args.markdown}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
