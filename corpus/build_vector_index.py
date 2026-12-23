"""从 generated/corpus.jsonl 构建本地 bge 向量索引。

首次运行会下载约百兆模型到 corpus/index/fastembed；之后模型与索引均可离线使用。
运行：python corpus/build_vector_index.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.common import data_paths
from app.rag.vector_index import build_index

CORPUS_PATH = data_paths.CORPUS_PATH


def main() -> int:
    if not CORPUS_PATH.exists():
        raise SystemExit(f"v2 语料未构建：{CORPUS_PATH}")
    docs = [json.loads(line) for line in CORPUS_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    metadata = build_index(docs)
    print(json.dumps(metadata, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
