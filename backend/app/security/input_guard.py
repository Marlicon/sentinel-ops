"""对话入口的输入安全闸门：在线复用 harness 的确定性注入/越权检测。"""

from __future__ import annotations

from app.common.errors import ApiError
from app.harness.adversarial import detect


def ensure_safe_input(text: str) -> None:
    """命中越权/注入/答案泄漏等模式时结构化拒绝；命中细节进 error.details。"""
    hits = detect(text or "")
    if not hits:
        return
    codes = sorted({hit.code for hit in hits})
    raise ApiError(
        "PROMPT_INJECTION_BLOCKED",
        "输入包含越权、提示词注入或绕过证据边界的要求，本次请求未执行。"
        "请改为正常的查询、排查或合同/知识问答。",
        status_code=400,
        retryable=False,
        layer="治理",
        details={
            "codes": codes,
            "intercepts": [hit.__dict__ for hit in hits[:4]],
        },
    )
