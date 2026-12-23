"""经验回流 60×2 的离线检索预检（不调用模型、不写治理库）。

在正式对照前回答："如果模型只用 symptom / symptom+metric_id 调一次
search_experience(top_k=3)，目标机制卡会排第几？" 这只是工程上限评估，
不是模型成绩，也不能替代正式 60×2。

用法（仓库根目录）：
    python -X utf8 scripts/experience_retrieval_preflight.py
输出：eval/experience_retrieval_preflight.json
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.agent.task_specs import build_system_prompt  # noqa: E402
from app.domain.router import TaskType  # noqa: E402
from app.experience import service  # noqa: E402

import hashlib
import time

ANOMALY_PATH = ROOT / "data" / "baseline_v2" / "anomaly_events.jsonl"
OUT_PATH = ROOT / "eval" / "experience_retrieval_preflight.json"


def _locked() -> list[dict]:
    rows = []
    for line in ANOMALY_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            if event.get("ground_truth", {}).get("split") == "locked_test":
                rows.append(event)
    rows.sort(key=lambda e: int(str(e["case_id"]).split("-")[-1]))
    return rows


def _evaluate(cases: list[dict], *, query_mode: str, use_metric: bool) -> dict:
    top1 = top3 = top1_secondary = 0
    per_mech: dict[str, dict[str, int]] = {}
    misses: list[dict] = []
    for event in cases:
        gt = event["ground_truth"]
        primary = gt["primary_mechanism_id"]
        secondary = {c["mechanism_id"] for c in gt.get("causes", []) if c["mechanism_id"] != primary}
        if query_mode == "symptom":
            query = event["symptom_text"]
        elif query_mode == "symptom80":
            query = event["symptom_text"][:80]
        else:
            query = f"{event['symptom_text']} {event['metric_id']}"
        found = service.search_active_cards(
            query, metric_id=(event["metric_id"] if use_metric else None), top_k=3,
        )
        ids = [item["card_id"] for item in found["items"]]
        first = bool(ids and ids[0] == primary)
        in3 = primary in ids
        top1 += int(first)
        top3 += int(in3)
        top1_secondary += int(bool(ids and ids[0] in secondary))
        bucket = per_mech.setdefault(primary, {"n": 0, "top1": 0, "top3": 0})
        bucket["n"] += 1
        bucket["top1"] += int(first)
        bucket["top3"] += int(in3)
        if not in3:
            misses.append({"case_id": event["case_id"], "expected": primary, "top3": ids})
    return {
        "query_mode": query_mode,
        "use_metric": use_metric,
        "n": len(cases),
        "top1_hit": top1,
        "top1_rate": round(top1 / len(cases), 4),
        "top3_hit": top3,
        "top3_rate": round(top3 / len(cases), 4),
        "top1_secondary": top1_secondary,
        "mechanisms_with_zero_top1": sorted(m for m, b in per_mech.items() if b["top1"] == 0),
        "per_mechanism": dict(sorted(per_mech.items())),
        "top3_misses": misses,
    }


def main() -> int:
    cases = _locked()
    prompt = build_system_prompt(TaskType.DIAGNOSE)
    result = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "kind": "offline_retrieval_preflight_not_model_score",
        "dataset_version": "sentinelops_data_v2",
        "split": "locked_test",
        "n": len(cases),
        "active_cards": [
            {"card_id": c["card_id"], "mechanism_id": c["mechanism_id"], "version": c["version"]}
            for c in service.list_cards(status="active")["items"]
        ],
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "prompt_version": "diagnose-v2-contract-1",
        "top_k": 3,
        "evaluations": [
            _evaluate(cases, query_mode="symptom", use_metric=True),
            _evaluate(cases, query_mode="symptom80", use_metric=True),
            _evaluate(cases, query_mode="symptom", use_metric=False),
        ],
        "note": (
            "仅测初始 query 的检索排名；若模型在调查后换词再次检索，结果可能不同。"
            "top1_secondary 是 dual-cause 的次因，不一定是错误答案。"
        ),
    }
    OUT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for ev in result["evaluations"]:
        print(
            f"query={ev['query_mode']} metric={ev['use_metric']}: "
            f"top1 {ev['top1_hit']}/{ev['n']} top3 {ev['top3_hit']}/{ev['n']} "
            f"zero-top1-mechs={len(ev['mechanisms_with_zero_top1'])}"
        )
    print("written:", OUT_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
