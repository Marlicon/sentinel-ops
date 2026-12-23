"""sentinelops_data_v2 experience outcomes 模拟（只针对 experience_source 120 条）。

参数（已对用户确认）：
- 每 source case：1 个推荐动作 + 1 个错误动作，各 5 trials → 120×10=1,200 行。
- 错误动作从 action_catalog 其他机制推荐动作中选，排除本 case 所有 cause 的推荐动作。
- approved ~ Bernoulli(0.90)。
- coverage W = Σ share(c) for causes whose recommended_action_codes 包含该动作。
  - 推荐动作（覆盖主因）：p_success = 0.85 * W（单因=0.85；双因=0.85×0.65..0.80）
  - 错误动作（W=0）：p_success = 0.12
  - success = approved ∧ Bernoulli(p_success)
  - 无审批条件单因推荐≈0.90×0.85=0.765，错误≈0.90×0.12=0.108。
- metric_recovered == success；成功推荐 recovery_days 1–7，成功错误动作 8–21，失败 null。
- satisfaction_delta 成功 +0.2..+0.8，失败 -0.1..+0.05；reopened 成功 0.06 / 失败 0.30；
  cost=action_catalog.cost + 小抖动；recorded_at=2026-12-21T00:00:00。
"""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict

from . import RANDOM_SEED
from .generate_core_v2 import rng_for
from .mechanisms import ACTIONS_BY_CODE, ACTION_CATALOG, MECH_BY_ID, MECHANISMS
from . import RANDOM_SEED  # noqa: F401  (re-export clarity)

PARAMETERS_VERSION = "outcomes_v2_params_20261221"
RECORDED_AT = "2026-12-21T00:00:00"
APPROVAL_PROB = 0.90
RECOMMENDED_BASE_SUCCESS = 0.85
WRONG_SUCCESS = 0.12
TRIALS_PER_ACTION = 5


def _wrong_action_code(primary_mech: str, causes: list[dict], case_id: str) -> str:
    cause_mechs = {c["mechanism_id"] for c in causes}
    banned = {MECH_BY_ID[m]["action"] for m in cause_mechs}
    candidates = sorted(
        a["code"] for a in ACTION_CATALOG
        if a.get("is_recommended") and a["code"] not in banned
    )
    assert candidates, (primary_mech, cause_mechs)
    r = random.Random(f"{RANDOM_SEED}:outcome-wrong:{case_id}")
    return candidates[r.randrange(len(candidates))]


def _coverage_share(action_code: str, causes: list[dict]) -> tuple[float, list[str]]:
    covered: list[str] = []
    share = 0.0
    for c in causes:
        m = MECH_BY_ID[c["mechanism_id"]]
        if action_code in [m["action"]]:
            covered.append(c["mechanism_id"])
            share += float(c["share"])
    return round(share, 4), covered


def build_outcomes(main_plans: list[dict]) -> list[dict]:
    source = sorted([p for p in main_plans if p["split"] == "experience_source"], key=lambda x: int(x["case_id"].split("-")[1]))
    assert len(source) == 120, len(source)
    rows: list[dict] = []
    oid = 0
    for p in source:
        prim = p["primary_mechanism_id"]
        rec_code = MECH_BY_ID[prim]["action"]
        wrong_code = _wrong_action_code(prim, p["causes"], p["case_id"])
        assert wrong_code != rec_code
        for arm, code in (("recommended", rec_code), ("wrong", wrong_code)):
            is_rec = arm == "recommended"
            r = rng_for("outcome", p["case_id"], code)
            w, covered = _coverage_share(code, p["causes"])
            if is_rec:
                assert w > 0, (p["case_id"], code, covered)
            else:
                assert w == 0, (p["case_id"], code, covered)
            p_success = RECOMMENDED_BASE_SUCCESS * w if is_rec else WRONG_SUCCESS
            for trial in range(1, TRIALS_PER_ACTION + 1):
                oid += 1
                approved = r.random() < APPROVAL_PROB
                success = bool(approved and r.random() < p_success)
                if success:
                    recovery_days = r.randint(1, 7) if is_rec else r.randint(8, 21)
                    satisfaction_delta = round(r.uniform(0.2, 0.8), 2)
                    reopened = r.random() < 0.06
                else:
                    recovery_days = None
                    satisfaction_delta = round(r.uniform(-0.1, 0.05), 2)
                    reopened = r.random() < 0.30
                cost = round(max(0.1, float(ACTIONS_BY_CODE[code]["cost"]) + r.uniform(-0.5, 0.5)), 2)
                rows.append({
                    "outcome_id": f"OUT-{oid:06d}",
                    "case_id": p["case_id"],
                    "mechanism_id": prim,
                    "cause_ids": [c["mechanism_id"] for c in sorted(p["causes"], key=lambda x: -float(x["share"]))],
                    "action_code": code,
                    "sop_ref": MECH_BY_ID[prim]["sop"],
                    "is_recommended_action": is_rec,
                    "trial_index": trial,
                    "approved": bool(approved),
                    "success": bool(success),
                    "metric_recovered": bool(success),
                    "recovery_days": recovery_days,
                    "satisfaction_delta": satisfaction_delta,
                    "reopened": bool(reopened),
                    "cost": cost,
                    "recorded_at": RECORDED_AT,
                    "split": "experience_source",
                    "covered_cause_ids": covered,
                    "coverage_share": w,
                    "p_success_parameter": round(p_success, 4),
                    "approval_probability_parameter": APPROVAL_PROB,
                    "parameters_version": PARAMETERS_VERSION,
                })
    assert oid == 1200 and len(rows) == 1200
    assert all(r["case_id"] in {p["case_id"] for p in source} for r in rows)
    return rows


def outcome_stats(rows: list[dict], main_plans: list[dict]) -> dict:
    """按推荐的 source case / 错误动作 / approved 条件汇总。"""
    src_ids = {p["case_id"] for p in main_plans if p["split"] == "experience_source"}
    assert {r["case_id"] for r in rows} <= src_ids
    assert len(rows) == 1200
    out: dict = {"total_rows": len(rows), "trials_per_action": TRIALS_PER_ACTION,
                 "case_count": len({r["case_id"] for r in rows}),
                 "actions_per_case": 2, "rows_per_case": 10,
                 "parameters_version": PARAMETERS_VERSION}
    for arm in ("recommended", "wrong"):
        rs = [r for r in rows if (r["is_recommended_action"] == (arm == "recommended"))]
        app = [r for r in rs if r["approved"]]
        out[arm] = {
            "rows": len(rs), "cases": len({r["case_id"] for r in rs}),
            "approved_rows": len(app), "approved_rate": round(len(app) / len(rs), 4),
            "successes": sum(1 for r in rs if r["success"]),
            "success_rate_unconditional": round(sum(1 for r in rs if r["success"]) / len(rs), 4),
            "success_rate_conditional_on_approved": round(sum(1 for r in app if r["success"]) / len(app), 4) if app else None,
            "reopened_rate": round(sum(1 for r in rs if r["reopened"]) / len(rs), 4),
            "mean_cost": round(sum(r["cost"] for r in rs) / len(rs), 4),
            "mean_satisfaction_delta": round(sum(r["satisfaction_delta"] for r in rs) / len(rs), 4),
        }
    # 单因 vs 双因推荐动作
    for label, cond in (("single_cause", lambda r: len(r["cause_ids"]) == 1), ("dual_cause", lambda r: len(r["cause_ids"]) == 2)):
        rs = [r for r in rows if r["is_recommended_action"] and cond(r)]
        app = [r for r in rs if r["approved"]]
        out[f"recommended_{label}"] = {
            "rows": len(rs),
            "successes": sum(1 for r in rs if r["success"]),
            "success_rate_unconditional": round(sum(1 for r in rs if r["success"]) / len(rs), 4) if rs else None,
            "success_rate_conditional_on_approved": round(sum(1 for r in app if r["success"]) / len(app), 4) if app else None,
            "mean_coverage_share": round(sum(r["coverage_share"] for r in rs) / len(rs), 4) if rs else None,
            "mean_recovery_days_success": round(sum(r["recovery_days"] for r in rs if r["recovery_days"] is not None) / max(1, sum(1 for r in rs if r["recovery_days"] is not None)), 4),
        }
    # 任何 mech 的 source 覆盖数
    out["source_mechanism_case_counts"] = dict(Counter(r["mechanism_id"] for r in rows if r["is_recommended_action"])) | {}
    out["source_mechanism_case_counts"] = {k: v // 5 for k, v in out["source_mechanism_case_counts"].items()}
    # 错误动作分布
    out["wrong_action_distribution"] = dict(Counter(r["action_code"] for r in rows if not r["is_recommended_action"]))
    assert out["recommended"]["success_rate_unconditional"] > out["wrong"]["success_rate_unconditional"]
    assert out["recommended"]["success_rate_unconditional"] >= 0.6
    assert out["wrong"]["success_rate_unconditional"] <= 0.2
    return out
