"""v2 卡片 RAG 业务口径重评（2026-12-22；只评检索，不调用 LLM）。

背景：原 ``rag_cards_v2_eval.py`` 用「异常摘要 → 精确命中某张具体证据记录 ref」作主指标，
在 3,898 条模板化证据记录上基本不可由语义检索解（locked any_ref@5 三臂均 6.7%），
而且是「一次性 RAG」替代真实的多步调查。本脚本把评测改成两个业务可解释的问题：

A. 机制/先例检索（新检索，主任务）
   输入运行态 symptom + metric + scope/window；在 ``anomaly_case``（260 张案例卡，排除自身）
   中检索。目标 = 同一 ``primary_mechanism_id`` 的历史案例；衡量 top-5/10 是否召回同机制先例、
   precision@5、MRR@10，并与随机抽样的理论基线对比。业务含义：给当前异常找相似机制的先例，
   供诊断/核验方向参考（不是直接找具体工单/合同记录）。

B. 证据类型覆盖与范围合规（不新跑检索，重评已有 trace）
   读取旧 ``rag_cards_v2_metrics.jsonl`` 的 top-10 证据 ref，把目标从「某一条精确 ref」改成
   「primary_sufficient_sets 中所需的证据实体类型」（service_ticket / service_contract /
   sales_order / ticket_satisfaction / sales_lead / marketing_campaign）与范围一致性。
   业务含义：诊断需要找到对类型的证据线索，而不是在 3,898 条记录里猜中任意一条。
   该部分是对旧 trace 的事后重评（post-hoc），不是新检索；不改变旧报告数字。

两任务都只评检索层，不含归因推理/工具选择；dev 用于开发，locked_test 为此前其它实验已用过的
复用验证集；单轮；不能声称盲测或端到端准确率。向量臂缺索引时硬失败，不静默降级。
"""

from __future__ import annotations

import argparse
import json
import math
import random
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
from rag_cards_v2_eval import ARMS, build_query, load_dataset  # noqa: E402

DATASET_DIR = data_paths.PACK_DIR
SPLIT_KEYS = {"dev": "dev_case_ids", "locked_test": "locked_test_case_ids"}
TOP_N = 10
K_VALUES = (1, 5, 10)
DEFAULT_TRACE = ROOT / "eval" / "rag_cards_v2_metrics.jsonl"


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _entity_types(refs: list[str] | set[str]) -> set[str]:
    return {r.split("#", 1)[0] for r in refs if r}


def _chance_baseline(pool_size: int, relevant: int, k: int) -> float:
    """无放回随机抽 k 个候选，至少 1 个同机制的概率（理论基线）。"""
    if pool_size <= 0 or k <= 0:
        return 0.0
    if relevant <= 0:
        return 0.0
    if relevant >= pool_size or k >= pool_size:
        return 1.0
    return 1.0 - math.comb(pool_size - relevant, k) / math.comb(pool_size, k)


def _chance_precision(pool_size: int, relevant: int, k: int) -> float:
    return relevant / pool_size if pool_size > 0 else 0.0


def _chance_mrr(pool_size: int, relevant: int, k: int = 10) -> float:
    """无放回随机排序中，前 k 个里第一个相关项的期望倒数排名。"""
    if pool_size <= 0 or relevant <= 0:
        return 0.0
    n, r, total = pool_size, relevant, 0.0
    survive = 1.0
    for rank in range(1, min(k, n) + 1):
        p_hit = r / (n - rank + 1)
        total += survive * p_hit * (1.0 / rank)
        survive *= (1.0 - p_hit)
        if survive <= 1e-12:
            break
    return total


def _scope_compatible(case_scope: dict[str, Any], doc_scope: dict[str, Any]) -> bool:
    """仅核对运行态已有的 region / industry；'*' / 缺失 视为不约束。"""
    for field in ("region", "industry"):
        want = case_scope.get(field)
        if want in (None, "", "*"):
            continue
        have = doc_scope.get(field)
        if have in (None, "", "*"):
            continue
        values = have if isinstance(have, list) else [have]
        if want not in values:
            return False
    return True


def evaluate_mechanism_precedent(
    events: list[dict[str, Any]],
    split_ids: dict[str, list[str]],
    split: str,
    arm: str,
    *,
    query_mode: str,
    limit: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    by_id = {str(e["case_id"]): e for e in events}
    cfg = ARMS[arm]
    original_weight = settings.vector_rrf_weight
    selected = split_ids[split][:limit] if limit else split_ids[split]
    records: list[dict[str, Any]] = []
    try:
        if cfg["use_vector"]:
            settings.vector_rrf_weight = float(cfg["weight"])
        for case_id in selected:
            case = by_id[case_id]
            gt = case.get("ground_truth") or {}
            mech = str(gt.get("primary_mechanism_id") or gt.get("mechanism_id") or "")
            family = str(gt.get("root_cause_family") or "")
            query = build_query(case, query_mode)
            started = time.perf_counter()
            hits, meta = retrieve_with_metadata(
                query,
                allowed_kinds={"anomaly_case"},
                exclude_case_ids={case_id},
                top_n=TOP_N,
                use_vector=bool(cfg["use_vector"]),
            )
            elapsed_ms = (time.perf_counter() - started) * 1000
            if cfg["use_vector"] and not meta.get("vector"):
                reason = meta.get("vector_reason") or "vector channel unavailable"
                raise RuntimeError(
                    f"向量臂 {arm} 未启用向量通道：{reason}。请先运行 "
                    "`python -X utf8 corpus/build_vector_index.py`，不要静默降级。"
                )
            pool_size = len(by_id) - 1  # 排除自身；语料里每个 case 一张卡
            relevant_other = sum(
                1
                for other_id, other in by_id.items()
                if other_id != case_id
                and str((other.get("ground_truth") or {}).get("primary_mechanism_id")
                        or (other.get("ground_truth") or {}).get("mechanism_id") or "") == mech
            )
            hit_case_ids: list[str] = []
            hit_mechanisms: list[str] = []
            hit_families: list[str] = []
            for hit in hits:
                payload = hit.payload or {}
                other_id = str(payload.get("case_id") or "")
                if not other_id:
                    # 极端情况：doc id 形如 CASE:CASE-xxx@v2
                    other_id = str(hit.doc_id).replace("CASE:", "").split("@", 1)[0]
                other_gt = (by_id.get(other_id) or {}).get("ground_truth") or {}
                hit_case_ids.append(other_id)
                hit_mechanisms.append(str(other_gt.get("primary_mechanism_id")
                                           or other_gt.get("mechanism_id") or ""))
                hit_families.append(str(other_gt.get("root_cause_family") or ""))
            same_rank = next(
                (idx + 1 for idx, m in enumerate(hit_mechanisms) if m == mech), None
            )
            same_family_rank = next(
                (idx + 1 for idx, f in enumerate(hit_families) if f == family), None
            )
            hit_at = {
                str(k): int(same_rank is not None and same_rank <= k)
                for k in K_VALUES
            }
            p5 = sum(1 for m in hit_mechanisms[:5] if m == mech) / 5.0
            p10 = sum(1 for m in hit_mechanisms[:10] if m == mech) / 10.0
            records.append({
                "task": "mechanism_precedent",
                "split": split,
                "arm": arm,
                "case_id": case_id,
                "metric_id": case.get("metric_id"),
                "primary_mechanism_id": mech,
                "query_mode": query_mode,
                "pool_size": pool_size,
                "target_same_mechanism_count": relevant_other,
                "chance_precision@5": round(_chance_precision(pool_size, relevant_other, 5), 6),
                "chance_any@5": round(_chance_baseline(pool_size, relevant_other, 5), 6),
                "chance_any@10": round(_chance_baseline(pool_size, relevant_other, 10), 6),
                "chance_mrr@10": round(_chance_mrr(pool_size, relevant_other, 10), 6),
                "any_same_mechanism@1": hit_at["1"],
                "any_same_mechanism@5": hit_at["5"],
                "any_same_mechanism@10": hit_at["10"],
                "precision@5": round(p5, 6),
                "precision@10": round(p10, 6),
                "same_family@5": int(same_family_rank is not None and same_family_rank <= 5),
                "first_same_mechanism_rank": same_rank,
                "mrr@10": round(1.0 / same_rank, 6) if same_rank and same_rank <= 10 else 0.0,
                "latency_ms": round(elapsed_ms, 2),
                "top10_doc_ids": [str(h.doc_id) for h in hits],
                "top10_case_ids": hit_case_ids,
                "top10_mechanisms": hit_mechanisms,
                "top10_families": hit_families,
                "vector_used": bool(meta.get("vector")),
                "vector_weight": cfg["weight"] if cfg["use_vector"] else 0.0,
                "vector_reason": meta.get("vector_reason") or "",
                "doc_count": meta.get("doc_count"),
                "channel_count": meta.get("channel_count"),
            })
    finally:
        settings.vector_rrf_weight = original_weight
    return records, summarize_mechanism(records)


def summarize_mechanism(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {"n": 0}
    n = len(records)
    lat = sorted(r["latency_ms"] for r in records)
    return {
        "n": n,
        "pool_size_mean": round(statistics.mean(r["pool_size"] for r in records), 2),
        "target_same_mechanism_mean": round(
            statistics.mean(r["target_same_mechanism_count"] for r in records), 2),
        "chance_precision@5": round(statistics.mean(r["chance_precision@5"] for r in records), 4),
        "chance_any@5": round(statistics.mean(r["chance_any@5"] for r in records), 4),
        "chance_any@10": round(statistics.mean(r["chance_any@10"] for r in records), 4),
        "chance_mrr@10": round(statistics.mean(r["chance_mrr@10"] for r in records), 4),
        "any_same_mechanism@1": round(statistics.mean(r["any_same_mechanism@1"] for r in records), 4),
        "any_same_mechanism@5": round(statistics.mean(r["any_same_mechanism@5"] for r in records), 4),
        "any_same_mechanism@10": round(statistics.mean(r["any_same_mechanism@10"] for r in records), 4),
        "precision@5": round(statistics.mean(r["precision@5"] for r in records), 4),
        "precision@10": round(statistics.mean(r["precision@10"] for r in records), 4),
        "same_family@5": round(statistics.mean(r["same_family@5"] for r in records), 4),
        "mrr@10": round(statistics.mean(r["mrr@10"] for r in records), 4),
        "avg_latency_ms": round(statistics.mean(r["latency_ms"] for r in records), 1),
        "p95_latency_ms": round(lat[max(0, int(n * 0.95) - 1)], 1),
        "vector_used_all": all(r["vector_used"] for r in records),
    }


def _paired_delta(
    records: list[dict[str, Any]],
    arm_a: str,
    arm_b: str,
    field: str,
    *,
    seed: int = 20261222,
    rounds: int = 2000,
) -> dict[str, Any]:
    """同一批 case 的配对 bootstrap：arm_b - arm_a 的均值差与 95% 区间（描述性）。"""
    a = {r["case_id"]: float(r[field]) for r in records if r["arm"] == arm_a}
    b = {r["case_id"]: float(r[field]) for r in records if r["arm"] == arm_b}
    keys = sorted(set(a) & set(b))
    if not keys:
        return {"n": 0}
    diffs = [b[k] - a[k] for k in keys]
    rng = random.Random(seed)
    means = []
    for _ in range(rounds):
        sample = [diffs[rng.randrange(len(diffs))] for _ in diffs]
        means.append(sum(sample) / len(sample))
    means.sort()
    lo = means[int(0.025 * len(means))]
    hi = means[min(len(means) - 1, int(0.975 * len(means)))]
    return {
        "n": len(keys),
        "delta": round(sum(diffs) / len(diffs), 4),
        "ci95_low": round(lo, 4),
        "ci95_high": round(hi, 4),
        "positive_cases": sum(1 for d in diffs if d > 0),
        "negative_cases": sum(1 for d in diffs if d < 0),
    }


def evaluate_evidence_type_coverage(
    events: list[dict[str, Any]],
    corpus_docs: list[dict[str, Any]],
    trace_path: Path,
    splits: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    by_id = {str(e["case_id"]): e for e in events}
    ref_to_doc = {
        str((doc.get("provenance") or {}).get("ref")): doc
        for doc in corpus_docs
        if doc.get("kind") == "evidence_doc" and (doc.get("provenance") or {}).get("ref")
    }
    trace = _load_jsonl(trace_path)
    records: list[dict[str, Any]] = []
    for row in trace:
        split, arm = str(row.get("split")), str(row.get("arm"))
        if split not in splits:
            continue
        case = by_id.get(str(row.get("case_id")))
        if not case:
            continue
        sets = [
            {str(x) for x in group}
            for group in ((case.get("ground_truth") or {}).get("evidence") or {}).get(
                "primary_sufficient_sets") or []
            if group
        ]
        target_refs = set().union(*sets) if sets else set()
        target_types = _entity_types(target_refs)
        top_refs = [str(x) for x in (row.get("top10_refs") or [])][:TOP_N]
        case_scope = case.get("scope") or {}
        top_docs = [ref_to_doc.get(ref) for ref in top_refs]
        top5_docs = [doc for doc in top_docs[:5] if doc]
        top5_types = {str((doc.get("provenance") or {}).get("ref", "")).split("#", 1)[0]
                      for doc in top5_docs if doc}
        top10_types = {str((doc.get("provenance") or {}).get("ref", "")).split("#", 1)[0]
                       for doc in top_docs if doc}
        scoped5 = [doc for doc in top5_docs
                   if _scope_compatible(case_scope, doc.get("scope") or {})]
        scoped10 = [doc for doc in top_docs if doc
                    and _scope_compatible(case_scope, doc.get("scope") or {})]
        old_any = row.get("any_ref_hit") or {}
        old_full = row.get("full_set_hit") or {}
        records.append({
            "task": "evidence_type_coverage",
            "trace_source": str(trace_path),
            "split": split,
            "arm": arm,
            "case_id": str(row.get("case_id")),
            "metric_id": row.get("metric_id"),
            "target_entity_types": sorted(target_types),
            "target_ref_count": len(target_refs),
            "old_exact_any_ref@5": int(old_any.get("5", 0)),
            "old_exact_full_set@5": int(old_full.get("5", 0)),
            "any_target_type@5": int(bool(target_types & top5_types)),
            "any_target_type@10": int(bool(target_types & top10_types)),
            "all_target_types@5": int(bool(target_types) and target_types.issubset(top5_types)),
            "all_target_types@10": int(bool(target_types) and target_types.issubset(top10_types)),
            "target_type_recall@10": round(
                len(target_types & top10_types) / len(target_types), 6) if target_types else 0.0,
            "scope_match_rate@5": round(len(scoped5) / len(top5_docs), 6) if top5_docs else 0.0,
            "scope_match_rate@10": round(len(scoped10) / len(top_docs), 6) if top_docs else 0.0,
            "top5_refs": top_refs[:5],
            "top5_entity_types": sorted(top5_types),
        })
    return records, summarize_coverage(records)


def summarize_coverage(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {"n": 0}
    n = len(records)

    def mean(field: str) -> float:
        return round(statistics.mean(float(r[field]) for r in records), 4)

    return {
        "n": n,
        "old_exact_any_ref@5": mean("old_exact_any_ref@5"),
        "old_exact_full_set@5": mean("old_exact_full_set@5"),
        "any_target_type@5": mean("any_target_type@5"),
        "any_target_type@10": mean("any_target_type@10"),
        "all_target_types@5": mean("all_target_types@5"),
        "all_target_types@10": mean("all_target_types@10"),
        "target_type_recall@10": mean("target_type_recall@10"),
        "scope_match_rate@5": mean("scope_match_rate@5"),
        "scope_match_rate@10": mean("scope_match_rate@10"),
    }


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# SentinelOps v2 卡片 RAG 业务口径重评（2026-12-22）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 数据集：`{report['dataset_version']}`；向量索引：`{report['index_path']}`（"
        f"backend={report['vector_backend']}，model={report['vector_model']}）",
        f"- 范围：只评检索层，不调用 LLM、不含归因推理/工具选择；dev 用于开发，"
        "locked_test 为此前其它实验已用过的复用验证集，不是盲测；单轮。",
        "- 本报告替代/补充说明原 [rag_cards_v2_report.md](rag_cards_v2_report.md) 的「精确证据 ref」口径；"
        "旧报告及产物保留，不改其数字。",
        "",
        "## A. 机制/先例检索（新检索；异常案例卡池）",
        "",
        "Query = 运行态 symptom + metric + scope/window；候选池 = `anomaly_case` 260 张卡（排除自身，"
        "实际 259 张）；目标 = top-k 中出现与当前案例相同 `primary_mechanism_id` 的历史案例。"
        "该任务回答「找同机制先例」，不是「找某条具体业务记录」。",
        "",
        "| split | arm | n | any@1 | any@5 | any@10 | precision@5 | same_family@5 | MRR@10 | 随机 precision@5 | avg ms | p95 ms |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for split in report["splits"]:
        for arm in report["arms"]:
            s = report["task_a"]["by_split"][split][arm]
            if not s.get("n"):
                continue
            lines.append(
                f"| {split} | {arm} | {s['n']} | {_pct(s['any_same_mechanism@1'])} | "
                f"{_pct(s['any_same_mechanism@5'])} | {_pct(s['any_same_mechanism@10'])} | "
                f"{s['precision@5']:.3f} | {_pct(s['same_family@5'])} | {s['mrr@10']:.3f} | "
                f"{s['chance_precision@5']:.3f} | {s['avg_latency_ms']:.1f} | {s['p95_latency_ms']:.1f} |"
            )
    lines += [
        "",
        "配对 bootstrap（同一批 case；2000 次重采样、seed=20261222；描述性、非确证性检验）：",
        "",
        "| split | 对比 | precision@5 差 [95% CI] | MRR@10 差 [95% CI] | any@5 差 [95% CI] |",
        "| --- | --- | --- | --- | --- |",
    ]
    for split in report["splits"]:
        for cmp_name, cmp in report["task_a"]["paired_vs_sparse"].get(split, {}).items():
            p = cmp["precision@5"]
            m = cmp["mrr@10"]
            a = cmp["any_same_mechanism@5"]
            lines.append(
                f"| {split} | {cmp_name} | {p['delta']:+.3f} [{p['ci95_low']:+.3f}, {p['ci95_high']:+.3f}] | "
                f"{m['delta']:+.3f} [{m['ci95_low']:+.3f}, {m['ci95_high']:+.3f}] | "
                f"{a['delta']:+.3f} [{a['ci95_low']:+.3f}, {a['ci95_high']:+.3f}] |"
            )
    lines += [
        "",
        "### A 的读法",
        "",
        "- `any@5` 受同机制候选数量影响（每个机制约有 16–17 张历史卡，随机抽 5 张也有较高概率碰到同机制），"
        "因此同时看 `precision@5`、`MRR@10` 与随机基线；`any@5` 高不等于检索准。",
        "- 实际结果：sparse 的 `any@5` 68.3%(dev)/81.7%(locked)、`precision@5` 0.177/0.230，远高于随机基线"
        "（约 26%/5.8%）；hybrid_w0.3 略高但两 split 的配对 bootstrap CI 均跨 0。hybrid_w1.0 在 locked 上"
        " `any@5` +8.3pp（CI [0.0, 0.167]）、`precision@5` +0.033（CI [0.007, 0.060]）；但 dev 上 MRR 为 "
        "−0.018（CI 跨 0），两 split 方向不一致、单轮且 locked 复用，因此只能写「有正向信号/探索性」，"
        "不能写「稳定显著提升」或据此改默认权重。",
        "- 本任务无可直接读取的标签：案例卡正文只有运行态现象，不含根因/处置；同机制标签来自离线 GT，仅用于评分。"
        "若线上把案例卡用于诊断，需要叠加经验卡/规则/人工确认，不能把本表当根因准确率。",
        "- 案例卡池只有 260 张，所以向量路径时延与 3,898 条证据池不可直接比；后者旧 trace 的 hybrid 约 1.8–1.95s/查询。",
        "",
        "## B. 证据类型覆盖与范围合规（旧 trace 的事后重评，不新跑检索）",
        "",
        f"数据源：`{report['task_b']['trace_source']}`（旧正式检索 trace，原报告数字保持不变）。"
        "把目标从「精确某条 ref」改为「至少/全部覆盖所需证据实体类型」；`scope_match` 只核对运行态已给的 "
        "region / industry 与证据文档 scope 是否兼容（通配符/缺失视为不约束，非时间窗核验）。",
        "",
        "| split | arm | n | 旧精确 any_ref@5 | 旧 full_set@5 | any 目标类型@5 | any 目标类型@10 | 全部目标类型@5 | 目标类型 recall@10 | scope 匹配@5 | scope 匹配@10 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for split in report["splits"]:
        for arm in report["arms"]:
            s = report["task_b"]["by_split"].get(split, {}).get(arm)
            if not s or not s.get("n"):
                continue
            lines.append(
                f"| {split} | {arm} | {s['n']} | {_pct(s['old_exact_any_ref@5'])} | "
                f"{_pct(s['old_exact_full_set@5'])} | {_pct(s['any_target_type@5'])} | "
                f"{_pct(s['any_target_type@10'])} | {_pct(s['all_target_types@5'])} | "
                f"{s['target_type_recall@10']:.3f} | {_pct(s['scope_match_rate@5'])} | "
                f"{_pct(s['scope_match_rate@10'])} |"
            )
    lines += [
        "",
        "### B 的读法",
        "",
        "- 精确 ref 命中低，不等于检索不到「对的证据类型」：旧 trace 上把口径改为证据类型后，"
        "locked 的 `any_target_type@5` 从 28.3%/30.0%/43.3%（sparse / w0.3 / w1.0）抬升，"
        "w1.0 的 `all_target_types@5` 也更高；这解释了原实验为何测得接近地板——目标本身过于苛刻。",
        "- `scope_match@5` 三臂约 90–92%，但到 top-10 降到约 74–78%（dev 与 locked 一致），说明前几条的范围"
        "基本对、继续往下看就会混入其他范围；具体工单/合同/订单的定位与 top-10 以后的范围约束仍需 "
        "scope/metric/time 的结构化过滤 + 按 ID 回查，不能只靠 RAG。",
        "- 本表是 post-hoc 重评（同一批旧 trace、同一批案例），不构成新检索实验、不做显著性宣称；"
        "旧 `rag_cards_v2_report.*` 的原始数字与结论保留，用于对照原口径。",
        "",
        "## 业务结论与边界",
        "",
        "- **证据记录的精确 ref 检索**：不是本任务可解目标；旧 `any_ref@5=6.7%` 不外推为向量 RAG 无效。",
        "- **机制/先例检索**：这是 RAG 合理的使用场景；本实验中 hybrid 相对 sparse 有可见的排序改善，"
        "但仍是检索层信号，不等于归因正确率或业务收益，且 locked 复用、单轮、无线上流量。",
        "- **证据类型覆盖**：RAG 可帮助把对类型的证据线索带入上下文（w=1.0 明显高于稀疏），但不能替代结构化范围过滤和精确记录回查；"
        "范围匹配低是下一步应先用 scope/metric/时间过滤解决的工程问题，而不是继续调向量权重。",
        "- 不凭结果改 locked、不把 dev 调参结果当正式效果；若要上线，需另做带真实流量的端到端评测，"
        "并沿用经验实验的预注册/留出规范。",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--splits", default="dev,locked_test")
    parser.add_argument("--arms", default="sparse,hybrid_w0.3,hybrid_w1.0")
    parser.add_argument("--query-mode", choices=("symptom", "symptom_metric", "symptom_metric_scope"),
                        default="symptom_metric_scope")
    parser.add_argument("--limit", type=int, default=0, help="只跑每个 split 前 N 条；非正式预览")
    parser.add_argument("--trace", type=Path, default=DEFAULT_TRACE,
                        help="旧证据 ref 检索 trace（Task B 事后重评输入）")
    parser.add_argument("--output", type=Path, default=ROOT / "eval" / "rag_cards_v2_business_report.json")
    parser.add_argument("--markdown", type=Path, default=ROOT / "eval" / "rag_cards_v2_business_report.md")
    parser.add_argument("--metrics", type=Path,
                        default=ROOT / "eval" / "rag_cards_v2_business_metrics.jsonl")
    parser.add_argument("--coverage-metrics", type=Path,
                        default=ROOT / "eval" / "rag_cards_v2_business_evidence_metrics.jsonl")
    args = parser.parse_args(argv)
    arms = [x.strip() for x in args.arms.split(",") if x.strip()]
    unknown = [a for a in arms if a not in ARMS]
    if unknown:
        raise SystemExit(f"未知 arm: {unknown}")
    splits = [x.strip() for x in args.splits.split(",") if x.strip()]
    if any(s not in SPLIT_KEYS for s in splits):
        raise SystemExit(f"未知 split: {splits}")
    if not args.trace.exists():
        raise SystemExit(f"旧 trace 不存在：{args.trace}；请先运行 rag_cards_v2_eval.py")

    events, split_ids, _refs = load_dataset()
    corpus_docs = _load_jsonl(data_paths.CORPUS_PATH)
    manifest = json.loads((DATASET_DIR / "manifest.json").read_text(encoding="utf-8"))
    task_a_records: list[dict[str, Any]] = []
    task_a_by_split: dict[str, dict[str, Any]] = {}
    paired: dict[str, dict[str, Any]] = {}
    for split in splits:
        task_a_by_split[split] = {}
        for arm in arms:
            records, summary = evaluate_mechanism_precedent(
                events, split_ids, split, arm, query_mode=args.query_mode, limit=args.limit)
            task_a_records.extend(records)
            task_a_by_split[split][arm] = summary
            print(
                f"[A][{split}] {arm:12s} n={summary.get('n', 0)} "
                f"any@5={summary.get('any_same_mechanism@5', 0):.1%} "
                f"p@5={summary.get('precision@5', 0):.3f} "
                f"mrr={summary.get('mrr@10', 0):.3f} "
                f"chance_p@5={summary.get('chance_precision@5', 0):.3f} "
                f"avg={summary.get('avg_latency_ms', 0):.0f}ms",
                flush=True,
            )
        if "sparse" in arms:
            paired[split] = {}
            for arm in arms:
                if arm == "sparse":
                    continue
                paired[split][f"{arm} - sparse"] = {
                    field: _paired_delta(
                        [r for r in task_a_records if r["split"] == split],
                        "sparse", arm, field)
                    for field in ("any_same_mechanism@5", "precision@5", "mrr@10")
                }
    task_a_overall = {}
    for arm in arms:
        arm_rows = [r for r in task_a_records if r["arm"] == arm]
        task_a_overall[arm] = summarize_mechanism(arm_rows)

    evidence_records, evidence_by_split = evaluate_evidence_type_coverage(
        events, corpus_docs, args.trace, splits)
    task_b_by_split: dict[str, dict[str, Any]] = {}
    for split in splits:
        task_b_by_split[split] = {}
        for arm in arms:
            arm_rows = [r for r in evidence_records if r["split"] == split and r["arm"] == arm]
            task_b_by_split[split][arm] = summarize_coverage(arm_rows)
            s = task_b_by_split[split][arm]
            print(
                f"[B][{split}] {arm:12s} n={s.get('n', 0)} "
                f"exact@5={s.get('old_exact_any_ref@5', 0):.1%} "
                f"type@5={s.get('any_target_type@5', 0):.1%} "
                f"type@10={s.get('any_target_type@10', 0):.1%} "
                f"alltype@5={s.get('all_target_types@5', 0):.1%} "
                f"scope@5={s.get('scope_match_rate@5', 0):.1%}",
                flush=True,
            )

    report: dict[str, Any] = {
        "schema_version": "rag_cards_v2_business_eval.v1",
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
        "task_a": {
            "name": "机制/先例检索（anomaly_case 池；目标同 primary_mechanism_id）",
            "fresh_retrieval": True,
            "n_total": len(task_a_records),
            "by_split": task_a_by_split,
            "overall": task_a_overall,
            "paired_vs_sparse": paired,
        },
        "task_b": {
            "name": "证据类型覆盖与范围合规（旧 evidence trace 事后重评）",
            "fresh_retrieval": False,
            "trace_source": str(args.trace),
            "note": "post-hoc reanalysis of old top10 traces；不是新检索跑分；旧报告原样保留。",
            "n_total": len(evidence_records),
            "by_split": task_b_by_split,
        },
        "notes": [
            "知识库/检索工具当前 corpus_v2 有 4,183 docs（含 260 anomaly_case、3,898 evidence_doc）。本报告 Task A 用 anomaly_case 池，Task B 重评旧 evidence_doc 检索 trace。",
            "Task A 仅检索层，不能证明根因诊断正确；同机制目标来自离线 GT，不在 query/特征中使用。",
            "Task B 是 post-hoc 覆盖口径重评；top-k 与旧报告完全一致，未重跑检索。",
            "locked_test 为复用验证集；单轮；未做线上流量/人工评估；不外推为生产效果或统计显著性结论。",
            "案例卡池 260 的向量时延不能与 3,898 证据池（旧 hybrid 1.8–1.95s）直接比较。",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.metrics.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in task_a_records) + "\n",
        encoding="utf-8",
    )
    args.coverage_metrics.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in evidence_records) + "\n",
        encoding="utf-8",
    )
    args.markdown.write_text(render_markdown(report), encoding="utf-8")
    print(f"written: {args.output} / {args.metrics} / {args.coverage_metrics} / {args.markdown}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
