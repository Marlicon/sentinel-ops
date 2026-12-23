"""难例块级检索评测（R1/R2）：独立难例集、分 split、拒答判定与逐题诊断。

运行（仓库根目录）：
    python eval/rag_retrieval_hard_eval.py --split test
    python eval/rag_retrieval_hard_eval.py --split dev --debug-jsonl eval/rag_hard_debug.jsonl

与 ``rag_retrieval_eval.py`` 复用同一批评测函数与指标函数，但有两个口径变化：
- 难例集只对非 ambiguous、非 no_answer 的题计算 recall/MRR/引用正确率；
- no_answer 题不进入召回分母，单独报 ``no_answer_refusal_rate`` 与
  ``false_answer_count``。检索层没有生成器，拒答口径是“证据不足/低置信”，
  由 ``decide_refusal`` 在 top-1 分块的可答性覆盖分低于阈值时触发。
"""

from __future__ import annotations

import argparse
import datetime
import inspect
import json
import statistics
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(ROOT))

import rag_retrieval_eval as base  # noqa: E402

from app.rag.chunk_index import ChunkIndex, ScopeFilter  # noqa: E402
from app.rag.chunk_retriever import _query_terms, _tokenize, search_chunks  # noqa: E402
from app.rag.chunking import clearance_rank  # noqa: E402
from app.rag.vector_index import EmbedFn, model_name  # noqa: E402
from corpus.policy.specs import build_policy_docs  # noqa: E402

HARD_CASES_PATH = ROOT / "eval" / "rag_retrieval_hard_cases.yaml"
HARD_REPORT_PATH = ROOT / "eval" / "rag_retrieval_hard_report.json"
HARD_MARKDOWN_PATH = ROOT / "eval" / "rag_retrieval_hard_report.md"
TOP_K = 10
DEBUG_TOP_K = 20
SPLITS = ("dev", "test", "all")
# 证据置信度门限（R2 引入 answer_gate 后启用；R1 基线没有闸门，false_answer=12）。
# 是非问句要求更高：必须真的覆盖被问谓词，不能拿相近条款硬答；开放问句用较低
# 的词面门槛，因为口语改写后的合法回答也常常只覆盖少量字符二元组。
DEFAULT_REFUSAL_THRESHOLD = 0.2
DEFAULT_YES_NO_REFUSAL_THRESHOLD = 0.38
_YES_NO_CUES = ("是否", "有没有", "能否", "可否", "是不是")

# name → search options。R2 之后增加 rerank_mode/decompose/table_routing 开关；
# 旧调用方仍兼容 rerank=True/False。
CONFIGS: tuple[dict[str, Any], ...] = (
    {
        "name": "structured_w0.3_rerank",
        "vector_weight": 0.3,
        "rerank_mode": "lexical",
        "decompose": False,
        "table_routing": False,
        "answer_gate": False,
    },
    {
        "name": "structured_w0.3",
        "vector_weight": 0.3,
        "rerank_mode": "off",
        "decompose": False,
        "table_routing": False,
        "answer_gate": False,
    },
)
BASELINE_CONFIG_NAME = "structured_w0.3_rerank"

METRIC_DEFINITIONS = {
    **base.METRIC_DEFINITIONS,
    "no_answer_refusal_rate": (
        "no_answer 题中 decide_refusal 判定为证据不足/低置信的比例；"
        "门槛只看检索证据，不生成答案"
    ),
    "false_answer_count": (
        "no_answer 题中未被拒答（仍给出普通检索结果）的条数；越少越好"
    ),
    "false_refusal_rate": (
        "可答题中被同一拒答门判为低置信的比例；用于约束拒答阈值的副作用"
    ),
    "query_target_overlap": (
        "问题字符二元组在期望块正文中的覆盖率（多跳题取各期望单元均值）；"
        "越高说明题面与金标越像、越容易靠词面命中"
    ),
}


def load_hard_cases(path: Path = HARD_CASES_PATH) -> list[dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"难例文件为空或格式错误：{path}")
    seen: set[str] = set()
    for case in cases:
        if case["id"] in seen:
            raise ValueError(f"难例 id 重复：{case['id']}")
        seen.add(case["id"])
        if case.get("split") not in {"dev", "test"}:
            raise ValueError(f"难例 {case['id']} 缺固定 split（dev/test）")
        if bool(case.get("no_answer")) != (case.get("kind") == "no_answer"):
            raise ValueError(f"难例 {case['id']} 的 no_answer 标记与 kind 不一致")
        if case.get("ambiguous"):
            if case.get("no_answer"):
                raise ValueError(f"难例 {case['id']} 不能同时 ambiguous 与 no_answer")
            if case.get("expected"):
                raise ValueError(f"难例 {case['id']} 为 ambiguous，不应给 expected")
        if not case.get("ambiguous") and not case.get("no_answer") and not case.get("expected"):
            raise ValueError(f"难例 {case['id']} 缺 expected")
    return cases


def filter_cases(cases: list[dict[str, Any]], split: str) -> list[dict[str, Any]]:
    if split == "all":
        return list(cases)
    if split not in {"dev", "test"}:
        raise ValueError(f"只支持 dev/test/all：{split}")
    return [case for case in cases if case.get("split") == split]


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def _distribution(values: list[int | float]) -> dict[str, float]:
    if not values:
        return {"min": 0, "median": 0, "mean": 0, "max": 0}
    ordered = sorted(values)
    return {
        "min": ordered[0],
        "median": round(statistics.median(ordered), 4),
        "mean": round(sum(ordered) / len(ordered), 4),
        "max": ordered[-1],
    }


def query_text_overlap(query: str, text: str) -> float:
    """问题 token 在候选正文中的覆盖率：用于没有生成器时的低置信拒答。"""
    query_terms = _query_terms(query)
    if not query_terms:
        return 0.0
    return round(len(query_terms & set(_tokenize(text))) / len(query_terms), 4)


def query_top1_coverage(query: str, hit: dict[str, Any] | None) -> float:
    if not hit:
        return 0.0
    return query_text_overlap(query, f"{hit.get('title') or ''} {hit.get('text') or ''}")


def is_yes_no_question(query: str) -> bool:
    return any(cue in (query or "") for cue in _YES_NO_CUES)


def decide_refusal(
    hits: list[dict[str, Any]],
    query: str,
    *,
    threshold: float = DEFAULT_REFUSAL_THRESHOLD,
    yes_no_threshold: float = DEFAULT_YES_NO_REFUSAL_THRESHOLD,
) -> bool:
    """证据不足拒答：无命中或 top-1 对问题的 token 覆盖不足。

    是非问句用 ``yes_no_threshold``（默认 0.38），其他问题用 ``threshold``
    （默认 0.2）。这是检索层的保守证据闸门，不依赖答案生成；返回 True 表示应
    提示“未找到足够依据，请换问法或人工确认”，不能据此声称合同没有约定。
    """
    if not hits:
        return True
    effective = yes_no_threshold if is_yes_no_question(query) else threshold
    return query_top1_coverage(query, hits[0]) < effective


def _search_kwargs(config: dict[str, Any], embed_fn: EmbedFn | None) -> dict[str, Any]:
    sig = inspect.signature(search_chunks).parameters
    kwargs: dict[str, Any] = {
        "top_k": config.get("top_k", TOP_K),
        "vector_weight": config.get("vector_weight", 0.3),
        "embed_fn": embed_fn,
    }
    if "rerank_mode" in sig:
        kwargs["rerank_mode"] = config.get("rerank_mode", "lexical")
        for key in ("decompose", "table_routing", "llm_decompose", "rerank_top_n"):
            if key in config:
                kwargs[key] = config[key]
    else:
        kwargs["rerank"] = config.get("rerank_mode", "lexical") != "off"
    return kwargs


def _run_records(
    *,
    index: ChunkIndex,
    cases: list[dict[str, Any]],
    flats: dict[tuple[str, str, str], Any],
    texts_by_unit: dict[tuple[str, str, str, str], str],
    config: dict[str, Any],
    embed_fn: EmbedFn | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    records: list[dict[str, Any]] = []
    debug_lines: list[dict[str, Any]] = []
    status: dict[str, Any] = {"name": config["name"], "status": "ok"}
    for case in cases:
        scope = ScopeFilter(
            tenant=case["tenant"],
            business_date=case["business_date"],
            clearance_rank=clearance_rank(case.get("clearance", "内部")),
            doc_types=(case["doc_type"],),
            chunking="structured",
            contract_no=case.get("contract_no"),
        )
        hits, metadata = search_chunks(
            index, case["query"], scope, **{**_search_kwargs(config, embed_fn),
                                              "top_k": config.get("top_k", TOP_K)}
        )
        record = base.evaluate_case(case, hits, flats)
        record["split"] = case.get("split")
        record["ambiguous"] = bool(case.get("ambiguous"))
        record["no_answer"] = bool(case.get("no_answer"))
        record["expected"] = case.get("expected") or []
        record["forbidden"] = case.get("forbidden") or []
        record["pool_size"] = int(metadata.get("candidate_count", 0))
        record["query_top1_coverage"] = query_top1_coverage(case["query"], hits[0] if hits else None)
        record["query_top1_score"] = round(float(hits[0].get("score", 0.0)), 6) if hits else 0.0

        if case.get("expected"):
            overlaps = []
            for exp in case["expected"]:
                target = texts_by_unit.get(
                    (case["doc_type"], exp["doc_id"], exp["version"], exp["source_unit"]), ""
                )
                overlaps.append(query_text_overlap(case["query"], target))
            record["query_target_overlap"] = round(sum(overlaps) / len(overlaps), 4)
        else:
            record["query_target_overlap"] = None

        record["diagnostic_hits"] = [
            {
                "rank": rank,
                "chunk_id": hit.get("chunk_id"),
                "doc_id": hit.get("doc_id"),
                "version": hit.get("version"),
                "source_unit": hit.get("source_unit"),
                "clause_no": hit.get("clause_no"),
                "section_no": hit.get("section_no"),
                "policy_id": hit.get("policy_id"),
                "contract_no": hit.get("contract_no"),
                "page": hit.get("page"),
                "score": hit.get("score"),
                "rrf_score": hit.get("rrf_score"),
                "bm25_score": hit.get("bm25_score"),
                "keyword_score": hit.get("keyword_score"),
                "vector_score": hit.get("vector_score"),
                "rerank_score": hit.get("rerank_score"),
                "title": hit.get("title"),
                "text": hit.get("text"),
                "channel_ranks": hit.get("channel_ranks"),
            }
            for rank, hit in enumerate(hits, start=1)
        ]
        record["retrieval_metadata"] = metadata
        records.append(record)

        if config.get("debug"):
            debug_lines.append(
                {
                    "id": case["id"],
                    "split": case.get("split"),
                    "kind": case.get("kind"),
                    "query": case["query"],
                    "doc_type": case["doc_type"],
                    "expected": case.get("expected") or [],
                    "forbidden": case.get("forbidden") or [],
                    "ambiguous": bool(case.get("ambiguous")),
                    "no_answer": bool(case.get("no_answer")),
                    "config": config["name"],
                    "metrics": {
                        key: record[key]
                        for key in (
                            "recall_at_1", "recall_at_5", "recall_at_10",
                            "reciprocal_rank", "citation_accuracy",
                            "doc_version_accuracy", "forbidden_top1",
                            "scope_violations", "query_target_overlap",
                            "query_top1_coverage",
                        )
                    },
                    "retrieval_metadata": metadata,
                    "hits": record["diagnostic_hits"],
                }
            )
    return records, status, debug_lines, []


def _would_refuse(
    record: dict[str, Any],
    query: str,
    threshold: float,
    yes_no_threshold: float | None = None,
) -> bool:
    hits = record.get("diagnostic_hits") or []
    hit = {"title": hits[0].get("title"), "text": hits[0].get("text")} if hits else None
    return decide_refusal(
        [hit] if hit else [],
        query,
        threshold=threshold,
        yes_no_threshold=threshold if yes_no_threshold is None else yes_no_threshold,
    )


def _by_kind(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record["ambiguous"] or record["no_answer"]:
            continue
        grouped.setdefault(record["kind"], []).append(record)
    return {kind: _aggregate_for_kind(items) for kind, items in sorted(grouped.items())}


def _aggregate_for_kind(records: list[dict[str, Any]]) -> dict[str, Any]:
    metrics = base.aggregate(records)
    metrics["forbidden_top1_count"] = sum(r["forbidden_top1"] for r in records)
    return metrics


def aggregate_hard(
    records: list[dict[str, Any]],
    cases_by_id: dict[str, dict[str, Any]],
    *,
    threshold: float,
    yes_no_threshold: float | None = None,
    answer_gate: bool = True,
) -> dict[str, Any]:
    if yes_no_threshold is None:
        yes_no_threshold = threshold
    scored = [r for r in records if not r["ambiguous"] and not r["no_answer"]]
    metrics = base.aggregate(scored)
    metrics["forbidden_top1_count"] = sum(r["forbidden_top1"] for r in scored)
    no_answer = [r for r in records if r["no_answer"]]
    answerable = [r for r in records if not r["no_answer"] and not r["ambiguous"]]
    effective = threshold if answer_gate else 0.0
    effective_yes_no = yes_no_threshold if answer_gate else 0.0
    refused = 0
    false_refusals = 0
    for record in no_answer:
        if _would_refuse(
            record, cases_by_id[record["id"]]["query"], effective, effective_yes_no
        ):
            refused += 1
    for record in answerable:
        if _would_refuse(
            record, cases_by_id[record["id"]]["query"], effective, effective_yes_no
        ):
            false_refusals += 1
    metrics.update(
        {
            "answer_gate": bool(answer_gate),
            "no_answer_count": len(no_answer),
            "no_answer_refusal_rate": round(refused / len(no_answer), 4) if no_answer else 0.0,
            "no_answer_refused_count": refused,
            "false_answer_count": len(no_answer) - refused,
            "no_answer_threshold": effective,
            "no_answer_yes_no_threshold": effective_yes_no,
            "false_refusal_count": false_refusals,
            "false_refusal_rate": round(false_refusals / len(answerable), 4) if answerable else 0.0,
            "answerable_scored_count": len(answerable),
        }
    )
    return metrics


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight, 2)


def latency_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    latencies = [
        float((r.get("retrieval_metadata") or {}).get("rerank_latency_ms", 0) or 0)
        for r in records
        if (r.get("retrieval_metadata") or {}).get("rerank")
    ]
    search_latencies = [
        float((r.get("retrieval_metadata") or {}).get("elapsed_ms", 0) or 0)
        for r in records
    ]
    tokens = sum(
        int((r.get("retrieval_metadata") or {}).get("rerank_tokens", 0) or 0)
        for r in records
    )
    return {
        "rerank_latency_ms_p50": _percentile(latencies, 0.50),
        "rerank_latency_ms_p95": _percentile(latencies, 0.95),
        "rerank_latency_ms_mean": _mean(latencies),
        "search_latency_ms_p50": _percentile(search_latencies, 0.50),
        "search_latency_ms_p95": _percentile(search_latencies, 0.95),
        "rerank_tokens_total": tokens,
    }


def _failure_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    failures = [
        r for r in records
        if not r["ambiguous"] and not r["no_answer"]
        and (r["recall_at_5"] == 0 or r["citation_accuracy"] == 0 or r["forbidden_top1"])
    ]
    failures.sort(key=lambda r: (r["citation_accuracy"], r["recall_at_5"], r["id"]))
    return failures


def _failure_item(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "kind": record["kind"],
        "split": record["split"],
        "query": record["query"],
        "expected": record["expected"],
        "recall_at_1": record["recall_at_1"],
        "recall_at_5": record["recall_at_5"],
        "citation_accuracy": record["citation_accuracy"],
        "doc_version_accuracy": record["doc_version_accuracy"],
        "forbidden_top1": record["forbidden_top1"],
        "query_target_overlap": record.get("query_target_overlap"),
        "top3": record["top3"],
        "diagnostic_top3": [
            {
                "rank": hit["rank"], "doc_id": hit["doc_id"], "version": hit["version"],
                "source_unit": hit["source_unit"], "score": hit["score"],
            }
            for hit in record["diagnostic_hits"][:3]
        ],
    }


def _case_report(
    cases: list[dict[str, Any]], records: list[dict[str, Any]]
) -> dict[str, Any]:
    kind_counts = Counter(case.get("kind", "") for case in cases)
    by_doc_type = Counter(case.get("doc_type", "") for case in cases)
    by_tenant = Counter(case.get("tenant", "") for case in cases)
    unique_queries = len({case["query"] for case in cases})
    no_contract_no = [c for c in cases if not c.get("contract_no")]
    contract_cases = [c for c in cases if c.get("doc_type") == "contract"]
    contract_without_no = [c for c in contract_cases if not c.get("contract_no")]
    pools = [r["pool_size"] for r in records]
    overlaps = [
        r["query_target_overlap"] for r in records
        if r.get("query_target_overlap") is not None
    ]
    return {
        "total": len(cases),
        "scored": sum(1 for c in cases if not c.get("ambiguous") and not c.get("no_answer")),
        "ambiguous": sum(1 for c in cases if c.get("ambiguous")),
        "no_answer": sum(1 for c in cases if c.get("no_answer")),
        "unique_query_ratio": round(unique_queries / len(cases), 4) if cases else 0.0,
        "no_contract_no_filter_ratio": round(len(no_contract_no) / len(cases), 4) if cases else 0.0,
        "contract_without_contract_no_ratio": (
            round(len(contract_without_no) / len(contract_cases), 4) if contract_cases else 0.0
        ),
        "by_kind": dict(sorted(kind_counts.items())),
        "by_doc_type": dict(sorted(by_doc_type.items())),
        "by_tenant": dict(sorted(by_tenant.items())),
        "split_counts": dict(sorted(Counter(c.get("split") for c in cases).items())),
        "pool_size": _distribution(pools),
        "query_target_overlap": {
            "mean": _mean(overlaps),
            "median": round(statistics.median(overlaps), 4) if overlaps else 0.0,
            "share_ge_0_5": round(sum(1 for x in overlaps if x >= 0.5) / len(overlaps), 4)
            if overlaps else 0.0,
        },
    }


def _expected_text(record: dict[str, Any]) -> str:
    return ", ".join(
        f"{e['doc_id']}/{e['version']}/{e['source_unit']}" for e in record.get("expected", [])
    ) or "（无，no_answer/ambiguous）"


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# 块级检索难例评测报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- split：`{report['split']}`；模型：`{report['model']}`；后端：`{report['backend']}`",
        f"- 用例：{report['cases']['total']} 条（计分 {report['cases']['scored']}、"
        f"no_answer {report['cases']['no_answer']}、ambiguous {report['cases']['ambiguous']}）",
        f"- 唯一 query 比例：{report['cases']['unique_query_ratio']:.2%}；"
        f"无合同号过滤占比：{report['cases']['no_contract_no_filter_ratio']:.2%}",
        f"- 候选池中位：{report['cases']['pool_size']['median']} 块；"
        f"query-目标词面覆盖均值：{report['cases']['query_target_overlap']['mean']:.4f}",
        "",
        "## 配置对比",
        "",
        "| 配置 | rerank | 向量权重 | recall@1 | recall@5 | MRR@10 | 引用正确率 | 版本覆盖通过率 | forbidden top1 | 拒答率 | false answer | false refusal | rerank p95 ms | search p95 ms | tokens |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for config in report["configs"]:
        if config.get("status") != "ok":
            lines.append(
                f"| {config['name']} | {config.get('rerank_mode', '—')} | "
                f"{config.get('vector_weight', '—')} | — | — | — | — | — | — | — | — | — | — | — | — |"
            )
            continue
        m = config["metrics"]
        lines.append(
            f"| {config['name']} | {config.get('rerank_mode', '—')} | "
            f"{config.get('vector_weight', '—')} | {m['recall@1']:.4f} | {m['recall@5']:.4f} | "
            f"{m['mrr@10']:.4f} | {m['citation_accuracy']:.4f} | "
            f"{m['version_override_pass_rate']:.4f} | {m['forbidden_top1_rate']:.4f} | "
            f"{m['no_answer_refusal_rate']:.4f} | {m['false_answer_count']} | "
            f"{m['false_refusal_rate']:.4f} | {m.get('rerank_latency_ms_p95', 0):.1f} | "
            f"{m.get('search_latency_ms_p95', 0):.1f} | {m.get('rerank_tokens_total', 0)} |"
        )
    lines += ["", "## 分题型（基线配置）", ""]
    baseline = next(
        (c for c in report["configs"] if c["name"] == report.get("baseline_config")),
        report["configs"][0],
    )
    if baseline.get("status") == "ok":
        lines.append("| 题型 | 用例数 | recall@5 | MRR@10 | 引用正确率 | 文档版本正确率 |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
        for kind, m in baseline.get("by_kind", {}).items():
            lines.append(
                f"| {kind} | {m['count']} | {m['recall@5']:.4f} | {m['mrr@10']:.4f} | "
                f"{m['citation_accuracy']:.4f} | {m['doc_version_accuracy']:.4f} |"
            )
    lines += ["", "## 失败分布", ""]
    for kind, count in report.get("failure_by_kind", {}).items():
        lines.append(f"- {kind}：{count} 条")
    if not report.get("failure_by_kind"):
        lines.append("- 无失败样例")
    lines += ["", "## 可读失败样例（至少 5 条）", ""]
    for item in report.get("failure_examples", [])[:12]:
        top3 = ", ".join(
            f"{h.get('doc_id')}/{h.get('version')}/{h.get('source_unit')}" for h in item["top3"]
        )
        lines.append(
            f"- **{item['id']}**（{item['kind']}）：{item['query']}  \n"
            f"  期望 {_expected_text(item)}；top-3 为 {top3 or '无'}"
        )
    lines += [
        "",
        "## 指标定义",
        "",
    ]
    for name, definition in report.get("metric_definitions", {}).items():
        lines.append(f"- **{name}**：{definition}")
    lines += [
        "",
        "## 口径",
        "",
        report.get("no_answer_definition", ""),
        "",
        f"本报告的 `--split` 为 `{report['split']}`；dev 用于看失败和调参，"
        "test 为锁定口径，不按 test 失败逐题改题。",
        "",
    ]
    return "\n".join(lines)


def _index_corpus(index: ChunkIndex, chunks: list[Any], stats: dict[str, Any]) -> dict[str, Any]:
    by_type: dict[str, int] = {}
    by_tenant: dict[str, int] = {}
    for chunk in chunks:
        by_type[chunk.doc_type] = by_type.get(chunk.doc_type, 0) + 1
        by_tenant[chunk.tenant] = by_tenant.get(chunk.tenant, 0) + 1
    return {
        "backend": index.backend,
        "chunk_count": len(chunks),
        "by_doc_type": by_type,
        "by_tenant": by_tenant,
        "document_versions": len({(c.doc_type, c.doc_id, c.version) for c in chunks}),
        "sync": stats,
    }


def _texts_by_unit(chunks: list[Any]) -> dict[tuple[str, str, str, str], str]:
    grouped: dict[tuple[str, str, str, str], list[str]] = {}
    for chunk in chunks:
        key = (chunk.doc_type, chunk.doc_id, chunk.version, chunk.source_unit)
        grouped.setdefault(key, []).append(str(chunk.text or ""))
    return {key: " ".join(parts) for key, parts in grouped.items()}


def run_hard_evaluation(
    *,
    cases: list[dict[str, Any]] | None = None,
    split: str = "test",
    contract_records: list[dict[str, Any]] | None = None,
    policy_docs: list[Any] | None = None,
    embed_fn: EmbedFn | None = None,
    backend: str | None = None,
    work_dir: Path | None = None,
    configs: tuple[dict[str, Any], ...] | list[dict[str, Any]] = CONFIGS,
    refusal_threshold: float = DEFAULT_REFUSAL_THRESHOLD,
    yes_no_refusal_threshold: float = DEFAULT_YES_NO_REFUSAL_THRESHOLD,
    debug_jsonl: Path | None = None,
) -> dict[str, Any]:
    cases = cases if cases is not None else load_hard_cases()
    selected = filter_cases(cases, split)
    contract_records = (
        contract_records if contract_records is not None else base.load_contract_records()
    )
    policy_docs = policy_docs if policy_docs is not None else list(build_policy_docs())
    flats = base._flatten_all(contract_records, policy_docs)
    chunks = base.build_chunks("structured", contract_records, policy_docs)
    texts_by_unit = _texts_by_unit(chunks)

    ctx = tempfile.TemporaryDirectory(prefix="rag-hard-eval-") if work_dir is None else None
    base_dir = Path(ctx.name) if ctx else Path(work_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    try:
        suffix = ".npz" if (backend or "").lower() in {"numpy", "npz"} else ".sqlite"
        index = ChunkIndex(base_dir / f"chunk_index_hard{suffix}", backend=backend)
        stats = index.sync(chunks, embed_fn=embed_fn)
        config_results: list[dict[str, Any]] = []
        debug_lines: list[dict[str, Any]] = []
        for cfg in configs:
            config = dict(cfg)
            if debug_jsonl:
                config["debug"] = True
                config.setdefault("top_k", DEBUG_TOP_K)
            records, status, lines, _ = _run_records(
                index=index, cases=selected, flats=flats,
                texts_by_unit=texts_by_unit, config=config, embed_fn=embed_fn,
            )
            metrics = aggregate_hard(
                records, {c["id"]: c for c in selected},
                threshold=refusal_threshold,
                yes_no_threshold=yes_no_refusal_threshold,
                answer_gate=bool(config.get("answer_gate", False)),
            )
            metrics.update(latency_metrics(records))
            # 对基线口径的分题型统计（不含 no_answer 与 ambiguous）
            by_kind = _by_kind(records)
            failures = _failure_records(records)
            requested_mode = config.get("rerank_mode", "lexical")
            semantic_applied = sum(
                1 for record in records
                if (record.get("retrieval_metadata") or {}).get("rerank_effective_mode")
                == requested_mode
            ) if requested_mode in {"cross_encoder", "llm"} else None
            if requested_mode in {"cross_encoder", "llm"} and not semantic_applied:
                fallback_reason = next(
                    (
                        (record.get("retrieval_metadata") or {}).get("rerank_reason")
                        for record in records
                        if (record.get("retrieval_metadata") or {}).get("rerank_reason")
                    ),
                    "semantic_reranker_unavailable",
                )
                config_results.append(
                    {
                        "name": config["name"], "status": "skipped",
                        "reason": fallback_reason,
                        "requested_mode": requested_mode,
                        "vector_weight": config.get("vector_weight", 0.3),
                        "decompose": config.get("decompose"),
                        "table_routing": config.get("table_routing"),
                    }
                )
                debug_lines.extend(lines)
                continue
            if status.get("status") == "skipped":
                config_results.append({"name": config["name"], **status})
                continue
            config_results.append(
                {
                    "name": config["name"],
                    "status": "ok",
                    "vector_weight": config.get("vector_weight", 0.3),
                    "rerank_mode": config.get("rerank_mode", "lexical"),
                    "rerank": config.get("rerank_mode", "lexical") != "off",
                    "decompose": config.get("decompose"),
                    "table_routing": config.get("table_routing"),
                    "answer_gate": bool(config.get("answer_gate", False)),
                    "rerank_applied_queries": semantic_applied,
                    "rerank_fallback_queries": (
                        len(records) - semantic_applied
                        if semantic_applied is not None else 0
                    ),
                    "metrics": metrics,
                    "by_kind": by_kind,
                    "records": records,
                }
            )
            debug_lines.extend(lines)
        baseline_name = next(
            (c["name"] for c in config_results
             if c["name"] == BASELINE_CONFIG_NAME and c.get("status") == "ok"),
            config_results[0]["name"] if config_results else "",
        )
        baseline = next(
            (c for c in config_results if c["name"] == baseline_name and c.get("status") == "ok"),
            None,
        )
        failures = _failure_records(baseline["records"]) if baseline else []
        failure_examples = [_failure_item(r) for r in failures[:12]]
        # 确保至少 5 条跨题型的可读失败样例（若存在）
        if baseline and failures:
            by_kind_first: dict[str, dict[str, Any]] = {}
            for rec in failures:
                by_kind_first.setdefault(rec["kind"], _failure_item(rec))
            failure_examples = list(by_kind_first.values())
            for rec in failures:
                if len(failure_examples) >= 5:
                    break
                item = _failure_item(rec)
                if item["id"] not in {x["id"] for x in failure_examples}:
                    failure_examples.append(item)
            failure_examples = failure_examples[:12]

        report: dict[str, Any] = {
            "status": "ok",
            "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "split": split,
            "model": model_name() if embed_fn is None else "injected_embed_fn",
            "backend": index.backend,
            "elapsed_seconds": round(time.time() - started, 2),
            "metric_definitions": METRIC_DEFINITIONS,
            "refusal_thresholds": {
                "open_question": refusal_threshold,
                "yes_no_question": yes_no_refusal_threshold,
            },
            "no_answer_definition": (
                "检索层证据不足/低置信拒答：无命中或 top-1 分块对问题的字符二元组覆盖率"
                f"低于阈值（开放问句 {refusal_threshold}，是非问句 {yes_no_refusal_threshold}）。"
                "只在配置 answer_gate=true 时启用；R1 基线 structured_w0.3_rerank 没有闸门，"
                "所以 false_answer_count 等于 no_answer 题数。该口径只衡量是否给出低置信"
                "提示，不等同于生成模型声称合同没有约定。"
            ),
            "corpus": _index_corpus(index, chunks, stats),
            "cases": _case_report(selected, baseline["records"] if baseline else []),
            "baseline_config": baseline_name,
            "configs": [
                {key: value for key, value in item.items() if key != "records"}
                for item in config_results
            ],
            "failure_count": len(failures),
            "failure_by_kind": dict(sorted(Counter(r["kind"] for r in failures).items())),
            "failure_examples": failure_examples,
            "failures": [_failure_item(r) for r in failures],
            "no_answer_failures": [
                _failure_item(r) for r in (baseline["records"] if baseline else [])
                if r["no_answer"] and not _would_refuse(
                    r,
                    next(c["query"] for c in selected if c["id"] == r["id"]),
                    refusal_threshold if baseline.get("answer_gate") else 0.0,
                    (yes_no_refusal_threshold if baseline.get("answer_gate") else 0.0),
                )
            ],
            "reproduce": "python eval/rag_retrieval_hard_eval.py --split test",
        }
        if debug_jsonl:
            debug_jsonl.parent.mkdir(parents=True, exist_ok=True)
            debug_jsonl.write_text(
                "\n".join(json.dumps(line, ensure_ascii=False) for line in debug_lines) + "\n",
                encoding="utf-8",
            )
            report["debug_jsonl"] = str(debug_jsonl)
        return report
    finally:
        if ctx is not None:
            ctx.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=SPLITS, default="test")
    parser.add_argument("--cases", type=Path, default=HARD_CASES_PATH)
    parser.add_argument("--backend", choices=["sqlite_vec", "numpy"], default=None)
    parser.add_argument(
        "--work-dir", type=Path, default=None,
        help="复用本地索引目录：首次构建，后续按 content_hash 增量同步（调参提速用）",
    )
    parser.add_argument("--output", type=Path, default=HARD_REPORT_PATH)
    parser.add_argument("--markdown", type=Path, default=HARD_MARKDOWN_PATH)
    parser.add_argument(
        "--debug-jsonl", type=Path, default=None,
        help="逐题写出 top-20 候选、分项分与检索元数据（不写进正式 summary）",
    )
    parser.add_argument("--limit", type=int, default=0, help="仅调试前 N 条，不用于正式产物")
    parser.add_argument("--refusal-threshold", type=float, default=DEFAULT_REFUSAL_THRESHOLD)
    parser.add_argument(
        "--yes-no-refusal-threshold", type=float,
        default=DEFAULT_YES_NO_REFUSAL_THRESHOLD,
    )
    parser.add_argument(
        "--profiles", default="baseline",
        help="baseline/off/lexical/cross_encoder/llm/weights；逗号分隔可多选",
    )
    args = parser.parse_args(argv)
    cases = load_hard_cases(args.cases)
    selected = filter_cases(cases, args.split)
    if args.limit:
        selected = selected[: args.limit]
        # 保持 cases 原样：run_hard_evaluation 会再次按 split 过滤，这里传入全集
    configs: list[dict[str, Any]] = []
    names = [part.strip() for part in args.profiles.split(",") if part.strip()]
    tuned = {
        "name": "structured_w0.3_rerank_routed",
        "vector_weight": 0.3, "rerank_mode": "lexical",
        "decompose": True, "table_routing": True, "answer_gate": True,
    }
    for name in names or ["baseline"]:
        if name == "baseline":
            configs.extend([dict(c) for c in CONFIGS])
        elif name == "off":
            configs.append({"name": "structured_w0.3_off", "vector_weight": 0.3,
                            "rerank_mode": "off", "decompose": False,
                            "table_routing": False, "answer_gate": False})
        elif name == "lexical":
            configs.append({"name": "structured_w0.3_rerank", "vector_weight": 0.3,
                            "rerank_mode": "lexical", "decompose": False,
                            "table_routing": False, "answer_gate": False})
        elif name in {"cross_encoder", "llm"}:
            configs.append({"name": f"structured_w0.3_{name}", "vector_weight": 0.3,
                            "rerank_mode": name, "decompose": False, "table_routing": False,
                            "answer_gate": True})
        elif name in {"cross_encoder_routed", "llm_routed"}:
            mode = name.removesuffix("_routed")
            configs.append({"name": f"structured_w0.3_{mode}_routed",
                            "vector_weight": 0.3, "rerank_mode": mode,
                            "decompose": True, "table_routing": True, "answer_gate": True})
        elif name == "weights":
            for weight in (0.0, 0.3, 0.7, 1.0):
                configs.append({"name": f"routed_w{weight}", "vector_weight": weight,
                                "rerank_mode": "lexical", "decompose": True,
                                "table_routing": True, "answer_gate": True})
        elif name == "multihop":
            configs.append({"name": "structured_w0.3_rerank_multihop",
                            "vector_weight": 0.3, "rerank_mode": "lexical",
                            "decompose": True, "table_routing": False, "answer_gate": True})
        elif name in {"tuned", "routed"}:
            configs.append(dict(tuned))
        else:
            raise SystemExit(f"未知 profile：{name}")
    report = run_hard_evaluation(
        cases=selected if args.limit else cases,
        split=args.split,
        backend=args.backend,
        work_dir=args.work_dir,
        configs=configs,
        refusal_threshold=args.refusal_threshold,
        yes_no_refusal_threshold=args.yes_no_refusal_threshold,
        debug_jsonl=args.debug_jsonl,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.markdown.write_text(_render_markdown(report), encoding="utf-8")
    print(json.dumps(
        {
            "split": report["split"], "backend": report["backend"],
            "elapsed_seconds": report["elapsed_seconds"], "cases": report["cases"],
            "configs": [
                {"name": c["name"], "status": c.get("status", "ok"),
                 **({"metrics": c["metrics"]} if c.get("metrics") else {})}
                for c in report["configs"]
            ],
            "failure_count": report["failure_count"],
            "failure_by_kind": report["failure_by_kind"],
        },
        ensure_ascii=False, indent=2,
    ))
    print(f"report: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
