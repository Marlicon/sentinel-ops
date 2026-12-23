"""search_experience：DIAGNOSE 专用的只读经验查询工具。

- 输入只有 query / 可选 metric_id / top_k(1–3)，不接受卡 ID、版本、状态、数据路径或 SQL；
- 只返回当前 active 版本；无卡/已停用/无经验臂显式禁用 → 空列表，不报错、不编卡；
- 模型可见内容不含来源 case/outcome/evidence refs；固定末尾 ``is_evidence=false``；
- 返回体按既有 ``agent_tool_result_chars`` 上限收缩（最多 3 张），不把 JSON 截坏；
- 使用记录写进 ToolContext 事件（由 loop 落 trace/tool_calls），在线调用同时落经验治理库的
  usage 表；离线对照通过 ``experience_record_usage=False`` 不混入业务使用计数。
"""

from __future__ import annotations

import json
from typing import Any

from app.config import settings
from app.tools.schema import SearchExperienceArgs

_SAFE_ITEM_KEYS = (
    "card_id", "version", "mechanism_id", "title", "applicable_scenario",
    "diagnosis_hints", "recommended_actions", "action_stats", "score",
    "matched_terms", "matched_fields", "is_evidence",
)

# 两臂使用同一句中性提示，避免把“对照/禁用”字样写进 no_experience 臂的 tool 返回。
_PRIOR_NOTE = (
    "经验卡只是提出假设与安排核验顺序的先验，is_evidence=false，不是证据；"
    "card_id/version 与卡中文字不得写入 evidence_refs，必须用本轮业务工具取证。"
)


def _safe_item(raw: dict[str, Any]) -> dict[str, Any]:
    """白名单投影：只输出经 service 生成的模型安全字段，绝不透传 sources/case/refs。"""
    item = {key: raw.get(key) for key in _SAFE_ITEM_KEYS if key in raw}
    item["diagnosis_hints"] = [str(x) for x in (raw.get("diagnosis_hints") or [])][:5]
    item["recommended_actions"] = [
        {
            "action_code": a.get("action_code"),
            "action_name": a.get("action_name") or a.get("name") or "",
            "is_primary": bool(a.get("is_primary")),
            "reason": str(a.get("reason") or "")[:240],
        }
        for a in (raw.get("recommended_actions") or [])
        if isinstance(a, dict)
    ][:4]
    item["is_evidence"] = False
    return item


def _fit_result(result: dict[str, Any], limit: int) -> dict[str, Any]:
    """按自然 JSON 长度收缩（优先删多余卡、再压提示与理由），保证不越工具上限。"""
    def size(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False))

    out = dict(result)
    items = [dict(item) for item in out.get("items") or []]
    while items and size({**out, "items": items}) > limit:
        if len(items) > 1:
            items.pop()
            continue
        item = items[0]
        hints = list(item.get("diagnosis_hints") or [])
        recs = list(item.get("recommended_actions") or [])
        if hints:
            item["diagnosis_hints"] = [h[:90] for h in hints[:2]]
            if item["diagnosis_hints"] != hints:
                items[0] = item
                continue
        if any(len(r.get("reason") or "") > 80 for r in recs):
            item["recommended_actions"] = [{**r, "reason": str(r.get("reason") or "")[:80]} for r in recs]
            items[0] = item
            continue
        if item.get("applicable_scenario") and len(str(item["applicable_scenario"])) > 100:
            item["applicable_scenario"] = str(item["applicable_scenario"])[:100]
            items[0] = item
            continue
        if item.get("action_stats"):
            # 极端情况下只保留首选动作一行统计，仍不越界
            stats = dict(item["action_stats"])
            stats.pop("actions", None)
            item["action_stats"] = stats
            items[0] = item
            continue
        break
    out["items"] = items
    out["count"] = len(items)
    # 保持 is_evidence 为最后一个字段
    out.pop("is_evidence", None)
    out["is_evidence"] = False
    return out


def search_experience(args: SearchExperienceArgs, context: Any) -> dict[str, Any]:
    """执行一次经验检索并记录使用上下文；返回模型安全的结构化结果。"""
    disabled = bool(getattr(context, "experience_disabled", False))
    event: dict[str, Any] = {
        "query": args.query,
        "metric_id": args.metric_id,
        "top_k": args.top_k,
        "disabled": disabled,
        "returned_cards": [],
        "recorded_usage": False,
    }
    def finish(result: dict[str, Any]) -> dict[str, Any]:
        context.experience_events.append(event)
        return result

    if disabled:
        return finish({
            "ok": True,
            "query": args.query,
            "metric_id": args.metric_id,
            "items": [],
            "count": 0,
            "disabled": True,
            "note": _PRIOR_NOTE,
            "is_evidence": False,
        })

    try:
        from app.experience import service

        found = service.search_active_cards(
            query=args.query, metric_id=args.metric_id, top_k=args.top_k,
        )
    except Exception:  # noqa: BLE001 - 无库/未初始化/无卡一律按空结果处理，不阻断诊断
        found = {"items": [], "is_evidence": False, "disabled": False}

    raw_items = found.get("items") if isinstance(found, dict) else found
    items = [_safe_item(raw) for raw in (raw_items or []) if isinstance(raw, dict)]
    # 防御性校验：任何情况下都不向模型透传来源/证据细节。
    for item in items:
        for forbidden in ("sources", "case_id", "source_case_ids", "evidence_refs"):
            item.pop(forbidden, None)
    result = {
        "ok": True,
        "query": args.query,
        "metric_id": args.metric_id,
        "items": items,
        "count": len(items),
        "disabled": False,
        "note": _PRIOR_NOTE,
        "is_evidence": False,
    }
    result = _fit_result(result, max(800, int(settings.agent_tool_result_chars) - 120))
    event["returned_cards"] = [
        {"card_id": item.get("card_id"), "version": item.get("version")}
        for item in result["items"]
    ]
    event["count"] = len(result["items"])

    if getattr(context, "experience_record_usage", True) and result["items"]:
        try:
            from app.experience import service

            for item in result["items"]:
                service.record_usage(
                    card_id=str(item.get("card_id") or ""),
                    version=int(item.get("version") or 0),
                    session_id=str(getattr(context, "session_id", "") or ""),
                    turn_id=int(getattr(context, "turn_id", 0) or 0),
                    trace_id=str(getattr(context, "trace_id", "") or ""),
                    query=args.query,
                    returned=True,
                    disabled=False,
                    source="online",
                )
            event["recorded_usage"] = True
        except Exception:  # noqa: BLE001 - 留痕失败不阻断查询
            event["recorded_usage"] = False
    return finish(result)
