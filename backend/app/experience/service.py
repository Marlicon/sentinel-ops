"""经验回流服务层：确定性重建、版本状态机、管理端查询与 P3 检索。

固定服务入口（供 API / CLI / ``search_experience`` 工具调用）：

``rebuild_cards`` / ``list_cards`` / ``get_card`` / ``patch_card`` /
``publish_card`` / ``disable_card`` / ``rollback_card`` / ``get_acceptance`` /
``search_active_cards`` / ``record_usage``。

状态机（冻结）：

* 每机制最多一个 ``draft``、一个 ``active``（SQLite 部分唯一索引 + 事务校验）；
  版本号单调递增；版本不物理删除。
* PATCH draft：原地更新内容、revision+1、updated_at，写 ``edit`` 事件；
  PATCH active：深拷贝 active 应用 patch，创建下一版本 ``draft``（active 不变）；
  若已有 draft → 409 ``EXPERIENCE_DRAFT_EXISTS``；archived/disabled → 409。
* PATCH 只允许 ``applicable_scenario`` / ``diagnosis_hints`` /
  ``recommended_actions`` / ``precautions``；其他字段 → 400
  ``EXPERIENCE_FIELD_NOT_EDITABLE``。
* recommended_actions 编辑：允许保存空列表、允许暂无 primary；**发布前**必须非空
  且恰有 1 个 ``is_primary=true``，否则 422（``EXPERIENCE_RECOMMENDED_ACTIONS_REQUIRED``
  / ``EXPERIENCE_PRIMARY_ACTION_REQUIRED``）。重复 code 按首次出现顺序去重并合并
  primary/理由；去重后多个 primary → 400。动作名称一律取自动作目录，不信任调用方传入。
* publish：仅 draft，必须带匹配的 ``version`` 与非空 reason；旧 active（及当前
  disabled）→ archived，本版 → active。
* disable：仅 active，reason 必填；active → disabled。
* rollback：目标必须是 archived/disabled；原 active 与其余 disabled → archived，
  目标 → active；不新建版本、不改历史内容（只更新状态/发布时间等元数据）。
* rebuild：15 张确定性重算；已有 draft → skip；否则与最新版本（max version，含任意
  状态）比较 content_hash，相同 → unchanged，不同或无版本 → 下一版本 draft；
  不触碰 active。所有写操作写 ``experience_card_events``。

读取语义：``get_card`` 的 ``history`` 是该机制（card_id）的完整操作历史（最新在前），
``usage`` 是该版本最近 10 条使用记录（最新在前）。``list_cards`` 的 ``mechanisms``
汇总每机制 current_status（active > disabled > draft > archived）、active/draft/
latest 版本与 ``data_insufficient``。``search_active_cards`` 只返回 active 的模型
安全字段，绝不返回 sources/outcome/case_id/evidence ref/原始 symptom。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.experience import learner, store
from app.experience.schemas import (
    CARD_STATUSES,
    DATASET_VERSION,
    DEFAULT_AS_OF,
    DEFAULT_EVAL_DIR,
    EDITABLE_FIELD_SET,
    EDITABLE_FIELDS,
    MIN_APPROVED,
    PROJECT_ROOT,
    SEARCH_TOP_K_MAX,
    STATUS_SET,
    ExperienceError,
    compute_content_hash,
    utc_now,
    version_id,
)

# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _now() -> str:
    return utc_now()


def _require_actor(actor: Any) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise ExperienceError(
            "EXPERIENCE_ACTOR_REQUIRED", "写操作必须提供非空 actor", status_code=422
        )
    return actor.strip()


def _normalize_reason(reason: Any, *, required: bool = False) -> str:
    if reason is None:
        reason = ""
    if not isinstance(reason, str):
        raise ExperienceError(
            "EXPERIENCE_INVALID_REASON", "reason 必须是字符串", status_code=422
        )
    text = reason.strip()
    if required and not text:
        raise ExperienceError(
            "EXPERIENCE_REASON_REQUIRED", "该操作必须填写非空的 reason（操作理由）", status_code=422
        )
    return text


@contextmanager
def _write_tx(db_path: str | Path | None) -> Iterator[sqlite3.Connection]:
    """写事务包装：把唯一约束冲突/锁冲突翻译成 409 领域异常。"""

    try:
        with store.write_transaction(db_path) as conn:
            yield conn
    except sqlite3.IntegrityError as exc:
        raise store.translate_integrity_error(exc) from exc
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            raise ExperienceError(
                "EXPERIENCE_DB_BUSY",
                "经验卡治理库正被其他操作占用，请稍后重试。",
                status_code=409,
            ) from exc
        raise


def _load_cards_for_read(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """读取全部卡片；库/表不存在时返回空列表（不创建空库）。"""

    if not store.db_exists(db_path):
        return []
    try:
        with store.read_connection(db_path) as conn:
            if not store.table_exists(conn, "experience_cards"):
                return []
            return [store.row_to_card(row) for row in store.fetch_card_rows(conn)]
    except FileNotFoundError:
        return []
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise


def _reference_or_none(pack_dir: str | Path | None = None) -> dict[str, Any] | None:
    try:
        return learner.load_reference(pack_dir)
    except (ExperienceError, OSError, ValueError, KeyError, TypeError):
        return None


def _parse_status_filter(status: Any) -> set[str] | None:
    if status is None:
        return None
    if not isinstance(status, str):
        raise ExperienceError(
            "EXPERIENCE_INVALID_STATUS", "status 必须是字符串", status_code=400
        )
    text = status.strip().lower()
    if not text or text == "all":
        return None
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if not parts or "all" in parts:
        return None
    invalid = sorted({part for part in parts if part not in STATUS_SET})
    if invalid:
        raise ExperienceError(
            "EXPERIENCE_INVALID_STATUS",
            "不支持的 status：" + ", ".join(invalid) + "；可选 draft|active|archived|disabled",
            status_code=400,
            details={"invalid": invalid, "allowed": list(CARD_STATUSES)},
        )
    return set(parts)


def _card_or_404(conn: sqlite3.Connection, card_version_id: Any) -> dict[str, Any]:
    row = (
        store.fetch_card_row(conn, card_version_id)
        if isinstance(card_version_id, str) and card_version_id
        else None
    )
    if row is None:
        raise ExperienceError(
            "EXPERIENCE_CARD_NOT_FOUND",
            f"经验卡版本不存在：{card_version_id}",
            status_code=404,
            details={"card_version_id": card_version_id},
        )
    return store.row_to_card(row)


def _summary_item(card: dict[str, Any]) -> dict[str, Any]:
    single = (card.get("action_stats") or {}).get("single_cause") or {}
    preferred_code = single.get("preferred_action_code")
    preferred_row = next(
        (
            row
            for row in (single.get("actions") or [])
            if isinstance(row, dict) and row.get("action_code") == preferred_code
        ),
        None,
    )
    return {
        "id": card["id"],
        "card_id": card["card_id"],
        "mechanism_id": card["mechanism_id"],
        "title": card["title"],
        "applicable_scenario": card["applicable_scenario"],
        "version": card["version"],
        "status": card["status"],
        "recommended_actions": copy.deepcopy(card.get("recommended_actions") or []),
        "updated_at": card["updated_at"],
        "published_at": card["published_at"],
        "source_case_count": card.get("source_case_count", 0),
        "outcome_count": card.get("outcome_count", 0),
        # 列表页「首选动作 + 成功率」便捷字段（由 single_cause 统计派生，非可编辑内容）。
        "preferred_action_code": preferred_code,
        "preferred_action_name": single.get("preferred_action_name"),
        "preferred_success_rate": (
            preferred_row.get("success_rate") if preferred_row is not None else None
        ),
        "preferred_n_approved": (
            preferred_row.get("n_approved") if preferred_row is not None else None
        ),
        "data_insufficient": bool(card.get("data_insufficient")),
    }


def _mechanism_overview(
    mechanism_id: str, fallback_title: str, versions: list[dict[str, Any]]
) -> dict[str, Any]:
    active = next((c for c in versions if c["status"] == "active"), None)
    draft = next((c for c in versions if c["status"] == "draft"), None)
    disabled = next((c for c in versions if c["status"] == "disabled"), None)
    latest = max(versions, key=lambda c: int(c["version"])) if versions else None
    if active is not None:
        current_status: str | None = "active"
    elif disabled is not None:
        current_status = "disabled"
    elif draft is not None:
        current_status = "draft"
    elif latest is not None:
        current_status = "archived"
    else:
        current_status = None
    representative = active or draft or disabled or latest
    return {
        "mechanism_id": mechanism_id,
        "title": representative["title"] if representative is not None else fallback_title,
        "current_status": current_status,
        "active_version": int(active["version"]) if active is not None else None,
        "draft_version": int(draft["version"]) if draft is not None else None,
        "latest_version": int(latest["version"]) if latest is not None else None,
        "data_insufficient": (
            True
            if representative is None
            else bool(representative.get("data_insufficient"))
        ),
    }


# ---------------------------------------------------------------------------
# 管理端查询
# ---------------------------------------------------------------------------


def list_cards(status: str | None = None, db_path: str | Path | None = None) -> dict[str, Any]:
    """卡片列表 + 全局状态计数 + 每机制当前状态 + 动作目录 + 数据包标识。

    ``status`` 可为 None/空/all，或 draft|active|archived|disabled 及其逗号组合；
    ``counts`` 始终统计全部状态（不受筛选影响）。
    """

    statuses = _parse_status_filter(status)
    cards = _load_cards_for_read(db_path)
    reference = _reference_or_none()
    mechanisms: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    if reference is not None:
        mechanisms = [m for m in reference["mechanisms"] if isinstance(m, dict)]
        actions = [a for a in reference["actions"] if isinstance(a, dict)]
        pack = {
            "dataset_version": reference["dataset_version"],
            "as_of": reference["as_of"],
        }
    else:
        pack = {"dataset_version": DATASET_VERSION, "as_of": DEFAULT_AS_OF}

    catalog_ids = [
        m["mechanism_id"] for m in mechanisms if isinstance(m.get("mechanism_id"), str)
    ]
    if not catalog_ids:
        catalog_ids = sorted({card["card_id"] for card in cards})
    order = {mechanism_id: index for index, mechanism_id in enumerate(catalog_ids)}
    sorted_cards = sorted(
        cards,
        key=lambda card: (
            order.get(card["card_id"], len(order)),
            card["card_id"],
            -int(card["version"]),
        ),
    )

    counts = {name: 0 for name in CARD_STATUSES}
    for card in cards:
        if card["status"] in counts:
            counts[card["status"]] += 1
    counts_ordered = {
        "draft": counts["draft"],
        "active": counts["active"],
        "disabled": counts["disabled"],
        "archived": counts["archived"],
        "total": sum(counts.values()),
    }

    selected = [
        card for card in sorted_cards if statuses is None or card["status"] in statuses
    ]
    items = [_summary_item(card) for card in selected]

    cards_by_mechanism: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for card in cards:
        cards_by_mechanism[card["card_id"]].append(card)

    mechanism_overview: list[dict[str, Any]] = []
    seen: set[str] = set()
    for mechanism in mechanisms:
        mechanism_id = mechanism.get("mechanism_id")
        if not isinstance(mechanism_id, str) or not mechanism_id:
            continue
        mechanism_overview.append(
            _mechanism_overview(
                mechanism_id,
                learner.title_for_mechanism(mechanism),
                cards_by_mechanism.get(mechanism_id, []),
            )
        )
        seen.add(mechanism_id)
    for mechanism_id in sorted(set(cards_by_mechanism) - seen):
        mechanism_overview.append(
            _mechanism_overview(mechanism_id, mechanism_id, cards_by_mechanism[mechanism_id])
        )

    action_catalog = [
        {"code": str(action.get("code") or ""), "name": str(action.get("name") or "")}
        for action in actions
    ]
    return {
        "items": items,
        "counts": counts_ordered,
        "mechanisms": mechanism_overview,
        "action_catalog": action_catalog,
        "pack": pack,
    }


def get_action_catalog(pack_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """完整动作目录（详情页编辑动作时用）；数据包缺失时返回空列表。"""

    reference = _reference_or_none(pack_dir)
    if reference is None:
        return []
    return [dict(action) for action in reference["actions"] if isinstance(action, dict)]


def get_card(
    card_version_id: str, db_path: str | Path | None = None
) -> dict[str, Any] | None:
    """返回 ``{"card": 完整卡, "history": 机制级操作历史, "usage": 本版本最近10条}``。

    不存在（或治理库尚未建立）返回 None。``history`` 按时间/事件倒序最新在前。
    """

    if not isinstance(card_version_id, str) or not card_version_id:
        return None
    if not store.db_exists(db_path):
        return None
    try:
        with store.read_connection(db_path) as conn:
            if not store.table_exists(conn, "experience_cards"):
                return None
            row = store.fetch_card_row(conn, card_version_id)
            if row is None:
                return None
            card = store.row_to_card(row)
            history = store.fetch_history(conn, card["card_id"])
            usage = (
                store.fetch_usage(conn, card["card_id"], card["version"], limit=10)
                if store.table_exists(conn, "experience_card_usage")
                else []
            )
    except FileNotFoundError:
        return None
    return {"card": card, "history": history, "usage": usage}


# ---------------------------------------------------------------------------
# PATCH 归一化与校验
# ---------------------------------------------------------------------------

_RECOMMENDED_FIELDS = ("action_code", "action_name", "is_primary", "reason")


def _normalize_recommended_actions(
    value: Any,
    action_by_code: dict[str, dict[str, Any]],
    action_stats: dict[str, Any],
) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ExperienceError(
            "EXPERIENCE_INVALID_PATCH", "recommended_actions 必须是列表", status_code=400
        )
    normalized: list[dict[str, Any]] = []
    index_by_code: dict[str, int] = {}
    for index, item in enumerate(value):
        if isinstance(item, str):
            code = item.strip()
            is_primary = False
            reason = ""
        elif isinstance(item, dict):
            raw_code = item.get("action_code")
            if not isinstance(raw_code, str) or not raw_code.strip():
                raise ExperienceError(
                    "EXPERIENCE_INVALID_PATCH",
                    f"recommended_actions[{index}].action_code 必须是非空字符串",
                    status_code=400,
                    details={"index": index},
                )
            code = raw_code.strip()
            raw_primary = item.get("is_primary", False)
            if raw_primary is None:
                raw_primary = False
            if not isinstance(raw_primary, bool):
                raise ExperienceError(
                    "EXPERIENCE_INVALID_PATCH",
                    f"recommended_actions[{index}].is_primary 必须是布尔值",
                    status_code=400,
                    details={"index": index},
                )
            is_primary = raw_primary
            raw_reason = item.get("reason", "")
            if raw_reason is None:
                raw_reason = ""
            if not isinstance(raw_reason, str):
                raise ExperienceError(
                    "EXPERIENCE_INVALID_PATCH",
                    f"recommended_actions[{index}].reason 必须是字符串",
                    status_code=400,
                    details={"index": index},
                )
            reason = raw_reason.strip()
        else:
            raise ExperienceError(
                "EXPERIENCE_INVALID_PATCH",
                f"recommended_actions[{index}] 必须是动作 code 字符串或对象",
                status_code=400,
                details={"index": index},
            )

        if code not in action_by_code:
            raise ExperienceError(
                "EXPERIENCE_UNKNOWN_ACTION",
                f"动作 code 不在动作目录中：{code}",
                status_code=400,
                details={"action_code": code, "index": index},
            )
        # 去重：同 code 保留首次出现的位置与顺序；后续重复项合并 is_primary 与理由。
        if code in index_by_code:
            existing = normalized[index_by_code[code]]
            if is_primary:
                existing["is_primary"] = True
            if not existing["reason"] and reason:
                existing["reason"] = reason
            continue
        entry = action_by_code[code]
        index_by_code[code] = len(normalized)
        normalized.append(
            {
                "action_code": code,
                "action_name": str(entry.get("name") or ""),
                "is_primary": is_primary,
                "reason": reason,
            }
        )
    primary_count = sum(1 for action in normalized if action["is_primary"])
    if primary_count > 1:
        raise ExperienceError(
            "EXPERIENCE_MULTIPLE_PRIMARY_ACTIONS",
            "recommended_actions 最多只能有 1 个 is_primary=true 的主推荐动作",
            status_code=400,
            details={"primary_count": primary_count},
        )
    for action in normalized:
        if not action["reason"]:
            # 未提供理由时由统计自动生成，不编造数字。
            action["reason"] = learner.action_reason_for_stats(
                action["action_code"], action_stats
            )
    return normalized


def _normalize_patch(
    patch: Any,
    action_stats: dict[str, Any],
    action_by_code: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ExperienceError(
            "EXPERIENCE_INVALID_PATCH", "patch 必须是 JSON 对象", status_code=400
        )
    if not patch:
        raise ExperienceError(
            "EXPERIENCE_PATCH_EMPTY",
            "patch 不能为空；至少包含一个可编辑字段（"
            + "、".join(EDITABLE_FIELDS)
            + "）",
            status_code=400,
        )
    unknown = sorted(set(patch.keys()) - EDITABLE_FIELD_SET)
    if unknown:
        raise ExperienceError(
            "EXPERIENCE_FIELD_NOT_EDITABLE",
            "以下字段不可编辑（仅允许 " + "、".join(EDITABLE_FIELDS) + "）："
            + "、".join(unknown),
            status_code=400,
            details={"fields": unknown, "editable_fields": list(EDITABLE_FIELDS)},
        )

    normalized: dict[str, Any] = {}
    if "applicable_scenario" in patch:
        value = patch["applicable_scenario"]
        if not isinstance(value, str) or not value.strip():
            raise ExperienceError(
                "EXPERIENCE_INVALID_PATCH",
                "applicable_scenario 必须是非空字符串",
                status_code=400,
                details={"field": "applicable_scenario"},
            )
        normalized["applicable_scenario"] = value.strip()

    for field in ("diagnosis_hints", "precautions"):
        if field not in patch:
            continue
        value = patch[field]
        if not isinstance(value, list):
            raise ExperienceError(
                "EXPERIENCE_INVALID_PATCH",
                f"{field} 必须是字符串列表",
                status_code=400,
                details={"field": field},
            )
        cleaned: list[str] = []
        seen: set[str] = set()
        for index, item in enumerate(value):
            if not isinstance(item, str):
                raise ExperienceError(
                    "EXPERIENCE_INVALID_PATCH",
                    f"{field}[{index}] 必须是字符串",
                    status_code=400,
                    details={"field": field, "index": index},
                )
            text = item.strip()
            if not text or text in seen:
                continue
            seen.add(text)
            cleaned.append(text)
        normalized[field] = cleaned

    if "recommended_actions" in patch:
        normalized["recommended_actions"] = _normalize_recommended_actions(
            patch["recommended_actions"], action_by_code, action_stats
        )
    return normalized


def _validate_recommended_for_publish(
    card: dict[str, Any], action_by_code: dict[str, dict[str, Any]]
) -> None:
    """发布前校验：recommended_actions 非空、恰 1 个 primary、code 合法且唯一。"""

    actions = card.get("recommended_actions")
    if not isinstance(actions, list) or not actions:
        raise ExperienceError(
            "EXPERIENCE_RECOMMENDED_ACTIONS_REQUIRED",
            "发布前 recommended_actions 不能为空；请先编辑草稿添加推荐动作并指定 1 个 primary。",
            status_code=422,
        )
    primaries = [
        action
        for action in actions
        if isinstance(action, dict) and action.get("is_primary") is True
    ]
    if not primaries:
        raise ExperienceError(
            "EXPERIENCE_PRIMARY_ACTION_REQUIRED",
            "发布前 recommended_actions 必须恰有 1 个 is_primary=true 的主推荐动作。",
            status_code=422,
        )
    if len(primaries) > 1:
        raise ExperienceError(
            "EXPERIENCE_MULTIPLE_PRIMARY_ACTIONS",
            "发布前 recommended_actions 只能有 1 个 is_primary=true 的主推荐动作。",
            status_code=422,
        )
    seen: set[str] = set()
    for action in actions:
        code = action.get("action_code") if isinstance(action, dict) else None
        if code not in action_by_code:
            raise ExperienceError(
                "EXPERIENCE_UNKNOWN_ACTION",
                f"recommended_actions 含不在动作目录的 code：{code}",
                status_code=422,
                details={"action_code": code},
            )
        if code in seen:
            raise ExperienceError(
                "EXPERIENCE_DUPLICATE_ACTION",
                f"recommended_actions 中动作重复：{code}",
                status_code=422,
                details={"action_code": code},
            )
        seen.add(code)
    if not str(card.get("applicable_scenario") or "").strip():
        raise ExperienceError(
            "EXPERIENCE_INVALID_CONTENT",
            "发布前 applicable_scenario 不能为空。",
            status_code=422,
        )


# ---------------------------------------------------------------------------
# 写操作：PATCH / publish / disable / rollback
# ---------------------------------------------------------------------------


def patch_card(
    card_version_id: str,
    patch: dict[str, Any],
    actor: str,
    reason: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """编辑草稿或由 active 派生下一版草稿。

    返回 ``{"card", "action": "edit", "created_draft", "from_version", "to_version"}``。
    空 recommended_actions 可保存（发布时才要求非空 + 恰 1 个 primary）。
    """

    actor_text = _require_actor(actor)
    reason_text = _normalize_reason(reason, required=False)
    try:
        with _write_tx(db_path) as conn:
            card = _card_or_404(conn, card_version_id)
            version = int(card["version"])
            if card["status"] in ("archived", "disabled"):
                raise ExperienceError(
                    "EXPERIENCE_INVALID_STATE",
                    f"经验卡当前状态为 {card['status']}，只有 draft 可原地编辑或 active 可派生新草稿。",
                    status_code=409,
                    details={"status": card["status"], "id": card["id"]},
                )
            if card["status"] not in ("draft", "active"):
                raise ExperienceError(
                    "EXPERIENCE_INVALID_STATE",
                    f"经验卡当前状态为 {card['status']}，不能编辑。",
                    status_code=409,
                    details={"status": card["status"]},
                )
            if card["status"] == "active":
                existing_draft = store.fetch_card_by_status(
                    conn, card["mechanism_id"], "draft"
                )
                if existing_draft is not None:
                    draft = store.row_to_card(existing_draft)
                    raise ExperienceError(
                        "EXPERIENCE_DRAFT_EXISTS",
                        f"该机制已有待审核草稿 {draft['id']}（v{draft['version']}），"
                        "请先处理该草稿；不能基于 active 覆盖或另建草稿。",
                        status_code=409,
                        details={
                            "draft_id": draft["id"],
                            "draft_version": draft["version"],
                            "active_id": card["id"],
                            "active_version": version,
                        },
                    )

            action_by_code: dict[str, dict[str, Any]] = {}
            if isinstance(patch, dict) and "recommended_actions" in patch:
                reference = learner.load_reference()
                action_by_code = reference["action_by_code"]
            normalized = _normalize_patch(patch, card["action_stats"], action_by_code)
            now = _now()

            if card["status"] == "draft":
                updated = copy.deepcopy(card)
                for field, value in normalized.items():
                    updated[field] = copy.deepcopy(value)
                updated["revision"] = int(updated.get("revision") or 1) + 1
                updated["updated_at"] = now
                updated["content_hash"] = compute_content_hash(updated)
                store.update_card(conn, updated)
                detail = {
                    "fields": sorted(normalized.keys()),
                    "created_draft": False,
                    "revision": updated["revision"],
                    "content_hash": updated["content_hash"],
                }
                store.append_event(
                    conn,
                    card_id=updated["card_id"],
                    version_id=updated["id"],
                    mechanism_id=updated["mechanism_id"],
                    version=updated["version"],
                    action="edit",
                    actor=actor_text,
                    reason=reason_text,
                    from_status="draft",
                    to_status="draft",
                    from_version=updated["version"],
                    to_version=updated["version"],
                    detail=detail,
                    created_at=now,
                )
                return {
                    "card": updated,
                    "action": "edit",
                    "created_draft": False,
                    "from_version": updated["version"],
                    "to_version": updated["version"],
                }

            # active → 深拷贝生成下一版本草稿；active 本身保持不变。
            active = card
            next_version = store.max_version(conn, active["mechanism_id"]) + 1
            new_card = copy.deepcopy(active)
            new_card["id"] = version_id(active["mechanism_id"], next_version)
            new_card["version"] = next_version
            new_card["status"] = "draft"
            new_card["revision"] = 1
            new_card["created_by"] = actor_text
            new_card["created_at"] = now
            new_card["updated_at"] = now
            new_card["published_by"] = None
            new_card["published_at"] = None
            for field, value in normalized.items():
                new_card[field] = copy.deepcopy(value)
            new_card["content_hash"] = compute_content_hash(new_card)
            # 事务内已先检查 draft；并发冲突由 _write_tx 翻译成 409。
            store.insert_card(conn, new_card)
            detail = {
                "fields": sorted(normalized.keys()),
                "created_draft": True,
                "based_on": active["id"],
                "based_on_version": active["version"],
                "revision": 1,
                "content_hash": new_card["content_hash"],
            }
            store.append_event(
                conn,
                card_id=new_card["card_id"],
                version_id=new_card["id"],
                mechanism_id=new_card["mechanism_id"],
                version=next_version,
                action="edit",
                actor=actor_text,
                reason=reason_text,
                from_status="active",
                to_status="draft",
                from_version=active["version"],
                to_version=next_version,
                detail=detail,
                created_at=now,
            )
            return {
                "card": new_card,
                "action": "edit",
                "created_draft": True,
                "from_version": active["version"],
                "to_version": next_version,
            }
    except sqlite3.IntegrityError as exc:
        raise store.translate_integrity_error(exc) from exc


def publish_card(
    card_version_id: str,
    version: int,
    actor: str,
    reason: str,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """发布指定 draft；旧 active 与当前 disabled 自动 archived。返回 ``{"card", ...}``。"""

    actor_text = _require_actor(actor)
    reason_text = _normalize_reason(reason, required=True)
    if version is None:
        raise ExperienceError(
            "EXPERIENCE_VERSION_REQUIRED",
            "publish 必须提供 version（整数，且等于该卡 version）",
            status_code=422,
        )
    if isinstance(version, bool) or not isinstance(version, int):
        raise ExperienceError(
            "EXPERIENCE_INVALID_VERSION", "version 必须是整数", status_code=422
        )

    reference = learner.load_reference()
    action_by_code = reference["action_by_code"]
    with _write_tx(db_path) as conn:
        card = _card_or_404(conn, card_version_id)
        if int(card["version"]) != version:
            raise ExperienceError(
                "EXPERIENCE_VERSION_MISMATCH",
                f"版本不匹配：该卡为 v{card['version']}，请求发布 v{version}",
                status_code=409,
                details={"expected_version": card["version"], "provided_version": version},
            )
        if card["status"] != "draft":
            raise ExperienceError(
                "EXPERIENCE_INVALID_STATE",
                f"只有 draft 可以发布；当前状态为 {card['status']}",
                status_code=409,
                details={"status": card["status"], "id": card["id"]},
            )
        _validate_recommended_for_publish(card, action_by_code)

        now = _now()
        archived: list[dict[str, Any]] = []
        old_active_rows = conn.execute(
            "SELECT * FROM experience_cards WHERE mechanism_id = ? AND status = 'active' "
            "AND id <> ? ORDER BY version DESC",
            (card["mechanism_id"], card["id"]),
        ).fetchall()
        for row in old_active_rows:
            old = store.row_to_card(row)
            old["status"] = "archived"
            old["updated_at"] = now
            store.update_card(conn, old)
            archived.append(
                {"id": old["id"], "version": old["version"], "from_status": "active"}
            )
        old_disabled_rows = conn.execute(
            "SELECT * FROM experience_cards WHERE mechanism_id = ? AND status = 'disabled' "
            "ORDER BY version DESC",
            (card["mechanism_id"],),
        ).fetchall()
        for row in old_disabled_rows:
            old = store.row_to_card(row)
            old["status"] = "archived"
            old["updated_at"] = now
            store.update_card(conn, old)
            archived.append(
                {"id": old["id"], "version": old["version"], "from_status": "disabled"}
            )

        card["status"] = "active"
        card["published_by"] = actor_text
        card["published_at"] = now
        card["updated_at"] = now
        store.update_card(conn, card)
        store.append_event(
            conn,
            card_id=card["card_id"],
            version_id=card["id"],
            mechanism_id=card["mechanism_id"],
            version=card["version"],
            action="publish",
            actor=actor_text,
            reason=reason_text,
            from_status="draft",
            to_status="active",
            from_version=card["version"],
            to_version=card["version"],
            detail={"archived": archived, "content_hash": card["content_hash"]},
            created_at=now,
        )
        return {"card": card, "action": "publish", "archived": archived}


def disable_card(
    card_version_id: str,
    actor: str,
    reason: str,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """停用当前 active；reason 必填。返回 ``{"card", "action": "disable"}``。"""

    actor_text = _require_actor(actor)
    reason_text = _normalize_reason(reason, required=True)
    with _write_tx(db_path) as conn:
        card = _card_or_404(conn, card_version_id)
        if card["status"] != "active":
            raise ExperienceError(
                "EXPERIENCE_INVALID_STATE",
                f"只有 active 版本可以停用；当前状态为 {card['status']}",
                status_code=409,
                details={"status": card["status"], "id": card["id"]},
            )
        now = _now()
        card["status"] = "disabled"
        card["updated_at"] = now
        store.update_card(conn, card)
        store.append_event(
            conn,
            card_id=card["card_id"],
            version_id=card["id"],
            mechanism_id=card["mechanism_id"],
            version=card["version"],
            action="disable",
            actor=actor_text,
            reason=reason_text,
            from_status="active",
            to_status="disabled",
            from_version=card["version"],
            to_version=card["version"],
            detail={"content_hash": card["content_hash"]},
            created_at=now,
        )
        return {"card": card, "action": "disable"}


def rollback_card(
    card_version_id: str,
    actor: str,
    reason: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """回滚到 archived/disabled 历史版本；原 active 与其余 disabled → archived。

    不新建版本、不改历史内容（只更新状态与发布元数据）。返回
    ``{"card", "action": "rollback", "from_version", "to_version", "archived"}``。
    """

    actor_text = _require_actor(actor)
    reason_text = _normalize_reason(reason, required=False)
    with _write_tx(db_path) as conn:
        card = _card_or_404(conn, card_version_id)
        if card["status"] not in ("archived", "disabled"):
            raise ExperienceError(
                "EXPERIENCE_INVALID_STATE",
                f"只能回滚 archived 或 disabled 的历史版本；当前状态为 {card['status']}",
                status_code=409,
                details={"status": card["status"], "id": card["id"]},
            )
        now = _now()
        archived: list[dict[str, Any]] = []
        current_active_row = store.fetch_card_by_status(
            conn, card["mechanism_id"], "active"
        )
        current_active_version: int | None = None
        if current_active_row is not None:
            old_active = store.row_to_card(current_active_row)
            if old_active["id"] != card["id"]:
                current_active_version = int(old_active["version"])
                old_active["status"] = "archived"
                old_active["updated_at"] = now
                store.update_card(conn, old_active)
                archived.append(
                    {
                        "id": old_active["id"],
                        "version": old_active["version"],
                        "from_status": "active",
                    }
                )
        other_disabled_rows = conn.execute(
            "SELECT * FROM experience_cards WHERE mechanism_id = ? AND status = 'disabled' "
            "AND id <> ? ORDER BY version DESC",
            (card["mechanism_id"], card["id"]),
        ).fetchall()
        for row in other_disabled_rows:
            old_disabled = store.row_to_card(row)
            old_disabled["status"] = "archived"
            old_disabled["updated_at"] = now
            store.update_card(conn, old_disabled)
            archived.append(
                {
                    "id": old_disabled["id"],
                    "version": old_disabled["version"],
                    "from_status": "disabled",
                }
            )

        restored_from = card["status"]
        card["status"] = "active"
        card["published_by"] = actor_text
        card["published_at"] = now
        card["updated_at"] = now
        store.update_card(conn, card)
        store.append_event(
            conn,
            card_id=card["card_id"],
            version_id=card["id"],
            mechanism_id=card["mechanism_id"],
            version=card["version"],
            action="rollback",
            actor=actor_text,
            reason=reason_text,
            from_status=restored_from,
            to_status="active",
            from_version=current_active_version,
            to_version=card["version"],
            detail={
                "archived": archived,
                "restored_from": restored_from,
                "content_hash": card["content_hash"],
            },
            created_at=now,
        )
        return {
            "card": card,
            "action": "rollback",
            "from_version": current_active_version,
            "to_version": card["version"],
            "archived": archived,
        }


# ---------------------------------------------------------------------------
# 重建
# ---------------------------------------------------------------------------


def rebuild_cards(
    db_path: str | Path | None = None,
    pack_dir: str | Path | None = None,
    actor: str = "system:rebuild",
    *,
    allow_growth: bool = False,
) -> dict[str, Any]:
    """确定性重算 15 张卡并只补草稿（不发布、不打断 active）。

    * 机制已有 draft → ``skipped``（不覆盖，哪怕内容不同）；
    * 无 draft 且最新版本（任意状态）content_hash 相同 → ``unchanged``；
    * 否则创建 ``max(version)+1`` 的 draft（首次为 v1）→ ``created``。

    返回 created/skipped/unchanged 明细、最新 ``items``/``counts``（含
    mechanisms/pack 便于页面刷新）。所有写操作在一个事务内完成，失败整体回滚。
    """

    actor_text = (
        actor.strip() if isinstance(actor, str) and actor.strip() else "system:rebuild"
    )
    generated = learner.generate_cards(pack_dir, allow_growth=allow_growth)  # 生成前校验；失败不落库
    cards: list[dict[str, Any]] = generated["cards"]

    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []

    with _write_tx(db_path) as conn:
        now = _now()
        for content in cards:
            mechanism_id = content["mechanism_id"]
            draft_row = store.fetch_card_by_status(conn, mechanism_id, "draft")
            if draft_row is not None:
                draft = store.row_to_card(draft_row)
                skipped.append(
                    {
                        "card_id": mechanism_id,
                        "mechanism_id": mechanism_id,
                        "id": draft["id"],
                        "version": draft["version"],
                        "status": draft["status"],
                        "reason": "draft_exists",
                        "content_hash": draft["content_hash"],
                    }
                )
                continue

            latest_row = store.fetch_latest_row(conn, mechanism_id)
            latest: dict[str, Any] | None = (
                store.row_to_card(latest_row) if latest_row is not None else None
            )
            if latest is not None and latest["content_hash"] == content["content_hash"]:
                unchanged.append(
                    {
                        "card_id": mechanism_id,
                        "mechanism_id": mechanism_id,
                        "id": latest["id"],
                        "version": latest["version"],
                        "status": latest["status"],
                        "reason": "content_unchanged",
                        "content_hash": latest["content_hash"],
                    }
                )
                continue

            next_version = (int(latest["version"]) + 1) if latest is not None else 1
            new_id = version_id(mechanism_id, next_version)
            record = dict(content)
            record.update(
                {
                    "id": new_id,
                    "version": next_version,
                    "status": "draft",
                    "revision": 1,
                    "created_by": actor_text,
                    "created_at": now,
                    "updated_at": now,
                    "published_by": None,
                    "published_at": None,
                }
            )
            raw_reason = "new" if latest is None else "content_changed"
            store.insert_card(conn, record)
            store.append_event(
                conn,
                card_id=mechanism_id,
                version_id=new_id,
                mechanism_id=mechanism_id,
                version=next_version,
                action="rebuild",
                actor=actor_text,
                reason="",
                from_status=None,
                to_status="draft",
                from_version=None,
                to_version=next_version,
                detail={
                    "reason": raw_reason,
                    "content_hash": content["content_hash"],
                    "latest_version": int(latest["version"]) if latest is not None else None,
                    "latest_status": latest["status"] if latest is not None else None,
                },
                created_at=now,
            )
            created.append(
                {
                    "card_id": mechanism_id,
                    "mechanism_id": mechanism_id,
                    "id": new_id,
                    "version": next_version,
                    "status": "draft",
                    "reason": raw_reason,
                    "content_hash": content["content_hash"],
                }
            )

    listed = list_cards(db_path=db_path)
    return {
        "created": created,
        "skipped": skipped,
        "unchanged": unchanged,
        "items": listed["items"],
        "counts": listed["counts"],
        "mechanisms": listed["mechanisms"],
        "pack": listed["pack"],
    }


# ---------------------------------------------------------------------------
# 验收产物（只读 eval/experience_*，不伪造）
# ---------------------------------------------------------------------------


def _eval_dir() -> Path:
    raw = os.getenv("SENTINEL_EXPERIENCE_EVAL_DIR", "").strip()
    return Path(raw) if raw else DEFAULT_EVAL_DIR


def _artifact_label(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return path.name


def _acceptance_message(summary: dict[str, Any], default: str) -> str:
    for key in ("message", "note", "reason", "detail"):
        value = summary.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return default


def get_acceptance(db_path: str | Path | None = None) -> dict[str, Any]:
    """读取 ``eval/experience_summary.json`` / ``experience_report.md``（只读）。

    未运行（无 summary 且无 report）→ ``status="missing"``；summary.status=skipped
    → 原样透传 summary 并标 ``skipped``；不编造任何数字。``db_path`` 仅为接口统一
    预留（验收产物是文件，不读治理库）。测试可用 ``SENTINEL_EXPERIENCE_EVAL_DIR``
    指向临时目录。
    """

    del db_path  # 验收产物为文件；保留参数以统一服务签名。
    eval_dir = _eval_dir()
    summary_path = eval_dir / "experience_summary.json"
    report_path = eval_dir / "experience_report.md"
    metrics_path = eval_dir / "experience_metrics.jsonl"

    artifacts = [
        _artifact_label(path)
        for path in (summary_path, report_path, metrics_path)
        if path.exists()
    ]

    report_md: str | None = None
    if report_path.exists():
        try:
            report_md = report_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            report_md = None

    if not summary_path.exists():
        if report_md is None:
            message = "尚未运行经验验收：未找到 eval/experience_summary.json 与 eval/experience_report.md。"
        else:
            message = "未找到经验验收摘要 eval/experience_summary.json；验收尚未完成，仅存在报告文件。"
        return {
            "status": "missing",
            "summary": None,
            "report_md": report_md,
            "message": message,
            "artifacts": artifacts,
        }

    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return {
            "status": "failed",
            "summary": None,
            "report_md": report_md,
            "message": f"经验验收摘要读取/解析失败：{exc}",
            "artifacts": artifacts,
        }
    if not isinstance(summary, dict):
        return {
            "status": "failed",
            "summary": summary,
            "report_md": report_md,
            "message": "经验验收摘要不是 JSON 对象，无法识别验收状态。",
            "artifacts": artifacts,
        }

    raw_status = summary.get("status")
    normalized = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    if not normalized and summary.get("skipped") is True:
        normalized = "skipped"
    if normalized == "skipped":
        return {
            "status": "skipped",
            "summary": summary,
            "report_md": report_md,
            "message": _acceptance_message(
                summary, "本次经验验收已跳过（未执行真实模型调用），未产生可报告的效果数字。"
            ),
            "artifacts": artifacts,
        }
    if normalized == "ok":
        return {
            "status": "ok",
            "summary": summary,
            "report_md": report_md,
            "message": _acceptance_message(summary, "经验验收已完成。"),
            "artifacts": artifacts,
        }
    if normalized in ("failed", "error"):
        return {
            "status": "failed",
            "summary": summary,
            "report_md": report_md,
            "message": _acceptance_message(summary, "经验验收运行失败。"),
            "artifacts": artifacts,
        }
    return {
        "status": "failed",
        "summary": summary,
        "report_md": report_md,
        "message": f"无法识别经验验收摘要的 status：{raw_status!r}",
        "artifacts": artifacts,
    }


# ---------------------------------------------------------------------------
# P3：只读检索（模型安全）与使用记录
# ---------------------------------------------------------------------------

#: 词面检索字段权重（可解释、同输入稳定；见 search_active_cards 文档）。
SEARCH_FIELD_WEIGHTS: dict[str, float] = {
    "mechanism_id": 5.0,
    "title": 4.0,
    "metric_ids": 3.0,
    "recommended_actions.action_code": 3.0,
    "applicable_scenario": 2.5,
    "recommended_actions.action_name": 2.5,
    "diagnosis_hints": 1.2,
    "recommended_actions.reason": 1.0,
}

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

#: 模型可见的紧凑单因动作统计字段。
_COMPACT_ACTION_FIELDS: tuple[str, ...] = (
    "action_code",
    "action_name",
    "n_trials",
    "n_not_approved",
    "n_approved",
    "n_approved_success",
    "success_rate",
    "metric_recovery_rate",
    "avg_recovery_days",
    "reopen_rate",
    "avg_satisfaction_delta",
    "avg_cost",
    "insufficient_sample",
    "is_preferred",
)


def _query_terms(query: str) -> dict[str, float]:
    """查询分词：ASCII 词（含下划线拆分）+ 中文 2-gram 与单字（单字低权重）。"""

    text = (query or "").casefold()
    terms: dict[str, float] = {}
    for match in _ASCII_TOKEN_RE.finditer(text):
        token = match.group(0)
        terms[token] = max(terms.get(token, 0.0), 1.0)
        for part in token.split("_"):
            if part and part != token:
                terms[part] = max(terms.get(part, 0.0), 1.0)
    for run in _CJK_RUN_RE.findall(text):
        if len(run) == 1:
            terms[run] = max(terms.get(run, 0.0), 1.0)
        for index in range(len(run) - 1):
            gram = run[index : index + 2]
            terms[gram] = max(terms.get(gram, 0.0), 1.0)
        for char in run:
            terms[char] = max(terms.get(char, 0.0), 0.35)
    return terms


def _search_fields(card: dict[str, Any]) -> list[tuple[str, float, str]]:
    actions = [a for a in (card.get("recommended_actions") or []) if isinstance(a, dict)]

    def _join(key: str, source: Any) -> str:
        return " ".join(str(item.get(key) or "") for item in source if isinstance(item, dict))

    raw: list[tuple[str, str]] = [
        ("mechanism_id", str(card.get("mechanism_id") or "")),
        ("title", str(card.get("title") or "")),
        ("metric_ids", " ".join(str(m) for m in (card.get("metric_ids") or []))),
        ("recommended_actions.action_code", _join("action_code", actions)),
        ("applicable_scenario", str(card.get("applicable_scenario") or "")),
        ("recommended_actions.action_name", _join("action_name", actions)),
        (
            "diagnosis_hints",
            " ".join(str(hint) for hint in (card.get("diagnosis_hints") or [])),
        ),
        ("recommended_actions.reason", _join("reason", actions)),
    ]
    return [(name, SEARCH_FIELD_WEIGHTS[name], text.casefold()) for name, text in raw]


def _score_cards(
    cards: list[dict[str, Any]], query: str
) -> list[dict[str, Any]]:
    """计算每个候选卡的确定性词面分（字段权重 × 词权重 × IDF）。

    IDF = ``ln((N+1)/(df+0.5)) + 1``（N 为候选卡数，df 为出现该词的候选卡数）；
    同一词在同一字段命中一次；中文 2-gram/ASCII 词权重 1.0、中文单字 0.35。
    """

    terms = _query_terms(query)
    prepared: list[tuple[dict[str, Any], list[tuple[str, float, str]]]] = []
    document_frequency: Counter[str] = Counter()
    for card in cards:
        fields = _search_fields(card)
        prepared.append((card, fields))
        matched_any: set[str] = set()
        for term in terms:
            if any(term in text for _name, _weight, text in fields):
                matched_any.add(term)
        for term in matched_any:
            document_frequency[term] += 1
    total = len(cards)
    idf = {
        term: math.log((total + 1) / (document_frequency.get(term, 0) + 0.5)) + 1.0
        for term in terms
    }
    scored: list[dict[str, Any]] = []
    for card, fields in prepared:
        contributions: dict[str, float] = {}
        field_weights: dict[str, float] = {}
        for name, weight, text in fields:
            for term, term_weight in terms.items():
                if term in text:
                    contributions[term] = (
                        contributions.get(term, 0.0) + weight * term_weight * idf[term]
                    )
                    field_weights[name] = max(field_weights.get(name, 0.0), weight)
        score = round(sum(contributions.values()), 4)
        matched_terms = [
            term
            for term, _value in sorted(
                contributions.items(), key=lambda kv: (-kv[1], kv[0])
            )
        ]
        matched_fields = [
            name
            for name, _weight in sorted(
                field_weights.items(), key=lambda kv: (-kv[1], kv[0])
            )
        ]
        scored.append(
            {
                "card": card,
                "score": score,
                "matched_terms": matched_terms[:10],
                "matched_fields": matched_fields,
            }
        )
    return scored


def _compact_single_stats(action_stats: dict[str, Any]) -> dict[str, Any]:
    single = action_stats.get("single_cause") or {}
    actions = [
        {field: row.get(field) for field in _COMPACT_ACTION_FIELDS}
        for row in (single.get("actions") or [])
        if isinstance(row, dict)
    ]
    return {
        "min_approved": action_stats.get("min_approved", MIN_APPROVED),
        "n_cases": single.get("n_cases"),
        "n_outcomes": single.get("n_outcomes"),
        "preferred_action_code": single.get("preferred_action_code"),
        "preferred_action_name": single.get("preferred_action_name"),
        "data_insufficient": bool(single.get("data_insufficient")),
        "denominator_note": (
            "success_rate 等以 approved=true trials 为分母；n_not_approved 单列，"
            "不计作动作失败；avg_cost 为绝对成本。"
        ),
        "actions": actions,
    }


def _search_item(scored: dict[str, Any]) -> dict[str, Any]:
    card = scored["card"]
    recommended: list[dict[str, Any]] = []
    for action in card.get("recommended_actions") or []:
        if not isinstance(action, dict):
            continue
        action_name = str(action.get("action_name") or "")
        recommended.append(
            {
                "action_code": action.get("action_code"),
                "action_name": action_name,
                # 兼容“含 name”的读取方；与 action_name 同值。
                "name": action_name,
                "is_primary": bool(action.get("is_primary")),
                "reason": str(action.get("reason") or ""),
            }
        )
    return {
        "card_id": card["card_id"],
        "version": card["version"],
        "mechanism_id": card["mechanism_id"],
        "title": card["title"],
        "applicable_scenario": card["applicable_scenario"],
        "diagnosis_hints": list(card.get("diagnosis_hints") or []),
        "recommended_actions": recommended,
        "action_stats": _compact_single_stats(card.get("action_stats") or {}),
        "is_evidence": False,
        "score": scored["score"],
        "matched_terms": scored["matched_terms"],
        "matched_fields": scored["matched_fields"],
    }


def search_active_cards(
    query: str,
    metric_id: str | None = None,
    top_k: int = 3,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """P3 ``search_experience`` 的服务端实现：只查 active，模型安全，确定性排序。

    * 只返回 ``status='active'`` 的当前版本；DB 缺失/无 active → 空 items 不报错。
    * ``metric_id`` 非空时只保留 ``metric_ids`` 含它的卡（精确匹配）。
    * 词面打分：字段权重见 ``SEARCH_FIELD_WEIGHTS``；查询分词为 ASCII 词
      （含下划线拆分）+ 中文 2-gram/单字；每个命中词贡献
      ``字段权重 × 词权重 × IDF``，IDF 按当前候选集计算。排序：
      ``score`` 降序 → ``card_id`` 升序，同输入稳定；返回 ``score`` /
      ``matched_terms`` / ``matched_fields`` 以便解释。
    * ``query`` 为空（无任何词项）时返回（过滤后的）active 卡，score=0，按 card_id；
      查询有词项但词面零命中时：有 metric_id 则回退到指标过滤后的候选（score=0），
      否则返回空 items（不硬塞不相关经验）。
    * ``top_k`` 上限 3（``SEARCH_TOP_K_MAX``），<=0 → 空 items。
    * 返回 ``{"items": [...], "is_evidence": False, "disabled": False}``；
      item 仅含 card_id/version/mechanism_id/title/applicable_scenario/
      diagnosis_hints/推荐动作（含 action_name 与 name）/action_stats 紧凑单因摘要/
      score/matched_terms/matched_fields/is_evidence，绝不含 sources、case_id、
      evidence refs、原始 symptom。使用记录由调用方通过 ``record_usage`` 写入。
    """

    try:
        limit = int(top_k)
    except (TypeError, ValueError):
        limit = 3
    if limit <= 0:
        return {"items": [], "is_evidence": False, "disabled": False}
    limit = min(limit, SEARCH_TOP_K_MAX)

    query_text = query.strip() if isinstance(query, str) else ("" if query is None else str(query).strip())
    metric = metric_id.strip() if isinstance(metric_id, str) and metric_id.strip() else None

    cards = _load_cards_for_read(db_path)
    active = [card for card in cards if card.get("status") == "active"]
    if metric is not None:
        active = [
            card for card in active if metric in (card.get("metric_ids") or [])
        ]
    if not active:
        return {"items": [], "is_evidence": False, "disabled": False}

    terms = _query_terms(query_text)
    scored = _score_cards(active, query_text)
    if terms:
        positive = [entry for entry in scored if entry["score"] > 0]
        if positive:
            ranked = positive
        elif metric is not None:
            # 指标过滤是强约束；词面零命中时仍返回指标匹配候选（score=0），由调用方
            # 决定是否使用。没有指标过滤则不硬塞不相关卡片。
            ranked = scored
        else:
            ranked = []
    else:
        ranked = scored
    ranked.sort(key=lambda entry: (-float(entry["score"]), str(entry["card"]["card_id"])))
    items = [_search_item(entry) for entry in ranked[:limit]]
    return {"items": items, "is_evidence": False, "disabled": False}


def record_usage(
    card_id: str,
    version: int,
    session_id: str = "",
    turn_id: int = 0,
    trace_id: str = "",
    query: str = "",
    returned: bool = True,
    disabled: bool = False,
    source: str = "online",
    db_path: str | Path | None = None,
) -> None:
    """写一条 ``experience_card_usage`` 记录（P3 工具/评测 runner 调用）。

    不做卡片存在性校验、不改变经验卡；库不存在时自动建 schema（便于独立留痕）。
    ``source`` 可为 ``online`` / ``eval`` 等；``returned``/``disabled`` 以 0/1 落库。
    """

    try:
        version_int = int(version)
    except (TypeError, ValueError):
        version_int = 0
    try:
        turn_int = int(turn_id or 0)
    except (TypeError, ValueError):
        turn_int = 0
    with _write_tx(db_path) as conn:
        store.insert_usage(
            conn,
            card_id=str(card_id or ""),
            version=version_int,
            session_id=str(session_id or ""),
            turn_id=turn_int,
            trace_id=str(trace_id or ""),
            query=str(query or ""),
            returned=bool(returned),
            disabled=bool(disabled),
            source=str(source or "online"),
        )


__all__ = [
    "SEARCH_FIELD_WEIGHTS",
    "disable_card",
    "get_acceptance",
    "get_action_catalog",
    "get_card",
    "list_cards",
    "patch_card",
    "publish_card",
    "rebuild_cards",
    "record_usage",
    "rollback_card",
    "search_active_cards",
]
