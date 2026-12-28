"""整改工单本地台账与批准闸门。

写操作只由编排层在人工批准后执行；digest 是批准一致性凭据，
idempotency_key 保证同一草案重复批准只落一次单。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from app.common.errors import ApiError
from app.config import settings
from app.domain.agent import FrozenPlan
from app.security.auth import current_enterprise_tenant

ROOT = Path(__file__).resolve().parents[3]
DB_PATH = ROOT / "data" / "actions.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS rectification_ticket (
    ticket_id TEXT PRIMARY KEY,
    plan_digest TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    case_id TEXT NOT NULL,
    session_id TEXT,
    root_cause_label TEXT,
    owner_role TEXT,
    sop_ref TEXT,
    actions_json TEXT,
    evidence_refs_json TEXT,
    impact_json TEXT,
    plan_json TEXT,
    status TEXT NOT NULL,
    actor TEXT,
    approval_note TEXT,
    tenant TEXT NOT NULL DEFAULT 'platform',
    created_at TEXT NOT NULL,
    approved_at TEXT,
    submitted_at TEXT,
    external_ticket_id TEXT,
    satisfaction REAL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS action_event (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscription_rule (
    rule_id TEXT PRIMARY KEY,
    scope_json TEXT NOT NULL,
    channels_json TEXT NOT NULL,
    frequency TEXT NOT NULL,
    fatigue_limit INTEGER NOT NULL,
    active INTEGER NOT NULL,
    tenant TEXT NOT NULL DEFAULT 'platform',
    created_at TEXT NOT NULL
);
"""

SubmitFn = Callable[[dict], str]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for table in ("rectification_ticket", "subscription_rule"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "tenant" not in columns:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN tenant TEXT NOT NULL DEFAULT 'platform'"
            )
        if table == "rectification_ticket" and "plan_json" not in columns:
            conn.execute("ALTER TABLE rectification_ticket ADD COLUMN plan_json TEXT")
    conn.commit()
    return conn


def _scope(tenant: str | None) -> str | None:
    """显式 tenant 优先；否则跟随当前会话企业；平台角色返回 None（可看全量）。"""
    return tenant if tenant is not None else current_enterprise_tenant()


def _row_to_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    for key in ("actions_json", "evidence_refs_json", "impact_json", "plan_json"):
        if item.get(key):
            item[key.removesuffix("_json")] = json.loads(item[key])
    return item


def _log(conn: sqlite3.Connection, ticket_id: str, action: str, actor: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO action_event(ticket_id, action, actor, detail, at) VALUES(?,?,?,?,?)",
        (ticket_id, action, actor, json.dumps(detail, ensure_ascii=False), _now()),
    )


def create_draft(
    plan: FrozenPlan,
    *,
    case_id: str,
    session_id: str | None = None,
    idempotency_key: str | None = None,
    category: str = "IOT",
    tenant: str | None = None,
) -> dict:
    """冻结计划 → 待批准草案；幂等键重复时返回原草案。"""
    effective_tenant = tenant or current_enterprise_tenant() or "platform"
    key = idempotency_key or plan.digest
    if effective_tenant != "platform":
        key = f"{effective_tenant}:{key}"
    with _connect() as conn:
        existing = conn.execute(
            "SELECT * FROM rectification_ticket WHERE idempotency_key=?", (key,)
        ).fetchone()
        if existing:
            return {**_row_to_dict(existing), "duplicate": True}

        count = conn.execute("SELECT COUNT(*) FROM rectification_ticket").fetchone()[0]
        ticket_id = f"RECT-{datetime.now():%Y%m%d}-{count + 1:04d}"
        conn.execute(
            "INSERT INTO rectification_ticket("
            "ticket_id, plan_digest, idempotency_key, case_id, session_id, root_cause_label, "
            "owner_role, sop_ref, actions_json, evidence_refs_json, impact_json, plan_json, status, created_at"
            ", tenant) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ticket_id, plan.digest, key, case_id, session_id, plan.root_cause_label,
                plan.owner_role, plan.sop_ref,
                json.dumps(plan.actions, ensure_ascii=False),
                json.dumps(plan.evidence_refs, ensure_ascii=False),
                json.dumps({**plan.impact, "category": category}, ensure_ascii=False),
                json.dumps(plan.model_dump(), ensure_ascii=False),
                "PENDING_APPROVAL", _now(), effective_tenant,
            ),
        )
        _log(conn, ticket_id, "draft", "agent", {
            "plan_digest": plan.digest, "case_id": case_id, "session_id": session_id,
        })
        row = conn.execute(
            "SELECT * FROM rectification_ticket WHERE ticket_id=?", (ticket_id,)
        ).fetchone()
    return {**_row_to_dict(row), "duplicate": False}


def get(ticket_id: str, tenant: str | None = None) -> dict | None:
    scope = _scope(tenant)
    with _connect() as conn:
        if scope is None:
            row = conn.execute(
                "SELECT * FROM rectification_ticket WHERE ticket_id=?", (ticket_id,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM rectification_ticket WHERE ticket_id=? AND tenant=?",
                (ticket_id, scope),
            ).fetchone()
    return _row_to_dict(row) if row else None


def list_tickets(
    status: str | None = None, limit: int = 50, tenant: str | None = None
) -> list[dict]:
    scope = _scope(tenant)
    with _connect() as conn:
        if status and scope is not None:
            rows = conn.execute(
                "SELECT * FROM rectification_ticket WHERE status=? AND tenant=? "
                "ORDER BY created_at DESC LIMIT ?",
                (status, scope, limit),
            ).fetchall()
        elif status:
            rows = conn.execute(
                "SELECT * FROM rectification_ticket WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        elif scope is not None:
            rows = conn.execute(
                "SELECT * FROM rectification_ticket WHERE tenant=? "
                "ORDER BY created_at DESC LIMIT ?",
                (scope, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM rectification_ticket ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
    return [_row_to_dict(row) for row in rows]


def approve(
    ticket_id: str,
    *,
    plan_digest: str,
    actor: str,
    note: str,
    submit_fn: SubmitFn,
    idempotency_key: str | None = None,
    trace_id: str | None = None,
    tenant: str | None = None,
) -> dict:
    """批准闸门：digest 不一致拒绝；已提交且幂等键相同直接返回原结果。"""
    key = idempotency_key or plan_digest
    with _connect() as conn:
        scope = _scope(tenant)
        if scope is None:
            row = conn.execute(
                "SELECT * FROM rectification_ticket WHERE ticket_id=?", (ticket_id,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM rectification_ticket WHERE ticket_id=? AND tenant=?",
                (ticket_id, scope),
            ).fetchone()
        if row is None:
            raise ApiError("TICKET_NOT_FOUND", "整改单不存在", status_code=404, layer="治理")

        item = _row_to_dict(row)
        if item["status"] == "SUBMITTED" and (
            item["idempotency_key"] == key or item["plan_digest"] == plan_digest
        ):
            return {**item, "duplicate": True}
        if item["plan_digest"] != plan_digest:
            _log(conn, ticket_id, "digest_rejected", actor, {
                "expected": item["plan_digest"], "got": plan_digest, "trace_id": trace_id,
            })
            raise ApiError(
                "PLAN_DIGEST_MISMATCH",
                "草案已变更，请重新确认后批准",
                retryable=False,
                status_code=409,
                layer="治理",
            )
        if item["status"] not in {"PENDING_APPROVAL", "APPROVED"}:
            raise ApiError("TICKET_STATE_CONFLICT", "当前状态不可批准", status_code=409, layer="治理")

        external_id = submit_fn(item)
        conn.execute(
            "UPDATE rectification_ticket SET status='SUBMITTED', actor=?, approval_note=?, "
            "approved_at=?, submitted_at=?, external_ticket_id=? WHERE ticket_id=?",
            (actor, note, _now(), _now(), external_id, ticket_id),
        )
        _log(conn, ticket_id, "approved", actor, {
            "plan_digest": plan_digest, "note": note, "trace_id": trace_id,
            "session_id": item.get("session_id"),
        })
        _log(conn, ticket_id, "submitted", actor, {
            "external_ticket_id": external_id, "trace_id": trace_id,
            "session_id": item.get("session_id"),
        })
        updated = conn.execute(
            "SELECT * FROM rectification_ticket WHERE ticket_id=?", (ticket_id,)
        ).fetchone()
    return {**_row_to_dict(updated), "duplicate": False}


def reject(
    ticket_id: str, actor: str, note: str, trace_id: str | None = None,
    tenant: str | None = None,
) -> dict:
    with _connect() as conn:
        scope = _scope(tenant)
        if scope is None:
            row = conn.execute(
                "SELECT * FROM rectification_ticket WHERE ticket_id=?", (ticket_id,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM rectification_ticket WHERE ticket_id=? AND tenant=?",
                (ticket_id, scope),
            ).fetchone()
        if row is None:
            raise ApiError("TICKET_NOT_FOUND", "整改单不存在", status_code=404, layer="治理")
        conn.execute(
            "UPDATE rectification_ticket SET status='REJECTED', actor=?, approval_note=? WHERE ticket_id=?",
            (actor, note, ticket_id),
        )
        _log(conn, ticket_id, "rejected", actor, {
            "note": note, "trace_id": trace_id, "session_id": row["session_id"],
        })
        updated = conn.execute(
            "SELECT * FROM rectification_ticket WHERE ticket_id=?", (ticket_id,)
        ).fetchone()
    return _row_to_dict(updated)


def events(ticket_id: str) -> list[dict]:
    if _scope(None) is not None and get(ticket_id, _scope(None)) is None:
        return []
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM action_event WHERE ticket_id=? ORDER BY event_id", (ticket_id,)
        ).fetchall()
    return [dict(row) for row in rows]


def record_review(
    ticket_id: str,
    *,
    actual_root_cause: str,
    satisfaction: float,
    closed: bool,
    actor: str = "operator",
    note: str = "",
    tenant: str | None = None,
) -> dict:
    """回填业务结果：处置针对的根因、满意度与是否关闭。"""
    with _connect() as conn:
        scope = _scope(tenant)
        if scope is None:
            row = conn.execute(
                "SELECT * FROM rectification_ticket WHERE ticket_id=?", (ticket_id,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM rectification_ticket WHERE ticket_id=? AND tenant=?",
                (ticket_id, scope),
            ).fetchone()
        if row is None:
            raise ApiError("TICKET_NOT_FOUND", "整改单不存在", status_code=404, layer="治理")
        conn.execute(
            "UPDATE rectification_ticket SET satisfaction=?, closed_at=?, status=CASE WHEN ?=1 THEN 'CLOSED' ELSE status END "
            "WHERE ticket_id=?",
            (satisfaction, _now() if closed else None, 1 if closed else 0, ticket_id),
        )
        _log(conn, ticket_id, "review", actor, {
            "actual_root_cause": actual_root_cause,
            "satisfaction": satisfaction,
            "closed": closed,
            "note": note,
        })
        updated = conn.execute(
            "SELECT * FROM rectification_ticket WHERE ticket_id=?", (ticket_id,)
        ).fetchone()
    return _row_to_dict(updated)


def create_subscription(
    scope: dict,
    channels: list[str],
    frequency: str = "daily",
    fatigue_limit: int = 3,
    tenant: str | None = None,
) -> dict:
    effective_tenant = tenant or current_enterprise_tenant() or "platform"
    rule_id = f"SUB-{datetime.now():%H%M%S}-{len(list_subscriptions()) + 1:03d}"
    with _connect() as conn:
        conn.execute(
            "INSERT INTO subscription_rule(rule_id, scope_json, channels_json, frequency, fatigue_limit, active, created_at, tenant) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                rule_id, json.dumps(scope, ensure_ascii=False), json.dumps(channels, ensure_ascii=False),
                frequency, fatigue_limit, 1, _now(), effective_tenant,
            ),
        )
    return {
        "rule_id": rule_id, "scope": scope, "channels": channels,
        "frequency": frequency, "fatigue_limit": fatigue_limit, "active": True,
    }


def list_subscriptions(tenant: str | None = None) -> list[dict]:
    scope = _scope(tenant)
    with _connect() as conn:
        if scope is None:
            rows = conn.execute("SELECT * FROM subscription_rule ORDER BY created_at DESC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM subscription_rule WHERE tenant=? ORDER BY created_at DESC",
                (scope,),
            ).fetchall()
    return [
        {
            "rule_id": row["rule_id"],
            "scope": json.loads(row["scope_json"]),
            "channels": json.loads(row["channels_json"]),
            "frequency": row["frequency"],
            "fatigue_limit": row["fatigue_limit"],
            "active": bool(row["active"]),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def set_subscription(rule_id: str, active: bool, tenant: str | None = None) -> dict | None:
    scope = _scope(tenant)
    with _connect() as conn:
        if scope is None:
            conn.execute(
                "UPDATE subscription_rule SET active=? WHERE rule_id=?", (1 if active else 0, rule_id)
            )
            row = conn.execute(
                "SELECT * FROM subscription_rule WHERE rule_id=?", (rule_id,)
            ).fetchone()
        else:
            conn.execute(
                "UPDATE subscription_rule SET active=? WHERE rule_id=? AND tenant=?",
                (1 if active else 0, rule_id, scope),
            )
            row = conn.execute(
                "SELECT * FROM subscription_rule WHERE rule_id=? AND tenant=?",
                (rule_id, scope),
            ).fetchone()
    if row is None:
        return None
    return {
        "rule_id": row["rule_id"], "scope": json.loads(row["scope_json"]),
        "channels": json.loads(row["channels_json"]), "frequency": row["frequency"],
        "fatigue_limit": row["fatigue_limit"], "active": bool(row["active"]),
    }


def submit_local(draft: dict) -> str:
    """lite 模式：本地快照落库，返回本地单号。"""
    if settings.data_source == "project_one":
        return submit_project_one(draft)
    return f"LOCAL-{draft['ticket_id']}"


def submit_project_one(draft: dict) -> str:
    """full 模式：调用项目一通用工单接口，状态机与 SLA 仍归属项目一。"""
    from app.integrations import project_one
    from app.security.auth import current_enterprise_tenant

    impact = draft.get("impact") or {}
    enterprise_id = impact.get("enterprise_id")
    if enterprise_id is None:
        enterprise_id = current_enterprise_tenant() or settings.project_one_default_enterprise_id
    if enterprise_id is None:
        raise RuntimeError(
            "项目一整改单缺少 enterprise_id；请配置审批企业或 SENTINEL_PROJECT_ONE_DEFAULT_ENTERPRISE_ID"
        )
    payload = {
        "enterpriseId": int(enterprise_id),
        "contractId": impact.get("contract_id"),
        "title": f"SentinelOps 整改：{draft['root_cause_label'][:60]}",
        "description": (
            f"归因案例 {draft['case_id']}；根因 {draft['root_cause_label']}；"
            f"处置动作 {' / '.join(draft.get('actions', []))[:600]}；"
            f"证据 {', '.join(draft.get('evidence_refs', [])[:5])}"
        )[:2000],
        "category": impact.get("category", "IOT"),
        "priority": impact.get("priority", "HIGH"),
    }
    ticket_id = project_one.create_ticket(payload, draft["idempotency_key"])
    if not ticket_id:
        raise RuntimeError("project one ticket create returned no ticket id")
    return ticket_id
