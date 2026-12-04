"""Router MCP tool surface contract (WOR-2028: truncation override + artifact read)."""

from __future__ import annotations

import asyncio

from mcp.server.fastmcp import FastMCP

from mcp_router.http_mcp_tools import register_mcp_tools

EXPECTED_TOOLS = {
    "get_router_status",
    "search_servers",
    "search_tools",
    "get_tool_schema",
    "call_server_tool",
    "read_call_artifact",
    "list_call_artifacts",
    "feedback",
    "review",
}


def _tools() -> dict[str, dict]:
    mcp = FastMCP("test")
    register_mcp_tools(mcp)
    listed = asyncio.run(mcp.list_tools())
    return {tool.name: tool.inputSchema or {} for tool in listed}


def test_router_tool_surface() -> None:
    tools = _tools()
    assert set(tools) == EXPECTED_TOOLS


def test_call_server_tool_exposes_guard_overrides() -> None:
    schema = _tools()["call_server_tool"]
    props = schema.get("properties", {})
    assert {"server_name", "tool_name", "arguments"} <= set(props)
    assert "max_bytes" in props
    assert "max_lines" in props
    assert "full_output" in props
    assert schema.get("required") == ["server_name", "tool_name"]


def test_read_call_artifact_schema() -> None:
    schema = _tools()["read_call_artifact"]
    props = schema.get("properties", {})
    assert {"artifact_id", "offset", "max_lines", "max_bytes", "grep"} == set(props)
    assert schema.get("required") == ["artifact_id"]
