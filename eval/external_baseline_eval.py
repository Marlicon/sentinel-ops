"""归因评测的外部方法基线：裸模型（llm_direct）与通用 RAG（generic_rag）。

与确定性消融（eval/attribution_eval.py 的 no_rag / tech_rag / biz_rag）并列，
回答「相对外部方法，业务语料与结构化归因的增益是多少」：

- llm_direct：不给任何检索上下文，模型只根据异常现象输出根因族；
- generic_rag：单路 BM25 top-5 文档片段作为上下文（不依赖业务规则、
  双通道、案例跳转先验与维度剪枝），模型输出根因族。

两种方法都不读取 ground_truth，也不读取 anomaly_case 案例卡（避免把标注答案塞进上下文）。
同一 45 个 case、同一模型、同一输出契约。未配置模型密钥时只写 status=skipped，
不产出数字，避免把确定性结果冒充外部基线结果。

运行：python eval/external_baseline_eval.py [--limit N] [--methods llm_direct,generic_rag]
产物：eval/external_baseline_metrics.jsonl、eval/external_baseline_summary.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.anomaly import AnomalyEvent
from app.common import data_paths
from app.llm.client import LlmCallError, LlmResponse, LlmUnavailable, chat_messages, enabled, parse_json
from app.rag.retriever import _bm25_scores
from app.rag.store import load_docs

# 历史 v1 外部基线（45 条 v1 样本）；当前 v2 新评测走 text2sql_eval / experience_eval。
ANOMALY_PATH = data_paths.DATA_ROOT / "baseline_v1" / "anomaly_events.jsonl"
METRICS_PATH = ROOT / "eval" / "external_baseline_metrics.jsonl"
SUMMARY_PATH = ROOT / "eval" / "external_baseline_summary.json"
BASELINE_METRICS = ROOT / "eval" / "run_metrics.jsonl"

METHODS = ("llm_direct", "generic_rag")
FAMILIES = (
    "FIRMWARE_ONBOARDING",
    "SLA_BREACH",
    "SATISFACTION_DROP",
    "CAMPAIGN_EXPIRY",
    "CONTRACT_RISK",
)
GENERIC_RAG_KINDS = {"metric_def", "dimension_node", "sop", "owner_policy", "evidence_doc"}
GENERIC_RAG_TOP_K = 5
GENERIC_RAG_SNIPPET_CHARS = 500
SPLITS = ("in_distribution", "out_of_distribution")

SYSTEM_PROMPT = """你是政企服务运营平台的异常归因助手。根据给出的异常现象判断根因族。

根因族只能从以下枚举中选择：
- FIRMWARE_ONBOARDING：固件发布或设备接入引导导致的问题
- SLA_BREACH：SLA 超期或服务级别未达标
- SATISFACTION_DROP：客户满意度下滑
- CAMPAIGN_EXPIRY：营销活动到期带来的影响
- CONTRACT_RISK：合同条款或履约风险

只输出一个 JSON 对象，不要输出解释性文字：
{"root_cause_family": "上述枚举之一或 UNKNOWN", "owner_role": "service-ops|sales-ops|contract-ops|unknown",
 "sop_ref": "你判断应使用的处置规则编号，没有把握填空字符串", "confidence": 0.0,
 "reason": "一句话理由"}
不确定时 root_cause_family 填 UNKNOWN，不要猜测。"""


def load_cases() -> list[AnomalyEvent]:
    return [
        AnomalyEvent.model_validate_json(line)
        for line in ANOMALY_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def build_case_text(case: AnomalyEvent) -> str:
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
    )


def generic_retrieve(query: str, top_k: int = GENERIC_RAG_TOP_K) -> list[dict[str, Any]]:
    """通用稀疏检索：BM25 top-k 文档片段，不含案例卡与业务结构化通道。"""
    docs = [
        doc
        for doc in load_docs(use_overlay=False)
        if doc.get("kind") in GENERIC_RAG_KINDS
    ]
    if not docs:
        return []
    texts = [f"{doc.get('title', '')} {doc.get('body', '')}" for doc in docs]
    scores = _bm25_scores(query, texts)
    ranked = sorted(range(len(docs)), key=lambda i: scores[i], reverse=True)
    hits = []
    for index in ranked:
        if scores[index] <= 0:
            continue
        doc = docs[index]
        hits.append({
            "doc_id": doc.get("id", ""),
            "kind": doc.get("kind", ""),
            "title": doc.get("title", ""),
            "body": (doc.get("body") or "")[:GENERIC_RAG_SNIPPET_CHARS],
        })
        if len(hits) >= top_k:
            break
    return hits


def build_messages(case: AnomalyEvent, method: str) -> tuple[list[dict[str, str]], int]:
    user = build_case_text(case) + "请按 JSON 契约输出根因族判断。"
    rag_hits = 0
    if method == "generic_rag":
        hits = generic_retrieve(case.symptom_text + " " + case.metric_name)
        rag_hits = len(hits)
        if hits:
            blocks = [
                f"[{index}] {hit['title']}\n{hit['body']}"
                for index, hit in enumerate(hits, start=1)
            ]
            user += "\n\n以下是从业务文档中检索到的片段（可能相关也可能无关，仅供参照）：\n" + "\n\n".join(blocks)
        else:
            user += "\n\n（本次检索没有命中任何文档片段。）"
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ], rag_hits


def normalize_family(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text in FAMILIES:
        return text
    for family in FAMILIES:
        if family in text:
            return family
    return "UNKNOWN"


def judge(case: AnomalyEvent, payload: dict[str, Any]) -> dict[str, Any]:
    gt = case.ground_truth
    if gt is None:
        raise ValueError(f"{case.case_id} 缺少 ground_truth，不能用于外部基线评测")
    predicted = normalize_family(payload.get("root_cause_family"))
    owner = str(payload.get("owner_role") or "").strip().lower()
    sop = str(payload.get("sop_ref") or "").strip().upper()
    return {
        "predicted_family": predicted,
        "accuracy@1": int(predicted == gt.root_cause_family.value),
        "owner_hit": int(owner == gt.expected_owner.lower()),
        "sop_hit": int(sop == gt.expected_sop.upper()),
        "abstain": int(predicted == "UNKNOWN"),
    }


def default_model_fn(messages: list[dict], **kwargs: Any) -> LlmResponse:
    return chat_messages(messages, feature="agent", max_tokens=600)


def run_case(case: AnomalyEvent, method: str, *, model_fn: Any = None) -> dict[str, Any]:
    messages, rag_hits = build_messages(case, method)
    call = model_fn or default_model_fn
    gt = case.ground_truth
    try:
        response = call(messages)
    except (LlmUnavailable, LlmCallError) as exc:
        return {
            "case_id": case.case_id,
            "method": method,
            "family": gt.root_cause_family.value if gt else "",
            "variant_axis": gt.variant_axis.value if gt else "",
            "difficulty": gt.difficulty_tier.value if gt else "",
            "error": str(exc),
            "predicted_family": "ERROR",
            "accuracy@1": 0,
            "owner_hit": 0,
            "sop_hit": 0,
            "abstain": 0,
            "rag_hits": rag_hits,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "model": "",
        }
    payload = parse_json(response.text)
    verdict = judge(case, payload)
    return {
        "case_id": case.case_id,
        "method": method,
        "family": gt.root_cause_family.value,
        "variant_axis": gt.variant_axis.value,
        "difficulty": gt.difficulty_tier.value,
        "predicted_family": verdict["predicted_family"],
        "accuracy@1": verdict["accuracy@1"],
        "owner_hit": verdict["owner_hit"],
        "sop_hit": verdict["sop_hit"],
        "abstain": verdict["abstain"],
        "rag_hits": rag_hits,
        "confidence": payload.get("confidence"),
        "reason": str(payload.get("reason") or "")[:200],
        "prompt_tokens": int(response.prompt_tokens or 0),
        "completion_tokens": int(response.completion_tokens or 0),
        "latency_ms": int(response.latency_ms or 0),
        "model": str(response.model or ""),
    }


def aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {}
    valid = [r for r in records if r.get("predicted_family") != "ERROR"]
    errors = len(records) - len(valid)
    by_family: dict[str, dict[str, Any]] = {}
    for family in sorted({r["family"] for r in records if r.get("family")}):
        subset = [r for r in valid if r["family"] == family]
        if subset:
            by_family[family] = {
                "n": len(subset),
                "accuracy@1": round(sum(r["accuracy@1"] for r in subset) / len(subset), 4),
            }
    base_n = len(valid) or 1
    return {
        "n": len(valid),
        "errors": errors,
        "accuracy@1": round(sum(r["accuracy@1"] for r in valid) / base_n, 4),
        "owner_hit": round(sum(r["owner_hit"] for r in valid) / base_n, 4),
        "sop_hit": round(sum(r["sop_hit"] for r in valid) / base_n, 4),
        "abstain_rate": round(sum(r["abstain"] for r in valid) / base_n, 4),
        "avg_prompt_tokens": round(sum(r["prompt_tokens"] for r in valid) / base_n, 1),
        "avg_completion_tokens": round(sum(r["completion_tokens"] for r in valid) / base_n, 1),
        "by_family": by_family,
        "predicted_distribution": dict(Counter(r["predicted_family"] for r in valid)),
    }


def baseline_reference() -> dict[str, Any]:
    """确定性 biz_rag 双数字，用于与外部方法并排对照。"""
    if not BASELINE_METRICS.exists():
        return {"available": False}
    records = [
        json.loads(line)
        for line in BASELINE_METRICS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    out: dict[str, Any] = {"available": True}
    for split in SPLITS:
        subset = [
            r for r in records
            if r.get("mode") == "biz_rag" and r.get("split") == split
        ]
        if subset:
            out[split] = {
                "accuracy@1": round(sum(r.get("accuracy@1", 0) for r in subset) / len(subset), 4),
                "owner_hit": round(sum(r.get("owner_hit", 0) for r in subset) / len(subset), 4),
                "sop_hit": round(sum(r.get("sop_hit", 0) for r in subset) / len(subset), 4),
                "avg_jump_steps": round(sum(r.get("jump_steps", 0) for r in subset) / len(subset), 2),
                "n": len(subset),
            }
    return out


def run(
    *,
    methods: list[str] | None = None,
    limit: int = 0,
    model_fn: Any = None,
) -> dict[str, Any]:
    chosen = [m for m in (methods or list(METHODS)) if m in METHODS]
    if not chosen:
        raise ValueError(f"methods 必须来自 {METHODS}")
    cases = load_cases()
    if limit:
        cases = cases[:limit]
    records: list[dict[str, Any]] = []
    for method in chosen:
        for case in cases:
            records.append(run_case(case, method, model_fn=model_fn))

    with METRICS_PATH.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    summary: dict[str, Any] = {
        "status": "ok",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": next((r["model"] for r in records if r.get("model")), ""),
        "note": (
            "同一批 45 个异常 case 的外部方法对照；generic_rag 只用单路 BM25 top-5 文档片段，"
            "两种方法都不读取 ground_truth 与 anomaly_case 案例卡。owner/sop 依赖业务规则映射，"
            "外部方法命中率仅作参考，主指标为根因族 accuracy@1。"
        ),
        "methods": {
            method: aggregate([r for r in records if r["method"] == method])
            for method in chosen
        },
        "comparison": {"biz_rag": baseline_reference()},
        "total_records": len(records),
        "metrics_path": str(METRICS_PATH),
    }
    SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None, *, model_fn: Any = None) -> int:
    parser = argparse.ArgumentParser(description="归因评测外部方法基线（llm_direct / generic_rag）")
    parser.add_argument("--limit", type=int, default=0, help="每个方法只跑前 N 个 case（0=全量 45）")
    parser.add_argument(
        "--methods",
        default=",".join(METHODS),
        help="逗号分隔的方法名，可选 llm_direct,generic_rag",
    )
    args = parser.parse_args(argv)

    if model_fn is None and not enabled("agent"):
        payload = {
            "status": "skipped",
            "reason": "未配置 SENTINEL_LLM_API_KEY 或 agent 模型开关关闭；外部基线不产出数字",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        SUMMARY_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"SKIPPED：{payload['reason']}")
        return 0

    methods = [m.strip() for m in args.methods.split(",") if m.strip()]
    summary = run(methods=methods, limit=args.limit, model_fn=model_fn)
    for method, metrics in summary["methods"].items():
        print(
            f"{method:12s} n={metrics['n']} errors={metrics['errors']} "
            f"acc@1={metrics['accuracy@1']:.3f} owner={metrics['owner_hit']:.3f} "
            f"sop={metrics['sop_hit']:.3f} abstain={metrics['abstain_rate']:.3f} "
            f"tokens={metrics['avg_prompt_tokens']:.0f}+{metrics['avg_completion_tokens']:.0f}"
        )
    print(f"产物：{METRICS_PATH} / {SUMMARY_PATH}")
    return 0


if __name__ == "__main__":
    main()
