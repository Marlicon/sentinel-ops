"""OpenAI 兼容模型客户端（OpenCode Console deepseek-v4.1-flash）。

设计约束（L1 §0 / §4）：
- 写权限永不交给模型；模型只做规划、叙述整理与可选的证据核验；
- 所有调用带 token/latency 观测，失败自动降级，绝不阻断主链路；
- ground truth 不进入任何 prompt，评测排序由确定性内核负责。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

from openai import OpenAI

from app.config import settings


class LlmUnavailable(Exception):
    """密钥未配置或增强点关闭。"""


class LlmCallError(Exception):
    """模型调用失败，调用方应降级。"""


@dataclass(frozen=True)
class ToolCall:
    """模型发起的一次 function calling 请求。"""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class LlmResponse:
    text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    degraded_retry: bool = False
    tool_calls: tuple[ToolCall, ...] = ()

    @property
    def usage(self) -> dict:
        return {
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_ms": self.latency_ms,
            "degraded_retry": self.degraded_retry,
        }


@lru_cache(maxsize=1)
def _client() -> OpenAI:
    # OpenCode Go 的推理入口要求客户端带稳定的会话头与会话标识（官方文档
    # /docs/console/go "Where can I use it?"）；缺少 x-opencode-session 会被 400 拒绝。
    # 其他 OpenAI 兼容端点不带这两个头，避免无谓差异。
    headers: dict[str, str] = {}
    if "opencode.ai" in settings.llm_base_url:
        headers = {
            "User-Agent": "sentinel-ops/1.0",
            "x-opencode-session": settings.llm_session_id or f"sentinel-ops-{uuid.uuid4().hex[:16]}",
        }
    return OpenAI(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
        default_headers=headers or None,
    )


# 主模型若返回 404/无权限，进程内标记为不可用，避免每次调用重复等待超时
_unavailable_models: set[str] = set()


def enabled(feature: str) -> bool:
    """feature: planner / narrative / verify。"""
    if not settings.llm_configured:
        return False
    return bool(getattr(settings, f"llm_use_for_{feature}", False))


def chat(
    system: str,
    user: str,
    *,
    feature: str,
    json_mode: bool = False,
    max_tokens: int | None = None,
) -> LlmResponse:
    """Chat Completions 调用；主模型不可用自动回退，参数不兼容时降级重试。

    `json_mode` 仅作为提示词约定；思考模型开启 response_format 会把 token 耗尽在
    思考段导致空输出，因此由 `parse_json` 从正文中稳健提取 JSON。
    """
    if not settings.llm_configured:
        raise LlmUnavailable("模型密钥未配置")
    client = _client()
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    models = [m for m in (settings.llm_model, settings.llm_fallback_model) if m and m not in _unavailable_models]
    models = list(dict.fromkeys(models))
    if not models:
        raise LlmCallError("所有候选模型均不可用")

    started = time.perf_counter()
    last_error: Exception | None = None
    degraded_retry = False
    for model in models:
        param_sets: list[dict] = [
            {
                "model": model,
                "messages": messages,
                "max_completion_tokens": max_tokens or settings.llm_max_tokens,
                "temperature": settings.llm_temperature,
            },
            # 兼容端点可能只允许固定 temperature，去掉再试
            {
                "model": model,
                "messages": messages,
                "max_completion_tokens": max_tokens or settings.llm_max_tokens,
            },
        ]
        for params in param_sets:
            try:
                response = client.chat.completions.create(**params)
                text = response.choices[0].message.content or "" if response.choices else ""
                usage = response.usage
                return LlmResponse(
                    text=text.strip(),
                    model=response.model or model,
                    prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                    completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    degraded_retry=degraded_retry,
                )
            except Exception as exc:  # noqa: BLE001 - 兼容端点错误类型不统一
                last_error = exc
                degraded_retry = True
                name = type(exc).__name__
                # 模型不存在/无权限 → 换下一个模型；参数不兼容 → 换下一组参数
                if "NotFound" in name or "404" in str(exc) or "Permission" in str(exc):
                    _unavailable_models.add(model)
                    break
    raise LlmCallError(f"{type(last_error).__name__}: {last_error}" if last_error else "模型调用失败")


def _candidate_models() -> list[str]:
    models = [
        m
        for m in (settings.llm_model, settings.llm_fallback_model)
        if m and m not in _unavailable_models
    ]
    return list(dict.fromkeys(models))


def _create_with_fallback(params_for: Callable[[str, bool], dict], feature: str) -> LlmResponse:
    """按候选模型 × 参数组重试；模型 404/无权限换模型，参数不兼容去掉 temperature。"""
    client = _client()
    started = time.perf_counter()
    last_error: Exception | None = None
    degraded_retry = False
    for model in _candidate_models():
        for with_temperature in (True, False):
            params = params_for(model, with_temperature)
            try:
                response = client.chat.completions.create(**params)
                message = response.choices[0].message if response.choices else None
                usage = response.usage
                tool_calls = tuple(
                    ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments or "")
                    for tc in (getattr(message, "tool_calls", None) or [])
                )
                return LlmResponse(
                    text=((message.content or "") if message else "").strip(),
                    model=response.model or model,
                    prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                    completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    degraded_retry=degraded_retry,
                    tool_calls=tool_calls,
                )
            except Exception as exc:  # noqa: BLE001 - 兼容端点错误类型不统一
                last_error = exc
                degraded_retry = True
                name = type(exc).__name__
                if "NotFound" in name or "404" in str(exc) or "Permission" in str(exc):
                    _unavailable_models.add(model)
                    break
    raise LlmCallError(f"{type(last_error).__name__}: {last_error}" if last_error else "模型调用失败")


def _create_streaming_with_fallback(
    params_for: Callable[[str, bool], dict],
    feature: str,
    on_delta: Callable[[str], None],
) -> LlmResponse:
    """Stream visible text while retaining tool-call assembly and pre-output fallbacks."""
    client = _client()
    started = time.perf_counter()
    last_error: Exception | None = None
    degraded_retry = False
    emitted_text = False

    for model in _candidate_models():
        for with_temperature in (True, False):
            params = {**params_for(model, with_temperature), "stream": True}
            text_parts: list[str] = []
            tool_parts: dict[int, dict[str, str]] = {}
            prompt_tokens = 0
            completion_tokens = 0
            response_model = model
            try:
                stream = client.chat.completions.create(**params)
                for chunk in stream:
                    response_model = getattr(chunk, "model", None) or response_model
                    usage = getattr(chunk, "usage", None)
                    if usage is not None:
                        prompt_tokens = getattr(usage, "prompt_tokens", 0) or prompt_tokens
                        completion_tokens = getattr(usage, "completion_tokens", 0) or completion_tokens
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    delta = getattr(choices[0], "delta", None)
                    content = getattr(delta, "content", None)
                    if isinstance(content, str) and content:
                        text_parts.append(content)
                        emitted_text = True
                        on_delta(content)
                    for part in getattr(delta, "tool_calls", None) or []:
                        index = getattr(part, "index", 0)
                        accumulated = tool_parts.setdefault(
                            index, {"id": "", "name": "", "arguments": ""}
                        )
                        call_id = getattr(part, "id", None)
                        if call_id:
                            accumulated["id"] = call_id
                        function = getattr(part, "function", None)
                        if function is not None:
                            accumulated["name"] += getattr(function, "name", None) or ""
                            accumulated["arguments"] += (
                                getattr(function, "arguments", None) or ""
                            )

                tool_calls = tuple(
                    ToolCall(
                        id=part["id"],
                        name=part["name"],
                        arguments=part["arguments"],
                    )
                    for _, part in sorted(tool_parts.items())
                )
                return LlmResponse(
                    text="".join(text_parts).strip(),
                    model=response_model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    degraded_retry=degraded_retry,
                    tool_calls=tool_calls,
                )
            except Exception as exc:
                last_error = exc
                if emitted_text:
                    raise LlmCallError(
                        f"流式输出中断，未重试以避免重复内容：{type(exc).__name__}: {exc}"
                    ) from exc
                degraded_retry = True
                name = type(exc).__name__
                if "NotFound" in name or "404" in str(exc) or "Permission" in str(exc):
                    _unavailable_models.add(model)
                    break

    raise LlmCallError(
        f"{type(last_error).__name__}: {last_error}" if last_error else f"{feature} 模型调用失败"
    )


def chat_messages(
    messages: list[dict],
    *,
    feature: str,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
    max_tokens: int | None = None,
    on_delta: Callable[[str], None] | None = None,
) -> LlmResponse:
    """多轮消息 + function calling 入口（agent loop 使用）。

    与 chat() 的差异：接收完整 messages（含 assistant.tool_calls 与 role=tool 结果），
    支持 tools/tool_choice，返回值解析出结构化 ToolCall。
    """
    if not settings.llm_configured:
        raise LlmUnavailable("模型密钥未配置")

    def params_for(model: str, with_temperature: bool) -> dict:
        params: dict = {
            "model": model,
            "messages": messages,
            "max_completion_tokens": max_tokens or settings.llm_max_tokens,
        }
        if with_temperature:
            params["temperature"] = settings.llm_temperature
        if tools:
            params["tools"] = tools
        if tool_choice:
            params["tool_choice"] = tool_choice
        return params

    if on_delta is not None:
        return _create_streaming_with_fallback(params_for, feature, on_delta)
    return _create_with_fallback(params_for, feature)


def chat_or_none(
    system: str,
    user: str,
    *,
    feature: str,
    json_mode: bool = False,
    max_tokens: int | None = None,
) -> LlmResponse | None:
    """增强点统一入口：未启用或失败返回 None，由调用方走确定性路径。"""
    if not enabled(feature):
        return None
    try:
        return chat(system, user, feature=feature, json_mode=json_mode, max_tokens=max_tokens)
    except (LlmUnavailable, LlmCallError):
        return None


def chat_once(
    messages: list[dict],
    *,
    feature: str = "text2sql",
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
) -> LlmResponse:
    """Text2SQL 专用 single-shot 调用：每次只发 1 个底层请求，不隐式重试/不切换模型。

    与 ``chat_messages`` 的隐式主备模型×参数重试不同，Text2SQL 的重试由它自己的
    attempt 循环显式控制（最多 3 次名义尝试，总底层 HTTP 请求 ≤3）。调用方必须
    把每次返回的 ``prompt_tokens/completion_tokens`` 计入总用量。

    ``feature`` 仅用于调用方日志/错误上下文，不参与模型或重试选择。
    """
    del feature
    if not settings.llm_configured:
        raise LlmUnavailable("模型密钥未配置")
    model = (settings.llm_model or "").strip()
    if not model or model in _unavailable_models:
        raise LlmCallError("Text2SQL 模型不可用")
    client = _client()
    if timeout is not None:
        client = client.with_options(timeout=timeout)
    params: dict = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": max_tokens or settings.llm_max_tokens,
    }
    if settings.text2sql_send_temperature:
        params["temperature"] = (
            settings.text2sql_temperature if temperature is None else temperature
        )
    started = time.perf_counter()
    try:
        response = client.chat.completions.create(**params)
    except Exception as exc:  # noqa: BLE001 - 兼容端点错误类型不统一
        raise LlmCallError(f"{type(exc).__name__}: {exc}") from None
    if not response.choices:
        raise LlmCallError("模型返回空 choices")
    text = response.choices[0].message.content or ""
    usage = response.usage
    return LlmResponse(
        text=text.strip(),
        model=response.model or model,
        prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
        latency_ms=int((time.perf_counter() - started) * 1000),
        degraded_retry=False,
    )


def parse_json(text: str) -> dict:
    """从模型输出中稳健提取 JSON 对象（容忍代码围栏与前后说明）。"""
    if not text:
        return {}
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        value = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def status() -> dict:
    """配置观测（不暴露密钥）。"""
    return {
        "configured": settings.llm_configured,
        "base_url": settings.llm_base_url,
        "model": settings.llm_model,
        "effective_model": next(
            (m for m in (settings.llm_model, settings.llm_fallback_model) if m and m not in _unavailable_models),
            settings.llm_fallback_model or settings.llm_model,
        ),
        "features": {
            "planner": enabled("planner"),
            "narrative": enabled("narrative"),
            "verify": enabled("verify"),
        },
        "limits": {
            "timeout_seconds": settings.llm_timeout_seconds,
            "max_tokens": settings.llm_max_tokens,
            "token_budget": settings.token_budget,
        },
    }
