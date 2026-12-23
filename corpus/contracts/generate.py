"""合成合同语料的生成入口。

用法（仓库根目录）：
    python -m corpus.contracts.generate                 # 生成到 corpus/contracts/out
    python -m corpus.contracts.generate --check         # 重算到临时目录并与现有文件比对
    python -m corpus.contracts.generate --write-gold    # 重新生成解析金标

产物不提交到 git（见 .gitignore），金标提交。这样仓库里只有可审阅的规格与
期望结果，二进制合同文件随时可按同一份规格重建。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from corpus.contracts.model import ContractDoc
from corpus.contracts.render import RenderResult, render_document
from corpus.contracts.render_variants import render_variant
from corpus.contracts.specs import GOLD_SELECTION, build_documents
from corpus.contracts.variants import VARIANT_GOLD_SELECTION, VariantDoc, build_variants

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = ROOT / "corpus" / "contracts" / "out"
GOLD_DIR = ROOT / "corpus" / "contracts" / "gold"
# 异构合同的金标单独放：检索评测按目录 glob 读金标，混进去会破坏「5 份主合同」的假设
GOLD_VARIANT_DIR = ROOT / "corpus" / "contracts" / "gold_variants"
TENANT = "tenant-demo"


@dataclass
class Generated:
    doc: ContractDoc | VariantDoc
    result: RenderResult

    @property
    def is_variant(self) -> bool:
        return isinstance(self.doc, VariantDoc)


def generate_all(out_dir: Path) -> list[Generated]:
    out_dir.mkdir(parents=True, exist_ok=True)
    generated = [Generated(doc, render_document(doc, out_dir)) for doc in build_documents()]
    generated.extend(Generated(doc, render_variant(doc, out_dir)) for doc in build_variants())
    (out_dir / "manifest.json").write_text(
        json.dumps(_manifest(generated), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return generated


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _clause_count(doc: ContractDoc | VariantDoc) -> int:
    if isinstance(doc, VariantDoc):
        return len(doc.all_lines)
    return sum(len(article.clauses) for article in doc.articles)


def _manifest(generated: list[Generated]) -> dict:
    items = []
    for item in generated:
        doc = item.doc
        items.append(
            {
                "file": doc.file_name,
                "format": doc.file_format,
                "contract_no": doc.contract_no,
                "version": doc.version,
                "doc_type": doc.doc_type,
                "effective_from": doc.effective_from,
                "effective_to": doc.effective_to,
                "customer_id": doc.customer_id,
                "customer_name": doc.customer_name,
                "industry": getattr(doc, "industry", ""),
                "region": getattr(doc, "region", ""),
                "amount": getattr(doc, "amount", 0.0),
                "confidentiality": doc.confidentiality,
                "tenant": TENANT,
                "variant": item.is_variant,
                "numbering": getattr(doc, "numbering", "decimal"),
                "scanned": getattr(doc, "scanned", False),
                "clause_count": _clause_count(doc),
                "page_count": item.result.page_count,
                "sha256": _sha256(item.result.path),
            }
        )
    return {"schema_version": 2, "tenant": TENANT, "documents": items}


def _gold_payload(item: Generated) -> dict:
    doc, result = item.doc, item.result
    return {
        "schema_version": 1,
        "file": doc.file_name,
        "format": doc.file_format,
        "contract_no": doc.contract_no,
        "version": doc.version,
        "doc_type": doc.doc_type,
        "effective_from": doc.effective_from,
        "effective_to": doc.effective_to,
        "customer_name": doc.customer_name,
        "confidentiality": doc.confidentiality,
        "page_count": result.page_count,
        "articles": [
            {"no": article.no, "title": article.title, "page": result.article_pages[article.no]}
            for article in doc.articles
        ],
        "clauses": [
            {"id": clause.clause_id, "page": result.clause_pages[clause.clause_id], "text": clause.text}
            for article in doc.articles
            for clause in article.clauses
        ],
        "tables": [
            {
                "caption": article.table.caption,
                "page": result.table_pages[article.table.key],
                "rows": [list(article.table.header), *[list(row) for row in article.table.rows]],
            }
            for article in doc.articles
            if article.table is not None
        ],
    }


def write_gold(generated: list[Generated], gold_dir: Path = GOLD_DIR) -> list[Path]:
    gold_dir.mkdir(parents=True, exist_ok=True)
    index = {(item.doc.contract_no, item.doc.version): item for item in generated}
    written = []
    for contract_no, version in GOLD_SELECTION:
        item = index.get((contract_no, version))
        if item is None:
            raise KeyError(f"gold selection not found: {contract_no} {version}")
        path = gold_dir / f"{contract_no}_{version}.json"
        path.write_text(
            json.dumps(_gold_payload(item), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        written.append(path)
    return written


_VARIANT_CONFIDENCE = {
    "explicit": 0.95,
    "paren": 0.80,
    "arabic": 0.80,
    "decimal_mismatch": 0.70,
    "implicit": 0.55,
}


def _variant_gold_payload(item: Generated) -> dict:
    """异构合同金标：期望的条款号、来源、置信度区间与解析告警。

    期望值全部来自规格本身（``expect_clause`` / ``source``），页码来自渲染事实，
    不经过解析器——解析器一旦把编号体系认错、在附件里丢条款、或把免责段落吞进
    上一个条款，都会在回归里直接暴露。
    """
    doc = item.doc
    assert isinstance(doc, VariantDoc)
    result = item.result

    clauses = []
    warnings: list[str] = []
    for line in doc.all_lines:
        base = _VARIANT_CONFIDENCE[line.source]
        clauses.append(
            {
                "id": line.expect_clause,
                "page": result.clause_pages[line.expect_clause],
                "text": line.body,
                "source": line.source,
                "raw_label": line.raw_label,
                "confidence_range": [round(base - 0.05, 2), round(base + 0.02, 2)],
            }
        )
        if line.source == "implicit":
            warnings.append(f"IMPLICIT_CLAUSE:{line.expect_clause}")
        if line.source == "decimal_mismatch":
            warnings.append(f"CLAUSE_NO_MISMATCH:{line.raw_label}")

    for section in doc.sections:
        if section.kind == "attachment":
            warnings.append(f"ATTACHMENT_SECTION:{section.title}")

    tables = []
    for table in doc.all_tables:
        page = result.table_pages[table.key]
        tables.append(
            {
                "caption": table.caption,
                "page": page,
                "rows": [list(row) for row in table.rows],
                "captioned": bool(table.caption),
            }
        )
        if not table.caption:
            warnings.append(f"TABLE_WITHOUT_CAPTION:p{page}")

    return {
        "schema_version": 2,
        "variant": True,
        "file": doc.file_name,
        "format": doc.file_format,
        "contract_no": doc.contract_no,
        "version": doc.version,
        "doc_type": doc.doc_type,
        "effective_from": doc.effective_from,
        "effective_to": doc.effective_to,
        "customer_name": doc.customer_name,
        "confidentiality": doc.confidentiality,
        "page_count": result.page_count,
        "expect_ok": not doc.scanned,
        "expect_scanned": doc.scanned,
        "expect_errors_contain": (
            ["SCANNED_PDF", "MISSING_METADATA", "NO_CLAUSES"] if doc.scanned else []
        ),
        "numbering": doc.numbering,
        "articles": [
            {
                "no": section.no,
                "title": section.title,
                "page": result.article_pages[section.no],
                "kind": section.kind,
            }
            for section in doc.sections
        ],
        "clauses": clauses,
        "tables": tables,
        "warnings_contain": warnings,
    }


def write_variant_gold(
    generated: list[Generated], gold_dir: Path = GOLD_VARIANT_DIR
) -> list[Path]:
    gold_dir.mkdir(parents=True, exist_ok=True)
    index = {
        (item.doc.contract_no, item.doc.version): item
        for item in generated
        if item.is_variant
    }
    written = []
    for contract_no, version in VARIANT_GOLD_SELECTION:
        item = index.get((contract_no, version))
        if item is None:
            raise KeyError(f"variant gold selection not found: {contract_no} {version}")
        path = gold_dir / f"{contract_no}_{version}.json"
        path.write_text(
            json.dumps(_variant_gold_payload(item), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        written.append(path)
    return written


def check(out_dir: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="contracts-check-") as temp:
        regenerated = generate_all(Path(temp))
        expected = {item.doc.file_name: _sha256(item.result.path) for item in regenerated}
        actual = {
            path.name: _sha256(path)
            for path in out_dir.glob("*")
            if path.suffix in {".pdf", ".docx"}
        }
        missing = sorted(set(actual) - set(expected))
        absent = sorted(set(expected) - set(actual))
        changed = sorted(name for name in set(expected) & set(actual) if expected[name] != actual[name])
        if missing or absent or changed:
            for name in absent:
                print(f"缺少文件: {name}")
            for name in missing:
                print(f"多余文件: {name}")
            for name in changed:
                print(f"内容不一致: {name}")
            return 1
    print(f"校验通过：{len(expected)} 份合同文件与规格逐字节一致")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成确定性合成合同语料")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--check", action="store_true", help="校验现有文件是否与规格一致")
    parser.add_argument("--write-gold", action="store_true", help="重新生成解析金标")
    args = parser.parse_args(argv)

    if args.check:
        return check(args.out)

    generated = generate_all(args.out)
    print(f"已生成 {len(generated)} 份合同文件 → {args.out}")
    if args.write_gold:
        paths = write_gold(generated)
        print(f"已生成 {len(paths)} 份解析金标 → {GOLD_DIR}")
        variant_paths = write_variant_gold(generated)
        print(f"已生成 {len(variant_paths)} 份异构合同金标 → {GOLD_VARIANT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
