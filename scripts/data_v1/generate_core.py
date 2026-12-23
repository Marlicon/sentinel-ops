"""sentinelops_data_v1 核心业务事实的确定性生成器（D1）。

生成内容：客户/产品/活动/账号/分配/线索/订单/合同/工单/满意度。
所有随机选择都由固定 seed 的局部 Random 派生，不依赖全局状态或运行时间。
"""

from __future__ import annotations

import calendar
import hashlib
import random
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from corpus.contracts.specs import SEEDS as ANCHOR_SEEDS  # noqa: E402
from corpus.contracts.specs_v1 import V1_NEW_SEEDS  # noqa: E402

from . import (  # noqa: E402
    AS_OF_DATE, EXISTING_24, LEAD_SOURCES, LEAD_STAGES, NEW_CUSTOMER_25_38, PRODUCTS,
    RANDOM_SEED, REGIONS, INDUSTRIES, WINDOW_END, WINDOW_START,
)

AS_OF = date.fromisoformat(AS_OF_DATE)
WINDOW_START_DATE = date.fromisoformat(WINDOW_START)
WINDOW_END_DATE = date.fromisoformat(WINDOW_END)
WINDOW_START_DT = datetime.combine(WINDOW_START_DATE, time(0, 0))
WINDOW_END_DT = datetime.combine(WINDOW_END_DATE, time(23, 59, 59))
TICKET_START_DT = datetime(2025, 7, 15, 0, 0, 0)
OFF_SALE_PRODUCTS = {6, 8}
INACTIVE_CUSTOMERS = {45, 50, 55, 60, 66, 71}
EARLY_ORDER_DATES = (date(2025, 7, 2), date(2025, 7, 6))  # 早鸟订单，保证每家企业 7 月中起有生效合同
AS_OF_STR = AS_OF_DATE


def rng_for(*parts: object) -> random.Random:
    return random.Random(":".join([str(RANDOM_SEED), *map(str, parts)]))


def dt_str(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def date_str(value: date) -> str:
    return value.isoformat()


def add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def money(value: Decimal | float | int | str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _time_on_day(rng: random.Random, day: date, start_hour: int = 9, end_hour: int = 18) -> datetime:
    return datetime.combine(day, time(0, 0)) + timedelta(
        hours=rng.randint(start_hour, end_hour - 1), minutes=rng.randint(0, 59), seconds=rng.randint(0, 59)
    )


def _random_datetime(rng: random.Random, start: datetime, end: datetime) -> datetime:
    span = int((end - start).total_seconds())
    return start + timedelta(seconds=rng.randint(0, max(0, span)))


def _claim_slot(weights: list[tuple[str, int]], rng: random.Random) -> str:
    values = [k for k, n in weights for _ in range(n)]
    return rng.choice(values)


# ---------------------------------------------------------------------------
# 客户 / 产品 / 活动 / 用户 / 分配
# ---------------------------------------------------------------------------


def build_customers() -> list[dict]:
    cells: dict[int, tuple[str, str]] = dict(EXISTING_24)
    cells.update(NEW_CUSTOMER_25_38)
    counts = Counter(cells.values())
    next_id = 39
    for region in REGIONS:
        for industry in INDUSTRIES:
            while counts[(industry, region)] < 2:
                if next_id > 72:
                    raise AssertionError("customer grid overflow")
                cells[next_id] = (industry, region)
                counts[(industry, region)] += 1
                next_id += 1
    assert next_id == 73, next_id
    assert len(cells) == 72
    assert all(counts[(i, r)] == 2 for r in REGIONS for i in INDUSTRIES)

    rows: list[dict] = []
    for cid in range(1, 73):
        industry, region = cells[cid]
        rows.append({
            "id": cid,
            "enterprise_name": f"客户企业{cid:02d}",
            "credit_code": f"91440000MASK{cid:04d}X",
            "industry": industry,
            "region": region,
            "status": "INACTIVE" if cid in INACTIVE_CUSTOMERS else "ACTIVE",
            "created_at": "2025-07-01 00:00:00",
            "updated_at": "2025-07-01 00:00:00",
        })
    return rows


def build_products() -> list[dict]:
    rows = []
    for pid, code, name, _category, price, desc in PRODUCTS:
        rows.append({
            "id": pid,
            "product_code": code,
            "product_name": name,
            "description": desc,
            "billing_cycle": "MONTHLY",
            "monthly_price": money(price),
            "target_customer_type": "ENTERPRISE",
            "status": "OFF_SALE" if pid in OFF_SALE_PRODUCTS else "ON_SALE",
            "created_at": "2025-06-01 09:00:00",
        })
    return rows


def build_users() -> list[dict]:
    rows = []
    rows.append({"id": 1, "enterprise_id": None, "username": "ops_admin", "display_name": "平台运营管理员",
                 "password_hash": "{noop}demo-only", "status": "ACTIVE", "created_at": "2025-06-01 09:00:00"})
    rows.append({"id": 2, "enterprise_id": None, "username": "ops_admin_2", "display_name": "平台运营复核员",
                 "password_hash": "{noop}demo-only", "status": "ACTIVE", "created_at": "2025-06-01 09:00:00"})
    for i in range(6):
        rows.append({"id": 3 + i, "enterprise_id": None, "username": f"manager_{i + 1:02d}",
                     "display_name": f"客户经理{i + 1:02d}", "password_hash": "!disabled-reference",
                     "status": "ACTIVE", "created_at": "2025-06-15 09:00:00"})
    for i in range(6):
        rows.append({"id": 9 + i, "enterprise_id": None, "username": f"service_{i + 1:02d}",
                     "display_name": f"客服专员{i + 1:02d}", "password_hash": "!disabled-reference",
                     "status": "ACTIVE", "created_at": "2025-06-20 09:00:00"})
    rows.append({"id": 15, "enterprise_id": 1, "username": "enterprise_admin_01", "display_name": "企业管理员参照01",
                 "password_hash": "!disabled-reference", "status": "ACTIVE", "created_at": "2025-07-05 09:00:00"})
    rows.append({"id": 16, "enterprise_id": 2, "username": "enterprise_admin_02", "display_name": "企业管理员参照02",
                 "password_hash": "!disabled-reference", "status": "ACTIVE", "created_at": "2025-07-05 09:00:00"})
    return rows


def build_assignments(customers: list[dict]) -> tuple[list[dict], dict[int, int]]:
    """6 位经理各 12 家；同时保证每位经理各区域 2 家、各行业 2 家。"""
    by_cell: dict[tuple[str, str], list[int]] = defaultdict(list)
    for c in customers:
        by_cell[(c["region"], c["industry"])].append(c["id"])
    mapping: dict[int, int] = {}
    for (region, industry), ids in by_cell.items():
        assert len(ids) == 2, (region, industry, ids)
        r = REGIONS.index(region)
        j = INDUSTRIES.index(industry)
        for slot, eid in enumerate(sorted(ids)):
            mapping[eid] = 3 + ((r + 2 * j + slot) % 6)
    per_manager = Counter(mapping.values())
    assert len(mapping) == 72 and all(per_manager[m] == 12 for m in range(3, 9)), per_manager
    rows = [{"enterprise_id": eid, "manager_id": mapping[eid], "assigned_at": "2025-07-05 09:30:00"}
            for eid in range(1, 73)]
    return rows, mapping


# ---------------------------------------------------------------------------
# 营销活动
# ---------------------------------------------------------------------------

# 7 段已结束活动 + 1 段 as_of 时 ACTIVE；区域间同一时间骨架，活动类型/折扣/名称按区域区分。
_ENDED_WINDOWS = [
    ("2025-07-01 00:00:00", "2025-08-25 23:59:59"),
    ("2025-09-05 00:00:00", "2025-10-31 23:59:59"),
    ("2025-11-10 00:00:00", "2026-01-05 23:59:59"),
    ("2026-01-18 00:00:00", "2026-03-05 23:59:59"),
    ("2026-03-15 00:00:00", "2026-05-05 23:59:59"),
    ("2026-05-18 00:00:00", "2026-06-30 23:59:59"),
    ("2026-07-12 00:00:00", "2026-08-25 23:59:59"),
]
_ACTIVE_WINDOW = ("2026-09-01 00:00:00", "2026-09-30 23:59:59")
_TYPE_CN = {"DISCOUNT": "折扣", "COUPON": "优惠券", "REFERRAL": "推荐"}
_CAMPAIGN_TYPES = ["DISCOUNT", "COUPON", "REFERRAL"]


def build_campaigns() -> tuple[list[dict], list[dict]]:
    campaigns: list[dict] = []
    # (region, start_dt, end_dt, status, sequence) — 每区域 9 个：7 ENDED + 1 ACTIVE + 1 DRAFT。
    skeleton: list[tuple[str, str, str]] = [(*w, "ENDED") for w in _ENDED_WINDOWS]
    skeleton.append((*_ACTIVE_WINDOW, "ACTIVE"))
    for r_idx, region in enumerate(REGIONS):
        draft_dates = ("2026-08-20 00:00:00", "2026-09-20 23:59:59") if r_idx % 2 == 0 else (
            "2026-09-01 00:00:00", "2026-09-30 23:59:59")
        region_skeleton = [*skeleton, (*draft_dates, "DRAFT")]
        for i, (start_s, end_s, status) in enumerate(region_skeleton):
            cid = r_idx * 9 + i + 1
            ctype = _CAMPAIGN_TYPES[(r_idx + i) % 3]
            if ctype == "DISCOUNT":
                discount = Decimal("0.80") + Decimal("0.02") * ((r_idx + i) % 6)  # 0.80–0.90
            elif ctype == "COUPON":
                discount = Decimal("0.75") + Decimal("0.02") * ((r_idx + i) % 6)  # 0.75–0.85
            else:
                discount = None
            start_dt = datetime.strptime(start_s, "%Y-%m-%d %H:%M:%S")
            created_at = start_dt - timedelta(days=10 + (i + r_idx) % 5)
            campaigns.append({
                "id": cid,
                "campaign_name": f"{region}{start_dt:%Y%m}期{_TYPE_CN[ctype]}营销活动{i + 1:02d}",
                "campaign_type": ctype,
                "region": region,
                "discount_rate": discount,
                "start_at": start_s,
                "end_at": end_s,
                "status": status,
                "created_by": 1 + ((r_idx + i) % 2),
                "created_at": dt_str(created_at),
            })
    return campaigns, []


# ---------------------------------------------------------------------------
# 销售线索
# ---------------------------------------------------------------------------

_CONTACT_NAMES = [
    "张伟", "李娜", "王强", "刘洋", "陈杰", "杨帆", "赵敏", "黄磊", "周颖", "吴迪",
    "徐静", "孙浩", "马超", "朱琳", "胡军", "郭静", "何勇", "高艳", "林涛", "罗丹",
    "郑凯", "梁敏", "谢东", "宋佳",
]


def build_leads(assignment: dict[int, int]) -> list[dict]:
    # 每位经理 36 条：NEW 8 / 其他 7 each（合计 216；全局 NEW 48 / 其余 42）。
    stage_weights = [("NEW", 8), ("QUALIFIED", 7), ("PROPOSAL", 7), ("WON", 7), ("LOST", 7)]
    leads: list[dict] = []
    lead_id = 0
    for manager_id in range(3, 9):
        rng = rng_for("lead", manager_id)
        stage_pool = [s for s, n in stage_weights for _ in range(n)]
        rng.shuffle(stage_pool)
        enterprises = sorted(e for e, m in assignment.items() if m == manager_id)
        k = 0
        for eid in enterprises:
            for _ in range(3):
                lead_id += 1
                stage = stage_pool[k]
                k += 1
                created = _random_datetime(rng, datetime(2025, 7, 5, 9, 0), datetime(2026, 9, 10, 18, 0))
                updated = created + timedelta(days=rng.randint(1, 15), hours=rng.randint(0, 10))
                if updated > WINDOW_END_DT:
                    updated = WINDOW_END_DT
                if stage in ("WON", "LOST"):
                    next_follow = None
                else:
                    next_follow = created + timedelta(days=rng.randint(3, 14))
                    if next_follow > WINDOW_END_DT:
                        next_follow = WINDOW_END_DT
                    next_follow = next_follow.replace(hour=10, minute=0, second=0, microsecond=0)
                    if next_follow < created:
                        next_follow = created
                leads.append({
                    "id": lead_id,
                    "enterprise_id": eid,
                    "manager_id": manager_id,
                    "source": LEAD_SOURCES[(lead_id * 7 + eid) % len(LEAD_SOURCES)],
                    "contact_name": _CONTACT_NAMES[(lead_id * 3 + eid) % len(_CONTACT_NAMES)],
                    "contact_phone": f"13{8 + (lead_id % 2)}{lead_id:08d}",
                    "stage": stage,
                    "next_follow_up_at": dt_str(next_follow) if next_follow else None,
                    "created_at": dt_str(created),
                    "updated_at": dt_str(updated),
                })
    assert lead_id == 216
    return leads


# ---------------------------------------------------------------------------
# 订单 / 合同
# ---------------------------------------------------------------------------

_ANCHOR_SEEDS = {seed.customer_id: seed for seed in ANCHOR_SEEDS}
_NEW_SEEDS = {seed.customer_id: seed for seed in V1_NEW_SEEDS}


def _anchor_latest_end(seed) -> date:
    end = date.fromisoformat(seed.end)
    for plan in seed.versions:
        if plan.change is not None and plan.change.kind == "term":
            end = end + timedelta(days=int(plan.change.value))
    return end


def all_doc_seed_info() -> dict[int, dict]:
    """customer_id -> 主合同锚点（文档客户 24 家）。"""
    info: dict[int, dict] = {}
    for cid, seed in _ANCHOR_SEEDS.items():
        info[cid] = {
            "contract_no": seed.contract_no, "start": date.fromisoformat(seed.start),
            "end": _anchor_latest_end(seed), "amount": money(seed.amount),
            "seed": seed, "kind": "anchor",
        }
    for cid, seed in _NEW_SEEDS.items():
        info[cid] = {
            "contract_no": seed.contract_no, "start": date.fromisoformat(seed.start),
            "end": date.fromisoformat(seed.end), "amount": money(seed.amount),
            "seed": seed, "kind": "new_main",
        }
    return info


def _choose_renewal_enterprises(customers: list[dict], special_customers: set[int]) -> list[int]:
    """从每格「非文档客户」中选 24 家（每区域 4、每行业 4），作为续约对样本。"""
    by_cell: dict[tuple[str, str], list[int]] = defaultdict(list)
    for c in customers:
        by_cell[(c["region"], c["industry"])].append(c["id"])
    chosen: list[int] = []
    for r_idx in range(6):
        for k in range(4):
            industry = INDUSTRIES[(r_idx + k) % 6]
            region = REGIONS[r_idx]
            candidates = sorted(set(by_cell[(region, industry)]) - special_customers)
            assert candidates, (region, industry)
            chosen.append(candidates[0])
    assert len(chosen) == 24 and len(set(chosen)) == 24
    assert Counter(customers[c - 1]["region"] for c in chosen) == Counter({r: 4 for r in REGIONS})
    assert Counter(customers[c - 1]["industry"] for c in chosen) == Counter({i: 4 for i in INDUSTRIES})
    return sorted(chosen)


def _choose_extra8_enterprises(assignment: dict[int, int]) -> set[int]:
    """56 家拿 8 个已批准订单（其余 16 家 7 个），合计 56*8+16*7 = 560。"""
    extras: set[int] = set()
    for manager_id in range(3, 9):
        m_idx = manager_id - 3
        n_extra = 10 if m_idx < 2 else 9
        mine = sorted(e for e, m in assignment.items() if m == manager_id)
        extras.update(mine[:n_extra])
    assert len(extras) == 56, len(extras)
    return extras


def build_orders_and_contracts(
    customers: list[dict], products: list[dict], campaigns: list[dict],
    assignment: dict[int, int],
) -> tuple[list[dict], list[dict], dict[int, dict]]:
    """生成 864 订单、约 560 合同（1:1），返回订单、合同、辅助元数据。"""
    assert len(customers) == 72 and len(products) == 8 and len(campaigns) == 54
    customer_by_id = {c["id"]: c for c in customers}
    product_by_id = {p["id"]: p for p in products}
    campaign_by_id = {c["id"]: c for c in campaigns}
    campaigns_by_region: dict[str, list[dict]] = defaultdict(list)
    for c in campaigns:
        campaigns_by_region[c["region"]].append(c)

    special_info = all_doc_seed_info()
    special_customers = set(special_info)
    renewal_enterprises = set(_choose_renewal_enterprises(customers, special_customers))
    extras = _choose_extra8_enterprises(assignment)

    # 先按企业生成 12 个槽位的订单骨架（dates/term/product/slot 角色）。
    orders: list[dict] = []
    contract_meta: dict[int, dict] = {}  # order_id -> {contract_no,start,end,amount,role,special}
    next_order_id = 0
    for eid in range(1, 73):
        rng = rng_for("order", eid)
        target_approved = 8 if eid in extras else 7
        special = eid in special_info
        renewal = eid in renewal_enterprises

        slots: list[dict] = [None] * 12  # type: ignore[list-item]

        # 1) 早鸟合同槽：所有企业都有，7 月第二周就生效，保证票单能关联到生效合同。
        if special:
            early_slot = 1
        else:
            early_slot = 0

        def early_contract(order_day: date) -> tuple[date, date]:
            start = order_day + timedelta(days=rng.randint(2, 4))
            return start, add_months(start, 24) - timedelta(days=1)

        # 续约对：slot 0=早鸟（12 月期），slot 1=原合同到期后 1–12 天内下单的新合同。
        if renewal:
            early_day = EARLY_ORDER_DATES[0] + timedelta(days=rng.randint(0, 4))
            early_start = early_day + timedelta(days=rng.randint(2, 4))
            early_end = add_months(early_start, 12) - timedelta(days=1)
            renew_day = early_end + timedelta(days=rng.randint(1, 12))
            renew_start = renew_day + timedelta(days=rng.randint(2, 5))
            renew_end = add_months(renew_start, 12) - timedelta(days=1)
            slots[0] = {"ordered_date": early_day, "term_months": 12, "contract_start": early_start,
                        "contract_end": early_end, "role": "renewal_first"}
            slots[1] = {"ordered_date": renew_day, "term_months": 12, "contract_start": renew_start,
                        "contract_end": renew_end, "role": "renewal_second"}
        elif not special:
            # 普通企业的早鸟槽 = slot 0（24 月期，覆盖整个窗口）。
            day = EARLY_ORDER_DATES[0] + timedelta(days=rng.randint(0, 4))
            cs, ce = early_contract(day)
            slots[0] = {"ordered_date": day, "term_months": 24, "contract_start": cs,
                        "contract_end": ce, "role": "early"}
        else:
            day = EARLY_ORDER_DATES[0] + timedelta(days=rng.randint(0, 4))
            cs, ce = early_contract(day)
            slots[1] = {"ordered_date": day, "term_months": 24, "contract_start": cs,
                        "contract_end": ce, "role": "early"}

        # 2) 文档锚点主合同槽 slot 0（24 家客户）：日期/金额/合同号固定，不随通用规则。
        if special:
            info = special_info[eid]
            seed_start = info["start"]
            seed_end = info["end"]
            max_delta = max(1, (seed_start - WINDOW_START_DATE).days)
            delta = min(rng.randint(2, 8), max_delta)
            order_day = seed_start - timedelta(days=delta)
            if order_day < WINDOW_START_DATE:
                order_day = WINDOW_START_DATE
            slots[0] = {"ordered_date": order_day, "term_months": None,
                        "contract_start": seed_start, "contract_end": seed_end,
                        "role": "special", "special": info}

        # 3) 其余槽位：从 2025-07-20 至 as_of 之间均匀随机（独立种子）。
        term_pattern = [12, 24, 12, 36, 12, 6, 18, 12, 24, 12, 6, 12]
        for s in range(12):
            if slots[s] is not None:
                continue
            day = WINDOW_START_DATE + timedelta(days=rng.randint(19, (AS_OF - WINDOW_START_DATE).days))
            term = term_pattern[s]
            start = day + timedelta(days=rng.randint(2, 8))
            if start > AS_OF:
                start = AS_OF
            end = add_months(start, term) - timedelta(days=1)
            slots[s] = {"ordered_date": day, "term_months": term, "contract_start": start,
                        "contract_end": end, "role": "generic"}

        # 4) 选商品：为 OFF_SALE 产品只在 2025 年 12 月 31 日前下单（之后换到在售产品）。
        for s in range(12):
            base_pid = 1 + ((eid * 3 + s * 5) % 8)
            if base_pid in OFF_SALE_PRODUCTS and slots[s]["ordered_date"] > date(2025, 12, 31):
                base_pid = 1 + ((base_pid + 1) % 8)
                while base_pid in OFF_SALE_PRODUCTS:
                    base_pid = 1 + (base_pid % 8)
            slots[s]["product_id"] = base_pid

        # 5) 批准槽位：special / renewal / early 必批；再随机补到每家 7 或 8 个。
        required: set[int] = {0}
        if special:
            required |= {0, 1}
        if renewal:
            required |= {0, 1}
        if "early" in slots[0]["role"]:
            required.add(0)
        # 普通企业 required 只需 0（早鸟）；特殊企业需 0+1；续约需 0+1。
        required = {s for s in range(12) if slots[s]["role"] in ("special", "early", "renewal_first", "renewal_second")}
        other = [s for s in range(12) if s not in required]
        rng.shuffle(other)
        approved_slots = set(required) | set(other[: max(0, target_approved - len(required))])
        assert len(approved_slots) == target_approved, (eid, len(approved_slots), target_approved, required)

        for s in range(12):
            next_order_id += 1
            slot = slots[s]
            ordered_at = _time_on_day(rng, slot["ordered_date"], 9, 18)
            if ordered_at > WINDOW_END_DT:
                ordered_at = WINDOW_END_DT
            is_approved = s in approved_slots
            if is_approved:
                status = "APPROVED"
            else:
                status = None  # 下面全局补齐 PENDING/REJECTED/CANCELLED
            quantity = 1 if slot["role"] == "special" else rng.randint(1, 30)
            version = 1 if is_approved else 0
            updated_at = ordered_at + timedelta(days=rng.randint(0, 2), hours=rng.randint(0, 8))
            if updated_at > WINDOW_END_DT:
                updated_at = WINDOW_END_DT
            order = {
                "id": next_order_id,
                "order_no": f"SO-{next_order_id:06d}",
                "enterprise_id": eid,
                "product_id": slot["product_id"],
                "manager_id": assignment[eid],
                "campaign_id": None,
                "quantity": quantity,
                "total_amount": None,
                "version": version,
                "status": status,
                "ordered_at": dt_str(ordered_at),
                "updated_at": dt_str(updated_at),
                "_slot": s,
                "_role": slot["role"],
                "_term_months": slot["term_months"],
                "_contract_start": slot["contract_start"],
                "_contract_end": slot["contract_end"],
                "_special": slot.get("special"),
                "_approved": is_approved,
            }
            orders.append(order)
            if is_approved:
                contract_meta[next_order_id] = {
                    "order_id": next_order_id, "enterprise_id": eid,
                    "start": slot["contract_start"], "end": slot["contract_end"],
                    "role": slot["role"], "special": slot.get("special"),
                }
    assert next_order_id == 864 and len(orders) == 864
    assert sum(1 for o in orders if o["_approved"]) == 560, sum(1 for o in orders if o["_approved"])

    # 6) 给未批槽位补 PENDING/REJECTED/CANCELLED（全量精确配额），并更新 version/updated_at。
    non_approved = [o for o in orders if not o["_approved"]]
    assert len(non_approved) == 304
    status_pool = (["PENDING_APPROVAL"] * 112 + ["REJECTED"] * 96 + ["CANCELLED"] * 96)
    rng_status = rng_for("order-status")
    rng_status.shuffle(status_pool)
    for i, o in enumerate(non_approved):
        o["status"] = status_pool[i]
        if o["status"] == "CANCELLED":
            o["version"] = 2
        elif o["status"] == "PENDING_APPROVAL":
            o["version"] = 0
        else:
            o["version"] = 1
        # pending 的 updated_at 与下单时间相同，其余加一点
        if o["status"] != "PENDING_APPROVAL":
            base = datetime.strptime(o["ordered_at"], "%Y-%m-%d %H:%M:%S")
            upd = min(base + timedelta(days=1, hours=2), WINDOW_END_DT)
            o["updated_at"] = dt_str(upd)

    # 7) 活动关联：只在同区域且下单时间落在 ENDED/ACTIVE 活动期的订单里选。
    candidates: list[tuple[int, list[dict]]] = []
    for o in orders:
        region = customer_by_id[o["enterprise_id"]]["region"]
        t = datetime.strptime(o["ordered_at"], "%Y-%m-%d %H:%M:%S")
        cs = [c for c in campaigns_by_region[region]
              if c["status"] in ("ENDED", "ACTIVE")
              and datetime.strptime(c["start_at"], "%Y-%m-%d %H:%M:%S") <= t <= datetime.strptime(c["end_at"], "%Y-%m-%d %H:%M:%S")]
        if cs:
            candidates.append((o["id"], cs))
    assert len(candidates) >= 518, f"只有 {len(candidates)} 个活动候选订单，达不到 50–70% 有活动订单"
    order_by_id = {o["id"]: o for o in orders}
    chosen: dict[int, int] = {}
    # 先保证每个非 DRAFT 活动至少 1 个链接（该活动候选里按哈希序取第一个未占用的）。
    used_orders: set[int] = set()
    candidate_ids = {oid for oid, _ in candidates}
    for c in campaigns:
        if c["status"] == "DRAFT":
            continue
        cand = [oid for oid, cs in candidates if oid not in used_orders and any(x["id"] == c["id"] for x in cs)]
        assert cand, f"活动 {c['id']} 没有任何候选订单"
        pick = min(cand, key=lambda oid: hashlib.sha256(f"{RANDOM_SEED}:link:{oid}:{c['id']}".encode()).hexdigest())
        chosen[pick] = c["id"]
        used_orders.add(pick)
    # 再按哈希序补到 518 单（= 864 的 59.95%）。
    rest = sorted((oid for oid in candidate_ids if oid not in used_orders),
                  key=lambda oid: hashlib.sha256(f"{RANDOM_SEED}:order-link:{oid}".encode()).hexdigest())
    for oid in rest[: 518 - len(chosen)]:
        cs = dict(candidates)[oid]
        chosen[oid] = cs[hashlib.sha256(f"{RANDOM_SEED}:pick:{oid}".encode()).digest()[0] % len(cs)]["id"]
        used_orders.add(oid)
    assert len(chosen) == 518
    for oid, cid in chosen.items():
        order_by_id[oid]["campaign_id"] = cid
    linked_rate = len(chosen) / 864
    assert 0.5 <= linked_rate <= 0.7, linked_rate

    # 8) 计算金额（种子订单金额固定；其余按 月价×月数×数量×折扣）。
    for o in orders:
        if o["_special"] is not None:
            o["total_amount"] = money(o["_special"]["amount"])
            continue
        price = product_by_id[o["product_id"]]["monthly_price"]
        base = price * o["_term_months"] * o["quantity"]
        factor = Decimal("1.00")
        if o["campaign_id"] is not None:
            dr = campaign_by_id[o["campaign_id"]]["discount_rate"]
            if dr is not None:
                factor = Decimal(dr)
        o["total_amount"] = money(base * factor)
        assert o["total_amount"] > 0

    # 9) 生成合同时的通用编号/状态；先建候选，再挑选部分未来到期的通用合同为 TERMINATED。
    contracts: list[dict] = []
    next_contract_id = 0
    generic_no = 100000
    for o in orders:
        if not o["_approved"]:
            continue
        next_contract_id += 1
        meta = contract_meta[o["id"]]
        start: date = meta["start"]
        end: date = meta["end"]
        if o["_special"] is not None:
            contract_no = o["_special"]["contract_no"]
            amount = money(o["_special"]["amount"])
            assert start == o["_special"]["start"] and end == o["_special"]["end"], (o["id"], start, end)
            assert amount == o["total_amount"], (o["id"], amount, o["total_amount"])
            contract = {
                "id": next_contract_id, "contract_no": contract_no, "order_id": o["id"],
                "enterprise_id": o["enterprise_id"], "start_date": date_str(start),
                "end_date": date_str(end), "amount": amount, "status": None,
                "_role": meta["role"], "_special": True,
            }
        else:
            generic_no += 1
            contract_no = f"CT-{generic_no:06d}"
            amount = money(o["total_amount"])
            contract = {
                "id": next_contract_id, "contract_no": contract_no, "order_id": o["id"],
                "enterprise_id": o["enterprise_id"], "start_date": date_str(start),
                "end_date": date_str(end), "amount": amount, "status": None,
                "_role": meta["role"], "_special": False,
            }
        if end < AS_OF:
            contract["status"] = "EXPIRED"
        else:
            contract["status"] = "ACTIVE"
        contracts.append(contract)
    assert next_contract_id == 560

    # 10) 选 TERMINATED：只挑非早鸟、非锚点的未来到期通用合同；避免早鸟合同被终止导致工单无约可挂。
    eligible = [c for c in contracts if c["status"] == "ACTIVE" and not c["_special"]
                and c["_role"] not in ("early", "renewal_first") and c["_role"] != "renewal_second"]
    eligible_sorted = sorted(eligible, key=lambda c: hashlib.sha256(
        f"{RANDOM_SEED}:terminate:{c['contract_no']}".encode()).hexdigest())
    n_term = max(1, len(eligible) // 9)
    for c in eligible_sorted[:n_term]:
        c["status"] = "TERMINATED"

    for c in contracts:
        c.pop("_role", None)
        c.pop("_special", None)
    # 清理订单内部辅助字段（保留给 metrics 的查询需要的字段在外部组装）。
    for o in orders:
        for k in ("_term_months", "_contract_start", "_contract_end", "_special", "_approved", "_role", "_slot"):
            o.pop(k, None)

    meta_out = {c["id"]: c for c in contracts}
    return orders, contracts, meta_out


# ---------------------------------------------------------------------------
# 工单 / 满意度
# ---------------------------------------------------------------------------

_TITLES = {
    "CLOUD": ["云主机无法启动", "云主机访问超时", "云数据库连接数告警", "云主机磁盘空间不足", "数据库备份任务失败",
              "云主机扩容后网络异常", "云主机登录认证失败", "云资源监控数据缺失"],
    "IOT": ["设备批量离线", "设备心跳异常", "固件升级失败", "设备数据上报缺失", "边缘网关频繁重启",
            "传感器数据漂移", "设备接入认证失败", "设备影子同步延迟"],
    "NETWORK": ["专线链路抖动", "VPN 无法连接", "跨区域访问间歇失败", "DNS 解析超时", "出口带宽利用率过高",
                "SD-WAN 路由异常", "网络丢包率升高", "防火墙策略未生效"],
    "ACCOUNT": ["账号被锁定", "单点登录配置失败", "权限组同步异常", "新增操作员账号", "密码策略无法修改",
                "角色权限缺失", "登录验证码收不到", "审计日志无法导出"],
}
_DESCRIPTIONS = {
    "CLOUD": ["生产环境云主机出现间歇性无法启动，业务页面返回 502。", "云数据库连接池告警，部分查询响应明显变慢。",
              "云主机磁盘使用率持续升高，已接近阈值。", "云资源监控面板缺少最近数小时的数据。"],
    "IOT": ["现场设备批量离线，边缘网关仍可访问。", "设备心跳上报间隔异常，部分设备数据缺失。",
            "批量固件升级任务长时间停留在进行中。", "设备影子与平台数据不一致，需要核对同步。"],
    "NETWORK": ["分支之间的专线链路出现间歇性丢包。", "远程办公 VPN 无法建立连接，错误提示超时。",
                "跨区域访问偶发失败，需要协助定位路由。", "SD-WAN 策略调整后部分流量路径异常。"],
    "ACCOUNT": ["企业管理员账号被锁定，无法登录管理控制台。", "单点登录配置后登录跳转异常。",
                "新增操作员账号后权限组未同步。", "角色权限调整后部分菜单无法访问。"],
}
_COMMENTS = {
    1: ["问题长期未解决，体验很差，希望尽快整改。", "多次反馈仍未解决，严重影响使用。"],
    2: ["处理时间偏长，问题仍有反复。", "响应及时但根因未彻底解决。"],
    3: ["问题已解决，但处理时间偏长。", "整体可以，希望后续响应更快。"],
    4: ["处理及时，问题已解决，满意。", "反馈后工程师很快定位并解决。"],
    5: ["响应迅速，处理专业，非常满意。", "服务态度很好，问题一次性解决。"],
}


def build_tickets_and_satisfaction(
    customers: list[dict], contracts: list[dict],
) -> tuple[list[dict], list[dict]]:
    by_enterprise: dict[int, list[dict]] = defaultdict(list)
    for c in contracts:
        by_enterprise[c["enterprise_id"]].append(c)
    for cid in by_enterprise:
        by_enterprise[cid].sort(key=lambda x: (x["start_date"], x["id"]))

    tickets: list[dict] = []
    satisfactions: list[dict] = []
    sat_id = 0
    ticket_id = 0
    hours_by_priority = {"URGENT": 4, "HIGH": 8, "NORMAL": 24, "LOW": 48}

    for eid in range(1, 73):
        rng = rng_for("ticket", eid)
        categories = ["CLOUD", "IOT", "NETWORK", "ACCOUNT"] * 6
        priorities = ["LOW", "NORMAL", "HIGH", "URGENT"] * 6
        statuses = ["CLOSED"] * 13 + ["RESOLVED"] * 6 + ["IN_PROGRESS"] * 3 + ["OPEN"] * 2
        rng.shuffle(categories)
        rng.shuffle(priorities)
        rng.shuffle(statuses)
        resolved_idx = [i for i, s in enumerate(statuses) if s in ("RESOLVED", "CLOSED")]
        rng.shuffle(resolved_idx)
        breach_set = set(resolved_idx[:4])  # 每家企业 19 个已解决/关闭工单中固定 4 个超期 -> 整体 288/1368 = 21.05%

        enterprise_tickets: list[dict] = []
        for i in range(24):
            ticket_id += 1
            category = categories[i]
            priority = priorities[i]
            status = statuses[i]
            if status in ("RESOLVED", "CLOSED"):
                created = _random_datetime(rng, TICKET_START_DT, datetime(2026, 9, 15, 23, 59, 59))
            else:
                created = _random_datetime(rng, TICKET_START_DT, WINDOW_END_DT)
            deadline = created + timedelta(hours=hours_by_priority[priority])
            resolved_at = None
            if status in ("RESOLVED", "CLOSED"):
                if i in breach_set:
                    resolved_at = deadline + timedelta(minutes=rng.randint(25, 900))
                else:
                    window = max(30, int((deadline - created).total_seconds() // 60))
                    resolved_at = created + timedelta(minutes=rng.randint(max(10, window // 10), max(11, (window * 9) // 10)))
                if resolved_at > WINDOW_END_DT:
                    resolved_at = WINDOW_END_DT
            # 合同关联：优先当天有效的非终止合同；无则 NULL（应为少数，<5%）。
            cdate = created.date()
            active = [c for c in by_enterprise[eid]
                      if c["status"] != "TERMINATED" and c["start_date"] <= date_str(cdate) <= c["end_date"]]
            if active:
                c = active[(i + eid) % len(active)]
                contract_id = c["id"]
            else:
                contract_id = None
            assignee_id = 9 + ((eid + i * 5) % 6)
            created_by = 15 if eid % 2 == 1 else 16
            version = {"OPEN": 0, "IN_PROGRESS": 1, "RESOLVED": 2, "CLOSED": 3}[status]
            updated_at = resolved_at if resolved_at is not None else min(created + timedelta(hours=rng.randint(0, 12)), WINDOW_END_DT)
            title = _TITLES[category][(eid + i * 3) % len(_TITLES[category])]
            desc = _DESCRIPTIONS[category][(eid + i * 5) % len(_DESCRIPTIONS[category])]
            ticket = {
                "id": ticket_id,
                "ticket_no": f"TK-{ticket_id:06d}",
                "enterprise_id": eid,
                "contract_id": contract_id,
                "created_by": created_by,
                "assignee_id": assignee_id,
                "category": category,
                "priority": priority,
                "title": title,
                "description": desc,
                "status": status,
                "version": version,
                "sla_deadline": dt_str(deadline),
                "resolved_at": dt_str(resolved_at) if resolved_at else None,
                "created_at": dt_str(created),
                "updated_at": dt_str(updated_at),
            }
            tickets.append(ticket)
            enterprise_tickets.append(ticket)

        closed = [t for t in enterprise_tickets if t["status"] == "CLOSED"]
        assert len(closed) == 13
        rated = rng.sample(closed, 10)  # 每企业 13 个 CLOSED 中 10 个有评价 → 720/936 = 76.9%
        score_pool = [1, 2, 2, 3, 3, 4, 4, 4, 5, 5]
        rng.shuffle(score_pool)
        for t, score in zip(rated, score_pool):
            sat_id += 1
            resolved = datetime.strptime(t["resolved_at"], "%Y-%m-%d %H:%M:%S")
            created = resolved + timedelta(hours=rng.randint(12, 98), minutes=rng.randint(0, 59))
            if created > WINDOW_END_DT:
                created = WINDOW_END_DT
            if created <= resolved:
                created = resolved + timedelta(minutes=5)
            satisfactions.append({
                "id": sat_id,
                "ticket_id": t["id"],
                "score": score,
                "comment": _COMMENTS[score][(sat_id + eid) % len(_COMMENTS[score])],
                "created_at": dt_str(created),
            })

    assert ticket_id == 1728 and sat_id == 720
    return tickets, satisfactions


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_core() -> dict[str, list[dict]]:
    customers = build_customers()
    products = build_products()
    users = build_users()
    assignment_rows, assignment = build_assignments(customers)
    campaigns, _ = build_campaigns()
    leads = build_leads(assignment)
    orders, contracts, _contracts_by_id = build_orders_and_contracts(customers, products, campaigns, assignment)
    tickets, satisfactions = build_tickets_and_satisfaction(customers, contracts)
    return {
        "enterprise_customer": customers,
        "product_package": products,
        "marketing_campaign": campaigns,
        "user_account": users,
        "user_role": [{"user_id": 1, "role_code": "OPS_ADMIN"}, {"user_id": 2, "role_code": "OPS_ADMIN"}],
        "customer_manager_assignment": assignment_rows,
        "sales_lead": leads,
        "sales_order": orders,
        "service_contract": contracts,
        "service_ticket": tickets,
        "ticket_satisfaction": satisfactions,
    }
