"""Replies of the ghdag-backed MCP server."""

from __future__ import annotations

import io
import json
from typing import Any

import ghdag.mcp
import pytest

import issuesmith.mcp as mcp
from issuesmith.errors import IssuesmithError


def _run(*messages: Any, raw: str | None = None) -> list[dict[str, Any]]:
    text = raw if raw is not None else "".join(json.dumps(m) + "\n" for m in messages)
    out = io.StringIO()
    mcp.serve(io.StringIO(text), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _tool_name() -> str:
    return sorted(mcp._USER_TOOL_NAMES)[0]


def _call(monkeypatch: pytest.MonkeyPatch, stub: Any) -> dict[str, Any]:
    op = mcp._operation_for_tool(_tool_name())
    assert op is not None
    monkeypatch.setattr(mcp, "_resolve_handler", lambda _h: stub)
    args = {a: "x" for a in op.mcp_required_args}
    (reply,) = _run(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": op.mcp_tool, "arguments": args},
        }
    )
    return reply


def test_initialize() -> None:
    (reply,) = _run({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    result = reply["result"]
    assert result["serverInfo"] == {"name": "issuesmith", "version": mcp._PKG_VERSION}
    assert result["instructions"] == mcp._INSTRUCTIONS
    assert result["protocolVersion"] == "2025-06-18"


def test_ping_parse_error_unknown_method_notification() -> None:
    (reply,) = _run({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert reply["result"] == {}
    (reply,) = _run(raw="{nope\n")
    assert reply["error"]["code"] == -32700
    (reply,) = _run({"jsonrpc": "2.0", "id": 1, "method": "nope"})
    assert reply["error"]["code"] == -32601
    assert _run({"jsonrpc": "2.0", "method": "ping"}) == []


def test_unknown_tool() -> None:
    (reply,) = _run(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "nope"}}
    )
    assert reply["error"] == {"code": -32602, "message": "Unknown tool: nope"}


def test_success(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = _call(monkeypatch, lambda **_k: {"ok": 1})
    assert reply["result"] == {
        "content": [{"type": "text", "text": '{"ok": 1}'}],
        "isError": False,
    }
    assert "structuredContent" not in reply["result"]


def test_issuesmith_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def stub(**_k: Any) -> Any:
        raise IssuesmithError("bad", code="INVALID_VALUE", hint="h")

    result = _call(monkeypatch, stub)["result"]
    assert result["isError"] is True
    assert "structuredContent" not in result
    assert json.loads(result["content"][0]["text"]) == {
        "error": {"code": "INVALID_VALUE", "message": "bad", "hint": "h"}
    }


def test_other_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def stub(**_k: Any) -> Any:
        raise RuntimeError("boom")

    result = _call(monkeypatch, stub)["result"]
    assert result["isError"] is True
    assert "structuredContent" not in result
    assert json.loads(result["content"][0]["text"])["error"] == {
        "code": "TOOL_FAILED",
        "message": "RuntimeError: boom",
        "hint": None,
    }


def test_structure() -> None:
    for name in ("_handle_message", "_jsonrpc_result", "JSONRPC_VERSION"):
        assert not hasattr(mcp, name)
    assert issubclass(mcp._IssuesmithMcpServer, ghdag.mcp.McpServer)
