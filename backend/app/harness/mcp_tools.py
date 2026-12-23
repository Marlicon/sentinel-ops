"""MCP Server 工具面：stdio + Streamable HTTP 双传输，只暴露 A 类无状态只读分析子集。

单一事实来源（不再手写第二套工具契约）：
- 白名单：``app.tools.registry.A_TOOLS`` 中 ``mcp_exposed=True`` 的工具；
- 参数 schema：``app.tools.schema.ARGS_MODELS``（经 ``openai_tools`` 导出，与模型侧同源）；
- 工具描述：``app.tools.schema.DESCRIPTIONS``；
- 执行链路：统一 ``execute_tool(name, arguments, context=ToolContext(allowed_tools=(name,)))``，
  复用 A 类白名单、Pydantic 校验、before/after hook 与结构化错误，不再保留路由/检索/归因旁路。

暴露边界（为什么不把全部 A 类都给 MCP）：
- 写动作与审批不暴露：``create_ticket_draft`` / ``get_ticket_status`` 依赖会话与人工批准流程；
  B 类 ``submit_ticket`` / ``record_outcome`` 永不触达，写操作必须走人工批准 API。
- 可信上下文依赖不暴露：``search_policy_chunks`` / ``search_contract_clauses`` /
  ``calculate_contract_compensation`` 需要租户、角色或会话合同上下文；``query_database``
  需要 full + project_one + OPS_ADMIN + 项目一 token。无状态 MCP 客户端不携带这些身份。
- ``run_sql_readonly`` 保留在只读面；在 project_one（full）下由工具自身拒绝，MCP 不额外放开。
- stdio 是本地信任面（以启动用户身份运行）；HTTP 仍挂 ``/mcp``，沿用现有认证/CSRF 中间件，
  未登录保持 401。

``list_tool_manifest`` 是唯一不来自 registry 的只读元数据工具，用于透明展示 A/B 分层、
真实 ``mcp_exposed`` 标志与 MCP 实际可调用的工具名。
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase, FuncMetadata
from pydantic import ConfigDict

from app.tools.executor import ToolContext, execute_tool
from app.tools.registry import A_TOOLS, B_TOOLS, ToolSpec
from app.tools.registry import manifest as registry_manifest
from app.tools.schema import ARGS_MODELS, DESCRIPTIONS, openai_tools

MANIFEST_TOOL = "list_tool_manifest"
MANIFEST_DESCRIPTION = (
    "只读元数据工具：列出 A/B 分层、真实 mcp_exposed 白名单与 MCP 实际可调用的工具名"
    "（含本清单工具）；用于核对边界，不是业务执行入口"
)
BOUNDARY_RULE = (
    "MCP 仅暴露 A 类中 mcp_exposed=True 的无状态只读分析工具；"
    "写动作/人工审批、租户与角色依赖工具不在本工具面，写动作必须走人工批准 API。"
)


def _exposed_specs() -> tuple[ToolSpec, ...]:
    """从 registry 派生 MCP 白名单，并在配置漂移时 fail-closed。"""
    if any(spec.mcp_exposed for spec in B_TOOLS):
        raise RuntimeError("B 类写工具不得标记 mcp_exposed=True")
    specs = tuple(spec for spec in A_TOOLS if spec.mcp_exposed)
    missing_args = [spec.name for spec in specs if spec.name not in ARGS_MODELS]
    if missing_args:
        raise RuntimeError(f"mcp_exposed 工具缺少 ARGS_MODELS 参数契约: {missing_args}")
    missing_desc = [spec.name for spec in specs if spec.name not in DESCRIPTIONS]
    if missing_desc:
        raise RuntimeError(f"mcp_exposed 工具缺少 DESCRIPTIONS 描述: {missing_desc}")
    return specs


MCP_EXPOSED_TOOLS: tuple[str, ...] = tuple(spec.name for spec in _exposed_specs())
MCP_TOOL_NAMES: tuple[str, ...] = (*MCP_EXPOSED_TOOLS, MANIFEST_TOOL)


class _RawArguments(ArgModelBase):
    """MCP 传输层参数壳：原样接收 JSON 对象，交给 execute_tool 的 ARGS_MODELS 校验。

    ``Tool.parameters`` 仍由 Pydantic schema 导出（对外 inputSchema 与模型侧一致）；
    这里不声明字段，是为了不在 MCP 层维护第二套参数定义与第二套校验/错误语义。
    """

    model_config = ConfigDict(extra="allow")

    def model_dump_one_level(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


_RAW_ARG_METADATA = FuncMetadata(arg_model=_RawArguments)


def _description_for(name: str) -> str:
    return DESCRIPTIONS[name]


def _parameters_for(name: str) -> dict[str, Any]:
    """与模型侧 OpenAI tools 使用同一导出函数，字段名/必填/默认值天然一致。"""
    return openai_tools([name])[0]["function"]["parameters"]


def _make_business_tool(name: str) -> Tool:
    def call(**arguments: Any) -> dict[str, Any]:
        # 每次调用都限定本轮工具面为当前工具本身；写工具永远不会进入 allowed_tools。
        return execute_tool(
            name,
            arguments,
            context=ToolContext(allowed_tools=(name,)),
        )

    call.__name__ = f"mcp_{name}"
    call.__qualname__ = call.__name__
    return Tool(
        fn=call,
        name=name,
        description=_description_for(name),
        parameters=_parameters_for(name),
        fn_metadata=_RAW_ARG_METADATA,
        is_async=False,
    )


def _manifest_payload() -> dict[str, Any]:
    """真实反映 A/B 分层、mcp_exposed 标志与 MCP list_tools 的完整工具名。"""
    view = registry_manifest()
    return {
        "mcp": {
            "derived_from": "A_TOOLS[].mcp_exposed",
            "exposed": list(MCP_EXPOSED_TOOLS),
            "list_tools": list(MCP_TOOL_NAMES),
            "manifest_tool": MANIFEST_TOOL,
            "count": len(MCP_EXPOSED_TOOLS),
            "rule": BOUNDARY_RULE,
        },
        "a": view["a_tools"],
        "b": view["b_tools"],
        "counts": view["counts"],
        "internal_capabilities": view["internal_capabilities"],
        "rule": view["rule"],
    }


def _manifest_tool() -> dict[str, Any]:
    """只读元数据：A/B 分层 + 真实 mcp_exposed 白名单 + MCP 实际 list_tools。"""
    return _manifest_payload()


_MANIFEST_TOOL = Tool.from_function(
    _manifest_tool,
    name=MANIFEST_TOOL,
    description=MANIFEST_DESCRIPTION,
)


def build_server() -> MCPServer:
    """构造 MCP Server；stdio 与 Streamable HTTP 共用同一工具注册。"""
    tools = [*(_make_business_tool(name) for name in MCP_EXPOSED_TOOLS), _MANIFEST_TOOL]
    return MCPServer(
        name="sentinel-ops",
        version="0.1.0",
        instructions=(
            "SentinelOps 无状态只读分析 MCP 工具面。"
            "仅暴露 A 类注册表中 mcp_exposed=True 的只读分析工具；"
            "写操作/人工审批、租户与角色依赖工具不可用，写动作必须走人工批准 API。"
            "可用 list_tool_manifest 核对 A/B 分层与真实 MCP 白名单。"
        ),
        tools=tools,
    )


server = build_server()
