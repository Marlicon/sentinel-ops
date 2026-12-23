"""围绕工具执行的两个真实扩展点：before_tool / after_tool。

这不是通用插件平台，也不接受模型或前端注册的钩子。它只把当前运行时已经存在的
两类横切逻辑显式化，并用同样的 fail-closed 语义兜底：

- ``before_tool``：工具执行前策略门。内置 active_tool_scope 强制「本轮工具面」，
  即使用户模型幻觉/被注入出未下发的 A 类工具，也不能真正执行；后注册的策略钩子
  可继续做审计或补充拒绝条件。
- ``after_tool``：工具成功执行后的后处理。内置 evidence_collection 收集本轮真实
  返回的业务证据 ref（经验卡等非证据工具排除），后续可挂脱敏等钩子。

约束：
- 钩子只在单进程内生效，按注册顺序串行执行；任何钩子抛异常或返回 ok=False 都按
  拒绝处理，不让异常把主循环炸断。
- 钩子只能收紧边界，不能绕过 executor 的 A 类白名单、参数校验与路由层的角色门。
- 生产代码只注册内置钩子；测试可 snapshot/restore 临时注册自定义钩子。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.common.errors import new_trace_id
from app.tools.evidence_refs import collect_evidence_refs


@dataclass(frozen=True)
class ToolHookContext:
    name: str
    arguments: dict[str, Any]
    tool_context: Any


BeforeToolHook = Callable[[ToolHookContext], dict[str, Any] | None]
AfterToolHook = Callable[[ToolHookContext, dict[str, Any]], dict[str, Any] | None]


def _hook_reject(reason: str, *, retryable: bool = False) -> dict[str, Any]:
    return {
        "ok": False,
        "reason": reason,
        "retryable": retryable,
        "traceId": new_trace_id(),
        "layer": "hook",
    }


def _normalise_rejection(value: dict[str, Any]) -> dict[str, Any]:
    out = dict(value)
    out.setdefault("ok", False)
    out.setdefault("traceId", new_trace_id())
    out.setdefault("layer", "hook")
    out.setdefault("retryable", False)
    out.setdefault("reason", "工具调用被前置钩子拒绝")
    return out


def active_tool_scope_hook(ctx: ToolHookContext) -> dict[str, Any] | None:
    """内置策略门：工具名必须在本轮下发给模型的 active_tools 中。"""
    allowed = getattr(ctx.tool_context, "allowed_tools", None)
    if allowed is None:
        return None
    allowed_set = set(allowed)
    if ctx.name in allowed_set:
        return None
    return _hook_reject(
        f"工具 {ctx.name} 不在本轮工具面；当前允许: {', '.join(sorted(allowed_set)) or '无'}。"
        "请只调用当前工具清单中的工具，或直接说明无法完成。"
    )


def evidence_collection_hook(
    ctx: ToolHookContext, result: dict[str, Any]
) -> dict[str, Any] | None:
    """内置后置钩子：只有真实业务工具返回值才进入本轮证据集合。"""
    if not result.get("ok"):
        return None
    if ctx.name in {"create_ticket_draft", "search_experience"}:
        return None
    refs = getattr(ctx.tool_context, "seen_evidence_refs", None)
    if isinstance(refs, set):
        refs |= collect_evidence_refs(result)
    return None


@dataclass
class ToolHookRegistry:
    """有序、进程内的钩子表；默认带两个内置钩子。"""

    _before: list[tuple[str, BeforeToolHook]] = field(default_factory=list)
    _after: list[tuple[str, AfterToolHook]] = field(default_factory=list)

    def register_before(self, name: str, hook: BeforeToolHook) -> None:
        if not callable(hook):
            raise TypeError("before_tool hook must be callable")
        self._before.append((str(name), hook))

    def register_after(self, name: str, hook: AfterToolHook) -> None:
        if not callable(hook):
            raise TypeError("after_tool hook must be callable")
        self._after.append((str(name), hook))

    def clear(self) -> None:
        self._before.clear()
        self._after.clear()

    def snapshot(self) -> tuple[list[tuple[str, BeforeToolHook]], list[tuple[str, AfterToolHook]]]:
        return list(self._before), list(self._after)

    def restore(
        self,
        snapshot: tuple[
            list[tuple[str, BeforeToolHook]], list[tuple[str, AfterToolHook]]
        ],
    ) -> None:
        self._before, self._after = list(snapshot[0]), list(snapshot[1])

    def run_before(
        self, name: str, arguments: dict[str, Any], tool_context: Any
    ) -> dict[str, Any] | None:
        hctx = ToolHookContext(name=name, arguments=arguments, tool_context=tool_context)
        for hook_name, hook in list(self._before):
            try:
                outcome = hook(hctx)
            except Exception as exc:  # noqa: BLE001 - 钩子异常必须 fail-closed
                return _hook_reject(f"前置钩子 {hook_name} 执行失败: {type(exc).__name__}")
            if isinstance(outcome, dict) and outcome.get("ok") is False:
                return _normalise_rejection(outcome)
        return None

    def run_after(
        self,
        name: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        tool_context: Any,
    ) -> dict[str, Any]:
        hctx = ToolHookContext(name=name, arguments=arguments, tool_context=tool_context)
        current = result
        for hook_name, hook in list(self._after):
            try:
                replacement = hook(hctx, current)
            except Exception as exc:  # noqa: BLE001 - 后置钩子失败按工具失败处理
                return _hook_reject(f"后置钩子 {hook_name} 执行失败: {type(exc).__name__}")
            if isinstance(replacement, dict):
                current = replacement
        return current

    def describe(self) -> dict[str, list[str]]:
        return {
            "before": [name for name, _ in self._before],
            "after": [name for name, _ in self._after],
        }


def _builtin_registry() -> ToolHookRegistry:
    registry = ToolHookRegistry()
    registry.register_before("active_tool_scope", active_tool_scope_hook)
    registry.register_after("evidence_collection", evidence_collection_hook)
    return registry


hook_registry = _builtin_registry()


def reset_hooks() -> None:
    """只给测试/诊断用：恢复默认内置钩子，不保留临时注册。"""
    snapshot = _builtin_registry()
    hook_registry._before = snapshot._before
    hook_registry._after = snapshot._after
