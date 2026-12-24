"""经验增强卡的确定性构建（受控实验用，不调用 LLM）。

把三类已存在的数据合成诊断时可见的“经验 playbook”：
- 经验治理库里的 active 卡：首选动作、成功率/恢复天数等结果统计；
- 机制目录：root_cause / signals / evidence_rule；
- 冻结 source 回流样本：主因/次因证据足迹范围与少量来源示例。

约束：
- 只读；不改库、不发布、不调用模型；
- 来源示例只取 ``experience_source``，不读取 dev/locked 的 GT 或证据；
- 足迹范围只基于 source 双因样本统计；输出给实验 runner 做对照，不冒充线上字段。
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from app.common import data_paths
from app.experience.schemas import ExperienceError

PLAYBOOK_VERSION = "experience-playbook-v1"

KIND_FIELDS: dict[str, tuple[str, ...]] = {
    "service_ticket": (
        "category", "priority", "status", "assignee_id", "created_at", "resolved_at",
        "sla_deadline", "title", "description", "contract_id",
    ),
    "ticket_satisfaction": (
        "score", "comment", "created_at", "ticket_status", "ticket_resolved_at",
        "ticket_sla_deadline", "ticket_assignee_id",
    ),
    "sales_order": (
        "campaign_id", "product_id", "status", "total_amount", "ordered_at", "quantity",
        "enterprise_id",
    ),
    "service_contract": ("start_date", "end_date", "amount", "status", "enterprise_id"),
    "sales_lead": ("source", "stage", "created_at", "updated_at", "enterprise_id"),
    "marketing_campaign": ("region", "start_at", "end_at", "status", "discount_rate", "campaign_type"),
}

DATE_FIELD: dict[str, str] = {
    "service_ticket": "created_at",
    "ticket_satisfaction": "created_at",
    "service_contract": "end_date",
    "sales_order": "ordered_at",
    "sales_lead": "created_at",
    "marketing_campaign": "end_at",
}


def load_mechanism_catalog(path: Path | str | None = None) -> list[dict[str, Any]]:
    """读取机制目录（按 mechanism_id 排序，返回原始条目列表）。"""
    p = Path(path) if path is not None else data_paths.PACK_DIR / "eval" / "mechanism_catalog.json"
    payload = json.loads(p.read_text(encoding="utf-8"))
    mechanisms = payload.get("mechanisms") if isinstance(payload, dict) else None
    if not isinstance(mechanisms, list) or not mechanisms:
        raise ExperienceError("PLAYBOOK_CATALOG_INVALID", "经制目录缺少 mechanisms", status_code=422)
    return sorted(
        (m for m in mechanisms if isinstance(m, dict) and m.get("mechanism_id")),
        key=lambda m: str(m["mechanism_id"]),
    )


def load_active_cards(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """只读读取 active 经验卡（不初始化/迁移库；库不存在时返回空列表）。"""
    p = Path(db_path) if db_path is not None else data_paths.EXPERIENCE_DB_PATH
    if not p.exists():
        return []
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT * FROM experience_cards WHERE status='active' ORDER BY mechanism_id"
        ).fetchall()
    finally:
        con.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        for key in ("diagnosis_hints", "recommended_actions", "action_stats", "metric_ids", "precautions"):
            raw = item.get(key)
            try:
                item[key] = json.loads(raw) if isinstance(raw, str) and raw else ([] if key != "action_stats" else {})
            except json.JSONDecodeError:
                item[key] = [] if key != "action_stats" else {}
        out.append(item)
    return out


def load_evidence_catalog(path: Path | str | None = None) -> list[dict[str, Any]]:
    p = Path(path) if path is not None else data_paths.EVIDENCE_CATALOG_PATH
    rows: list[dict[str, Any]] = []
    if not p.exists():
        raise ExperienceError("PLAYBOOK_EVIDENCE_MISSING", f"证据目录缺失：{p}", status_code=422)
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def index_evidence(rows: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """case_id -> ref -> catalog row；同一 ref 只保留一次。"""
    by_case: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for row in rows:
        ref = row.get("ref")
        if not isinstance(ref, str) or not ref:
            continue
        for case_id in (row.get("case_ids") or [row.get("case_id")]):
            if case_id:
                by_case[str(case_id)].setdefault(ref, row)
    return by_case


def load_source_events(path: Path | str | None = None) -> list[dict[str, Any]]:
    p = Path(path) if path is not None else data_paths.LABELED_ANOMALIES_PATH
    out: list[dict[str, Any]] = []
    if not p.exists():
        raise ExperienceError("PLAYBOOK_SOURCE_MISSING", f"异常事件文件缺失：{p}", status_code=422)
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if (event.get("ground_truth") or {}).get("split") == "experience_source":
            out.append(event)
    return out


def load_events(path: Path | str | None = None) -> list[dict[str, Any]]:
    p = Path(path) if path is not None else data_paths.LABELED_ANOMALIES_PATH
    rows: list[dict[str, Any]] = []
    if not p.exists():
        raise ExperienceError("PLAYBOOK_EVENTS_MISSING", f"异常事件文件缺失：{p}", status_code=422)
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    rows.sort(key=lambda e: int(str(e.get("case_id", "CASE-0")).split("-")[-1]))
    return rows


def format_value(value: Any, max_len: int = 120) -> str:
    if isinstance(value, str):
        return " ".join(value.split())[:max_len]
    return str(value)


def format_record(row: dict[str, Any], *, max_fields: int | None = None) -> str:
    """把一条候选证据压成一行可读记录；不输出 role/mechanism/case 标签。"""
    attrs = row.get("key_attributes") or {}
    keep = KIND_FIELDS.get(str(row.get("kind") or ""), tuple(attrs.keys()))
    parts = [f"{key}={format_value(attrs[key])}" for key in keep if key in attrs and attrs[key] not in (None, "")]
    if max_fields is not None:
        parts = parts[:max_fields]
    return f"[{row.get('ref')}] ({row.get('kind')}) " + "；".join(parts)


def render_record_for_model(row: dict[str, Any]) -> str:
    """当前题候选记录：字段完整但单字段截断；仍带 ref/kind。"""
    return format_record(row)


def load_evidence_packet(
    case_id: str,
    by_case: dict[str, dict[str, dict[str, Any]]],
    extra: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    """生成本题候选证据包：只包含 ref + 业务字段，不含 role/mechanism/case/GT。"""
    rows = dict(by_case.get(case_id) or {})
    if extra:
        rows.update(extra)
    ordered = sorted(rows.values(), key=lambda r: (str(r.get("kind") or ""), str(r.get("ref") or "")))
    return "\n".join(f"- {render_record_for_model(r)}" for r in ordered), [str(r["ref"]) for r in ordered], ordered


def build_footprints(
    source_events: list[dict[str, Any]],
    by_case: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, dict[str, tuple[int, int]]]:
    """source 双因样本中各机制作为主因/次因时的“同模式记录数”范围。

    计数口径：同一 case 的候选记录（不含 distractor）按 catalog 的 mechanism_id 归属；
    仅用于经验卡辅助判断，不进入任何测试 GT。
    """
    raw: dict[str, dict[str, list[int]]] = {}
    for event in source_events:
        gt = event.get("ground_truth") or {}
        causes = gt.get("causes") or []
        if len(causes) != 2:
            continue
        primary = gt.get("primary_mechanism_id")
        secondary = next((c.get("mechanism_id") for c in causes if c.get("mechanism_id") != primary), None)
        if not primary or not secondary:
            continue
        rows = list((by_case.get(str(event.get("case_id"))) or {}).values())
        for role, mid in (("primary", primary), ("secondary", secondary)):
            n = len({
                r["ref"] for r in rows
                if r.get("mechanism_id") == mid and r.get("role") != "distractor"
            })
            raw.setdefault(str(mid), {"primary": [], "secondary": []})[role].append(n)
    out: dict[str, dict[str, tuple[int, int]]] = {}
    for mid, counts in raw.items():
        p = counts["primary"] or [0]
        s = counts["secondary"] or [0]
        out[mid] = {"primary": (min(p), max(p)), "secondary": (min(s), max(s))}
    return out


def build_source_examples(
    source_events: list[dict[str, Any]],
    by_case: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """每个机制选一个 source 代表案例（双因优先），仅取 source 数据。"""
    out: dict[str, dict[str, Any]] = {}
    ordered = sorted(
        source_events,
        key=lambda e: (
            0 if len((e.get("ground_truth") or {}).get("causes") or []) == 2 else 1,
            int(str(e.get("case_id", "CASE-0")).split("-")[-1]),
        ),
    )
    for event in ordered:
        gt = event.get("ground_truth") or {}
        mid = gt.get("primary_mechanism_id")
        if not mid or mid in out:
            continue
        rows = list((by_case.get(str(event.get("case_id"))) or {}).values())
        primary_rows = [r for r in rows if r.get("mechanism_id") == mid and r.get("role") != "distractor"]
        secondary_ids = [c.get("mechanism_id") for c in (gt.get("causes") or []) if c.get("mechanism_id") != mid]
        secondary_id = next((s for s in secondary_ids if s), None)
        secondary_rows = [
            r for r in rows if secondary_id and r.get("mechanism_id") == secondary_id and r.get("role") != "distractor"
        ]
        out[str(mid)] = {
            "source_case_id": str(event.get("case_id")),
            "dual": len(gt.get("causes") or []) == 2,
            "primary_count": len(primary_rows),
            "primary_lines": [format_record(r, max_fields=9) for r in primary_rows[:3]],
            "secondary_id": secondary_id,
            "secondary_count": len(secondary_rows),
            "secondary_lines": [format_record(r, max_fields=9) for r in secondary_rows[:2]],
        }
    return out


def preferred_action(card: dict[str, Any]) -> dict[str, Any] | None:
    actions = ((card.get("action_stats") or {}).get("single_cause") or {}).get("actions") or []
    for action in actions:
        if isinstance(action, dict) and action.get("is_preferred"):
            return action
    return None


def render_playbook_card(
    card: dict[str, Any],
    mechanism: dict[str, Any],
    *,
    footprint: dict[str, tuple[int, int]] | None = None,
    example: dict[str, Any] | None = None,
) -> str:
    """渲染一张模型可见的紧凑经验卡（机制 playbook + 来源证据足迹 + 首选动作）。

    仅使用 card 的统计字段 / 机制目录 / source 统计；不读取 dev/locked GT。
    """
    mid = str(card.get("mechanism_id") or mechanism.get("mechanism_id"))
    title = str(card.get("title") or mechanism.get("title") or "").strip()
    lines = [f"### 经验卡：{mid}（{title}）"]
    root = str(mechanism.get("root_cause_text") or "").strip()
    if root:
        lines.append(f"机制含义：{root}")
    signals = "；".join(str(s).strip() for s in (mechanism.get("signals") or []) if str(s).strip())
    if signals:
        lines.append(f"典型信号：{signals}")
    rule = str((mechanism.get("evidence_rule") or {}).get("description") or "").strip()
    if rule:
        lines.append(f"证据要求：{rule}")
    if footprint:
        pmin, pmax = footprint.get("primary", (0, 0))
        smin, smax = footprint.get("secondary", (0, 0))
        lines.append(
            f"历史证据足迹（仅来自 source 双因统计）：本机制作为主因时，同模式候选记录通常有 {pmin}–{pmax} 条；"
            f"作为伴随次因时通常只有 {smin}–{smax} 条。逐条核对上面证据要求并计数：若候选记录里只有约 "
            f"{smin}–{smax} 条像本机制，它更可能是次因；若达到 {pmin} 条以上且满足全部硬条件，才把本机制作为主因候选。"
        )
    pref = preferred_action(card)
    if pref:
        lines.append(
            "首选动作：{code}（{name}）；单因审批通过样本成功率 {rate}（{ok}/{n}），平均恢复 {days} 天，复发率 {reopen}".format(
                code=pref.get("action_code"),
                name=pref.get("action_name") or pref.get("name") or "",
                rate=pref.get("success_rate"),
                ok=pref.get("n_approved_success"),
                n=pref.get("n_approved"),
                days=pref.get("avg_recovery_days"),
                reopen=pref.get("reopen_rate"),
            )
        )
    for hint in card.get("diagnosis_hints") or []:
        text = str(hint).strip()
        if text and ("下钻维度" in text or "证据类型" in text):
            lines.append("回流提示：" + text)
    if example:
        tag = "双因" if example.get("dual") else "单因"
        lines.append(
            f"来源经验示例（source {tag} {example.get('source_case_id')}；仅作模式参考，示例 refs 不属于当前题）："
            f"该案例主因判定为本机制；本机制相关记录共 {example.get('primary_count')} 条（节选："
            + "；".join(example.get("primary_lines") or [])
            + "）。"
        )
        if example.get("secondary_id") and example.get("secondary_lines"):
            lines.append(
                f"同一案例还伴随次因 {example['secondary_id']} 的较少同类记录（如 "
                + "；".join(example.get("secondary_lines") or [])
                + f"）；但主因={mid}，因为本机制留下了更多同模式证据记录。"
            )
    lines.append("注意：经验卡只是来源样本的先验与核验清单，不是当前案例的证据；结论必须由上面的候选业务记录支持。")
    return "\n".join(lines)


def render_cold_index(cards: list[dict[str, Any]], mechanisms: list[dict[str, Any]], metric_id: str | None = None) -> str:
    """冷启动索引：只给机制 ID/名称/owner/SOP/动作，不给 signals/规则/统计。"""
    by_id = {str(c.get("mechanism_id")): c for c in cards}
    lines: list[str] = []
    for m in mechanisms:
        mid = str(m["mechanism_id"])
        if metric_id is not None:
            card = by_id.get(mid)
            if card is None or metric_id not in (card.get("metric_ids") or []):
                continue
        lines.append(
            f"- {mid} | owner {m.get('owner')} | SOP {m.get('sop')} | 首选动作 {m.get('action')}"
        )
    return "\n".join(lines)


def render_static_entry(mechanism: dict[str, Any]) -> str:
    """完整静态机制目录中的一条（用于 full-catalog 参照臂）。"""
    mid = mechanism["mechanism_id"]
    prim = "/".join(mechanism.get("primary_metrics") or [mechanism.get("primary_metric") or "-"])
    lines = [
        (
            f"- {mid}（主指标 {prim}；owner {mechanism.get('owner')}；SOP {mechanism.get('sop')}；"
            f"动作 {mechanism.get('action')}）：{str(mechanism.get('root_cause_text') or '').strip()}"
        )
    ]
    signals = "；".join(str(s) for s in (mechanism.get("signals") or [])).strip()
    if signals:
        lines.append(f"  典型信号：{signals[:260]}")
    rule = mechanism.get("evidence_rule") or {}
    if isinstance(rule, dict) and rule.get("description"):
        lines.append(f"  证据要求：{str(rule['description'])[:220]}")
    return "\n".join(lines)


def cards_for_metric(cards: list[dict[str, Any]], metric_id: str) -> list[dict[str, Any]]:
    """按异常主指标匹配 active 经验卡；中性顺序（mechanism_id 升序）。"""
    out = [c for c in cards if metric_id in (c.get("metric_ids") or [])]
    return sorted(out, key=lambda c: str(c.get("mechanism_id")))
