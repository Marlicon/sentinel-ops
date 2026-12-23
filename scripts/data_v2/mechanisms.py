"""v2 机制目录、动作目录、SOP 与证据规则（data_v2 的单一真源）。

设计口径（2026-12-21 用户确认）：
- 15 个 mechanism_id、5 个根因族；root_cause_label = mechanism_id。
- 为满足 ticket_satisfaction_avg 跨 ≥2 family，BACKLOG_WAIT_PENALTY 的 family 归 SLA_BREACH
  （所以族内 count 是 3/4/2/3/3，不是 15 个均匀 3）。
- 每机制单值 primary_metric 仍保留；contract 三机制共用 primary_metrics 列表，
  让 contract_expiring_amount / active_contract_amount / renewal_amount 各自映射到 ≥2 个机制。
- 每个机制 1 个专属 recommended_action_code（同时是 expected_actions）；另有 5 个跨机制
  常见错误动作在 action_catalog 中，不对应任何机制的推荐动作。
"""

from __future__ import annotations

FAMILIES = ["FIRMWARE_ONBOARDING", "SLA_BREACH", "SATISFACTION_DROP", "CAMPAIGN_EXPIRY", "CONTRACT_RISK"]

MECHANISMS: list[dict] = [
    {
        "mechanism_id": "FW_RELEASE_REGRESSION",
        "family": "FIRMWARE_ONBOARDING",
        "root_cause_text": "某一固件版本发布引入回归缺陷，同产品的设备类工单在观察窗内集中出现升级后异常并推高积压。",
        "primary_metric": "ticket_count",
        "primary_metrics": ["ticket_count"],
        "secondary_metrics": ["ticket_backlog_count", "ticket_sla_breach_rate"],
        "owner": "service-ops", "sop": "SOP-FW-RELEASE", "action": "ACT_FW_VERSION_ROLLBACK",
        "signals": [
            "ticket_count 在某产品 × IOT 类别切片上升，描述簇含固件版本/升级后异常措辞",
            "同产品同版本的工单来自多家企业，而不是只来自一个客户或一个员工",
            "ticket_backlog_count 同向上升（新增未关闭工单）；不是新合同/新订单驱动",
        ],
        "evidence_rule": {
            "name": "firmware_version_cluster", "min_refs": 2,
            "description": "≥2 条同产品、同固件版本、不同企业、窗口内、描述含'升级后异常'的 service_ticket",
        },
    },
    {
        "mechanism_id": "ONBOARDING_WAVE",
        "family": "FIRMWARE_ONBOARDING",
        "root_cause_text": "新签合同/新客户集中上线，实施与开通支持类工单在观察窗内同向激增，同期订单与生效合同增加。",
        "primary_metric": "ticket_count",
        "primary_metrics": ["ticket_count"],
        "secondary_metrics": ["sales_order_count", "active_contract_amount", "ticket_backlog_count"],
        "owner": "service-ops", "sop": "SOP-ONBOARDING", "action": "ACT_ONBOARDING_ENGINEER_ASSIST",
        "signals": [
            "ticket_count 的上升伴随窗口内新增 sales_order（APPROVED）与同 region/industry 的 service_contract.start_date",
            "工单描述簇含'开通/上线/初始化/实施'措辞，不带固件版本词",
            "不是已有合同存量自然波动：新增合同的企业数与订单数同向",
        ],
        "evidence_rule": {
            "name": "onboarding_contract_ticket_cluster", "min_refs": 2,
            "description": "窗口内的新 service_contract/sales_order ref + ≥1 条同范围的开通/上线类 service_ticket",
        },
    },
    {
        "mechanism_id": "CARE_CALLBACK_WAVE",
        "family": "FIRMWARE_ONBOARDING",
        "root_cause_text": "主动关怀/回访活动集中触达客户，回访类工单在观察窗内激增，但无固件版本簇也无新签合同。",
        "primary_metric": "ticket_count",
        "primary_metrics": ["ticket_count"],
        "secondary_metrics": ["ticket_backlog_count"],
        "owner": "service-ops", "sop": "SOP-CALLBACK", "action": "ACT_CALLBACK_PLAYBOOK",
        "signals": [
            "ticket_count 上升集中在回访/关怀/满意度调查措辞的工单",
            "没有固件版本词、无新合同或订单上升；优先级/类别不固定",
            "工单可由多位客服处理，不是单一 assignee 的超期簇",
        ],
        "evidence_rule": {
            "name": "care_callback_cluster", "min_refs": 2,
            "description": "≥2 条窗口内、同范围、描述含'回访/关怀/满意度调查'的 service_ticket",
        },
    },
    {
        "mechanism_id": "ASSIGNEE_CAPACITY_OVERFLOW",
        "family": "SLA_BREACH",
        "root_cause_text": "少数客服的积压超出容量，超期工单集中在同一 assignee 的高优先级切片，工单量不一定上升。",
        "primary_metric": "ticket_sla_breach_rate",
        "primary_metrics": ["ticket_sla_breach_rate"],
        "secondary_metrics": ["ticket_backlog_count", "ticket_count"],
        "owner": "service-ops", "sop": "SOP-SLA-REASSIGN", "action": "ACT_REASSIGN_BACKLOG",
        "signals": [
            "ticket_sla_breach_rate 上升集中在少数 assignee_id；其 ticket_backlog_count 同向上升",
            "超期工单多为 HIGH/URGENT，跨 category 存在但不是单一 category 瓶颈",
            "同范围 ticket_count 可以不变；证据是同一 assignee 的多条超期工单",
        ],
        "evidence_rule": {
            "name": "assignee_breach_cluster", "min_refs": 2,
            "description": "同一 assignee_id、同一窗口内、≥2 条 HIGH/URGENT 且 resolved_at>sla_deadline 的 service_ticket",
        },
    },
    {
        "mechanism_id": "PRIORITY_MIX_SHIFT",
        "family": "SLA_BREACH",
        "root_cause_text": "观察窗内高优先级（URGENT/HIGH）工单占比明显上升，超期分散在多个客服，导致整体 SLA 超期率抬升。",
        "primary_metric": "ticket_sla_breach_rate",
        "primary_metrics": ["ticket_sla_breach_rate"],
        "secondary_metrics": ["ticket_count", "ticket_backlog_count"],
        "owner": "service-ops", "sop": "SOP-SLA-TRIAGE", "action": "ACT_TRIAGE_HIGH_PRIORITY",
        "signals": [
            "ticket_sla_breach_rate 上升且 priority=URGENT/HIGH 占比升高；assignee 分散",
            "同一窗口 ticket_count 不必上升，backlog 可升但不集中于一个 assignee 或 category",
        ],
        "evidence_rule": {
            "name": "priority_mix_breach_cluster", "min_refs": 2,
            "description": "窗口内 ≥2 条 URGENT/HIGH 超期 service_ticket，跨 ≥2 个 assignee（不是单 assignee 簇）",
        },
    },
    {
        "mechanism_id": "CATEGORY_PROCESS_BOTTLENECK",
        "family": "SLA_BREACH",
        "root_cause_text": "某一类工单的处理流程/审批环节成为瓶颈，该类工单超期集中且积压上升，超期分散在多个客服。",
        "primary_metric": "ticket_sla_breach_rate",
        "primary_metrics": ["ticket_sla_breach_rate"],
        "secondary_metrics": ["ticket_backlog_count"],
        "owner": "service-ops", "sop": "SOP-SLA-PROCESS", "action": "ACT_PROCESS_APPROVAL_FASTLANE",
        "signals": [
            "ticket_sla_breach_rate 上升集中在单一 category，ticket_backlog_count 在该 category 同向上升",
            "工单描述/处理记录含流程、审批、跨组等待措辞；assignee 分散",
        ],
        "evidence_rule": {
            "name": "category_process_cluster", "min_refs": 2,
            "description": "同 category、窗口内、≥2 条超期 service_ticket，描述含流程/审批/等待措辞且跨 ≥2 assignee",
        },
    },
    {
        "mechanism_id": "RESOLUTION_QUALITY_DECLINE",
        "family": "SATISFACTION_DROP",
        "root_cause_text": "一次解决质量下降：同范围重复报障与返修增加，低分评价集中在'未解决/再次报障'类评语，SLA 不一定恶化。",
        "primary_metric": "ticket_satisfaction_avg",
        "primary_metrics": ["ticket_satisfaction_avg"],
        "secondary_metrics": ["ticket_count"],
        "owner": "service-ops", "sop": "SOP-SATISFACTION-RECOVERY", "action": "ACT_QA_REPEAT_REPAIR",
        "signals": [
            "ticket_satisfaction_avg 下降，低分评价的 comment 出现未解决/再次报障/反复出现",
            "同范围 ticket_count 可上升（重复报障）；SLA 超期率不一定升",
        ],
        "evidence_rule": {
            "name": "quality_low_score_cluster", "min_refs": 2,
            "description": "窗口内 ≥2 条 score≤2 的 ticket_satisfaction ref，comment 含未解决/再次报障/反复类措辞",
        },
    },
    {
        "mechanism_id": "EXPECTATION_GAP_AFTER_CHANGE",
        "family": "SATISFACTION_DROP",
        "root_cause_text": "某产品/区域在发布或活动之后出现预期落差，低分评语指向'与预期不符/宣传不一致'，而非重复返修或长等待。",
        "primary_metric": "ticket_satisfaction_avg",
        "primary_metrics": ["ticket_satisfaction_avg"],
        "secondary_metrics": ["sales_order_count"],
        "owner": "service-ops", "sop": "SOP-SATISFACTION-COMMS", "action": "ACT_EXPECTATION_COMMS",
        "signals": [
            "ticket_satisfaction_avg 在变更/发布后的 window 内下降，低分 comment 含预期不符/宣传不一致",
            "SLA 超期率与 backlog 不必上升",
        ],
        "evidence_rule": {
            "name": "expectation_gap_low_score_cluster", "min_refs": 2,
            "description": "窗口内 ≥2 条 score≤2 的 ticket_satisfaction ref，comment 含预期不符/宣传不一致/变更不适配类措辞",
        },
    },
    {
        "mechanism_id": "BACKLOG_WAIT_PENALTY",
        "family": "SLA_BREACH",
        "root_cause_text": "积压等待拖累满意度：低分评价伴随其工单等待/超期或仍处于未解决积压，backlog 与 ticket_sla_breach_rate 同向上升。",
        "primary_metric": "ticket_satisfaction_avg",
        "primary_metrics": ["ticket_satisfaction_avg"],
        "secondary_metrics": ["ticket_backlog_count", "ticket_sla_breach_rate"],
        "owner": "service-ops", "sop": "SOP-SATISFACTION-WAIT", "action": "ACT_WAIT_ESCALATION",
        "signals": [
            "ticket_satisfaction_avg 下降的低分评语含等待太久/迟迟未处理/超时",
            "对应 ticket 自身 resolved_at>sla_deadline 或仍为未解决积压；backlog 同向上升",
        ],
        "evidence_rule": {
            "name": "wait_penalty_pair", "min_refs": 2,
            "description": "≥1 条低分 ticket_satisfaction（评语含等待/超时） + 其对应 ticket 的 service_ticket ref 且该 ticket 超期或仍积压",
        },
    },
    {
        "mechanism_id": "CAMPAIGN_END_WITHOUT_RENEWAL",
        "family": "CAMPAIGN_EXPIRY",
        "root_cause_text": "某期促销活动结束且没有续接活动，活动覆盖的产品/区域订单在结束后明显回落。",
        "primary_metric": "sales_order_count",
        "primary_metrics": ["sales_order_count"],
        "secondary_metrics": ["sales_amount_by_product", "lead_conversion_rate"],
        "owner": "sales-ops", "sop": "SOP-CAMPAIGN-HANDOFF", "action": "ACT_CAMPAIGN_SUCCESSOR",
        "signals": [
            "sales_order_count 在活动结束后的窗口相对基线下降；证据中该 campaign 的 end_at 紧邻窗口前（status=ENDED）",
            "活动结束前该活动关联订单多，结束后同 campaign 的订单在观察窗内不再出现（相对基线的订单缺口）；基础世界其他活动订单仍可能存在，不作为全局零续接的硬条件",
            "ticket_count 不必上升；sales_amount_by_product 同向下降",
        ],
        "evidence_rule": {
            "name": "campaign_end_no_successor", "min_refs": 2,
            "description": "该 campaign 的 marketing_campaign ref（ENDED，end_at 紧邻窗口前）+ ≥1 条活动期内 sales_order ref（同 campaign 订单在观察窗相对基线缺口）。可判别指纹是“窗口前结束的活动 + 活动期关联订单”；基础世界较密，不要求窗口内同产品零其他活动订单。",
        },
    },
    {
        "mechanism_id": "PROMO_TRAFFIC_SPILLOVER",
        "family": "CAMPAIGN_EXPIRY",
        "root_cause_text": "促销活动带来流量溢出：活动期产品/区域工单激增，同期订单与活动关联上升，工单措辞指向活动开通/权益咨询。",
        "primary_metric": "ticket_count",
        "primary_metrics": ["ticket_count"],
        "secondary_metrics": ["sales_order_count", "ticket_backlog_count"],
        "owner": "service-ops", "sop": "SOP-PROMO-SERVICE", "action": "ACT_PROMO_SERVICE_BRIDGE",
        "signals": [
            "ticket_count 在活动期/产品/区域 slice 激增；同时 sales_order_count 同向上升且订单带 campaign_id",
            "工单描述含活动开通、优惠权益、领券咨询措辞；不是固件版本词",
        ],
        "evidence_rule": {
            "name": "promo_ticket_order_cluster", "min_refs": 2,
            "description": "窗口内活动关联的 sales_order ref（带 campaign_id） + ≥1 条同产品/范围、描述含活动权益/开通咨询的 service_ticket",
        },
    },
    {
        "mechanism_id": "LEAD_CHANNEL_DROUGHT",
        "family": "CAMPAIGN_EXPIRY",
        "root_cause_text": "某线索来源的线索量与转化在观察窗先走低，随后同范围的订单量下降；不是任何活动结束造成。",
        "primary_metric": "sales_order_count",
        "primary_metrics": ["sales_order_count"],
        "secondary_metrics": ["lead_conversion_rate", "sales_amount_by_product"],
        "owner": "sales-ops", "sop": "SOP-LEAD-ENGINE", "action": "ACT_REBUILD_LEAD_SOURCE",
        "signals": [
            "sales_order_count 下降，且同范围 lead_conversion_rate 下降、特定 sales_lead.source 的线索数量减少",
            "无该范围主导的 campaign 结束证据（区别于 CAMPAIGN_END 的 ENDED 活动 + 活动期订单）；订单相对下降与来源线索减少同向",
        ],
        "evidence_rule": {
            "name": "lead_channel_drought", "min_refs": 2,
            "description": "基线期该 source 的 ≥2 条 sales_lead（来自同范围） + 同范围基线期 ≥1 条 sales_order；观察窗内该 source 线索数与同范围订单量相对基线下降（不要求窗口内零线索/零订单；可判别指纹是来源线索基线簇 + 同范围基线订单 + 观察窗缺口）。",
        },
    },
    {
        "mechanism_id": "CONTRACT_EXPIRY_WAVE",
        "family": "CONTRACT_RISK",
        "root_cause_text": "未来 30 天内到期合同金额在观察窗集中抬升，合同 end_date 呈集中到期波，尚不属于提前终止或已确认未续约。",
        "primary_metric": "contract_expiring_amount",
        "primary_metrics": ["contract_expiring_amount", "active_contract_amount"],
        "secondary_metrics": ["renewal_amount"],
        "owner": "contract-ops", "sop": "SOP-CONTRACT-RENEWAL", "action": "ACT_RENEWAL_OUTREACH",
        "signals": [
            "contract_expiring_amount 在窗口抬升，scope 内多份 service_contract 的 end_date 集中在窗口后 0–30 天",
            "active_contract_amount 可在到期后窗口回落；ticket_count 不必异常",
        ],
        "evidence_rule": {
            "name": "contract_expiry_cluster", "min_refs": 2,
            "description": "同范围窗口内有 ≥2 份未终止 service_contract 的 end_date 落在窗口日后 30 天内且金额显著；不是同企业正常续约",
        },
    },
    {
        "mechanism_id": "NON_RENEWAL_AT_RISK",
        "family": "CONTRACT_RISK",
        "root_cause_text": "到期合同在后续 30 天内没有形成新合同（无续约），续约金额与有效合同金额在观察窗走低。",
        "primary_metric": "renewal_amount",
        "primary_metrics": ["renewal_amount", "active_contract_amount", "contract_expiring_amount"],
        "secondary_metrics": ["sales_order_count", "lead_conversion_rate"],
        "owner": "contract-ops", "sop": "SOP-RENEWAL-OUTREACH", "action": "ACT_RENEWAL_SAVE_PLAY",
        "signals": [
            "renewal_amount 在 window 内低于基线（同企业 30 天内续约链缺失）或 active_contract_amount 到期后回落",
            "证据中可见观察窗开始前已到期（end_date 早于 window_start、status=EXPIRED）的合同簇；不是 TERMINATED，也不是窗口内新到期/即将到期簇（后者是 CONTRACT_EXPIRY_WAVE）",
        ],
        "evidence_rule": {
            "name": "non_renewal_gap", "min_refs": 2,
            "description": "≥2 份同范围、观察窗开始前已到期（end_date 早于 window_start、status=EXPIRED）的 service_contract 簇（“到期未续”证据）；与窗口内新到期/即将到期簇（CONTRACT_EXPIRY_WAVE：end_date 落在窗口内或窗口后 30 天内）区分；非 TERMINATED。本包合同表无 parent/续签链字段，“未续约”以到期簇 + renewal_amount/active_contract_amount 的观测缺口表达，不要求该企业此后 30 天全局零新签。",
        },
    },
    {
        "mechanism_id": "CONTRACT_TERMINATION_WAVE",
        "family": "CONTRACT_RISK",
        "root_cause_text": "窗口内出现一批提前终止（TERMINATED）的合同，导致有效合同存量回落、续约金额缺口；不是自然到期波。",
        "primary_metric": "active_contract_amount",
        "primary_metrics": ["active_contract_amount", "renewal_amount"],
        "secondary_metrics": ["contract_expiring_amount"],
        "owner": "contract-ops", "sop": "SOP-TERMINATION-SAVE", "action": "ACT_TERMINATION_SAVE",
        "signals": [
            "active_contract_amount 在窗口回落，scope 内出现 ≥2 份 status=TERMINATED 的 service_contract（start_date 靠近窗口，非自然到期）",
            "renewal_amount 同向下降更明显（终止的原合同不再支持 30 天内续约识别）",
        ],
        "evidence_rule": {
            "name": "termination_wave", "min_refs": 2,
            "description": "同范围窗口内 ≥2 份 status=TERMINATED 的 service_contract（可能带续约链）；不是单纯 end_date 到期",
        },
    },
]

MECH_BY_ID = {m["mechanism_id"]: m for m in MECHANISMS}
MECH_INDEX = {m["mechanism_id"]: i for i, m in enumerate(MECHANISMS)}

# 5 个跨机制“常见错误动作”（不推荐给任何机制；只用于 outcomes 的 wrong arm）
COMMON_WRONG_ACTIONS = [
    ("ACT_RESTART_ALL_SERVICES", "统一重启全部服务节点", "对全部节点做无差别重启，未定位机制对应的责任环节", 3.0),
    ("ACT_BULK_DISCOUNT", "全量发放折扣券", "向全部客户发放折扣券，未处理质量问题或合同风险", 4.0),
    ("ACT_MASS_TICKET_CLOSE", "批量关闭低优先级工单", "批量关闭低优先级工单以压低表面指标", 2.0),
    ("ACT_PUBLIC_ANNOUNCEMENT", "统一发布公告安抚", "只发布统一公告，不调整处理流程或资源", 1.0),
    ("ACT_MANAGER_REASSIGN", "更换客户经理", "无差别更换客户经理，未处理产品或合同原因", 3.0),
]

ACTION_CATALOG: list[dict] = []
for _m in MECHANISMS:
    ACTION_CATALOG.append({
        "code": _m["action"], "name": {
            "ACT_FW_VERSION_ROLLBACK": "回滚问题固件版本",
            "ACT_ONBOARDING_ENGINEER_ASSIST": "增派实施顾问支持集中上线",
            "ACT_CALLBACK_PLAYBOOK": "调整回访话术并分流回访工单",
            "ACT_REASSIGN_BACKLOG": "按技能组重分派积压工单",
            "ACT_TRIAGE_HIGH_PRIORITY": "复盘分级并增加高优先级排班",
            "ACT_PROCESS_APPROVAL_FASTLANE": "开通该类工单流程审批快车道",
            "ACT_QA_REPEAT_REPAIR": "复诊返修并复核一次解决质量",
            "ACT_EXPECTATION_COMMS": "发布变更前预期沟通与功能说明",
            "ACT_WAIT_ESCALATION": "超时等待升级与排队处理",
            "ACT_CAMPAIGN_SUCCESSOR": "提前续接下一期活动方案",
            "ACT_PROMO_SERVICE_BRIDGE": "促销期客服扩容与活动开通分流",
            "ACT_REBUILD_LEAD_SOURCE": "重启并补充枯竭的线索渠道",
            "ACT_RENEWAL_OUTREACH": "按到期清单提前启动续约触达",
            "ACT_RENEWAL_SAVE_PLAY": "到期未续专项挽留与延期报价",
            "ACT_TERMINATION_SAVE": "提前终止专项挽留与争议复核",
        }[_m["action"]],
        "description": _m["root_cause_text"],
        "covers_mechanism_id": _m["mechanism_id"],
        "is_recommended": True,
        "cost": 2.0 if _m["family"] in ("FIRMWARE_ONBOARDING", "SATISFACTION_DROP") else 2.5,
    })
for _code, _name, _desc, _cost in COMMON_WRONG_ACTIONS:
    ACTION_CATALOG.append({"code": _code, "name": _name, "description": _desc,
                           "covers_mechanism_id": None, "is_recommended": False, "cost": _cost})

ACTIONS_BY_CODE = {a["code"]: a for a in ACTION_CATALOG}
RECOMMENDED_ACTION_BY_MECH = {m["mechanism_id"]: m["action"] for m in MECHANISMS}
MECH_BY_ACTION = {m["action"]: m["mechanism_id"] for m in MECHANISMS}

# action_catalog 额外字段（写入 JSON 时由 builder 补）
ACTION_EFFECTS = {
    "recommended_single_success_probability": 0.85,
    "wrong_success_probability": 0.12,
    "approval_probability": 0.90,
    "dual_success_probability": "0.85 * covered_cause_share（仅主因时=0.85×主share；两因都被覆盖才=0.85）",
    "dual_shares": "主因 0.60–0.80，次因 0.20–0.40，和=1.0",
    "trials_per_action": 5,
}


def mechanism_catalog_json() -> dict:
    """导出 mechanism_catalog.json 的结构（含动作/SOP/证据规则）。"""
    def enrich(m: dict) -> dict:
        out = dict(m)
        out["root_cause_label"] = m["mechanism_id"]
        out["recommended_action_codes"] = [m["action"]]
        out["expected_actions"] = [m["action"]]
        out["expected_drill_path"] = DRILL_PATHS[m["mechanism_id"]]
        out["cross_subtree_jump"] = CROSS_JUMPS[m["mechanism_id"]]
        return out

    return {
        "schema_version": 2,
        "dataset_version": "sentinelops_data_v2",
        "families": FAMILIES,
        "mechanisms": [enrich(m) for m in MECHANISMS],
        "root_cause_label_equals_mechanism_id": True,
        "notes": [
            "BACKLOG_WAIT_PENALTY 的 family 归 SLA_BREACH（§4.1 跨族硬约束）；族内机制数 3/4/2/3/3，非均匀 3。",
            "primary_metric 为单值向后兼容；primary_metrics 为可判分的全部主观测指标集合。",
            "contract 三机制共享 contract_expiring_amount/active_contract_amount/renewal_amount 的主指标映射。",
        ],
    }


def action_catalog_json() -> dict:
    return {
        "schema_version": 2,
        "dataset_version": "sentinelops_data_v2",
        "actions": [dict(a) for a in ACTION_CATALOG],
        "effects": ACTION_EFFECTS,
    }


def mechanism_aliases_json() -> dict:
    return {
        "schema_version": 2,
        "aliases": {m["mechanism_id"]: [m["mechanism_id"], m["mechanism_id"].lower()] for m in MECHANISMS},
        "family_aliases": {f: [f, f.lower()] for f in FAMILIES},
        "note": "判分以 mechanism_id 为主；alias 只接受大小写规范化。",
}

DRILL_PATHS: dict[str, list[str]] = {
    "FW_RELEASE_REGRESSION": ["ticket.category", "product", "service_ticket.description", "ticket_backlog_count"],
    "ONBOARDING_WAVE": ["industry", "region", "sales_order.ordered_at", "service_contract.start_date", "service_ticket.description"],
    "CARE_CALLBACK_WAVE": ["ticket.category", "ticket.assignee_id", "service_ticket.title", "ticket_count"],
    "ASSIGNEE_CAPACITY_OVERFLOW": ["ticket.assignee_id", "ticket.priority", "ticket_backlog_count", "service_ticket.sla_deadline"],
    "PRIORITY_MIX_SHIFT": ["ticket.priority", "ticket.sla_deadline", "ticket.assignee_id", "ticket_count"],
    "CATEGORY_PROCESS_BOTTLENECK": ["ticket.category", "ticket_backlog_count", "service_ticket.description", "service_ticket.sla_deadline"],
    "RESOLUTION_QUALITY_DECLINE": ["ticket.category", "ticket_satisfaction.comment", "ticket_satisfaction.score", "service_ticket.description"],
    "EXPECTATION_GAP_AFTER_CHANGE": ["ticket.product", "ticket_satisfaction.comment", "ticket_satisfaction.score", "sales_order.ordered_at"],
    "BACKLOG_WAIT_PENALTY": ["ticket.priority", "ticket.assignee_id", "ticket_backlog_count", "ticket_satisfaction.comment"],
    "CAMPAIGN_END_WITHOUT_RENEWAL": ["campaign", "marketing_campaign.end_at", "sales_order.ordered_at", "region"],
    "PROMO_TRAFFIC_SPILLOVER": ["ticket.product", "campaign", "sales_order.ordered_at", "service_ticket.description"],
    "LEAD_CHANNEL_DROUGHT": ["industry", "region", "sales_lead.source", "lead_conversion_rate", "sales_order.ordered_at"],
    "CONTRACT_EXPIRY_WAVE": ["service_contract.end_date", "region", "industry", "contract_expiring_amount"],
    "NON_RENEWAL_AT_RISK": ["service_contract.end_date", "renewal_amount", "sales_lead.source", "active_contract_amount"],
    "CONTRACT_TERMINATION_WAVE": ["service_contract.status", "renewal_amount", "service_contract.end_date", "active_contract_amount"],
}

CROSS_JUMPS: dict[str, dict[str, str]] = {
    "FW_RELEASE_REGRESSION": {"from": "ticket", "to": "product", "trigger": "同固件版本的多企业工单簇", "evidence": "service_ticket.description"},
    "ONBOARDING_WAVE": {"from": "ticket", "to": "order", "trigger": "工单簇伴随新签合同集中生效", "evidence": "service_contract.start_date"},
    "CARE_CALLBACK_WAVE": {"from": "ticket", "to": "campaign", "trigger": "回访类工单激增而订单无新增", "evidence": "service_ticket.title"},
    "ASSIGNEE_CAPACITY_OVERFLOW": {"from": "ticket", "to": "user_account", "trigger": "超期集中在少数 assignee", "evidence": "ticket.assignee_id"},
    "PRIORITY_MIX_SHIFT": {"from": "ticket", "to": "ticket", "trigger": "高优先级占比上升且超期分散", "evidence": "ticket.priority"},
    "CATEGORY_PROCESS_BOTTLENECK": {"from": "ticket", "to": "ticket", "trigger": "单类别流程审批等待", "evidence": "service_ticket.description"},
    "RESOLUTION_QUALITY_DECLINE": {"from": "ticket", "to": "satisfaction", "trigger": "低分评论指向重复报障", "evidence": "ticket_satisfaction.comment"},
    "EXPECTATION_GAP_AFTER_CHANGE": {"from": "ticket", "to": "satisfaction", "trigger": "变更后预期落差", "evidence": "ticket_satisfaction.comment"},
    "BACKLOG_WAIT_PENALTY": {"from": "satisfaction", "to": "ticket", "trigger": "低分伴随超期或积压等待", "evidence": "service_ticket.sla_deadline"},
    "CAMPAIGN_END_WITHOUT_RENEWAL": {"from": "order", "to": "campaign", "trigger": "活动结束后的订单缺口", "evidence": "marketing_campaign.end_at"},
    "PROMO_TRAFFIC_SPILLOVER": {"from": "ticket", "to": "order", "trigger": "活动期工单与订单同向上升", "evidence": "sales_order.campaign_id"},
    "LEAD_CHANNEL_DROUGHT": {"from": "order", "to": "lead", "trigger": "订单下滑伴随来源线索枯竭", "evidence": "sales_lead.source"},
    "CONTRACT_EXPIRY_WAVE": {"from": "contract", "to": "contract", "trigger": "已到期数量集中", "evidence": "service_contract.end_date"},
    "NON_RENEWAL_AT_RISK": {"from": "contract", "to": "order", "trigger": "已到期合同的续约缺口（到期簇 + 续约/有效金额缺口）", "evidence": "sales_order.ordered_at"},
    "CONTRACT_TERMINATION_WAVE": {"from": "contract", "to": "contract", "trigger": "status=TERMINATED 集中", "evidence": "service_contract.status"},
}


SOP_CATALOG = [
    {"sop_ref": m["sop"], "mechanism_id": m["mechanism_id"], "family": m["family"],
     "title": m["root_cause_text"], "owner": m["owner"], "recommended_action_codes": [m["action"]]}
    for m in MECHANISMS
]
