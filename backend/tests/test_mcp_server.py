"""MCP 只读工具面收口测试。

覆盖：
- 白名单由 ``A_TOOLS[].mcp_exposed`` 派生，写/审批/租户上下文工具不出现；
- inputSchema 与 ``ARGS_MODELS``（以及模型侧 ``openai_tools``）同源，description 取 ``DESCRIPTIONS``；
- 每次调用统一走 ``execute_tool`` 且 ``ToolContext.allowed_tools=(name,)``；
- 非法参数被 Pydantic 拒绝为结构化错误，未知/写工具调用在协议层被拒绝；
- 真实 MCP 客户端（stdio 与 Streamable HTTP 的 ``ClientSession``）完成 initialize/list_tools/call_tool；
- HTTP ``/mcp`` 挂载与未登录 401 契约不变，project_one 下 ``run_sql_readonly`` 仍按预期拒绝。
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from app.harness import mcp_tools
from app.harness.mcp_tools import (
    MANIFEST_TOOL,
    MCP_EXPOSED_TOOLS,
    MCP_TOOL_NAMES,
    build_server,
)
from app.tools.executor import ToolContext
from app.tools.registry import A_TOOLS, B_TOOLS, tool_spec
from app.tools.schema import ARGS_MODELS, DESCRIPTIONS, openai_tools

BACKEND_DIR = Path(__file__).resolve().parents[1]

EXPECTED_MCP_TOOLS = {
    "query_metric",
    "drill_dimension",
    "compare_period",
    "list_dimensions",
    "get_metric_definition",
    "fetch_evidence_doc",
    "search_knowledge",
    "search_experience",
    "run_sql_readonly",
}
# 既包含仍留在 registry 的 A 类，也包含已从 MCP 移除的旧旁路工具和 B 类写动作。
FORBIDDEN_MCP_TOOLS = {
    "create_ticket_draft",
    "get_ticket_status",
    "search_policy_chunks",
    "search_contract_clauses",
    "calculate_contract_compensation",
    "query_database",
    "submit_ticket",
    "record_outcome",
    "approve_plan",
    "route_task",
    "retrieve_corpus",
    "attribute_anomaly",
    "replay_trace",
    "list_skills",
    "detect_injection",
}


def _payload(result: Any) -> dict:
    """CallToolResult -> dict；优先 structuredContent，退回解析文本 JSON。"""
    if getattr(result, "structured_content", None):
        return result.structured_content
    return json.loads(result.content[0].text)


def _stdio_server_params():
    from mcp.client.stdio import StdioServerParameters

    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.harness.mcp_stdio"],
        cwd=str(BACKEND_DIR),
        env={
            "PYTHONPATH": str(BACKEND_DIR),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        },
    )


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _http_client_roundtrip(base_url: str) -> None:
    """真实 Streamable HTTP 客户端链路（SDK 客户端对本地 uvicorn 的 /mcp）。"""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with (
        streamable_http_client(f"{base_url}/mcp") as (read, write),
        ClientSession(read, write) as session,
    ):
        init = await asyncio.wait_for(session.initialize(), timeout=30)
        assert init.server_info.name == "sentinel-ops"

        listed = await asyncio.wait_for(session.list_tools(), timeout=20)
        names = [tool.name for tool in listed.tools]
        assert names == list(MCP_TOOL_NAMES)
        assert not (set(names) & FORBIDDEN_MCP_TOOLS)

        called = await asyncio.wait_for(session.call_tool("list_dimensions", {}), timeout=20)
        assert called.is_error is False
        payload = _payload(called)
        assert payload["ok"] is True and payload["dimensions"]

        invalid = await asyncio.wait_for(
            session.call_tool("query_metric", {"limit": 999}), timeout=20
        )
        invalid_payload = _payload(invalid)
        assert invalid_payload["ok"] is False
        assert "参数校验失败" in invalid_payload["reason"]

        write_call = await asyncio.wait_for(
            session.call_tool("create_ticket_draft", {"case_id": "x"}), timeout=20
        )
        assert write_call.is_error is True
        assert "Unknown tool" in write_call.content[0].text


def test_mcp_exposed_flags_are_readonly_analysis_subset():
    exposed = {spec.name for spec in A_TOOLS if spec.mcp_exposed}
    assert exposed == EXPECTED_MCP_TOOLS
    assert exposed == set(MCP_EXPOSED_TOOLS)
    assert set(MCP_TOOL_NAMES) == EXPECTED_MCP_TOOLS | {MANIFEST_TOOL}

    # 写动作、人工审批与可信上下文依赖工具仍在 A 类，但明确不进无状态 MCP 面。
    for name in (
        "create_ticket_draft",
        "get_ticket_status",
        "search_policy_chunks",
        "search_contract_clauses",
        "calculate_contract_compensation",
        "query_database",
    ):
        spec = tool_spec(name)
        assert spec is not None and spec.layer == "A"
        assert spec.mcp_exposed is False
    # B 类写工具永远不可触达。
    assert {spec.name for spec in B_TOOLS} == {"submit_ticket", "record_outcome"}
    assert all(spec.mcp_exposed is False for spec in B_TOOLS)
    # 旧旁路与审批名已不在 registry，更不可能出现在 MCP 工具面。
    registry_names = {spec.name for spec in (*A_TOOLS, *B_TOOLS)}
    assert not (
        registry_names
        & {
            "approve_plan",
            "route_task",
            "retrieve_corpus",
            "attribute_anomaly",
            "replay_trace",
            "list_skills",
            "detect_injection",
        }
    )


@pytest.mark.asyncio
async def test_list_tools_matches_registry_whitelist_and_hides_write_tools():
    tools = await build_server().list_tools()
    names = [tool.name for tool in tools]
    assert names == list(MCP_TOOL_NAMES)
    assert set(names) == EXPECTED_MCP_TOOLS | {MANIFEST_TOOL}
    assert len(names) == len(set(names)) == 10
    assert not (set(names) & FORBIDDEN_MCP_TOOLS)


@pytest.mark.asyncio
async def test_tool_schema_and_description_match_model_contract():
    tools = {tool.name: tool for tool in await build_server().list_tools()}
    assert set(EXPECTED_MCP_TOOLS) <= set(tools)

    for name in MCP_EXPOSED_TOOLS:
        tool = tools[name]
        model_schema = ARGS_MODELS[name].model_json_schema()
        # 与模型侧 OpenAI tools 共用同一导出函数，字段提示也一致。
        assert tool.input_schema == openai_tools([name])[0]["function"]["parameters"]
        assert tool.description == DESCRIPTIONS[name]
        assert list(tool.input_schema["properties"]) == list(model_schema["properties"])
        assert set(tool.input_schema.get("required", [])) == set(model_schema.get("required", []))
        assert set(tool.input_schema.get("required", [])) == {
            field
            for field, info in ARGS_MODELS[name].model_fields.items()
            if info.is_required()
        }
        for field, prop in tool.input_schema["properties"].items():
            model_prop = model_schema["properties"][field]
            for key in ("type", "default", "anyOf", "additionalProperties", "minimum",
                        "maximum", "minLength", "maxLength"):
                assert prop.get(key) == model_prop.get(key), (name, field, key)

    # 代表性字段/默认值/必填：query_metric 的完整参数面必须保留。
    query = tools["query_metric"].input_schema
    assert query["required"] == ["metric_id"]
    assert list(query["properties"]) == [
        "metric_id", "group_by", "filters", "start", "end", "limit", "metric_version",
    ]
    assert query["properties"]["limit"]["default"] == 5
    assert query["properties"]["group_by"]["type"] == "array"
    assert query["properties"]["filters"]["type"] == "object"

    # search_experience 的严格额外字段约束也随 Pydantic schema 透传。
    exp = tools["search_experience"].input_schema
    assert exp["properties"]["top_k"]["default"] == 3
    assert exp["additionalProperties"] is False


@pytest.mark.asyncio
async def test_mcp_call_goes_through_execute_tool_with_scoped_tool_context(monkeypatch):
    calls: list[tuple[str, dict, ToolContext | None]] = []
    real_execute = mcp_tools.execute_tool

    def spy(name: str, arguments: dict | str | None, *, context: ToolContext | None = None):
        calls.append((name, arguments, context))  # type: ignore[arg-type]
        return real_execute(name, arguments, context=context)

    monkeypatch.setattr(mcp_tools, "execute_tool", spy)
    server = build_server()
    result = await server.call_tool("list_dimensions", {"metric_id": "ticket_count"})
    assert result.is_error is False
    payload = _payload(result)
    assert payload["ok"] is True and payload["dimensions"]

    assert len(calls) == 1
    name, arguments, context = calls[0]
    assert name == "list_dimensions"
    assert arguments == {"metric_id": "ticket_count"}
    assert isinstance(context, ToolContext)
    assert context.allowed_tools == ("list_dimensions",)
    # 无状态 MCP 不携带任何角色/full 模式/项目一 token 等提权上下文。
    assert context.roles == ()
    assert context.full_mode is False
    assert context.query_db_enabled is False
    assert context.project_one_token is None


@pytest.mark.asyncio
async def test_invalid_arguments_are_rejected_as_structured_tool_errors():
    server = build_server()

    missing = await server.call_tool("query_metric", {"limit": 999})
    assert missing.is_error is False  # 结构化业务错误，不是协议崩溃
    payload = _payload(missing)
    assert payload["ok"] is False
    assert payload["layer"] == "tool"
    assert "参数校验失败" in payload["reason"]
    assert "metric_id" in payload["reason"]
    assert "limit" in payload["reason"]

    wrong_type = await server.call_tool("list_dimensions", {"scope": 123})
    wrong_payload = _payload(wrong_type)
    assert wrong_payload["ok"] is False
    assert "参数校验失败" in wrong_payload["reason"]

    unknown_metric = await server.call_tool("query_metric", {"metric_id": "not_a_metric"})
    unknown_payload = _payload(unknown_metric)
    assert unknown_payload["ok"] is False
    assert "未知指标" in unknown_payload["reason"]

    # 严格模型（extra=forbid）的额外字段由同一份 ARGS_MODELS 拒绝，不会进入经验检索。
    extra = await server.call_tool("search_experience", {"query": "工单激增", "card_id": "x"})
    extra_payload = _payload(extra)
    assert extra_payload["ok"] is False
    assert "参数校验失败" in extra_payload["reason"]


@pytest.mark.asyncio
async def test_manifest_reflects_real_mcp_surface_and_a_b_layering():
    server = build_server()
    listed = [tool.name for tool in await server.list_tools()]
    result = await server.call_tool(MANIFEST_TOOL, {})
    assert result.is_error is False
    payload = _payload(result)

    assert payload["mcp"]["list_tools"] == listed
    assert payload["mcp"]["exposed"] == list(MCP_EXPOSED_TOOLS)
    assert payload["mcp"]["exposed"] == [x["name"] for x in payload["a"] if x["mcp_exposed"]]
    assert payload["mcp"]["manifest_tool"] == MANIFEST_TOOL
    assert payload["counts"]["a"] == len(A_TOOLS)
    assert payload["counts"]["b"] == len(B_TOOLS)
    assert "只读" in payload["mcp"]["rule"]

    flags = {x["name"]: x["mcp_exposed"] for x in payload["a"]}
    assert {name for name, flag in flags.items() if flag} == EXPECTED_MCP_TOOLS
    assert all(x["mcp_exposed"] is False for x in payload["b"])
    assert {x["name"] for x in payload["b"]} == {"submit_ticket", "record_outcome"}
    assert payload["rule"]


@pytest.mark.asyncio
async def test_run_sql_readonly_still_rejects_in_project_one_mode(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_source", "project_one")
    result = await build_server().call_tool(
        "run_sql_readonly",
        {"sql": "SELECT * FROM agent_metric_daily", "limit": 1},
    )
    payload = _payload(result)
    assert payload["ok"] is False
    assert "full 模式" in payload["reason"]


@pytest.mark.asyncio
async def test_search_experience_via_mcp_returns_empty_without_active_cards(monkeypatch):
    """无 active 经验卡（或无经验库）时返回空列表，不报错；用默认 ToolContext 走 MCP。"""
    from app.experience import service

    monkeypatch.setattr(
        service,
        "search_active_cards",
        lambda **_kwargs: {"items": [], "is_evidence": False, "disabled": False},
    )
    result = await build_server().call_tool("search_experience", {"query": "华南工单激增"})
    assert result.is_error is False
    payload = _payload(result)
    assert payload["ok"] is True
    assert payload["items"] == []
    assert payload["count"] == 0
    assert payload["is_evidence"] is False


def test_http_mcp_mount_keeps_auth_middleware(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app
    from app.security import sessions

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(sessions, "DB_PATH", tmp_path / "auth_sessions.sqlite")
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/mcp" in paths

    with TestClient(app) as client:
        response = client.post("/mcp", json={})
        assert response.status_code == 401
        assert response.json()["error"]["reason"] == "AUTH_REQUIRED"


@pytest.mark.asyncio
async def test_real_stdio_client_roundtrip():
    """真实协议链路：SDK stdio client 启动 python -m app.harness.mcp_stdio。"""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    async def scenario() -> None:
        async with (
            stdio_client(_stdio_server_params()) as (read, write),
            ClientSession(read, write) as session,
        ):
            init = await asyncio.wait_for(session.initialize(), timeout=60)
            assert init.server_info.name == "sentinel-ops"
            assert "只读" in (init.instructions or "")

            listed = await asyncio.wait_for(session.list_tools(), timeout=30)
            names = [tool.name for tool in listed.tools]
            assert names == list(MCP_TOOL_NAMES)
            assert not (set(names) & FORBIDDEN_MCP_TOOLS)

            query_tool = next(tool for tool in listed.tools if tool.name == "query_metric")
            assert query_tool.input_schema["required"] == ["metric_id"]
            assert query_tool.input_schema["properties"]["limit"]["default"] == 5

            dims_result = await asyncio.wait_for(
                session.call_tool("list_dimensions", {}), timeout=30
            )
            assert dims_result.is_error is False
            dims = _payload(dims_result)
            assert dims["ok"] is True and dims["dimensions"]

            metric_result = await asyncio.wait_for(
                session.call_tool(
                    "query_metric",
                    {"metric_id": "ticket_count", "group_by": ["region"], "limit": 3},
                ),
                timeout=30,
            )
            assert metric_result.is_error is False
            metric = _payload(metric_result)
            assert metric["ok"] is True
            assert metric["metric_id"] == "ticket_count"
            assert metric["slices"]

            missing = await asyncio.wait_for(
                session.call_tool("query_metric", {}), timeout=30
            )
            missing_payload = _payload(missing)
            assert missing_payload["ok"] is False
            assert "参数校验失败" in missing_payload["reason"]

            bad_limit = await asyncio.wait_for(
                session.call_tool(
                    "query_metric", {"metric_id": "ticket_count", "limit": 999}
                ),
                timeout=30,
            )
            bad_limit_payload = _payload(bad_limit)
            assert bad_limit_payload["ok"] is False
            assert "limit" in bad_limit_payload["reason"]

            # 写工具不在 list_tools，直接按名字调用也被协议层拒绝。
            write_result = await asyncio.wait_for(
                session.call_tool("create_ticket_draft", {"case_id": "x"}), timeout=30
            )
            assert write_result.is_error is True
            assert "Unknown tool" in write_result.content[0].text

            manifest_result = await asyncio.wait_for(
                session.call_tool(MANIFEST_TOOL, {}), timeout=30
            )
            manifest = _payload(manifest_result)
            assert manifest["mcp"]["list_tools"] == names

    try:
        await asyncio.wait_for(scenario(), timeout=150)
    except TimeoutError:  # pragma: no cover - 仅在子进程挂起时触发
        pytest.fail("MCP stdio 真实客户端往返超时（150s）")


def test_real_http_streamable_client_roundtrip(monkeypatch):
    """真实 HTTP 链路：本地 uvicorn + SDK ``streamable_http_client`` 走 ``/mcp``。

    在 pytest 进程内起 uvicorn 线程（复用已导入的 app，避免子进程重复导入 30s+）；
    lite + 显式关闭认证只用于验证传输层；认证由外层 auth 中间件负责，未登录 401
    契约由 test_auth.py 与本文件 TestClient 用例分别守住。
    """
    import uvicorn

    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "data_source", "snapshot")

    port = 0
    server = None
    thread = None
    for _ in range(3):
        port = _free_loopback_port()
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="warning", access_log=False
            )
        )
        thread = threading.Thread(target=server.run, name="mcp-http-test", daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        if server.started:
            break
        thread.join(timeout=5)
    else:
        pytest.fail("uvicorn 测试服务未能在本地回环端口启动（3 次尝试）")

    assert thread is not None and server is not None
    try:
        asyncio.run(
            asyncio.wait_for(
                _http_client_roundtrip(f"http://127.0.0.1:{port}"), timeout=60
            )
        )
    except TimeoutError:  # pragma: no cover - 仅在服务挂起时触发
        pytest.fail("MCP HTTP 真实客户端往返超时（60s）")
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive(), "uvicorn 测试线程未能正常退出"
