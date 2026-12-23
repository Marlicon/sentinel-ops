"""门禁四连：防泄漏 → 回归零退步 → 新增通过 ≥ 1 → 成本与步数约束。"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime
from pathlib import Path

from app.common import data_paths
from app.config import settings
from app.domain.anomaly import AnomalyEvent
from app.eval import service
from app.rag.retriever import retrieve

ROOT = Path(__file__).resolve().parents[3]
VALIDATOR_PATH = ROOT / "corpus" / "validate_corpus.py"
ANOMALY_PATH = data_paths.LABELED_ANOMALIES_PATH
DECISIONS_PATH = ROOT / "eval" / "gate_decisions.jsonl"
REGRESSION_REPORT_PATH = ROOT / "eval" / "regression_report.md"


def _validator() -> object:
    spec = importlib.util.spec_from_file_location("corpus_validator", VALIDATOR_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载语料校验器")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def leakage_check() -> dict:
    """构建期六项强校验 + 运行期留出过滤抽检。"""
    errors: list[str] = []
    try:
        validator = _validator()
        docs = validator.load_docs()
        refs = validator.load_source_refs()
        for name in (
            "check_01_refs", "check_02_leakage", "check_03_no_answer_in_index",
            "check_04_validity", "check_05_annotation", "check_06_evidence_redaction",
        ):
            errors.extend(getattr(validator, name)(docs, refs) if name == "check_01_refs" else getattr(validator, name)(docs))
    except Exception as exc:  # noqa: BLE001 - 校验器异常需转为门禁失败项
        errors.append(f"校验器异常：{type(exc).__name__}: {exc}")

    runtime: list[str] = []
    for line in ANOMALY_PATH.read_text(encoding="utf-8").splitlines()[:3]:
        if not line.strip():
            continue
        case = AnomalyEvent.model_validate_json(line)
        family = case.ground_truth.root_cause_family.value
        hits = retrieve(case.symptom_text, holdout_family=family, top_n=20)
        leaked = [h.doc_id for h in hits if h.kind in {"anomaly_case", "evidence_doc"} and h.root_cause_family == family]
        if leaked:
            runtime.append(f"{case.case_id}/{family}: {leaked[:3]}")
    return {
        "passed": not errors and not runtime,
        "build_errors": errors[:10],
        "runtime_leaks": runtime,
        "docs_checked": len(validator.load_docs()) if "validator" in locals() else 0,
    }


def _raw_baseline() -> dict:
    if not service.BASELINE_PATH.exists():
        return {}
    return json.loads(service.BASELINE_PATH.read_text(encoding="utf-8"))


def regression_check(current: dict | None = None) -> dict:
    current = current or service.summary()
    base = _raw_baseline()
    if not current.get("available") or not base.get("summary"):
        return {"passed": False, "reason": "缺少当前评测或基线"}
    regressions: list[dict] = []
    for mode, splits in base["summary"].items():
        for split, metrics in splits.items():
            now = current["by_mode"][mode][split]
            for key, value in metrics.items():
                if not isinstance(value, (int, float)):
                    continue
                delta = round(now.get(key, 0) - value, 4)
                if delta < 0:
                    regressions.append({"mode": mode, "split": split, "metric": key, "delta": delta})
    return {"passed": not regressions, "regressions": regressions[:20]}


def new_pass_check() -> dict:
    base = _raw_baseline()
    records = service.load_records()
    if not base.get("passed_case_ids") or not records:
        return {"passed": False, "reason": "缺少基线通过集合或评测记录"}
    if base.get("digest") and base["digest"] == service.current_digest(records):
        return {"passed": True, "no_change": True, "new_passed": [], "count": 0}
    current = {
        f"{r['case_id']}|{r['mode']}|{r['split']}"
        for r in records if r.get("accuracy@1") == 1
    }
    added = sorted(current - set(base["passed_case_ids"]))
    return {"passed": len(added) >= 1, "new_passed": added[:10], "count": len(added)}


def cost_check(current: dict | None = None) -> dict:
    current = current or service.summary()
    if not current.get("available"):
        return {"passed": False, "reason": "缺少评测记录"}
    max_steps = settings.max_drill_steps
    violations = [
        f"{mode}/{split}: {metrics['avg_jump_steps']} > {max_steps}"
        for mode, splits in current["by_mode"].items()
        for split, metrics in splits.items()
        if metrics["avg_jump_steps"] > max_steps
    ]
    if current["total_records"] < 30:
        violations.append(f"评测 case 不足：{current['total_records']} < 30")
    if settings.token_budget <= 0:
        violations.append("token 预算未配置")
    return {
        "passed": not violations,
        "violations": violations,
        "budget": {"max_drill_steps": max_steps, "token_budget": settings.token_budget},
    }


def failure_distribution(records: list[dict] | None = None) -> dict:
    records = service.load_records() if records is None else records
    counts = {
        "route_misassignment": 0,
        "plan_step_explosion": 0,
        "no_degradation": 0,
        "insufficient_retrieval": sum(1 for r in records if r.get("evidence_coverage", 1) < 0.5),
        "drill_non_convergence": sum(1 for r in records if r.get("jump_steps", 0) > settings.max_drill_steps),
        "stale_scope_after_drift": 0,
    }
    return {"counts": counts, "total": len(records), "note": "归因评测不覆盖路由/规划/漂移用例，相关计数由 harness trace 回放提供"}


def _gate_reason(gate: dict) -> str:
    """把每连的判定压缩成一句可审计的理由。"""
    name = gate["gate"]
    if not gate.get("passed"):
        if name == "leakage":
            return f"构建期错误 {len(gate.get('build_errors', []))} 项，运行期泄漏 {len(gate.get('runtime_leaks', []))} 项"
        if name == "regression_zero":
            return f"退步 {len(gate.get('regressions', []))} 项：{gate.get('regressions', [])[:3]}"
        if name == "new_pass_at_least_one":
            return gate.get("reason", "本轮无新增通过 case")
        return f"违规 {len(gate.get('violations', []))} 项"
    if name == "leakage":
        return f"六项构建校验 + 运行期留出抽检通过，检查 {gate.get('docs_checked', 0)} 条语料"
    if name == "regression_zero":
        return "相对基线无指标退步"
    if name == "new_pass_at_least_one":
        return "无变更（digest 一致）" if gate.get("no_change") else f"新增通过 {gate.get('count', 0)} 项"
    return f"步数与预算均在 {gate.get('budget', {})} 内"


def _write_regression_report(result: dict) -> str | None:
    """退步时产出书面说明；未退步时不覆盖已有报告。"""
    gate = next((g for g in result["gates"] if g["gate"] == "regression_zero"), None)
    if gate is None or gate.get("passed"):
        return None
    lines = [
        "# 门禁退步书面说明",
        "",
        f"- 检查时间：{result['checked_at']}",
        f"- 基线 digest：{result['baseline_digest']}",
        f"- 当前 digest：{result['current_digest']}",
        "",
        "## 退步明细",
        "",
        "| 模式 | split | 指标 | delta |",
        "|---|---|---|---:|",
    ]
    for r in gate.get("regressions", []):
        lines.append(f"| {r['mode']} | {r['split']} | {r['metric']} | {r['delta']} |")
    lines += [
        "",
        "## 必须填写",
        "",
        "1. 变更来源：哪个 commit / 语料版本 / 检索配置导致。",
        "2. 根因：逐层 trace 定位到哪一层（Router / Planner / 检索 / 归因 / 验证）。",
        "3. 处置：回滚 / 修复 / 接受并更新基线，附理由与责任人。",
        "",
    ]
    REGRESSION_REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")
    try:
        return str(REGRESSION_REPORT_PATH.relative_to(ROOT))
    except ValueError:
        return str(REGRESSION_REPORT_PATH)


def check_all(record_decision: bool = True) -> dict:
    current = service.summary()
    gates = [
        {"gate": "leakage", **leakage_check()},
        {"gate": "regression_zero", **regression_check(current)},
        {"gate": "new_pass_at_least_one", **new_pass_check()},
        {"gate": "cost_and_steps", **cost_check(current)},
    ]
    for gate in gates:
        gate["reason"] = _gate_reason(gate)
    baseline = _raw_baseline()
    records = service.load_records()
    result = {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "passed": all(g["passed"] for g in gates),
        "gates": gates,
        "failure_distribution": failure_distribution(records),
        "summary": current.get("three_numbers", {}),
        "baseline_digest": baseline.get("digest", ""),
        "current_digest": service.current_digest(records),
        "decision": "采纳变更" if all(g["passed"] for g in gates) else "拦截变更",
    }
    if record_decision:
        DECISIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with DECISIONS_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(result, ensure_ascii=False) + "\n")
        result["regression_report"] = _write_regression_report(result)
    return result


def decisions(limit: int = 20) -> list[dict]:
    if not DECISIONS_PATH.exists():
        return []
    lines = DECISIONS_PATH.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines[-limit:] if line.strip()]
