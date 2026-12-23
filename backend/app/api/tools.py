"""工具面 API：清单（A9/B2/C11）+ 只读工具调用 + 证据回查。"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.api.envelope import envelope
from app.tools.actions import (
    CreateDraftArgs,
    TicketStatusArgs,
    create_ticket_draft,
    get_ticket_status,
)
from app.tools.evidence import FetchEvidenceArgs, fetch_evidence_doc
from app.tools.registry import manifest
from app.tools.sql import run_sql

router = APIRouter(prefix="/tools", tags=["tools"])


class SqlBody(BaseModel):
    sql: str
    scope_region: str | None = None
    limit: int = Field(default=50, ge=1, le=200)


@router.get("/manifest")
def tool_manifest(request: Request) -> dict:
    return envelope(manifest(), request)


@router.post("/fetch-evidence")
def fetch_evidence(body: FetchEvidenceArgs, request: Request) -> dict:
    return envelope(fetch_evidence_doc(body), request)


@router.post("/sql-readonly")
def sql_readonly(body: SqlBody, request: Request) -> dict:
    return envelope(run_sql(body.sql, body.scope_region, body.limit), request)


@router.post("/create-draft")
def create_draft(body: CreateDraftArgs, request: Request) -> dict:
    return envelope(create_ticket_draft(body), request)


@router.post("/ticket-status")
def ticket_status(body: TicketStatusArgs, request: Request) -> dict:
    return envelope(get_ticket_status(body), request)
