"""MCP JSON-RPC 2.0 server over newline-delimited stdio."""

from __future__ import annotations

import json
from importlib.metadata import PackageNotFoundError, version
from typing import IO, Any

from issuesmith.errors import IssuesmithError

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

_USER_TOOL_NAMES = frozenset(
    {
        "issuesmith_andon_list",
        "issuesmith_queue_status",
        "issuesmith_lanes_check",
        "issuesmith_metrics_rework",
        "issuesmith_metrics_leadtime",
        "issuesmith_preexisting_failures",
    }
)


def _tool_definitions() -> list[dict[str, Any]]:
    empty_schema = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    since_schema = {
        "type": "object",
        "properties": {
            "since": {
                "type": "string",
                "description": "Inclusive start date (YYYY-MM-DD).",
            },
        },
        "required": ["since"],
        "additionalProperties": False,
    }
    schemas = {
        "issuesmith_andon_list": empty_schema,
        "issuesmith_queue_status": empty_schema,
        "issuesmith_lanes_check": empty_schema,
        "issuesmith_metrics_rework": since_schema,
        "issuesmith_metrics_leadtime": since_schema,
        "issuesmith_preexisting_failures": empty_schema,
    }
    descriptions = {
        "issuesmith_andon_list": "Open unanswered andons (same JSON as andon list --json).",
        "issuesmith_queue_status": "Queue state (same JSON as queue status --json).",
        "issuesmith_lanes_check": "Lane check without --apply or --out (lanes check --json).",
        "issuesmith_metrics_rework": "Rework metrics for a period (metrics rework --since … --json).",
        "issuesmith_metrics_leadtime": "Lead-time metrics for a period (metrics leadtime --since … --json).",
        "issuesmith_preexisting_failures": "Tests failing on the base branch (read-only JSONL records).",
    }
    tools: list[dict[str, Any]] = []
    for name in sorted(_USER_TOOL_NAMES):
        tools.append(
            {
                "name": name,
                "description": descriptions[name],
                "inputSchema": schemas[name],
                "annotations": {"readOnlyHint": True},
            }
        )
    return tools


def _invoke_tool(name: str, arguments: dict[str, Any]) -> tuple[Any, bool]:
    if name == "issuesmith_andon_list":
        from issuesmith.cli import andon_list_payload

        return andon_list_payload(), False

    if name == "issuesmith_queue_status":
        from issuesmith.queue import status_payload

        return status_payload(), False

    if name == "issuesmith_lanes_check":
        from issuesmith.cli import lanes_check_payload

        return lanes_check_payload(), False

    if name == "issuesmith_metrics_rework":
        from issuesmith.metrics_rework import payload as rework_payload

        return rework_payload(arguments["since"]), False

    if name == "issuesmith_metrics_leadtime":
        from issuesmith.metrics_leadtime import payload as leadtime_payload

        return leadtime_payload(arguments["since"]), False

    if name == "issuesmith_preexisting_failures":
        from issuesmith.config import get_config
        from issuesmith.preexisting_failures import read_records, record_path

        return read_records(record_path(get_config())), False

    raise IssuesmithError(f"unknown tool: {name}", code="INVALID_VALUE")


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

    if name in {"issuesmith_metrics_rework", "issuesmith_metrics_leadtime"}:
        since = arguments.get("since")
        if not isinstance(since, str) or not since:
            return _jsonrpc_error(msg_id, -32602, "Invalid params: since is required")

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
