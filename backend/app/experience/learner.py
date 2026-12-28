"""经验卡确定性生成器（不调用 LLM，只读冻结的 v2 来源数据）。

输入（只读 ``data/baseline_v2``）：

* ``eval/mechanism_catalog.json``：15 个机制、主指标、推荐动作、下钻路径；
* ``eval/action_catalog.json``：20 个动作及名称/成本；
* ``eval/splits.json``：``experience_source`` 120 条 case 清单与隔离计数；
* ``anomaly_events.jsonl``：仅取 ``ground_truth.split == "experience_source"`` 的 120 条；
* ``eval/experience_outcomes.jsonl``：仅 source 的 1200 条处置 trial；
* ``manifest.json``（可选）：读取 ``datasetVersion`` / ``asOfDate``。

统计口径（冻结）：

* 分母是 ``approved=true`` 的 trials；``approved=false`` 单列 ``n_not_approved``，
  不计作动作失败。成功率、指标恢复率、复发率、满意度变化、成本均以 approved 为分母。
* 单因（``len(cause_ids)==1``）与双因（``len(cause_ids)==2``）分开聚合；首选动作
  只从单因且 ``n_approved >= MIN_APPROVED`` 的候选中选择，排序键：
  ``success_rate`` 降序 → ``n_approved`` 降序 → ``avg_cost`` 升序 → ``action_code`` 字典序。
  双因只按主因机制汇总并给共现次数，不加 preferred/rank 标记。
* ``cause_ids`` 的顺序不保证主因在第一位，主因一律取事件
  ``primary_mechanism_id``（缺省回退 ``mechanism_id``），次因是其余 cause。

模型可见内容（title / applicable_scenario / diagnosis_hints / recommended_actions /
precautions / action_stats / metric_ids）只包含 source 的汇总统计或机制目录文本，
不含 case_id、原始 symptom、evidence ref、来源清单或 dev/locked 标识；完整来源清单
只写入 ``sources``（管理端可见，参与内容哈希）。
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from app.experience.schemas import (
    DATASET_VERSION,
    DEFAULT_AS_OF,
    DEFAULT_PACK_DIR,
    MIN_APPROVED,
    SOURCE_SPLIT,
    ExperienceCard,
    ExperienceError,
    canonical_json,
    compute_content_hash,
    utc_now,  # noqa: F401  (re-export convenience for tests/scripts)
)

# ---------------------------------------------------------------------------
# 路径与读取
# ---------------------------------------------------------------------------


def default_pack_dir() -> Path:
    """默认 v2 数据包目录；可用 ``SENTINEL_EXPERIENCE_PACK_DIR`` 覆盖（测试/脚本用）。"""

    raw = os.getenv("SENTINEL_EXPERIENCE_PACK_DIR", "").strip()
    return Path(raw) if raw else DEFAULT_PACK_DIR


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ExperienceError(
            "EXPERIENCE_PACK_MISSING",
            f"缺少只读数据文件：{path}",
            status_code=422,
            details={"path": str(path)},
        ) from exc
    except (OSError, UnicodeError, ValueError) as exc:
        raise ExperienceError(
            "EXPERIENCE_SOURCE_INVALID",
            f"数据文件无法解析：{path.name}（{exc}）",
            status_code=422,
            details={"path": str(path)},
        ) from exc


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ExperienceError(
            "EXPERIENCE_PACK_MISSING",
            f"缺少只读数据文件：{path}",
            status_code=422,
            details={"path": str(path)},
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise ExperienceError(
            "EXPERIENCE_SOURCE_INVALID",
            f"数据文件无法读取：{path.name}（{exc}）",
            status_code=422,
            details={"path": str(path)},
        ) from exc
    rows: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ExperienceError(
                "EXPERIENCE_SOURCE_INVALID",
                f"数据文件 {path.name} 第 {lineno} 行 JSON 解析失败：{exc}",
                status_code=422,
                details={"path": str(path), "line": lineno},
            ) from exc
        if not isinstance(obj, dict):
            raise ExperienceError(
                "EXPERIENCE_SOURCE_INVALID",
                f"数据文件 {path.name} 第 {lineno} 行不是 JSON 对象",
                status_code=422,
                details={"path": str(path), "line": lineno},
            )
        rows.append(obj)
    return rows


def load_reference(pack_dir: str | Path | None = None) -> dict[str, Any]:
    """只读机制/动作/数据包版本等参考目录（不读 outcomes/events）。"""

    pack = Path(pack_dir) if pack_dir is not None else default_pack_dir()
    mechanism_catalog = _read_json(pack / "eval" / "mechanism_catalog.json")
    action_catalog = _read_json(pack / "eval" / "action_catalog.json")
    manifest_path = pack / "manifest.json"
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        loaded = _read_json(manifest_path)
        if isinstance(loaded, dict):
            manifest = loaded

    mechanisms = mechanism_catalog.get("mechanisms") if isinstance(mechanism_catalog, dict) else None
    actions = action_catalog.get("actions") if isinstance(action_catalog, dict) else None
    if not isinstance(mechanisms, list) or not mechanisms:
        raise ExperienceError(
            "EXPERIENCE_SOURCE_INVALID",
            "mechanism_catalog.json 缺少非空 mechanisms 列表",
            status_code=422,
        )
    if not isinstance(actions, list) or not actions:
        raise ExperienceError(
            "EXPERIENCE_SOURCE_INVALID",
            "action_catalog.json 缺少非空 actions 列表",
            status_code=422,
        )

    mechanism_by_id = {
        item["mechanism_id"]: item
        for item in mechanisms
        if isinstance(item, dict) and isinstance(item.get("mechanism_id"), str)
    }
    action_by_code = {
        item["code"]: item
        for item in actions
        if isinstance(item, dict) and isinstance(item.get("code"), str)
    }
    dataset_version = (
        manifest.get("datasetVersion")
        or (mechanism_catalog.get("dataset_version") if isinstance(mechanism_catalog, dict) else None)
        or (action_catalog.get("dataset_version") if isinstance(action_catalog, dict) else None)
        or DATASET_VERSION
    )
    as_of = manifest.get("asOfDate") or DEFAULT_AS_OF
    return {
        "pack_dir": pack,
        "mechanisms": mechanisms,
        "actions": actions,
        "mechanism_by_id": mechanism_by_id,
        "action_by_code": action_by_code,
        "dataset_version": dataset_version,
        "as_of": as_of,
        "manifest": manifest,
    }


# ---------------------------------------------------------------------------
# 机制标题 / 口径文本
# ---------------------------------------------------------------------------

_TITLE_SPLIT_RE = re.compile(r"[，。；：]")
_LEAK_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(dev|locked|locked_test|experience_source)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_CASE_ID_RE = re.compile(r"CASE-\d+")


def short_mechanism_title(root_cause_text: str | None, mechanism_id: str, max_len: int = 40) -> str:
    """从 root_cause_text 截取首个分句作为卡片标题（确定性、无 LLM）。"""

    text = (root_cause_text or "").strip()
    if text:
        head = _TITLE_SPLIT_RE.split(text, maxsplit=1)[0].strip(" ：:，。；")
        if len(head) > max_len:
            head = head[:max_len].rstrip() + "…"
        if head:
            return head
    return mechanism_id


def title_for_mechanism(mechanism: dict[str, Any]) -> str:
    return short_mechanism_title(
        mechanism.get("root_cause_text"), str(mechanism.get("mechanism_id") or "")
    )


def _metric_ids_for(mechanism: dict[str, Any], events: list[dict[str, Any]]) -> list[str]:
    """卡片可过滤的主指标集合：机制目录 primary_metrics ∪ source 事件实际主指标。"""

    out: list[str] = []
    declared = mechanism.get("primary_metrics")
    if not isinstance(declared, list) or not declared:
        declared = [mechanism.get("primary_metric")] if mechanism.get("primary_metric") else []
    for metric in declared:
        if isinstance(metric, str) and metric and metric not in out:
            out.append(metric)
    observed = Counter(
        e["metric_id"] for e in events if isinstance(e.get("metric_id"), str) and e.get("metric_id")
    )
    for metric, _count in sorted(observed.items(), key=lambda kv: (-kv[1], kv[0])):
        if metric not in out:
            out.append(metric)
    return out


# ---------------------------------------------------------------------------
# 动作统计（纯函数，便于单测）
# ---------------------------------------------------------------------------

_SINGLE_RANK_EXTRA_KEYS = ("eligible_for_preferred", "rank", "is_preferred")


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _round_rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def build_action_row(rows: list[dict[str, Any]], action_entry: dict[str, Any]) -> dict[str, Any]:
    """按一个 机制×动作 的 trial 行计算冻结口径指标。

    ``rows`` 是同一机制、同一因层（单因或双因）、同一 action_code 的 outcomes。
    """

    n_trials = len(rows)
    approved = [row for row in rows if row.get("approved") is True]
    n_approved = len(approved)
    successes = [row for row in approved if row.get("success") is True]
    n_success = len(successes)
    n_recovered = sum(1 for row in approved if row.get("metric_recovered") is True)
    n_reopened = sum(1 for row in approved if row.get("reopened") is True)

    recovery_days = [
        float(row["recovery_days"])
        for row in successes
        if row.get("recovery_days") is not None
    ]
    satisfaction_values = [
        float(row["satisfaction_delta"])
        for row in approved
        if row.get("satisfaction_delta") is not None
    ]
    cost_values = [
        float(row["cost"]) for row in approved if row.get("cost") is not None
    ]

    return {
        "action_code": action_entry["code"],
        "action_name": action_entry.get("name", ""),
        "n_trials": n_trials,
        "n_not_approved": n_trials - n_approved,
        "n_approved": n_approved,
        "n_approved_success": n_success,
        "success_rate": _round_rate(n_success, n_approved),
        "metric_recovery_rate": _round_rate(n_recovered, n_approved),
        "avg_recovery_days": _mean(recovery_days),
        "reopen_rate": _round_rate(n_reopened, n_approved),
        "avg_satisfaction_delta": _mean(satisfaction_values),
        "avg_cost": _mean(cost_values),
        "insufficient_sample": n_approved < MIN_APPROVED,
    }


def _preferred_sort_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """单因首选排序：success_rate 高 → n_approved 多 → avg_cost 低 → code 字典序。

    排序基于已经序列化的统计值（4 位小数），保证“卡片上展示的数字”即可解释排序。
    """

    return (
        -float(row["success_rate"]),
        -int(row["n_approved"]),
        float(row["avg_cost"]) if row.get("avg_cost") is not None else float("inf"),
        str(row["action_code"]),
    )


def select_preferred_action(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """从单因动作统计行中选出 preferred；没有动作达到最小样本 → None。"""

    eligible = [
        row
        for row in rows
        if int(row.get("n_approved") or 0) >= MIN_APPROVED and row.get("success_rate") is not None
    ]
    if not eligible:
        return None
    return min(eligible, key=_preferred_sort_key)


def rank_single_actions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给单因候选动作打 rank/is_preferred；未达最小样本者排后且不参与首选。

    返回新列表（不原地修改入参）；eligible 按首选排序键在前，其余按
    n_approved 降序 → success_rate 降序 → action_code 字典序。
    """

    eligible = [
        dict(row)
        for row in rows
        if int(row.get("n_approved") or 0) >= MIN_APPROVED and row.get("success_rate") is not None
    ]
    ineligible = [
        dict(row)
        for row in rows
        if not (
            int(row.get("n_approved") or 0) >= MIN_APPROVED
            and row.get("success_rate") is not None
        )
    ]
    eligible.sort(key=_preferred_sort_key)
    ineligible.sort(
        key=lambda row: (
            -int(row.get("n_approved") or 0),
            -(float(row["success_rate"]) if row.get("success_rate") is not None else -1.0),
            str(row["action_code"]),
        )
    )
    for index, row in enumerate(eligible, start=1):
        row["eligible_for_preferred"] = True
        row["rank"] = index
        row["is_preferred"] = index == 1
    for row in ineligible:
        row["eligible_for_preferred"] = False
        row["rank"] = None
        row["is_preferred"] = False
    return eligible + ineligible


def _stats_brief(row: dict[str, Any]) -> str:
    """把动作统计行转成不自造数字的一句理由。"""

    n_approved = int(row.get("n_approved") or 0)
    if n_approved == 0:
        return f"n_trials={row.get('n_trials', 0)}，无审批通过样本"
    parts = [
        (
            f"{row.get('n_approved_success', 0)}/{n_approved} 成功"
            f"（成功率 {float(row['success_rate']) * 100:.1f}%）"
        )
    ]
    if row.get("avg_recovery_days") is not None:
        parts.append(f"平均恢复 {float(row['avg_recovery_days']):.1f} 天")
    if row.get("reopen_rate") is not None:
        parts.append(f"复发率 {float(row['reopen_rate']) * 100:.1f}%")
    return "，".join(parts)


def recommendation_reason(row: dict[str, Any]) -> str:
    """初始 preferred 的自动理由：所有数字都来自该动作统计行。"""

    return (
        f"仅基于单因审批通过 trials：{_stats_brief(row)}。"
        f"在达到最小样本 {MIN_APPROVED} 的候选中按成功率、样本量、平均绝对成本、动作代码排序居首。"
    )


def action_reason_for_stats(action_code: str, action_stats: dict[str, Any]) -> str:
    """PATCH 未提供 reason 时，用统计自动补齐推荐理由（不编造）。"""

    single = action_stats.get("single_cause") or {}
    for row in single.get("actions") or []:
        if row.get("action_code") == action_code:
            return f"人工选择；单因审批通过 trials：{_stats_brief(row)}。"
    dual = action_stats.get("dual_cause") or {}
    for row in dual.get("actions") or []:
        if row.get("action_code") == action_code:
            return (
                f"人工选择；该动作仅出现在双因回流样本中（{_stats_brief(row)}），"
                "单因样本中无该动作统计。"
            )
    return "人工选择；该动作未出现在本机制的回流样本中，无统计依据。"


def _build_action_stats(
    mechanism: dict[str, Any],
    events: list[dict[str, Any]],
    outcomes: list[dict[str, Any]],
    action_by_code: dict[str, dict[str, Any]],
    mechanism_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    single_outcomes = [o for o in outcomes if len(o.get("cause_ids") or []) == 1]
    dual_outcomes = [o for o in outcomes if len(o.get("cause_ids") or []) == 2]
    single_events = [
        e for e in events if len((e.get("ground_truth") or {}).get("causes") or []) == 1
    ]
    dual_events = [
        e for e in events if len((e.get("ground_truth") or {}).get("causes") or []) == 2
    ]

    def _rows_for(subset: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for outcome in subset:
            grouped[outcome["action_code"]].append(outcome)
        return [
            build_action_row(grouped[code], action_by_code[code]) for code in sorted(grouped)
        ]

    single_rows = rank_single_actions(_rows_for(single_outcomes))
    dual_rows = _rows_for(dual_outcomes)  # 按 action_code 字典序，不标 preferred/rank
    preferred_row = next((row for row in single_rows if row.get("is_preferred")), None)
    data_insufficient = preferred_row is None

    # 双因共现：主因之外的次因 mechanism_id 出现次数（按双因 source case 计）。
    cooccurrence_counter: Counter[str] = Counter()
    for event in dual_events:
        gt = event.get("ground_truth") or {}
        primary = gt.get("primary_mechanism_id") or gt.get("mechanism_id")
        cause_ids = [
            cause.get("mechanism_id")
            for cause in (gt.get("causes") or [])
            if isinstance(cause, dict) and cause.get("mechanism_id")
        ]
        for cause_id in cause_ids:
            if cause_id != primary:
                cooccurrence_counter[cause_id] += 1
    cooccurrence = [
        {
            "mechanism_id": other_id,
            "title": title_for_mechanism(mechanism_by_id.get(other_id, {})),
            "count": count,
        }
        for other_id, count in sorted(
            cooccurrence_counter.items(), key=lambda kv: (-kv[1], kv[0])
        )
    ]

    return {
        "min_approved": MIN_APPROVED,
        "single_cause": {
            "n_cases": len(single_events),
            "n_outcomes": len(single_outcomes),
            "n_actions": len(single_rows),
            "preferred_action_code": (
                preferred_row["action_code"] if preferred_row is not None else None
            ),
            "preferred_action_name": (
                preferred_row["action_name"] if preferred_row is not None else None
            ),
            "data_insufficient": data_insufficient,
            "selection_rule": (
                "仅从单因样本 n_approved ≥ 5 的候选中选择：success_rate 最高；"
                "平局依次比较 n_approved 更多、avg_cost 更低、action_code 字典序；"
                "双因样本不参与。未达最小样本者不标 preferred。"
            ),
            "actions": single_rows,
        },
        "dual_cause": {
            "n_cases": len(dual_events),
            "n_outcomes": len(dual_outcomes),
            "n_actions": len(dual_rows),
            "cooccurrence": cooccurrence,
            "note": (
                "双因样本按主因机制汇总，仅说明共现机制与联合覆盖，"
                "不标 preferred、不参与单因首选动作排序。"
            ),
            "actions": dual_rows,
        },
        "methodology": {
            "unit": "一个 outcome trial 为一行；同一 case 的同一动作有 5 个独立 trial，不按 case 去重。",
            "denominator": (
                "success_rate / metric_recovery_rate / reopen_rate / "
                "avg_satisfaction_delta / avg_cost 均以 approved=true 的 trials 为分母；"
                "n_trials 为全部 trials。"
            ),
            "approved_false": (
                "approved=false 的 trials 单列在 n_not_approved，不计作动作失败，"
                "也不进入效果分母。"
            ),
            "success_rate": "n_approved_success / n_approved；n_approved=0 时为 null。",
            "metric_recovery_rate": (
                "approved 中 metric_recovered=true 的比例；WIP 数据中与 success_rate 相等，"
                "仍分别计算返回。"
            ),
            "avg_recovery_days": (
                "仅对 approved 且 success 的 trials 的 recovery_days 取均值；无成功样本时为 null。"
            ),
            "reopen_rate": "approved 中 reopened=true 的比例。",
            "avg_satisfaction_delta": "approved 的 satisfaction_delta 均值。",
            "avg_cost": "approved 的 cost 均值；absolute cost（绝对成本），不是相对降幅。",
            "insufficient_sample": "n_approved < min_approved 时为 true；不参与 preferred 选择。",
            "single_cause_ranking": (
                "首选动作仅由单因样本排序：success_rate → n_approved → avg_cost 低 → "
                "action_code 字典序；双因结果不能用于给单因首选排序。"
            ),
            "dual_cause_usage": (
                "双因只作共现机制（cooccurrence）与联合覆盖说明，不标 preferred、不排名。"
            ),
            "cooccurrence": (
                "cooccurrence 统计双因样本中主因之外的次因 mechanism_id 出现次数（按 case 计）。"
            ),
            "rounding": (
                "比率、天数与均值输出保留 4 位小数；排序与推荐理由使用这些输出值。"
            ),
        },
    }


# ---------------------------------------------------------------------------
# 诊断提示 / 注意事项 / 来源清单
# ---------------------------------------------------------------------------


def _sorted_counts(counter: Counter[str]) -> list[tuple[str, int]]:
    return sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))


def build_diagnosis_hints(mechanism: dict[str, Any], events: list[dict[str, Any]]) -> list[str]:
    """只从 source 事件做四类汇总：主指标、下钻维度、证据类型、单双因样本数。"""

    metric_counts = Counter(
        e["metric_id"] for e in events if isinstance(e.get("metric_id"), str) and e.get("metric_id")
    )
    drill_counts: Counter[str] = Counter()
    kind_counts: Counter[str] = Counter()
    single_cases = 0
    dual_cases = 0
    for event in events:
        gt = event.get("ground_truth") or {}
        causes = gt.get("causes") or []
        if len(causes) == 1:
            single_cases += 1
        elif len(causes) == 2:
            dual_cases += 1
        drill_path = gt.get("expected_drill_path") or []
        if isinstance(drill_path, list):
            for dim in drill_path:
                if isinstance(dim, str) and dim:
                    drill_counts[dim] += 1
        evidence = gt.get("evidence") or {}
        for ref_group in evidence.get("primary_sufficient_sets") or []:
            if not isinstance(ref_group, list):
                continue
            for ref in ref_group:
                if isinstance(ref, str) and ref:
                    kind = ref.split("#", 1)[0] or "unknown"
                    kind_counts[kind] += 1

    metric_parts = [f"{metric} {count} 例" for metric, count in _sorted_counts(metric_counts)]
    drill_parts = [
        f"{dim} {count}" for dim, count in _sorted_counts(drill_counts)[:6]
    ]
    kind_parts = [f"{kind} {count}" for kind, count in _sorted_counts(kind_counts)]
    hints = [
        "回流样本主指标频次：" + ("、".join(metric_parts) if metric_parts else "无") + "。",
        "常见下钻维度（出现次数，前 6）："
        + ("、".join(drill_parts) if drill_parts else "无")
        + "。",
        "常见证据类型（主充分集中的证据条数）："
        + ("、".join(kind_parts) if kind_parts else "无")
        + "。",
        (
            f"回流样本构成：单因 {single_cases} 例、双因 {dual_cases} 例；"
            "单因样本用于首选动作排序，双因样本仅作共现与联合覆盖说明。"
        ),
    ]
    return hints


def _build_precautions(
    data_insufficient: bool, dataset_version: str, as_of: str
) -> list[str]:
    items = [
        "经验卡只是排查先验，不是证据；结论须由本轮业务数据与证据核验支持，不能把卡号或版本号当作证据引用。",
        "动作效果仅统计审批通过（approved=true）的 trials；审批未通过的 trials 单列为 n_not_approved，不计作动作失败。",
        "单因与双因分层统计：首选动作只由单因样本排序；双因样本只用于共现机制与联合覆盖说明，不参与首选排序。",
        "成本为动作目录中的绝对成本（非相对降幅）；恢复天数、复发率、满意度变化均为审批通过样本的统计值。",
        f"本卡由 {dataset_version} 合成数据的回流样本确定性统计生成（as_of {as_of}），未调用模型，不代表真实因果效应。",
    ]
    if data_insufficient:
        items.insert(
            1,
            f"数据不足：单因样本中没有动作达到最小 approved 样本数（n_approved ≥ {MIN_APPROVED}），"
            "本卡不提供首选动作。",
        )
    return items


def _event_cause_ids(event: dict[str, Any]) -> list[str]:
    gt = event.get("ground_truth") or {}
    return [
        cause.get("mechanism_id")
        for cause in (gt.get("causes") or [])
        if isinstance(cause, dict) and cause.get("mechanism_id")
    ]


def _build_sources(
    mechanism: dict[str, Any],
    events: list[dict[str, Any]],
    outcomes: list[dict[str, Any]],
    dataset_version: str,
    as_of: str,
) -> dict[str, Any]:
    """管理端来源清单（含 case_id/refs/原始 outcomes；绝不进入模型可见输出）。"""

    cases: list[dict[str, Any]] = []
    for event in sorted(events, key=lambda item: str(item.get("case_id"))):
        gt = event.get("ground_truth") or {}
        evidence = gt.get("evidence") or {}
        causes = [
            {
                "mechanism_id": cause.get("mechanism_id"),
                "family": cause.get("family"),
                "label": cause.get("label"),
                "share": cause.get("share"),
            }
            for cause in (gt.get("causes") or [])
            if isinstance(cause, dict)
        ]
        cases.append(
            {
                "case_id": event.get("case_id"),
                "metric_id": event.get("metric_id"),
                "metric_name": event.get("metric_name"),
                "scope": event.get("scope"),
                "window_start": event.get("window_start"),
                "window_end": event.get("window_end"),
                "detected_at": event.get("detected_at"),
                "observed_value": event.get("observed_value"),
                "baseline_value": event.get("baseline_value"),
                "deviation_ratio": event.get("deviation_ratio"),
                "zscore": event.get("zscore"),
                "primary_mechanism_id": gt.get("primary_mechanism_id") or gt.get("mechanism_id"),
                "cause_count": len(causes),
                "causes": causes,
                "expected_actions": list(gt.get("expected_actions") or []),
                "expected_owner": gt.get("expected_owner"),
                "expected_sop": gt.get("expected_sop"),
                "expected_drill_path": list(gt.get("expected_drill_path") or []),
                "primary_sufficient_sets": list(evidence.get("primary_sufficient_sets") or []),
                "secondary_sufficient_sets": list(
                    evidence.get("secondary_sufficient_sets") or []
                ),
                "support_refs": list(evidence.get("support_refs") or []),
                "distractor_refs": list(evidence.get("distractor_refs") or []),
                "expected_evidence_refs": list(gt.get("expected_evidence_refs") or []),
            }
        )

    single_cases = sum(
        1 for event in events if len(_event_cause_ids(event)) == 1
    )
    dual_cases = sum(1 for event in events if len(_event_cause_ids(event)) == 2)
    raw_outcomes = [dict(outcome) for outcome in sorted(outcomes, key=lambda o: str(o.get("outcome_id")))]
    return {
        "dataset_version": dataset_version,
        "as_of": as_of,
        "split": SOURCE_SPLIT,
        "case_count": len(cases),
        "outcome_count": len(raw_outcomes),
        "single_cause_case_count": single_cases,
        "dual_cause_case_count": dual_cases,
        "cases": cases,
        "outcomes": raw_outcomes,
    }


# ---------------------------------------------------------------------------
# 单卡生成
# ---------------------------------------------------------------------------

# 一句话适用场景：按机制人工写，避免统一模板和英文指标 ID（前端列表直接展示）
_SCENARIO_BY_MECHANISM: dict[str, str] = {
    "FW_RELEASE_REGRESSION": "某个固件版本发布后，同产品、同版本的升级异常工单集中冒出来，并伴随未关闭工单上涨时。",
    "ONBOARDING_WAVE": "新签合同和新客户集中上线，开通、初始化类工单一下子增多时。",
    "CARE_CALLBACK_WAVE": "回访、关怀或满意度调查集中开展，带来一波工单增量时。",
    "ASSIGNEE_CAPACITY_OVERFLOW": "少数客服名下积压和超期工单一起升高，问题集中在个别人或小组时。",
    "PRIORITY_MIX_SHIFT": "高优先级/紧急工单占比明显升高，超期开始分散到多个客服时。",
    "CATEGORY_PROCESS_BOTTLENECK": "某一类工单的超期和积压一起升高，处理记录里反复出现审批、跨组等待时。",
    "RESOLUTION_QUALITY_DECLINE": "满意度下降，低分评价集中在没修好、重复报障上时。",
    "EXPECTATION_GAP_AFTER_CHANGE": "发布或活动之后满意度下滑，低分评价在说预期不一致、宣传不符时。",
    "BACKLOG_WAIT_PENALTY": "满意度下降，低分评价集中在等待过久、迟迟未处理，相关工单已超期或积压时。",
    "CAMPAIGN_END_WITHOUT_RENEWAL": "某期营销活动结束后订单量明显走低，且没有新活动接上时。",
    "PROMO_TRAFFIC_SPILLOVER": "促销活动期间订单和咨询工单一起冲高，工单多与活动开通、权益咨询有关时。",
    "LEAD_CHANNEL_DROUGHT": "某个线索来源的线索量和转化同时走低，订单随之下滑时。",
    "CONTRACT_EXPIRY_WAVE": "未来 30 天内到期的合同金额在窗口里明显抬升，需要提前安排续约时。",
    "NON_RENEWAL_AT_RISK": "一批合同在窗口开始前已经到期，之后 30 天没有形成续约时。",
    "CONTRACT_TERMINATION_WAVE": "窗口内集中出现一批提前终止的合同，有效合同金额随之回落时。",
}


def build_card_content(
    mechanism: dict[str, Any],
    events: list[dict[str, Any]],
    outcomes: list[dict[str, Any]],
    reference: dict[str, Any],
) -> dict[str, Any]:
    """生成一张卡的完整内容（不含 DB 元数据 id/version/status/时间）。"""

    mechanism_id = mechanism["mechanism_id"]
    events = sorted(events, key=lambda item: str(item.get("case_id")))
    outcomes = sorted(outcomes, key=lambda item: str(item.get("outcome_id")))
    action_by_code = reference["action_by_code"]
    mechanism_by_id = reference["mechanism_by_id"]
    dataset_version = reference["dataset_version"]
    as_of = reference["as_of"]

    title = title_for_mechanism(mechanism)
    metric_ids = _metric_ids_for(mechanism, events)
    applicable_scenario = _SCENARIO_BY_MECHANISM.get(
        mechanism_id, f"当{title}相关的指标出现异常时，可先按诊断提示核验。"
    )

    diagnosis_hints = build_diagnosis_hints(mechanism, events)
    action_stats = _build_action_stats(
        mechanism, events, outcomes, action_by_code, mechanism_by_id
    )
    single = action_stats["single_cause"]
    data_insufficient = bool(single["data_insufficient"])
    preferred_code = single["preferred_action_code"]
    if preferred_code:
        preferred_row = next(
            row for row in single["actions"] if row["action_code"] == preferred_code
        )
        recommended_actions = [
            {
                "action_code": preferred_row["action_code"],
                "action_name": preferred_row["action_name"],
                "is_primary": True,
                "reason": recommendation_reason(preferred_row),
            }
        ]
    else:
        recommended_actions = []
    precautions = _build_precautions(data_insufficient, dataset_version, as_of)
    sources = _build_sources(mechanism, events, outcomes, dataset_version, as_of)

    card: dict[str, Any] = {
        "card_id": mechanism_id,
        "mechanism_id": mechanism_id,
        "title": title,
        "applicable_scenario": applicable_scenario,
        "diagnosis_hints": diagnosis_hints,
        "recommended_actions": recommended_actions,
        "precautions": precautions,
        "action_stats": action_stats,
        "metric_ids": metric_ids,
        "sources": sources,
        "data_insufficient": data_insufficient,
        "data_version": dataset_version,
        "as_of": as_of,
        "source_case_count": sources["case_count"],
        "outcome_count": sources["outcome_count"],
    }
    card["content_hash"] = compute_content_hash(card)

    # 生成即自检：字段齐全、类型正确（版本/状态/元数据由 store 在入库时补齐）。
    validated = ExperienceCard.model_validate(
        {
            **card,
            "id": f"{mechanism_id}:v1",
            "version": 1,
            "status": "draft",
            "revision": 1,
            "created_by": "system:rebuild",
            "created_at": "1970-01-01T00:00:00Z",
            "updated_at": "1970-01-01T00:00:00Z",
            "published_by": None,
            "published_at": None,
        }
    )
    dumped = validated.model_dump()
    dumped.pop("id", None)
    dumped.pop("version", None)
    dumped.pop("status", None)
    dumped.pop("revision", None)
    dumped.pop("created_by", None)
    dumped.pop("created_at", None)
    dumped.pop("updated_at", None)
    dumped.pop("published_by", None)
    dumped.pop("published_at", None)
    dumped["content_hash"] = card["content_hash"]
    return dumped


# ---------------------------------------------------------------------------
# 来源数据加载与生成前校验
# ---------------------------------------------------------------------------


def _load_and_validate(
    pack_dir: str | Path | None = None, *, allow_growth: bool = False
) -> dict[str, Any]:
    """加载并校验经验来源数据。

    ``allow_growth=False``（默认）维持冻结 v2 快照的严格口径（120 source /
    每机制 8=5+3 / 1200 outcomes / 每 source case 10 条 5+5）。
    ``allow_growth=True`` 用于真实运营中增量累积的新 source case/outcomes：
    只要求不低于原始最小规模、每 source case 至少一条有效 outcome，
    其余结构/一致性校验保持不变。
    """
    reference = load_reference(pack_dir)
    pack = reference["pack_dir"]
    mechanisms: list[dict[str, Any]] = reference["mechanisms"]
    actions: list[dict[str, Any]] = reference["actions"]
    action_by_code: dict[str, dict[str, Any]] = reference["action_by_code"]
    mechanism_by_id: dict[str, dict[str, Any]] = reference["mechanism_by_id"]
    errors: list[str] = []

    # --- 目录结构 -----------------------------------------------------------
    mechanism_ids: list[str] = []
    for index, mechanism in enumerate(mechanisms):
        if not isinstance(mechanism, dict) or not isinstance(mechanism.get("mechanism_id"), str):
            errors.append(f"mechanism_catalog 第 {index + 1} 项缺少 mechanism_id")
            continue
        mechanism_ids.append(mechanism["mechanism_id"])
    if len(mechanisms) != 15:
        errors.append(f"机制目录应为 15 个，实际 {len(mechanisms)} 个")
    duplicated_mechs = [mid for mid, count in Counter(mechanism_ids).items() if count > 1]
    if duplicated_mechs:
        errors.append(f"机制目录存在重复 mechanism_id：{duplicated_mechs}")
    action_codes: list[str] = []
    for index, action in enumerate(actions):
        if not isinstance(action, dict) or not isinstance(action.get("code"), str):
            errors.append(f"action_catalog 第 {index + 1} 项缺少 code")
            continue
        action_codes.append(action["code"])
    duplicated_actions = [code for code, count in Counter(action_codes).items() if count > 1]
    if duplicated_actions:
        errors.append(f"动作目录存在重复 code：{duplicated_actions}")
    for mechanism in mechanisms:
        if not isinstance(mechanism, dict):
            continue
        mechanism_id = mechanism.get("mechanism_id")
        referenced = [
            *([mechanism.get("action")] if mechanism.get("action") else []),
            *(mechanism.get("recommended_action_codes") or []),
            *(mechanism.get("expected_actions") or []),
        ]
        for code in referenced:
            if code not in action_by_code:
                errors.append(f"{mechanism_id} 引用了不存在的动作 code：{code}")

    # --- 数据包版本 ---------------------------------------------------------
    if reference["dataset_version"] != DATASET_VERSION:
        errors.append(
            f"dataset_version 应为 {DATASET_VERSION}，实际 {reference['dataset_version']}"
        )

    # --- splits -------------------------------------------------------------
    splits = _read_json(pack / "eval" / "splits.json")
    if not isinstance(splits, dict):
        raise ExperienceError(
            "EXPERIENCE_SOURCE_INVALID", "splits.json 不是 JSON 对象", status_code=422
        )
    key_case_lists = splits.get("key_case_lists") or {}
    source_ids_from_splits = key_case_lists.get("experience_source_case_ids")
    if not isinstance(source_ids_from_splits, list):
        errors.append("splits.json 缺少 key_case_lists.experience_source_case_ids")
        source_ids_from_splits = []
    if len(source_ids_from_splits) < 120 if allow_growth else len(source_ids_from_splits) != 120:
        errors.append(
            f"splits.json 中 experience_source case 应{'≥' if allow_growth else '为'} 120 条，"
            f"实际 {len(source_ids_from_splits)} 条"
        )
    split_counts = splits.get("split_counts") or {}
    source_split_count = split_counts.get("experience_source")
    if allow_growth:
        if not isinstance(source_split_count, int) or source_split_count < 120:
            errors.append(
                f"splits.json split_counts.experience_source 应≥120，实际 {source_split_count!r}"
            )
    elif source_split_count != 120:
        errors.append(
            f"splits.json split_counts.experience_source 应为 120，"
            f"实际 {split_counts.get('experience_source')}"
        )

    # --- 事件 ---------------------------------------------------------------
    all_events = _read_jsonl(pack / "anomaly_events.jsonl")
    source_events: list[dict[str, Any]] = []
    for event in all_events:
        gt = event.get("ground_truth")
        if isinstance(gt, dict) and gt.get("split") == SOURCE_SPLIT:
            source_events.append(event)
    if allow_growth:
        if len(source_events) < 120:
            errors.append(f"source 事件应≥120 条，实际 {len(source_events)} 条")
    elif len(source_events) != 120:
        errors.append(f"source 事件应为 120 条，实际 {len(source_events)} 条")

    source_case_ids: list[str] = []
    source_primary: dict[str, str] = {}
    source_causes: dict[str, list[str]] = {}
    mech_all: Counter[str] = Counter()
    mech_single: Counter[str] = Counter()
    mech_dual: Counter[str] = Counter()
    for event in source_events:
        case_id = event.get("case_id")
        gt = event.get("ground_truth") if isinstance(event.get("ground_truth"), dict) else {}
        if not isinstance(case_id, str) or not case_id:
            errors.append("source 事件缺少 case_id")
            continue
        source_case_ids.append(case_id)
        primary = gt.get("primary_mechanism_id") or gt.get("mechanism_id")
        causes = gt.get("causes")
        if not isinstance(primary, str) or primary not in mechanism_by_id:
            errors.append(f"{case_id} 主机制不在机制目录：{primary}")
            continue
        if not isinstance(causes, list) or len(causes) not in (1, 2):
            errors.append(f"{case_id} causes 应为 1 或 2 个，实际 {causes!r}")
            continue
        cause_ids = [
            cause.get("mechanism_id") if isinstance(cause, dict) else None for cause in causes
        ]
        if any(cause_id not in mechanism_by_id for cause_id in cause_ids):
            errors.append(f"{case_id} causes 含不在机制目录的 mechanism_id：{cause_ids}")
            continue
        if len(set(cause_ids)) != len(cause_ids):
            errors.append(f"{case_id} causes 含重复机制：{cause_ids}")
            continue
        if primary not in cause_ids:
            errors.append(f"{case_id} 主机制 {primary} 不在 causes {cause_ids} 中")
            continue
        if len(cause_ids) == 1 and cause_ids[0] != primary:
            errors.append(f"{case_id} 单因 cause 应等于主机制 {primary}，实际 {cause_ids}")
            continue
        metric_id = event.get("metric_id")
        if not isinstance(metric_id, str) or not metric_id:
            errors.append(f"{case_id} 缺少 metric_id")
        drill_path = gt.get("expected_drill_path")
        if not isinstance(drill_path, list):
            errors.append(f"{case_id} expected_drill_path 应为列表")
        evidence = gt.get("evidence")
        if not isinstance(evidence, dict) or not isinstance(
            evidence.get("primary_sufficient_sets"), list
        ):
            errors.append(f"{case_id} 缺少 evidence.primary_sufficient_sets 列表")
        source_primary[case_id] = primary
        source_causes[case_id] = cause_ids
        mech_all[primary] += 1
        if len(cause_ids) == 1:
            mech_single[primary] += 1
        else:
            mech_dual[primary] += 1

    duplicated_cases = [cid for cid, count in Counter(source_case_ids).items() if count > 1]
    if duplicated_cases:
        errors.append(f"source 事件 case_id 重复：{duplicated_cases}")
    if set(source_ids_from_splits) != set(source_case_ids):
        errors.append("splits.json 的 source case 清单与 anomaly_events.jsonl 不一致")
    other_split_ids = set()
    for key in ("dev_case_ids", "locked_test_case_ids", "robustness_case_ids"):
        value = key_case_lists.get(key)
        if isinstance(value, list):
            other_split_ids.update(str(item) for item in value)
    leaked_split_ids = sorted(set(source_case_ids) & other_split_ids)
    if leaked_split_ids:
        errors.append(f"source 事件混入 dev/locked/robustness case：{leaked_split_ids[:5]}")
    for mechanism_id in mechanism_ids:
        total = mech_all.get(mechanism_id, 0)
        single = mech_single.get(mechanism_id, 0)
        dual = mech_dual.get(mechanism_id, 0)
        if allow_growth:
            if total < 8 or single < 5 or dual < 3:
                errors.append(
                    f"每机制 source 至少 8（5 单因+3 双因），{mechanism_id} 实际 {total}（{single}+{dual}）"
                )
        elif total != 8 or single != 5 or dual != 3:
            errors.append(
                f"每机制 source 应为 8（5 单因+3 双因），{mechanism_id} 实际 {total}（{single}+{dual}）"
            )

    # --- outcomes -----------------------------------------------------------
    outcomes = _read_jsonl(pack / "eval" / "experience_outcomes.jsonl")
    if allow_growth:
        if len(outcomes) < 1200:
            errors.append(f"outcomes 应≥1200 行，实际 {len(outcomes)} 行")
    elif len(outcomes) != 1200:
        errors.append(f"outcomes 应为 1200 行，实际 {len(outcomes)} 行")
    outcome_ids: set[str] = set()
    outcomes_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for index, outcome in enumerate(outcomes):
        oid = outcome.get("outcome_id")
        if not isinstance(oid, str) or not oid:
            errors.append(f"outcomes 第 {index + 1} 行缺少 outcome_id")
        elif oid in outcome_ids:
            errors.append(f"outcome_id 重复：{oid}")
        else:
            outcome_ids.add(oid)
        if outcome.get("split") != SOURCE_SPLIT:
            errors.append(f"{oid or index} 的 split 不是 {SOURCE_SPLIT}：{outcome.get('split')}")
        case_id = outcome.get("case_id")
        if not isinstance(case_id, str) or case_id not in source_primary:
            errors.append(f"{oid or index} 的 case_id 不在 source case 清单：{case_id}")
        else:
            outcomes_by_case[case_id].append(outcome)
        if outcome.get("mechanism_id") not in mechanism_by_id:
            errors.append(f"{oid or index} 的 mechanism_id 不在目录：{outcome.get('mechanism_id')}")
        if outcome.get("action_code") not in action_by_code:
            errors.append(f"{oid or index} 的 action_code 不在目录：{outcome.get('action_code')}")
        cause_ids = outcome.get("cause_ids")
        if not isinstance(cause_ids, list) or len(cause_ids) not in (1, 2):
            errors.append(f"{oid or index} 的 cause_ids 应为 1 或 2 个")
        elif any(cause not in mechanism_by_id for cause in cause_ids):
            errors.append(f"{oid or index} 的 cause_ids 含未知机制：{cause_ids}")
        elif isinstance(case_id, str) and case_id in source_primary:
            if outcome.get("mechanism_id") != source_primary[case_id]:
                errors.append(
                    f"{oid or index} 的 mechanism_id 与 source 事件主机制不一致"
                )
            if cause_ids != source_causes[case_id]:
                errors.append(f"{oid or index} 的 cause_ids 与 source 事件不一致")

    if set(outcomes_by_case) != set(source_primary):
        errors.append("outcomes 未覆盖全部 source case，或包含 source 之外的 case")
    for case_id in sorted(source_primary):
        rows = outcomes_by_case.get(case_id, [])
        if allow_growth:
            if not rows:
                errors.append(f"source case {case_id} 至少应有 1 条 outcome")
                continue
        elif len(rows) != 10:
            errors.append(f"source case {case_id} 应有 10 条 outcomes，实际 {len(rows)} 条")
            continue
        action_counts = Counter(row.get("action_code") for row in rows)
        if not allow_growth and len(action_counts) < 2:
            errors.append(f"source case {case_id} 的 outcomes 动作数不足 2")
        for action_code, count in action_counts.items():
            if not allow_growth and count != 5:
                errors.append(
                    f"source case {case_id} 动作 {action_code} 应有 5 个 trial，实际 {count} 个"
                )
        trial_keys = Counter((row.get("action_code"), row.get("trial_index")) for row in rows)
        if any(count != 1 for count in trial_keys.values()):
            errors.append(f"source case {case_id} 存在重复/缺失的 action×trial")
        recommended_codes: set[str] = set()
        for cause_id in source_causes[case_id]:
            recommended_codes.update(
                mechanism_by_id[cause_id].get("recommended_action_codes") or []
            )
        for row in rows:
            expected_flag = row.get("action_code") in recommended_codes
            if bool(row.get("is_recommended_action")) != expected_flag:
                errors.append(
                    f"source case {case_id} 的 is_recommended_action 与目录推荐动作不一致"
                )
                break

    if errors:
        summary = "；".join(errors[:12])
        raise ExperienceError(
            "EXPERIENCE_SOURCE_INVALID",
            f"v2 经验来源数据校验失败（{len(errors)} 项）：{summary}",
            status_code=422,
            details={"errors": errors[:100]},
        )

    return {
        **reference,
        "source_events": sorted(source_events, key=lambda e: str(e.get("case_id"))),
        "outcomes": sorted(outcomes, key=lambda o: str(o.get("outcome_id"))),
        "splits": splits,
    }


# ---------------------------------------------------------------------------
# 模型可见内容防泄漏校验
# ---------------------------------------------------------------------------

_MODEL_VISIBLE_FIELDS = (
    "title",
    "applicable_scenario",
    "diagnosis_hints",
    "recommended_actions",
    "precautions",
    "action_stats",
    "metric_ids",
)


def _collect_source_refs(source_events: list[dict[str, Any]]) -> list[str]:
    refs: set[str] = set()
    for event in source_events:
        gt = event.get("ground_truth") or {}
        evidence = gt.get("evidence") or {}
        for group in evidence.get("primary_sufficient_sets") or []:
            if isinstance(group, list):
                refs.update(str(ref) for ref in group if ref)
        for group in evidence.get("secondary_sufficient_sets") or []:
            if isinstance(group, list):
                refs.update(str(ref) for ref in group if ref)
        for key in ("support_refs", "distractor_refs"):
            for ref in evidence.get(key) or []:
                refs.add(str(ref))
        for ref in gt.get("expected_evidence_refs") or []:
            refs.add(str(ref))
    return sorted(refs)


def validate_model_safety(
    cards: list[dict[str, Any]], source_events: list[dict[str, Any]]
) -> list[str]:
    """扫描模型可见字段，确认不含 case_id、原始 symptom、evidence ref 或 dev/locked 标识。"""

    errors: list[str] = []
    case_ids = sorted({str(e.get("case_id")) for e in source_events if e.get("case_id")})
    symptoms = sorted(
        {
            str(e.get("symptom_text"))
            for e in source_events
            if isinstance(e.get("symptom_text"), str) and len(str(e.get("symptom_text"))) >= 8
        }
    )
    refs = _collect_source_refs(source_events)
    for card in cards:
        mechanism_id = card.get("mechanism_id")
        visible = {field: card.get(field) for field in _MODEL_VISIBLE_FIELDS}
        text = canonical_json(visible)
        for case_id in case_ids:
            if case_id in text:
                errors.append(f"{mechanism_id} 模型可见字段出现 case_id：{case_id}")
                break
        for symptom in symptoms:
            if symptom in text:
                errors.append(f"{mechanism_id} 模型可见字段出现原始 symptom")
                break
        for ref in refs:
            if ref and ref in text:
                errors.append(f"{mechanism_id} 模型可见字段出现 evidence ref：{ref}")
                break
        if _CASE_ID_RE.search(text):
            errors.append(f"{mechanism_id} 模型可见字段出现 CASE-xxx 模式")
        if "#" in text:
            errors.append(f"{mechanism_id} 模型可见字段出现引用样式 '#'")
        if "evidence_ref" in text.lower():
            errors.append(f"{mechanism_id} 模型可见字段出现 evidence_ref 字样")
        if _LEAK_TOKEN_RE.search(text):
            errors.append(f"{mechanism_id} 模型可见字段出现 locked/dev/experience_source 标识")
    return errors


# ---------------------------------------------------------------------------
# 对外生成入口
# ---------------------------------------------------------------------------


def generate_cards(
    pack_dir: str | Path | None = None, *, allow_growth: bool = False
) -> dict[str, Any]:
    """从冻结 v2 source 数据确定性生成 15 张卡内容（不落库、不调用 LLM）。

    返回 ``{"cards": [...], "pack": {...}, "checks": {...}}``；
    数据不满足冻结前置（source 120 / 每机制 8=5+3 / outcomes 1200 等）时抛
    ``ExperienceError``，不产出半成品。
    """

    data = _load_and_validate(pack_dir, allow_growth=allow_growth)
    reference = {
        "mechanism_by_id": data["mechanism_by_id"],
        "action_by_code": data["action_by_code"],
        "dataset_version": data["dataset_version"],
        "as_of": data["as_of"],
    }
    cards: list[dict[str, Any]] = []
    preferred_matches_catalog = 0
    for mechanism in data["mechanisms"]:
        mechanism_id = mechanism["mechanism_id"]
        events = [e for e in data["source_events"] if source_primary(e) == mechanism_id]
        outcomes = [o for o in data["outcomes"] if o.get("mechanism_id") == mechanism_id]
        card = build_card_content(mechanism, events, outcomes, reference)
        cards.append(card)
        stats = card["action_stats"]["single_cause"]
        catalog_actions = set(mechanism.get("recommended_action_codes") or [])
        if stats["preferred_action_code"] and stats["preferred_action_code"] in catalog_actions:
            preferred_matches_catalog += 1
        if card["content_hash"] != compute_content_hash(card):
            raise ExperienceError(
                "EXPERIENCE_OUTPUT_INVALID",
                f"{mechanism_id} 内容哈希自检失败",
                status_code=422,
            )

    # 输出层防泄漏：模型可见字段不得出现 case_id / symptom / ref / dev|locked。
    leak_errors = validate_model_safety(cards, data["source_events"])
    if leak_errors:
        raise ExperienceError(
            "EXPERIENCE_OUTPUT_INVALID",
            "生成内容未通过模型可见防泄漏校验：" + "；".join(leak_errors[:8]),
            status_code=422,
            details={"errors": leak_errors[:50]},
        )

    if len(cards) != 15:
        raise ExperienceError(
            "EXPERIENCE_OUTPUT_INVALID",
            f"生成卡片数应为 15，实际 {len(cards)}",
            status_code=422,
        )

    single_cases = sum(1 for e in data["source_events"] if len(_event_cause_ids(e)) == 1)
    dual_cases = sum(1 for e in data["source_events"] if len(_event_cause_ids(e)) == 2)
    return {
        "cards": cards,
        "pack": {
            "dataset_version": data["dataset_version"],
            "as_of": data["as_of"],
        },
        "checks": {
            "mechanism_count": len(cards),
            "source_case_count": len(data["source_events"]),
            "source_outcome_count": len(data["outcomes"]),
            "single_cause_case_count": single_cases,
            "dual_cause_case_count": dual_cases,
            "cards_with_preferred_action": sum(
                1 for c in cards if c["action_stats"]["single_cause"]["preferred_action_code"]
            ),
            "cards_data_insufficient": sum(1 for c in cards if c["data_insufficient"]),
            "preferred_matches_catalog_recommended": preferred_matches_catalog,
            "model_visible_leak_check": "passed",
        },
    }


def source_primary(event: dict[str, Any]) -> str | None:
    """事件的 source 主机制（优先 primary_mechanism_id，其次 mechanism_id）。"""

    gt = event.get("ground_truth") or {}
    primary = gt.get("primary_mechanism_id") or gt.get("mechanism_id")
    return str(primary) if primary else None


__all__ = [
    "action_reason_for_stats",
    "build_action_row",
    "build_card_content",
    "build_diagnosis_hints",
    "default_pack_dir",
    "generate_cards",
    "load_reference",
    "rank_single_actions",
    "recommendation_reason",
    "select_preferred_action",
    "short_mechanism_title",
    "source_primary",
    "title_for_mechanism",
    "validate_model_safety",
]
