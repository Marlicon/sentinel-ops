"""sentinelops_data_v2 卡片 RAG 的检索评测（只评检索，不调用 LLM）。

任务：给一条 v2 异常的运行态描述（symptom + metric + scope，不含 GT），
在 ``corpus_v2`` 的 evidence_doc 中检索能够支撑该案例的证据记录。

对照臂：
  sparse          BM25 + 关键词（向量关闭）
  hybrid_w0.3     稀疏 + 向量 RRF，向量权重 0.3（运行时默认）
  hybrid_w1.0     稀疏 + 向量 RRF，向量权重 1.0（向量重排消融）

主指标：any_ref_hit@5（top-5 命中任意一个 primary_sufficient_sets 的 ref 对应证据文档）。
其余：hit@1/10、full_set_hit@5/10（完整覆盖至少一个 primary sufficient set）、MRR@10、
唯一主 ref 的召回、平均查询耗时。

注意：这是一次检索层评测，不测主 Agent 的推理/工具选择，也不替代归因或经验实验。
向量臂要求先运行 ``python corpus/build_vector_index.py``；缺索引时硬失败，不静默降级成稀疏。
dev 用于开发；locked_test 已在此前其它实验中使用过（复用验证集），须在报告中披露。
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

from app.common import data_paths  # noqa: E402
from app.config import settings  # noqa: E402
from app.rag.retriever import retrieve_with_metadata  # noqa: E402
from app.rag.vector_index import index_path, model_name, sqlite_vec_available  # noqa: E402

DATASET_DIR = data_paths.PACK_DIR
SPLIT_KEYS = {"dev": "dev_case_ids", "locked_test": "locked_test_case_ids"}
K_VALUES = (1, 5, 10)
TOP_N = 10
ARMS: dict[str, dict[str, Any]] = {
    "sparse": {"use_vector": False, "weight": 0.0, "label": "BM25 + 关键词（无向量）"},
    "hybrid_w0.3": {"use_vector": True, "weight": 0.3, "label": "稀疏 + 向量 RRF（w=0.3）"},
    "hybrid_w1.0": {"use_vector": True, "weight": 1.0, "label": "稀疏 + 向量 RRF（w=1.0）"},
}
DEFAULT_ARMS = ("sparse", "hybrid_w0.3", "hybrid_w1.0")


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_dataset() -> tuple[list[dict[str, Any]], dict[str, list[str]], dict[str, str]]:
    events = _load_jsonl(DATASET_DIR / "anomaly_events.jsonl")
    splits = json.loads((DATASET_DIR / "eval" / "splits.json").read_text(encoding="utf-8"))
    key_lists = splits.get("key_case_lists") or {}
    split_ids = {split: list(key_lists.get(key) or []) for split, key in SPLIT_KEYS.items()}
    corpus_docs = _load_jsonl(data_paths.CORPUS_PATH)
    ref_to_doc = {
        str((doc.get("provenance") or {}).get("ref")): str(doc.get("id"))
        for doc in corpus_docs
        if doc.get("kind") == "evidence_doc" and (doc.get("provenance") or {}).get("ref")
    }
    return events, split_ids, ref_to_doc


def build_query(case: dict[str, Any], mode: str) -> str:
    """仅用运行态字段构造查询，不读取 ground_truth。"""
    if mode == "symptom":
        return str(case.get("symptom_text") or "")
    base = f"{case.get('symptom_text') or ''} 指标 {case.get('metric_name') or ''}（{case.get('metric_id') or ''}）"
    if mode == "symptom_metric":
        return base
    if mode == "symptom_metric_scope":
        scope = "、".join(f"{k}={v}" for k, v in (case.get("scope") or {}).items())
        return f"{base} 范围：{scope} 观察窗：{str(case.get('window_start') or '')[:10]} 至 {str(case.get('window_end') or '')[:10]}"
    raise ValueError(f"未知 query-mode: {mode}")


def primary_target_refs(case: dict[str, Any]) -> tuple[list[set[str]], set[str]]:
    evidence = (case.get("ground_truth") or {}).get("evidence") or {}
    sets = [set(str(x) for x in group) for group in (evidence.get("primary_sufficient_sets") or []) if group]
    union = set().union(*sets) if sets else set()
    return sets, union


def evaluate_split(
    events: list[dict[str, Any]],
    split_ids: list[str],
    split: str,
    arm: str,
    *,
    query_mode: str,
    ref_to_doc: dict[str, str],
    limit: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    by_id = {str(e["case_id"]): e for e in events}
    cfg = ARMS[arm]
    original_weight = settings.vector_rrf_weight
    records: list[dict[str, Any]] = []
    selected_ids = split_ids[:limit] if limit else split_ids
    try:
        if cfg["use_vector"]:
            settings.vector_rrf_weight = float(cfg["weight"])
        for index, case_id in enumerate(selected_ids):
            case = by_id[case_id]
            query = build_query(case, query_mode)
            sets, target_refs = primary_target_refs(case)
            target_doc_ids = {ref_to_doc[r] for r in target_refs if r in ref_to_doc}
            started = time.perf_counter()
            hits, meta = retrieve_with_metadata(
                query,
                allowed_kinds={"evidence_doc"},
                exclude_case_ids={case_id},
                top_n=TOP_N,
                use_vector=bool(cfg["use_vector"]),
            )
            elapsed_ms = (time.perf_counter() - started) * 1000
            if cfg["use_vector"] and not meta.get("vector"):
                reason = meta.get("vector_reason") or "vector channel unavailable"
                raise RuntimeError(
                    f"向量臂 {arm} 未启用向量通道：{reason}。请先运行 "
                    "`python -X utf8 corpus/build_vector_index.py`，不要静默降级用稀疏结果。"
                )
            hit_doc_ids = [str(hit.doc_id) for hit in hits]
            hit_refs = [str((hit.payload or {}).get("source_ref") or "") for hit in hits]
            first_rank = next((i + 1 for i, did in enumerate(hit_doc_ids) if did in target_doc_ids), None)
            full_rank = next(
                (
                    rank
                    for rank in range(1, TOP_N + 1)
                    if any(all(ref_to_doc.get(r) in set(hit_doc_ids[:rank]) for r in group) for group in sets)
                ),
                None,
            )
            hit_at = {k: int(first_rank is not None and first_rank <= k) for k in K_VALUES}
            full_at = {k: int(full_rank is not None and full_rank <= k) for k in (5, 10)}
            found_targets = len(target_doc_ids & set(hit_doc_ids))
            records.append({
                "split": split,
                "arm": arm,
                "case_id": case_id,
                "metric_id": case.get("metric_id"),
                "query_mode": query_mode,
                "target_ref_count": len(target_doc_ids),
                "any_ref_hit": hit_at,
                "full_set_hit": full_at,
                "first_relevant_rank": first_rank,
                "mrr@10": round(1.0 / first_rank, 6) if first_rank and first_rank <= 10 else 0.0,
                "target_ref_recall@10": round(found_targets / len(target_doc_ids), 6) if target_doc_ids else 0.0,
                "latency_ms": round(elapsed_ms, 2),
                "top10_doc_ids": hit_doc_ids,
                "top10_refs": hit_refs,
                "vector_used": bool(meta.get("vector")),
                "vector_weight": cfg["weight"] if cfg["use_vector"] else 0.0,
                "vector_reason": meta.get("vector_reason") or "",
                "doc_count": meta.get("doc_count"),
                "channel_count": meta.get("channel_count"),
            })
    finally:
        settings.vector_rrf_weight = original_weight
    return records, summarize(records)


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {"n": 0}
    n = len(records)
    return {
        "n": n,
        **{f"any_ref_hit@{k}": round(sum(r["any_ref_hit"][str(k)] if isinstance(r["any_ref_hit"].get(str(k)), int) else r["any_ref_hit"].get(k, 0) for r in records) / n, 4) for k in K_VALUES},
        **{f"full_set_hit@{k}": round(sum(r["full_set_hit"].get(k, 0) for r in records) / n, 4) for k in (5, 10)},
        "mrr@10": round(statistics.mean(r["mrr@10"] for r in records), 4),
        "target_ref_recall@10": round(statistics.mean(r["target_ref_recall@10"] for r in records), 4),
        "avg_latency_ms": round(statistics.mean(r["latency_ms"] for r in records), 1),
        "p95_latency_ms": round(sorted(r["latency_ms"] for r in records)[max(0, int(n * 0.95) - 1)], 1),
        "vector_used_all": all(r["vector_used"] for r in records) if records else False,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# SentinelOps v2 卡片 RAG 检索评测",
        "",
        f"- 日期：{report['generated_at']}",
        f"- 数据集：`{report['dataset_version']}` · 语料：`{report['corpus_path']}`",
        f"- 索引：`{report['index_path']}` · 模型：`{report['vector_model']}` · 后端：{report['vector_backend']}",
        f"- Query：仅运行态字段（mode=`{report['query_mode']}`），不含 GT；检索池 `evidence_doc`，top_n={TOP_N}",
        f"- 样本量：{report['n']}；locked_test 为此前其它实验已使用过的复用验证集。",
        "- 范围：这是检索层评测，不含归因推理/工具选择，也不调用 LLM。",
        "",
        "## 主表",
        "",
        "| split | arm | n | any_ref@1 | any_ref@5 | any_ref@10 | full_set@5 | full_set@10 | MRR@10 | ref recall@10 | avg ms |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for split in report["splits"]:
        for arm in report["arms"]:
            s = report["by_split"][split][arm]
            lines.append(
                f"| {split} | {arm} | {s['n']} | {s['any_ref_hit@1']:.1%} | {s['any_ref_hit@5']:.1%} | "
                f"{s['any_ref_hit@10']:.1%} | {s['full_set_hit@5']:.1%} | {s['full_set_hit@10']:.1%} | "
                f"{s['mrr@10']:.3f} | {s['target_ref_recall@10']:.3f} | {s['avg_latency_ms']:.1f} |"
            )
    lines += [
        "",
        "## 读法与边界",
        "",
        "- `any_ref_hit`：top-k 是否含该案例 primary_sufficient_sets 中任意 ref 对应的证据文档；",
        "- `full_set_hit`：top-k 是否完整覆盖至少一个 primary sufficient set；",
        "- 旧 `rag_retrieval_report.*`（136 题/3351 块）是 pre_v1 合同/制度块检索历史，不是本报告；",
        "- 同一 locked 已用于此前的探索性归因/经验实验，结果只按复用验证集解释，不称盲测。",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--splits", default="dev,locked_test")
    parser.add_argument("--arms", default=",".join(DEFAULT_ARMS))
    parser.add_argument("--query-mode", choices=("symptom", "symptom_metric", "symptom_metric_scope"), default="symptom_metric_scope")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条；非正式预览")
    parser.add_argument("--output", type=Path, default=ROOT / "eval" / "rag_cards_v2_report.json")
    parser.add_argument("--markdown", type=Path, default=ROOT / "eval" / "rag_cards_v2_report.md")
    parser.add_argument("--metrics", type=Path, default=ROOT / "eval" / "rag_cards_v2_metrics.jsonl")
    args = parser.parse_args(argv)

    arms = [x.strip() for x in args.arms.split(",") if x.strip()]
    unknown = [a for a in arms if a not in ARMS]
    if unknown:
        raise SystemExit(f"未知 arm: {unknown}")
    splits = [x.strip() for x in args.splits.split(",") if x.strip()]
    if any(s not in SPLIT_KEYS for s in splits):
        raise SystemExit(f"未知 split: {splits}")

    events, split_ids, ref_to_doc = load_dataset()
    all_records: list[dict[str, Any]] = []
    by_split: dict[str, dict[str, Any]] = {}
    for split in splits:
        by_split[split] = {}
        for arm in arms:
            records, summary = evaluate_split(
                events, split_ids[split], split, arm,
                query_mode=args.query_mode, ref_to_doc=ref_to_doc, limit=args.limit,
            )
            all_records.extend(records)
            by_split[split][arm] = summary
            print(
                f"[{split}] {arm:12s} n={summary.get('n', 0)} "
                f"any@5={summary.get('any_ref_hit@5', 0):.1%} "
                f"full@5={summary.get('full_set_hit@5', 0):.1%} "
                f"mrr={summary.get('mrr@10', 0):.3f}"
            )
    overall_records = all_records
    overall = {arm: summarize([r for r in overall_records if r["arm"] == arm]) for arm in arms}
    meta = {}
    meta_path = index_path().with_suffix(".json")
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
    manifest = json.loads((DATASET_DIR / "manifest.json").read_text(encoding="utf-8"))
    report = {
        "schema_version": "rag_cards_v2_eval.v1",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "status": "preview" if args.limit else "ok",
        "dataset_version": manifest.get("datasetVersion") or manifest.get("dataset_version") or "sentinelops_data_v2",
        "corpus_path": str(data_paths.CORPUS_PATH),
        "index_path": str(index_path()),
        "vector_backend": "sqlite_vec" if sqlite_vec_available() else "numpy",
        "vector_model": model_name(),
        "vector_index_meta": meta,
        "query_mode": args.query_mode,
        "top_n": TOP_N,
        "splits": splits,
        "arms": arms,
        "n": len(all_records),
        "by_split": by_split,
        "overall": overall,
        "notes": [
            "仅评检索层，不调用 LLM，不含归因推理/工具选择；",
            "dev 用于开发，locked_test 是复用验证集，不能称盲测或独立 holdout；",
            "旧 rag_retrieval_report.* 是 pre_v1 合同/制度块检索历史，不是本报告。",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.metrics.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in all_records) + "\n", encoding="utf-8")
    args.markdown.write_text(render_markdown(report), encoding="utf-8")
    print(f"written: {args.output} / {args.metrics} / {args.markdown}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
