"""从异常事件与留出划分生成 eval/anomaly_benchmark.yaml（可复现，不手抄 45 条）。

运行：python eval/build_benchmark.py
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
import sys

sys.path.insert(0, str(ROOT / "backend"))
from app.common import data_paths  # noqa: E402

ANOMALIES = data_paths.LABELED_ANOMALIES_PATH
SPLITS = ROOT / "corpus" / "generated" / "splits.yaml"
OUT = ROOT / "eval" / "anomaly_benchmark.yaml"


def main() -> None:
    cases = [json.loads(line) for line in ANOMALIES.read_text(encoding="utf-8").splitlines() if line.strip()]
    splits = yaml.safe_load(SPLITS.read_text(encoding="utf-8"))

    families = sorted({c["ground_truth"]["root_cause_family"] for c in cases})
    axes = sorted({c["ground_truth"]["variant_axis"] for c in cases})
    tiers = dict(Counter(c["ground_truth"]["difficulty_tier"] for c in cases))

    groups = {}
    for family, group in splits["groups"].items():
        groups[family] = {
            "holdout": sorted(group["holdout_case_ids"]),
            "train": sorted(group["training_case_ids"]),
        }

    benchmark = {
        "name": "sentinel-ops-attribution-benchmark",
        "version": "1.0",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": {
            "anomalies": "data/baseline_v1/anomaly_events.jsonl",
            "splits": "corpus/generated/splits.yaml",
            "generator": "scripts/build_data_baseline_v1.py",
        },
        "strategy": splits["strategy"],
        "scale": {
            "cases": len(cases),
            "families": len(families),
            "variants_per_family": len(cases) // len(families),
            "splits_per_case": 2,
            "modes": ["no_rag", "tech_rag", "biz_rag"],
            "total_records": len(cases) * 2 * 3,
        },
        "families": families,
        "variant_axes": axes,
        "difficulty_tiers": tiers,
        "ground_truth_fields": [
            "root_cause_family", "root_cause_label", "root_cause_text",
            "expected_drill_path", "expected_owner", "expected_sop",
            "expected_evidence_refs", "cross_subtree_jump",
            "variant_axis", "variant_value", "difficulty_tier",
        ],
        "metrics": [
            "accuracy@1", "owner_hit", "sop_hit", "jump_hit",
            "cross_subtree_hit", "evidence_coverage", "avg_jump_steps",
        ],
        "groups": groups,
        "cases": [
            {
                "case_id": c["case_id"],
                "symptom_text": c["symptom_text"],
                "metric_id": c["metric_id"],
                "scope": c["scope"],
                "window": [c["window_start"], c["window_end"]],
                "leakage_group": c["leakage_group"],
                "family": c["ground_truth"]["root_cause_family"],
                "variant_axis": c["ground_truth"]["variant_axis"],
                "variant_value": c["ground_truth"]["variant_value"],
                "difficulty_tier": c["ground_truth"]["difficulty_tier"],
            }
            for c in cases
        ],
        "rules": [
            "评测某根因族时，该族案例卡整体留出（leave-one-root-cause-out）",
            "ground_truth 只用于判定，绝不进入推理链路",
            "同题同预算，三模式只改检索配置",
            "报告 in-distribution 与 out-of-distribution 双数字",
        ],
    }
    OUT.write_text(
        yaml.safe_dump(benchmark, allow_unicode=True, sort_keys=False, width=120),
        encoding="utf-8",
    )
    print(f"benchmark: {OUT.relative_to(ROOT)} cases={len(cases)} axes={axes} families={families}")


if __name__ == "__main__":
    main()
