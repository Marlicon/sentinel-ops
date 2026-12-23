"""语料构建期强校验（L2 §5）。

六项校验：
  ① ref 指向真实来源
  ② 每个 case 的 leakage_group 与 root_cause_family 完整且一致
  ③ ground_truth 与 root_cause_label 原文未进 body/title/keywords 索引字段
  ④ valid_from / valid_to 合法
  ⑤ source=annotation 与 origin=experience 的卡带 annotated_by
  ⑥ evidence_doc.redacted 段落正文未进索引字段

任一失败即中止（exit 1）。运行：python corpus/validate_corpus.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.corpus import CorpusDoc, CorpusKind

CORPUS = ROOT / "corpus"
GENERATED = CORPUS / "generated"
SOURCE = CORPUS / "source"
CORPUS_FILE = GENERATED / "corpus.jsonl"


def load_docs() -> list[CorpusDoc]:
    return [CorpusDoc.model_validate_json(line) for line in CORPUS_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_source_refs() -> set[str]:
    refs: set[str] = set()
    for metrics in (SOURCE / "metrics.jsonl", SOURCE / "tickets_resolved.jsonl"):
        if not metrics.exists():
            continue
        for line in metrics.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                if "provenance_ref" in row:
                    refs.add(row["provenance_ref"])
    return refs


def check_01_refs(docs: list[CorpusDoc], source_refs: set[str]) -> list[str]:
    errors = []
    for d in docs:
        if d.provenance.source.startswith("project1"):
            ref = d.provenance.ref
            base = ref.split("#")[0]
            if ref not in source_refs and not any(s.startswith(f"{base}#") for s in source_refs) and "#" not in ref:
                errors.append(f"[{d.id}] ① ref 无真实来源: {ref}")
    return errors


def check_02_leakage(docs: list[CorpusDoc]) -> list[str]:
    errors = []
    for d in docs:
        if d.kind != CorpusKind.ANOMALY_CASE:
            continue
        lg = d.eval_guard.leakage_group
        fam = d.eval_guard.root_cause_family
        case_id = d.payload.get("case_id")
        if not lg or lg == "*" or not fam or fam == "*":
            errors.append(f"[{d.id}] ② leakage_group/root_cause_family 不完整")
        if lg != case_id:
            errors.append(f"[{d.id}] ② leakage_group({lg}) != case_id({case_id})")
        gt = d.payload.get("ground_truth", {})
        if gt.get("root_cause_family") != fam:
            errors.append(f"[{d.id}] ② ground_truth.family 与 eval_guard 不一致")
    return errors


def check_03_no_answer_in_index(docs: list[CorpusDoc]) -> list[str]:
    errors = []
    for d in docs:
        if d.kind != CorpusKind.ANOMALY_CASE:
            continue
        indexed = " ".join([d.title, d.body, *d.keywords]).lower()
        label = d.payload.get("root_cause_label", "")
        if label and label.lower() in indexed:
            errors.append(f"[{d.id}] ③ root_cause_label 原文进入索引字段")
        gt_text = d.payload.get("ground_truth", {}).get("root_cause_text", "")
        if gt_text and gt_text.lower() in indexed:
            errors.append(f"[{d.id}] ③ ground_truth.root_cause_text 进入索引字段")
    return errors


def check_04_validity(docs: list[CorpusDoc]) -> list[str]:
    errors = []
    for d in docs:
        vf = d.scope.valid_from
        vt = d.scope.valid_to
        if vf and vt and vf > vt:
            errors.append(f"[{d.id}] ④ valid_from > valid_to")
        if not vf:
            errors.append(f"[{d.id}] ④ valid_from 缺失")
    return errors


def check_05_annotation(docs: list[CorpusDoc]) -> list[str]:
    errors = []
    for d in docs:
        needs_annotation = d.provenance.source in {"annotation", "experience"} or d.eval_guard.origin == "experience"
        if needs_annotation and not d.provenance.annotated_by:
            errors.append(f"[{d.id}] ⑤ 标注语料缺 annotated_by")
    return errors


def check_06_evidence_redaction(docs: list[CorpusDoc]) -> list[str]:
    errors = []
    for d in docs:
        if d.kind != CorpusKind.EVIDENCE_DOC:
            continue
        payload = d.payload
        # redacted 段的 chunk_text 不应与索引 body 相同
        if payload.get("redacted") is True and payload.get("chunk_text") and payload["chunk_text"] == d.body:
            errors.append(f"[{d.id}] ⑥ redacted 段正文进入索引字段")
    return errors


def main() -> int:
    if not CORPUS_FILE.exists():
        raise SystemExit(f"语料未构建：{CORPUS_FILE}，先运行 python corpus/build_corpus.py")
    docs = load_docs()
    source_refs = load_source_refs()
    checks = [
        ("① ref 完整性", lambda: check_01_refs(docs, source_refs)),
        ("② 泄漏组一致性", lambda: check_02_leakage(docs)),
        ("③ 答案未进索引", lambda: check_03_no_answer_in_index(docs)),
        ("④ 时间有效性", lambda: check_04_validity(docs)),
        ("⑤ 标注人完整", lambda: check_05_annotation(docs)),
        ("⑥ 证据脱敏", lambda: check_06_evidence_redaction(docs)),
    ]
    failures: list[str] = []
    for name, fn in checks:
        errs = fn()
        status = "PASS" if not errs else f"FAIL ({len(errs)})"
        print(f"  {name}: {status}")
        failures.extend(errs)
    if failures:
        print("\n校验失败明细：")
        for err in failures[:30]:
            print(f"  - {err}")
        return 1
    print(f"\n全部通过：{len(docs)} 条语料，六项强校验 OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
