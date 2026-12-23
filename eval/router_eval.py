"""路由评测：跑 router_cases.yaml，输出分类准确率/误分派率/澄清率。

运行：python eval/router_eval.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.router.engine import route

CASES = ROOT / "eval" / "router_cases.yaml"
OUT = ROOT / "eval" / "router_metrics.json"


def main() -> int:
    data = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    cases = data["cases"]
    results = []
    correct = 0
    route_cases = 0
    clarify_cases = 0
    clarify_hit = 0

    for case in cases:
        result = route(case["text"])
        expected_decision = case["expected_decision"]
        decision_ok = result.decision.value == expected_decision
        task_ok = True
        if expected_decision == "route":
            route_cases += 1
            task_ok = result.task_type is not None and result.task_type.value == case["expected_task"]
            if decision_ok and task_ok:
                correct += 1
        else:
            clarify_cases += 1
            if decision_ok:
                clarify_hit += 1
        results.append(
            {
                "id": case["id"],
                "text": case["text"],
                "expected_task": case.get("expected_task"),
                "expected_decision": expected_decision,
                "got_task": result.task_type.value if result.task_type else None,
                "got_decision": result.decision.value,
                "confidence": result.confidence,
                "complexity": result.complexity.value,
                "pass": bool(decision_ok and task_ok),
            }
        )

    metrics = {
        "total": len(cases),
        "route_accuracy": round(correct / route_cases, 4) if route_cases else 0,
        "clarify_recall": round(clarify_hit / clarify_cases, 4) if clarify_cases else 0,
        "overall_pass_rate": round(sum(r["pass"] for r in results) / len(results), 4),
        "route_cases": route_cases,
        "clarify_cases": clarify_cases,
        "cases": results,
    }
    OUT.write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"路由准确率: {metrics['route_accuracy']:.0%} ({correct}/{route_cases})")
    print(f"澄清召回率: {metrics['clarify_recall']:.0%} ({clarify_hit}/{clarify_cases})")
    print(f"总体通过率: {metrics['overall_pass_rate']:.0%} ({sum(r['pass'] for r in results)}/{len(results)})")
    for r in results:
        if not r["pass"]:
            print(f"  FAIL {r['id']}: 期望 {r['expected_task']}/{r['expected_decision']} "
                  f"得到 {r['got_task']}/{r['got_decision']}")
    return 0 if metrics["overall_pass_rate"] == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
