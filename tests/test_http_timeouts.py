"""HTTP transport timeout handling and per-tool fail-fast limits (WOR-2232)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import respx

from mcp_router.transports.http import HttpTransport

HTTP_URL = "http://mock.example/mcp"


def _jsonrpc_result(req_id: int, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def test_http_transport_timeout_config() -> None:
    default = HttpTransport({"url": HTTP_URL})
    assert default.timeout == 120.0
    assert default.tool_timeouts == {}

    configured = HttpTransport(
        {"url": HTTP_URL, "timeout": 300, "tool_timeouts": {"recall": 45, "reflect": 90}}
    )
    assert configured.timeout == 300.0
    assert configured.tool_timeouts == {"recall": 45.0, "reflect": 90.0}
    assert configured._timeout_for({"method": "tools/call", "params": {"name": "recall"}}) == 45.0
    assert configured._timeout_for({"method": "tools/call", "params": {"name": "retain"}}) == 300.0
    assert configured._timeout_for({"method": "tools/list", "params": {}}) == 300.0


@respx.mock
async def test_http_transport_timeout_raises_explicit_tool_error_without_retry() -> None:
    state = {"inits": 0, "calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            state["inits"] += 1
            return httpx.Response(
                200,
                json=_jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "serverInfo": {"name": "mock-http"},
                    },
                ),
                headers={"MCP-Session-Id": "sess-1"},
            )
        if method == "notifications/initialized":
            return httpx.Response(200, json={})
        if method == "tools/call":
            state["calls"] += 1
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(400, json={"error": "unknown method"})

    respx.post(HTTP_URL).mock(side_effect=handler)
    transport = HttpTransport({"url": HTTP_URL, "timeout": 300, "tool_timeouts": {"recall": 2}})
    await transport.connect()
    try:
        try:
            await transport.send_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "recall", "arguments": {}},
                }
            )
        except RuntimeError as exc:
            assert "Downstream MCP timeout after 2s for tool 'recall'" in str(exc)
        else:
            raise AssertionError("expected timeout RuntimeError")
        # Timeout is a fail-fast result, not a stale-session reconnect candidate.
        assert state == {"inits": 1, "calls": 1}
    finally:
        await transport.close()
