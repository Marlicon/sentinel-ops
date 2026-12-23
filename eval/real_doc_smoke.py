"""R4 真实结构样本 smoke：上传 → 解析 → 分块 → 检索 → 引用定位。

样本在 ``corpus/real_samples/``，是自撰的 3 份不同结构 DOCX（无真实客户信息）；
不进入 136 条金标回归。运行：python eval/real_doc_smoke.py
产物：eval/real_doc_smoke_report.{json,md}
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from app.contracts import service as contract_service  # noqa: E402
from app.contracts.parser import parse_document  # noqa: E402
from app.contracts.store import ContractStore  # noqa: E402
from app.rag.chunk_index import ChunkIndex, ScopeFilter  # noqa: E402
from app.rag.chunk_retriever import search_chunks  # noqa: E402
from app.rag.chunking import (  # noqa: E402
    chunk_contract,
    clearance_rank,
    flatten_contract,
)

SAMPLES_DIR = ROOT / "corpus" / "real_samples"
REPORT_PATH = ROOT / "eval" / "real_doc_smoke_report.json"
MARKDOWN_PATH = ROOT / "eval" / "real_doc_smoke_report.md"

# 自撰文本、公开无版权内容；每份样本只用于 smoke，不混入金标集。
SAMPLE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "file": "RS-21001_V1.0_multilevel.docx",
        "contract_no": "RS-21001",
        "expected_clauses": 14,
        "expected_tables": 2,
        "queries": [
            {
                "query": "甲方逾期付款超过多少天，乙方可以书面通知暂停服务？",
                "source_unit": "3.1",
                "phrase": "逾期付款超过 30 个自然日",
            },
            {
                "query": "表 A 中核心服务的恢复时间目标和恢复点目标分别是多少？",
                "source_unit": "table:表 A 服务级别与响应时限",
                "phrase": "5 分钟",
            },
            {
                "query": "P1 级故障的首次响应时限和进展通报频率是什么？",
                "source_unit": "table:表 A 服务级别与响应时限（续）",
                "phrase": "每 30 分钟",
            },
        ],
    },
    {
        "file": "RS-21002_V2.0_article_numbering.docx",
        "contract_no": "RS-21002",
        "expected_clauses": 13,
        "expected_tables": 2,
        "queries": [
            {
                "query": "乙方收到故障工单后多久内响应，多久内恢复核心功能？",
                "source_unit": "2.2",
                "phrase": "15 分钟",
            },
            {
                "query": "逾期付款超过多少天乙方有权暂停服务？",
                "source_unit": "3.2",
                "phrase": "15 个自然日",
            },
            {
                "query": "附表 1 第三档减免适用于什么月度可用性，减免比例是多少？",
                "source_unit": "table:附表 1 服务时限与赔付标准（续）",
                "phrase": "10%",
            },
        ],
    },
    {
        "file": "RS-21003_V1.0_section_numbering.docx",
        "contract_no": "RS-21003",
        "expected_clauses": 14,
        "expected_tables": 1,
        "queries": [
            {
                "query": "临时授权最长有效期不超过多久，由谁批准？",
                "source_unit": "2.2",
                "phrase": "8 小时",
            },
            {
                "query": "表 1 授权矩阵中生产变更的审批人和办理时限是什么？",
                "source_unit": "table:表 1 授权矩阵",
                "phrase": "5 个工作日",
            },
            {
                "query": "附件中的用户访问日志要保存多久？",
                "source_unit": "5.1",
                "phrase": "24 个月",
            },
        ],
    },
)


def _record_from_parsed(parsed: Any) -> dict[str, Any]:
    return {
        "contract_no": parsed.contract_no,
        "version": parsed.version,
        "doc_type": parsed.doc_type or "MAIN",
        "effective_from": parsed.effective_from,
        "effective_to": parsed.effective_to,
        "customer_name": parsed.customer_name or "",
        "confidentiality": parsed.confidentiality or "内部",
        "articles": [
            {"no": a.no, "title": a.title, "page": a.page, "kind": a.kind}
            for a in parsed.articles
        ],
        "clauses": contract_service._clauses_of(parsed),
        "tables": contract_service._tables_of(parsed),
    }


def _hit_summary(hit: dict[str, Any]) -> dict[str, Any]:
    return {
        "chunk_id": hit.get("chunk_id"),
        "doc_id": hit.get("doc_id"),
        "version": hit.get("version"),
        "source_unit": hit.get("source_unit"),
        "page": hit.get("page"),
        "char_start": hit.get("char_start"),
        "char_end": hit.get("char_end"),
        "score": hit.get("score"),
        "title": hit.get("title"),
        "text": (hit.get("text") or "")[:300],
    }


def run_smoke() -> dict[str, Any]:
    started = time.time()
    files = {spec["file"]: SAMPLES_DIR / spec["file"] for spec in SAMPLE_SPECS}
    source_hashes = {
        name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()
    }
    temp_ctx = tempfile.TemporaryDirectory(prefix="real-doc-smoke-")
    base = Path(temp_ctx.name)
    old_upload_root = contract_service.UPLOAD_ROOT
    store = ContractStore(base / "contracts.sqlite")
    upload_results: dict[str, Any] = {}
    try:
        contract_service.UPLOAD_ROOT = base / "uploads"
        for name, path in files.items():
            result = contract_service.ingest(
                name, path.read_bytes(), tenant="default", actor="real-doc-smoke",
                store=store, ocr=False,
            )
            upload_results[name] = {
                "created": bool(result.get("created")),
                "duplicate": bool(result.get("duplicate")),
                "contract_no": result.get("document", {}).get("contract_no"),
                "version": result.get("version", {}).get("version"),
            }
        parsed_docs = {name: parse_document(path) for name, path in files.items()}
        records = {
            name: _record_from_parsed(parsed) for name, parsed in parsed_docs.items()
        }
        chunks = [
            chunk
            for record in records.values()
            for chunk in chunk_contract(record, tenant="default")
        ]
        index = ChunkIndex(base / "real_sample_chunks.sqlite")
        sync_stats = index.sync(chunks)
        samples: list[dict[str, Any]] = []
        for spec in SAMPLE_SPECS:
            name = spec["file"]
            parsed = parsed_docs[name]
            record = records[name]
            flat = flatten_contract(record)
            sample_queries: list[dict[str, Any]] = []
            for query_spec in spec["queries"]:
                scope = ScopeFilter(
                    tenant="default", business_date="2026-06-01",
                    clearance_rank=clearance_rank(record.get("confidentiality") or "内部"),
                    doc_types=("contract",), chunking="structured",
                    contract_no=record["contract_no"],
                )
                hits, meta = search_chunks(
                    index, query_spec["query"], scope, top_k=3,
                    vector_weight=0.3, rerank_mode="lexical",
                    decompose=True, table_routing=True,
                )
                top = hits[0] if hits else {}
                expected_unit = query_spec["source_unit"]
                unit_span = flat.units.get(expected_unit)
                top_hit_ok = bool(
                    top
                    and top.get("doc_id") == record["contract_no"]
                    and top.get("version") == record["version"]
                    and top.get("source_unit") == expected_unit
                    and query_spec["phrase"] in (top.get("text") or "")
                )
                localisation_ok = bool(
                    top and unit_span and unit_span[0] <= int(top.get("char_start", -1))
                    and int(top.get("char_end", -1)) <= unit_span[1]
                    and int(top.get("char_start", -1)) < int(top.get("char_end", -1))
                    and query_spec["phrase"] in flat.text[unit_span[0]:unit_span[1]]
                )
                sample_queries.append(
                    {
                        "query": query_spec["query"],
                        "expected_source_unit": expected_unit,
                        "expected_phrase": query_spec["phrase"],
                        "top1_hit": top_hit_ok,
                        "localisation_ok": localisation_ok,
                        "hits": [_hit_summary(hit) for hit in hits],
                        "retrieval_metadata": {
                            key: meta.get(key)
                            for key in (
                                "channel_count", "candidate_count", "vector",
                                "rerank", "table_intent", "decomposition",
                                "subqueries", "coverage_units", "elapsed_ms",
                            )
                        },
                    }
                )
            samples.append(
                {
                    "file": name,
                    "contract_no": record["contract_no"],
                    "version": record["version"],
                    "customer": record["customer_name"],
                    "page_count": parsed.page_count,
                    "clauses": len(parsed.clauses),
                    "tables": len(parsed.tables),
                    "expected_clauses": spec["expected_clauses"],
                    "expected_tables": spec["expected_tables"],
                    "numbering": parsed.numbering,
                    "quality": parsed.quality,
                    "parse_ok": parsed.ok,
                    "warnings": parsed.warnings,
                    "upload": upload_results[name],
                    "chunk_count": sum(1 for chunk in chunks if chunk.doc_id == record["contract_no"]),
                    "queries": sample_queries,
                }
            )
    finally:
        contract_service.UPLOAD_ROOT = old_upload_root
        store.close()
        temp_ctx.cleanup()

    passed_queries = sum(
        1 for sample in samples for query in sample["queries"]
        if query["top1_hit"] and query["localisation_ok"]
    )
    total_queries = sum(len(sample["queries"]) for sample in samples)
    report = {
        "status": "ok" if passed_queries == total_queries else "partial",
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "elapsed_seconds": round(time.time() - started, 1),
        "corpus": "corpus/real_samples（自撰结构样本，不混入 136 条金标）",
        "uploaded_count": len(upload_results),
        "upload_created": sum(1 for item in upload_results.values() if item["created"]),
        "source_sha256": source_hashes,
        "index": {"backend": index.backend, "chunk_count": len(chunks), "sync": sync_stats},
        "queries_total": total_queries,
        "queries_passed": passed_queries,
        "samples": samples,
    }
    return report


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# R4 真实结构样本 smoke 报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 样本：3 份自撰 DOCX；上传成功 {report['upload_created']}/{report['uploaded_count']}",
        f"- 块索引：{report['index']['chunk_count']} 块 / {report['index']['backend']}",
        f"- 检索 smoke：{report['queries_passed']}/{report['queries_total']} 条 top1 命中且引用区间落在目标单元内",
        "- 这些样本不进入 136 条金标回归集，单独报告。",
        "",
    ]
    for sample in report["samples"]:
        lines += [
            f"## {sample['file']}",
            "",
            f"- 合同 {sample['contract_no']} {sample['version']} · {sample['customer']} · 解析 ok={sample['parse_ok']}",
            f"- {sample['page_count']} 页 / {sample['clauses']} 条（期望 {sample['expected_clauses']}）/ "
            f"{sample['tables']} 表（期望 {sample['expected_tables']}）/ 编号 {sample['numbering']} / "
            f"质量 {sample['quality']}",
            f"- 上传：{sample['upload']} · 分块 {sample['chunk_count']}",
            f"- 解析告警：{sample['warnings'] or '无'}",
            "",
        ]
        for query in sample["queries"]:
            top = query["hits"][0] if query["hits"] else {}
            lines.append(
                f"- {'PASS' if query['top1_hit'] and query['localisation_ok'] else 'FAIL'} "
                f"{query['query']} → {top.get('doc_id')}/{top.get('version')}/"
                f"{top.get('source_unit')} p{top.get('page')} "
                f"[{top.get('char_start')}:{top.get('char_end')}] "
                f"（期望 {query['expected_source_unit']}）"
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=REPORT_PATH)
    parser.add_argument("--markdown", type=Path, default=MARKDOWN_PATH)
    args = parser.parse_args(argv)
    report = run_smoke()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    args.markdown.write_text(_render_markdown(report), encoding="utf-8")
    print(json.dumps(
        {key: report[key] for key in (
            "status", "elapsed_seconds", "upload_created", "uploaded_count",
            "queries_passed", "queries_total", "index",
        )},
        ensure_ascii=False, indent=2,
    ))
    for sample in report["samples"]:
        for query in sample["queries"]:
            top = query["hits"][0] if query["hits"] else {}
            print(
                sample["contract_no"], "top1" if query["top1_hit"] else "MISS", 
                top.get("source_unit"), query["expected_source_unit"], "|", query["query"][:50],
            )
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
