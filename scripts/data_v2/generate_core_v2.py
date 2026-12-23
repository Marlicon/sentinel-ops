"""sentinelops_data_v2 基础世界生成（无机制注入）。

规模（>= 交接书 §3.2 建议下限，最终含注入增量）：
  144 客户（6×6×4）/ 8 产品 / 72 活动 / 864 线索 / 2,880 订单 / 1,728 合同 /
  5,760 工单 / 2,304 条满意度 / 10 指标（由 data_v1.metrics_v1.build_metric_rows 同口径重算）。
合同文本层（24 文档 / 37 版本 / 5,151 条款 等）原样复制 v1.1。

v1.1 仅被只读读取：
  - 客户 1..72 / 产品 8 / 用户账号 16 / user_role 2 的身份数据（保证原合同文档仍可 join）；
  - 24 份文档合同（contract_document.contract_no）在 v2 service_contract 中保留同号、同企业、同金额/日期；
  - contract_document/version/clause/sla_term/penalty_tier 五表整表原样复制。
旧 v1.1 的指标/异常 ground truth 一律不复用。
"""

from __future__ import annotations

import calendar
import random
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from . import (
    AS_OF_DATE, BLOCK_DAYS, CELL_COUNT, DIFFICULTY_TIERS, FIRST_BLOCK_START, INDUSTRIES,
)

ROOT = Path(__file__).resolve().parents[2]
V1_SQLITE = ROOT / "data" / "baseline_v1" / "sentinelops_data_v1.sqlite"
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

AS_OF = date.fromisoformat(AS_OF_DATE)
WINDOW_START_DATE = date(2025, 7, 1)
WINDOW_START_DT = datetime(2025, 7, 1, 0, 0, 0)
WINDOW_END_DT = datetime(2026, 9, 30, 23, 59, 59)
SEED = 20261221

from . import REGIONS  # noqa: E402
LEAD_SOURCES = ["WEB_CAMPAIGN", "PARTNER", "EXHIBITION", "REFERRAL", "OUTBOUND"]
LEAD_STAGE_BASE = ["NEW", "QUALIFIED", "PROPOSAL", "WON", "LOST", "PROPOSAL"]
TICKET_CATEGORIES = ["CLOUD", "IOT", "NETWORK", "ACCOUNT"]
TICKET_PRIORITIES = ["LOW", "NORMAL", "HIGH", "URGENT"]
TICKET_STATUSES = ["OPEN", "IN_PROGRESS", "RESOLVED", "CLOSED"]
SLA_HOURS = {"URGENT": 4, "HIGH": 8, "NORMAL": 24, "LOW": 48}

# 14 个“主 case block”窗口：b -> [window_start_date, window_end_date]
# block b 的基线窗口为 [start_b - 26, start_b - 1]；b=0 的基线在 2025-07-02..2025-07-27。
BLOCK_STARTS: list[date] = [
    date.fromisoformat(FIRST_BLOCK_START) + timedelta(days=BLOCK_DAYS * b) for b in range(16)
]


def rng_for(*parts: object) -> random.Random:
    return random.Random(":".join([str(SEED), *map(str, parts)]))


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


def _random_datetime(rng: random.Random, start: datetime, end: datetime) -> datetime:
    span = int((end - start).total_seconds())
    return start + timedelta(seconds=rng.randint(0, max(0, span)))


def _time_on_day(rng: random.Random, day: date, start_hour: int = 9, end_hour: int = 18) -> datetime:
    return datetime.combine(day, time(0, 0)) + timedelta(
        hours=rng.randint(start_hour, end_hour - 1), minutes=rng.randint(0, 59), seconds=rng.randint(0, 59)
    )


def block_window(block: int) -> tuple[datetime, datetime, datetime, datetime]:
    """返回 (window_start, window_end, baseline_start, baseline_end) — 含首尾的 datetime。"""
    start_d = BLOCK_STARTS[block]
    end_d = start_d + timedelta(days=BLOCK_DAYS - 1)
    base_start_d = start_d - timedelta(days=BLOCK_DAYS)
    base_end_d = start_d - timedelta(days=1)
    return (
        datetime.combine(start_d, time(0, 0, 0)), datetime.combine(end_d, time(23, 59, 59)),
        datetime.combine(base_start_d, time(0, 0, 0)), datetime.combine(base_end_d, time(23, 59, 59)),
    )


def _read_v1_table(con: sqlite3.Connection, table: str) -> list[dict]:
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]


def _load_v1_rows() -> dict[str, list[dict]]:
    if not V1_SQLITE.exists():
        raise FileNotFoundError(f"v2 requires read-only v1.1 baseline: {V1_SQLITE}")
    con = sqlite3.connect(str(V1_SQLITE))
    try:
        out = {}
        for t in ("enterprise_customer", "product_package", "user_account", "user_role",
                  "contract_document", "contract_version", "contract_clause", "contract_sla_term",
                  "contract_penalty_tier"):
            out[t] = _read_v1_table(con, t)
        out["doc_service_contract"] = [dict(r) for r in con.execute(
            "SELECT s.* FROM service_contract s JOIN contract_document d ON d.contract_no=s.contract_no "
            "ORDER BY s.contract_no")]
        return out
    finally:
        con.close()


def build_customers(v1_rows: list[dict]) -> list[dict]:
    old = {int(r["id"]): dict(r) for r in v1_rows}
    assert len(old) == 72 and set(old) == set(range(1, 73))
    counts = Counter((r["industry"], r["region"]) for r in old.values())
    assert all(counts[(i, r)] == 2 for r in REGIONS for i in INDUSTRIES), counts
    nxt = 73
    for region in REGIONS:
        for industry in INDUSTRIES:
            while counts[(industry, region)] < 4:
                old[nxt] = {
                    "id": nxt, "enterprise_name": f"客户企业{nxt:02d}",
                    "credit_code": f"91440000MASK{nxt:04d}X", "industry": industry, "region": region,
                    "status": "ACTIVE", "created_at": "2025-07-01 00:00:00", "updated_at": "2025-07-01 00:00:00",
                }
                counts[(industry, region)] += 1
                nxt += 1
    assert nxt == 145 and len(old) == 144
    assert all(counts[(i, r)] == 4 for r in REGIONS for i in INDUSTRIES)
    return [old[i] for i in range(1, 145)]


def build_products(v1_rows: list[dict]) -> list[dict]:
    rows = []
    for r in sorted(v1_rows, key=lambda x: int(x["id"])):
        r = dict(r)
        r["monthly_price"] = Decimal(str(r["monthly_price"]))
        rows.append(r)
    assert len(rows) == 8
    return rows


def build_users_and_roles(v1_rows: list[dict], role_rows: list[dict]) -> tuple[list[dict], list[dict]]:
    return [dict(r) for r in sorted(v1_rows, key=lambda x: int(x["id"]))], [dict(r) for r in role_rows]


def build_assignments(customers: list[dict]) -> tuple[list[dict], dict[int, int]]:
    """144 客户分给 6 位客户经理（manager_id=3..8），每位 24 家。"""
    mapping: dict[int, int] = {}
    for i, c in enumerate(sorted(customers, key=lambda x: int(x["id"]))):
        mapping[int(c["id"])] = 3 + (i % 6)
    assert all(v == 24 for v in Counter(mapping.values()).values())
    rows = [{"enterprise_id": eid, "manager_id": mapping[eid], "assigned_at": "2025-07-05 09:30:00"}
            for eid in range(1, 145)]
    return rows, mapping


# ---------------------------------------------------------------------------
# 活动 / 线索
# ---------------------------------------------------------------------------

_ENDED_STARTS = [
    "2025-07-01", "2025-08-20", "2025-10-08", "2025-11-25", "2026-01-12",
    "2026-03-01", "2026-04-18", "2026-06-05", "2026-07-22",
]
_ENDED_LENGTHS = [45, 42, 40, 44, 42, 43, 40, 42, 38]
_TYPE_CN = {"DISCOUNT": "折扣", "COUPON": "优惠券", "REFERRAL": "推荐"}
_CAMPAIGN_TYPES = ["DISCOUNT", "COUPON", "REFERRAL"]


def build_campaigns() -> list[dict]:
    rows: list[dict] = []
    for r_idx, region in enumerate(REGIONS):
        shift = r_idx % 3
        for i in range(12):
            if i < 9:
                status = "ENDED"
                st_d = date.fromisoformat(_ENDED_STARTS[i]) + timedelta(days=shift)
                en_d = st_d + timedelta(days=_ENDED_LENGTHS[i] - 1)
                if en_d > date(2026, 8, 31):
                    en_d = date(2026, 8, 31)
                st = datetime.combine(st_d, time(0, 0, 0))
                en = datetime.combine(en_d, time(23, 59, 59))
            elif i < 11:
                status = "ACTIVE"
                st = datetime(2026, 8, 20 if i == 9 else 9, 5, 0, 0) + timedelta(days=shift)
                en = datetime(2026, 9, 30, 23, 59, 59)
            else:
                status = "DRAFT"
                st = datetime(2026, 9, 10, 0, 0, 0) + timedelta(days=shift)
                en = datetime(2026, 9, 30, 23, 59, 59)
            if st < WINDOW_START_DT:
                st = WINDOW_START_DT
            if en > WINDOW_END_DT:
                en = WINDOW_END_DT
            cid = r_idx * 12 + i + 1
            ctype = _CAMPAIGN_TYPES[(r_idx + i) % 3]
            if ctype == "DISCOUNT":
                discount = Decimal("0.80") + Decimal("0.02") * ((r_idx + i) % 6)
            elif ctype == "COUPON":
                discount = Decimal("0.75") + Decimal("0.02") * ((r_idx + 2 * i) % 6)
            else:
                discount = None
            created = st - timedelta(days=10 + (i + r_idx) % 5)
            rows.append({
                "id": cid,
                "campaign_name": f"{region}{st.year}年{st.month:02d}月{_TYPE_CN[ctype]}客户经营活动{i + 1:02d}",
                "campaign_type": ctype, "region": region, "discount_rate": discount,
                "start_at": dt_str(st), "end_at": dt_str(en), "status": status,
                "created_by": 1 + ((r_idx + i) % 2), "created_at": dt_str(created),
            })
    assert len(rows) == 72 and Counter(r["status"] for r in rows) == Counter({"ENDED": 54, "ACTIVE": 12, "DRAFT": 6})
    return rows


_CONTACT_NAMES = [
    "张伟", "李娜", "王强", "刘洋", "陈杰", "杨帆", "赵敏", "黄磊", "周颖", "吴迪",
    "徐静", "孙浩", "马超", "朱琳", "胡军", "郭静", "何勇", "高艳", "林涛", "罗丹",
    "郑凯", "梁敏", "谢东", "宋佳",
]


def build_leads(assignment: dict[int, int]) -> list[dict]:
    rows: list[dict] = []
    lid = 0
    for eid in range(1, 145):
        rng = rng_for("lead", eid)
        stages = LEAD_STAGE_BASE[eid % 6:] + LEAD_STAGE_BASE[:eid % 6]
        for k in range(6):
            lid += 1
            stage = stages[k]
            created = _random_datetime(rng, datetime(2025, 7, 5, 9, 0), datetime(2026, 9, 15, 18, 0))
            updated = created + timedelta(days=rng.randint(1, 14), hours=rng.randint(0, 10))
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
            rows.append({
                "id": lid, "enterprise_id": eid, "manager_id": assignment[eid],
                "source": LEAD_SOURCES[(eid * 3 + k * 2) % len(LEAD_SOURCES)],
                "contact_name": _CONTACT_NAMES[(lid * 3 + eid) % len(_CONTACT_NAMES)],
                "contact_phone": f"13{8 + (lid % 2)}{lid:08d}",
                "stage": stage,
                "next_follow_up_at": dt_str(next_follow) if next_follow else None,
                "created_at": dt_str(created), "updated_at": dt_str(updated),
            })
    assert lid == 864 and len(rows) == 864
    return rows


# ---------------------------------------------------------------------------
# 订单 / 合同
# ---------------------------------------------------------------------------

TERM_PATTERN = [12, 24, 12, 6, 12, 18, 12, 36, 12, 24, 12, 6, 18, 12, 12, 24, 12, 36, 12, 12]
_NON_APPROVED_POOL = ["PENDING_APPROVAL"] * 576 + ["REJECTED"] * 288 + ["CANCELLED"] * 288


def build_orders_and_contracts(
    customers: list[dict], products: list[dict], campaigns: list[dict], assignment: dict[int, int],
    v1_docs: list[dict],
) -> tuple[list[dict], list[dict], dict]:
    product_by_id = {int(p["id"]): p for p in products}
    camp_by_region: dict[str, list[dict]] = defaultdict(list)
    for c in campaigns:
        camp_by_region[c["region"]].append(c)
    doc_by_ent: dict[int, dict] = {int(d["enterprise_id"]): d for d in v1_docs}
    assert len(doc_by_ent) == 24 and len(v1_docs) == 24
    special_customers = set(doc_by_ent)
    protected_contract_nos = {d["contract_no"] for d in v1_docs}
    protected_order_ids: set[int] = set()

    orders: list[dict] = []
    contracts: list[dict] = []
    nonapproved_ids: list[int] = []
    next_order_id = 0
    next_contract_id = 0
    generic_contract_seq = 0
    contracts_by_ent: dict[int, list[dict]] = defaultdict(list)
    rng_status = rng_for("order-status-v2")
    status_pool = list(_NON_APPROVED_POOL)
    rng_status.shuffle(status_pool)
    status_pos = 0

    for eid in range(1, 145):
        rng = rng_for("order-v2", eid)
        cust = customers[eid - 1]
        region = cust["region"]
        is_special = eid in special_customers
        generic_n = 19 if is_special else 20
        approved_n_generic = 11 if is_special else 12
        approved_slots = set(rng.sample(range(generic_n), approved_n_generic))

        # 20 笔/客户：先放 doc anchor（如有）再放通用单；所有日期都在窗口内（end 可跨年）
        if is_special:
            doc = doc_by_ent[eid]
            start_d = date.fromisoformat(doc["start_date"])
            max_delta = max(1, (start_d - WINDOW_START_DATE).days)
            delta = min(rng.randint(1, 4), max_delta)
            od = start_d - timedelta(days=delta)
            if od < WINDOW_START_DATE:
                od = WINDOW_START_DATE
            ordered_dt = _time_on_day(rng, od, 9, 17)
            if ordered_dt > WINDOW_END_DT:
                ordered_dt = WINDOW_END_DT
            next_order_id += 1
            oid = next_order_id
            o = {
                "id": oid, "order_no": f"SO-{oid:06d}", "enterprise_id": eid,
                "product_id": 1 + ((eid * 5 + 3) % 8), "manager_id": assignment[eid], "campaign_id": None,
                "quantity": 1, "total_amount": money(doc["amount"]), "version": 1, "status": "APPROVED",
                "ordered_at": dt_str(ordered_dt),
                "updated_at": dt_str(min(ordered_dt + timedelta(days=1), WINDOW_END_DT)),
            }
            orders.append(o)
            protected_order_ids.add(oid)
            next_contract_id += 1
            c = {
                "id": next_contract_id, "contract_no": doc["contract_no"], "order_id": oid,
                "enterprise_id": eid, "start_date": doc["start_date"], "end_date": doc["end_date"],
                "amount": money(doc["amount"]), "status": doc["status"],
            }
            contracts.append(c)
            contracts_by_ent[eid].append(c)

        for k in range(generic_n):
            # 均匀铺在窗口的 2025-07-01..2026-09-10；每个客户都有早/中/晚期的单
            span_days = (AS_OF - timedelta(days=20) - WINDOW_START_DATE).days
            frac = (k + rng.random()) / generic_n
            od = WINDOW_START_DATE + timedelta(days=min(span_days, int(frac * span_days)))
            ordered_dt = _time_on_day(rng, od, 9, 18)
            approved = k in approved_slots
            pid = 1 + ((eid * 7 + k * 3 + rng.randrange(3)) % 8)
            term = TERM_PATTERN[k % len(TERM_PATTERN)]
            qty = rng.randint(1, 25)
            campaign_id = None
            candidates = [
                c for c in camp_by_region[region]
                if c["status"] in ("ENDED", "ACTIVE") and c["start_at"] <= dt_str(ordered_dt) <= c["end_at"]
            ]
            if candidates and rng.random() < 0.55:
                c = rng.choice(candidates)
                campaign_id = int(c["id"])
            factor = Decimal("1.00")
            if campaign_id is not None:
                dr = next(c for c in campaigns if int(c["id"]) == campaign_id)["discount_rate"]
                if dr is not None:
                    factor = Decimal(str(dr))
            price = Decimal(str(product_by_id[pid]["monthly_price"]))
            total = money(price * term * qty * factor)
            next_order_id += 1
            oid = next_order_id
            o = {
                "id": oid, "order_no": f"SO-{oid:06d}", "enterprise_id": eid,
                "product_id": pid, "manager_id": assignment[eid], "campaign_id": campaign_id,
                "quantity": qty, "total_amount": total, "version": 1 if approved else 0,
                "status": "APPROVED" if approved else None,
                "ordered_at": dt_str(ordered_dt),
                "updated_at": dt_str(min(ordered_dt + timedelta(days=rng.randint(0, 2), hours=rng.randint(0, 10)), WINDOW_END_DT)),
            }
            if not approved:
                o["status"] = status_pool[status_pos]
                status_pos += 1
                if o["status"] == "CANCELLED":
                    o["version"] = 2
                elif o["status"] == "PENDING_APPROVAL":
                    o["version"] = 0
                nonapproved_ids.append(oid)
            orders.append(o)
            if approved:
                start_d = od + timedelta(days=rng.randint(1, 7))
                if start_d > AS_OF:
                    start_d = AS_OF
                end_d = add_months(start_d, term) - timedelta(days=1)
                next_contract_id += 1
                generic_contract_seq += 1
                cno = f"CT-3{generic_contract_seq:05d}"
                if end_d < AS_OF:
                    status = "EXPIRED"
                else:
                    status = "ACTIVE"
                    # 基线里就有少量 TERMINATED（不是机制注入）；约 5% 的原本未来到期合同
                    if rng_for("terminate-base", cno).random() < 0.045:
                        status = "TERMINATED"
                c = {
                    "id": next_contract_id, "contract_no": cno, "order_id": oid,
                    "enterprise_id": eid, "start_date": date_str(start_d), "end_date": date_str(end_d),
                    "amount": total, "status": status,
                }
                contracts.append(c)
                contracts_by_ent[eid].append(c)

    assert status_pos == len(status_pool), status_pos
    assert next_order_id == 2880 and len(orders) == 2880
    assert next_contract_id == 1728 and len(contracts) == 1728
    assert sum(1 for o in orders if o["status"] == "APPROVED") == 1728
    assert all(o["status"] is not None for o in orders)
    # contract_no 与 v1.1 24 份文档一一对齐、无重号
    assert len({c["contract_no"] for c in contracts}) == 1728
    assert protected_contract_nos <= {c["contract_no"] for c in contracts}
    # 1:1 order/contract
    by_order = defaultdict(list)
    for c in contracts:
        by_order[c["order_id"]].append(c)
    assert all(len(v) == 1 for v in by_order.values())
    assert {o["id"] for o in orders if o["status"] == "APPROVED"} == set(by_order)
    assert all(o["enterprise_id"] == next(c for c in contracts if c["order_id"] == o["id"])["enterprise_id"] for o in orders if o["status"] == "APPROVED")

    # 供注入模块使用：按企业分组 & 保护 ID
    meta = {
        "doc_contract_nos": sorted(protected_contract_nos),
        "doc_enterprises": sorted(special_customers),
        "protected_contract_nos": protected_contract_nos,
        "protected_order_ids": protected_order_ids,
        "contracts_by_ent": dict(contracts_by_ent),
    }
    return orders, contracts, meta


def contract_orders_lookup(core: dict) -> dict:
    orders = {int(o["id"]): o for o in core["sales_order"]}
    contracts = {int(c["id"]): c for c in core["service_contract"]}
    products = {int(p["id"]): p for p in core["product_package"]}
    out = {}
    for c in core["service_contract"]:
        o = orders[int(c["order_id"])]
        out[int(c["id"])] = {
            "product_code": products[int(o["product_id"])]["product_code"],
            "product_id": int(o["product_id"]), "order": o, "contract": c,
        }
    return out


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
    1: ["问题长期未解决，体验很差，希望尽快整改。", "多次反馈仍未解决，严重影响使用。", "没有实际处理结果，非常失望。"],
    2: ["处理时间偏长，问题仍有反复。", "响应及时但根因未彻底解决。", "反馈后仍出现类似问题。"],
    3: ["问题已解决，但处理时间偏长。", "整体可以，希望后续响应更快。", "结果一般，等待时间略久。"],
    4: ["处理及时，问题已解决，满意。", "反馈后工程师很快定位并解决。", "处理过程清晰，体验不错。"],
    5: ["响应迅速，处理专业，非常满意。", "服务态度很好，问题一次性解决。", "解决很及时，值得信赖。"],
}


def _ticket_rows_for_base(core: dict, contracts_lookup: dict) -> None:
    pass


def build_tickets_and_satisfaction(core: dict) -> tuple[list[dict], list[dict], dict]:
    """基于既有 customers / contracts / orders 生成 5,760 工单与 2,304 条满意度。"""
    customers = core["enterprise_customer"]
    orders = {int(o["id"]): o for o in core["sales_order"]}
    contracts = core["service_contract"]
    contracts_by_ent: dict[int, list[dict]] = defaultdict(list)
    for c in contracts:
        contracts_by_ent[int(c["enterprise_id"])].append(c)
    for eid in contracts_by_ent:
        contracts_by_ent[eid].sort(key=lambda x: (x["start_date"], int(x["id"])))
    cid_to_product: dict[int, str] = {}
    for c in contracts:
        o = orders[int(c["order_id"])]
        pid = int(o["product_id"])
        cid_to_product[int(c["id"])] = next(p["product_code"] for p in core["product_package"] if int(p["id"]) == pid)

    def pick_contract(eid: int, day: date, rng: random.Random) -> dict:
        cands = [c for c in contracts_by_ent[eid] if c["status"] != "TERMINATED"
                 and c["start_date"] <= date_str(day) <= c["end_date"]]
        if not cands:
            cands = [c for c in contracts_by_ent[eid] if c["status"] != "TERMINATED"] or contracts_by_ent[eid]
        return rng.choice(cands)

    tickets: list[dict] = []
    sats: list[dict] = []
    tid = 0
    sid = 0
    for eid in range(1, 145):
        rng = rng_for("ticket-v2", eid)
        categories = TICKET_CATEGORIES * 10
        priorities = TICKET_PRIORITIES * 10
        statuses = ["CLOSED"] * 22 + ["RESOLVED"] * 10 + ["IN_PROGRESS"] * 5 + ["OPEN"] * 3
        rng.shuffle(categories); rng.shuffle(priorities); rng.shuffle(statuses)
        resolved_idx = [i for i, s in enumerate(statuses) if s in ("RESOLVED", "CLOSED")]
        rng.shuffle(resolved_idx)
        breach_set = set(resolved_idx[:6])  # 6/32 = 18.75% 基线超期
        ent_tickets: list[dict] = []
        for i in range(40):
            tid += 1
            category = categories[i]; priority = priorities[i]; status = statuses[i]
            if status in ("RESOLVED", "CLOSED"):
                created = _random_datetime(rng, datetime(2025, 7, 15, 0, 0), datetime(2026, 9, 12, 23, 59, 59))
            else:
                created = _random_datetime(rng, datetime(2025, 7, 15, 0, 0), WINDOW_END_DT)
            deadline = created + timedelta(hours=SLA_HOURS[priority])
            resolved_at = None
            if status in ("RESOLVED", "CLOSED"):
                if i in breach_set:
                    resolved_at = deadline + timedelta(minutes=rng.randint(20, 600))
                else:
                    span_minutes = max(30, int((deadline - created).total_seconds() // 60))
                    resolved_at = created + timedelta(minutes=rng.randint(max(10, span_minutes // 10), max(11, (span_minutes * 9) // 10)))
                if resolved_at > WINDOW_END_DT:
                    resolved_at = WINDOW_END_DT
            contract = pick_contract(eid, created.date(), rng)
            assignee = 9 + ((eid + i * 5) % 6)
            created_by = 15 if eid % 2 == 1 else 16
            version = {"OPEN": 0, "IN_PROGRESS": 1, "RESOLVED": 2, "CLOSED": 3}[status]
            updated_at = resolved_at if resolved_at is not None else min(created + timedelta(hours=rng.randint(0, 12)), WINDOW_END_DT)
            title = _TITLES[category][(eid + i * 3) % len(_TITLES[category])]
            desc = _DESCRIPTIONS[category][(eid + i * 5) % len(_DESCRIPTIONS[category])]
            t = {
                "id": tid, "ticket_no": f"TK-{tid:06d}", "enterprise_id": eid,
                "contract_id": int(contract["id"]), "created_by": created_by, "assignee_id": assignee,
                "category": category, "priority": priority, "title": title, "description": desc,
                "status": status, "version": version, "sla_deadline": dt_str(deadline),
                "resolved_at": dt_str(resolved_at) if resolved_at else None,
                "created_at": dt_str(created), "updated_at": dt_str(updated_at),
            }
            tickets.append(t); ent_tickets.append(t)
        closed = [t for t in ent_tickets if t["status"] == "CLOSED"]
        assert len(closed) == 22
        rated = rng.sample(closed, 16)
        score_pool = [1, 2, 2, 2, 3, 3, 3, 4, 4, 4, 4, 4, 5, 5, 5, 5]  # 均分 3.25
        rng.shuffle(score_pool)
        for t, score in zip(rated, score_pool):
            sid += 1
            resolved = datetime.strptime(t["resolved_at"], "%Y-%m-%d %H:%M:%S")
            created = resolved + timedelta(hours=rng.randint(12, 96), minutes=rng.randint(0, 59))
            if created > WINDOW_END_DT:
                created = WINDOW_END_DT
            if created <= resolved:
                created = resolved + timedelta(minutes=5)
            sats.append({
                "id": sid, "ticket_id": t["id"], "score": score,
                "comment": _COMMENTS[score][(sid + eid) % len(_COMMENTS[score])],
                "created_at": dt_str(created),
            })
    assert tid == 5760 and sid == 2304
    return tickets, sats, {"contract_product_code": cid_to_product}


def build_contract_layer(v1_rows: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """原样复制 v1.1 的 5 张合同文档/条款表（返回新列表）。"""
    out = {}
    for name in ("contract_document", "contract_version", "contract_clause", "contract_sla_term", "contract_penalty_tier"):
        rows = []
        for r in v1_rows[name]:
            r = dict(r)
            for k in ("confidence", "value_num", "availability_min", "availability_max", "reduction_pct"):
                if k in r and r[k] is not None and not isinstance(r[k], str):
                    r[k] = str(r[k])
            rows.append(r)
        out[name] = rows
    assert len(out["contract_document"]) == 24 and len(out["contract_version"]) == 37 and len(out["contract_clause"]) == 5151
    return out


def build_base_world() -> dict:
    """生成 144 客户基础世界，返回 core dict（18 表; agent_metric_daily 暂未计算）。"""
    v1 = _load_v1_rows()
    rows = v1
    customers = build_customers(rows["enterprise_customer"])
    products = build_products(rows["product_package"])
    users, roles = build_users_and_roles(rows["user_account"], rows["user_role"])
    assignments, assignment = build_assignments(customers)
    campaigns = build_campaigns()
    leads = build_leads(assignment)
    orders, contracts, om = build_orders_and_contracts(customers, products, campaigns, assignment, rows["doc_service_contract"])
    core: dict = {
        "enterprise_customer": customers,
        "product_package": products,
        "marketing_campaign": campaigns,
        "user_account": users,
        "user_role": roles,
        "customer_manager_assignment": assignments,
        "sales_lead": leads,
        "sales_order": orders,
        "service_contract": contracts,
    }
    tickets, sats, tmeta = build_tickets_and_satisfaction(core)
    core["service_ticket"] = tickets
    core["ticket_satisfaction"] = sats
    core.update(build_contract_layer(rows))
    core["_meta"] = {
        "manager_by_enterprise": assignment,
        "protected_contract_nos": set(om["protected_contract_nos"]),
        "protected_order_ids": set(om["protected_order_ids"]),
        "doc_enterprises": om["doc_enterprises"],
        "next_ticket_id": max(int(t["id"]) for t in tickets) + 1,
        "next_satisfaction_id": max(int(s["id"]) for s in sats) + 1,
        "next_order_id": max(int(o["id"]) for o in orders) + 1,
        "next_contract_id": max(int(c["id"]) for c in contracts) + 1,
        "next_generic_contract_seq": 1 + sum(1 for c in contracts if str(c["contract_no"]).startswith("CT-3")),
        "next_lead_id": max(int(l["id"]) for l in leads) + 1,
        "next_campaign_id": max(int(c["id"]) for c in campaigns) + 1,
    }
    return core


def add_contract_pair(core: dict, *, eid: int, ordered_at: datetime, start: datetime | date,
                      end: datetime | date, amount: Decimal, status: str = "ACTIVE",
                      product_id: int | None = None, campaign_id: int | None = None) -> tuple[dict, dict]:
    """注入用：新增一笔 APPROVED 订单 + 对应 1:1 合同（写回 core 并按需更新 _meta）。"""
    meta = core["_meta"]
    oid = meta["next_order_id"]; meta["next_order_id"] += 1
    cid = meta["next_contract_id"]; meta["next_contract_id"] += 1
    seq = meta["next_generic_contract_seq"]; meta["next_generic_contract_seq"] += 1
    manager = meta["manager_by_enterprise"][eid]
    if product_id is None:
        product_id = 1 + ((eid * 7 + oid) % 8)
    ordered = ordered_at.date() if isinstance(ordered_at, datetime) else ordered_at
    st = start.date() if isinstance(start, datetime) else start
    en = end.date() if isinstance(end, datetime) else end
    total = money(amount)
    order = {
        "id": oid, "order_no": f"SO-{oid:06d}", "enterprise_id": eid, "product_id": product_id,
        "manager_id": manager, "campaign_id": campaign_id, "quantity": 1, "total_amount": total,
        "version": 1, "status": "APPROVED", "ordered_at": dt_str(ordered_at if isinstance(ordered_at, datetime) else datetime.combine(ordered, time(9, 0))),
        "updated_at": dt_str(min(datetime.combine(ordered, time(18, 0)) + timedelta(days=1), WINDOW_END_DT)),
    }
    contract = {
        "id": cid, "contract_no": f"CT-3{seq:05d}", "order_id": oid, "enterprise_id": eid,
        "start_date": date_str(st), "end_date": date_str(en), "amount": total, "status": status,
    }
    core["sales_order"].append(order)
    core["service_contract"].append(contract)
    return order, contract


def add_campaign(core: dict, *, region: str, ctype: str = "DISCOUNT", start_at: datetime,
                 end_at: datetime, status: str = "ENDED", discount_rate: Decimal | None = None,
                 name: str | None = None) -> dict:
    meta = core["_meta"]
    cid = meta["next_campaign_id"]; meta["next_campaign_id"] += 1
    if name is None:
        name = f"{region}{start_at.year}年{start_at.month:02d}月客户经营活动{cid:02d}"
    row = {
        "id": cid, "campaign_name": name, "campaign_type": ctype, "region": region,
        "discount_rate": discount_rate, "start_at": dt_str(start_at), "end_at": dt_str(end_at),
        "status": status, "created_by": 1 + (cid % 2),
        "created_at": dt_str(max(WINDOW_START_DT, start_at - timedelta(days=10))),
    }
    core["marketing_campaign"].append(row)
    return row


def add_ticket(core: dict, *, eid: int, created_at: datetime, status: str = "CLOSED",
               category: str = "IOT", priority: str = "NORMAL", assignee_id: int = 9,
               title: str | None = None, description: str | None = None,
               contract_id: int | None = None, resolved_at: datetime | None = None,
               sla_deadline: datetime | None = None, score: int | None = None,
               comment: str | None = None) -> dict:
    """注入用：新增一张工单（可带满意度）并写回 core。"""
    meta = core["_meta"]
    tid = meta["next_ticket_id"]; meta["next_ticket_id"] += 1
    if contract_id is None:
        # 由调用方保证；这里兜底选择该企业任意非 TERMINATED 合同
        cands = [c for c in core["service_contract"] if int(c["enterprise_id"]) == eid and c["status"] != "TERMINATED"]
        contract_id = int(cands[0]["id"]) if cands else int(core["service_contract"][0]["id"])
    if sla_deadline is None:
        sla_deadline = created_at + timedelta(hours=SLA_HOURS[priority])
    if title is None:
        title = _TITLES[category][(tid + eid) % len(_TITLES[category])]
    if description is None:
        description = _DESCRIPTIONS[category][(tid + eid) % len(_DESCRIPTIONS[category])]
    version = {"OPEN": 0, "IN_PROGRESS": 1, "RESOLVED": 2, "CLOSED": 3}[status]
    if status in ("RESOLVED", "CLOSED") and resolved_at is None:
        resolved_at = min(created_at + timedelta(hours=2), WINDOW_END_DT)
    if status not in ("RESOLVED", "CLOSED"):
        resolved_at = None
    updated_at = resolved_at if resolved_at is not None else min(created_at + timedelta(hours=1), WINDOW_END_DT)
    t = {
        "id": tid, "ticket_no": f"TK-{tid:06d}", "enterprise_id": eid, "contract_id": contract_id,
        "created_by": 15 if eid % 2 == 1 else 16, "assignee_id": assignee_id,
        "category": category, "priority": priority, "title": title, "description": description,
        "status": status, "version": version, "sla_deadline": dt_str(sla_deadline),
        "resolved_at": dt_str(resolved_at) if resolved_at else None,
        "created_at": dt_str(created_at), "updated_at": dt_str(updated_at),
    }
    core["service_ticket"].append(t)
    if score is not None:
        if status != "CLOSED":
            raise ValueError("satisfaction only on CLOSED ticket")
        add_satisfaction(core, ticket=t, score=score, comment=comment)
    return t


def add_satisfaction(core: dict, *, ticket: dict, score: int, comment: str | None = None,
                     created_at: datetime | None = None) -> dict:
    meta = core["_meta"]
    sid = meta["next_satisfaction_id"]; meta["next_satisfaction_id"] += 1
    if created_at is None:
        resolved = datetime.strptime(ticket["resolved_at"], "%Y-%m-%d %H:%M:%S")
        created_at = min(resolved + timedelta(hours=24), WINDOW_END_DT)
    if comment is None:
        comment = _COMMENTS[score][(sid + int(ticket["id"])) % len(_COMMENTS[score])]
    s = {"id": sid, "ticket_id": int(ticket["id"]), "score": score, "comment": comment,
         "created_at": dt_str(created_at)}
    core["ticket_satisfaction"].append(s)
    return s


def add_lead(core: dict, *, eid: int, source: str, stage: str, created_at: datetime) -> dict:
    meta = core["_meta"]
    lid = meta["next_lead_id"]; meta["next_lead_id"] += 1
    updated = min(created_at + timedelta(days=3), WINDOW_END_DT)
    nf = None if stage in ("WON", "LOST") else min(created_at + timedelta(days=7), WINDOW_END_DT)
    row = {
        "id": lid, "enterprise_id": eid, "manager_id": meta["manager_by_enterprise"][eid],
        "source": source, "contact_name": _CONTACT_NAMES[lid % len(_CONTACT_NAMES)],
        "contact_phone": f"13{8 + (lid % 2)}{lid:08d}", "stage": stage,
        "next_follow_up_at": dt_str(nf) if nf else None,
        "created_at": dt_str(created_at), "updated_at": dt_str(updated),
    }
    core["sales_lead"].append(row)
    return row


def core_table_counts(core: dict) -> dict[str, int]:
    return {k: len(v) for k, v in core.items() if isinstance(v, list) and not k.startswith("_")}
