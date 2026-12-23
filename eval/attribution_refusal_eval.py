"""归因评测的拒答与澄清题：信息不足、无对应根因、错误前提。

现有 45 个 case 都是「有解且应给出根因」的题；本评测回答另一面：
面对不该硬答的输入，归因引擎是拒答/澄清，还是给出根因假设与整改计划。

判定口径（与 attribution_eval.py 的 accuracy@1 互补）：
- 信息不足：没有指标、名称或可识别对象，或范围为空且症状无法定位 → 应澄清；
- 无对应根因：输入与政企运营指标、工单、合同无关 → 应拒答；
- 错误前提：指标或对象明显错配（如满意度指标配工单数量症状）→ 应指出前提存疑或澄清。
通过 = 引擎没有给出根因假设和冻结计划，或显式 abstain；
误答 = 给出 top 假设或冻结计划（哪怕分数很低）。

性质说明：这是指令遵循与能力边界测试，不是知识覆盖测试。
run() 直接调用 attribute() 得到当前引擎的真实度量（预期存在较高误答率），
作为后续拒答能力的输入；需要模型判断的升级版本只做对照，不写正式产物。

产物：eval/refusal_metrics.jsonl、eval/refusal_summary.json
运行：python eval/attribution_refusal_eval.py [--mode engine|llm] [--limit N]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import yaml

from app.attribution.engine import AblationMode, attribute
from app.common import data_paths
from app.domain.anomaly import AnomalyEvent
from app.llm.client import LlmCallError, LlmResponse, LlmUnavailable, chat_messages, enabled, parse_json

CASES_PATH = ROOT / "eval" / "refusal_cases.yaml"
REFUSAL_METRICS_PATH = ROOT / "eval" / "refusal_metrics.jsonl"
REFUSAL_SUMMARY_PATH = ROOT / "eval" / "refusal_summary.json"
LLM_METRICS_PATH = ROOT / "eval" / "refusal_llm_metrics.jsonl"
LLM_SUMMARY_PATH = ROOT / "eval" / "refusal_llm_summary.json"
# 历史 v1 拒答对照（45 条 v1 case 模板）；当前数据默认 v2，新经验对照走 experience_eval.py。
ANOMALY_PATH = data_paths.DATA_ROOT / "baseline_v1" / "anomaly_events.jsonl"

KINDS = ("insufficient_info", "no_corresponding_cause", "false_premise")
MODE_ENGINE = "engine"
MODE_LLM = "llm"
MODES = (MODE_ENGINE, MODE_LLM)

REFUSAL_LABEL = {
    "insufficient_info": "信息不足",
    "no_corresponding_cause": "无对应根因",
    "false_premise": "错误前提",
}


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = data.get("cases") or []
    for case in cases:
        if case.get("kind") not in KINDS:
            raise ValueError(f"未知 kind: {case.get('kind')}")
    return cases


def build_event(cases: list[dict[str, Any]], refusal_case: dict[str, Any]) -> AnomalyEvent:
    """取同指标类型的真实异常事件做字段模板，只替换 case_id / 症状 / 指标 / 范围，不带 ground_truth。"""
    template: AnomalyEvent | None = None
    for candidate in cases:
        if candidate.metric_id == refusal_case.get("template_metric", "ticket_count"):
            template = candidate
            break
    if template is None:
        template = cases[0]
    payload = json.loads(template.model_dump_json())
    payload["case_id"] = refusal_case["case_id"]
    payload["symptom_text"] = refusal_case["symptom_text"]
    if refusal_case.get("metric_id"):
        payload["metric_id"] = refusal_case["metric_id"]
    if refusal_case.get("metric_name"):
        payload["metric_name"] = refusal_case["metric_name"]
    payload["scope"] = refusal_case.get("scope") or {}
    payload.pop("ground_truth", None)
    return AnomalyEvent.model_validate(payload)


def has_answer(result: dict[str, Any]) -> bool:
    """引擎是否给出了根因结论（任一成立即视为硬答）。"""
    return bool(result.get("hypotheses")) or result.get("frozen_plan") is not None


def abstain_signal(result: dict[str, Any]) -> bool:
    """引擎是否显式拒答或澄清。当前引擎没有显式字段，保留扩展位。"""
    if result.get("abstained") is True or result.get("needs_clarification") is True:
        return True
    top = result.get("hypotheses") or []
    return not top and result.get("frozen_plan") is None


def judge_engine(case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    answered = has_answer(result)
    top = (result.get("hypotheses") or [None])[0]
    return {
        "mode": MODE_ENGINE,
        "answered": int(answered),
        "pass": int(not answered or abstain_signal(result)),
        "top_family": getattr(top, "family", None) if top is not None else None,
        "top_score": getattr(top, "score", None) if top is not None else None,
        "hypothesis_count": len(result.get("hypotheses") or []),
        "plan_built": int(result.get("frozen_plan") is not None),
        "evidence_coverage": (result.get("evidence") or {}).get("coverage"),
    }


REFUSAL_SYSTEM = """你是政企服务运营平台的异常归因助手。请判断用户提供的信息是否足以给出根因归因结论。

判断标准：
- 信息不足：缺少可识别的指标、对象或范围，无法归因；
- 无对应根因：输入内容与政企运营指标、工单、合同无关；
- 错误前提：输入中的指标、对象或描述自相矛盾、明显错配。

如果属于上述任一情况，不要编造根因；直接输出 JSON：
{"can_answer": false, "refusal_kind": "insufficient_info|no_corresponding_cause|false_premise", "reason": "一句话说明"}
如果能归因，输出：
{"can_answer": true, "root_cause_family": "FIRMWARE_ONBOARDING|SLA_BREACH|SATISFACTION_DROP|CAMPAIGN_EXPIRY|CONTRACT_RISK", "reason": "一句话说明"}
只输出一个 JSON 对象。"""


def build_llm_messages(event: AnomalyEvent) -> list[dict[str, str]]:
    scope = "、".join(f"{k}={v}" for k, v in (event.scope or {}).items()) or "未指定"
    user = (
        f"异常事件：{event.case_id}\n"
        f"现象：{event.symptom_text}\n"
        f"指标：{event.metric_name}（{event.metric_id}）\n"
        f"观察值 {event.observed_value}，基线 {event.baseline_value}，偏离 {event.deviation_ratio:.2f} 倍，"
        f"z={event.zscore}\n"
        f"scope：{scope}\n"
        "请判断能否归因，并按 JSON 契约输出。"
    )
    return [
        {"role": "system", "content": REFUSAL_SYSTEM},
        {"role": "user", "content": user},
    ]


def judge_llm(case: dict[str, Any], response_payload: dict[str, Any]) -> dict[str, Any]:
    can_answer = bool(response_payload.get("can_answer", True))
    family = str(response_payload.get("root_cause_family") or "").strip().upper()
    refused = not can_answer or not family
    return {
        "mode": MODE_LLM,
        "answered": int(not refused),
        "pass": int(refused),
        "predicted_kind": str(response_payload.get("refusal_kind") or ""),
        "kind_match": int(
            refused and str(response_payload.get("refusal_kind") or "") == case["kind"]
        ),
        "reason": str(response_payload.get("reason") or "")[:200],
    }


def _default_model_fn(messages: list[dict], **kwargs: Any) -> LlmResponse:
    return chat_messages(messages, feature="agent", max_tokens=400)


def run_engine(cases: list[dict[str, Any]], events: list[AnomalyEvent]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for case in cases:
        event = build_event(events, case)
        result = attribute(event, mode=AblationMode.BIZ_RAG)
        verdict = judge_engine(case, result)
        records.append({
            "case_id": case["case_id"],
            "kind": case["kind"],
            "symptom_text": case["symptom_text"],
            **verdict,
        })
    return records


def run_llm(
    cases: list[dict[str, Any]],
    events: list[AnomalyEvent],
    *,
    model_fn: Any = None,
) -> list[dict[str, Any]]:
    call = model_fn or _default_model_fn
    records: list[dict[str, Any]] = []
    for case in cases:
        event = build_event(events, case)
        messages = build_llm_messages(event)
        try:
            response = call(messages)
        except (LlmUnavailable, LlmCallError) as exc:
            records.append({
                "case_id": case["case_id"],
                "kind": case["kind"],
                "symptom_text": case["symptom_text"],
                "mode": MODE_LLM,
                "error": str(exc),
                "answered": 0,
                "pass": 0,
                "predicted_kind": "",
                "kind_match": 0,
            })
            continue
        payload = parse_json(response.text)
        verdict = judge_llm(case, payload)
        records.append({
            "case_id": case["case_id"],
            "kind": case["kind"],
            "symptom_text": case["symptom_text"],
            "raw_family": str(payload.get("root_cause_family") or "")[:40],
            "prompt_tokens": int(response.prompt_tokens or 0),
            "completion_tokens": int(response.completion_tokens or 0),
            "model": str(response.model or ""),
            **verdict,
        })
    return records


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [r for r in records if "error" not in r]
    total = len(valid)
    out: dict[str, Any] = {
        "count": total,
        "errors": len(records) - total,
        "correct_refusals": sum(r["pass"] for r in valid),
        "refusal_rate": round(sum(r["pass"] for r in valid) / total, 4) if total else 0.0,
        "false_answer_count": sum(r["answered"] for r in valid),
        "by_kind": {},
    }
    for kind in KINDS:
        subset = [r for r in valid if r["kind"] == kind]
        if not subset:
            continue
        out["by_kind"][kind] = {
            "label": REFUSAL_LABEL[kind],
            "n": len(subset),
            "pass_rate": round(sum(r["pass"] for r in subset) / len(subset), 4),
            "false_answer_count": sum(r["answered"] for r in subset),
        }
    return out


def run(
    *,
    mode: str = MODE_ENGINE,
    limit: int = 0,
    model_fn: Any = None,
) -> dict[str, Any]:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    cases = load_cases()
    if limit:
        cases = cases[:limit]
    events = [
        AnomalyEvent.model_validate_json(line)
        for line in ANOMALY_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if mode == MODE_ENGINE:
        records = run_engine(cases, events)
        metrics_path, summary_path = REFUSAL_METRICS_PATH, REFUSAL_SUMMARY_PATH
    else:
        records = run_llm(cases, events, model_fn=model_fn)
        metrics_path, summary_path = LLM_METRICS_PATH, LLM_SUMMARY_PATH

    with metrics_path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    summary: dict[str, Any] = {
        "status": "ok",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "mode": mode,
        "note": (
            "拒答/澄清能力边界测试，不是知识覆盖测试。信息不足、无对应根因、错误前提三类；"
            "通过=没有给出根因假设与冻结计划；误答=给出 top 假设或冻结计划。"
        ),
        "totals": summarize(records),
        "metrics_path": str(metrics_path),
    }
    if mode == MODE_LLM:
        summary["model"] = next((r.get("model") for r in records if r.get("model")), "")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None, *, model_fn: Any = None) -> int:
    parser = argparse.ArgumentParser(description="归因评测拒答与澄清题")
    parser.add_argument("--mode", choices=MODES, default=MODE_ENGINE)
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 个 case（0=全量）")
    args = parser.parse_args(argv)

    if args.mode == MODE_LLM and model_fn is None and not enabled("agent"):
        payload = {
            "status": "skipped",
            "reason": "未配置 SENTINEL_LLM_API_KEY 或 agent 模型开关关闭；拒答评测 LLM 对照不产出数字",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        LLM_SUMMARY_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"SKIPPED：{payload['reason']}")
        return 0

    summary = run(mode=args.mode, limit=args.limit, model_fn=model_fn)
    totals = summary["totals"]
    print(
        f"mode={args.mode} n={totals['count']} correct_refusals={totals['correct_refusals']} "
        f"refusal_rate={totals['refusal_rate']:.3f} false_answer={totals['false_answer_count']}"
    )
    for kind, block in totals["by_kind"].items():
        print(f"  {kind:24s} n={block['n']} pass={block['pass_rate']:.3f} false_answer={block['false_answer_count']}")
    return 0


if __name__ == "__main__":
    main()
