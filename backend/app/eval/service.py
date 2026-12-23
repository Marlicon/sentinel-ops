"""评测结果读取与汇总：run_metrics.jsonl → 三数字 + 三消融对照。"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
METRICS_PATH = ROOT / "eval" / "run_metrics.jsonl"
BASELINE_PATH = ROOT / "eval" / "baseline_summary.json"
AGENTIC_SUMMARY_PATH = ROOT / "eval" / "agentic_summary.json"
AGENTIC_METRICS_PATH = ROOT / "eval" / "agentic_metrics.jsonl"
AGENTIC_BEFORE_SUMMARY_PATH = ROOT / "eval" / "agentic_before_summary.json"
EXTERNAL_SUMMARY_PATH = ROOT / "eval" / "external_baseline_summary.json"
REFUSAL_SUMMARY_PATH = ROOT / "eval" / "refusal_summary.json"
REFUSAL_LLM_SUMMARY_PATH = ROOT / "eval" / "refusal_llm_summary.json"
RAG_REPORT_PATH = ROOT / "eval" / "rag_retrieval_report.json"
RAG_HARD_REPORT_PATH = ROOT / "eval" / "rag_retrieval_hard_report.json"

KEYS = ["accuracy@1", "owner_hit", "sop_hit", "jump_hit", "cross_subtree_hit", "evidence_coverage"]
MODES = ["no_rag", "tech_rag", "biz_rag"]
SPLITS = ["in_distribution", "out_of_distribution"]


def load_records(path: Path = METRICS_PATH) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def aggregate(records: list[dict]) -> dict:
    if not records:
        return {}
    result = {key: round(sum(r.get(key, 0) for r in records) / len(records), 4) for key in KEYS}
    result["avg_jump_steps"] = round(sum(r.get("jump_steps", 0) for r in records) / len(records), 2)
    result["n"] = len(records)
    return result


def summary(records: list[dict] | None = None) -> dict:
    records = load_records() if records is None else records
    if not records:
        return {"available": False, "message": "尚未生成 run_metrics.jsonl，请先运行 make eval"}
    by_mode: dict[str, dict] = {}
    for mode in MODES:
        by_mode[mode] = {
            split: aggregate([r for r in records if r.get("mode") == mode and r.get("split") == split])
            for split in SPLITS
        }
    biz = by_mode["biz_rag"]
    return {
        "available": True,
        "total_records": len(records),
        "by_mode": by_mode,
        "three_numbers": {
            "in_distribution_accuracy": biz["in_distribution"]["accuracy@1"],
            "out_of_distribution_accuracy": biz["out_of_distribution"]["accuracy@1"],
            "avg_jump_steps": biz["in_distribution"]["avg_jump_steps"],
        },
        "baseline": baseline(),
    }


def current_digest(records: list[dict] | None = None) -> str:
    import hashlib

    records = load_records() if records is None else records
    return hashlib.sha256(
        "".join(json.dumps(r, sort_keys=True) for r in records).encode("utf-8")
    ).hexdigest()[:16]


def baseline() -> dict:
    if not BASELINE_PATH.exists():
        return {"available": False}
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    return {"available": True, **{k: v for k, v in data.items() if k != "passed_case_ids"}}


def agentic_summary(limit: int = 20) -> dict:
    """agentic 双轨评测结果：模型 tool-calling 循环的归因与路由指标。

    未配置模型密钥时 runner 只写 status=skipped，这里如实透出，不回填确定性数字。
    批次 2 起同时透出改造前基线（before）与 summary.comparison（逐 split 前后对照）。
    """
    if not AGENTIC_SUMMARY_PATH.exists():
        return {
            "available": False,
            "status": "not_run",
            "message": "尚未运行 agentic 评测：python eval/agentic_eval.py",
        }
    data = json.loads(AGENTIC_SUMMARY_PATH.read_text(encoding="utf-8"))
    records = load_records(AGENTIC_METRICS_PATH)
    before: dict | None = None
    if AGENTIC_BEFORE_SUMMARY_PATH.exists():
        try:
            raw = json.loads(AGENTIC_BEFORE_SUMMARY_PATH.read_text(encoding="utf-8"))
            if raw.get("status") == "ok":
                before = {
                    "generated_at": raw.get("generated_at"),
                    "model": raw.get("model"),
                    "protocol": raw.get("protocol"),
                    "sample": raw.get("sample"),
                    "attribution": raw.get("attribution"),
                    "recoveries": raw.get("recoveries"),
                    "total_records": raw.get("total_records"),
                }
        except (OSError, ValueError):
            before = None
    return {
        "available": data.get("status") == "ok",
        **data,
        "records": len(records),
        "recent": records[-limit:],
        "before": before,
    }


def external_summary() -> dict:
    """外部方法基线（llm_direct / generic_rag）与确定性 biz_rag 的并排对照。"""
    if not EXTERNAL_SUMMARY_PATH.exists():
        return {
            "available": False,
            "status": "not_run",
            "message": "尚未运行外部基线评测：python eval/external_baseline_eval.py",
        }
    data = json.loads(EXTERNAL_SUMMARY_PATH.read_text(encoding="utf-8"))
    if data.get("status") != "ok":
        return {"available": False, **data}
    return {"available": True, **data}


def refusal_summary() -> dict:
    """归因拒答/澄清题：引擎当前表现 + LLM 对照（若有产物）。"""
    if not REFUSAL_SUMMARY_PATH.exists():
        return {
            "available": False,
            "status": "not_run",
            "message": "尚未运行拒答评测：python eval/attribution_refusal_eval.py",
        }
    data = json.loads(REFUSAL_SUMMARY_PATH.read_text(encoding="utf-8"))
    if data.get("status") != "ok":
        return {"available": False, **data}
    llm: dict | None = None
    if REFUSAL_LLM_SUMMARY_PATH.exists():
        llm_data = json.loads(REFUSAL_LLM_SUMMARY_PATH.read_text(encoding="utf-8"))
        if llm_data.get("status") == "ok":
            llm = {
                "status": "ok",
                "generated_at": llm_data.get("generated_at"),
                "model": llm_data.get("model"),
                "totals": llm_data.get("totals"),
            }
        else:
            llm = {"status": llm_data.get("status"), "reason": llm_data.get("reason")}
    return {"available": True, **data, "llm_reference": llm}


def rag_hard_summary() -> dict:
    """独立难例集摘要；报告不存在/被跳过时 available=false，不伪装数字。"""
    if not RAG_HARD_REPORT_PATH.exists():
        return {
            "available": False,
            "status": "not_run",
            "message": "尚未运行难例评测：python eval/rag_retrieval_hard_eval.py --split test",
        }
    try:
        data = json.loads(RAG_HARD_REPORT_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"available": False, "status": "error", "message": f"难例报告不可读：{exc}"}
    if data.get("status") != "ok":
        return {
            "available": False,
            "status": data.get("status", "skipped"),
            "message": data.get("message") or "难例评测未产出可用结果",
        }
    return {"available": True, **data}


def rag_summary() -> dict:
    """块级检索评测结果：三问答案、消融表与失败样例（含难例集摘要）。"""
    hard = rag_hard_summary()
    if not RAG_REPORT_PATH.exists():
        return {
            "available": False,
            "status": "not_run",
            "message": "尚未运行块级检索评测：python eval/rag_retrieval_eval.py",
            "hard": hard,
        }
    data = json.loads(RAG_REPORT_PATH.read_text(encoding="utf-8"))
    return {"available": data.get("status") == "ok", **data, "hard": hard}


def adopt_baseline(actor: str = "operator") -> dict:
    """把当前评测结果设为门禁基线（人工确认后调用）。"""
    import datetime

    records = load_records()
    if not records:
        return {"adopted": False, "reason": "无评测记录"}
    data = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "adopted_by": actor,
        "records": len(records),
        "summary": summary(records)["by_mode"],
        "passed_case_ids": sorted(
            f"{r['case_id']}|{r['mode']}|{r['split']}" for r in records if r.get("accuracy@1") == 1
        ),
        "digest": current_digest(records),
    }
    BASELINE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"adopted": True, "digest": data["digest"], "records": len(records)}
