"""任务路由 API。

POST /api/v1/route：对用户输入分类，返回任务类型、复杂度、置信度与分类依据。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.api.envelope import envelope
from app.domain.router import RouterResult
from app.router.engine import route as route_engine

router = APIRouter(prefix="/route", tags=["router"])


class RouteRequest(BaseModel):
    text: str = Field(min_length=0, description="用户输入的任务描述")


@router.post("")
async def classify(body: RouteRequest, request: Request) -> dict:
    result: RouterResult = route_engine(body.text)
    return envelope(result.model_dump(), request)
