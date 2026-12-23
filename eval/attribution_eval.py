"""T3 归因评测 runner（L1 §4.7 / L2 §8 门禁四连前置）。

- 评测集：45 case = 5 根因族 × 9 变体，全部带 ground truth。
- 三组消融：no_rag / tech_rag / biz_rag（同题同预算，只改检索配置）。
- 双数字：in-distribution（不过滤）与 out-of-distribution（leave-one-root-cause-out）。
- 指标：accuracy@1、跨子树跳转命中、派单命中、SOP 命中、证据覆盖、平均步数。
- 产出：eval/run_metrics.jsonl（逐 case 明细）+ 控制台汇总。

ground_truth 只用于判定，绝不进入 attribute() 推理链路。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

BENCHMARK_PATH = ROOT / "eval" / "anomaly_benchmark.yaml"

from app.attribution.engine import AblationMode, attribute
from app.common import data_paths
from app.domain.anomaly import AnomalyEvent

ANOMALY_PATH = data_paths.LABELED_ANOMALIES_PATH
METRICS_PATH = ROOT / "eval" / "run_metrics.jsonl"


def load_cases() -> list[AnomalyEvent]:
    return [
        AnomalyEvent.model_validate_json(line)
        for line in ANOMALY_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def judge(anomaly: AnomalyEvent, result: dict) -> dict:
    gt = anomaly.ground_truth
    top = result["hypotheses"][0] if result["hypotheses"] else None
    plan = result["frozen_plan"]
    jump = result["jump_path"]
    expected_dims = {d.split(".")[-1] for d in gt.expected_drill_path}
    actual_dims = {s.dim.split(".")[-1] for s in jump}
    return {
        "accuracy@1": 1 if top and top.family == gt.root_cause_family.value else 0,
        "owner_hit": 1 if plan and plan.owner_role == gt.expected_owner else 0,
        "sop_hit": 1 if plan and plan.sop_ref == gt.expected_sop else 0,
        "jump_hit": 1 if expected_dims & actual_dims else 0,
        "cross_subtree_hit": 1 if any(s.cross_subtree for s in jump) else 0,
        "evidence_coverage": result["evidence"]["coverage"],
    }


def aggregate(records: list[dict]) -> dict:
    if not records:
        return {}
    keys = ["accuracy@1", "owner_hit", "sop_hit", "jump_hit", "cross_subtree_hit", "evidence_coverage"]
    out = {k: round(sum(r[k] for r in records) / len(records), 4) for k in keys}
    out["avg_jump_steps"] = round(sum(r["jump_steps"] for r in records) / len(records), 2)
    out["n"] = len(records)
    return out


def run() -> dict:
    cases = load_cases()
    modes = [AblationMode.NO_RAG, AblationMode.TECH_RAG, AblationMode.BIZ_RAG]
    records: list[dict] = []

    for case in cases:
        family = case.ground_truth.root_cause_family.value
        for split in ["in_distribution", "out_of_distribution"]:
            holdout = family if split == "out_of_distribution" else None
            for mode in modes:
                result = attribute(case, mode=mode, holdout_family=holdout)
                verdict = judge(case, result)
                records.append({
                    "case_id": case.case_id,
                    "family": family,
                    "variant_axis": case.ground_truth.variant_axis.value,
                    "difficulty": case.ground_truth.difficulty_tier.value,
                    "split": split,
                    "mode": mode,
                    "jump_steps": len(result["jump_path"]),
                    **verdict,
                })

    with METRICS_PATH.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    summary: dict[str, dict] = {}
    for mode in modes:
        summary[mode] = {}
        for split in ["in_distribution", "out_of_distribution"]:
            subset = [r for r in records if r["mode"] == mode and r["split"] == split]
            summary[mode][split] = aggregate(subset)

    return {"summary": summary, "total_records": len(records), "metrics_path": str(METRICS_PATH)}


def check_benchmark(cases: list[AnomalyEvent]) -> dict:
    """评测前核对 benchmark 定义与实际数据一致，防止定义与数据漂移。"""
    if not BENCHMARK_PATH.exists():
        return {"ok": False, "reason": "benchmark_missing"}
    bm = yaml.safe_load(BENCHMARK_PATH.read_text(encoding="utf-8"))
    declared = bm["scale"]["cases"]
    actual = len(cases)
    errors = []
    if declared != actual:
        errors.append(f"声明 {declared} case，实际 {actual}")
    if set(bm["families"]) != {c.ground_truth.root_cause_family.value for c in cases}:
        errors.append("根因族不一致")
    if set(bm["variant_axes"]) != {c.ground_truth.variant_axis for c in cases}:
        errors.append("变体轴不一致")
    all_ids = {c.case_id for c in cases}
    for family, group in bm["groups"].items():
        # holdout = 本族 9 条；train = 其余 4 族共 36 条（两集合并覆盖全集）
        expected_holdout = {c.case_id for c in cases if c.ground_truth.root_cause_family.value == family}
        if set(group["holdout"]) != expected_holdout:
            errors.append(f"{family} holdout 与数据不一致")
        if set(group["holdout"]) | set(group["train"]) != all_ids:
            errors.append(f"{family} holdout+train 未覆盖全集")
        if set(group["holdout"]) & set(group["train"]):
            errors.append(f"{family} holdout 与 train 重叠")
    return {"ok": not errors, "errors": errors, "declared": declared, "actual": actual}


def main() -> None:
    consist = check_benchmark(load_cases())
    if not consist["ok"]:
        raise SystemExit(f"评测集定义校验失败：{consist}")
    print(f"benchmark 校验通过：{consist['actual']} case / {len(consist.get('errors', []))} 错误")
    out = run()
    print(f"评测完成：{out['total_records']} 条记录 → {out['metrics_path']}\n")
    for mode, splits in out["summary"].items():
        print(f"=== {mode} ===")
        for split, metrics in splits.items():
            print(f"  {split:20s} acc@1={metrics['accuracy@1']:.3f} "
                  f"owner={metrics['owner_hit']:.3f} sop={metrics['sop_hit']:.3f} "
                  f"jump={metrics['jump_hit']:.3f} cross={metrics['cross_subtree_hit']:.3f} "
                  f"ev={metrics['evidence_coverage']:.3f} steps={metrics['avg_jump_steps']} n={metrics['n']}")
        print()


if __name__ == "__main__":
    main()
