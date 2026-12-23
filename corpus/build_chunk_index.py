"""构建合同 + 制度文档的块级向量索引。

默认写 ``data/runtime_v1/chunk_index.sqlite``（sqlite-vec 后端，按 content_hash 增量同步）；
传 ``--backend numpy`` 写 ``data/chunk_index.npz`` + ``chunk_index.chunks.jsonl``
作为离线回退。运行：python corpus/build_chunk_index.py
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from app.rag.chunk_index import ChunkIndex
from app.rag.chunking import (
    chunk_contract,
    chunk_policy,
    fixed_window_contract,
    fixed_window_policy,
)

from corpus.policy.specs import build_policy_docs

GOLD_DIR = ROOT / "corpus" / "contracts" / "gold_v1"


def collect_chunks(*, chunking: str = "structured") -> list:
    contract_records = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(GOLD_DIR.glob("*.json"))
    ]
    policy_docs = build_policy_docs()
    if chunking == "fixed_window":
        contract_chunks = [c for record in contract_records for c in fixed_window_contract(record)]
        policy_chunks = [c for doc in policy_docs for c in fixed_window_policy(doc)]
    else:
        contract_chunks = [c for record in contract_records for c in chunk_contract(record)]
        policy_chunks = [c for doc in policy_docs for c in chunk_policy(doc)]
    return contract_chunks + policy_chunks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument(
        "--backend", choices=["sqlite_vec", "numpy"], default=None,
        help="显式指定向量后端；默认跟随路径后缀与 sqlite-vec 可用性",
    )
    parser.add_argument(
        "--chunking", choices=["structured", "fixed_window"], default="structured",
        help="分块策略；fixed_window 仅用于消融对照",
    )
    args = parser.parse_args()
    chunks = collect_chunks(chunking=args.chunking)
    index = ChunkIndex(args.output, backend=args.backend)
    started = time.time()
    stats = index.sync(chunks)
    elapsed = round(time.time() - started, 2)
    by_type: dict[str, int] = {}
    by_tenant: dict[str, int] = {}
    for chunk in chunks:
        by_type[chunk.doc_type] = by_type.get(chunk.doc_type, 0) + 1
        by_tenant[chunk.tenant] = by_tenant.get(chunk.tenant, 0) + 1
    payload = {
        **stats,
        "chunking": args.chunking,
        "chunks_by_doc_type": by_type,
        "chunks_by_tenant": by_tenant,
        "elapsed_seconds": elapsed,
        "metadata": index.metadata(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
