"""经验回流 API（``/api/v1/experience``）：审核、编辑、发布、停用、回滚与验收读取。

* GET 类接口只要求已登录（认证中间件），不要求 ``knowledge`` 权限；
* 写操作（rebuild / PATCH / publish / disable / rollback）统一
  ``require_permission(request, "knowledge")``，actor 由 ``resolve_actor`` 解析
  （full 模式取当前会话身份；lite 模式可用 body.actor，缺省 ``operator``）；
* 领域异常 ``ExperienceError`` 在边界转换为 ``ApiError``，由全局处理器包装成
  ``{data, trace_id, error}``；列表/重建/验收等成功响应统一 ``envelope``。

请求体使用宽松模型（``Any``）以便缺字段/类型错误也返回结构化的 ApiError（422/400），
而不是裸的 FastAPI 校验错误。
"""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.api.envelope import envelope
from app.common.errors import ApiError
from app.experience import service as experience_service
from app.experience.schemas import ExperienceError
from app.security.auth import require_permission, resolve_actor

router = APIRouter(prefix="/experience", tags=["experience"])


class RebuildRequest(BaseModel):
    """POST /rebuild：body 可省略；actor 仅 lite 模式生效。"""

    actor: Any = "operator"


class PatchRequest(BaseModel):
    patch: Any = None
    reason: Any = ""
    actor: Any = "operator"


class PublishRequest(BaseModel):
    version: Any = None
    reason: Any = None
    actor: Any = "operator"


class ReasonRequest(BaseModel):
    reason: Any = None
    actor: Any = "operator"


def _raise_api(exc: ExperienceError) -> NoReturn:
    """把领域异常转换为统一 ApiError（保留 reason / message / status_code）。"""

    raise ApiError(
        exc.reason,
        exc.message,
        status_code=exc.status_code,
        layer="experience",
        details=exc.details,
    ) from exc


def _actor(request: Request, body_actor: Any) -> str:
    fallback = (
        body_actor.strip()
        if isinstance(body_actor, str) and body_actor.strip()
        else "operator"
    )
    return resolve_actor(request, fallback)


@router.get("/cards")
def list_cards_endpoint(request: Request, status: str | None = None) -> dict:
    """卡片摘要列表 + 状态计数 + 机制概览 + 动作目录 + 数据包标识。

    ``status`` 可选 draft|active|archived|disabled，兼容逗号分隔（也可省略/all）。
    """

    try:
        data = experience_service.list_cards(status)
    except ExperienceError as exc:
        _raise_api(exc)
    return envelope(data, request)


@router.get("/cards/{card_version_id}")
def get_card_endpoint(card_version_id: str, request: Request) -> dict:
    """完整卡（含 sources/action_stats）+ 机制级操作历史 + 本版本最近使用记录。"""

    try:
        result = experience_service.get_card(card_version_id)
    except ExperienceError as exc:
        _raise_api(exc)
    if result is None:
        raise ApiError(
            "EXPERIENCE_CARD_NOT_FOUND",
            f"经验卡版本不存在：{card_version_id}",
            status_code=404,
            layer="experience",
            details={"card_version_id": card_version_id},
        )
    result["action_catalog"] = experience_service.get_action_catalog()
    return envelope(result, request)


@router.post("/rebuild")
def rebuild_endpoint(request: Request, payload: RebuildRequest | None = None) -> dict:
    """管理员：从 v2 source 确定性重算并补草稿（不发布、不覆盖已有草稿）。"""

    require_permission(request, "knowledge")
    actor = _actor(request, payload.actor if payload is not None else None)
    try:
        data = experience_service.rebuild_cards(actor=actor)
    except ExperienceError as exc:
        _raise_api(exc)
    return envelope(data, request)


@router.patch("/cards/{card_version_id}")
def patch_card_endpoint(
    card_version_id: str, request: Request, payload: PatchRequest | None = None
) -> dict:
    """管理员：编辑 draft，或基于 active 派生下一版 draft；返回 {card, action:"edit"}。"""

    require_permission(request, "knowledge")
    patch = payload.patch if payload is not None else None
    reason = payload.reason if payload is not None else ""
    actor = _actor(request, payload.actor if payload is not None else None)
    try:
        result = experience_service.patch_card(
            card_version_id, patch, actor, reason
        )
    except ExperienceError as exc:
        _raise_api(exc)
    return envelope({"card": result["card"], "action": "edit"}, request)


@router.post("/cards/{card_version_id}/publish")
def publish_card_endpoint(
    card_version_id: str, request: Request, payload: PublishRequest | None = None
) -> dict:
    """管理员：发布指定 draft（version 必须匹配，reason 必填）；旧 active 自动归档。"""

    require_permission(request, "knowledge")
    version = payload.version if payload is not None else None
    reason = payload.reason if payload is not None else None
    actor = _actor(request, payload.actor if payload is not None else None)
    try:
        result = experience_service.publish_card(
            card_version_id, version, actor, reason
        )
    except ExperienceError as exc:
        _raise_api(exc)
    return envelope({"card": result["card"]}, request)


@router.post("/cards/{card_version_id}/disable")
def disable_card_endpoint(
    card_version_id: str, request: Request, payload: ReasonRequest | None = None
) -> dict:
    """管理员：停用当前 active（reason 必填）。"""

    require_permission(request, "knowledge")
    reason = payload.reason if payload is not None else None
    actor = _actor(request, payload.actor if payload is not None else None)
    try:
        result = experience_service.disable_card(card_version_id, actor, reason)
    except ExperienceError as exc:
        _raise_api(exc)
    return envelope({"card": result["card"]}, request)


@router.post("/cards/{card_version_id}/rollback")
def rollback_card_endpoint(
    card_version_id: str, request: Request, payload: ReasonRequest | None = None
) -> dict:
    """管理员：回滚到 archived/disabled 历史版本（不新建版本、不改历史内容）。"""

    require_permission(request, "knowledge")
    reason = payload.reason if payload is not None else ""
    actor = _actor(request, payload.actor if payload is not None else None)
    try:
        result = experience_service.rollback_card(card_version_id, actor, reason)
    except ExperienceError as exc:
        _raise_api(exc)
    return envelope({"card": result["card"]}, request)


@router.get("/acceptance")
def acceptance_endpoint(request: Request) -> dict:
    """只读经验验收产物；未运行 → missing，skipped 原样透传，不编数字。"""

    try:
        data = experience_service.get_acceptance()
    except ExperienceError as exc:
        _raise_api(exc)
    return envelope(data, request)
