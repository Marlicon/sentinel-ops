"""制度文档语料生成入口。

用法（仓库根目录）：
    python -m corpus.policy.generate                 # 生成 corpus/generated/policies.jsonl
    python -m corpus.policy.generate --stats         # 只打印数量与块规模，不落盘
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = ROOT / "corpus" / "generated" / "policies.jsonl"


def policy_to_dict(doc) -> dict:
    return asdict(doc)


def generate(out_path: Path = DEFAULT_OUT) -> list[dict]:
    from corpus.policy.specs import build_policy_docs

    docs = build_policy_docs()
    rows = [policy_to_dict(doc) for doc in docs]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--stats", action="store_true")
    args = parser.parse_args()
    from corpus.policy.specs import ORGS, build_policy_docs

    docs = build_policy_docs()
    sections = sum(
        len(chapter.sections) for doc in docs for chapter in doc.chapters
    )
    tables = sum(
        1 for doc in docs for chapter in doc.chapters for section in chapter.sections
        if section.table is not None
    )
    stats = {
        "domains": 8,
        "orgs": len(ORGS),
        "documents": len(docs),
        "sections": sections,
        "tables": tables,
        "structured_chunks": sections + tables,
    }
    if not args.stats:
        generate(args.output)
        stats["output"] = str(args.output)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
