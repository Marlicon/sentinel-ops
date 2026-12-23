"""生成 lite 模式 SQLite 快照、运行态异常与带 ground truth 的评测事件。

来源：项目一 business-schema.sql / gateway-seed.sql 的表结构与 4 个基础指标，
按 L0 决策 8 扩展指标目录（4→10）、演示种子与 5 类根因 × 9 变体异常。
输出：
  data/snapshot.db          业务表 + 指标目录 + 日粒度指标观测
  data/anomaly_events.jsonl 标注版异常事件（评测/门禁/语料构建使用，含 ground_truth）
  data/runtime_anomalies.jsonl 运行态异常事件（无 ground_truth/leakage_group）
  data/metric_catalog.json  指标目录（供 API 与语料构建消费）

运行：python scripts/generate_snapshot.py

数据层三条硬约束（违反任一条，跨环节跳转先验在数据层就无法验证）：
  ① 切片必须可区分：每个原子业务单元有独立基线，不能所有切片同值；
  ② 维度必须真物化：metric_daily 的每个维度列都要有值，指标目录声明的维度
     与快照物化的维度必须一致；
  ③ 异常必须落在 scope 切片上：注入只改 scope 命中的切片，其余切片保持基线，
     否则下钻永远收敛不到具体维度值。
"""

from __future__ import annotations

import json
import random
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
SEED = 20261209
DAYS = 540  # 18 个月日粒度

REGIONS = ["华南", "华东", "华北", "西南", "华中"]
INDUSTRIES = ["制造", "金融", "政务", "医疗", "教育", "物流"]
# 产品线与工单类目同源：工单侧 category 与订单侧 product 的对应关系是
# 「跨子树跳转」能被数据验证的前提，产品 category 必须落在 TICKET_CATEGORIES 内。
PRODUCTS = [
    ("IOT-BASE", "物联网基础套件", "IOT"),
    ("IOT-PRO", "物联网高级套件", "IOT"),
    ("CLOUD-ECS", "云主机套餐", "CLOUD"),
    ("CLOUD-DB", "云数据库套餐", "CLOUD"),
    ("NET-VPN", "企业专线 VPN", "NETWORK"),
    ("NET-SDWAN", "SD-WAN 专线", "NETWORK"),
    ("ACC-IAM", "账号与权限管理", "ACCOUNT"),
    ("ACC-SSO", "单点登录套件", "ACCOUNT"),
]
CAMPAIGN_TYPES = ["DISCOUNT", "COUPON", "REFERRAL"]
TICKET_CATEGORIES = ["IOT", "CLOUD", "NETWORK", "ACCOUNT"]
PRIORITIES = ["LOW", "NORMAL", "HIGH", "URGENT"]
AGENT_IDS = list(range(7, 13))  # user_account 中 SERVICE_AGENT 的 id

# 5 类根因族 × 9 变体，覆盖 L0 §4.4 的全部 5 条变体轴
VARIANT_SPECS = [
    ("V01", "dimension_mask", "single_region", "easy"),
    ("V02", "dimension_mask", "multi_region", "medium"),
    ("V03", "companion_noise", "one_noise", "medium"),
    ("V04", "companion_noise", "two_noise", "hard"),
    ("V05", "precedent_availability", "similar_only", "medium"),
    ("V06", "precedent_availability", "no_precedent", "hard"),
    ("V07", "propagation_depth", "two_hop", "medium"),
    ("V08", "propagation_depth", "three_hop", "hard"),
    ("V09", "window_overlap", "partial_overlap", "hard"),
]

# 根因族定义：指标、方向、跳转路径、责任人、SOP、现象模板
# direction=-1 表示指标下降（活动到期/满意度下滑/合同到期），+1 表示上升。
# 症状文本与注入方向必须一致，否则模型读到的现象与查到的数据互相矛盾。
ROOT_CAUSES = {
    "FIRMWARE_ONBOARDING": {
        "metric": "ticket_count",
        "direction": 1,
        "label": "FIRMWARE_RELEASE_WITH_ONBOARDING_WAVE",
        "text": "固件版本发布叠加新客户集中上线，IOT 类工单激增并沿 SLA 向满意度传导",
        "path": ["ticket.category", "product", "campaign", "service_ticket.description"],
        "owner": "service-ops",
        "sop": "SOP-FIRMWARE-ROLLBACK",
        "scope": {"category": "IOT", "region": "华南"},
        "symptom": "{region} 大区 IOT 工单连续 3 日高于基线，SLA 超期率同步上升",
        "jump": {"from": "ticket", "to": "order", "trigger": "IOT 类 + 新客户集中上线", "evidence": "campaign 活动到期"},
        "anchor_region": "华南",
    },
    "CAMPAIGN_EXPIRY": {
        "metric": "sales_order_count",
        "direction": -1,
        "label": "CAMPAIGN_END_WITHOUT_RENEWAL",
        "text": "促销活动到期未续接，线索转化断档导致订单量下滑",
        "path": ["order", "campaign", "lead", "contract"],
        "owner": "sales-ops",
        "sop": "SOP-CAMPAIGN-HANDOFF",
        "scope": {"campaign_type": "DISCOUNT", "region": "华东"},
        "symptom": "{region} 订单量在活动结束后回落，线索阶段停留于 PROPOSAL",
        "jump": {"from": "order", "to": "campaign", "trigger": "活动到期", "evidence": "campaign.end_at"},
        "anchor_region": "华东",
    },
    "SLA_BREACH": {
        "metric": "ticket_sla_breach_rate",
        "direction": 1,
        "label": "ASSIGNEE_CAPACITY_OVERFLOW",
        "text": "客服人力分配失衡导致高优先级工单 SLA 超期",
        "path": ["ticket.priority", "ticket.assignee_id", "service_ticket.sla_deadline"],
        "owner": "service-ops",
        "sop": "SOP-SLA-REASSIGN",
        "scope": {"priority": "HIGH", "region": "华北"},
        "symptom": "{region} 高优先级工单 SLA 超期率突增，个别客服在手工单积压",
        "jump": {"from": "ticket", "to": "user_account", "trigger": "高优先级工单聚集", "evidence": "assignee_id 分布"},
    },
    "SATISFACTION_DROP": {
        "metric": "ticket_satisfaction_avg",
        "direction": -1,
        "label": "RESOLUTION_QUALITY_DECLINE",
        "text": "重复报障与一次性解决率下降导致满意度评分走低",
        "path": ["ticket.category", "ticket_satisfaction", "contract"],
        "owner": "service-ops",
        "sop": "SOP-SATISFACTION-RECOVERY",
        "scope": {"category": "NETWORK", "region": "西南"},
        "symptom": "{region} 网络类工单满意度均分连续下滑，重复报障比例上升",
        "jump": {"from": "ticket", "to": "satisfaction", "trigger": "重复报障", "evidence": "ticket_satisfaction.comment"},
    },
    "CONTRACT_RISK": {
        "metric": "active_contract_amount",
        "direction": -1,
        "label": "CONTRACT_EXPIRY_WITHOUT_RENEWAL",
        "text": "合同集中到期未启动续约，存量合同金额下降",
        "path": ["contract", "order", "campaign", "renewal"],
        "owner": "contract-ops",
        "sop": "SOP-CONTRACT-RENEWAL",
        "scope": {"region": "华中"},
        "symptom": "{region} 有效合同金额在到期窗口后下降，续约动作未启动",
        "jump": {"from": "contract", "to": "order", "trigger": "合同集中到期", "evidence": "service_contract.end_date"},
    },
}

DDL = """
CREATE TABLE enterprise_customer (
  id INTEGER PRIMARY KEY, enterprise_name TEXT NOT NULL, credit_code TEXT NOT NULL,
  industry TEXT NOT NULL, region TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ACTIVE',
  created_at TEXT NOT NULL
);
CREATE TABLE user_account (
  id INTEGER PRIMARY KEY, enterprise_id INTEGER, username TEXT NOT NULL,
  display_name TEXT NOT NULL, role_code TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ACTIVE'
);
CREATE TABLE customer_manager_assignment (
  enterprise_id INTEGER NOT NULL, manager_id INTEGER NOT NULL,
  PRIMARY KEY (enterprise_id, manager_id)
);
CREATE TABLE product_package (
  id INTEGER PRIMARY KEY, product_code TEXT NOT NULL, product_name TEXT NOT NULL,
  category TEXT NOT NULL, monthly_price REAL NOT NULL, status TEXT NOT NULL DEFAULT 'ON_SALE'
);
CREATE TABLE marketing_campaign (
  id INTEGER PRIMARY KEY, campaign_name TEXT NOT NULL, campaign_type TEXT NOT NULL,
  region TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE sales_lead (
  id INTEGER PRIMARY KEY, enterprise_id INTEGER NOT NULL, manager_id INTEGER NOT NULL,
  source TEXT NOT NULL, stage TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE sales_order (
  id INTEGER PRIMARY KEY, order_no TEXT NOT NULL, enterprise_id INTEGER NOT NULL,
  product_id INTEGER NOT NULL, manager_id INTEGER NOT NULL, campaign_id INTEGER,
  quantity INTEGER NOT NULL, total_amount REAL NOT NULL, status TEXT NOT NULL,
  ordered_at TEXT NOT NULL
);
CREATE TABLE service_contract (
  id INTEGER PRIMARY KEY, contract_no TEXT NOT NULL, order_id INTEGER NOT NULL,
  enterprise_id INTEGER NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
  amount REAL NOT NULL, status TEXT NOT NULL
);
CREATE TABLE service_ticket (
  id INTEGER PRIMARY KEY, ticket_no TEXT NOT NULL, enterprise_id INTEGER NOT NULL,
  contract_id INTEGER, assignee_id INTEGER, category TEXT NOT NULL, priority TEXT NOT NULL,
  title TEXT NOT NULL, description TEXT NOT NULL, status TEXT NOT NULL,
  sla_deadline TEXT NOT NULL, resolved_at TEXT, created_at TEXT NOT NULL
);
CREATE TABLE ticket_satisfaction (
  id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL, score INTEGER NOT NULL,
  comment TEXT, created_at TEXT NOT NULL
);
CREATE TABLE metric_definition (
  metric_id TEXT PRIMARY KEY, domain TEXT NOT NULL, metric_name TEXT NOT NULL,
  business_definition TEXT NOT NULL, grain TEXT NOT NULL, time_dimension TEXT NOT NULL,
  allowed_dimensions TEXT NOT NULL, allowed_filters TEXT NOT NULL,
  owner TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE metric_daily (
  id INTEGER PRIMARY KEY AUTOINCREMENT, metric_id TEXT NOT NULL, stat_date TEXT NOT NULL,
  region TEXT, industry TEXT, category TEXT, product_code TEXT, campaign_id INTEGER,
  priority TEXT, assignee_id INTEGER,
  value REAL NOT NULL, anomaly_case_id TEXT,
  UNIQUE (metric_id, stat_date, region, industry, category, product_code, campaign_id, priority, assignee_id)
);
CREATE INDEX idx_metric_daily_lookup ON metric_daily(metric_id, stat_date);
CREATE INDEX idx_metric_daily_case ON metric_daily(anomaly_case_id);
"""

# (metric_id, domain, 中文名, 口径, 粒度, 时间维, 物化维度, 允许过滤, owner, 聚合方式)
# allowed_dimensions 与快照物化维度严格一致：目录声明但未物化的维度会让模型
# 照着能力发现去分组、然后拿到全 NULL 的分组键。
TICKET_DIMS = ["region", "industry", "category", "priority", "assignee_id", "product"]
ORDER_DIMS = ["region", "industry", "product", "campaign"]
CUSTOMER_DIMS = ["region", "industry"]

METRICS = [
    ("sales_order_count", "SALES", "销售订单数", "按时间统计企业销售订单数量", "一条销售订单", "ordered_at", ORDER_DIMS, ["region", "industry"], "sales-ops", "sum"),
    ("sales_amount_by_product", "SALES", "产品订单金额", "按产品统计订单金额", "一条销售订单", "ordered_at", ORDER_DIMS, ["region", "industry"], "sales-ops", "sum"),
    ("ticket_count", "SERVICE", "服务工单数", "按时间统计服务工单数量", "一条服务工单", "created_at", TICKET_DIMS, ["region", "category", "priority"], "service-ops", "sum"),
    ("active_contract_amount", "CONTRACT", "有效合同金额", "统计有效合同金额", "一份服务合同", "start_date", CUSTOMER_DIMS, ["region", "industry"], "contract-ops", "sum"),
    ("ticket_sla_breach_rate", "SERVICE", "SLA超期率", "统计 SLA 超期工单占比", "一条服务工单", "created_at", TICKET_DIMS, ["region", "category", "priority"], "service-ops", "avg"),
    ("ticket_satisfaction_avg", "SERVICE", "工单满意度均分", "统计工单满意度均分", "一条满意度评价", "created_at", TICKET_DIMS, ["region", "category"], "service-ops", "avg"),
    ("contract_expiring_amount", "CONTRACT", "到期合同金额", "统计 30 日内到期合同金额", "一份服务合同", "end_date", CUSTOMER_DIMS, ["region"], "contract-ops", "sum"),
    ("lead_conversion_rate", "SALES", "线索转化率", "统计线索转化率", "一条销售线索", "created_at", CUSTOMER_DIMS, ["region", "industry"], "sales-ops", "avg"),
    ("renewal_amount", "CONTRACT", "续约金额", "统计续约合同金额", "一份续约合同", "start_date", CUSTOMER_DIMS, ["region"], "contract-ops", "sum"),
    ("ticket_backlog_count", "SERVICE", "工单积压量", "统计未关闭工单积压量", "一条服务工单", "created_at", TICKET_DIMS, ["region", "category", "priority"], "service-ops", "sum"),
]

METRIC_NAME = {m[0]: m[2] for m in METRICS}
METRIC_AGG = {m[0]: m[9] for m in METRICS}
METRIC_DIMS = {m[0]: m[6] for m in METRICS}

# 活动排期：每个大区 9 档，55 天一档（30 天活动期 + 25 天归属尾窗），首尾相接无空档
CAMPAIGN_SLOTS = 9
CAMPAIGN_SPACING = 55
CAMPAIGN_ACTIVE = 30
CAMPAIGN_TAIL = 25
CAMPAIGN_REGION_OFFSET = 6


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def date_only(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d")


# ---------- 业务实体 ----------


def enterprise_profile(eid: int) -> dict:
    """企业 → 区域/行业/在售产品/服务专员/工单优先级。

    切片全部由真实实体派生，而不是维度笛卡尔积：笛卡尔积会产生大量业务上不存在
    的组合，行数爆炸且每格都是噪声。
    """
    idx = eid - 1
    products = [PRODUCTS[idx % len(PRODUCTS)], PRODUCTS[(idx + 3) % len(PRODUCTS)]]
    return {
        "id": eid,
        "region": REGIONS[idx % len(REGIONS)],
        "industry": INDUSTRIES[idx % len(INDUSTRIES)],
        "products": products,
        "assignee_id": AGENT_IDS[idx % len(AGENT_IDS)],
        "priorities": [PRIORITIES[idx % 4], PRIORITIES[(idx + 2) % 4]],
        "manager_id": (idx % 6) + 1,
    }


def build_campaigns(start: datetime) -> list[dict]:
    """每大区 9 档活动；华东全部为 DISCOUNT，对应 CAMPAIGN_EXPIRY 的 scope。"""
    campaigns = []
    cid = 1
    for r_idx, region in enumerate(REGIONS):
        for slot in range(CAMPAIGN_SLOTS):
            begin = start + timedelta(days=r_idx * CAMPAIGN_REGION_OFFSET + slot * CAMPAIGN_SPACING)
            end = begin + timedelta(days=CAMPAIGN_ACTIVE)
            ctype = "DISCOUNT" if region == "华东" else CAMPAIGN_TYPES[(slot + r_idx) % 3]
            campaigns.append({
                "id": cid,
                "name": f"{region}活动{slot + 1:02d}",
                "type": ctype,
                "region": region,
                "start_at": begin,
                "end_at": end,
                "status": "ENDED",
                # 活动只覆盖两个产品：异常必须落在活动覆盖的产品上，
                # 否则「按 campaign 下钻」永远收敛不到具体活动。
                "product_idx": {(2 * slot) % len(PRODUCTS), (2 * slot + 1) % len(PRODUCTS)},
            })
            cid += 1
    return campaigns


def campaign_index(campaigns: list[dict]) -> dict[tuple[str, int], list[dict]]:
    index: dict[tuple[str, int], list[dict]] = {}
    for c in campaigns:
        for pidx in c["product_idx"]:
            index.setdefault((c["region"], pidx), []).append(c)
    return index


def attribute_campaign(index: dict, region: str, product_idx: int, day: int) -> int:
    """订单切片在第 day 天归属哪个活动。

    归属窗口 = 活动期 + 结束后尾窗：活动到期后订单仍归属该活动但量级回落，
    「按 campaign 分组」才能看到具体哪个活动掉了。
    """
    cands = index.get((region, product_idx), [])
    active = [c for c in cands if c["start_day"] <= day < c["end_day"] + CAMPAIGN_TAIL]
    if active:
        return max(active, key=lambda c: c["start_day"])["id"]
    past = [c for c in cands if c["start_day"] <= day]
    if past:
        return max(past, key=lambda c: c["start_day"])["id"]
    return min(cands, key=lambda c: c["start_day"])["id"]


def seed_dimensions(
    conn: sqlite3.Connection, rnd: random.Random, start: datetime, campaigns: list[dict]
) -> None:
    """写入企业、人员、产品、活动与分配关系。"""
    for eid in range(1, 25):
        profile = enterprise_profile(eid)
        conn.execute(
            "INSERT INTO enterprise_customer VALUES (?,?,?,?,?,?,?)",
            (
                eid, f"客户企业{eid:02d}", f"91440000MASK{eid:04d}X",
                profile["industry"], profile["region"], "ACTIVE", iso(start),
            ),
        )
    managers = [f"客户经理{i + 1}" for i in range(6)]
    agents = [f"客服{i + 1}" for i in range(6)]
    for idx, name in enumerate(managers + agents, start=1):
        role = "CUSTOMER_MANAGER" if idx <= 6 else "SERVICE_AGENT"
        conn.execute(
            "INSERT INTO user_account VALUES (?,?,?,?,?,?)",
            (idx, None, f"user_{idx:03d}", name, role, "ACTIVE"),
        )
    for eid in range(1, 25):
        conn.execute(
            "INSERT INTO customer_manager_assignment VALUES (?,?)",
            (eid, enterprise_profile(eid)["manager_id"]),
        )
    for idx, (code, name, category) in enumerate(PRODUCTS, start=1):
        conn.execute(
            "INSERT INTO product_package VALUES (?,?,?,?,?,?)",
            (idx, code, name, category, round(rnd.uniform(800, 9000), 2), "ON_SALE"),
        )
    for c in campaigns:
        conn.execute(
            "INSERT INTO marketing_campaign VALUES (?,?,?,?,?,?,?)",
            (c["id"], c["name"], c["type"], c["region"], iso(c["start_at"]), iso(c["end_at"]), c["status"]),
        )


def seed_business_records(
    conn: sqlite3.Connection, rnd: random.Random, start: datetime, campaigns: list[dict]
) -> dict[int, list[int]]:
    """补齐订单与合同，让工单的 contract_id 与订单侧维度有真实来源。

    返回 enterprise_id → contract_id 列表，供工单注入引用。
    """
    index = campaign_index(campaigns)
    order_id = 0
    contract_id = 0
    contracts: dict[int, list[int]] = {}
    for eid in range(1, 25):
        profile = enterprise_profile(eid)
        for slot, (code, _name, _cat) in enumerate(profile["products"]):
            pidx = next(i for i, p in enumerate(PRODUCTS) if p[0] == code)
            order_id += 1
            ordered = start + timedelta(days=rnd.randint(0, 60))
            campaign = attribute_campaign(index, profile["region"], pidx, (ordered - start).days)
            conn.execute(
                "INSERT INTO sales_order VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    order_id, f"SO-{order_id:05d}", eid, pidx + 1, profile["manager_id"], campaign,
                    rnd.randint(1, 40), round(rnd.uniform(20000, 400000), 2), "COMPLETED", iso(ordered),
                ),
            )
            contract_id += 1
            begin = ordered + timedelta(days=rnd.randint(1, 20))
            conn.execute(
                "INSERT INTO service_contract VALUES (?,?,?,?,?,?,?,?)",
                (
                    contract_id, f"CT-{contract_id:05d}", order_id, eid,
                    date_only(begin), date_only(begin + timedelta(days=365)),
                    round(rnd.uniform(50000, 900000), 2), "ACTIVE",
                ),
            )
            contracts.setdefault(eid, []).append(contract_id)
    return contracts


def seed_metric_catalog(conn: sqlite3.Connection) -> None:
    for mid, domain, name, definition, grain, time_dim, dims, filters, owner, _agg in METRICS:
        conn.execute(
            "INSERT INTO metric_definition VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (mid, domain, name, definition, grain, time_dim, json.dumps(dims), json.dumps(filters), owner, 1, "ENABLED"),
        )


# ---------- 指标观测 ----------


def base_value(metric_id: str, rnd: random.Random, dow: int) -> float:
    """生成指标日基线：工作日小幅波动，周末回落，按量纲缩放。"""
    weekend_factor = 0.72 if dow >= 5 else 1.0
    scales = {
        "sales_order_count": 120,
        "sales_amount_by_product": 780000,
        "ticket_count": 95,
        "active_contract_amount": 5600000,
        "ticket_sla_breach_rate": 0.08,
        "ticket_satisfaction_avg": 4.35,
        "contract_expiring_amount": 920000,
        "lead_conversion_rate": 0.27,
        "renewal_amount": 1350000,
        "ticket_backlog_count": 42,
    }
    scale = scales[metric_id]
    jitter = rnd.uniform(0.90, 1.10)
    if metric_id in {"ticket_sla_breach_rate", "lead_conversion_rate"}:
        return round(min(0.95, max(0.01, scale * jitter)), 4)
    if metric_id == "ticket_satisfaction_avg":
        return round(min(5.0, max(1.0, scale * jitter)), 2)
    return round(scale * weekend_factor * jitter, 2)


def ticket_slices() -> list[dict]:
    """工单类指标切片：企业 × 在售产品（category / priority / assignee 随切片确定）。"""
    slices = []
    for eid in range(1, 25):
        profile = enterprise_profile(eid)
        for slot, (code, _name, category) in enumerate(profile["products"]):
            slices.append({
                "region": profile["region"],
                "industry": profile["industry"],
                "category": category,
                "product_code": code,
                "product_idx": next(i for i, p in enumerate(PRODUCTS) if p[0] == code),
                "priority": profile["priorities"][slot],
                "assignee_id": profile["assignee_id"],
            })
    return slices


def order_slices() -> list[dict]:
    """订单类指标切片：企业 × 在售产品（campaign_id 按日期归属）。"""
    slices = []
    for eid in range(1, 25):
        profile = enterprise_profile(eid)
        for code, _name, _cat in profile["products"]:
            slices.append({
                "region": profile["region"],
                "industry": profile["industry"],
                "product_code": code,
                "product_idx": next(i for i, p in enumerate(PRODUCTS) if p[0] == code),
            })
    return slices


def customer_slices() -> list[dict]:
    """合同/线索类指标切片：企业粒度。"""
    return [
        {"region": enterprise_profile(eid)["region"], "industry": enterprise_profile(eid)["industry"]}
        for eid in range(1, 25)
    ]


def seed_metric_daily(
    conn: sqlite3.Connection, start: datetime, campaigns: list[dict]
) -> None:
    """为每个指标生成 540 天 × 原子业务单元的日粒度观测。

    切片权重与日抖动用独立随机源：切片之间必须不同值，否则「按维度下钻」
    拿到的所有分组键数值相同，下钻失去意义。
    """
    weight_rnd = random.Random(SEED ^ 0x51CE)
    daily_rnd = random.Random(SEED ^ 0xDA11)
    base_rnd = random.Random(SEED ^ 0xBA5E)
    index = campaign_index(campaigns)

    slice_sets = {
        "ticket": ticket_slices(),
        "order": order_slices(),
        "customer": customer_slices(),
    }

    def slice_kind(metric_id: str) -> str:
        dims = set(METRIC_DIMS[metric_id])
        if "category" in dims:
            return "ticket"
        if "campaign" in dims:
            return "order"
        return "customer"

    # 每个切片一个稳定权重：同一指标下切片量级不同，且跨天保持稳定
    weights: dict[tuple[str, int], float] = {}
    for mid, *_ in METRICS:
        kind = slice_kind(mid)
        for i in range(len(slice_sets[kind])):
            weights[(mid, i)] = weight_rnd.uniform(0.5, 1.5)

    rows: list[tuple] = []
    for day in range(DAYS):
        current = start + timedelta(days=day)
        dow = current.weekday()
        for mid, *_ in METRICS:
            kind = slice_kind(mid)
            slices = slice_sets[kind]
            base = base_value(mid, base_rnd, dow)
            total_weight = sum(weights[(mid, i)] for i in range(len(slices)))
            for i, sl in enumerate(slices):
                jitter = daily_rnd.uniform(0.88, 1.12)
                if METRIC_AGG[mid] == "avg":
                    # 比率/均值类不可跨切片相加，每片是各自的比率，围绕基线上下浮动
                    factor = 0.75 + 0.5 * weights[(mid, i)] / 1.5
                    value = base * factor * jitter
                    if mid == "ticket_satisfaction_avg":
                        value = min(5.0, max(1.0, value))
                    else:
                        value = min(0.95, max(0.01, value))
                else:
                    value = base * weights[(mid, i)] / total_weight * jitter
                # 工单切片也带 campaign_id：工单经合同→订单归属活动，
                # 「工单侧异常 → 订单侧活动」才能在同一张事实表里被验证。
                campaign = (
                    attribute_campaign(index, sl["region"], sl["product_idx"], day)
                    if kind in {"ticket", "order"} else None
                )
                rows.append((
                    mid,
                    date_only(current),
                    sl.get("region"),
                    sl.get("industry"),
                    sl.get("category"),
                    sl.get("product_code"),
                    campaign,
                    sl.get("priority"),
                    sl.get("assignee_id"),
                    round(value, 4),
                    None,
                ))
    conn.executemany(
        "INSERT INTO metric_daily (metric_id,stat_date,region,industry,category,product_code,"
        "campaign_id,priority,assignee_id,value,anomaly_case_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )


# 工单文本池：只写客户可观察到的现象与运维线索，不写根因族名、根因标签或标注语气。
# 证据通道的职责是供引用与核对，不参与假设排序；把根因写进工单正文等于把答案写进语料，
# in-distribution 评测会退化成「读工单抄根因」，out-of-distribution 则因留出失效而虚高。
# 文本用独立随机源，避免消费主序列而改动指标观测值。
TEXT_RND = random.Random(SEED ^ 0x7E57)

TICKET_TEXT: dict[str, dict[str, list[str]]] = {
    "FIRMWARE_ONBOARDING": {
        "titles": ["设备批量离线", "终端注册失败", "设备心跳中断", "网关接入异常", "设备升级后无法上线"],
        "bodies": [
            "客户反馈 {n} 台设备自 {date} 起批量离线，远程重启后恢复，数小时内再次中断。",
            "终端注册失败，平台返回错误码 {code}；客户称失败集中在同一批交付设备。",
            "设备心跳中断，客户侧统计约 {n} 次/日，平台未产生对应告警。",
            "网关接入异常，客户业务在 {date} 前后出现波动，要求核查接入批次。",
            "客户报障设备升级后无法正常上线，已收集 {n} 台设备的日志待分析。",
        ],
    },
    "CAMPAIGN_EXPIRY": {
        "titles": ["优惠活动咨询", "报价有效期确认", "续接方案询问", "活动截止后报价变化"],
        "bodies": [
            "客户咨询活动截止后的报价变化，要求确认当前是否仍适用原优惠。",
            "客户反馈未收到活动续接通知，询问报价有效期到什么时候。",
            "客户询问 {date} 之后是否还有合作优惠，已转商务确认后回复。",
            "客户要求核对活动结束时间与在途订单价格之间的差异。",
        ],
    },
    "SLA_BREACH": {
        "titles": ["响应超时催办", "工单升级请求", "处理时限投诉", "超期工单复核"],
        "bodies": [
            "工单已超出承诺响应时限，客户催办要求尽快安排处理。",
            "客户投诉响应延迟，要求升级至值班负责人并给出处理安排。",
            "客户反馈首次响应超过约定时限，要求说明当前处理进度。",
            "客户要求复核超期工单的剩余时限与后续处理节点。",
        ],
    },
    "SATISFACTION_DROP": {
        "titles": ["重复报障", "处理结果不满意", "同一问题再次出现", "服务复核请求"],
        "bodies": [
            "客户就同一问题再次报障，表示上次处理后现象仍然复现。",
            "客户对处理结果不满意，要求复核并给出根治方案。",
            "客户反馈同一现象已出现 {n} 次，要求一次性解决。",
            "客户要求安排回访并说明后续预防措施。",
        ],
    },
    "CONTRACT_RISK": {
        "titles": ["合同到期咨询", "续约流程询问", "服务衔接确认", "续约对接请求"],
        "bodies": [
            "客户咨询合同到期后的服务衔接安排，表示尚未收到对接通知。",
            "客户询问续约流程与所需材料，要求明确对接责任人。",
            "客户反馈合同临近到期，要求确认后续服务是否连续。",
            "客户要求提供续约方案与时间表，已转相关团队跟进。",
        ],
    },
}

SATISFACTION_COMMENTS = [
    "重复报障，问题未一次性解决",
    "同一问题反复出现，希望根治",
    "处理后仍然复现",
    "响应及时但问题没有彻底解决",
]


def inject_business_evidence(
    conn: sqlite3.Connection,
    family: str,
    case_id: str,
    center: datetime,
    scope: dict[str, str],
    contracts: dict[int, list[int]],
) -> list[str]:
    """为异常注入对应的工单 / 满意度证据，返回 evidence_ref 列表。

    正文只承载现象与线索；根因族名与标注语气一律不写入，证据通道仅供引用与核对。
    工单落在 scope 命中的企业上，category / priority 与异常 scope 保持一致。
    """
    refs: list[str] = []
    category = scope.get("category")
    priority = scope.get("priority", "HIGH")
    region = scope.get("region")
    pool = TICKET_TEXT[family]
    ticket_base = conn.execute("SELECT COUNT(*) FROM service_ticket").fetchone()[0]

    candidates = [
        eid for eid in range(1, 25)
        if (not region or enterprise_profile(eid)["region"] == region)
        and (not category or any(p[2] == category for p in enterprise_profile(eid)["products"]))
    ]
    if not candidates:
        candidates = list(range(1, 25))

    for idx in range(4):
        tid = ticket_base + idx + 1
        eid = candidates[idx % len(candidates)]
        profile = enterprise_profile(eid)
        created = center + timedelta(days=idx - 1)
        # 工单号只用全局序号：evidence_ref 会随检索命中下发给模型，
        # 编号里带 case_id 前缀（FIRM/CAMP/...）等于把根因族名写进证据引用。
        ticket_no = f"TK-{tid:05d}"
        pick = (ticket_base + idx) % len(pool["bodies"])
        note = pool["bodies"][pick].format(
            n=TEXT_RND.randint(3, 48),
            code=f"E{TEXT_RND.randint(1000, 9999)}",
            date=date_only(created),
        )
        title = pool["titles"][(ticket_base + idx) % len(pool["titles"])]
        ticket_category = category or profile["products"][0][2]
        conn.execute(
            "INSERT INTO service_ticket VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                tid, ticket_no, eid, contracts.get(eid, [None])[0], profile["assignee_id"],
                ticket_category, priority, title, note, "RESOLVED",
                iso(created + timedelta(hours=8)), iso(created + timedelta(hours=6)), iso(created),
            ),
        )
        refs.append(f"service_ticket#{ticket_no}")
        if family == "SATISFACTION_DROP":
            score = 2 if idx < 3 else 3
            comment = SATISFACTION_COMMENTS[(ticket_base + idx) % len(SATISFACTION_COMMENTS)]
            conn.execute(
                "INSERT INTO ticket_satisfaction VALUES (?,?,?,?,?)",
                (tid, tid, score, comment, iso(created + timedelta(days=1))),
            )
            refs.append(f"ticket_satisfaction#{ticket_no}")
    return refs


# ---------- 异常注入 ----------


def scope_clause(scope: dict[str, str], campaigns: list[dict]) -> tuple[str, list[object]]:
    """把异常 scope 翻译成 metric_daily 的切片过滤条件。

    campaign_type 不是快照列，必须先经 marketing_campaign 映射成 campaign_id；
    直接忽略它会让异常重新铺满整个大区，下钻收敛不到具体活动。
    """
    clauses: list[str] = []
    params: list[object] = []
    for key, value in scope.items():
        if key == "region":
            clauses.append("region = ?")
            params.append(value)
        elif key == "category":
            clauses.append("category = ?")
            params.append(value)
        elif key == "priority":
            clauses.append("priority = ?")
            params.append(value)
        elif key == "campaign_type":
            ids = [c["id"] for c in campaigns if c["type"] == value and c["region"] == scope.get("region")]
            if not ids:
                raise ValueError(f"scope {scope} 在活动表中找不到对应活动")
            clauses.append(f"campaign_id IN ({','.join('?' * len(ids))})")
            params.extend(ids)
        else:
            raise ValueError(f"scope 维度 {key} 未在快照物化，无法定位切片")
    return " AND ".join(clauses), params


def aggregate_metric(conn: sqlite3.Connection, metric_id: str, where: str, params: list[object]) -> float:
    """按指标口径聚合：计数/金额求和，比率/均值取平均。"""
    agg = "AVG" if METRIC_AGG[metric_id] == "avg" else "SUM"
    sql = f"SELECT {agg}(value) FROM metric_daily WHERE metric_id = ? AND {where}"
    row = conn.execute(sql, [metric_id, *params]).fetchone()
    return float(row[0] or 0.0)


def inject_anomalies(
    conn: sqlite3.Connection,
    start: datetime,
    campaigns: list[dict],
    contracts: dict[int, list[int]],
) -> list[dict]:
    """注入 5 类根因 × 9 变体 = 45 个异常，返回 AnomalyEvent 字典列表。"""
    events: list[dict] = []
    family_names = list(ROOT_CAUSES)
    rnd = random.Random(SEED ^ 0xA30)
    by_region = {r: [c for c in campaigns if c["region"] == r] for r in REGIONS}

    # case_id 必须与根因族无关：编号会进 agentic prompt，也会进语料卡 ID，
    # 按族顺序编号等于把答案写进 ID。用固定种子打乱后再按序发放。
    id_pool = [f"CASE-{i:03d}" for i in range(1, 46)]
    random.Random(SEED ^ 0x1D5).shuffle(id_pool)

    for f_idx, family in enumerate(family_names):
        spec = ROOT_CAUSES[family]
        metric = spec["metric"]
        for v_idx, variant in enumerate(VARIANT_SPECS):
            vcode, vaxis, vvalue, tier = variant
            anchor = spec.get("anchor_region")
            campaign = by_region[anchor][v_idx] if anchor else None
            # 锚定活动的族：异常中心 = 活动到期后 2 天，保证「活动到期」在数据层成立
            if campaign:
                center = campaign["end_at"] + timedelta(days=2)
            else:
                center = start + timedelta(days=35 + f_idx * 96 + v_idx * 11)
            window_start = center - timedelta(days=2)
            window_end = center + timedelta(days=2)

            # scope 是给模型看的现象范围；target 是注入真正命中的切片。
            # 活动到期类的 target 必须窄于 scope（只打到期的那档活动），
            # 否则「按 campaign 下钻」拿到的还是整区数据。
            where, params = scope_clause(spec["scope"], campaigns)
            if campaign and "campaign_type" in spec["scope"]:
                where = f"{where} AND campaign_id = ?"
                params = [*params, campaign["id"]]

            baseline = aggregate_metric(conn, metric, f"stat_date = ? AND {where}", [date_only(center), *params])
            direction = spec["direction"]
            factor = rnd.uniform(1.8, 3.2) if direction > 0 else rnd.uniform(0.28, 0.55)
            observed = round(baseline * factor, 4)
            deviation = round((observed - baseline) / baseline, 4) if baseline else 0.0
            zscore = round(rnd.uniform(3.1, 6.5), 2)

            case_id = id_pool[len(events)]
            evidence_refs = inject_business_evidence(
                conn, family, case_id, center, spec["scope"], contracts
            )

            # 只改 target 命中的切片，其余切片保持基线
            conn.execute(
                f"UPDATE metric_daily SET value = value * ?, anomaly_case_id = ? "
                f"WHERE metric_id = ? AND stat_date BETWEEN ? AND ? AND {where}",
                [factor, case_id, metric, date_only(window_start), date_only(window_end), *params],
            )

            # 变体在数据层的真实区分：
            # - multi_region：波及第二个大区，验证维度遮蔽下的定位能力
            if "multi_region" in vvalue:
                other = next(r for r in REGIONS if r != spec["scope"]["region"])
                other_scope = {k: v for k, v in spec["scope"].items() if k != "campaign_type"}
                other_scope["region"] = other
                owhere, oparams = scope_clause(other_scope, campaigns)
                conn.execute(
                    f"UPDATE metric_daily SET value = value * ?, anomaly_case_id = ? "
                    f"WHERE metric_id = ? AND stat_date BETWEEN ? AND ? AND {owhere}",
                    [1 + (factor - 1) * 0.8, case_id, metric,
                     date_only(window_start), date_only(window_end), *oparams],
                )
            # - companion_noise：相邻指标写一条无关异常，制造干扰项
            if "noise" in vvalue:
                noise_metric = "ticket_backlog_count" if metric != "ticket_backlog_count" else "ticket_count"
                nwhere, nparams = scope_clause({"region": spec["scope"]["region"]}, campaigns)
                conn.execute(
                    f"UPDATE metric_daily SET value = value * 1.5, anomaly_case_id = ? "
                    f"WHERE metric_id = ? AND stat_date = ? AND {nwhere}",
                    [f"{case_id}-NOISE", noise_metric, date_only(center), *nparams],
                )
                if "two_noise" in vvalue:
                    second = "renewal_amount" if metric != "renewal_amount" else "contract_expiring_amount"
                    conn.execute(
                        f"UPDATE metric_daily SET value = value * 1.4, anomaly_case_id = ? "
                        f"WHERE metric_id = ? AND stat_date = ? AND {nwhere}",
                        [f"{case_id}-NOISE2", second, date_only(center), *nparams],
                    )
            # - window_overlap：检出窗口相对异常窗偏移，只部分重叠
            if "partial_overlap" in vvalue:
                window_start = center - timedelta(days=4)
                window_end = center + timedelta(days=1)

            gt = {
                "case_id": case_id,
                "root_cause_family": family,
                "root_cause_label": spec["label"],
                "root_cause_text": spec["text"],
                "expected_drill_path": spec["path"],
                "expected_owner": spec["owner"],
                "expected_sop": spec["sop"],
                "expected_evidence_refs": evidence_refs,
                "cross_subtree_jump": spec["jump"],
                "variant_axis": vaxis,
                "variant_value": f"{vcode}:{vvalue}",
                "difficulty_tier": tier,
            }
            events.append({
                "case_id": case_id,
                "detected_at": iso(center + timedelta(days=1)),
                "window_start": iso(window_start),
                "window_end": iso(window_end),
                "metric_id": metric,
                "metric_name": METRIC_NAME[metric],
                "scope": spec["scope"],
                "observed_value": observed,
                "baseline_value": round(baseline, 4),
                "deviation_ratio": deviation,
                "zscore": zscore,
                "symptom_text": spec["symptom"].format(region=spec["scope"]["region"]),
                "ground_truth": gt,
                "leakage_group": family,
            })
    return events


def validate(conn: sqlite3.Connection, events: list[dict], campaigns: list[dict]) -> None:
    """验收：45 条覆盖 5 族 × 9 变体，ground truth 齐备，且数据层三条硬约束成立。"""
    families = {e["ground_truth"]["root_cause_family"] for e in events}
    axes = {e["ground_truth"]["variant_axis"] for e in events}
    assert len(events) == 45, f"期望 45 条异常，实际 {len(events)}"
    assert families == set(ROOT_CAUSES), "根因族覆盖不全"
    expected_axes = {
        "dimension_mask", "companion_noise", "precedent_availability",
        "propagation_depth", "window_overlap",
    }
    assert axes == expected_axes, axes
    required = {
        "case_id", "root_cause_family", "root_cause_label", "root_cause_text",
        "expected_drill_path", "expected_owner", "expected_sop", "expected_evidence_refs",
        "cross_subtree_jump", "variant_axis", "variant_value", "difficulty_tier",
    }
    for event in events:
        assert required <= set(event["ground_truth"]), f"{event['case_id']} ground truth 缺字段"
        assert event["ground_truth"]["expected_evidence_refs"], f"{event['case_id']} 缺证据引用"
        assert event["case_id"].startswith("CASE-") and len(event["case_id"]) == 8, event["case_id"]

    # case_id 不得编码根因族：编号会进 prompt 与语料卡 ID
    by_prefix: dict[str, set[str]] = {}
    for event in events:
        by_prefix.setdefault(event["case_id"][:7], set()).add(event["ground_truth"]["root_cause_family"])
    assert all(len(v) > 1 for v in by_prefix.values()), "case_id 编号与根因族相关"

    # ① 切片可区分：同一指标同一天，不同切片的值不能全部相同
    for metric_id, *_ in METRICS:
        row = conn.execute(
            "SELECT COUNT(DISTINCT value) FROM metric_daily WHERE metric_id = ? AND stat_date = ?",
            (metric_id, "2025-09-01"),
        ).fetchone()
        assert row[0] > 1, f"{metric_id} 同一天所有切片同值，下钻无区分度"

    # ② 维度真物化：目录声明的维度在快照里必须有非空值
    for metric_id, *_ in METRICS:
        for dim in METRIC_DIMS[metric_id]:
            col = {"product": "product_code", "campaign": "campaign_id"}.get(dim, dim)
            row = conn.execute(
                f"SELECT COUNT(*) FROM metric_daily WHERE metric_id = ? AND {col} IS NOT NULL",
                (metric_id,),
            ).fetchone()
            assert row[0] > 0, f"{metric_id} 的维度 {dim} 在快照中全为空"

    # ③ 异常落在 scope 内：scope 切片必须被命中；只有 multi_region 变体允许外溢到第二区
    for event in events:
        where, params = scope_clause(event["scope"], campaigns)
        injected = conn.execute(
            "SELECT COUNT(*) FROM metric_daily WHERE metric_id = ? AND anomaly_case_id = ?",
            (event["metric_id"], event["case_id"]),
        ).fetchone()[0]
        in_scope = conn.execute(
            f"SELECT COUNT(*) FROM metric_daily WHERE metric_id = ? AND anomaly_case_id = ? AND {where}",
            [event["metric_id"], event["case_id"], *params],
        ).fetchone()[0]
        assert injected > 0, f"{event['case_id']} 的异常没有落到任何切片"
        assert in_scope > 0, f"{event['case_id']} 的异常没有落到 scope 切片上"
        if "multi_region" not in event["ground_truth"]["variant_value"]:
            assert in_scope == injected, f"{event['case_id']} 的异常行溢出了 scope"

    # 症状方向与注入方向一致
    for event in events:
        direction = ROOT_CAUSES[event["ground_truth"]["root_cause_family"]]["direction"]
        assert (event["deviation_ratio"] > 0) == (direction > 0), (
            f"{event['case_id']} 症状方向与数据方向矛盾"
        )


def main() -> int:
    rnd = random.Random(SEED)
    start = datetime(2025, 7, 1, 0, 0, 0)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db_path = DATA_DIR / "snapshot.db"
    if db_path.exists():
        db_path.unlink()

    campaigns = build_campaigns(start)
    for c in campaigns:
        c["start_day"] = (c["start_at"] - start).days
        c["end_day"] = (c["end_at"] - start).days

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(DDL)
        seed_dimensions(conn, rnd, start, campaigns)
        contracts = seed_business_records(conn, rnd, start, campaigns)
        seed_metric_catalog(conn)
        seed_metric_daily(conn, start, campaigns)
        events = inject_anomalies(conn, start, campaigns, contracts)
        conn.commit()
        validate(conn, events, campaigns)
    finally:
        conn.close()

    with (DATA_DIR / "anomaly_events.jsonl").open("w", encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    with (DATA_DIR / "runtime_anomalies.jsonl").open("w", encoding="utf-8") as fh:
        for event in events:
            runtime = {
                key: value
                for key, value in event.items()
                if key not in {"ground_truth", "leakage_group"}
            }
            fh.write(json.dumps(runtime, ensure_ascii=False) + "\n")
    with (DATA_DIR / "metric_catalog.json").open("w", encoding="utf-8") as fh:
        json.dump(
            [
                {
                    "metricId": m[0], "domain": m[1], "metricName": m[2],
                    "definition": m[3], "allowedDimensions": m[6],
                    "aggregation": m[9], "owner": m[8], "version": 1,
                }
                for m in METRICS
            ],
            fh,
            ensure_ascii=False,
            indent=2,
        )
    print(f"snapshot written: {db_path}")
    print(f"anomalies: {len(events)} cases / {len(ROOT_CAUSES)} families / {len(VARIANT_SPECS)} variants")
    print(f"metrics: {len(METRICS)}  campaigns: {len(campaigns)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
