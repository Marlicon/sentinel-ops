"""agentic 双轨评测 runner（整改 R4；批次 2 扩样 + 失败恢复对照）。

与确定性基线（eval/attribution_eval.py）并列，互不覆盖：

- Router：eval/router_cases.yaml 走 LLM 语义路由，与规则基线（eval/router_eval.py）对照。
- 归因：固定 20 条分层样本（eval/agentic_sample.yaml：5 根因族 × 4 条）走模型
  tool-calling 循环，每条跑 in_distribution / out_of_distribution 两个 split，
  模型自主检索、下钻、取证并产出 FrozenPlan 草案。
- 指标（判分口径已纠正）：``label_acc``（只认冻结草案里的 root_cause_label，
  不再把最终回答文本提到的族名算命中）/ ``evidence_hit``（草案 evidence_refs 与
  期望证据交集，无草案即 0）/ owner / sop / 草案产出率 / 平均工具调用 / 平均迭代 /
  token 成本 / 工具参数校验失败率 / 空结果数 / 停止原因分布 / 撞上限率 /
  budget_near 触发率 / 四类失败恢复触发分布。``answer_mentions_label`` 只作诊断。
- 旧 ``agentic_before_*`` / ``trial*`` 是收口前口径的历史产物，保留不作为能力结论。
- 前后对照：改造前基线（改造前 loop）用同一 runner、同一模型与预算写成
  eval/agentic_before_{metrics.jsonl,summary.json}；改造后用默认产物
  eval/agentic_{metrics.jsonl,summary.json}，summary.comparison 给出逐 split 差值与
  stop_reason 分布，不合并、不改写基线数字。
- 防泄漏：out_of_distribution 通过 ToolContext.holdout_family 在工具层过滤，
  ground truth 只用于判定，绝不进入 prompt。

未配置模型密钥时不产出任何数字，只写 status=skipped，避免把确定性结果冒充 agentic 结果。

运行：
  python eval/agentic_eval.py [--limit N] [--splits in_distribution,out_of_distribution]
         [--router-only] [--no-router] [--tag before]
  --tag before 写 agentic_before_* 文件（首次基线用），默认写 agentic_* 文件；
  默认运行读同目录 agentic_before_summary.json 生成 comparison。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.agent.loop import LoopResult, run_agent_loop
from app.agent.task_specs import TASK_SPECS
from app.common import data_paths
from app.config import settings
from app.domain.anomaly import AnomalyEvent
from app.domain.router import TaskType
from app.llm.client import enabled
from app.router.llm_router import route_with_llm
from app.tools.executor import ToolContext

# 历史评测口径：agentic_eval 专注 v1 归因对照（eval/agentic_sample.yaml 也是 v1 样本）。
# 当前数据默认已切到 sentinelops_data_v2；新经验回流对照走 eval/experience_eval.py，
# 不在本脚本上把 v1 样本/指标混入 v2。此常量仅作为历史回归使用。
ANOMALY_PATH = data_paths.DATA_ROOT / "baseline_v1" / "anomaly_events.jsonl"
ROUTER_CASES = ROOT / "eval" / "router_cases.yaml"
SAMPLE_PATH = ROOT / "eval" / "agentic_sample.yaml"
METRICS_PATH = ROOT / "eval" / "agentic_metrics.jsonl"
SUMMARY_PATH = ROOT / "eval" / "agentic_summary.json"
BEFORE_METRICS_PATH = ROOT / "eval" / "agentic_before_metrics.jsonl"
BEFORE_SUMMARY_PATH = ROOT / "eval" / "agentic_before_summary.json"
BASELINE_METRICS = ROOT / "eval" / "run_metrics.jsonl"

SPLITS = ["in_distribution", "out_of_distribution"]
SCHEMA_FAIL_PREFIXES = ("参数校验失败", "工具入参", "工具不可调用")
RECOVERY_TYPES = ("empty_result", "schema_error", "budget_near", "repeated_failure")
AVG_KEYS = [
    "accuracy@1", "label_acc", "owner_hit", "sop_hit", "evidence_hit", "draft_created",
    "answer_mentions_label", "budget_pressure",
    "tool_call_count", "iterations", "prompt_tokens", "completion_tokens",
]
COMPARE_KEYS = [
    "accuracy@1", "owner_hit", "sop_hit", "evidence_hit", "draft_created",
    "iterations", "tool_call_count", "prompt_tokens", "completion_tokens",
    "avg_total_tokens", "schema_fail_rate", "tool_fail_rate", "limit_hit_rate",
    "empty_result_count", "recovery_event_count",
]


def load_all_cases() -> list[AnomalyEvent]:
    return [
        AnomalyEvent.model_validate_json(line)
        for line in ANOMALY_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_sample() -> dict[str, Any]:
    """固定样本清单；不存在时退回全量 45 条（旧行为）。"""
    if not SAMPLE_PATH.exists():
        return {}
    return yaml.safe_load(SAMPLE_PATH.read_text(encoding="utf-8")) or {}


def load_cases() -> list[AnomalyEvent]:
    """按固定样本清单取 case；清单里的 id 必须全部存在于异常事件数据。"""
    cases = load_all_cases()
    sample = load_sample()
    ids = [str(item) for item in (sample.get("case_ids") or [])]
    if not ids:
        return cases
    by_id = {case.case_id: case for case in cases}
    missing = [case_id for case_id in ids if case_id not in by_id]
    if missing:
        raise ValueError(f"agentic 样本清单引用了不存在的 case: {missing}")
    if len(set(ids)) != len(ids):
        raise ValueError("agentic 样本清单存在重复 case_id")
    return [by_id[case_id] for case_id in ids]


def protocol() -> dict[str, Any]:
    """固定模型与预算：写进 summary，供前后对照检查口径是否一致。"""
    return {
        "model": settings.llm_model,
        "temperature": settings.llm_temperature,
        "max_tokens": settings.llm_max_tokens,
        "max_iterations": settings.agent_max_iterations,
        "max_tool_calls": settings.agent_max_tool_calls,
        "token_budget": settings.token_budget,
    }


def build_user(case: AnomalyEvent) -> str:
    """只给现象与口径，不给任何标注答案。"""
    scope = "、".join(f"{k}={v}" for k, v in case.scope.items()) or "全局"
    return (
        f"异常事件：{case.case_id}\n"
        f"现象：{case.symptom_text}\n"
        f"指标：{case.metric_name}（{case.metric_id}）\n"
        f"观察值 {case.observed_value}，基线 {case.baseline_value}，"
        f"偏离 {case.deviation_ratio:.2f} 倍，z={case.zscore}\n"
        f"scope：{scope}\n"
        f"时间窗：{case.window_start.date()} ~ {case.window_end.date()}\n"
        "请定位根因并产出整改草案。"
    )


def _label_match(label: str, case: AnomalyEvent) -> int:
    """冻结草案的 root_cause_label 是否命中期望标签/族；不读取回答正文。"""
    gt = case.ground_truth
    family = gt.root_cause_family.value
    label_u = (label or "").upper()
    return 1 if label_u and (label_u == gt.root_cause_label.upper() or family in label_u) else 0


def _text_mentions_label(text: str, case: AnomalyEvent) -> int:
    """诊断项：最终回答是否提到期望标签/族；不参与 label_acc。"""
    gt = case.ground_truth
    blob = (text or "").upper()
    return 1 if (gt.root_cause_label.upper() in blob or gt.root_cause_family.value in blob) else 0


def judge(case: AnomalyEvent, result: LoopResult) -> dict[str, Any]:
    gt = case.ground_truth
    plan = (result.draft or {}).get("plan") or {}
    has_plan = bool(plan)
    refs = set(plan.get("evidence_refs") or [])
    schema_fail = sum(
        1 for call in result.tool_calls
        if not call.get("ok") and str(call.get("reason") or "").startswith(SCHEMA_FAIL_PREFIXES)
    )
    tool_fail = sum(1 for call in result.tool_calls if not call.get("ok"))
    empty_count = sum(1 for call in result.tool_calls if call.get("empty"))
    recoveries = list(getattr(result, "recoveries", []) or [])
    recovery_types = [str(event.get("type") or "") for event in recoveries]
    return {
        "accuracy@1": _label_match(str(plan.get("root_cause_label") or ""), case),
        "label_acc": _label_match(str(plan.get("root_cause_label") or ""), case),
        "answer_mentions_label": _text_mentions_label(result.answer_text, case),
        "owner_hit": 1 if has_plan and plan.get("owner_role") == gt.expected_owner else 0,
        "sop_hit": 1 if has_plan and plan.get("sop_ref") == gt.expected_sop else 0,
        "evidence_hit": 1 if has_plan and refs & set(gt.expected_evidence_refs) else 0,
        "draft_created": 1 if has_plan else 0,
        "budget_pressure": 1 if "budget_near" in recovery_types else 0,
        "predicted_label": str(plan.get("root_cause_label") or ""),
        "predicted_owner": str(plan.get("owner_role") or ""),
        "predicted_sop": str(plan.get("sop_ref") or ""),
        "tool_call_count": len(result.tool_calls),
        "iterations": result.iterations,
        "prompt_tokens": int(result.usage.get("prompt_tokens") or 0),
        "completion_tokens": int(result.usage.get("completion_tokens") or 0),
        "latency_ms": int(result.usage.get("latency_ms") or 0),
        "schema_fail_count": schema_fail,
        "tool_fail_count": tool_fail,
        "empty_result_count": empty_count,
        "limit_hit": 1 if result.stop_reason in {"tool_call_limit", "max_iterations", "budget"} else 0,
        "recovery_events": recoveries,
        "recovery_event_count": len(recoveries),
        "recovery_types": recovery_types,
        "stop_reason": result.stop_reason,
        "error": (result.error or "")[:300],
        "converged": 1 if result.ok else 0,
        "model": str(result.usage.get("model") or ""),
        "tool_names": [call["name"] for call in result.tool_calls],
    }


def run_case(
    case: AnomalyEvent, split: str, *, model_fn: Any = None, recovery_enabled: bool = True,
) -> dict[str, Any]:
    holdout = case.ground_truth.root_cause_family.value if split == "out_of_distribution" else None
    context = ToolContext(
        session_id=f"eval-{case.case_id}",
        trace_id=f"eval-{case.case_id}-{split}",
        holdout_family=holdout,
        # in-distribution 也必须剔除自身案例卡：卡正文由本 case 现象拼成，
        # payload 直接带 root_cause_label，不剔除等于把答案放进检索结果
        case_id=case.case_id,
    )
    spec = TASK_SPECS[TaskType.DIAGNOSE]
    result = run_agent_loop(
        system=spec.system,
        user=build_user(case),
        tool_names=spec.tools,
        context=context,
        model_fn=model_fn,
        require_draft=spec.require_draft,
        recovery_enabled=recovery_enabled,
    )
    return {
        "case_id": case.case_id,
        "family": case.ground_truth.root_cause_family.value,
        "variant_axis": case.ground_truth.variant_axis.value,
        "difficulty": case.ground_truth.difficulty_tier.value,
        "split": split,
        "mode": "agentic",
        **judge(case, result),
    }


def _group_block(subset: list[dict]) -> dict[str, Any]:
    """按根因族 / 难度聚合：命中率、平均轮次与 token、停止原因。"""
    if not subset:
        return {}
    n = len(subset)
    out: dict[str, Any] = {
        "n": n,
        "accuracy@1": round(sum(r.get("accuracy@1", 0) for r in subset) / n, 4),
        "draft_created": round(sum(r.get("draft_created", 0) for r in subset) / n, 4),
    }
    out["avg_tool_calls"] = round(sum(r.get("tool_call_count", 0) for r in subset) / n, 2)
    out["avg_iterations"] = round(sum(r.get("iterations", 0) for r in subset) / n, 2)
    out["avg_total_tokens"] = round(
        sum(r.get("prompt_tokens", 0) + r.get("completion_tokens", 0) for r in subset) / n, 1
    )
    out["stop_reasons"] = dict(Counter(r.get("stop_reason", "") for r in subset))
    return out


def aggregate(records: list[dict]) -> dict[str, Any]:
    if not records:
        return {}
    out: dict[str, Any] = {
        key: round(sum(r.get(key, 0) for r in records) / len(records), 4) for key in AVG_KEYS
    }
    calls = sum(r.get("tool_call_count", 0) for r in records)
    out["schema_fail_rate"] = round(
        sum(r.get("schema_fail_count", 0) for r in records) / calls, 4
    ) if calls else 0.0
    out["tool_fail_rate"] = round(
        sum(r.get("tool_fail_count", 0) for r in records) / calls, 4
    ) if calls else 0.0
    out["avg_total_tokens"] = round(
        sum(r.get("prompt_tokens", 0) + r.get("completion_tokens", 0) for r in records) / len(records), 1
    )
    out["avg_latency_ms"] = round(
        sum(r.get("latency_ms", 0) for r in records) / len(records), 1
    )
    out["budget_pressure_rate"] = out.get("budget_pressure", 0.0)
    out["stop_reasons"] = dict(Counter(r.get("stop_reason", "") for r in records))
    out["empty_result_count"] = sum(r.get("empty_result_count", 0) for r in records)
    out["recovery_event_count"] = sum(r.get("recovery_event_count", 0) for r in records)
    out["recovery_by_type"] = dict(
        Counter(
            str(event.get("type") or "")
            for r in records
            for event in (r.get("recovery_events") or [])
        )
    )
    out["limit_hit_rate"] = round(sum(r.get("limit_hit", 0) for r in records) / len(records), 4)
    out["limit_hits"] = sum(r.get("limit_hit", 0) for r in records)
    out["by_family"] = {
        family: _group_block([r for r in records if r.get("family") == family])
        for family in sorted({str(r.get("family")) for r in records})
    }
    out["by_difficulty"] = {
        difficulty: _group_block([r for r in records if r.get("difficulty") == difficulty])
        for difficulty in sorted({str(r.get("difficulty")) for r in records})
    }
    out["n"] = len(records)
    return out


def run_router(*, model_fn: Any = None) -> dict[str, Any]:
    data = yaml.safe_load(ROUTER_CASES.read_text(encoding="utf-8"))
    cases = data["cases"]
    results: list[dict] = []
    correct = route_cases = clarify_cases = clarify_hit = 0
    sources: Counter[str] = Counter()

    for case in cases:
        result = route_with_llm(case["text"], model_fn=model_fn)
        source = next(
            (e.split("=", 1)[1] for e in result.evidence if e.startswith("source=")), "unknown"
        )
        sources[source] += 1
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
            clarify_hit += 1 if decision_ok else 0
        results.append({
            "id": case["id"],
            "expected_task": case.get("expected_task"),
            "expected_decision": expected_decision,
            "got_task": result.task_type.value if result.task_type else None,
            "got_decision": result.decision.value,
            "confidence": result.confidence,
            "source": source,
            "pass": bool(decision_ok and task_ok),
        })

    return {
        "total": len(cases),
        "route_accuracy": round(correct / route_cases, 4) if route_cases else 0.0,
        "clarify_recall": round(clarify_hit / clarify_cases, 4) if clarify_cases else 0.0,
        "overall_pass_rate": round(sum(r["pass"] for r in results) / len(results), 4),
        "sources": dict(sources),
        "cases": results,
    }


def baseline_reference(case_ids: list[str] | None = None) -> dict[str, Any]:
    """确定性基线 biz_rag 的双数字，用于与 agentic 对照。

    传入 case_ids 时只在同一批样本上取 biz_rag 记录（同题对照），否则取全量。
    """
    if not BASELINE_METRICS.exists():
        return {"available": False}
    records = [
        json.loads(line)
        for line in BASELINE_METRICS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if case_ids is not None:
        wanted = set(case_ids)
        records = [r for r in records if r.get("case_id") in wanted]
    out: dict[str, Any] = {"available": True}
    for split in SPLITS:
        subset = [r for r in records if r.get("mode") == "biz_rag" and r.get("split") == split]
        if subset:
            out[split] = {
                "accuracy@1": round(sum(r.get("accuracy@1", 0) for r in subset) / len(subset), 4),
                "avg_jump_steps": round(sum(r.get("jump_steps", 0) for r in subset) / len(subset), 2),
                "n": len(subset),
            }
    return out


def recovery_summary(records: list[dict]) -> dict[str, Any]:
    by_type = Counter(
        str(event.get("type") or "")
        for record in records
        for event in (record.get("recovery_events") or [])
    )
    by_split: dict[str, dict[str, int]] = {}
    for split in SPLITS:
        subset = [record for record in records if record.get("split") == split]
        by_split[split] = dict(
            Counter(
                str(event.get("type") or "")
                for record in subset
                for event in (record.get("recovery_events") or [])
            )
        )
    return {
        "total": sum(by_type.values()),
        "by_type": dict(by_type),
        "by_split": by_split,
        "records_with_recovery": sum(1 for r in records if r.get("recovery_events")),
    }


def compare_summaries(before: dict, after: dict) -> dict[str, Any]:
    """改造前 vs 改造后：逐 split 并排，只报原始数字与差值，不合并。"""
    out: dict[str, Any] = {
        "available": True,
        "before_generated_at": before.get("generated_at"),
        "after_generated_at": after.get("generated_at"),
        "before_model": before.get("model"),
        "after_model": after.get("model"),
        "same_protocol": before.get("protocol") == after.get("protocol"),
        "protocol": after.get("protocol"),
        "before_recovery_total": (before.get("recoveries") or {}).get("total", 0),
        "after_recovery_total": (after.get("recoveries") or {}).get("total", 0),
        "by_split": {},
    }
    for split in SPLITS:
        b = (before.get("attribution") or {}).get(split) or {}
        a = (after.get("attribution") or {}).get(split) or {}
        if not b or not a:
            continue
        out["by_split"][split] = {
            "before": {key: b.get(key) for key in COMPARE_KEYS} | {
                "n": b.get("n"), "stop_reasons": b.get("stop_reasons", {}),
            },
            "after": {key: a.get(key) for key in COMPARE_KEYS} | {
                "n": a.get("n"), "stop_reasons": a.get("stop_reasons", {}),
            },
            "delta": {
                "accuracy@1": round((a.get("accuracy@1") or 0) - (b.get("accuracy@1") or 0), 4),
                "draft_created": round((a.get("draft_created") or 0) - (b.get("draft_created") or 0), 4),
                "iterations": round((a.get("iterations") or 0) - (b.get("iterations") or 0), 2),
                "tool_call_count": round(
                    (a.get("tool_call_count") or 0) - (b.get("tool_call_count") or 0), 2
                ),
                "avg_total_tokens": round(
                    (a.get("avg_total_tokens") or 0) - (b.get("avg_total_tokens") or 0), 1
                ),
                "limit_hit_rate": round(
                    (a.get("limit_hit_rate") or 0) - (b.get("limit_hit_rate") or 0), 4
                ),
            },
        }
    return out


def output_paths(tag: str | None) -> tuple[Path, Path]:
    if tag:
        return (
            ROOT / "eval" / f"agentic_{tag}_metrics.jsonl",
            ROOT / "eval" / f"agentic_{tag}_summary.json",
        )
    return METRICS_PATH, SUMMARY_PATH


def main(argv: list[str] | None = None, *, model_fn: Any = None) -> int:
    parser = argparse.ArgumentParser(description="agentic 双轨评测")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 个 case（0=全量样本）")
    parser.add_argument("--splits", default=",".join(SPLITS), help="逗号分隔的 split 列表")
    parser.add_argument("--router-only", action="store_true", help="只跑 Router 评测")
    parser.add_argument("--no-router", action="store_true", help="跳过 Router 评测")
    parser.add_argument("--tag", default="", help="产物后缀：before 写 agentic_before_* 基线文件")
    parser.add_argument(
        "--no-recovery", action="store_true",
        help="关闭批次 2 四类失败恢复（复跑改造前口径用，配合 --tag before）",
    )
    args = parser.parse_args(argv)
    metrics_path, summary_path = output_paths(args.tag or None)

    if model_fn is None and not enabled("agent"):
        payload = {
            "status": "skipped",
            "reason": "未配置 SENTINEL_LLM_API_KEY 或 agent 模型开关关闭；agentic 评测不产出数字",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        summary_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"SKIPPED：{payload['reason']}")
        return 0

    splits = [s for s in args.splits.split(",") if s in SPLITS]
    all_cases = load_all_cases()
    sample = load_sample()
    cases = load_cases()
    if args.limit:
        cases = cases[: args.limit]

    router: dict[str, Any] | None = None
    if not args.no_router:
        router = run_router(model_fn=model_fn)
        print(
            f"Router（agentic）：route_acc={router['route_accuracy']:.3f} "
            f"clarify={router['clarify_recall']:.3f} overall={router['overall_pass_rate']:.3f} "
            f"sources={router['sources']}"
        )

    records: list[dict] = []
    if not args.router_only:
        total = len(cases) * len(splits)
        index = 0
        for case in cases:
            for split in splits:
                index += 1
                record = run_case(case, split, model_fn=model_fn, recovery_enabled=not args.no_recovery)
                records.append(record)
                print(
                    f"[{index}/{total}] {record['case_id']} {split:20s} "
                    f"acc={record['accuracy@1']} draft={record['draft_created']} "
                    f"tools={record['tool_call_count']} iters={record['iterations']} "
                    f"stop={record['stop_reason']} rec={record['recovery_event_count']}",
                    flush=True,
                )
        with metrics_path.open("w", encoding="utf-8", newline="\n") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    summary: dict[str, Any] = {
        "status": "ok",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": records[0]["model"] if records else "",
        "protocol": protocol(),
        "recovery_enabled": not args.no_recovery,
        "sample": {
            "name": sample.get("name") or "all_cases",
            "method": sample.get("method") or "",
            "pool_size": len(all_cases),
            "n_cases": len(cases),
            "case_ids": [case.case_id for case in cases],
            "splits": splits,
            "total_records": len(records),
        },
        "router": router and {k: v for k, v in router.items() if k != "cases"},
        "attribution": {
            split: aggregate([r for r in records if r["split"] == split]) for split in splits
        },
        "recoveries": recovery_summary(records),
        "total_records": len(records),
        "baseline_reference": baseline_reference([case.case_id for case in cases]),
        "metrics_path": str(metrics_path),
    }
    if not args.tag and BEFORE_SUMMARY_PATH.exists():
        try:
            before = json.loads(BEFORE_SUMMARY_PATH.read_text(encoding="utf-8"))
            if before.get("status") == "ok":
                summary["comparison"] = compare_summaries(before, summary)
        except (OSError, ValueError):
            summary["comparison"] = {"available": False, "reason": "before summary unreadable"}
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    for split, metrics in summary["attribution"].items():
        if not metrics:
            continue
        print(
            f"{split:20s} acc@1={metrics['accuracy@1']:.3f} owner={metrics['owner_hit']:.3f} "
            f"sop={metrics['sop_hit']:.3f} draft={metrics['draft_created']:.3f} "
            f"tools={metrics['tool_call_count']:.1f} iters={metrics['iterations']:.1f} "
            f"tokens={metrics['avg_total_tokens']} schema_fail={metrics['schema_fail_rate']:.3f} "
            f"limit_hit={metrics['limit_hit_rate']:.3f} rec={metrics['recovery_by_type']} "
            f"n={metrics['n']}"
        )
    comparison = summary.get("comparison")
    if comparison and comparison.get("available"):
        for split, row in comparison["by_split"].items():
            delta = row["delta"]
            print(
                f"[对比 {split}] acc {row['before']['accuracy@1']:.3f}→{row['after']['accuracy@1']:.3f} "
                f"iters {row['before']['iterations']:.1f}→{row['after']['iterations']:.1f} "
                f"tools {row['before']['tool_call_count']:.1f}→{row['after']['tool_call_count']:.1f} "
                f"tokens {row['before']['avg_total_tokens']}→{row['after']['avg_total_tokens']} "
                f"same_protocol={comparison['same_protocol']} delta={delta}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
