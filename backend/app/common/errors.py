"""结构化错误与统一响应。

结构化错误统一含 reason / retryable / traceId，供前端呈现与评测归因使用（L0 §7.7）。
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field


def new_trace_id() -> str:
    """生成一次请求的 traceId。"""
    return uuid4().hex


class ErrorDetail(BaseModel):
    """结构化错误体。"""

    reason: str = Field(description="机器可读的错误原因码")
    message: str = Field(description="面向用户的说明")
    retryable: bool = Field(default=False, description="是否可原样重试")
    trace_id: str = Field(description="链路追踪标识")
    layer: str | None = Field(default=None, description="失败所在层：route/plan/retrieve/drill/tool/verify")
    details: dict | None = Field(default=None, description="结构化补充信息，例如解析错误列表")


class ApiError(Exception):
    """业务异常。由异常处理器转换为统一响应。"""

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        retryable: bool = False,
        layer: str | None = None,
        trace_id: str | None = None,
        status_code: int = 400,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.retryable = retryable
        self.layer = layer
        self.trace_id = trace_id or new_trace_id()
        self.status_code = status_code
        self.details = details

    def to_detail(self) -> ErrorDetail:
        return ErrorDetail(
            reason=self.reason,
            message=self.message,
            retryable=self.retryable,
            trace_id=self.trace_id,
            layer=self.layer,
            details=self.details,
        )


class ApiResponse(BaseModel):
    """统一响应包装。"""

    data: Any = None
    trace_id: str
    error: ErrorDetail | None = None
