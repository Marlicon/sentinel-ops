"""sentinelops_data_v1 异常案例（≥45）：在冻结的 agent_metric_daily 事实观测上做统计扫描并标注。

不复用旧快照的 CASE-001..045 与旧 ground truth；case_id 使用新的 CASE-101..CASE-150。
observed_value / baseline_value 定义为：同一 scope、同一指标声明聚合（SUM 或 AVG）在
观察窗口 L 天与前一个等长 L 天窗口上的值（均可用 agent_metric_daily 按同口径 SQL 复算）。
zscore 为按日聚合值相对前 28 天基线的标准差显著度（上限截断 99）。

5 个根因族各 10 个 = 50 个案例；scope 只使用基线中真实存在的枚举值。
"""

from __future__ import annotations

import json
import math
import random
import statistics
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Any

from . import AS_OF_DATE, RANDOM_SEED, WINDOW_START
from .metrics_v1 import AVG_METRICS, METRIC_SPECS

START = date.fromisoformat(WINDOW_START)
AS_OF = date.fromisoformat(AS_OF_DATE)
N_DAYS = (AS_OF - START).days + 1
CI = {"region": 3, "industry": 4, "category": 5, "product": 6, "campaign": 7, "priority": 8, "assignee_id": 9}
METRIC_NAME = {m["metricId"]: m["metricName"] for m in METRIC_SPECS}

# ----- 根因族定义（标签/路径/SOP 沿用业务域定义；文本按 v1 指标口径调整） -----
FAMILIES: dict[str, dict[str, Any]] = {
    "FIRMWARE_ONBOARDING": {
        "metric_pool": ["ticket_count"],
        "label": "FIRMWARE_RELEASE_WITH_ONBOARDING_WAVE",
        "text": "固件版本发布叠加新客户集中上线，设备类工单在窗口内集中激增",
        "path": ["ticket.category", "product", "campaign", "service_ticket.description"],
        "owner": "service-ops", "sop": "SOP-FIRMWARE-ROLLBACK",
        "jump": {"from": "ticket", "to": "order", "trigger": "工单量激增切片指向 IOT/设备产品", "evidence": "service_ticket.description"},
        "axes": ["dimension_mask", "companion_noise", "propagation_depth", "window_overlap", "precedent_availability"],
    },
    "SLA_BREACH": {
        "metric_pool": ["ticket_sla_breach_rate"],
        "label": "ASSIGNEE_CAPACITY_OVERFLOW",
        "text": "客服人力分配失衡或高优先级工单聚集，导致 SLA 超期率在窗口内显著抬升",
        "path": ["ticket.priority", "ticket.assignee_id", "service_ticket.sla_deadline"],
        "owner": "service-ops", "sop": "SOP-SLA-REASSIGN",
        "jump": {"from": "ticket", "to": "user_account", "trigger": "高优先级工单聚集", "evidence": "service_ticket.assignee_id"},
        "axes": ["dimension_mask", "companion_noise", "propagation_depth", "window_overlap", "precedent_availability"],
    },
    "SATISFACTION_DROP": {
        "metric_pool": ["ticket_satisfaction_avg"],
        "label": "RESOLUTION_QUALITY_DECLINE",
        "text": "重复报障与一次解决率下降，导致已关闭工单的满意度均分在窗口内走低",
        "path": ["ticket.category", "ticket_satisfaction", "contract"],
        "owner": "service-ops", "sop": "SOP-SATISFACTION-RECOVERY",
        "jump": {"from": "ticket", "to": "satisfaction", "trigger": "低分评价集中出现", "evidence": "ticket_satisfaction.comment"},
        "axes": ["dimension_mask", "companion_noise", "propagation_depth", "window_overlap", "precedent_availability"],
    },
    "CAMPAIGN_EXPIRY": {
        "metric_pool": ["sales_order_count", "sales_amount_by_product"],
        "label": "CAMPAIGN_END_WITHOUT_RENEWAL",
        "text": "促销活动到期未续接，线索转化断档，导致区域/行业/产品的订单量或金额在窗口内下滑",
        "path": ["order", "campaign", "lead", "contract"],
        "owner": "sales-ops", "sop": "SOP-CAMPAIGN-HANDOFF",
        "jump": {"from": "order", "to": "campaign", "trigger": "订单下滑窗口落在活动空档期", "evidence": "marketing_campaign.end_at"},
        "axes": ["dimension_mask", "companion_noise", "propagation_depth", "window_overlap", "precedent_availability"],
    },
    "CONTRACT_RISK": {
        "metric_pool": ["contract_expiring_amount", "active_contract_amount"],
        "label": "CONTRACT_EXPIRY_WAVE",
        "text": "合同在未来 30 天内集中到期（或有效合同金额存量在到期窗口后下降），续约动作尚未启动",
        "path": ["contract", "order", "campaign", "renewal"],
        "owner": "contract-ops", "sop": "SOP-CONTRACT-RENEWAL",
        "jump": {"from": "contract", "to": "order", "trigger": "合同集中到期", "evidence": "service_contract.end_date"},
        "axes": ["dimension_mask", "companion_noise", "propagation_depth", "window_overlap", "precedent_availability"],
    },
}

# 候选扫描宇宙：每个 source = (metric, dimsets, lengths, direction, min_rows_w, min_sample_b, max_z)
_SOURCES: list[dict[str, Any]] = [
    {"family": "FIRMWARE_ONBOARDING", "metric": "ticket_count",
     "dimsets": [("region",), ("region", "category"), ("region", "priority"), ("category",)],
     "lengths": [5, 7, 10], "direction": 1, "min_rows_w": 4, "min_rows_b": 4, "min_sample": 0},
    {"family": "SLA_BREACH", "metric": "ticket_sla_breach_rate",
     "dimsets": [("region",), ("region", "priority"), ("region", "category"), ("category",)],
     "lengths": [14, 21, 28], "direction": 1, "min_rows_w": 0, "min_rows_b": 0, "min_sample": 8},
    {"family": "SATISFACTION_DROP", "metric": "ticket_satisfaction_avg",
     "dimsets": [("region",), ("region", "category"), ("category",)],
     "lengths": [30, 45, 60], "direction": -1, "min_rows_w": 0, "min_rows_b": 0, "min_sample": 8},
    {"family": "CAMPAIGN_EXPIRY", "metric": "sales_order_count",
     "dimsets": [("region",), ("industry",), ("region", "industry"), ("product",)],
     "lengths": [14, 21, 28], "direction": -1, "min_rows_w": 3, "min_rows_b": 3, "min_sample": 0},
    {"family": "CAMPAIGN_EXPIRY", "metric": "sales_amount_by_product",
     "dimsets": [("region",), ("industry",), ("region", "industry"), ("product",)],
     "lengths": [14, 21, 28], "direction": -1, "min_rows_w": 3, "min_rows_b": 3, "min_sample": 0},
    {"family": "CONTRACT_RISK", "metric": "contract_expiring_amount",
     "dimsets": [("region",), ("industry",), ("region", "industry")],
     "lengths": [7, 14, 21], "direction": 1, "min_rows_w": 3, "min_rows_b": 3, "min_sample": 0},
    {"family": "CONTRACT_RISK", "metric": "active_contract_amount",
     "dimsets": [("region",), ("industry",), ("region", "industry")],
     "lengths": [7, 14, 21], "direction": -1, "min_rows_w": 3, "min_rows_b": 3, "min_sample": 0},
]


def _daily_series(rows: list[tuple], metric: str, dims: tuple[str, ...]) -> dict[tuple, list[float | None]]:
    is_avg = metric in AVG_METRICS
    buckets: dict[tuple, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        if r[1] != metric:
            continue
        scope = tuple(r[CI[d]] for d in dims)
        if any(x is None for x in scope):
            continue
        day = (date.fromisoformat(r[2]) - START).days
        buckets[scope][day].append(float(r[10]))
    out: dict[tuple, list[float | None]] = {}
    for scope, byday in buckets.items():
        arr: list[float | None] = []
        for d in range(N_DAYS):
            vals = byday.get(d)
            if vals:
                arr.append(sum(vals) / len(vals) if is_avg else sum(vals))
            else:
                arr.append(None if is_avg else 0.0)
        out[scope] = arr
    return out


def _prefix(values: list[float | None]) -> list[float]:
    out = [0.0]
    for v in values:
        out.append(out[-1] + (v or 0.0))
    return out


def _avg_prefix_sums(rows: list[tuple], metric: str, dims: tuple[str, ...]) -> dict[tuple, tuple[list[float], list[int]]]:
    """按日 sum/count 前缀，用于 AVG 指标的窗口加权均值（与 SQL AVG(value) 一致）。"""
    buckets: dict[tuple, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        if r[1] != metric:
            continue
        scope = tuple(r[CI[d]] for d in dims)
        if any(x is None for x in scope):
            continue
        day = (date.fromisoformat(r[2]) - START).days
        buckets[scope][day].append(float(r[10]))
    out: dict[tuple, tuple[list[float], list[int]]] = {}
    for scope, byday in buckets.items():
        ps = [0.0]
        pc = [0]
        for d in range(N_DAYS):
            vals = byday.get(d, [])
            ps.append(ps[-1] + sum(vals))
            pc.append(pc[-1] + len(vals))
        out[scope] = (ps, pc)
    return out


def _candidates_for_source(rows: list[tuple], source: dict[str, Any]) -> list[dict[str, Any]]:
    metric = source["metric"]
    is_avg = metric in AVG_METRICS
    out: list[dict[str, Any]] = []
    for dims in source["dimsets"]:
        series = _daily_series(rows, metric, dims)
        if is_avg:
            agg = _avg_prefix_sums(rows, metric, dims)
        for scope, arr in series.items():
            ps = _prefix(arr) if not is_avg else agg[scope][0]
            pc = None if not is_avg else agg[scope][1]
            arr_avg = arr
            for L in source["lengths"]:
                for e in range(28 + L, N_DAYS):
                    w0 = e - L + 1
                    b0 = w0 - L
                    b1 = w0 - 1
                    sum_w = ps[e + 1] - ps[w0]
                    sum_b = ps[w0] - ps[b0]
                    if is_avg:
                        n_w = pc[e + 1] - pc[w0]
                        n_b = pc[w0] - pc[b0]
                        if n_w < source["min_sample"] or n_b < source["min_sample"]:
                            continue
                        obs = sum_w / n_w
                        base = sum_b / n_b
                        n_obs = n_w
                        n_bas = n_b
                    else:
                        n_w = sum(1 for x in arr[w0:e + 1] if x is not None)
                        n_b = sum(1 for x in arr[b0:e + 1] if x is not None)
                        if n_w < source["min_rows_w"] or n_b < source["min_rows_b"]:
                            continue
                        # min_rows_w 对有零值的 SUM 指标用窗口总行数（ticket_count 的 arr 每日非零天数，不等于行数）
                        obs = sum_w
                        base = sum_b
                        n_obs = n_w
                        n_bas = n_b
                    if base <= 0:
                        continue
                    # 计数/金额类为 0 的窗口没有可引用证据，不作为异常案例（避免只有基线无观察）。
                    if obs <= 0:
                        continue
                    dev = (obs - base) / base
                    if source["direction"] > 0 and dev <= 0:
                        continue
                    if source["direction"] < 0 and dev >= 0:
                        continue
                    # 窗口/基线的按日聚合（AVG 指标忽略无观测日；SUM 指标含 0）
                    wv = [x for x in arr_avg[w0:e + 1] if x is not None]
                    bv = [x for x in arr_avg[max(0, w0 - 28):w0] if x is not None]
                    if not wv or len(bv) < 5:
                        continue
                    obs_day = sum(wv) / len(wv)
                    base_day = sum(bv) / len(bv)
                    sd = statistics.pstdev(bv) if len(bv) > 1 else 0.0
                    if sd > 0:
                        z = (obs_day - base_day) / sd
                    else:
                        z = 0.0 if abs(obs_day - base_day) < 1e-9 else math.copysign(99.0, obs_day - base_day)
                    if z * source["direction"] <= 0:
                        continue
                    z = max(-99.0, min(99.0, z))
                    w_start_date = START + timedelta(days=w0)
                    w_end_date = START + timedelta(days=e)
                    out.append({
                        "family": source["family"], "metric": metric,
                        "scope": dict(zip(dims, scope)), "length": L,
                        "start_idx": w0, "end_idx": e,
                        "window_start": w_start_date.isoformat(), "window_end": w_end_date.isoformat(),
                        "observed": round(obs, 4), "baseline": round(base, 4),
                        "deviation_ratio": round(dev, 4), "zscore": round(z, 2),
                        "sample_n": int(n_w), "baseline_n": int(n_b),
                        "obs_day": obs_day, "base_day": base_day,
                    })
    return out


def _scope_key(c: dict[str, Any]) -> tuple:
    return (c["metric"], tuple(sorted(c["scope"].items())))


def select_candidates(rows: list[tuple], per_family: int = 10,
                      core: dict[str, list[dict]] | None = None) -> dict[str, list[dict[str, Any]]]:
    by_family: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for source in _SOURCES:
        by_family[source["family"]].extend(_candidates_for_source(rows, source))
    selected: dict[str, list[dict[str, Any]]] = {}
    for family, cands in by_family.items():
        # 强信号优先：先按 |z|，再按 |deviation|；同 scope 至多 2 条且窗口不重叠。
        cands.sort(key=lambda c: (abs(c["zscore"]), abs(c["deviation_ratio"])), reverse=True)
        chosen: list[dict[str, Any]] = []
        scope_count: dict[tuple, int] = defaultdict(int)
        for c in cands:
            key = _scope_key(c)
            if scope_count[key] >= 2:
                continue
            w0, w1 = c["start_idx"], c["end_idx"]
            overlap = False
            for other in chosen:
                if _scope_key(other) == key and not (w1 < other["start_idx"] - 1 or w0 > other["end_idx"] + 1):
                    overlap = True
                    break
            if overlap:
                continue
            if core is not None and not _evidence_refs(
                    family, c["metric"], c["scope"], c["window_start"], c["window_end"], core):
                continue
            # 同一窗口里不同 scope 可以并存；但同一 scope 同一日期只留一条。
            chosen.append(c)
            scope_count[key] += 1
            if len(chosen) >= per_family:
                break
        if len(chosen) < per_family:
            raise AssertionError(f"family {family} only selected {len(chosen)} candidates (<{per_family})")
        selected[family] = chosen
    return selected


# ---------------------------------------------------------------------------
# 证据引用
# ---------------------------------------------------------------------------

def _enterprise_match(core: dict[str, list[dict]], scope: dict[str, str]) -> set[int]:
    out = set()
    for c in core["enterprise_customer"]:
        if "region" in scope and c["region"] != scope["region"]:
            continue
        if "industry" in scope and c["industry"] != scope["industry"]:
            continue
        out.add(c["id"])
    return out


def _evidence_refs(family: str, metric: str, scope: dict[str, str], window_start: str,
                   window_end: str, core: dict[str, list[dict]]) -> list[str]:
    eids = _enterprise_match(core, scope)
    orders = core["sales_order"]
    contracts = core["service_contract"]
    tickets = core["service_ticket"]
    sats = core["ticket_satisfaction"]
    products = {p["id"]: p for p in core["product_package"]}
    contract_by_id = {c["id"]: c for c in contracts}
    order_by_id = {o["id"]: o for o in orders}
    ticket_by_id = {t["id"]: t for t in tickets}

    def product_code_of_ticket(ticket: dict) -> str | None:
        cid = ticket.get("contract_id")
        if cid is None:
            return None
        con = contract_by_id[cid]
        order = order_by_id[con["order_id"]]
        return products[order["product_id"]]["product_code"]

    if family in ("FIRMWARE_ONBOARDING", "SLA_BREACH"):
        cand = []
        for t in tickets:
            if t["enterprise_id"] not in eids:
                continue
            if "category" in scope and t["category"] != scope["category"]:
                continue
            if "priority" in scope and t["priority"] != scope["priority"]:
                continue
            if "product" in scope and product_code_of_ticket(t) != scope["product"]:
                continue
            if family == "SLA_BREACH":
                if t["status"] not in ("RESOLVED", "CLOSED") or not t["resolved_at"]:
                    continue
                if not (window_start <= t["resolved_at"][:10] <= window_end):
                    continue
                if t["resolved_at"] <= t["sla_deadline"]:
                    continue
                cand.append((t["resolved_at"], t))
            else:
                if not (window_start <= t["created_at"][:10] <= window_end):
                    continue
                cand.append((t["created_at"], t))
        cand.sort(key=lambda x: x[0], reverse=(family == "FIRMWARE_ONBOARDING"))
        # For FIRMWARE show most recent; SLA use breach order by resolved_at desc
        refs = [f"service_ticket#{t['ticket_no']}" for _, t in cand[:4]]
        return refs
    if family == "SATISFACTION_DROP":
        cand = []
        for s in sats:
            t = ticket_by_id[s["ticket_id"]]
            if t["enterprise_id"] not in eids:
                continue
            if "category" in scope and t["category"] != scope["category"]:
                continue
            if "priority" in scope and t["priority"] != scope["priority"]:
                continue
            if "product" in scope and product_code_of_ticket(t) != scope["product"]:
                continue
            if not (window_start <= s["created_at"][:10] <= window_end):
                continue
            cand.append((s["score"], s["created_at"], t))
        cand.sort(key=lambda x: (x[0], x[1]))
        return [f"ticket_satisfaction#{t['ticket_no']}" for _, _, t in cand[:4]]
    if family == "CAMPAIGN_EXPIRY":
        cand = []
        for o in orders:
            if o["enterprise_id"] not in eids:
                continue
            if "product" in scope and products[o["product_id"]]["product_code"] != scope["product"]:
                continue
            if not (window_start <= o["ordered_at"][:10] <= window_end):
                continue
            cand.append((o["total_amount"], o["ordered_at"], o))
        cand.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [f"sales_order#{o['order_no']}" for _, _, o in cand[:4]]
    if family == "CONTRACT_RISK":
        refs: list[str] = []
        if metric == "contract_expiring_amount":
            # 到期日落在窗口结束后的 30 天内（该日到期金额的构成合同）
            w_end = date.fromisoformat(window_end)
            for c in sorted(contracts, key=lambda c: c["amount"], reverse=True):
                if c["enterprise_id"] not in eids or c["status"] == "TERMINATED":
                    continue
                ed = date.fromisoformat(c["end_date"])
                if c["start_date"] <= window_end and 0 < (ed - w_end).days <= 30:
                    refs.append(f"service_contract#{c['contract_no']}")
                if len(refs) >= 4:
                    break
            if not refs:
                for c in sorted(contracts, key=lambda c: c["amount"], reverse=True):
                    if c["enterprise_id"] in eids and c["start_date"] <= window_end <= c["end_date"]:
                        refs.append(f"service_contract#{c['contract_no']}")
                    if len(refs) >= 4:
                        break
        else:
            # 有效合同金额下降：取窗口内到期（end_date 在窗口前 30 天到窗口末）的合同
            w0 = date.fromisoformat(window_start)
            w1 = date.fromisoformat(window_end)
            for c in sorted(contracts, key=lambda c: c["amount"], reverse=True):
                if c["enterprise_id"] not in eids:
                    continue
                ed = date.fromisoformat(c["end_date"])
                if c["start_date"] <= window_end and (w0 - timedelta(days=7)) <= ed <= w1:
                    refs.append(f"service_contract#{c['contract_no']}")
                if len(refs) >= 4:
                    break
        return refs
    return []


def _scope_label(scope: dict[str, str]) -> str:
    parts = []
    for key in ("region", "industry", "category", "priority", "product"):
        if key in scope:
            parts.append(str(scope[key]))
    return " / ".join(parts) if parts else "全平台"


def _symptom_text(family: str, metric: str, scope: dict[str, str], c: dict[str, Any]) -> str:
    label = _scope_label(scope)
    if family == "FIRMWARE_ONBOARDING":
        return f"{label} 工单创建量在 {c['window_start']}~{c['window_end']} 共 {int(round(c['observed']))} 张，约为前一个等长窗口的 {c['observed'] / c['baseline']:.1f} 倍。"
    if family == "SLA_BREACH":
        return f"{label} SLA 超期率在 {c['window_start']}~{c['window_end']} 升至 {c['observed']:.2%}，基线窗口 {c['baseline']:.2%}。"
    if family == "SATISFACTION_DROP":
        return f"{label} 工单满意度均分在 {c['window_start']}~{c['window_end']} 降至 {c['observed']:.2f}，基线窗口 {c['baseline']:.2f}。"
    if family == "CAMPAIGN_EXPIRY":
        what = "订单金额" if metric == "sales_amount_by_product" else "订单量"
        return f"{label} {what}在 {c['window_start']}~{c['window_end']} 较基线下降 {abs(c['deviation_ratio']):.0%}，需排查活动到期与续接情况。"
    if family == "CONTRACT_RISK":
        if metric == "contract_expiring_amount":
            return f"{label} 未来 30 天内到期合同金额在 {c['window_start']}~{c['window_end']} 抬升至基线 {c['observed'] / c['baseline']:.1f} 倍，合同集中到期。"
        return f"{label} 有效合同金额在 {c['window_start']}~{c['window_end']} 较基线下降 {abs(c['deviation_ratio']):.0%}，需排查到期未续约。"
    return f"{label} {METRIC_NAME.get(metric, metric)} 异常：观察值 {c['observed']}，基线 {c['baseline']}。"


def build_anomalies(rows: list[tuple], core: dict[str, list[dict]], per_family: int = 10) -> dict[str, Any]:
    selected = select_candidates(rows, per_family=per_family, core=core)
    # 先确定案例顺序，再打乱 case_id 分配，确保编号不编码根因族。
    ordered: list[tuple[str, dict[str, Any]]] = []
    for family in FAMILIES:
        for c in selected[family]:
            ordered.append((family, c))
    n = len(ordered)
    if n < 45:
        raise AssertionError(f"anomalies count {n} < 45")
    ids = [f"CASE-{i:03d}" for i in range(101, 101 + n)]
    random.Random(f"{RANDOM_SEED}:case-ids").shuffle(ids)

    events: list[dict[str, Any]] = []
    for i, ((family, c), case_id) in enumerate(zip(ordered, ids)):
        spec = FAMILIES[family]
        w_end = date.fromisoformat(c["window_end"])
        detected = w_end + timedelta(days=1)
        if detected > AS_OF:
            detected = AS_OF
        detected_at = datetime.combine(detected, time(8, 0, 0)).strftime("%Y-%m-%d %H:%M:%S")
        window_start_dt = datetime.combine(date.fromisoformat(c["window_start"]), time(0, 0, 0)).strftime("%Y-%m-%d %H:%M:%S")
        window_end_dt = datetime.combine(w_end, time(23, 59, 59)).strftime("%Y-%m-%d %H:%M:%S")
        refs = _evidence_refs(family, c["metric"], c["scope"], c["window_start"], c["window_end"], core)
        if not refs:
            raise AssertionError(f"no evidence refs for selected anomaly {family} {c}")
        axis = spec["axes"][i % len(spec["axes"])]
        tier = ["medium", "easy", "hard"][i % 3]
        gt = {
            "case_id": case_id,
            "root_cause_family": family,
            "root_cause_label": spec["label"],
            "root_cause_text": spec["text"],
            "expected_drill_path": spec["path"],
            "expected_owner": spec["owner"],
            "expected_sop": spec["sop"],
            "expected_evidence_refs": refs,
            "cross_subtree_jump": spec["jump"],
            "variant_axis": axis,
            "variant_value": f"V1:{axis}:{'single_scope' if len(c['scope']) == 1 else 'compound_scope'}",
            "difficulty_tier": tier,
        }
        ev = {
            "case_id": case_id,
            "detected_at": detected_at,
            "window_start": window_start_dt,
            "window_end": window_end_dt,
            "metric_id": c["metric"],
            "metric_name": METRIC_NAME[c["metric"]],
            "scope": c["scope"],
            "observed_value": c["observed"],
            "baseline_value": c["baseline"],
            "deviation_ratio": c["deviation_ratio"],
            "zscore": c["zscore"],
            "symptom_text": _symptom_text(family, c["metric"], c["scope"], c),
            "ground_truth": gt,
            "leakage_group": family,
            "_debug": {"length_days": c["length"], "sample_n": c["sample_n"], "baseline_n": c["baseline_n"]},
        }
        events.append(ev)

    runtime = [{k: v for k, v in e.items() if k not in ("ground_truth", "leakage_group", "_debug")} for e in events]
    # agent_runtime_anomaly 表行：平台级 scope 多企业，enterprise_id=0；不落 mock 企业归属。
    table_rows = []
    for e in events:
        table_rows.append({
            "case_id": e["case_id"], "enterprise_id": 0,
            "detected_at": e["detected_at"], "window_start": e["window_start"], "window_end": e["window_end"],
            "metric_id": e["metric_id"], "metric_name": e["metric_name"],
            "scope_json": json.dumps(e["scope"], ensure_ascii=False, separators=(",", ":")),
            "observed_value": e["observed_value"], "baseline_value": e["baseline_value"],
            "deviation_ratio": e["deviation_ratio"], "zscore": e["zscore"],
            "symptom_text": e["symptom_text"],
        })
    return {"events": events, "runtime": runtime, "table_rows": table_rows,
            "family_counts": {f: len(selected[f]) for f in FAMILIES}}
