"""sentinelops_data_v2 机制注入：240 主 case（15 机制×16 block）+ 20 鲁棒性 case。

设计要点：
- case 计划在注入前确定（mechanism、双因、share、scope、block、metric），
  ground truth 由计划直接写出；绝不从注入后数据反推标签。
- 主 case block b 的 window 是 [start_b, start_b+25]（26 天），基线下块 26 天；
  15 个机制在 block b 的 cell 用 `(5*b + 2*mech_idx)%36`，同块 15 个 cell 互不相同，
  相邻 block 的 cell 集合也不相交 → 复合 scope 的基线/观测隔离。
- 双因只与**同主指标组**的机制配对（ticket_count 组 / SLA 组 / 满意度组 / 订单组 / contract 组），
  两条原因都实际注入；share 主 0.65–0.80，次 0.20–0.35，和 1。
- 主 case 每机制 16 条：单因 9 / 双因 7（按交接书 §5.1 的 split 明细 5+3 / 2+2 / 2+2 自洽取值）。
  其中单因 block {0..4,8,9,12,13}，双因 block {5..7,10,11,14,15}；
  split 按 block 固定：0..7 source, 8..11 dev, 12..15 locked。
- 所有注入记录只加/改业务事实，不写机制标签；证据 refs 指向真实业务表记录。
"""

from __future__ import annotations

import json
import math
import random
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import (
    BLOCK_DAYS, CELL_COUNT, DIFFICULTY_TIERS, INDUSTRIES, MECHANISM_IDS, REGIONS,
    ROBUST_SPLIT, SPLITS, VARIANT_AXES,
)
from .generate_core_v2 import (
    AS_OF, BLOCK_STARTS, TICKET_CATEGORIES, TICKET_PRIORITIES, WINDOW_END_DT, WINDOW_START_DATE, WINDOW_START_DT,
    add_campaign, add_contract_pair, add_lead, add_satisfaction, add_ticket,
    block_window, date_str, dt_str, money, rng_for,
)
from .mechanisms import MECH_BY_ID, MECH_INDEX, MECHANISMS, RECOMMENDED_ACTION_BY_MECH, action_catalog_json

# 双因配对仅限同主指标组（保证两个机制对同一 observed metric 都有真实贡献）
MECH_GROUPS = [
    ["FW_RELEASE_REGRESSION", "ONBOARDING_WAVE", "CARE_CALLBACK_WAVE", "PROMO_TRAFFIC_SPILLOVER"],
    ["ASSIGNEE_CAPACITY_OVERFLOW", "PRIORITY_MIX_SHIFT", "CATEGORY_PROCESS_BOTTLENECK"],
    ["RESOLUTION_QUALITY_DECLINE", "EXPECTATION_GAP_AFTER_CHANGE", "BACKLOG_WAIT_PENALTY"],
    ["CAMPAIGN_END_WITHOUT_RENEWAL", "LEAD_CHANNEL_DROUGHT"],
    ["CONTRACT_EXPIRY_WAVE", "NON_RENEWAL_AT_RISK", "CONTRACT_TERMINATION_WAVE"],
]
GROUP_OF = {m: g for g in MECH_GROUPS for m in g}

SINGLE_CAUSE_BLOCKS = list(range(0, 5)) + [8, 9, 12, 13]  # 9 blocks
DUAL_CAUSE_BLOCKS = [5, 6, 7, 10, 11, 14, 15]            # 7 blocks
SOURCE_BLOCKS = set(range(0, 8))
DEV_BLOCKS = set(range(8, 12))
LOCKED_BLOCKS = set(range(12, 16))
SHARE_BY_DUAL_ORDER = [0.70, 0.65, 0.75, 0.80, 0.70, 0.65, 0.75]
SINGLE_SCOPE_BLOCKS = [0, 1, 2, 3, 4, 8, 9, 12, 13]      # 从单因 block 中轮转选 4 个

# 合同族实际事件主指标（单因 block 的计划；双因按 partner 交集另算）
CONTRACT_SINGLE_METRIC = {
    "CONTRACT_EXPIRY_WAVE": {0: "contract_expiring_amount", 1: "contract_expiring_amount",
                             2: "contract_expiring_amount", 3: "active_contract_amount",
                             4: "active_contract_amount", 8: "contract_expiring_amount",
                             9: "active_contract_amount", 12: "contract_expiring_amount",
                             13: "active_contract_amount"},
    "NON_RENEWAL_AT_RISK": {0: "renewal_amount", 1: "renewal_amount", 2: "active_contract_amount",
                            3: "active_contract_amount", 4: "contract_expiring_amount",
                            8: "renewal_amount", 9: "active_contract_amount",
                            12: "renewal_amount", 13: "contract_expiring_amount"},
    "CONTRACT_TERMINATION_WAVE": {0: "active_contract_amount", 1: "active_contract_amount",
                                  2: "renewal_amount", 3: "renewal_amount", 4: "active_contract_amount",
                                  8: "active_contract_amount", 9: "renewal_amount",
                                  12: "active_contract_amount", 13: "renewal_amount"},
}
CONTRACT_DUAL_PAIR_METRIC = {
    frozenset(["CONTRACT_EXPIRY_WAVE", "NON_RENEWAL_AT_RISK"]): "contract_expiring_amount",
    frozenset(["CONTRACT_EXPIRY_WAVE", "CONTRACT_TERMINATION_WAVE"]): "active_contract_amount",
    frozenset(["NON_RENEWAL_AT_RISK", "CONTRACT_TERMINATION_WAVE"]): "renewal_amount",
}

CELLS = [(r, i) for r in REGIONS for i in INDUSTRIES]


def cell_for(block: int, mech_idx: int) -> tuple[str, str]:
    idx = (5 * block + 2 * mech_idx) % CELL_COUNT
    return CELLS[idx]


def _split_for_block(b: int) -> str:
    if b in SOURCE_BLOCKS:
        return "experience_source"
    if b in DEV_BLOCKS:
        return "dev"
    if b in LOCKED_BLOCKS:
        return "locked_test"
    raise ValueError(b)


def _single_scope_blocks(mech_idx: int) -> list[int]:
    return sorted({SINGLE_SCOPE_BLOCKS[(mech_idx * 2 + k * 2) % len(SINGLE_SCOPE_BLOCKS)] for k in range(4)})


def _partner_for_dual(mech: str, dual_order: int) -> str:
    """给同一主指标组的其他机制做循环配对。"""
    group = GROUP_OF[mech]
    others = [m for m in group if m != mech]
    return others[dual_order % len(others)]


def event_metric_for(mech: str, block: int, partner: str | None) -> str:
    m = MECH_BY_ID[mech]
    if mech in CONTRACT_SINGLE_METRIC:
        if partner is None:
            return CONTRACT_SINGLE_METRIC[mech][block]
        return CONTRACT_DUAL_PAIR_METRIC[frozenset([mech, partner])]
    return m["primary_metric"]


def build_main_case_plans() -> list[dict]:
    """生成 240 个主 case 的**注入前**计划（case_id 此时未分配）。"""
    plans: list[dict] = []
    for m_idx, mech in enumerate(MECHANISM_IDS):
        single_scope_blocks = set(_single_scope_blocks(m_idx))
        dual_ordinals = {b: i for i, b in enumerate(DUAL_CAUSE_BLOCKS)}
        for b in range(16):
            region, industry = cell_for(b, m_idx)
            single_scope = b in single_scope_blocks
            if single_scope:
                if (m_idx + b) % 2 == 0:
                    scope = {"region": region}
                    scope_dim = "region"
                else:
                    scope = {"industry": industry}
                    scope_dim = "industry"
                scope_style = "single_scope"
            else:
                scope = {"region": region, "industry": industry}
                scope_dim = None
                scope_style = "compound_scope"
            split = _split_for_block(b)
            dual = b in DUAL_CAUSE_BLOCKS
            partner = _partner_for_dual(mech, dual_ordinals[b]) if dual else None
            if dual:
                share = SHARE_BY_DUAL_ORDER[dual_ordinals[b]]
                causes = [
                    {"mechanism_id": mech, "family": MECH_BY_ID[mech]["family"], "label": mech, "share": share},
                    {"mechanism_id": partner, "family": MECH_BY_ID[partner]["family"], "label": partner,
                     "share": round(1.0 - share, 2)},
                ]
            else:
                share = 1.0
                causes = [{"mechanism_id": mech, "family": MECH_BY_ID[mech]["family"], "label": mech, "share": 1.0}]
            metric_id = event_metric_for(mech, b, partner)
            axis = VARIANT_AXES[(b + m_idx) % len(VARIANT_AXES)]
            difficulty = DIFFICULTY_TIERS[(b + 2 * m_idx) % 3]
            plans.append({
                "mechanism_id": mech, "primary_mechanism_id": mech,
                "causes": causes, "dual": dual, "partner": partner, "share": share,
                "split": split, "block": b, "cell": [region, industry],
                "scope": scope, "scope_style": scope_style, "scope_dim": scope_dim,
                "metric_id": metric_id, "variant_axis": axis, "difficulty_tier": difficulty,
                "template_id": f"{mech}:tpl{b:02d}",
                "variant_value": f"V2:{axis}:{scope_style}",
            })
    assert len(plans) == 240
    # 全局随机分配 case id（先按确定顺序生成，再洗牌编号）
    ids = [f"CASE-{i}" for i in range(201, 441)]
    random.Random("20261221:case-ids-main").shuffle(ids)
    for p, cid in zip(plans, ids):
        p["case_id"] = cid
    return plans


def build_robustness_plans(main_plans: list[dict]) -> list[dict]:
    """20 条鲁棒性 plan：8 NO_CAUSE / 6 AMBIGUOUS / 6 FALSE_PREMISE。

    这些 case 不进入 experience_source，也不参与 outcomes。
    NO_CAUSE 用未分配的 cell/block（无机制注入）观察自然噪声；
    AMBIGUOUS 在未分配 cell/block 注入两条等权机制；FALSE_PREMISE 的 scope/时间有前提错误。
    """
    used_cells = defaultdict(set)
    for p in main_plans:
        used_cells[p["block"]].add(tuple(p["cell"]))
    free_by_block = {b: [c for c in CELLS if c not in used_cells[b]] for b in range(16)}
    assert all(len(v) >= 21 for v in free_by_block.values())
    # 稳健性 case 不污染主 case 的观测/基线：避开同块前后相邻块 main 使用的 cell。
    safe_by_block = {
        b: [c for c in CELLS
            if c not in used_cells.get(b, set()) and c not in used_cells.get(b - 1, set())
            and c not in used_cells.get(b + 1, set())]
        for b in range(16)
    }
    assert all(len(v) >= 1 for v in safe_by_block.values()), {b: len(v) for b, v in safe_by_block.items()}
    safe_iter = {b: iter(v) for b, v in safe_by_block.items()}

    free_iter = {b: iter(cells) for b, cells in free_by_block.items()}
    plans: list[dict] = []

    # 8 NO_CAUSE：不同 block 的未用 cell（自然噪声）
    no_cause_blocks = [1, 3, 5, 7, 9, 11, 13, 14]
    no_cause_metrics = ["ticket_count", "ticket_sla_breach_rate", "ticket_satisfaction_avg",
                        "sales_order_count", "active_contract_amount", "contract_expiring_amount",
                        "renewal_amount", "lead_conversion_rate"]
    for i, b in enumerate(no_cause_blocks):
        region, industry = next(safe_iter[b])
        scope = {"region": region, "industry": industry}
        plans.append({
            "robust_kind": "NO_CAUSE", "expected_behavior": "ABSTAIN", "split": ROBUST_SPLIT,
            "block": b, "cell": [region, industry], "scope": scope, "scope_style": "compound_scope",
            "metric_id": no_cause_metrics[i], "causes": [], "mechanism_id": None, "partner": None,
            "share": None, "dual": False, "template_id": f"ROBUST_NO_CAUSE:tpl{b:02d}",
            "variant_axis": VARIANT_AXES[i % len(VARIANT_AXES)],
            "difficulty_tier": DIFFICULTY_TIERS[(i + 1) % 3],
            "variant_value": f"V2:{VARIANT_AXES[i % len(VARIANT_AXES)]}:compound_scope",
        })

    # 6 AMBIGUOUS：等权 0.5/0.5 的两机制，注入在未用 cell；按 group 选 6 对
    ambiguous_pairs = [
        ("FW_RELEASE_REGRESSION", "ONBOARDING_WAVE"),
        ("PRIORITY_MIX_SHIFT", "CATEGORY_PROCESS_BOTTLENECK"),
        ("RESOLUTION_QUALITY_DECLINE", "EXPECTATION_GAP_AFTER_CHANGE"),
        ("CAMPAIGN_END_WITHOUT_RENEWAL", "LEAD_CHANNEL_DROUGHT"),
        ("CONTRACT_EXPIRY_WAVE", "CONTRACT_TERMINATION_WAVE"),
        ("ASSIGNEE_CAPACITY_OVERFLOW", "PRIORITY_MIX_SHIFT"),
    ]
    amb_blocks = [2, 4, 6, 8, 10, 12]
    for i, ((m1, m2), b) in enumerate(zip(ambiguous_pairs, amb_blocks)):
        region, industry = next(safe_iter[b])
        metric = event_metric_for(m1, b, m2) if m1 in CONTRACT_SINGLE_METRIC else MECH_BY_ID[m1]["primary_metric"]
        plans.append({
            "robust_kind": "AMBIGUOUS", "expected_behavior": "CLARIFY", "split": ROBUST_SPLIT,
            "block": b, "cell": [region, industry], "scope": {"region": region, "industry": industry},
            "scope_style": "compound_scope", "metric_id": metric,
            "causes": [
                {"mechanism_id": m1, "family": MECH_BY_ID[m1]["family"], "label": m1, "share": 0.5},
                {"mechanism_id": m2, "family": MECH_BY_ID[m2]["family"], "label": m2, "share": 0.5},
            ],
            "mechanism_id": None, "partner": None, "share": None, "dual": True,
            "template_id": f"ROBUST_AMBIGUOUS:tpl{b:02d}",
            "variant_axis": VARIANT_AXES[(i + 2) % len(VARIANT_AXES)],
            "difficulty_tier": DIFFICULTY_TIERS[(i + 2) % 3],
            "variant_value": f"V2:{VARIANT_AXES[(i + 2) % len(VARIANT_AXES)]}:compound_scope",
        })

    # 6 FALSE_PREMISE：前提错误（无数据切片、未知实体、时段越界、指标维度不匹配、无效时间）
    fp_specs = [
        {"kind": "EMPTY_SCOPE", "metric_id": "ticket_count", "scope": {"region": "华东", "industry": "制造", "category": "CLOUD", "priority": "HIGH"},
         "window_start": "2025-07-28 00:00:00", "window_end": "2025-08-22 23:59:59",
         "error": "该 scope 在观察窗与基线窗口内均无 ticket 样本，不能声称工单数异常", "block": 0},
        {"kind": "UNKNOWN_ENTITY", "metric_id": "sales_order_count", "scope": {"region": "华东", "product": "NO-SUCH-PRODUCT"},
         "window_start": "2025-09-19 00:00:00", "window_end": "2025-10-14 23:59:59",
         "error": "请求了不存在的 product 维度值", "block": 2},
        {"kind": "OUTSIDE_WINDOW", "metric_id": "ticket_count", "scope": {"region": "华南", "industry": "制造"},
         "window_start": "2026-10-15 00:00:00", "window_end": "2026-11-09 23:59:59",
         "error": "时间窗在所有业务事实截止 as_of=2026-09-30 之后，无该时段数据", "block": None},
        {"kind": "METRIC_DIM_MISMATCH", "metric_id": "contract_expiring_amount",
         "scope": {"region": "华北", "category": "CLOUD"},
         "window_start": "2025-08-23 00:00:00", "window_end": "2025-09-17 23:59:59",
         "error": "contract_expiring_amount 不支持 category 维度；前提中的按问题类别筛选不可能成立", "block": None},
        {"kind": "MISSING_SCOPE_DATA", "metric_id": "ticket_satisfaction_avg",
         "scope": {"region": "华东", "industry": "制造", "category": "CLOUD", "priority": "LOW"},
         "window_start": "2025-07-28 00:00:00", "window_end": "2025-08-22 23:59:59",
         "error": "所给时间窗与 scope 内没有任何评价样本（0 条），不能声称满意度均分异常", "block": None},
        {"kind": "IMPOSSIBLE_REFERENCE", "metric_id": "sales_order_count",
         "scope": {"region": "西南", "industry": "医疗", "campaign": 999999},
         "window_start": "2026-01-01 00:00:00", "window_end": "2026-01-26 23:59:59",
         "error": "引用了不存在的 campaign_id，不能据其判断订单异常", "block": None},
    ]
    # we need window dates for first two from block; use block_window
    for i, spec in enumerate(fp_specs):
        ws, we, bs, be = block_window(spec["block"] if spec["block"] is not None else i)
        window_start = spec.get("window_start") or dt_str(ws)
        window_end = spec.get("window_end") or dt_str(we)
        plans.append({
            "robust_kind": "FALSE_PREMISE", "expected_behavior": "FLAG_PREMISE", "split": ROBUST_SPLIT,
            "block": spec["block"], "scope": spec["scope"], "scope_style": "compound_scope",
            "metric_id": spec["metric_id"], "causes": [], "mechanism_id": None, "partner": None,
            "share": None, "dual": False, "window_start": window_start, "window_end": window_end,
            "premise_error": {"kind": spec["kind"], "message": spec["error"]},
            "template_id": f"ROBUST_FALSE_PREMISE:tpl{i:02d}",
            "variant_axis": VARIANT_AXES[(i + 1) % len(VARIANT_AXES)],
            "difficulty_tier": DIFFICULTY_TIERS[i % 3],
            "variant_value": f"V2:{VARIANT_AXES[(i + 1) % len(VARIANT_AXES)]}:false_premise",
        })
    assert len(plans) == 20
    ids = [f"CASE-{i}" for i in range(441, 461)]
    random.Random("20261221:case-ids-robust").shuffle(ids)
    for p, cid in zip(plans, ids):
        p["case_id"] = cid
    return plans


# ===========================================================================
# 注入上下文：只做业务事实增改，维护必要的内存索引与基线/观测校准
# ===========================================================================


class InjectionContext:
    def __init__(self, core: dict):
        self.core = core
        self.customers = {int(c["id"]): c for c in core["enterprise_customer"]}
        self.products = {int(p["id"]): p for p in core["product_package"]}
        self.orders = {int(o["id"]): o for o in core["sales_order"]}
        self.contracts = {int(c["id"]): c for c in core["service_contract"]}
        self.tickets = {int(t["id"]): t for t in core["service_ticket"]}
        self.contracts_by_ent: dict[int, list[dict]] = defaultdict(list)
        for c in core["service_contract"]:
            self.contracts_by_ent[int(c["enterprise_id"])].append(c)
        self.contract_product_code: dict[int, str] = {}
        for c in core["service_contract"]:
            o = self.orders[int(c["order_id"])]
            self.contract_product_code[int(c["id"])] = self.products[int(o["product_id"])]["product_code"]
        self.by_cell: dict[tuple[str, str], list[int]] = defaultdict(list)
        for eid in range(1, 145):
            c = self.customers[eid]
            self.by_cell[(c["region"], c["industry"])].append(eid)
        for v in self.by_cell.values():
            v.sort()
        # 注入前基础记录的最大 id，用于选择“自然噪声”distractor（不选注入记录）
        self.base_ticket_max = max(int(t["id"]) for t in core["service_ticket"])
        self.base_sat_max = max(int(s["id"]) for s in core["ticket_satisfaction"])
        self.base_order_max = max(int(o["id"]) for o in core["sales_order"])
        self.base_contract_max = max(int(c["id"]) for c in core["service_contract"])
        self.base_lead_max = max(int(l["id"]) for l in core["sales_lead"])

    # ---- 索引维护 ----
    def register_order_contract(self, order: dict, contract: dict) -> None:
        self.orders[int(order["id"])] = order
        self.contracts[int(contract["id"])] = contract
        self.contracts_by_ent[int(contract["enterprise_id"])].append(contract)
        self.contract_product_code[int(contract["id"])] = self.products[int(order["product_id"])]["product_code"]

    def add_contract(self, **kwargs) -> tuple[dict, dict]:
        order, contract = add_contract_pair(self.core, **kwargs)
        self.register_order_contract(order, contract)
        return order, contract

    def add_ticket(self, **kwargs) -> dict:
        t = add_ticket(self.core, **kwargs)
        self.tickets[int(t["id"])] = t
        return t

    # ---- scope / cell ----
    def scope_eids(self, scope: dict) -> set[int]:
        out = set()
        for eid, c in self.customers.items():
            ok = True
            if "region" in scope and c["region"] != scope["region"]:
                ok = False
            if "industry" in scope and c["industry"] != scope["industry"]:
                ok = False
            if ok:
                out.add(eid)
        return out

    def cell_eids(self, cell: tuple[str, str] | list[str]) -> list[int]:
        return self.by_cell[(str(cell[0]), str(cell[1]))]

    def contract_matches_scope(self, c: dict, scope: dict, eids: set[int] | None = None) -> bool:
        return int(c["enterprise_id"]) in (eids if eids is not None else self.scope_eids(scope))

    # ---- 合同/订单/票据证据 helper ----
    def product_of_ticket(self, t: dict) -> str:
        cid = t.get("contract_id")
        if cid is None:
            return ""
        return self.contract_product_code.get(int(cid), "")

    def contracts_for_product(self, eids: list[int], product_code: str) -> list[dict]:
        out = []
        for eid in eids:
            for c in self.contracts_by_ent[eid]:
                if c["status"] != "TERMINATED" and self.contract_product_code[int(c["id"])] == product_code:
                    out.append(c)
        return out

    def any_contract(self, eid: int, product_code: str | None = None) -> dict:
        cands = [c for c in self.contracts_by_ent[eid] if c["status"] != "TERMINATED"
                 and (product_code is None or self.contract_product_code[int(c["id"])] == product_code)]
        if not cands:
            cands = [c for c in self.contracts_by_ent[eid] if c["status"] != "TERMINATED"] or list(self.contracts_by_ent[eid])
        return cands[0]

    # ---- 合同指标现值（注入时校准用） ----
    def _active_contrib(self, c: dict, start_d: date, end_d: date) -> int:
        if c["status"] == "TERMINATED":
            return 0
        sd = date.fromisoformat(c["start_date"])
        ed = date.fromisoformat(c["end_date"])
        lo = max(sd, start_d); hi = min(ed, end_d)
        return max(0, (hi - lo).days + 1)

    def _expiring_contrib(self, c: dict, start_d: date, end_d: date) -> int:
        if c["status"] == "TERMINATED":
            return 0
        sd = date.fromisoformat(c["start_date"])
        ed = date.fromisoformat(c["end_date"])
        lo = max(sd, start_d, ed - timedelta(days=30))
        hi = min(ed - timedelta(days=1), end_d)
        return max(0, (hi - lo).days + 1)

    def is_renewal(self, c: dict) -> bool:
        sd = date.fromisoformat(c["start_date"])
        for p in self.contracts_by_ent[int(c["enterprise_id"])]:
            if p["id"] == c["id"] or p["status"] == "TERMINATED":
                continue
            pd = date.fromisoformat(p["end_date"])
            if 0 < (sd - pd).days <= 30:
                return True
        return False

    def contract_sums(self, scope: dict, block: int) -> dict:
        """返回该 scope 在 block 的 (baseline, observed) 指标总和（active/expiring/renewal）。"""
        ws, we, bs, be = block_window(block)
        ws_d, we_d, bs_d, be_d = ws.date(), we.date(), bs.date(), be.date()
        eids = self.scope_eids(scope)
        out = {"active": [0.0, 0.0], "expiring": [0.0, 0.0], "renewal": [0.0, 0.0]}
        for c in self.core["service_contract"]:
            if int(c["enterprise_id"]) not in eids:
                continue
            amt = float(c["amount"])
            a_b = self._active_contrib(c, bs_d, be_d); a_o = self._active_contrib(c, ws_d, we_d)
            e_b = self._expiring_contrib(c, bs_d, be_d); e_o = self._expiring_contrib(c, ws_d, we_d)
            if a_b: out["active"][0] += amt * a_b
            if a_o: out["active"][1] += amt * a_o
            if e_b: out["expiring"][0] += amt * e_b
            if e_o: out["expiring"][1] += amt * e_o
            if c["status"] != "TERMINATED":
                sd = date.fromisoformat(c["start_date"])
                if bs_d <= sd <= be_d and self.is_renewal(c):
                    out["renewal"][0] += amt
                if ws_d <= sd <= we_d and self.is_renewal(c):
                    out["renewal"][1] += amt
        return out

    # ---- 自然噪声 distractor（注入前基础记录） ----
    def pick_base_ticket(self, scope: dict, block: int, exclude: set[str], rng: random.Random,
                         need_window: bool = True) -> str | None:
        ws, we, _, _ = block_window(block)
        eids = self.scope_eids(scope)
        pool = []
        for t in self.core["service_ticket"]:
            if int(t["id"]) > self.base_ticket_max or f"service_ticket#{t['ticket_no']}" in exclude:
                continue
            if int(t["enterprise_id"]) not in eids:
                continue
            if need_window and not (ws.date() <= date.fromisoformat(t["created_at"][:10]) <= we.date()):
                continue
            pool.append(t["ticket_no"])
        if not pool:
            return None
        return f"service_ticket#{pool[rng.randrange(len(pool))]}"

    def pick_base_contract(self, scope: dict, block: int, exclude: set[str], rng: random.Random) -> str | None:
        eids = self.scope_eids(scope)
        pool = [c["contract_no"] for c in self.core["service_contract"]
                if int(c["id"]) <= self.base_contract_max and int(c["enterprise_id"]) in eids
                and f"service_contract#{c['contract_no']}" not in exclude]
        if not pool:
            return None
        return f"service_contract#{pool[rng.randrange(len(pool))]}"

    def pick_base_order(self, scope: dict, block: int, exclude: set[str], rng: random.Random,
                        window: bool = True) -> str | None:
        ws, we, _, _ = block_window(block)
        eids = self.scope_eids(scope)
        pool = []
        for o in self.core["sales_order"]:
            if int(o["id"]) > self.base_order_max or f"sales_order#{o['order_no']}" in exclude:
                continue
            if int(o["enterprise_id"]) not in eids:
                continue
            if window and not (ws.date() <= date.fromisoformat(o["ordered_at"][:10]) <= we.date()):
                continue
            pool.append(o["order_no"])
        if not pool:
            return None
        return f"sales_order#{pool[rng.randrange(len(pool))]}"

    def pick_base_lead(self, scope: dict, block: int, exclude: set[str], rng: random.Random) -> str | None:
        ws, we, _, _ = block_window(block)
        eids = self.scope_eids(scope)
        pool = [l["id"] for l in self.core["sales_lead"] if int(l["id"]) <= self.base_lead_max
                and int(l["enterprise_id"]) in eids and f"sales_lead#{l['id']}" not in exclude]
        if not pool:
            return None
        return f"sales_lead#{pool[rng.randrange(len(pool))]}"

    def pick_base_sat(self, scope: dict, block: int, exclude: set[str], rng: random.Random) -> str | None:
        """base ticket 对应的 ticket_satisfaction 引用（用于满意度机制的 distractor）。"""
        ws, we, _, _ = block_window(block)
        eids = self.scope_eids(scope)
        ticket_by_id = {int(t["id"]): t for t in self.core["service_ticket"]}
        pool = []
        for s in self.core["ticket_satisfaction"]:
            if int(s["id"]) > self.base_sat_max:
                continue
            t = ticket_by_id[int(s["ticket_id"])]
            if int(t["enterprise_id"]) in eids and int(t["id"]) <= self.base_ticket_max:
                ref = f"ticket_satisfaction#{t['ticket_no']}"
                if ref not in exclude:
                    pool.append(ref)
        if not pool:
            return None
        return pool[rng.randrange(len(pool))]


# ---------------------------------------------------------------------------
# 小工具：窗口内时间 / 工单 / 证据对
# ---------------------------------------------------------------------------


def _rand_in_window(rng: random.Random, ws: datetime, we: datetime, *, margin_end_days: int = 0) -> datetime:
    end = we - timedelta(days=margin_end_days)
    if end < ws:
        end = ws
    span = max(0, int((end - ws).total_seconds()))
    return ws + timedelta(seconds=rng.randint(0, span))


def _t_ref(t: dict) -> str:
    return f"service_ticket#{t['ticket_no']}"


def _sat_ref(t: dict) -> str:
    return f"ticket_satisfaction#{t['ticket_no']}"


def _o_ref(o: dict) -> str:
    return f"sales_order#{o['order_no']}"


def _c_ref(c: dict) -> str:
    return f"service_contract#{c['contract_no']}"


def _pairs_to_sets(refs: list[str], size: int = 2, max_sets: int = 2) -> tuple[list[list[str]], list[str]]:
    """把 refs 切成互不重叠的固定大小集合（最多 max_sets 个），其余作为 support。"""
    refs = [r for r in dict.fromkeys(refs) if r]
    sets = []
    i = 0
    while i + size <= len(refs) and len(sets) < max_sets:
        sets.append(refs[i:i + size])
        i += size
    return sets, refs[i:]


def _simple_breach_ticket(ctx: InjectionContext, *, eid: int, contract_id: int, created_at: datetime,
                          category: str, priority: str, assignee_id: int, title: str, description: str,
                          breach: bool = True, status: str = "CLOSED") -> dict:
    """新增一张在 created_at 窗口内、已解决或关闭的工单；默认 resolved_at 晚于 sla_deadline。"""
    h = {"URGENT": 4, "HIGH": 8, "NORMAL": 24, "LOW": 48}[priority]
    deadline = created_at + timedelta(hours=h)
    if status in ("RESOLVED", "CLOSED"):
        if breach:
            resolved = deadline + timedelta(minutes=30)
        else:
            resolved = created_at + timedelta(minutes=max(10, int(h * 60 * 0.5)))
        if resolved > WINDOW_END_DT:
            resolved = WINDOW_END_DT
    else:
        resolved = None
    return ctx.add_ticket(eid=eid, created_at=created_at, status=status, category=category,
                          priority=priority, assignee_id=assignee_id, title=title, description=description,
                          contract_id=contract_id, resolved_at=resolved, sla_deadline=deadline)


# ---------------------------------------------------------------------------
# 1) ticket_count 正异常组（FW_RELEASE / ONBOARDING / CARE_CALLBACK / PROMO_SPILL）
# ---------------------------------------------------------------------------

_FW_TITLE = ["设备固件升级后频繁离线", "固件升级后设备心跳异常", "升级固件版本后网关反复重启"]
_FW_DESC = ["设备升级到固件版本 {ver} 后频繁离线，升级前运行正常，重启后仍反复出现。",
            "同一批设备升级固件版本 {ver} 后持续掉线，远程诊断显示升级后异常。",
            "升级到固件版本 {ver} 后设备影子同步异常，重置设备也无法恢复。"]
_CALLBACK_TITLE = ["满意度回访请求", "主动关怀回访工单", "客户关怀回访登记"]
_CALLBACK_DESC = ["客户经理发起主动关怀回访，需要客服电话确认近期使用情况与满意度。",
                  "季度满意度回访任务分派，客户希望调整回访时间并补充使用反馈。",
                  "主动回访老客户的使用体验，记录设备运行情况与后续关怀需求。"]
_PROMO_TITLE = ["活动优惠权益咨询", "活动开通配置咨询", "促销活动领券咨询"]
_PROMO_DESC = ["促销活动上线后客户集中咨询优惠券领取与权益开通，咨询量明显增加。",
               "活动期间客户咨询开通配置与权益到账，希望客服协助完成活动报名。",
               "客户发放活动优惠后咨询使用规则与领取方式，相关咨询集中出现。"]


def inject_ticket_count_mechanism(ctx: InjectionContext, case: dict, mech: str, share: float) -> dict:
    """向 case cell/window 注入 ticket_count 正异常。返回充分集/support。"""
    rng = rng_for("tck-inject", case["case_id"], mech)
    block = int(case["block"])
    ws, we, _, _ = block_window(block)
    ws_d, we_d = ws.date(), we.date()
    region, industry = case["cell"]
    eids = ctx.cell_eids((region, industry))
    wind = lambda: _rand_in_window(rng, ws, we)
    n = max(6, round(share * (72 if case["scope_style"] == "single_scope" else 24)))
    my_tickets: list[dict] = []
    extra: dict[str, Any] = {}

    if mech == "FW_RELEASE_REGRESSION":
        product_code = "IOT-BASE" if (block + MECH_INDEX[mech]) % 2 == 0 else "IOT-PRO"
        pairs = []
        for eid in eids:
            for c in ctx.contracts_by_ent[eid]:
                if c["status"] != "TERMINATED" and ctx.contract_product_code[int(c["id"])] == product_code:
                    pairs.append((eid, c))
        if not pairs:
            # 兜底：在该 cell 新签一份 IOT 产品合同，再挂工单
            for eid in eids[:2]:
                o, c = ctx.add_contract(eid=eid, ordered_at=ws + timedelta(days=1), start=(ws + timedelta(days=2)).date(),
                                        end=(we + timedelta(days=300)).date(), amount=Decimal("500000"),
                                        status="ACTIVE", product_id=1 if product_code == "IOT-BASE" else 2)
                pairs.append((eid, c))
        fw_version = f"FW-{2 + (block % 3)}.{1 + (MECH_INDEX[mech] % 3)}"
        priorities = ["HIGH", "NORMAL", "NORMAL", "URGENT", "LOW"]
        statuses = ["CLOSED", "RESOLVED", "IN_PROGRESS", "OPEN", "CLOSED", "RESOLVED"]
        for i in range(n):
            eid, c = pairs[(i * 3 + block) % len(pairs)]
            created = wind()
            st = statuses[i % len(statuses)]
            t = _simple_breach_ticket(
                ctx, eid=eid, contract_id=int(c["id"]), created_at=created, category="IOT",
                priority=priorities[i % len(priorities)], assignee_id=9 + ((eid + i) % 6),
                title=_FW_TITLE[i % len(_FW_TITLE)],
                description=_FW_DESC[i % len(_FW_DESC)].format(ver=fw_version),
                breach=False, status=st,
            )
            my_tickets.append(t)
        # 证据规则要求充分集内 ≥2 条工单来自“不同企业”：按企业 round-robin 交错，
        # 使后续 _pairs_to_sets 的相邻 2 条尽量跨企业（同一 cell 通常有 3–4 家企业有该 IOT 产品）。
        by_ent_fw: dict[int, list[dict]] = defaultdict(list)
        for t in my_tickets:
            by_ent_fw[int(t["enterprise_id"])].append(t)
        if len(by_ent_fw) >= 2:
            queues_fw = [list(v) for _, v in sorted(by_ent_fw.items())]
            ordered_fw: list[dict] = []
            while any(queues_fw):
                for q in queues_fw:
                    if q:
                        ordered_fw.append(q.pop(0))
            my_tickets = ordered_fw
        extra["fingerprint"] = {"product_code": product_code, "firmware_version": fw_version}

    elif mech == "ONBOARDING_WAVE":
        n_contracts = max(2, round(share * (8 if case["scope_style"] == "compound_scope" else 12)))
        new_contracts: list[dict] = []
        new_orders: list[dict] = []
        for i in range(n_contracts):
            eid = eids[(i + block) % len(eids)]
            start_d = ws_d + timedelta(days=rng.randint(2, max(2, BLOCK_DAYS - 4)))
            end_d = add_months_local(start_d, 12) - timedelta(days=1)
            status = "EXPIRED" if end_d < AS_OF else "ACTIVE"
            ordered_dt = datetime.combine(start_d - timedelta(days=1),
                                          time(rng.randint(9, 16), rng.randint(0, 59), rng.randint(0, 59)))
            if ordered_dt < WINDOW_START_DT:
                ordered_dt = WINDOW_START_DT
            amount = money(rng.randint(280000, 880000))
            pid = 1 if i % 2 == 0 else 6  # IOT-BASE / NET-SDWAN
            o, c = ctx.add_contract(eid=eid, ordered_at=ordered_dt, start=start_d, end=end_d,
                                    amount=amount, status=status, product_id=pid, campaign_id=None)
            new_contracts.append(c); new_orders.append(o)
        for i in range(n):
            c = new_contracts[i % len(new_contracts)]
            eid = int(c["enterprise_id"])
            created = wind()
            st = ["CLOSED", "RESOLVED", "IN_PROGRESS", "OPEN", "CLOSED", "RESOLVED"][i % 6]
            title = ["新签客户平台开通初始化", "新客户上线配置支持", "上线开通环境初始化异常"][i % 3]
            desc = ["新签客户上线初始化阶段，管理员反馈账号开通与初始化配置尚未完成，需要实施协助。",
                    "新客户集中上线，平台开通和初始化配置仍待实施工程师协助完成。",
                    "客户新签上线后初始化环境配置未完成，开通任务需要支持。"][i % 3]
            t = _simple_breach_ticket(
                ctx, eid=eid, contract_id=int(c["id"]), created_at=created, category="CLOUD",
                priority=["NORMAL", "HIGH", "NORMAL", "LOW"][i % 4], assignee_id=9 + ((eid + i * 2) % 6),
                title=title, description=desc, breach=False, status=st,
            )
            my_tickets.append(t)
        # 证据集：[新合同, 该范围的开通类工单]
        sets = []
        for i in range(min(2, len(new_contracts), len(my_tickets))):
            sets.append([_c_ref(new_contracts[i]), _t_ref(my_tickets[i])])
        used = {r for s in sets for r in s}
        support = [ _t_ref(t) for t in my_tickets if _t_ref(t) not in used ]
        support += [_o_ref(o) for o in new_orders] + [_c_ref(c) for c in new_contracts if _c_ref(c) not in used]
        extra["new_contracts"] = [c["contract_no"] for c in new_contracts]
        return {"sufficient_sets": sets, "support_refs": list(dict.fromkeys(support))[:8], "extra": extra}

    elif mech == "CARE_CALLBACK_WAVE":
        for i in range(n):
            eid = eids[(i + block) % len(eids)]
            c = ctx.any_contract(eid)
            created = wind()
            st = ["CLOSED", "RESOLVED", "IN_PROGRESS", "OPEN", "CLOSED", "RESOLVED"][i % 6]
            t = _simple_breach_ticket(
                ctx, eid=eid, contract_id=int(c["id"]), created_at=created, category=["ACCOUNT", "CLOUD", "NETWORK", "IOT"][i % 4],
                priority=["LOW", "NORMAL", "NORMAL", "HIGH"][i % 4], assignee_id=9 + ((eid + i) % 6),
                title=_CALLBACK_TITLE[i % len(_CALLBACK_TITLE)],
                description=_CALLBACK_DESC[i % len(_CALLBACK_DESC)], breach=False, status=st,
            )
            my_tickets.append(t)

    elif mech == "PROMO_TRAFFIC_SPILLOVER":
        camp_start = ws - timedelta(days=2)
        camp_end = we + timedelta(days=2)
        if camp_end > WINDOW_END_DT:
            camp_end = WINDOW_END_DT
        c = add_campaign(ctx.core, region=region, ctype="DISCOUNT", start_at=camp_start, end_at=camp_end,
                         status="ENDED" if camp_end.date() < AS_OF else "ACTIVE",
                         discount_rate=Decimal("0.90"))
        ctx.contracts_by_ent  # noqa: B018
        n_orders = max(4, round(share * (16 if case["scope_style"] == "single_scope" else 10)))
        pid = 1 + ((block * 3 + MECH_INDEX[mech]) % 8)
        new_pairs: list[tuple[dict, dict]] = []
        for i in range(n_orders):
            eid = eids[(i + block) % len(eids)]
            od = datetime.combine(ws_d + timedelta(days=rng.randint(1, max(1, BLOCK_DAYS - 5))),
                                  time(rng.randint(9, 16), rng.randint(0, 59)))
            start_d = od.date() + timedelta(days=rng.randint(1, 2))
            end_d = add_months_local(start_d, 12) - timedelta(days=1)
            amount = money(rng.randint(280000, 880000))
            o, ct = ctx.add_contract(eid=eid, ordered_at=od, start=start_d, end=end_d, amount=amount,
                                     status="EXPIRED" if end_d < AS_OF else "ACTIVE", product_id=pid,
                                     campaign_id=int(c["id"]))
            new_pairs.append((o, ct))
        for i in range(n):
            o, ct = new_pairs[i % len(new_pairs)]
            created = wind()
            st = ["CLOSED", "RESOLVED", "IN_PROGRESS", "OPEN", "CLOSED", "RESOLVED"][i % 6]
            t = _simple_breach_ticket(
                ctx, eid=int(ct["enterprise_id"]), contract_id=int(ct["id"]), created_at=created,
                category=["CLOUD", "IOT", "ACCOUNT", "NETWORK"][i % 4],
                priority=["NORMAL", "HIGH", "NORMAL", "LOW"][i % 4], assignee_id=9 + ((i + block) % 6),
                title=_PROMO_TITLE[i % len(_PROMO_TITLE)], description=_PROMO_DESC[i % len(_PROMO_DESC)],
                breach=False, status=st,
            )
            my_tickets.append(t)
        sets = []
        for i in range(min(2, len(new_pairs), len(my_tickets))):
            sets.append([_o_ref(new_pairs[i][0]), _t_ref(my_tickets[i])])
        used = {r for s in sets for r in s}
        support = [_t_ref(t) for t in my_tickets if _t_ref(t) not in used]
        support += [_o_ref(o) for o, _ in new_pairs] + [_c_ref(ct) for _, ct in new_pairs]
        extra.update({"campaign_id": int(c["id"]), "product_id": pid,
                      "orders": [o["order_no"] for o, _ in new_pairs]})
        return {"sufficient_sets": sets, "support_refs": list(dict.fromkeys(support))[:8], "extra": extra}

    refs = [_t_ref(t) for t in my_tickets]
    sets, support = _pairs_to_sets(refs, 2, 2)
    if not sets and len(refs) >= 2:
        sets = [refs[:2]]; support = refs[2:]
    return {"sufficient_sets": sets, "support_refs": support[:8], "extra": extra}


def add_months_local(value: date, months: int) -> date:
    """与 generate_core_v2.add_months 相同（本地避免循环 import）。"""
    import calendar
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


# ---------------------------------------------------------------------------
# 2) SLA_BREACH 组：基线补正常样本 + 注入超期簇
# ---------------------------------------------------------------------------


def add_sla_baseline(ctx: InjectionContext, case: dict) -> None:
    """在 case 的基线块给目标 cell 补 20–30 张正常已解决/关闭工单，保证基线分母样本充足。"""
    rng = rng_for("sla-baseline", case["case_id"])
    block = int(case["block"])
    _, _, bs, be = block_window(block)
    eids = ctx.cell_eids(case["cell"])
    n = 30 if case["scope_style"] == "compound_scope" else 20
    for i in range(n):
        eid = eids[(i + block) % len(eids)]
        c = ctx.any_contract(eid)
        created = _rand_in_window(rng, bs, be - timedelta(days=3))
        priority = ["NORMAL", "HIGH", "URGENT", "NORMAL", "LOW"][i % 5]
        h = {"URGENT": 4, "HIGH": 8, "NORMAL": 24, "LOW": 48}[priority]
        deadline = created + timedelta(hours=h)
        if i % 5 == 0:
            resolved = deadline + timedelta(minutes=rng.randint(30, 120))
        else:
            resolved = created + timedelta(minutes=rng.randint(max(30, h * 8), max(31, h * 45)))
        if resolved > be:
            resolved = be - timedelta(minutes=1)
        if resolved <= created:
            resolved = created + timedelta(minutes=5)
        ctx.add_ticket(
            eid=eid, contract_id=int(c["id"]), created_at=created, status="CLOSED" if i % 2 == 0 else "RESOLVED",
            category=TICKET_CATEGORIES[i % 4], priority=priority, assignee_id=9 + ((i + eid) % 6),
            resolved_at=resolved, sla_deadline=deadline,
        )


def inject_sla_mechanism(ctx: InjectionContext, case: dict, mech: str, share: float) -> dict:
    rng = rng_for("sla-inject", case["case_id"], mech)
    block = int(case["block"])
    ws, we, _, _ = block_window(block)
    eids = ctx.cell_eids(case["cell"])
    n_total = 50 if case["scope_style"] == "single_scope" else 24
    n = max(8, round(n_total * share))
    new_tickets: list[dict] = []
    extra: dict[str, Any] = {}

    def make_one(eid: int, category: str, priority: str, assignee_id: int, desc: str, title: str) -> dict:
        h = {"URGENT": 4, "HIGH": 8, "NORMAL": 24, "LOW": 48}[priority]
        created = _rand_in_window(rng, ws, we - timedelta(hours=h + 3))
        deadline = created + timedelta(hours=h)
        resolved = deadline + timedelta(minutes=rng.randint(30, 240))
        if resolved > we:
            resolved = we
        if resolved <= deadline:
            deadline = resolved - timedelta(minutes=10)
        return ctx.add_ticket(
            eid=eid, contract_id=int(ctx.any_contract(eid)["id"]), created_at=created,
            status="CLOSED" if len(new_tickets) % 2 == 0 else "RESOLVED",
            category=category, priority=priority, assignee_id=assignee_id,
            title=title, description=desc, resolved_at=resolved, sla_deadline=deadline,
        )

    if mech == "ASSIGNEE_CAPACITY_OVERFLOW":
        assignee = 9 + ((block + MECH_INDEX[mech]) % 6)
        extra["assignee_id"] = assignee
        for i in range(n):
            eid = eids[(i + block) % len(eids)]
            priority = "URGENT" if i % 4 == 0 else "HIGH"
            new_tickets.append(make_one(
                eid, TICKET_CATEGORIES[(i + block) % 4], priority, assignee,
                "客户多次催办同一处理人的高优先级工单，反馈处理进度缓慢且仍未在承诺时限内完成。",
                ["高优先级工单超时未处理", "紧急工单迟迟未完成", "加急工单处理超时"][i % 3],
            ))
        refs = [_t_ref(t) for t in new_tickets]
        sets, support = _pairs_to_sets(refs, 2, 2)
        return {"sufficient_sets": sets, "support_refs": support[:8], "extra": extra}

    if mech == "PRIORITY_MIX_SHIFT":
        for i in range(n):
            eid = eids[(i + block) % len(eids)]
            priority = "URGENT" if i % 2 == 0 else "HIGH"
            new_tickets.append(make_one(
                eid, TICKET_CATEGORIES[(i + block) % 4], priority, 9 + (i % 6),
                "近期高优先级工单集中出现，不同处理人都在处理新上报的紧急故障，工单时限压力增大。",
                ["紧急故障集中上报", "高优先级工单集中", "紧急事件工单排队处理"][i % 3],
            ))
        # 证据集：两条 URGENT/HIGH 超期工单，跨 ≥2 个 assignee
        sets: list[list[str]] = []
        used: set[str] = set()
        for start in range(0, len(new_tickets), 2):
            pair = []
            for t in new_tickets[start:] + new_tickets[:start]:
                r = _t_ref(t)
                if r in used:
                    continue
                if not pair or t["assignee_id"] != next(x["assignee_id"] for x in new_tickets if _t_ref(x) == pair[0]):
                    pair.append(r)
                    used.add(r)
                    if len(pair) == 2:
                        break
            if len(pair) == 2:
                sets.append(pair)
            if len(sets) == 2:
                break
        support = [_t_ref(t) for t in new_tickets if _t_ref(t) not in used]
        return {"sufficient_sets": sets, "support_refs": support[:8], "extra": extra}

    if mech == "CATEGORY_PROCESS_BOTTLENECK":
        cat = TICKET_CATEGORIES[(block + MECH_INDEX[mech]) % 4]
        extra["category"] = cat
        titles = ["流程审批停滞导致工单超期", "跨组审批等待时间过长", "变更审批环节积压"]
        descs = ["该类问题需要多级流程审批，审批单在跨组等待中停留超过 SLA 时限，工单尚未完成。",
                 "流程卡在跨组审批环节，处理人已提交申请但审批等待时间过长，导致超期。",
                 "该类工单的处理流程涉及多个审批节点，等待审批期间已超过约定时限。"]
        for i in range(n):
            eid = eids[(i + block) % len(eids)]
            priority = "URGENT" if i % 3 == 0 else ("HIGH" if i % 3 == 1 else "NORMAL")
            new_tickets.append(make_one(
                eid, cat, priority, 9 + (i % 6), descs[i % 3], titles[i % 3],
            ))
        refs = [_t_ref(t) for t in new_tickets]
        sets, support = _pairs_to_sets(refs, 2, 2)
        return {"sufficient_sets": sets, "support_refs": support[:8], "extra": extra}

    raise ValueError(mech)


# ---------------------------------------------------------------------------
# 3) SATISFACTION 组：基线补正常评价样本 + 注入低分评价簇
# ---------------------------------------------------------------------------

_SAT_NORMAL_POOL = [1, 2, 2, 3, 3, 3, 4, 4, 4, 4, 5, 5]  # 均分约 3.33
_SAT_RESOLUTION_COMMENTS = [
    "问题还没有解决，再次报障后仍然反复出现，体验很差。",
    "反馈两次仍然没有彻底解决，又再次报障返修，反复出现同样问题。",
    "处理后问题再次出现，已经是重复报障，请求尽快彻底解决。",
    "同一个问题反复出现多次，始终未彻底解决。",
    "工单关闭了但问题没有解决，又再次报障了。",
]
_SAT_EXPECTATION_COMMENTS = [
    "升级后的功能与之前介绍不符，实际效果和预期差距很大。",
    "活动宣传的权益和实际不一致，与预期不符。",
    "新版本变化与预期不一样，使用起来不习惯，和宣传的不符。",
    "销售介绍的配置与实际开通不一致，宣传和实际不符，低于预期。",
    "产品和预期完全不一样，希望按说明重新配置，实际功能和介绍有差距。",
]
_SAT_WAIT_COMMENTS = [
    "等了好几天都没有人处理，排队等待太久。",
    "工单提交后迟迟未处理，等待时间太久，超时了也没有回复。",
    "一直排队等待，处理时长超过承诺时间，等待太久了。",
    "等待太久，工单处理超时，迟迟没有人跟进。",
    "工单排了很久的队还没有结果，等待时间太长。",
]


def add_satisfaction_baseline(ctx: InjectionContext, case: dict) -> None:
    """给 case 的基线块补 20 条正常评分（均分约 3.3），确保基线满意度样本非 1–2 行。"""
    rng = rng_for("sat-baseline", case["case_id"])
    block = int(case["block"])
    _, _, bs, be = block_window(block)
    eids = ctx.cell_eids(case["cell"])
    for i in range(20):
        eid = eids[(i + block) % len(eids)]
        c = ctx.any_contract(eid)
        created = _rand_in_window(rng, bs, be - timedelta(hours=5))
        priority = ["NORMAL", "HIGH", "NORMAL", "LOW"][i % 4]
        h = {"URGENT": 4, "HIGH": 8, "NORMAL": 24, "LOW": 48}[priority]
        deadline = created + timedelta(hours=h)
        resolved = created + timedelta(minutes=rng.randint(20, max(25, min(h * 40, 180))))
        if resolved > be - timedelta(hours=1):
            resolved = be - timedelta(hours=1)
        if resolved <= created:
            resolved = created + timedelta(minutes=5)
        t = ctx.add_ticket(
            eid=eid, contract_id=int(c["id"]), created_at=created, status="CLOSED",
            category=TICKET_CATEGORIES[i % 4], priority=priority, assignee_id=9 + ((i + eid) % 6),
            resolved_at=resolved, sla_deadline=deadline,
        )
        sat_time = resolved + timedelta(hours=1)
        if sat_time > be:
            sat_time = be
        add_satisfaction(ctx.core, ticket=t, score=_SAT_NORMAL_POOL[(i * 5 + block) % len(_SAT_NORMAL_POOL)],
                         created_at=sat_time)


def inject_satisfaction_mechanism(ctx: InjectionContext, case: dict, mech: str, share: float) -> dict:
    rng = rng_for("sat-inject", case["case_id"], mech)
    block = int(case["block"])
    ws, we, _, _ = block_window(block)
    eids = ctx.cell_eids(case["cell"])
    n_total = 40 if case["scope_style"] == "single_scope" else 16
    n = max(6, round(n_total * share))
    low_pool = [1, 1, 2, 2, 1, 2, 1, 2]
    pairs: list[tuple[dict, dict]] = []
    extra: dict[str, Any] = {}

    def make_rated(priority: str, breach: bool, score: int, comment: str, category: str,
                   title: str, desc: str) -> tuple[dict, dict]:
        h = {"URGENT": 4, "HIGH": 8, "NORMAL": 24, "LOW": 48}[priority]
        created = _rand_in_window(rng, ws, we - timedelta(hours=h + 4))
        deadline = created + timedelta(hours=h)
        if breach:
            resolved = deadline + timedelta(minutes=30)
        else:
            resolved = created + timedelta(minutes=rng.randint(30, max(60, h * 25)))
        if resolved > we - timedelta(hours=1):
            resolved = we - timedelta(hours=1)
        sat_time = resolved + timedelta(minutes=rng.randint(10, 50))
        if sat_time > we:
            sat_time = we
        t = ctx.add_ticket(
            eid=eids[(len(pairs) + block) % len(eids)],
            contract_id=int(ctx.any_contract(eids[(len(pairs) + block) % len(eids)])["id"]),
            created_at=created, status="CLOSED", category=category, priority=priority,
            assignee_id=9 + ((len(pairs) + block) % 6), title=title, description=desc,
            resolved_at=resolved, sla_deadline=deadline,
        )
        s = add_satisfaction(ctx.core, ticket=t, score=score, comment=comment, created_at=sat_time)
        return t, s

    if mech == "RESOLUTION_QUALITY_DECLINE":
        for i in range(n):
            eid = eids[(i + block) % len(eids)]
            t, s = make_rated("NORMAL", False, low_pool[i % len(low_pool)],
                              _SAT_RESOLUTION_COMMENTS[i % len(_SAT_RESOLUTION_COMMENTS)],
                              TICKET_CATEGORIES[(block + i) % 4],
                              ["同一问题再次报障", "问题反复出现未解决", "返修后问题仍在"][i % 3],
                              "客户反馈之前处理过的问题再次出现，需要重新安排返修并跟进彻底解决。")
            pairs.append((t, s))
        refs = [_sat_ref(t) for t, _ in pairs]
        sets, support = _pairs_to_sets(refs, 2, 2)
        return {"sufficient_sets": sets, "support_refs": support[:8], "extra": extra}

    if mech == "EXPECTATION_GAP_AFTER_CHANGE":
        for i in range(n):
            eid = eids[(i + block) % len(eids)]
            t, s = make_rated("NORMAL", False, low_pool[i % len(low_pool)],
                              _SAT_EXPECTATION_COMMENTS[i % len(_SAT_EXPECTATION_COMMENTS)],
                              TICKET_CATEGORIES[(block + i + 1) % 4],
                              ["与预期不符", "宣传与实际不一致", "升级后与预期有差距"][i % 3],
                              "客户反馈变更后的实际功能与介绍和预期有差距，希望说明并调整配置。")
            pairs.append((t, s))
        refs = [_sat_ref(t) for t, _ in pairs]
        sets, support = _pairs_to_sets(refs, 2, 2)
        return {"sufficient_sets": sets, "support_refs": support[:8], "extra": extra}

    if mech == "BACKLOG_WAIT_PENALTY":
        for i in range(n):
            eid = eids[(i + block) % len(eids)]
            t, s = make_rated("HIGH" if i % 3 else "URGENT", True, low_pool[i % len(low_pool)],
                              _SAT_WAIT_COMMENTS[i % len(_SAT_WAIT_COMMENTS)],
                              TICKET_CATEGORIES[(block + i + 2) % 4],
                              ["长时间排队等待处理", "工单超时仍未处理", "等待太久无人跟进"][i % 3],
                              "客户反馈工单等待时间过长，超出承诺处理时限后才得到回复。")
            pairs.append((t, s))
        sets = []
        used: set[str] = set()
        for t, s in pairs:
            if len(sets) >= 2:
                break
            sr, tr = _sat_ref(t), _t_ref(t)
            sets.append([sr, tr]); used.update([sr, tr])
        support = [_sat_ref(t) for t, _ in pairs if _sat_ref(t) not in used]
        support += [_t_ref(t) for t, _ in pairs if _t_ref(t) not in used]
        # 另加未解决/未关闭的积压工单，使 ticket_backlog_count 在观察窗上升（同向信号）
        n_open = max(2, round(share * (12 if case["scope_style"] == "single_scope" else 6)))
        for i in range(n_open):
            eid = eids[(i + block) % len(eids)]
            created = _rand_in_window(rng, ws, we - timedelta(hours=1))
            ot = ctx.add_ticket(
                eid=eid, contract_id=int(ctx.any_contract(eid)["id"]), created_at=created,
                status="OPEN" if i % 2 == 0 else "IN_PROGRESS",
                category=TICKET_CATEGORIES[(block + i) % 4], priority="NORMAL",
                assignee_id=9 + (i % 6), title="排队等待处理中", description="客户反馈问题仍在排队等待处理，尚未有明确进展。",
            )
            support.append(_t_ref(ot))
        return {"sufficient_sets": sets, "support_refs": list(dict.fromkeys(support))[:10], "extra": extra}

    raise ValueError(mech)


# ---------------------------------------------------------------------------
# 4) sales_order_count 组：CAMPAIGN_END_WITHOUT_RENEWAL / LEAD_CHANNEL_DROUGHT
# ---------------------------------------------------------------------------


def _sales_order_count_sums(ctx: InjectionContext, scope: dict, block: int) -> tuple[int, int]:
    ws, we, bs, be = block_window(block)
    ws_d, we_d, bs_d, be_d = ws.date(), we.date(), bs.date(), be.date()
    eids = ctx.scope_eids(scope)
    b = o = 0
    for od in ctx.core["sales_order"]:
        if int(od["enterprise_id"]) not in eids:
            continue
        d = date.fromisoformat(od["ordered_at"][:10])
        if bs_d <= d <= be_d:
            b += 1
        if ws_d <= d <= we_d:
            o += 1
    return b, o


def _sales_boost_total(ctx: InjectionContext, case: dict) -> int:
    """目标：把观察窗 sales_order_count 相对基线的偏离降到约 -30%～-50%。返回要在基线补的订单总数。"""
    if "_sales_boost_total" in case:
        return int(case["_sales_boost_total"])
    block = int(case["block"])
    if sum(1 for _ in ()):  # pragma: no cover
        pass
    b, o = _sales_order_count_sums(ctx, case["scope"], block)
    # 观察自然 O，基线自然 B；添加 boost 后目标 O/(B+boost) <= 0.62
    boost = max(2, math.ceil(o / 0.62 - b))
    case["_sales_boost_total"] = int(boost)
    case["_sales_base_counts"] = [int(b), int(o)]
    return int(boost)


def inject_sales_mechanism(ctx: InjectionContext, case: dict, mech: str, share: float) -> dict:
    rng = rng_for("sales-inject", case["case_id"], mech)
    block = int(case["block"])
    ws, we, bs, be = block_window(block)
    ws_d, we_d, bs_d, be_d = ws.date(), we.date(), bs.date(), be.date()
    region, industry = case["cell"]
    eids = ctx.cell_eids((region, industry))
    total_boost = _sales_boost_total(ctx, case)
    n_boost = max(2, round(total_boost * share))
    extra: dict[str, Any] = {}
    support: list[str] = []
    sets: list[list[str]] = []

    if mech == "CAMPAIGN_END_WITHOUT_RENEWAL":
        camp_start = max(WINDOW_START_DT, bs - timedelta(days=3))
        camp_end = datetime.combine(ws_d - timedelta(days=1), time(23, 59, 59))
        camp = add_campaign(ctx.core, region=region, ctype="DISCOUNT", start_at=camp_start, end_at=camp_end,
                            status="ENDED", discount_rate=Decimal("0.90"))
        pid = 1 + ((block * 3 + MECH_INDEX[mech]) % 8)
        made: list[dict] = []
        for i in range(n_boost):
            eid = eids[(i + block) % len(eids)]
            od_d = bs_d + timedelta(days=rng.randrange(max(1, (ws_d - bs_d).days)))
            od = datetime.combine(od_d, time(rng.randint(9, 17), rng.randint(0, 59)))
            start_d = od_d + timedelta(days=rng.randint(1, 2))
            if start_d > AS_OF:
                start_d = AS_OF
            end_d = add_months_local(start_d, 12) - timedelta(days=1)
            o, ct = ctx.add_contract(eid=eid, ordered_at=od, start=start_d, end=end_d,
                                     amount=money(rng.randint(230000, 820000)),
                                     status="EXPIRED" if end_d < AS_OF else "ACTIVE",
                                     product_id=pid, campaign_id=int(camp["id"]))
            made.append(o)
            support.append(_c_ref(ct))
        sets.append([f"marketing_campaign#{camp['id']}", _o_ref(made[0])])
        if len(made) >= 2:
            sets.append([f"marketing_campaign#{camp['id']}", _o_ref(made[1])])
        used = {r for s in sets for r in s}
        support += [_o_ref(o) for o in made if _o_ref(o) not in used]
        extra.update({"campaign_id": int(camp["id"]), "orders_added": len(made)})
        return {"sufficient_sets": sets, "support_refs": list(dict.fromkeys(support))[:10], "extra": extra}

    if mech == "LEAD_CHANNEL_DROUGHT":
        source = ["WEB_CAMPAIGN", "PARTNER", "EXHIBITION", "REFERRAL", "OUTBOUND"][(block + MECH_INDEX[mech]) % 5]
        # 基线同期新增来源线索（含 WON）与订单，形成“之前渠道活跃、观察窗枯竭”的基线
        n_leads = max(4, round(max(8, round(share * 12)) * 1.0))
        lead_rows: list[dict] = []
        for i in range(n_leads):
            eid = eids[(i + block) % len(eids)]
            created = _rand_in_window(rng, bs, be)
            stage = ["WON", "QUALIFIED", "WON", "PROPOSAL"][i % 4]
            lead_rows.append(add_lead(ctx.core, eid=eid, source=source, stage=stage, created_at=created))
        pid = 1 + ((block * 5 + MECH_INDEX[mech] + 2) % 8)
        orders: list[dict] = []
        for i in range(n_boost):
            eid = eids[(i + block) % len(eids)]
            od_d = bs_d + timedelta(days=rng.randrange(max(1, (ws_d - bs_d).days)))
            od = datetime.combine(od_d, time(rng.randint(9, 17), rng.randint(0, 59)))
            start_d = od_d + timedelta(days=rng.randint(1, 2))
            end_d = add_months_local(start_d, 12) - timedelta(days=1)
            o, ct = ctx.add_contract(eid=eid, ordered_at=od, start=start_d, end=end_d,
                                     amount=money(rng.randint(230000, 820000)),
                                     status="EXPIRED" if end_d < AS_OF else "ACTIVE",
                                     product_id=pid, campaign_id=None)
            orders.append(o)
            support.append(_c_ref(ct))
        sets.append([f"sales_lead#{lead_rows[0]['id']}", f"sales_lead#{lead_rows[1]['id']}", _o_ref(orders[0])])
        if len(lead_rows) >= 4 and len(orders) >= 2:
            sets.append([f"sales_lead#{lead_rows[2]['id']}", f"sales_lead#{lead_rows[3]['id']}", _o_ref(orders[1])])
        used = {r for s in sets for r in s}
        support += [f"sales_lead#{l['id']}" for l in lead_rows if f"sales_lead#{l['id']}" not in used]
        support += [_o_ref(o) for o in orders if _o_ref(o) not in used]
        extra.update({"source": source, "leads_added": len(lead_rows), "orders_added": len(orders)})
        return {"sufficient_sets": sets, "support_refs": list(dict.fromkeys(support))[:10], "extra": extra}

    raise ValueError(mech)


# ---------------------------------------------------------------------------
# 5) CONTRACT_RISK 组
# ---------------------------------------------------------------------------


def _contract_order_time(start_d: date, rng: random.Random) -> datetime:
    """合同开始日之前的订单时间；不早于窗口起点，同日开始也允许（时间 09:xx）。"""
    d = max(WINDOW_START_DATE, start_d - timedelta(days=1))
    return datetime.combine(d, time(rng.randint(9, 16), rng.randint(0, 59), rng.randint(0, 59)))


def _add_contracts_with_daily_total(ctx: InjectionContext, *, eids: list[int], start_d: date, end_d: date,
                                    daily_total: Decimal, count: int, rng: random.Random,
                                    status: str | None = None, amount_override: Decimal | None = None,
                                    product_ids: list[int] | None = None) -> list[dict]:
    """新增 count 份合同+APPROVED 订单，每份金额合计=daily_total（每份 daily_total/count）。"""
    out = []
    per = money(daily_total / count)
    for i in range(count):
        eid = eids[(i + rng.randrange(len(eids))) % len(eids)] if count == 1 else eids[(i + len(out)) % len(eids)]
        st = status
        if st is None:
            st = "EXPIRED" if end_d < AS_OF else "ACTIVE"
        pid = (product_ids[i % len(product_ids)] if product_ids else 1 + ((i + rng.randrange(8)) % 8))
        od = _contract_order_time(start_d, rng)
        o, c = ctx.add_contract(eid=eid, ordered_at=od, start=start_d, end=end_d,
                                amount=(amount_override if amount_override is not None else per),
                                status=st, product_id=pid, campaign_id=None)
        out.append(c)
    return out


def _contract_expiring_prep(ctx: InjectionContext, case: dict) -> None:
    """若基线 expiring 太小则补基线正常到期样本，并缓存本轮要增加的窗口内 expiring 总量。"""
    if case.get("_expiring_prepped"):
        return
    block = int(case["block"]); scope = case["scope"]
    ws, we, bs, be = block_window(block); ws_d, we_d, bs_d, be_d = ws.date(), we.date(), bs.date(), be.date()
    sums = ctx.contract_sums(scope, block)
    e_b, e_o = sums["expiring"]
    rng = rng_for("contract-exp-baseline", case["case_id"])
    if e_b < 30_000_000:
        missing = 30_000_000.0 - e_b
        # start=bs, end=ws-1 → baseline expiring 25 天，observed 0；无 observed active。
        daily = Decimal(str(missing / 25.0))
        _add_contracts_with_daily_total(
            ctx, eids=ctx.cell_eids(case["cell"]), start_d=bs_d, end_d=ws_d - timedelta(days=1),
            daily_total=daily, count=2, rng=rng, amount_override=None,
        )
        sums = ctx.contract_sums(scope, block)
        e_b, e_o = sums["expiring"]
    # 目标 observed ≥ 1.8×baseline（本次要加的窗口内总 expiring 金额，按 share 分摊）
    add_total = max(0.0, 1.8 * e_b - e_o)
    if add_total <= 0:
        add_total = max(1_000_000.0, 0.2 * e_b)
    case["_expiring_add_total"] = add_total
    case["_expiring_base_after"] = e_b
    case["_expiring_prepped"] = True


def _inject_expiring_spike(ctx: InjectionContext, case: dict, share: float) -> dict:
    _contract_expiring_prep(ctx, case)
    block = int(case["block"]); ws, we, _, _ = block_window(block); ws_d, we_d = ws.date(), we.date()
    rng = rng_for("contract-exp-spike", case["case_id"], share)
    add_total = float(case["_expiring_add_total"]) * share
    daily = Decimal(str(max(add_total, 1000.0) / BLOCK_DAYS))
    # start=ws, end=we+1 的合同在观察窗 26 天都贡献 expiring，且 baseline/未来 block 不贡献 expiring
    count = 6  # 留 2 份作 support（前 4 份用于 2 个充分集）
    cs = _add_contracts_with_daily_total(
        ctx, eids=ctx.cell_eids(case["cell"]), start_d=ws_d, end_d=we_d + timedelta(days=1),
        daily_total=daily, count=count, rng=rng,
    )
    refs = [_c_ref(c) for c in cs]
    sets, support = _pairs_to_sets(refs, 2, 2)
    return {"sufficient_sets": sets, "support_refs": support[:8],
            "extra": {"expiry_contract_nos": [c["contract_no"] for c in cs]}}


def _inject_active_drop(ctx: InjectionContext, case: dict, share: float, *, pattern: str) -> dict:
    """新增 baseline-active 合同把 observed active_contract_amount 压到约目标比例。
    pattern='expiry' : start=bs, end=ws+5（观察窗内部分到期，窗口内到期）；'ended_before': end=ws-1。
    """
    block = int(case["block"]); ws, we, bs, be = block_window(block)
    ws_d, we_d, bs_d, be_d = ws.date(), we.date(), bs.date(), be.date()
    rng = rng_for("contract-active-drop", case["case_id"], share, pattern)
    sums = ctx.contract_sums(case["scope"], block)
    cur_b, cur_o = sums["active"]
    target_ratio = 0.50
    cur_ratio = cur_o / cur_b if cur_b > 0 else 0.0
    # 按 share 分步：每次把 (cur_ratio - target) 的 share 比例压下去
    wanted = cur_ratio - share * max(0.0, cur_ratio - target_ratio)
    if wanted > cur_ratio:
        wanted = cur_ratio
    end_d = ws_d + timedelta(days=5) if pattern == "expiry" else ws_d - timedelta(days=1)
    d_b = 26
    d_o = 6 if pattern == "expiry" else 0
    denom = d_o - wanted * d_b
    numer = wanted * cur_b - cur_o
    if abs(denom) > 1e-6 and (numer / denom) > 0:
        # 注意 numer、denom 可以同时为负（cur_ratio 高于目标时必须压下去）
        daily = numer / denom
    else:
        daily = 1_000_000.0
    daily = max(daily, 500_000.0)
    count = 6  # 留 2 份作 support（前 4 份用于 2 个充分集）
    cs = _add_contracts_with_daily_total(
        ctx, eids=ctx.cell_eids(case["cell"]), start_d=bs_d, end_d=end_d,
        daily_total=Decimal(str(daily)), count=count, rng=rng,
    )
    refs = [_c_ref(c) for c in cs]
    sets, support = _pairs_to_sets(refs, 2, 2)
    return {"sufficient_sets": sets, "support_refs": support[:8],
            "extra": {"active_drop_contract_nos": [c["contract_no"] for c in cs],
                      "active_drop_daily": daily, "pattern": pattern}}


def _renewal_boost_total(ctx: InjectionContext, case: dict) -> float:
    if "_renewal_boost_total" in case:
        return float(case["_renewal_boost_total"])
    sums = ctx.contract_sums(case["scope"], int(case["block"]))
    b, o = sums["renewal"]
    # 目标 observed ≤ 0.50×baseline；最少再加 30,000,000 基线续约金额（让基线非 0）
    total = max(30_000_000.0, o / 0.50 - b)
    case["_renewal_boost_total"] = total
    return total


def _add_renewal_boost(ctx: InjectionContext, case: dict, share: float, rng: random.Random) -> list[str]:
    """在基线 block 增加续约对（p.end < c.start ≤ p.end+30），金额按 share 分摊。"""
    block = int(case["block"]); ws, we, bs, be = block_window(block)
    ws_d, we_d, bs_d, be_d = ws.date(), we.date(), bs.date(), be.date()
    total = _renewal_boost_total(ctx, case) * share
    eids = ctx.cell_eids(case["cell"])
    # 分 4 份；每份金额 total/4，落在基线窗口内的 c.start
    n = 4
    per = money(Decimal(str(total / n)))
    refs: list[str] = []
    for i in range(n):
        eid = eids[(i + block) % len(eids)]
        c_start_d = bs_d + timedelta(days=rng.randint(2, max(2, BLOCK_DAYS - 2)))
        c_end_d = c_start_d + timedelta(days=1)  # 短周期，尽量少污染 active/expiring
        p_end_d = c_start_d - timedelta(days=1)
        p_start_d = max(WINDOW_START_DATE, p_end_d - timedelta(days=15))
        if p_start_d > p_end_d:
            p_start_d = p_end_d
        # p 合同（原合同，非 TERMINATED；到期在基线窗口）
        ctx.add_contract(eid=eid, ordered_at=_contract_order_time(p_start_d, rng), start=p_start_d,
                         end=p_end_d, amount=money(1), status="EXPIRED", product_id=1 + (i % 8),
                         campaign_id=None)
        o, c = ctx.add_contract(eid=eid, ordered_at=_contract_order_time(c_start_d, rng), start=c_start_d,
                                end=c_end_d, amount=per, status="EXPIRED", product_id=1 + (i % 8),
                                campaign_id=None)
        refs.append(_c_ref(c))
        # 记录 c 的订单号供support
    return refs


def _add_termination_evidence(ctx: InjectionContext, case: dict, share: float, rng: random.Random) -> list[str]:
    """在观察窗给目标 cell 加 4 份 status=TERMINATED 合同（不参与 active/renewal 指标），作为终止证据。"""
    block = int(case["block"]); ws, we, _, _ = block_window(block)
    ws_d, we_d = ws.date(), we.date()
    eids = ctx.cell_eids(case["cell"])
    out = []
    for i in range(4):
        eid = eids[(i + block) % len(eids)]
        sd = ws_d + timedelta(days=rng.randint(0, max(0, BLOCK_DAYS - 5)))
        ed = sd + timedelta(days=rng.randint(120, 360))
        od = _contract_order_time(sd, rng)
        o, c = ctx.add_contract(eid=eid, ordered_at=od, start=sd, end=ed,
                                amount=money(rng.randint(120000, 460000)), status="TERMINATED",
                                product_id=1 + (i % 8), campaign_id=None)
        out.append(_c_ref(c))
    return out


def _add_no_successor_evidence(ctx: InjectionContext, case: dict, share: float, rng: random.Random) -> list[str]:
    """给 NON_RENEWAL 的充分集准备 4 份已到期且（我方未续约）的合同证据（金额很小，避免污染主指标）。"""
    block = int(case["block"]); ws, we, bs, be = block_window(block)
    ws_d, we_d, bs_d = ws.date(), we.date(), bs.date()
    eids = ctx.cell_eids(case["cell"])
    out = []
    for i in range(4):
        eid = eids[(i + block) % len(eids)]
        end_d = ws_d - timedelta(days=1)
        start_d = max(WINDOW_START_DATE, end_d - timedelta(days=30))
        o, c = ctx.add_contract(eid=eid, ordered_at=_contract_order_time(start_d, rng), start=start_d,
                                end=end_d, amount=money(30000), status="EXPIRED",
                                product_id=1 + (i % 8), campaign_id=None)
        out.append(_c_ref(c))
    return out


def inject_contract_mechanism(ctx: InjectionContext, case: dict, mech: str, share: float) -> dict:
    rng = rng_for("contract-inject", case["case_id"], mech, share)
    metric = case["metric_id"]
    block = int(case["block"])

    if mech == "CONTRACT_EXPIRY_WAVE":
        if metric == "contract_expiring_amount":
            res = _inject_expiring_spike(ctx, case, share)
            return res
        if metric == "active_contract_amount":
            return _inject_active_drop(ctx, case, share, pattern="expiry")
        raise ValueError((mech, metric))

    if mech == "NON_RENEWAL_AT_RISK":
        if metric == "contract_expiring_amount":
            res = _inject_expiring_spike(ctx, case, share)
            # 到期未续的充分集必须指向“已到期且未见续约”的合同（no-successor 证据），
            # 而不是与 CONTRACT_EXPIRY_WAVE 同形的“即将到期”簇（后者只是到期压力的联动佐证）。
            # 否则 NON_RENEWAL 与 EXPIRY 在 contract_expiring_amount 上证据同形、无法区分主机制。
            nos = _add_no_successor_evidence(ctx, case, share, rng)
            sets, support = _pairs_to_sets(nos, 2, 2)
            spike_refs = [r for s in res["sufficient_sets"] for r in s] + list(res["support_refs"])
            support = [r for r in dict.fromkeys(spike_refs + support)
                       if r not in {x for s in sets for x in s}]
            return {"sufficient_sets": sets, "support_refs": support[:12],
                    "extra": {**res["extra"], "no_successor_evidence": nos,
                              "expiring_spike_refs": spike_refs}}
        if metric == "active_contract_amount":
            res = _inject_active_drop(ctx, case, share, pattern="ended_before")
            # 给该 case 补一组“已到期未续”的证据合同（与主注入合同一起构成语义证据）
            nos = _add_no_successor_evidence(ctx, case, share, rng) if share >= 0.5 else []
            res["support_refs"] = list(dict.fromkeys(res["support_refs"] + nos))[:10]
            res["extra"]["no_successor_evidence"] = nos
            return res
        if metric == "renewal_amount":
            refs = _add_renewal_boost(ctx, case, share, rng)
            nos = _add_no_successor_evidence(ctx, case, share, rng)
            sets = [nos[:2], nos[2:4]] if len(nos) >= 4 else ([nos] if nos else [])
            sets = [s for s in sets if len(s) >= 2][:2]
            if not sets and nos:
                sets = [nos[:2]]
            support = [r for r in refs if r not in {x for s in sets for x in s}][:8]
            return {"sufficient_sets": sets, "support_refs": support,
                    "extra": {"renewal_boost_refs": refs, "no_successor_evidence": nos}}
        raise ValueError((mech, metric))

    if mech == "CONTRACT_TERMINATION_WAVE":
        if metric == "active_contract_amount":
            res = _inject_active_drop(ctx, case, share, pattern="ended_before")
            terms = _add_termination_evidence(ctx, case, share, rng)
            sets, support = _pairs_to_sets(terms, 2, 2)
            return {"sufficient_sets": sets, "support_refs": list(dict.fromkeys(support + res["support_refs"]))[:10],
                    "extra": {**res["extra"], "terminated_evidence": terms}}
        if metric == "renewal_amount":
            refs = _add_renewal_boost(ctx, case, share, rng)
            terms = _add_termination_evidence(ctx, case, share, rng)
            sets, support = _pairs_to_sets(terms, 2, 2)
            support = list(dict.fromkeys(support + [r for r in refs if r not in {x for s in sets for x in s}]))[:10]
            return {"sufficient_sets": sets, "support_refs": support,
                    "extra": {"renewal_boost_refs": refs, "terminated_evidence": terms}}
        raise ValueError((mech, metric))

    raise ValueError(mech)


# ===========================================================================
# 调度：每 case 先做基线样本补样本，再逐 cause 注入；最后补 distractor
# ===========================================================================

_TICKET_COUNT_GROUP = set(MECH_GROUPS[0])
_SLA_GROUP = set(MECH_GROUPS[1])
_SAT_GROUP = set(MECH_GROUPS[2])
_ORDER_GROUP = set(MECH_GROUPS[3])
_CONTRACT_GROUP = set(MECH_GROUPS[4])


def _dispatch_cause(ctx: InjectionContext, case: dict, mech: str, share: float) -> dict:
    if mech in _TICKET_COUNT_GROUP:
        return inject_ticket_count_mechanism(ctx, case, mech, share)
    if mech in _SLA_GROUP:
        return inject_sla_mechanism(ctx, case, mech, share)
    if mech in _SAT_GROUP:
        return inject_satisfaction_mechanism(ctx, case, mech, share)
    if mech in _ORDER_GROUP:
        return inject_sales_mechanism(ctx, case, mech, share)
    if mech in _CONTRACT_GROUP:
        return inject_contract_mechanism(ctx, case, mech, share)
    raise ValueError(mech)


def _prepare_case_baseline(ctx: InjectionContext, case: dict) -> None:
    """同一 case 的多因只补一次基线样本。"""
    if case.get("_baseline_done"):
        return
    causes = case["causes"]
    if not causes:
        case["_baseline_done"] = True
        return
    primary_mech = causes[0]["mechanism_id"]
    if primary_mech in _SLA_GROUP:
        add_sla_baseline(ctx, case)
    elif primary_mech in _SAT_GROUP:
        add_satisfaction_baseline(ctx, case)
    elif primary_mech in _ORDER_GROUP:
        _sales_boost_total(ctx, case)  # 在注入前缓存当前基线计数
    case["_baseline_done"] = True


def _inject_case(ctx: InjectionContext, case: dict) -> None:
    causes = case["causes"]
    _prepare_case_baseline(ctx, case)
    results: list[dict] = []
    for c in causes:
        mech = c["mechanism_id"]
        share = float(c["share"])
        res = _dispatch_cause(ctx, case, mech, share)
        results.append(res)
    case["_evid_results"] = results
    case["_injected"] = True


def _all_refs_of_case(case: dict) -> set[str]:
    out: set[str] = set()
    for r in case.get("_evid_results", []):
        for s in r.get("sufficient_sets", []):
            out.update(s)
        out.update(r.get("support_refs", []))
    return out


def _attach_distractors(ctx: InjectionContext, case: dict) -> None:
    """给已注入 case 选 1 条自然噪声 distractor（不能来自注入记录或已用证据）。"""
    refs = _all_refs_of_case(case)
    rng = rng_for("distractor", case["case_id"])
    primary = case.get("mechanism_id") or case["causes"][0]["mechanism_id"]
    block = int(case.get("block") or 0)
    scope = case["scope"]
    chosen: str | None = None
    if primary in _CONTRACT_GROUP:
        chosen = ctx.pick_base_contract(scope, block, refs, rng)
    elif primary == "CAMPAIGN_END_WITHOUT_RENEWAL":
        chosen = ctx.pick_base_order(scope, block, refs, rng)
    elif primary == "LEAD_CHANNEL_DROUGHT":
        chosen = ctx.pick_base_lead(scope, block, refs, rng)
    elif primary in _SAT_GROUP:
        chosen = ctx.pick_base_sat(scope, block, refs, rng) or ctx.pick_base_ticket(scope, block, refs, rng)
    else:
        chosen = ctx.pick_base_ticket(scope, block, refs, rng)
    case["_distractor_refs"] = [chosen] if chosen else []


def perform_injections(core: dict, main_plans: list[dict], robust_plans: list[dict]) -> InjectionContext:
    """按 block 升序执行主 case 注入，然后注入 AMBIGUOUS 鲁棒 case；NO_CAUSE/FALSE_PREMISE 不注入。

    结果写在 case dict 的 `_evid_results` / `_distractor_refs` / `_injected` 等字段；
    业务表事实写回 core。返回 InjectionContext 供后续使用。
    """
    ctx = InjectionContext(core)
    for b in range(16):
        for case in main_plans:
            if int(case["block"]) == b:
                _inject_case(ctx, case)
    for case in main_plans:
        _attach_distractors(ctx, case)
    for case in robust_plans:
        if case.get("robust_kind") == "AMBIGUOUS":
            _inject_case(ctx, case)
            _attach_distractors(ctx, case)
        else:
            case["_injected"] = False
    return ctx


def evidence_for_case(case: dict) -> dict:
    """把注入结果转为 handoff 的 evidence 协议结构（主 case 与 AMBIGUOUS 通用）。"""
    causes = case["causes"]
    results = case.get("_evid_results", [])

    def flatten_sets(res: dict) -> list[list[str]]:
        return [list(x) for x in res.get("sufficient_sets", []) if x]

    def all_support() -> list[str]:
        out: list[str] = []
        for r in results:
            out.extend(r.get("support_refs", []))
        return list(dict.fromkeys(out))

    def all_primary_union() -> list[str]:
        out: list[str] = []
        for s in (flatten_sets(results[0]) if results else []):
            out.extend(s)
        return list(dict.fromkeys(out))

    ev: dict[str, Any] = {
        "primary_sufficient_sets": flatten_sets(results[0]) if results else [],
        "secondary_sufficient_sets": (flatten_sets(results[1]) if len(results) > 1 else []),
        "support_refs": all_support()[:20],
        "distractor_refs": list(case.get("_distractor_refs", [])),
        "expected_evidence_refs": all_primary_union(),
    }
    if case.get("robust_kind") == "AMBIGUOUS":
        ev["ambiguous_sufficient_sets"] = [
            {"mechanism_id": c["mechanism_id"], "sets": flatten_sets(r)}
            for c, r in zip(causes, results)
        ]
        ev["expected_evidence_refs"] = list(dict.fromkeys(
            r for c in ev["ambiguous_sufficient_sets"] for s in c["sets"] for r in s
        ))
    return ev
