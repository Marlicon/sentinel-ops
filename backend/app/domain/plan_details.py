"""FrozenPlan 的可读化补全：从机制/动作目录补齐中文名、动作说明与默认验收信息。

LLM 已给出的字段保持原样；缺失字段由目录与 SOP 做确定性兜底，保证草案在
审批界面里既有“根因”，也有动作步骤、预期结果和注意事项。
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

from app.common import data_paths
from app.domain.agent import FrozenPlan, PlanAction


def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


@lru_cache(maxsize=1)
def _mechanisms() -> dict[str, dict[str, Any]]:
    payload = _read_json(data_paths.PACK_DIR / "eval" / "mechanism_catalog.json", {})
    rows = payload.get("mechanisms") if isinstance(payload, dict) else []
    return {str(m["mechanism_id"]): m for m in (rows or []) if isinstance(m, dict) and m.get("mechanism_id")}


@lru_cache(maxsize=1)
def _actions() -> dict[str, dict[str, Any]]:
    payload = _read_json(data_paths.PACK_DIR / "eval" / "action_catalog.json", {})
    rows = payload.get("actions") if isinstance(payload, dict) else []
    return {str(a["code"]): a for a in (rows or []) if isinstance(a, dict) and a.get("code")}


@lru_cache(maxsize=1)
def _metric_names() -> dict[str, str]:
    rows = _read_json(data_paths.METRIC_CATALOG_PATH, [])
    return {
        str(row["metricId"]): str(row["metricName"])
        for row in (rows or [])
        if isinstance(row, dict) and row.get("metricId") and row.get("metricName")
    }


# 动作的可执行说明：模型未给出 action_steps.detail 时的中文兜底。
_ACTION_DETAILS: dict[str, str] = {
    "ACT_FW_VERSION_ROLLBACK": "核对受影响的产品、固件版本和工单清单，暂停问题版本继续升级；已升级设备回滚到上一稳定版本，逐批确认升级异常是否停止。",
    "ACT_ONBOARDING_ENGINEER_ASSIST": "从实施团队临时增派顾问，优先处理仍待开通或初始化配置的新签客户；按企业拆分工单并指定跟进人，临近上线期限的先处理。",
    "ACT_CALLBACK_PLAYBOOK": "核对活动名单与回访工单，把是否已联系、问题类型和后续处理分开标记；调整话术，将非必要回访与需要人工处理的问题分流。",
    "ACT_REASSIGN_BACKLOG": "拉出高优先级、已超期的积压工单，按技能组和当前负载重新分派；对个别人名下集中超期的部分安排同事分担并盯到关闭。",
    "ACT_TRIAGE_HIGH_PRIORITY": "回看近期高优先级工单的分级依据，纠正明显拔高的分级；按实际紧急程度重新排班，并给高优先级队列设定超时升级。",
    "ACT_PROCESS_APPROVAL_FASTLANE": "定位该类工单卡住的审批环节，先为积压工单开临时快速通道；明确审批时限和替班人，避免集中在少数审批人手里。",
    "ACT_QA_REPEAT_REPAIR": "筛出同一范围重复报障、返修后仍未解决的工单，安排复诊返修；复盘一次解决流程并复核质检记录，补齐缺少的修复步骤。",
    "ACT_EXPECTATION_COMMS": "核对发布/活动前后的实际变更与对外说明，统一预期口径；对受影响的客户补发功能说明和影响范围，客服按最新口径答复。",
    "ACT_WAIT_ESCALATION": "排查积压和超期工单，对等待过久的高优先级工单升级处理；调整排队和值班安排，先清理已超期的存量，再控制新增等待。",
    "ACT_CAMPAIGN_SUCCESSOR": "确认活动结束时间与剩余库存/预算，尽快安排下一期活动接续；对原活动覆盖的客户和区域提前预热，避免订单断档。",
    "ACT_PROMO_SERVICE_BRIDGE": "在促销高峰增配客服并设置活动咨询专用队列；把活动开通、权益咨询类工单单独分流，常见问题用标准答复快速处理。",
    "ACT_REBUILD_LEAD_SOURCE": "核对各线索渠道近期的量与转化，找出下滑来源；补回投放或联系渠道方，同时让销售跟进已留资但未转化的线索。",
    "ACT_RENEWAL_OUTREACH": "拉出未来 30 天内到期的合同清单，按到期日和金额排序；提前联系客户确认续约意向，把有意向的交给客户经理跟进报价。",
    "ACT_RENEWAL_SAVE_PLAY": "筛出到期后仍未续约的合同，逐一确认原因；对有挽回可能的客户给延期报价或专项方案，明确负责人和跟进时限。",
    "ACT_TERMINATION_SAVE": "核对待终止/已终止合同的原因与客户诉求，区分可挽回和有争议的部分；安排专人复盘争议点并给出保留方案，减少继续流失。",
}


def _short_title(text: Any, fallback: str) -> str:
    value = str(text or "").strip()
    if not value:
        return fallback
    first = re.split(r"[，。；：]", value)[0].strip()
    return first[:40] or fallback


def enrich_plan(plan: FrozenPlan, *, category: str | None = None) -> FrozenPlan:
    """补齐草案的可读字段；不改变调用方已给出的内容，不改变动作集合。"""
    mechanism = _mechanisms().get(plan.root_cause_label, {})
    actions = _actions()
    updates: dict[str, Any] = {}

    action_names = {
        code: str((actions.get(code) or {}).get("name") or code)
        for code in plan.actions
    }
    existing_steps = {step.action_code: step for step in plan.action_steps}
    steps: list[PlanAction] = []
    for code in plan.actions:
        base = existing_steps.get(code)
        name = (base.action_name if base else "") or action_names.get(code) or code
        detail = (base.detail if base else "") or (
            _ACTION_DETAILS.get(code)
            or f"按 {plan.sop_ref} 安排“{name}”，先核对涉及的合同/工单范围，完成后记录处理结果。"
        )
        steps.append(
            PlanAction(
                action_code=code,
                action_name=name,
                detail=detail,
                owner_role=(base.owner_role if base else "") or plan.owner_role,
            )
        )

    if not plan.root_cause_name:
        updates["root_cause_name"] = _short_title(
            mechanism.get("root_cause_text"), plan.root_cause_label
        )
    root_name = updates.get("root_cause_name") or plan.root_cause_name or plan.root_cause_label
    metric_id = ""
    if isinstance(plan.impact, dict):
        metric_id = str(plan.impact.get("metric") or "")
    if not metric_id:
        metric_id = str(mechanism.get("primary_metric") or "")
        if not metric_id:
            metrics = mechanism.get("primary_metrics") or []
            metric_id = str(metrics[0]) if metrics else ""
    metric_name = _metric_names().get(metric_id, "") or metric_id

    if not plan.impact:
        impact: dict[str, Any] = {}
        if metric_id:
            impact["metric"] = metric_id
        if category:
            impact["category"] = category
        if impact:
            updates["impact"] = impact
    elif category and "category" not in plan.impact:
        updates["impact"] = {**plan.impact, "category": category}

    if not plan.summary:
        action_text = "、".join(action_names.get(code, code) for code in plan.actions[:3]) or "按 SOP 处置"
        cause_text = str(mechanism.get("root_cause_text") or "").strip()
        if cause_text:
            updates["summary"] = f"{cause_text}建议先{action_text}，再看相关指标能否回到基线。"
        else:
            updates["summary"] = (
                f"从目前证据看，问题更可能出在“{root_name}”。建议先{action_text}，再看相关指标能否回到基线。"
            )

    if not plan.expected_outcome:
        updates["expected_outcome"] = (
            f"{metric_name or '相关指标'}在观察期内回到基线附近，相关工单/合同状态恢复正常，不出现新的同类异常。"
        )

    if not plan.verification:
        updates["verification"] = (
            f"连续 3 天盯{metric_name or '相关指标'}，同时抽查相关工单/合同是否恢复正常；"
            "稳定后关闭，若没有回落就回头复查根因。"
        )

    if not plan.precautions:
        updates["precautions"] = [
            "执行前先核对受影响的合同/工单范围，别把同类存量问题算成新增。",
            "先小范围处理并观察 1–2 天，确认指标回落再铺开。",
        ]

    updates["action_steps"] = steps
    return plan.model_copy(update=updates)
