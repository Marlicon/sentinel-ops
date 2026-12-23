"""经验回流有/无经验对照 runner（锁定集 locked_test 60 条，两臂同题同模型同预算）。

唯一差别：服务端 ``ToolContext.experience_disabled``——无经验臂显式禁用经验来源
（``search_experience`` 返回空列表），有经验臂返回当前 active 经验卡。两边走同一个
DIAGNOSE prompt、同一套工具与同一个 agent loop；不是两套 Agent。

主指标（固定分母 60，全部 locked_test 主 case）：
- primary_hit_rate：有效 ATTRIBUTE 草案的 root_cause_label == 期望 primary_mechanism_id；
  弃权/澄清/错前提/无草案均计 0。
- evidence_sufficient_rate：ATTRIBUTE 草案 evidence_refs 完整包含至少一组 primary
  sufficient set，且这些 refs 全部来自本轮工具实际返回（不把卡号/经验文字当证据）。
- action_coverage_rate：ATTRIBUTE 草案动作对 expected_actions 的覆盖率（宏平均；非
  ATTRIBUTE 计 0）；另报 strict_action_match_rate 作诊断。
- avg_tokens / avg_tool_calls：全部分母的平均成本。

无模型 Key：写 status=skipped，不调用模型、不伪造数字。
输出：eval/experience_metrics.jsonl / experience_summary.json / experience_report.md。

用法：
  python -X utf8 eval/experience_eval.py
  python -X utf8 eval/experience_eval.py --validate-only
  python -X utf8 eval/experience_eval.py --output-dir <tmp>（测试/试运行）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.agent.loop import LoopResult, run_agent_loop
from app.agent.task_specs import build_system_prompt, resolve_active_tools
from app.common import data_paths
from app.config import settings
from app.domain.router import TaskType
from app.llm.client import enabled
from app.tools.executor import ToolContext

EVAL_DIR = ROOT / "eval"
DEFAULT_METRICS = EVAL_DIR / "experience_metrics.jsonl"
DEFAULT_SUMMARY = EVAL_DIR / "experience_summary.json"
DEFAULT_REPORT = EVAL_DIR / "experience_report.md"
ANOMALY_PATH = data_paths.LABELED_ANOMALIES_PATH
EXPERIENCE_DB = data_paths.EXPERIENCE_DB_PATH

ARMS = ("no_experience", "with_experience")
ARM_LABELS = {"no_experience": "无经验", "with_experience": "有经验"}
PROMPT_VERSION = "diagnose-v2-contract-1"


def locked_cases(limit: int = 0, only_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """读取 locked_test 60 条主 case（仅用现象/指标/窗口，不把 GT 写进 prompt）。"""
    if not ANOMALY_PATH.exists():
        raise SystemExit(f"v2 异常事件缺失：{ANOMALY_PATH}")
    rows: list[dict[str, Any]] = []
    for line in ANOMALY_PATH.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        gt = event.get("ground_truth") or {}
        if gt.get("split") == "locked_test" and gt.get("expected_behavior") == "ATTRIBUTE":
            rows.append(event)
    rows.sort(key=lambda e: int(str(e["case_id"]).split("-")[-1]))
    if len(rows) != 60:
        raise SystemExit(f"locked_test 主 case 应为 60 条，实际 {len(rows)}")
    if only_ids:
        wanted = set(only_ids)
        rows = [e for e in rows if e["case_id"] in wanted]
        missing = sorted(wanted - {e["case_id"] for e in rows})
        if missing:
            raise SystemExit(f"未知 locked case: {missing}")
    if limit:
        rows = rows[:limit]
    return rows


def build_user(event: dict[str, Any]) -> str:
    """只给现象与口径，不给任何标注答案。"""
    scope = "、".join(f"{k}={v}" for k, v in (event.get("scope") or {}).items()) or "全局"
    return (
        f"异常事件：{event['case_id']}\n"
        f"现象：{event['symptom_text']}\n"
        f"指标：{event['metric_name']}（{event['metric_id']}）\n"
        f"观察值 {event['observed_value']}，基线 {event['baseline_value']}，"
        f"偏离 {float(event['deviation_ratio']):.2f} 倍，z={event['zscore']}\n"
        f"scope：{scope}\n"
        f"时间窗：{str(event['window_start'])[:10]} ~ {str(event['window_end'])[:10]}\n"
        "请按诊断完成契约处理：证据充分则调用 create_ticket_draft 产出整改草案；"
        "证据不足、缺少关键输入或前提不成立时，分别输出 ABSTAIN / CLARIFY / FLAG_PREMISE 的结构化 JSON。"
    )


def _diagnosis_values(result: LoopResult) -> tuple[str | None, dict[str, Any]]:
    diagnosis = result.diagnosis
    disposition = diagnosis.disposition.value if diagnosis else None
    plan = (result.draft or {}).get("plan") if isinstance(result.draft, dict) else None
    return disposition, dict(plan or {})


def judge(event: dict[str, Any], result: LoopResult) -> dict[str, Any]:
    """逐 case 判分；只读结构化终态/草案/本轮工具返回 refs，不读回答正文关键词。"""
    gt = event["ground_truth"]
    expected_mechanism = str(gt.get("primary_mechanism_id") or gt.get("mechanism_id") or "")
    expected_actions = [str(x) for x in (gt.get("expected_actions") or [])]
    sufficient_sets = (gt.get("evidence") or {}).get("primary_sufficient_sets") or []
    disposition, plan = _diagnosis_values(result)
    is_attribute = disposition == "ATTRIBUTE" and bool(plan)
    predicted = str(plan.get("root_cause_label") or "").strip() if is_attribute else None
    primary_hit = int(is_attribute and predicted == expected_mechanism)
    refs = {str(x) for x in (plan.get("evidence_refs") or [])}
    returned = set(result.returned_evidence_refs or [])
    covers_sufficient = any(
        isinstance(group, list) and len(group) > 0 and set(str(x) for x in group) <= refs
        for group in sufficient_sets
    )
    refs_all_returned = refs <= returned
    evidence_sufficient = int(is_attribute and covers_sufficient and refs_all_returned)
    predicted_actions = {str(x) for x in (plan.get("actions") or [])} if is_attribute else set()
    expected_set = set(expected_actions)
    action_coverage = (
        round(len(predicted_actions & expected_set) / len(expected_set), 6)
        if is_attribute and expected_set else 0.0
    )
    strict_action_match = int(is_attribute and predicted_actions == expected_set)
    prompt_tokens = int(result.usage.get("prompt_tokens") or 0)
    completion_tokens = int(result.usage.get("completion_tokens") or 0)
    exp_usage = [
        call.get("experience_usage") or {}
        for call in result.tool_calls
        if call.get("name") == "search_experience"
    ]
    cards_returned = sum(len(u.get("returned_cards") or []) for u in exp_usage)
    returned_card_ids = [
        str(card.get("card_id"))
        for usage in exp_usage
        for card in (usage.get("returned_cards") or [])
        if isinstance(card, dict) and card.get("card_id")
    ]
    top_returned_card = returned_card_ids[0] if returned_card_ids else None
    wrong_card_anchored = int(
        bool(is_attribute and predicted and predicted != expected_mechanism)
        and predicted in set(returned_card_ids)
    )
    action_precision = (
        round(len(predicted_actions & expected_set) / len(predicted_actions), 6)
        if is_attribute and predicted_actions else 0.0
    )
    return {
        "case_id": event["case_id"],
        "expected_mechanism_id": expected_mechanism,
        "disposition": disposition,
        "predicted_mechanism_id": predicted,
        "primary_hit": primary_hit,
        "evidence_sufficient": evidence_sufficient,
        "evidence_covers_sufficient_set": int(is_attribute and covers_sufficient),
        "evidence_refs_all_returned": int(is_attribute and refs_all_returned),
        "action_coverage": action_coverage,
        "action_precision": action_precision,
        "strict_action_match": strict_action_match,
        "draft_created": int(is_attribute),
        "search_experience_called": len(exp_usage),
        "experience_cards_returned": cards_returned,
        "top_returned_card_id": top_returned_card,
        "wrong_card_anchored": wrong_card_anchored,
        "returned_evidence_ref_count": len(returned),
        "tool_call_count": len(result.tool_calls),
        "iterations": result.iterations,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "latency_ms": int(result.usage.get("latency_ms") or 0),
        "stop_reason": result.stop_reason,
        "error": (result.error or "")[:300],
        "model": str(result.usage.get("model") or ""),
        "tool_names": [call.get("name") for call in result.tool_calls],
        "criteria": {
            "primary_hit": "ATTRIBUTE 草案 root_cause_label == primary_mechanism_id；其余计 0",
            "evidence_sufficient": "草案 refs ⊇ 任一 primary_sufficient_set 且 refs ⊆ 本轮实际返回 refs",
            "action_coverage": "草案 actions ∩ expected_actions / |expected_actions|；其余计 0",
        },
    }


def run_case(
    event: dict[str, Any], arm: str, *, model_fn: Any = None,
) -> dict[str, Any]:
    """单 case 单臂：全新 ToolContext/空消息；只通过 experience_disabled 区分两臂。"""
    if arm not in ARMS:
        raise ValueError(f"unknown arm: {arm}")
    context = ToolContext(
        session_id=f"exp-{event['case_id']}-{arm}-{uuid.uuid4().hex[:8]}",
        turn_id=1,
        trace_id=f"exp-{event['case_id']}-{arm}-{uuid.uuid4().hex[:8]}",
        case_id=event["case_id"],
        holdout_family=None,
        full_mode=False,
        data_source=settings.data_source,
        experience_disabled=(arm == "no_experience"),
        experience_record_usage=False,  # 离线验收不混入业务使用计数
        enforce_evidence_refs=True,
    )
    tools = resolve_active_tools(
        TaskType.DIAGNOSE,
        full_mode=False,
        data_source=settings.data_source,
        roles=(),
        has_project_one_token=False,
    )
    result = run_agent_loop(
        system=build_system_prompt(TaskType.DIAGNOSE),
        user=build_user(event),
        tool_names=tools,
        context=context,
        model_fn=model_fn,
        require_draft=True,
        diagnosis_mode=True,
        recovery_enabled=True,
    )
    return judge(event, result)


def _avg(rows: list[dict[str, Any]], key: str) -> float:
    return round(sum(float(r.get(key) or 0) for r in rows) / len(rows), 4) if rows else 0.0


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if not n:
        return {"n": 0, "primary_hit_rate": 0.0, "evidence_sufficient_rate": 0.0,
                "action_coverage_rate": 0.0, "strict_action_match_rate": 0.0,
                "avg_tokens": 0.0, "avg_tool_calls": 0.0}
    return {
        "n": n,
        "primary_hit_rate": _avg(rows, "primary_hit"),
        "evidence_sufficient_rate": _avg(rows, "evidence_sufficient"),
        "action_coverage_rate": _avg(rows, "action_coverage"),
        "strict_action_match_rate": _avg(rows, "strict_action_match"),
        "draft_created_rate": _avg(rows, "draft_created"),
        "avg_tokens": round(sum(r["total_tokens"] for r in rows) / n, 1),
        "avg_prompt_tokens": round(sum(r["prompt_tokens"] for r in rows) / n, 1),
        "avg_completion_tokens": round(sum(r["completion_tokens"] for r in rows) / n, 1),
        "avg_tool_calls": round(sum(r["tool_call_count"] for r in rows) / n, 2),
        "avg_search_experience_calls": round(sum(r["search_experience_called"] for r in rows) / n, 2),
        "avg_iterations": round(sum(r["iterations"] for r in rows) / n, 2),
        "avg_latency_ms": round(sum(r["latency_ms"] for r in rows) / n, 1),
        "search_experience_called_rate": round(
            sum(1 for r in rows if r.get("search_experience_called", 0) > 0) / n, 4
        ),
        "avg_experience_cards_returned": round(
            sum(r["experience_cards_returned"] for r in rows) / n, 2
        ),
        "wrong_card_anchored_rate": _avg(rows, "wrong_card_anchored"),
        "avg_action_precision": _avg(rows, "action_precision"),
        "disposition_counts": dict(Counter(str(r.get("disposition") or "none") for r in rows)),
        "stop_reason_counts": dict(Counter(str(r.get("stop_reason") or "") for r in rows)),
    }


def failure_samples(
    rows: list[dict[str, Any]], *, max_each: int = 12,
) -> dict[str, Any]:
    """按主机制命中拆分失败样例：无经验有/有经验无/两者都有/两者都无。"""
    by_arm: dict[str, dict[str, dict[str, Any]]] = {arm: {} for arm in ARMS}
    for row in rows:
        by_arm[row["arm"]][row["case_id"]] = row
    buckets: dict[str, list[dict[str, Any]]] = {
        "no_experience_only": [], "with_experience_only": [], "both": [], "neither": [],
    }
    counts = {key: 0 for key in buckets}
    for case_id in sorted(set(by_arm["no_experience"]) | set(by_arm["with_experience"])):
        a = by_arm["no_experience"].get(case_id) or {}
        b = by_arm["with_experience"].get(case_id) or {}
        ah, bh = int(a.get("primary_hit") or 0), int(b.get("primary_hit") or 0)
        if ah and not bh:
            key = "no_experience_only"
        elif bh and not ah:
            key = "with_experience_only"
        elif ah and bh:
            key = "both"
        else:
            key = "neither"
        counts[key] += 1
        if len(buckets[key]) < max_each:
            buckets[key].append({
                "case_id": case_id,
                "expected_mechanism_id": a.get("expected_mechanism_id") or b.get("expected_mechanism_id"),
                "no_experience": {
                    "disposition": a.get("disposition"), "predicted_mechanism_id": a.get("predicted_mechanism_id"),
                    "primary_hit": ah, "evidence_sufficient": a.get("evidence_sufficient"),
                    "action_coverage": a.get("action_coverage"), "stop_reason": a.get("stop_reason"),
                },
                "with_experience": {
                    "disposition": b.get("disposition"), "predicted_mechanism_id": b.get("predicted_mechanism_id"),
                    "primary_hit": bh, "evidence_sufficient": b.get("evidence_sufficient"),
                    "action_coverage": b.get("action_coverage"), "stop_reason": b.get("stop_reason"),
                },
            })
    return {"counts": counts, "samples": buckets}


def load_active_cards(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path or EXPERIENCE_DB)
    if not path.exists():
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        try:
            rows = conn.execute(
                "SELECT card_id, mechanism_id, version, content_hash FROM experience_cards "
                "WHERE status='active' ORDER BY mechanism_id"
            ).fetchall()
        except sqlite3.Error:
            return []
        return [dict(row) for row in rows]
    finally:
        conn.close()


def expected_mechanisms() -> set[str]:
    path = data_paths.PACK_DIR / "eval" / "mechanism_catalog.json"
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(m["mechanism_id"]) for m in (data.get("mechanisms") or [])}


def _protocol() -> dict[str, Any]:
    system = build_system_prompt(TaskType.DIAGNOSE)
    tools = list(resolve_active_tools(
        TaskType.DIAGNOSE, full_mode=False, data_source=settings.data_source,
        roles=(), has_project_one_token=False,
    ))
    return {
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "model": settings.llm_model,
        "temperature": settings.llm_temperature,
        "max_tokens": settings.llm_max_tokens,
        "max_iterations": settings.agent_max_iterations,
        "max_tool_calls": settings.agent_max_tool_calls,
        "token_budget": settings.token_budget,
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": hashlib.sha256(system.encode("utf-8")).hexdigest(),
        "tool_names": tools,
        "arm_difference": "仅 ToolContext.experience_disabled（无经验=True，有经验=False）",
        "recovery_enabled": True,
    }


def _write_report(summary: dict[str, Any], path: Path) -> None:
    status = summary.get("status")
    lines = ["# 经验回流有/无经验对照报告", ""]
    lines.append(f"- 生成时间：{summary.get('generated_at', '')}")
    lines.append(f"- 状态：**{status}**")
    if summary.get("reason"):
        lines.append(f"- 原因：{summary['reason']}")
    lines.append(f"- 数据集：`{summary.get('dataset_version', 'sentinelops_data_v2')}` · locked_test · 分母 {summary.get('locked_cases', {}).get('n', 0)}")
    lines.append("- 数据为合成受控基准；仅代表本次固定运行与题集，不是真实业务因果结论，也不宣称统计显著。")
    if status != "ok":
        lines += ["", "> 本次未形成可报告的两臂数字（未运行/跳过/失败）；页面显示未运行，不补零、不伪造。", ""]
        path.write_text("\n".join(lines), encoding="utf-8")
        return
    arms = summary["arms"]
    names = {"no_experience": "无经验（显式禁用）", "with_experience": "有经验（当前 active 卡）"}
    lines += ["", "## 四项主指标", "", "| 指标 | 无经验 | 有经验 |", "| --- | ---: | ---: |"]
    rows = [
        ("主机制 top-1 命中率", "primary_hit_rate", "pct"),
        ("证据充分集覆盖率", "evidence_sufficient_rate", "pct"),
        ("动作命中率（coverage，宏平均）", "action_coverage_rate", "pct"),
        ("严格动作集合一致率（诊断项）", "strict_action_match_rate", "pct"),
        ("动作精确率（诊断项）", "avg_action_precision", "pct"),
        ("错卡锚定率（诊断项；预测为返回卡但不是 primary）", "wrong_card_anchored_rate", "pct"),
        ("平均 token", "avg_tokens", "num"),
        ("平均工具调用数", "avg_tool_calls", "num"),
        ("平均迭代轮数", "avg_iterations", "num"),
    ]
    for label, key, kind in rows:
        vals = []
        for arm in ARMS:
            v = float(arms.get(arm, {}).get(key) or 0)
            vals.append(f"{v * 100:.2f}%" if kind == "pct" else f"{v:.2f}")
        lines.append(f"| {label} | {vals[0]} | {vals[1]} |")
    lines += [
        "",
        "判分口径：固定分母 60；有效 ATTRIBUTE 草案按 root_cause_label 精确等于主 mechanism_id 记命中；"
        "弃权/澄清/错前提/无草案计 0。证据需完整覆盖至少一组 primary sufficient set 且全部来自本轮工具实际返回；"
        "动作覆盖率为草案动作集合 ∩ expected_actions / |expected_actions| 的宏平均；成本为全分母平均。",
        "",
        "## 验收配置",
        "",
        f"- 协议：`{json.dumps(summary.get('protocol', {}), ensure_ascii=False)}`",
        f"- active 卡：{len(summary.get('active_cards', []))} 张；全 15 机制 active={summary.get('all_mechanisms_active')}",
        f"- locked case 摘要：`{summary.get('locked_cases', {}).get('ids_sha256')}`",
        "",
        "## 失败样例（主机制命中）",
        "",
    ]
    fails = summary.get("failure_samples", {})
    for key, label in [
        ("no_experience_only", "无经验命中、有经验未命中"),
        ("with_experience_only", "有经验命中、无经验未命中"),
        ("both", "两臂都命中"),
        ("neither", "两臂都未命中"),
    ]:
        counts = (fails.get("counts") or {}).get(key, 0)
        lines.append(f"- {label}：{counts} 条")
        for item in (fails.get("samples") or {}).get(key, []):
            lines.append(
                f"  - {item['case_id']}：期望 {item['expected_mechanism_id']}；"
                f"无经验 {item['no_experience']['disposition']}；有经验 {item['with_experience']['disposition']}"
            )
    lines += ["", "## 边界", "",
              "- locked_test 只用于验收，不参与制卡/调卡；本次未改题、未按结果追分。",
              "- 结论只到整体方向；每机制仅 4 条，不对单个机制下强结论；无统计检验，不写“显著提升”。",
              "- 无经验臂仅关闭经验来源；两臂同 prompt、同工具、同模型、同预算、同题、每条新上下文。",
              ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_skipped(output_dir: Path, reason: str, *, cases: list[dict[str, Any]],
                   active_cards: list[dict[str, Any]]) -> int:
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    summary = {
        "status": "skipped",
        "reason": reason,
        "generated_at": now,
        "run_id": uuid.uuid4().hex[:12],
        "dataset_version": "sentinelops_data_v2",
        "split": "locked_test",
        "protocol": _protocol() if cases else {},
        "locked_cases": {
            "n": len(cases),
            "ids_sha256": _ids_sha(cases),
            "content_sha256": _content_sha(cases),
        },
        "active_cards": active_cards,
        "all_mechanisms_active": _all_active(active_cards),
        "arms": {},
        "failure_samples": {"counts": {}, "samples": {}},
        "metrics_file": "experience_metrics.jsonl",
        "report_file": "experience_report.md",
    }
    (output_dir / "experience_metrics.jsonl").write_text("", encoding="utf-8")
    (output_dir / "experience_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _write_report(summary, output_dir / "experience_report.md")
    print(f"SKIPPED: {reason}")
    return 0


def _ids_sha(cases: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        json.dumps([e["case_id"] for e in cases], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _content_sha(cases: list[dict[str, Any]]) -> str:
    """题面 + 指标/窗口 + 完整 GT 的内容 hash；防止同 ID 题面被改动而无法察觉。"""
    payload = [
        {
            "case_id": e.get("case_id"),
            "metric_id": e.get("metric_id"),
            "scope": e.get("scope"),
            "window_start": e.get("window_start"),
            "window_end": e.get("window_end"),
            "symptom_text": e.get("symptom_text"),
            "ground_truth": e.get("ground_truth"),
        }
        for e in sorted(cases, key=lambda x: str(x.get("case_id")))
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _all_active(cards: list[dict[str, Any]]) -> bool:
    expected = expected_mechanisms()
    return bool(expected) and {c.get("mechanism_id") for c in cards} == expected


def main(argv: list[str] | None = None, *, model_fn: Any = None) -> int:
    parser = argparse.ArgumentParser(description="经验回流有/无经验对照（locked_test 60）")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条（0=全量 60；非正式验收）")
    parser.add_argument("--cases", default="", help="逗号分隔 case_id（调试用；非正式验收）")
    parser.add_argument("--output-dir", type=Path, default=EVAL_DIR, help="产物目录（默认 eval/）")
    parser.add_argument("--validate-only", action="store_true", help="只校验题集/active 卡，不调用模型")
    parser.add_argument(
        "--not-run-reason", default="",
        help="明确记录“本轮未运行完整 60×2 验收”的原因，写 skipped 产物而不调用模型",
    )
    parser.add_argument("--summary", type=Path, default=None, help="可选 summary 输出文件（覆盖默认名）")
    parser.add_argument("--report", type=Path, default=None, help="可选 report 输出文件")
    parser.add_argument("--metrics", type=Path, default=None, help="可选 metrics 输出文件")
    parser.add_argument(
        "--max-workers", type=int, default=1,
        help="并发 case 数（每条 case 的两臂仍串行；默认 1）",
    )
    parser.add_argument(
        "--arm-order", choices=("fixed", "alternating"), default="fixed",
        help="臂顺序：fixed=先 no_experience 后 with_experience；alternating=按 case 轮换",
    )
    args = parser.parse_args(argv)
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    metrics_path = args.metrics or output_dir / DEFAULT_METRICS.name
    summary_path = args.summary or output_dir / DEFAULT_SUMMARY.name
    report_path = args.report or output_dir / DEFAULT_REPORT.name

    only_ids = [x.strip() for x in args.cases.split(",") if x.strip()]
    cases = locked_cases(limit=args.limit, only_ids=only_ids or None)
    cards = load_active_cards()
    formal_candidate = len(cases) == 60 and not only_ids
    # 非正式子集运行绝不能覆盖正式验收摘要：必须显式给 --output-dir（测试/调试用）。
    if not formal_candidate and output_dir == EVAL_DIR.resolve():
        print(
            "REFUSED: 非正式子集运行（--limit/--cases）必须显式提供 --output-dir；"
            "禁止覆盖 eval/experience_summary.json 的正式验收产物。",
            file=sys.stderr,
        )
        return 2
    if args.validate_only:
        print({"locked": len(cases), "active_cards": len(cards), "all_mechanisms_active": _all_active(cards)})
        return 0 if cards and _all_active(cards) else 1

    if args.not_run_reason.strip():
        return _write_skipped(output_dir, args.not_run_reason.strip(), cases=cases, active_cards=cards)

    # 无 key / 无模型面板：写 skipped，不产生任何数字。
    if model_fn is None and not enabled("agent"):
        return _write_skipped(output_dir, "未配置 SENTINEL_LLM_API_KEY 或 agent 模型开关关闭；经验对照不产出数字", cases=cases, active_cards=cards)
    if not cards:
        return _write_skipped(output_dir, "NO_ACTIVE_EXPERIENCE_CARDS：没有已发布经验卡，有经验臂无法成立", cases=cases, active_cards=cards)
    if not _all_active(cards):
        return _write_skipped(
            output_dir,
            "ACTIVE_EXPERIENCE_INCOMPLETE：必须 15 个机制全部有 active 经验卡；"
            "有经验臂不完整时不得产出正式对照",
            cases=cases,
            active_cards=cards,
        )

    protocol = _protocol()
    protocol["arm_order"] = args.arm_order
    protocol["max_workers"] = max(1, int(args.max_workers))
    run_id = f"exp-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    started = time.time()
    rows: list[dict[str, Any] | None] = [None] * (len(cases) * len(ARMS))

    def _one(idx: int, event: dict[str, Any], arm: str, position: int) -> tuple[int, dict[str, Any]]:
        try:
            row = run_case(event, arm, model_fn=model_fn)
        except Exception as exc:  # noqa: BLE001 - 单条异常记 0/失败，不拖垮整轮
            from app.agent.loop import LoopResult

            fallback = LoopResult(
                answer_text="", stop_reason="runner_error",
                error=f"{type(exc).__name__}: {exc}",
            )
            row = judge(event, fallback)
            row["error"] = f"{type(exc).__name__}: {exc}"[:300]
        row.update({
            "run_id": run_id, "arm": arm, "arm_position": position + 1,
            "family": event["ground_truth"].get("root_cause_family"),
        })
        return idx * len(ARMS) + position, row

    def _arms_for(idx: int) -> tuple[str, ...]:
        if args.arm_order == "alternating" and idx % 2 == 1:
            return tuple(reversed(ARMS))
        return ARMS

    # 每个 case 两臂各自独立 ToolContext/消息；--max-workers>1 时 case 间并发，臂内顺序不变。
    workers = max(1, int(args.max_workers))
    if workers == 1:
        for idx, event in enumerate(cases):
            for position, arm in enumerate(_arms_for(idx)):
                _, row = _one(idx, event, arm, position)
                rows[idx * len(ARMS) + position] = row
            print(f"[{idx + 1}/{len(cases)}] {event['case_id']} done")
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(_one, idx, event, arm, position)
                for idx, event in enumerate(cases)
                for position, arm in enumerate(_arms_for(idx))
            ]
            for future in as_completed(futures):
                slot, row = future.result()
                rows[slot] = row
                done += 1
                case_done = done // len(ARMS)
                if done % len(ARMS) == 0:
                    print(f"[{case_done}/{len(cases)}] batch done (concurrency={workers})")
    final_rows = [row for row in rows if row is not None]
    rows = final_rows
    with metrics_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    by_arm = {arm: [r for r in rows if r["arm"] == arm] for arm in ARMS}
    arms = {arm: aggregate(by_arm[arm]) for arm in ARMS}
    failures = failure_samples(rows)
    summary: dict[str, Any] = {
        "status": "ok",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "run_id": run_id,
        "dataset_version": "sentinelops_data_v2",
        "split": "locked_test",
        "protocol": protocol,
        "locked_cases": {
            "n": len(cases),
            "ids_sha256": _ids_sha(cases),
            "content_sha256": _content_sha(cases),
        },
        "active_cards": cards,
        "all_mechanisms_active": _all_active(cards),
        "arms": arms,
        "failure_samples": failures,
        "scoring": {
            "denominator": "all locked_test cases (60)",
            "primary_hit_rate": "ATTRIBUTE draft root_cause_label == primary_mechanism_id; non-ATTRIBUTE/invalid=0",
            "evidence_sufficient_rate": "draft evidence_refs covers >=1 primary_sufficient_set and all refs returned by tools this run",
            "action_coverage_rate": "macro mean of |draft actions ∩ expected_actions| / |expected_actions|; non-ATTRIBUTE=0",
            "action_precision": "|draft actions ∩ expected_actions| / |draft actions|; non-ATTRIBUTE=0",
            "wrong_card_anchored_rate": "ATTRIBUTE draft predicts a mechanism that was returned by search_experience this run but is not the expected primary; =1 otherwise 0",
            "avg_tokens": "mean sum(prompt_tokens+completion_tokens) across all cases",
            "avg_tool_calls": "mean tool_calls across all cases",
        },
        "duration_seconds": round(time.time() - started, 1),
        "metrics_file": metrics_path.name,
        "report_file": report_path.name,
        "formal_full_run": formal_candidate,
    }
    if not summary["formal_full_run"]:
        summary["subset_note"] = "调试/子集运行，不是正式 60 条验收"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _write_report(summary, report_path)
    print(json.dumps({"status": "ok", "run_id": run_id, "arms": {k: {kk: arms[k][kk] for kk in (
        "n", "primary_hit_rate", "evidence_sufficient_rate", "action_coverage_rate", "avg_tokens", "avg_tool_calls"
    )} for k in ARMS}}, ensure_ascii=False))
    print("written:", metrics_path, summary_path, report_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
