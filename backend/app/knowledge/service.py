"""知识运营台服务：CRUD / 版本 / 灰度 / 影响面预览 / 回滚。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from app.common import data_paths
from app.knowledge import overlay
from app.rag import store as rag_store
from app.rag.retriever import retrieve

ROOT = Path(__file__).resolve().parents[3]
ANOMALIES = data_paths.LABELED_ANOMALIES_PATH
REPORTS = ROOT / "data" / "reports"


def _base_docs() -> list[dict]:
    return list(rag_store.load_docs(use_overlay=False))


def list_docs(kind: str | None = None, query: str = "", limit: int = 100) -> dict:
    docs = overlay.apply_overlay(_base_docs())
    if kind:
        docs = [d for d in docs if d["kind"] == kind]
    if query:
        needle = query.lower()
        docs = [d for d in docs if needle in (d["title"] + d["body"] + " ".join(d.get("keywords", []))).lower()]
    current = overlay.read_overlay()
    return {
        "items": docs[:limit],
        "total": len(docs),
        "overlay_version": current["version"],
        "gray_docs": list(current.get("gray", {}).keys()),
    }


def get_doc(doc_id: str) -> dict | None:
    return next((d for d in overlay.apply_overlay(_base_docs()) if d["id"] == doc_id), None)


def _commit(change: dict, actor: str, reason: str, current: dict | None = None) -> dict:
    """写入已变异的 overlay；版本快照由调用方在变异前保存。"""
    current = current if current is not None else overlay.read_overlay()
    current["version"] += 1
    current.setdefault("changes", []).append({**change, "actor": actor, "reason": reason})
    overlay.write_overlay(current)
    rag_store.invalidate_cache()
    return current


def patch_doc(doc_id: str, patch: dict, actor: str, reason: str, gray_scope: dict | None = None) -> dict:
    if get_doc(doc_id) is None:
        return {"found": False, "doc_id": doc_id}
    current = overlay.read_overlay()
    overlay.save_version(current, actor, reason)  # 快照必须是变更前的状态
    current["patches"].setdefault(doc_id, {}).update(patch)
    if gray_scope:
        current["gray"][doc_id] = gray_scope
    return _commit({"action": "patch", "doc_id": doc_id, "patch": patch, "gray": gray_scope}, actor, reason, current)


def add_doc(doc: dict, actor: str, reason: str) -> dict:
    current = overlay.read_overlay()
    overlay.save_version(current, actor, reason)
    current["added"] = [d for d in current["added"] if d.get("id") != doc.get("id")] + [doc]
    return _commit({"action": "add", "doc_id": doc.get("id", "")}, actor, reason, current)


def disable_doc(doc_id: str, actor: str, reason: str) -> dict:
    current = overlay.read_overlay()
    overlay.save_version(current, actor, reason)
    if doc_id not in current["disabled"]:
        current["disabled"].append(doc_id)
    return _commit({"action": "disable", "doc_id": doc_id}, actor, reason, current)


def rollback(version_id: str, actor: str) -> dict | None:
    result = overlay.rollback(version_id, actor)
    if result is not None:
        rag_store.invalidate_cache()
    return result


def _anomalies() -> list[dict]:
    return [json.loads(line) for line in ANOMALIES.read_text(encoding="utf-8").splitlines() if line.strip()]


def _reports_citing(doc_id: str) -> list[str]:
    if not REPORTS.exists():
        return []
    return [
        path.stem for path in REPORTS.glob("*.json")
        if doc_id in path.read_text(encoding="utf-8")
    ]


def preview_impact(doc_id: str, patch: dict, sample_size: int = 9) -> dict:
    """预测影响面（反向索引）并与真实重跑对比，给出预测准确率。"""
    cases = _anomalies()[:sample_size]
    predicted_cases = [
        c["case_id"] for c in cases
        if doc_id in json.dumps(c.get("ground_truth", {}).get("expected_evidence_refs", []), ensure_ascii=False)
        or doc_id in c.get("symptom_text", "")
    ]
    predicted_reports = _reports_citing(doc_id)
    current = overlay.read_overlay()
    preview = json.loads(json.dumps(current))
    preview["patches"].setdefault(doc_id, {}).update(patch)

    def snapshot(ov: dict) -> dict[str, list[str]]:
        docs = overlay.apply_overlay(_base_docs(), ov)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "corpus.jsonl"
            path.write_text(
                "\n".join(json.dumps(d, ensure_ascii=False) for d in docs), encoding="utf-8"
            )
            original = rag_store.CORPUS_PATH
            rag_store.CORPUS_PATH = str(path)
            rag_store.load_docs.cache_clear()
            try:
                return {
                    case["case_id"]: [h.doc_id for h in retrieve(case["symptom_text"], top_n=8)]
                    for case in cases
                }
            finally:
                rag_store.CORPUS_PATH = original
                rag_store.load_docs.cache_clear()

    before = snapshot(current)
    after = snapshot(preview)
    changed_cases = [cid for cid in before if before[cid] != after[cid]]
    hit = set(predicted_cases) & set(changed_cases)
    accuracy = round(len(hit) / len(changed_cases), 4) if changed_cases else (1.0 if not predicted_cases else 0.0)
    return {
        "doc_id": doc_id,
        "patch": patch,
        "predicted": {
            "eval_cases": predicted_cases,
            "reports": predicted_reports,
            "subscriptions": [
                r["rule_id"] for r in json.loads(json.dumps(current.get("changes", [])))
                if doc_id in json.dumps(r, ensure_ascii=False)
            ],
        },
        "actual_rerun": {
            "sampled_cases": len(cases),
            "changed_cases": changed_cases,
            "rank_changes": sum(1 for cid in before if before[cid] != after[cid]),
        },
        "prediction_accuracy": accuracy,
    }


def corpus_status() -> dict:
    docs = _base_docs()
    current = overlay.read_overlay()
    kinds: dict[str, int] = {}
    for doc in docs:
        kinds[doc["kind"]] = kinds.get(doc["kind"], 0) + 1
    return {
        "base_docs": len(docs),
        "by_kind": kinds,
        "overlay_version": current["version"],
        "patched_docs": list(current.get("patches", {}).keys()),
        "added_docs": len(current.get("added", [])),
        "disabled_docs": current.get("disabled", []),
        "versions": len(overlay.list_versions()),
    }
