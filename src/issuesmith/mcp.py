"""MCP tool registry for issuesmith, served over stdio by ghdag.mcp.McpServer."""

from __future__ import annotations

import importlib
import json
from importlib.metadata import PackageNotFoundError, version
from typing import IO, Any

from ghdag.mcp import McpServer

from issuesmith.errors import IssuesmithError
from issuesmith.operations import mcp_operations

try:
    _PKG_VERSION = version("issuesmith")
except PackageNotFoundError:
    _PKG_VERSION = "unknown"

__all__: list[str] = []

SUPPORTED_PROTOCOL_VERSION = "2025-06-18"

_INSTRUCTIONS = """\
issuesmith exposes read-only MCP tools that return the same JSON as CLI --json output.

Use the CLI for any state change (andon answer, enqueue, dispatch). For what to read and
how to report, follow skills/report-line in this repository.
"""

_ARG_SCHEMAS: dict[str, dict[str, Any]] = {
    "since": {
        "type": "string",
        "description": "Inclusive start date (YYYY-MM-DD).",
    },
}

_USER_TOOL_NAMES = frozenset(op.mcp_tool for op in mcp_operations())


def _input_schema_for(op_required_args: tuple[str, ...]) -> dict[str, Any]:
    if not op_required_args:
        return {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }
    return {
        "type": "object",
        "properties": {arg: _ARG_SCHEMAS[arg] for arg in op_required_args},
        "required": list(op_required_args),
        "additionalProperties": False,
    }


def _tool_definitions() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for op in mcp_operations():
        tools.append(
            {
                "name": op.mcp_tool,
                "description": op.mcp_description,
                "inputSchema": _input_schema_for(op.mcp_required_args),
                "annotations": {"readOnlyHint": True},
            }
        )
    return tools


def _resolve_handler(handler: str):
    module_name, _, attr = handler.partition(":")
    return getattr(importlib.import_module(module_name), attr)


def queue_status_payload() -> dict[str, Any]:
    from issuesmith.queue import status_payload

    return status_payload()


def _operation_for_tool(name: str):
    for op in mcp_operations():
        if op.mcp_tool == name:
            return op
    return None


def _invoke_tool(name: str, arguments: dict[str, Any]) -> tuple[Any, bool]:
    op = _operation_for_tool(name)
    if op is None:
        raise IssuesmithError(f"unknown tool: {name}", code="INVALID_VALUE")
    handler = _resolve_handler(op.mcp_handler)
    kwargs = {arg: arguments[arg] for arg in op.mcp_required_args}
    return handler(**kwargs), False


def _error_payload(err: IssuesmithError) -> dict[str, Any]:
    return {
        "error": {
            "code": err.code,
            "message": err.message,
            "hint": err.hint,
        }
    }


class _ToolRegistry:
    """Tool registry consumed by ghdag.mcp.McpServer."""

    def list_tools(self) -> list[dict[str, Any]]:
        return _tool_definitions()

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> Any:
        if name not in _USER_TOOL_NAMES:
            raise KeyError(name)
        return _invoke_tool(name, arguments or {})[0]


def _missing_argument_error(message: Any) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return None
    if message.get("jsonrpc") != "2.0" or message.get("method") != "tools/call":
        return None
    if "id" not in message:
        return None
    params = message.get("params")
    if not isinstance(params, dict):
        return None
    name = params.get("name")
    if not isinstance(name, str) or name not in _USER_TOOL_NAMES:
        return None
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return None
    op = _operation_for_tool(name)
    if op is None:
        return None
    for arg in op.mcp_required_args:
        value = arguments.get(arg)
        if not isinstance(value, str) or not value:
            return {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32602, "message": f"Invalid params: {arg} is required"},
            }
    return None


class _IssuesmithMcpServer(McpServer):
    """McpServer with issuesmith's required-argument check and reply shape."""

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        early = _missing_argument_error(message)
        if early is not None:
            return early
        response = super().handle(message)
        if (
            isinstance(message, dict)
            and message.get("method") == "tools/call"
            and response is not None
        ):
            result = response.get("result")
            if isinstance(result, dict) and "structuredContent" in result:
                structured = result.pop("structuredContent")
                if result.get("isError"):
                    payload = {
                        "error": {
                            "code": structured["code"],
                            "message": structured["message"],
                            "hint": structured.get("hint"),
                        }
                    }
                    result["content"][0]["text"] = json.dumps(payload, ensure_ascii=False)
        return response


def serve(stdin: IO[str], stdout: IO[str]) -> None:
    """Read newline-delimited JSON-RPC requests until EOF."""
    _IssuesmithMcpServer(
        _ToolRegistry(),
        name="issuesmith",
        version=_PKG_VERSION,
        instructions=_INSTRUCTIONS,
    ).serve(stdin, stdout)
