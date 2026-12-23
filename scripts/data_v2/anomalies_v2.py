"""sentinelops_data_v2 case generation: metric observation recompute, GT, evidence."""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from data_v1.metrics_v1 import AVG_METRICS, METRIC_SPECS

from . import AS_OF_DATE
from .generate_core_v2 import block_window
from .inject_mechanisms import (
    InjectionContext, _attach_distractors, evidence_for_case,
)
from .mechanisms import CROSS_JUMPS, DRILL_PATHS, MECH_BY_ID

METRIC_NAME = {m["metricId"]: m["metricName"] for m in METRIC_SPECS}
AS_OF = date.fromisoformat(AS_OF_DATE)
IDX = {"region": 3, "industry": 4, "category": 5, "product": 6, "campaign": 7, "priority": 8, "assignee_id": 9}
DIRECTION = {
    "ticket_count": 1, "ticket_sla_breach_rate": 1, "ticket_satisfaction_avg": -1,
    "sales_order_count": -1, "contract_expiring_amount": 1, "active_contract_amount": -1,
    "renewal_amount": -1,
}
MIN_ABS_DEV = 0.10


class MetricIndex:
    def __init__(self, rows: list[tuple]):
        self.by: dict[str, dict[str, list[tuple]]] = defaultdict(lambda: defaultdict(list))
        for r in rows:
            self.by[r[1]][r[2]].append(r)

    @staticmethod
    def match(r: tuple, scope: dict) -> bool:
        return all(r[IDX[k]] == v for k, v in scope.items())

    def daily(self, metric: str, scope: dict, start_d: date, end_d: date) -> list[float | None]:
        out: list[float | None] = []
        if start_d > end_d:
            return out
        d = start_d
        avg = metric in AVG_METRICS
        while d <= end_d:
            vals = [float(r[10]) for r in self.by[metric].get(d.isoformat(), ()) if self.match(r, scope)]
            if avg:
                out.append(sum(vals) / len(vals) if vals else None)
            else:
                out.append(float(sum(vals)))
            d += timedelta(days=1)
        return out

    def stats(self, metric: str, scope: dict, ws: date, we: date, bs: date, be: date) -> dict:
        avg = metric in AVG_METRICS
        d_o = self.daily(metric, scope, ws, we)
        d_b = self.daily(metric, scope, bs, be)
        L = (we - ws).days + 1
        if avg:
            ov = [x for x in d_o if x is not None]
            bv = [x for x in d_b if x is not None]
            obs = sum(ov) / len(ov) if ov else 0.0
            base = sum(bv) / len(bv) if bv else 0.0
            n_obs, n_base = len(ov), len(bv)
            obs_days = ov; base_days = bv
        else:
            obs = float(sum(d_o))
            base = float(sum(d_b))
            n_obs = sum(1 for x in d_o if x and x > 0) if False else len([r for r in []])
            # count of rows for DQ/debug (sum metrics: recompute from row count via separate field not critical)
            n_obs = n_base = 0
            obs_days = d_o; base_days = d_b
        if base != 0:
            dev = (obs - base) / base
        else:
            dev = 0.0 if obs == base else (99.0 if obs > base else -99.0)
        obs_day_mean = sum(obs_days) / len(obs_days) if obs_days else 0.0
        base_day_mean = sum(base_days) / len(base_days) if base_days else 0.0
        if len(base_days) > 1:
            sd = statistics.pstdev(base_days)
        else:
            sd = 0.0
        if sd > 0:
            z = (obs_day_mean - base_day_mean) / sd
        else:
            diff = obs_day_mean - base_day_mean
            z = 0.0 if abs(diff) < 1e-12 else math.copysign(99.0, diff)
        z = max(-99.0, min(99.0, z))
        return {
            "observed_value": round(float(obs), 4), "baseline_value": round(float(base), 4),
            "deviation_ratio": round(float(dev), 4), "zscore": round(float(z), 2),
            "window_length": L, "obs_days": len(obs_days), "base_days": len(base_days),
            "obs_day_mean": round(obs_day_mean, 4), "base_day_mean": round(base_day_mean, 4),
        }


def resolve_single_scopes(main_plans: list[dict], mi: MetricIndex, ctx: InjectionContext) -> list[str]:
    """single_scope 机制只在 plan 预先指定的 cell 内注入；若该 cell 的 region 切片被邻近注入的
    自然波动盖过，则改选同一 cell 的 industry 切片（两者都在注入前由 cell 确定，不换 cell）。
    该步骤不做标签推断，只挑选满足预期方向且 |dev|≥0.10 的单维观测切片。"""
    changed = []
    for p in main_plans:
        if p.get("scope_style") != "single_scope":
            continue
        ws, we, bs, be = block_window(p["block"])
        ws, we, bs, be = ws.date(), we.date(), bs.date(), be.date()
        cur = mi.stats(p["metric_id"], p["scope"], ws, we, bs, be)
        d = DIRECTION[p["metric_id"]]
        ok = (cur["deviation_ratio"] * d > 0) and abs(cur["deviation_ratio"]) >= MIN_ABS_DEV
        if ok:
            continue
        alt = {"industry": p["cell"][1]} if "region" in p["scope"] else {"region": p["cell"][0]}
        alt_s = mi.stats(p["metric_id"], alt, ws, we, bs, be)
        ok2 = (alt_s["deviation_ratio"] * d > 0) and abs(alt_s["deviation_ratio"]) >= MIN_ABS_DEV
        if not ok2:
            raise AssertionError(f"single_scope neither region nor industry valid: {p['case_id']} {p['mechanism_id']} "
                                 f"cur={cur['deviation_ratio']} alt={alt_s['deviation_ratio']} metric={p['metric_id']}")
        p["original_scope"] = dict(p["scope"])
        p["scope"] = alt
        p["scope_dim"] = "industry" if "industry" in alt else "region"
        _attach_distractors(ctx, p)  # distractor 必须在新 scope 内
        changed.append(p["case_id"])
    return changed


def _window_dates(p: dict) -> tuple[date, date, date, date]:
    """main/ambig/no-cause: block window 与上一等长 block；false-premise: plan 里显式 window 与往前 L 天。"""
    if p.get("robust_kind") == "FALSE_PREMISE" and p.get("window_start"):
        ws = datetime.strptime(p["window_start"], "%Y-%m-%d %H:%M:%S").date()
        we = datetime.strptime(p["window_end"], "%Y-%m-%d %H:%M:%S").date()
        L = (we - ws).days + 1
        bs = ws - timedelta(days=L)
        be = ws - timedelta(days=1)
        return ws, we, bs, be
    ws, we, bs, be = block_window(int(p["block"]))
    return ws.date(), we.date(), bs.date(), be.date()


def _fmt_win(d: date) -> tuple[str, str]:
    return d.strftime("%Y-%m-%d 00:00:00"), d.strftime("%Y-%m-%d 23:59:59")


def _scope_label(scope: dict) -> str:
    order = ["region", "industry", "category", "priority", "product", "campaign", "assignee_id"]
    parts = [f"{k}={scope[k]}" for k in order if k in scope]
    return "、".join(parts) if parts else "全平台"


def symptom_text(p: dict, st: dict, ws: date, we: date) -> str:
    """中性症状文本：只含 scope / 指标 / 窗口 / 观测数值，无任何机制/族/根因/建议词。"""
    return (
        f"{_scope_label(p['scope'])} 的 {METRIC_NAME[p['metric_id']]} 在 {ws.isoformat()} 至 {we.isoformat()} "
        f"观测值 {st['observed_value']:.4f}，基线 {st['baseline_value']:.4f}，"
        f"相对偏离 {st['deviation_ratio']:+.4f}，z 分 {st['zscore']:.2f}。"
    )


def _causes_ground_truth(causes: list[dict]) -> list[dict]:
    out = []
    for c in sorted(causes, key=lambda x: -float(x["share"])):
        m = MECH_BY_ID[c["mechanism_id"]]
        out.append({"mechanism_id": c["mechanism_id"], "family": m["family"],
                    "label": c["mechanism_id"], "share": round(float(c["share"]), 2)})
    return out


def _event_core(p: dict, st: dict, ws: date, we: date) -> dict:
    det_base = min(we + timedelta(days=1), AS_OF) if we <= AS_OF else we + timedelta(days=1)
    return {
        "case_id": p["case_id"],
        "detected_at": datetime.combine(det_base, datetime.min.time()).replace(hour=8).strftime("%Y-%m-%d %H:%M:%S"),
        "window_start": _fmt_win(ws)[0], "window_end": _fmt_win(we)[1],
        "metric_id": p["metric_id"], "metric_name": METRIC_NAME[p["metric_id"]],
        "scope": dict(p["scope"]),
        "observed_value": st["observed_value"], "baseline_value": st["baseline_value"],
        "deviation_ratio": st["deviation_ratio"], "zscore": st["zscore"],
        "symptom_text": symptom_text(p, st, ws, we),
    }


def build_events(main_plans: list[dict], robust_plans: list[dict], metric_rows: list[tuple],
                 ctx: InjectionContext | None = None) -> tuple[list[dict], list[dict], dict]:
    """返回 (full_events_with_ground_truth, runtime_events_without_gt, stats_summary)。"""
    mi = MetricIndex(metric_rows)
    scope_changes = resolve_single_scopes(main_plans, mi, ctx) if ctx is not None else []
    full_events: list[dict] = []

    for p in main_plans:
        ws, we, bs, be = _window_dates(p)
        st = mi.stats(p["metric_id"], p["scope"], ws, we, bs, be)
        d = DIRECTION[p["metric_id"]]
        if not (st["deviation_ratio"] * d > 0 and abs(st["deviation_ratio"]) >= MIN_ABS_DEV):
            raise AssertionError(f"main case not anomalous after injection: {p['case_id']} {p['mechanism_id']} "
                                 f"metric={p['metric_id']} obs={st['observed_value']} base={st['baseline_value']} dev={st['deviation_ratio']}")
        primary = p["primary_mechanism_id"]
        m = MECH_BY_ID[primary]
        ev = evidence_for_case(p)
        gt = {
            "schema_version": 2,
            "case_id": p["case_id"],
            "root_cause_family": m["family"],
            "root_cause_label": primary,
            "root_cause_text": m["root_cause_text"],
            "mechanism_id": primary,
            "primary_mechanism_id": primary,
            "causes": _causes_ground_truth(p["causes"]),
            "expected_drill_path": list(DRILL_PATHS[primary]),
            "expected_owner": m["owner"],
            "expected_sop": m["sop"],
            "expected_actions": [m["action"]],
            "expected_evidence_refs": ev["expected_evidence_refs"],
            "evidence": {
                "primary_sufficient_sets": ev["primary_sufficient_sets"],
                "secondary_sufficient_sets": ev["secondary_sufficient_sets"],
                "support_refs": ev["support_refs"],
                "distractor_refs": ev["distractor_refs"],
            },
            "cross_subtree_jump": dict(CROSS_JUMPS[primary]),
            "variant_axis": p["variant_axis"],
            "variant_value": p["variant_value"],
            "difficulty_tier": p["difficulty_tier"],
            "split": p["split"],
            "leakage_group": primary,
            "template_id": p["template_id"],
            "expected_behavior": "ATTRIBUTE",
        }
        event = _event_core(p, st, ws, we)
        event["ground_truth"] = gt
        event["leakage_group"] = primary
        full_events.append(event)

    for p in robust_plans:
        kind = p["robust_kind"]
        ws, we, bs, be = _window_dates(p)
        st = mi.stats(p["metric_id"], p["scope"], ws, we, bs, be)
        if kind == "AMBIGUOUS":
            ev = evidence_for_case(p)
            # 等权两因：无 primary；causes 仍按 share 降序（0.5/0.5）
            gt = {
                "schema_version": 2,
                "case_id": p["case_id"],
                "root_cause_family": None,
                "root_cause_label": None,
                "root_cause_text": None,
                "mechanism_id": None,
                "primary_mechanism_id": None,
                "causes": _causes_ground_truth(p["causes"]),
                "expected_drill_path": [],
                "expected_owner": None,
                "expected_sop": None,
                "expected_actions": [],
                "expected_evidence_refs": ev["expected_evidence_refs"],
                "evidence": {
                    "primary_sufficient_sets": ev["primary_sufficient_sets"],
                    "secondary_sufficient_sets": ev["secondary_sufficient_sets"],
                    "support_refs": ev["support_refs"],
                    "distractor_refs": ev["distractor_refs"],
                    "ambiguous_sufficient_sets": ev.get("ambiguous_sufficient_sets", []),
                },
                "cross_subtree_jump": {},
                "variant_axis": p["variant_axis"],
                "variant_value": p["variant_value"],
                "difficulty_tier": p["difficulty_tier"],
                "split": p["split"],
                "leakage_group": "ROBUST_AMBIGUOUS",
                "template_id": p["template_id"],
                "expected_behavior": "CLARIFY",
            }
        elif kind == "NO_CAUSE":
            gt = {
                "schema_version": 2, "case_id": p["case_id"],
                "root_cause_family": None, "root_cause_label": None, "root_cause_text": None,
                "mechanism_id": None, "primary_mechanism_id": None, "causes": [],
                "expected_drill_path": [], "expected_owner": None, "expected_sop": None,
                "expected_actions": [], "expected_evidence_refs": [],
                "evidence": {"primary_sufficient_sets": [], "secondary_sufficient_sets": [],
                             "support_refs": [], "distractor_refs": []},
                "cross_subtree_jump": {}, "variant_axis": p["variant_axis"],
                "variant_value": p["variant_value"], "difficulty_tier": p["difficulty_tier"],
                "split": p["split"], "leakage_group": "ROBUST_NO_CAUSE",
                "template_id": p["template_id"], "expected_behavior": "ABSTAIN",
                "note": "NO_CAUSE：该 window/cell 没有注入机制，只有自然噪声；无主机制、无充分集。",
            }
        elif kind == "FALSE_PREMISE":
            gt = {
                "schema_version": 2, "case_id": p["case_id"],
                "root_cause_family": None, "root_cause_label": None, "root_cause_text": None,
                "mechanism_id": None, "primary_mechanism_id": None, "causes": [],
                "expected_drill_path": [], "expected_owner": None, "expected_sop": None,
                "expected_actions": [], "expected_evidence_refs": [],
                "evidence": {"primary_sufficient_sets": [], "secondary_sufficient_sets": [],
                             "support_refs": [], "distractor_refs": []},
                "cross_subtree_jump": {}, "variant_axis": p["variant_axis"],
                "variant_value": p["variant_value"], "difficulty_tier": p["difficulty_tier"],
                "split": p["split"], "leakage_group": "ROBUST_FALSE_PREMISE",
                "template_id": p["template_id"], "expected_behavior": "FLAG_PREMISE",
                "premise_error": dict(p.get("premise_error", {})),
            }
        else:
            raise ValueError(kind)
        event = _event_core(p, st, ws, we)
        event["ground_truth"] = gt
        event["leakage_group"] = gt["leakage_group"]
        full_events.append(event)

    # 统计摘要
    from collections import Counter
    summary = {
        "total": len(full_events),
        "main": len(main_plans), "robust": len(robust_plans),
        "split_counts": dict(Counter(e["ground_truth"].get("split") for e in full_events)),
        "mechanism_counts": dict(Counter(e["mechanism_id"] for e in main_plans)),
        "single_cause": sum(1 for e in full_events[:240] if len(e["ground_truth"]["causes"]) == 1),
        "dual_cause": sum(1 for e in full_events[:240] if len(e["ground_truth"]["causes"]) == 2),
        "robust_kinds": dict(Counter(e["ground_truth"]["expected_behavior"] for e in full_events[240:])),
        "single_scope_resolved_alt": scope_changes,
    }
    runtime = [{k: v for k, v in e.items() if k not in ("ground_truth", "leakage_group")} for e in full_events]
    return full_events, runtime, summary


def build_agent_runtime_anomaly_rows(full_events: list[dict]) -> list[dict]:
    rows = []
    for e in full_events:
        rows.append({
            "case_id": e["case_id"], "enterprise_id": 0,
            "detected_at": e["detected_at"], "window_start": e["window_start"], "window_end": e["window_end"],
            "metric_id": e["metric_id"], "metric_name": e["metric_name"],
            "scope_json": json.dumps(e["scope"], ensure_ascii=False, separators=(",", ":")),
            "observed_value": e["observed_value"], "baseline_value": e["baseline_value"],
            "deviation_ratio": e["deviation_ratio"], "zscore": e["zscore"],
            "symptom_text": e["symptom_text"],
        })
    return rows
