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

__all__ = [
    "serve",
]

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
    "issue": {"type": "integer", "description": "GitHub issue number."},
    "step_id": {"type": "string", "description": "Step id declared in issuesmith.yaml."},
    "body_file": {"type": "string", "description": "Path to an issue body text file."},
    "diff_lines": {"type": "integer", "description": "Changed lines in the PR diff."},
    "unchecked_ac": {"type": "integer", "description": "Count of unchecked acceptance criteria."},
    "gates_pass": {"type": "boolean", "description": "Whether the gates pass."},
    "comments": {
        "type": "array",
        "description": "Issue comments; each needs a string body.",
        "items": {
            "type": "object",
            "properties": {"body": {"type": "string"}},
            "required": ["body"],
        },
    },
    "body": {"type": "string", "description": "Issue body text."},
    "config": {"type": "string", "description": "Path to an issuesmith config file."},
}

_USER_TOOL_NAMES = frozenset(op.mcp_tool for op in mcp_operations())


def _input_schema_for(
    required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {arg: _ARG_SCHEMAS[arg] for arg in (*required, *optional)},
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    return schema


def _tool_definitions() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for op in mcp_operations():
        tools.append(
            {
                "name": op.mcp_tool,
                "description": op.mcp_description,
                "inputSchema": _input_schema_for(op.mcp_required_args, op.mcp_optional_args),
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
    kwargs.update({arg: arguments[arg] for arg in op.mcp_optional_args if arg in arguments})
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


def _invalid_params(msg_id: Any, text: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": text}}


def _valid_type(schema: dict[str, Any], value: Any) -> bool:
    kind = schema["type"]
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list) and all(
            isinstance(i, dict) and isinstance(i.get("body"), str) for i in value
        )
    return True


def _valid_required(arg: str, value: Any) -> bool:
    if not _valid_type(_ARG_SCHEMAS[arg], value):
        return False
    return not (isinstance(value, str) and not value)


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
        if not _valid_required(arg, arguments.get(arg)):
            return _invalid_params(message["id"], f"Invalid params: {arg} is required")
    for arg in op.mcp_optional_args:
        if arg in arguments and not _valid_type(_ARG_SCHEMAS[arg], arguments[arg]):
            return _invalid_params(
                message["id"], f"Invalid params: {arg} must be {_ARG_SCHEMAS[arg]['type']}"
            )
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
