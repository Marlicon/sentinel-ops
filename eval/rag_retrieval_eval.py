"""块级检索评测：recall@k、MRR、引用正确率与分块/重排/向量权重消融。

运行（仓库根目录）：
    python eval/rag_retrieval_eval.py                 # 真实本地 bge 模型 + sqlite-vec
    python eval/rag_retrieval_eval.py --backend numpy # 离线回退后端对照

数据：
- 合同：corpus/contracts/gold/*.json（10 份金标版本，225 个结构化块）
- 制度：corpus/policy/specs.py 确定性生成的 64 份文档（2176 个结构化块）
- 用例：eval/rag_retrieval_cases.yaml（136 条，覆盖条款问答、口语改写、表格、
  版本覆盖、多跳与租户/密级作用域）

指标定义见 report["metric_definitions"]：recall@k 要求用例期望的全部引用单元
都进入 top-k；引用正确率要求 top-1 命中块的原文区间完整落在目标条款/章节/表格
区间内且条款定位一致；作用域违规统计任何越过租户/密级/生效日期/文档类型的命中。
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from app.rag.chunk_index import ChunkIndex, ScopeFilter
from app.rag.chunk_retriever import search_chunks
from app.rag.chunking import (
    Chunk,
    chunk_contract,
    chunk_policy,
    clearance_rank,
    fixed_window_contract,
    fixed_window_policy,
    flatten_contract,
    flatten_policy,
)
from app.rag.vector_index import EmbedFn, model_name

from corpus.policy.specs import build_policy_docs

GOLD_DIR = ROOT / "corpus" / "contracts" / "gold"
CASES_PATH = ROOT / "eval" / "rag_retrieval_cases.yaml"
REPORT_PATH = ROOT / "eval" / "rag_retrieval_report.json"
MARKDOWN_PATH = ROOT / "eval" / "rag_retrieval_report.md"
TOP_K = 10
BASELINE_NAME = "structured_w0.3"
CONFIGS: tuple[dict[str, Any], ...] = (
    {"name": "structured_w0.3", "chunking": "structured", "vector_weight": 0.3, "rerank": False},
    {"name": "structured_w0.0", "chunking": "structured", "vector_weight": 0.0, "rerank": False},
    {"name": "structured_w1.0", "chunking": "structured", "vector_weight": 1.0, "rerank": False},
    {"name": "structured_w0.3_rerank", "chunking": "structured", "vector_weight": 0.3, "rerank": True},
    {"name": "fixed_w0.3", "chunking": "fixed_window", "vector_weight": 0.3, "rerank": False},
)
# 只在 --extra-r2 或专门调参时追加，不改变旧集的 5 配置默认口径。
R2_CONFIGS: tuple[dict[str, Any], ...] = (
    {
        "name": "structured_w0.3_rerank_routed",
        "chunking": "structured",
        "vector_weight": 0.3,
        "rerank": True,
        "rerank_mode": "lexical",
        "decompose": True,
        "table_routing": True,
    },
    {
        "name": "structured_w0.3_rerank_decompose",
        "chunking": "structured",
        "vector_weight": 0.3,
        "rerank": True,
        "rerank_mode": "lexical",
        "decompose": True,
        "table_routing": False,
    },
)
METRIC_DEFINITIONS = {
    "recall@k": "用例 expected 中每个引用单元都在 top-k 中有相关命中块；多跳题要求全部命中",
    "mrr@10": "第一个相关命中块名次的倒数（top-10 内），多跳题取首个相关命中",
    "citation_accuracy": "top-1 命中块引用正确：结构化分块要求文档/版本一致、原文区间完整落在期望条款/章节/表格区间内且定位单元一致；定长滑窗无条款定位，按窗口覆盖期望单元区间比例≥0.90 判定；多跳题另要求全部期望在 top-5 内",
    "doc_version_accuracy": "top-1 命中的文档与版本正确（不要求定位到具体条款），用于区分为「找对文件但引用定位不准」",
    "version_override_pass_rate": "版本覆盖题中 top-1 引用正确且未命中被覆盖旧版/新版的 forbidden 单元",
    "scope_violations": "返回命中中越过租户、密级上限、生效日期或文档类型的条数（应为 0）",
}


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"用例文件为空或格式错误：{path}")
    return cases


def load_contract_records(gold_dir: Path = GOLD_DIR) -> list[dict[str, Any]]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(gold_dir.glob("*.json"))
    ]


def _flatten_all(
    contract_records: list[dict[str, Any]], policy_docs: list[Any]
) -> dict[tuple[str, str, str], Any]:
    flats: dict[tuple[str, str, str], Any] = {}
    for record in contract_records:
        flats[("contract", record["contract_no"], record["version"])] = flatten_contract(record)
    for doc in policy_docs:
        flats[("policy", doc.policy_id, doc.version)] = flatten_policy(doc)
    return flats


def build_chunks(
    chunking: str,
    contract_records: list[dict[str, Any]],
    policy_docs: list[Any],
) -> list[Chunk]:
    if chunking == "fixed_window":
        contract_chunks = [c for record in contract_records for c in fixed_window_contract(record)]
        policy_chunks = [c for doc in policy_docs for c in fixed_window_policy(doc)]
    else:
        contract_chunks = [c for record in contract_records for c in chunk_contract(record)]
        policy_chunks = [c for doc in policy_docs for c in chunk_policy(doc)]
    return contract_chunks + policy_chunks


def _hit_span(hit: dict[str, Any]) -> tuple[int, int]:
    return int(hit.get("char_start") or 0), int(hit.get("char_end") or 0)


def _exp_span(flat: Any, expected: dict[str, Any]) -> tuple[int, int]:
    span = flat.units.get(expected["source_unit"])
    if span is None:
        raise KeyError(
            f"期望引用单元不存在：{expected['doc_id']} {expected['version']} "
            f"{expected['source_unit']}"
        )
    return span


def _same_location(hit: dict[str, Any], expected: dict[str, Any]) -> bool:
    return hit.get("doc_id") == expected["doc_id"] and hit.get("version") == expected["version"]


def _hit_relevant(
    hit: dict[str, Any], expected: dict[str, Any], flat: Any
) -> bool:
    if not _same_location(hit, expected):
        return False
    hit_unit = hit.get("source_unit") or ""
    exp_unit = expected.get("source_unit") or ""
    if hit_unit and exp_unit:
        return hit_unit == exp_unit
    hit_start, hit_end = _hit_span(hit)
    exp_start, exp_end = _exp_span(flat, expected)
    # 定长滑窗没有条款定位：只要窗口完整覆盖目标条款/章节/表格区间即算相关；
    # 跨边界或截断目标单元的窗口不算命中。
    return hit_start <= exp_start and exp_end <= hit_end


def _citation_correct(
    hit: dict[str, Any] | None, expected: dict[str, Any], flat: Any
) -> bool:
    if hit is None or not _same_location(hit, expected):
        return False
    hit_unit = hit.get("source_unit") or ""
    exp_unit = expected.get("source_unit") or ""
    if hit_unit and exp_unit and hit_unit != exp_unit:
        return False
    hit_start, hit_end = _hit_span(hit)
    exp_start, exp_end = _exp_span(flat, expected)
    if hit_unit and exp_unit:
        # 结构化分块展示真实引用定位：块区间必须完整落在目标单元内
        return exp_start <= hit_start and hit_end <= exp_end and hit_end > hit_start
    # 定长滑窗没有条款定位：按窗口覆盖目标单元区间的比例判断是否引对，
    # 避免 220 字窗口在几十字条款上因「必须被条款包含」而恒为 0
    if hit_end <= hit_start or exp_end <= exp_start:
        return False
    overlap = max(0, min(hit_end, exp_end) - max(hit_start, exp_start))
    return overlap / (exp_end - exp_start) >= 0.9


def _forbidden_hit(
    hit: dict[str, Any] | None, forbidden: list[dict[str, Any]], flats: dict[tuple[str, str, str], Any]
) -> bool:
    if hit is None:
        return False
    for item in forbidden:
        flat = flats.get((hit.get("doc_type", ""), item["doc_id"], item["version"]))
        if flat is None:
            continue
        if _hit_relevant(hit, item, flat):
            return True
    return False


def _scope_violations(hit: dict[str, Any], case: dict[str, Any]) -> int:
    violations = 0
    if hit.get("tenant") != case["tenant"]:
        violations += 1
    if int(hit.get("clearance_rank") or 0) > clearance_rank(case.get("clearance", "内部")):
        violations += 1
    if hit.get("doc_type") != case.get("doc_type"):
        violations += 1
    date = case["business_date"]
    if not (hit.get("effective_from", "") <= date <= hit.get("effective_to", "9999-12-31")):
        violations += 1
    if case.get("contract_no") and hit.get("contract_no") != case["contract_no"]:
        violations += 1
    return violations


def evaluate_case(
    case: dict[str, Any],
    hits: list[dict[str, Any]],
    flats: dict[tuple[str, str, str], Any],
) -> dict[str, Any]:
    doc_type = case["doc_type"]
    expected = case.get("expected") or []
    forbidden = case.get("forbidden") or []
    relevant_hits = {
        exp_key: [
            rank
            for rank, hit in enumerate(hits, start=1)
            if _hit_relevant(hit, exp, flats[(doc_type, exp["doc_id"], exp["version"])])
        ]
        for exp_key, exp in enumerate(expected)
    }
    recall_at: dict[int, int] = {}
    for k in (1, 5, 10):
        top = hits[:k]
        if not expected:
            recall_at[k] = 0
        else:
            recall_at[k] = int(
                all(
                    any(
                        _hit_relevant(hit, exp, flats[(doc_type, exp["doc_id"], exp["version"])])
                        for hit in top
                    )
                    for exp in expected
                )
            )
    first_relevant_rank = min(
        (ranks[0] for ranks in relevant_hits.values() if ranks), default=None
    )
    mrr = round(1 / first_relevant_rank, 4) if first_relevant_rank else 0.0
    top1 = hits[0] if hits else None
    top1_citation_ok = bool(
        top1
        and any(
            _citation_correct(
                top1, exp, flats[(doc_type, exp["doc_id"], exp["version"])]
            )
            for exp in expected
        )
    )
    citation_accuracy = int(top1_citation_ok and recall_at[5] == 1)
    doc_version_accuracy = int(
        bool(top1 and any(_same_location(top1, exp) for exp in expected))
    )
    forbidden_top1 = int(_forbidden_hit(top1, forbidden, flats))
    violations = sum(_scope_violations(hit, case) for hit in hits)
    record: dict[str, Any] = {
        "id": case["id"],
        "kind": case.get("kind", ""),
        "doc_type": doc_type,
        "tenant": case["tenant"],
        "business_date": case["business_date"],
        "query": case["query"],
        "recall_at_1": recall_at[1],
        "recall_at_5": recall_at[5],
        "recall_at_10": recall_at[10],
        "reciprocal_rank": mrr,
        "citation_accuracy": citation_accuracy,
        "doc_version_accuracy": doc_version_accuracy,
        "forbidden_top1": forbidden_top1,
        "scope_violations": violations,
        "top3": [
            {
                "chunk_id": hit.get("chunk_id"),
                "score": hit.get("score"),
                "source_unit": hit.get("source_unit"),
                "version": hit.get("version"),
                "doc_id": hit.get("doc_id"),
            }
            for hit in hits[:3]
        ],
    }
    if forbidden:
        record["version_override_pass"] = int(citation_accuracy == 1 and forbidden_top1 == 0)
    return record


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
    override = [r for r in records if "version_override_pass" in r]
    return {
        "count": len(records),
        "recall@1": _mean([r["recall_at_1"] for r in records]),
        "recall@5": _mean([r["recall_at_5"] for r in records]),
        "recall@10": _mean([r["recall_at_10"] for r in records]),
        "mrr@10": _mean([r["reciprocal_rank"] for r in records]),
        "citation_accuracy": _mean([r["citation_accuracy"] for r in records]),
        "doc_version_accuracy": _mean([r["doc_version_accuracy"] for r in records]),
        "forbidden_top1_rate": _mean([r["forbidden_top1"] for r in override]) if override else 0.0,
        "version_override_pass_rate": _mean(
            [r["version_override_pass"] for r in override]
        ) if override else 0.0,
        "scope_violations": sum(r["scope_violations"] for r in records),
    }


def _by_kind(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    kinds: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        kinds.setdefault(record["kind"], []).append(record)
    return {kind: aggregate(items) for kind, items in sorted(kinds.items())}


def _index_stats(index: ChunkIndex, chunks: list[Chunk], stats: dict[str, Any]) -> dict[str, Any]:
    by_type: dict[str, int] = {}
    by_tenant: dict[str, int] = {}
    for chunk in chunks:
        by_type[chunk.doc_type] = by_type.get(chunk.doc_type, 0) + 1
        by_tenant[chunk.tenant] = by_tenant.get(chunk.tenant, 0) + 1
    docs = {(chunk.doc_type, chunk.doc_id, chunk.version) for chunk in chunks}
    return {
        "backend": index.backend,
        "chunk_count": len(chunks),
        "document_versions": len(docs),
        "by_doc_type": by_type,
        "by_tenant": by_tenant,
        "sync": stats,
        "metadata": index.metadata(),
    }


def _incremental_resync_check(index: ChunkIndex, chunks: list[Chunk], embed_fn: EmbedFn | None) -> dict[str, Any]:
    """同一批块再同步一次，验证按哈希跳过、零编码。"""
    stats = index.sync(chunks, embed_fn=embed_fn)
    return {
        "embedded": stats["embedded"],
        "unchanged": stats["unchanged"],
        "added": stats["added"],
        "updated": stats["updated"],
        "removed": stats["removed"],
    }


def _answers(
    corpus: dict[str, Any],
    configs: list[dict[str, Any]],
    incremental: dict[str, Any],
    backend: str,
) -> dict[str, str]:
    by_name = {config["name"]: config for config in configs}
    base = by_name[BASELINE_NAME]["metrics"]
    sparse = by_name["structured_w0.0"]["metrics"]
    heavy = by_name["structured_w1.0"]["metrics"]
    rerank = by_name["structured_w0.3_rerank"]["metrics"]
    fixed = by_name["fixed_w0.3"]["metrics"]
    structured_chunks = corpus["structured"]["chunk_count"]
    fixed_chunks = corpus["fixed_window"]["chunk_count"]
    return {
        "怎么切块": (
            f"合同条款与表格逐条/逐表成块，制度文档按章-节-表成块，保留版本、页码、"
            f"条款/章节号与原文区间；超长条款按句边界切分并记录 part。结构化分块共 "
            f"{structured_chunks} 块（合同 {corpus['structured']['by_doc_type'].get('contract', 0)}、"
            f"制度 {corpus['structured']['by_doc_type'].get('policy', 0)}），"
            f"朴素定长滑窗 {fixed_chunks} 块。引用正确率 structured={base['citation_accuracy']:.4f} "
            f"vs fixed_window={fixed['citation_accuracy']:.4f}，recall@5 "
            f"{base['recall@5']:.4f} vs {fixed['recall@5']:.4f}。"
        ),
        "什么向量库": (
            f"sqlite-vec（vec0 虚表，{backend} 后端）：chunk_meta 存定位与正文，vec_chunks 存向量"
            f"并复制租户/密级等级/生效区间/文档类型/合同号等列，作用域条件直接写进 MATCH 查询先过滤；"
            f"按 content_hash 增量同步，重复同步 embedded={incremental['embedded']}、"
            f"unchanged={incremental['unchanged']}；保留 numpy+npz 离线回退。全部配置作用域违规 "
            f"{sum(c['metrics']['scope_violations'] for c in configs)} 条。"
        ),
        "效果怎么评": (
            f"{base['count']} 条用例上 recall@5={base['recall@5']:.4f}、MRR@10={base['mrr@10']:.4f}、"
            f"引用正确率={base['citation_accuracy']:.4f}。消融：向量权重 0→0.3→1.0 的 recall@5 "
            f"{sparse['recall@5']:.4f}→{base['recall@5']:.4f}→{heavy['recall@5']:.4f}；"
            f"词面 rerank 引用正确率 {base['citation_accuracy']:.4f}→{rerank['citation_accuracy']:.4f}；"
            f"定长滑窗 recall@5={fixed['recall@5']:.4f}、文档版本正确率={fixed['doc_version_accuracy']:.4f}、"
            f"引用正确率={fixed['citation_accuracy']:.4f}。"
        ),
    }


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# 块级检索评测报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 模型：`{report['model']}`；向量后端：`{report['backend']}`",
        (
            f"- 用例：{report['cases']['total']} 条；语料：结构化 "
            f"{report['corpus']['structured']['chunk_count']} 块 / 定长滑窗 "
            f"{report['corpus']['fixed_window']['chunk_count']} 块"
        ),
        "",
        "## 消融结果",
        "",
        "| 配置 | 分块 | 向量权重 | rerank | recall@1 | recall@5 | recall@10 | MRR@10 | 引用正确率 | 文档版本正确率 | 版本覆盖通过率 | 作用域违规 |",
        "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for config in report["configs"]:
        m = config["metrics"]
        lines.append(
            f"| {config['name']} | {config['chunking']} | {config['vector_weight']} | "
            f"{'开' if config['rerank'] else '关'} | {m['recall@1']:.4f} | {m['recall@5']:.4f} | "
            f"{m['recall@10']:.4f} | {m['mrr@10']:.4f} | {m['citation_accuracy']:.4f} | "
            f"{m['doc_version_accuracy']:.4f} | {m['version_override_pass_rate']:.4f} | "
            f"{m['scope_violations']} |"
        )
    lines += ["", "## 三个问题", ""]
    for question, answer in report["answers"].items():
        lines += [f"### {question}", "", answer, ""]
    lines += ["## 基线失败样例", ""]
    failures = report.get("failures") or []
    if not failures:
        lines.append("基线配置无失败样例。")
    else:
        lines.append("| 用例 | 类型 | recall@5 | 引用正确 | top-3 |")
        lines.append("| --- | --- | ---: | ---: | --- |")
        for item in failures[:20]:
            top3 = ", ".join(
                f"{hit.get('doc_id')}/{hit.get('version')}/{hit.get('source_unit') or '-'}"
                for hit in item.get("top3", [])
            )
            lines.append(
                f"| {item['id']} | {item['kind']} | {item['recall_at_5']} | "
                f"{item['citation_accuracy']} | {top3} |"
            )
    lines += ["", "## 指标定义", ""]
    for name, definition in METRIC_DEFINITIONS.items():
        lines.append(f"- **{name}**：{definition}")
    lines.append("")
    return "\n".join(lines)


def run_evaluation(
    *,
    cases: list[dict[str, Any]] | None = None,
    contract_records: list[dict[str, Any]] | None = None,
    policy_docs: list[Any] | None = None,
    embed_fn: EmbedFn | None = None,
    backend: str | None = None,
    work_dir: Path | None = None,
    configs: tuple[dict[str, Any], ...] = CONFIGS,
) -> dict[str, Any]:
    cases = cases if cases is not None else load_cases()
    contract_records = (
        contract_records if contract_records is not None else load_contract_records()
    )
    policy_docs = policy_docs if policy_docs is not None else list(build_policy_docs())
    flats = _flatten_all(contract_records, policy_docs)
    temp_ctx = tempfile.TemporaryDirectory(prefix="rag-retrieval-eval-") if work_dir is None else None
    base_dir = Path(temp_ctx.name) if temp_ctx else Path(work_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    try:
        indexes: dict[str, tuple[ChunkIndex, list[Chunk], dict[str, Any]]] = {}
        corpus: dict[str, Any] = {}
        for chunking in dict.fromkeys(config["chunking"] for config in configs):
            chunks = build_chunks(chunking, contract_records, policy_docs)
            suffix = ".npz" if (backend or "").lower() in {"numpy", "npz"} else ".sqlite"
            index = ChunkIndex(
                base_dir / f"chunk_index_{chunking}{suffix}", backend=backend
            )
            stats = index.sync(chunks, embed_fn=embed_fn)
            indexes[chunking] = (index, chunks, stats)
            corpus[chunking] = _index_stats(index, chunks, stats)

        if backend is None:
            backend_used = indexes[next(iter(indexes))][0].backend
        else:
            backend_used = indexes[next(iter(indexes))][0].backend

        incremental = {}
        if "structured" in indexes:
            index, chunks, _ = indexes["structured"]
            incremental = _incremental_resync_check(index, chunks, embed_fn)

        results: list[dict[str, Any]] = []
        for config in configs:
            index, _, _ = indexes[config["chunking"]]
            records: list[dict[str, Any]] = []
            for case in cases:
                scope = ScopeFilter(
                    tenant=case["tenant"],
                    business_date=case["business_date"],
                    clearance_rank=clearance_rank(case.get("clearance", "内部")),
                    doc_types=(case["doc_type"],),
                    chunking=config["chunking"],
                    contract_no=case.get("contract_no"),
                )
                search_options: dict[str, Any] = {
                    "top_k": TOP_K,
                    "vector_weight": config["vector_weight"],
                    "rerank": config["rerank"],
                    "embed_fn": embed_fn,
                }
                for key in ("rerank_mode", "decompose", "table_routing"):
                    if key in config:
                        search_options[key] = config[key]
                hits, _ = search_chunks(index, case["query"], scope, **search_options)
                records.append(evaluate_case(case, hits, flats))
            results.append({
                "name": config["name"],
                "chunking": config["chunking"],
                "vector_weight": config["vector_weight"],
                "rerank": config["rerank"],
                **{
                    key: config[key] for key in ("rerank_mode", "decompose", "table_routing")
                    if key in config
                },
                "metrics": aggregate(records),
                "by_kind": _by_kind(records),
                "records": records,
            })
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()

    baseline = next(item for item in results if item["name"] == BASELINE_NAME)
    failures = [
        record
        for record in baseline["records"]
        if record["recall_at_5"] == 0 or record["citation_accuracy"] == 0
    ]
    failures.sort(key=lambda item: (item["citation_accuracy"], item["recall_at_5"], item["id"]))
    by_name = {item["name"]: item for item in results}
    kind_counts: dict[str, int] = {}
    type_counts: dict[str, int] = {}
    tenant_counts: dict[str, int] = {}
    for case in cases:
        kind_counts[case.get("kind", "")] = kind_counts.get(case.get("kind", ""), 0) + 1
        type_counts[case.get("doc_type", "")] = type_counts.get(case.get("doc_type", ""), 0) + 1
        tenant_counts[case.get("tenant", "")] = tenant_counts.get(case.get("tenant", ""), 0) + 1
    report: dict[str, Any] = {
        "status": "ok",
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "model": model_name() if embed_fn is None else "injected_embed_fn",
        "backend": backend_used,
        "elapsed_seconds": round(time.time() - started, 2),
        "metric_definitions": METRIC_DEFINITIONS,
        "corpus": corpus,
        "incremental_resync": incremental,
        "cases": {
            "total": len(cases),
            "by_kind": kind_counts,
            "by_doc_type": type_counts,
            "by_tenant": tenant_counts,
        },
        "configs": [
            {key: value for key, value in item.items() if key != "records"}
            for item in results
        ],
        "ablation": {
            "chunking": {
                "structured": by_name[BASELINE_NAME]["metrics"],
                "fixed_window": by_name.get("fixed_w0.3", {}).get("metrics", {}),
            },
            "vector_weight": {
                "0.0": by_name.get("structured_w0.0", {}).get("metrics", {}),
                "0.3": by_name.get("structured_w0.3", {}).get("metrics", {}),
                "1.0": by_name.get("structured_w1.0", {}).get("metrics", {}),
            },
            "rerank": {
                "off": by_name.get("structured_w0.3", {}).get("metrics", {}),
                "lexical_on": by_name.get("structured_w0.3_rerank", {}).get("metrics", {}),
            },
        },
        "failures": [
            {
                "id": record["id"],
                "kind": record["kind"],
                "query": record["query"],
                "recall_at_5": record["recall_at_5"],
                "citation_accuracy": record["citation_accuracy"],
                "forbidden_top1": record["forbidden_top1"],
                "top3": record["top3"],
            }
            for record in failures
        ],
        "failure_count": len(failures),
    }
    report["answers"] = _answers(corpus, report["configs"], incremental, backend_used)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=["sqlite_vec", "numpy"], default=None)
    parser.add_argument("--output", type=Path, default=REPORT_PATH)
    parser.add_argument("--markdown", type=Path, default=MARKDOWN_PATH)
    parser.add_argument("--cases", type=Path, default=CASES_PATH)
    parser.add_argument(
        "--work-dir", type=Path, default=None,
        help="复用本地索引目录：首次构建，后续按 content_hash 增量同步（调参提速用）",
    )
    parser.add_argument(
        "--extra-r2", action="store_true",
        help="在旧 5 配置之外追加 R2 的分解/路由配置（用 --output 另存，不改默认报告口径）",
    )
    parser.add_argument(
        "--limit", type=int, default=0, help="仅跑前 N 条用例（调试用，不用于正式产物）",
    )
    args = parser.parse_args()
    cases = load_cases(args.cases)
    if args.limit:
        cases = cases[: args.limit]
    report = run_evaluation(
        cases=cases,
        backend=args.backend,
        work_dir=args.work_dir,
        configs=CONFIGS + R2_CONFIGS if args.extra_r2 else CONFIGS,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    args.markdown.write_text(_render_markdown(report), encoding="utf-8")
    summary = {
        "backend": report["backend"],
        "model": report["model"],
        "elapsed_seconds": report["elapsed_seconds"],
        "corpus": {
            key: {"chunk_count": value["chunk_count"], "by_doc_type": value["by_doc_type"]}
            for key, value in report["corpus"].items()
        },
        "configs": [
            {"name": config["name"], "metrics": config["metrics"]}
            for config in report["configs"]
        ],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"report: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
