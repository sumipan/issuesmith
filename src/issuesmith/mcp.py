"""MCP JSON-RPC 2.0 server over newline-delimited stdio."""

from __future__ import annotations

import importlib
import json
from importlib.metadata import PackageNotFoundError, version
from typing import IO, Any

from issuesmith.errors import IssuesmithError
from issuesmith.operations import mcp_operations

try:
    _PKG_VERSION = version("issuesmith")
except PackageNotFoundError:
    _PKG_VERSION = "unknown"

__all__: list[str] = []

JSONRPC_VERSION = "2.0"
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


def _jsonrpc_result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "result": result}


def _jsonrpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": msg_id,
        "error": {"code": code, "message": message},
    }


def _handle_tools_call(msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str) or not name:
        return _jsonrpc_error(msg_id, -32602, "Invalid params: name is required")

    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _jsonrpc_error(msg_id, -32602, "Invalid params: arguments must be an object")

    if name not in _USER_TOOL_NAMES:
        return _jsonrpc_error(msg_id, -32602, f"Unknown tool: {name}")

    op = _operation_for_tool(name)
    if op is not None:
        for arg in op.mcp_required_args:
            value = arguments.get(arg)
            if not isinstance(value, str) or not value:
                return _jsonrpc_error(msg_id, -32602, f"Invalid params: {arg} is required")

    try:
        structured, is_error = _invoke_tool(name, arguments)
    except IssuesmithError as exc:
        payload = json.dumps(_error_payload(exc), ensure_ascii=False)
        return _jsonrpc_result(
            msg_id,
            {
                "content": [{"type": "text", "text": payload}],
                "isError": True,
            },
        )
    except Exception as exc:
        return _jsonrpc_error(msg_id, -32603, str(exc))

    payload = json.dumps(structured, ensure_ascii=False)
    return _jsonrpc_result(
        msg_id,
        {
            "content": [{"type": "text", "text": payload}],
            "isError": is_error,
        },
    )


def _handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    if message.get("jsonrpc") != JSONRPC_VERSION:
        return _jsonrpc_error(message.get("id"), -32600, "Invalid Request")

    method = message.get("method")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error(message.get("id"), -32600, "Invalid Request")

    msg_id = message.get("id")
    is_notification = "id" not in message

    if method == "notifications/initialized":
        return None

    if is_notification:
        return None

    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _jsonrpc_error(msg_id, -32600, "Invalid Request")

    if method == "initialize":
        return _jsonrpc_result(
            msg_id,
            {
                "protocolVersion": SUPPORTED_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "issuesmith", "version": _PKG_VERSION},
                "instructions": _INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _jsonrpc_result(msg_id, {})
    if method == "tools/list":
        return _jsonrpc_result(msg_id, {"tools": _tool_definitions()})
    if method == "tools/call":
        return _handle_tools_call(msg_id, params)
    return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}")


def serve(stdin: IO[str], stdout: IO[str]) -> None:
    """Read newline-delimited JSON-RPC requests until EOF."""
    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg_id: Any = None
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            stdout.write(
                json.dumps(_jsonrpc_error(None, -32700, "Parse error"), ensure_ascii=False)
                + "\n"
            )
            stdout.flush()
            continue

        if isinstance(message, dict):
            msg_id = message.get("id")

        try:
            response = (
                _handle_message(message)
                if isinstance(message, dict)
                else _jsonrpc_error(msg_id, -32600, "Invalid Request")
            )
        except Exception as exc:
            response = _jsonrpc_error(msg_id, -32603, str(exc))

        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()
