"""MCP tool registry for issuesmith, served over stdio by ghdag.mcp.McpServer."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
from importlib.metadata import PackageNotFoundError, version
from typing import IO, Any

from ghdag.mcp import McpServer

from issuesmith.errors import IssuesmithError
from issuesmith.operations import mcp_operations
from issuesmith.schemas import SCHEMA_NAMES

try:
    _PKG_VERSION = version("issuesmith")
except PackageNotFoundError:
    _PKG_VERSION = "unknown"

__all__ = [
    "serve",
]

SUPPORTED_PROTOCOL_VERSION = "2025-06-18"

_INSTRUCTIONS = """\
issuesmith exposes MCP tools that return the same JSON as the matching CLI command.

Every tool description starts with "Read-only: " or "Changes state: ". A tool that changes
state acts on the real queue and forge, like the CLI. issuesmith_andon_answer accepts only
an action an agent may take; a person answers the others with `issuesmith andon answer`.
Enqueue is always as automation and never forced; resume takes a step or a phase and never
forces or rebuilds. Steps that run inside the line, timers, one-off migrations and engine
switches have no tool; use the CLI. Three skills say how to use issuesmith: file-issue
(draft and enqueue an Issue), operate-line (read state and choose the next action) and
report-line (read state and report what needs a person). They ship inside the installed
package at issuesmith/skills/<name>/SKILL.md, and in a source checkout at
src/issuesmith/skills/<name>/SKILL.md.
"""

_ARG_SCHEMAS: dict[str, dict[str, Any]] = {
    "name": {
        "type": "string",
        "enum": list(SCHEMA_NAMES),
        "description": "Schema name; default issuesmith-config.",
    },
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
    "parent": {"type": "integer", "description": "Parent issue number of a milestone chain."},
    "phase": {"type": "string", "description": "Configured phase name (for example design, split, develop)."},
    "source": {"type": "string", "description": "Where the request comes from."},
    "priority": {"type": "string", "description": "One of high, normal, low."},
    "requested_by": {"type": "string", "description": "Who asked for the request."},
    "request_id": {"type": "string", "description": "Queue request id."},
    "reason": {"type": "string", "description": "Why; must not be empty."},
    "kind": {"type": "string", "description": "Block kind to remove."},
    "scope": {"type": "string", "description": "Block scope to remove."},
    "andon_id": {"type": "string", "description": "Id of an open andon."},
    "action": {"type": "string", "description": "Action an agent may take on the andon."},
    "apply": {"type": "boolean", "description": "Also run the planned diagnoses (default false)."},
    "fix": {"type": "boolean", "description": "Also repair the divergences (default false)."},
    "from_step": {"type": "string", "description": "Step to resume from; give this or phase."},
}

# Required string arguments whose empty value is a tool error, not invalid params.
_EMPTY_IS_TOOL_ERROR = frozenset({"reason"})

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
                "annotations": {"readOnlyHint": not op.mcp_changes_state},
            }
        )
    return tools


def _resolve_handler(handler: str):
    module_name, _, attr = handler.partition(":")
    return getattr(importlib.import_module(module_name), attr)


def queue_status_payload() -> dict[str, Any]:
    from issuesmith.queue import status_payload

    return status_payload()


def queue_enqueue_tool(
    *, issue: int, phase: str, source: str, priority: str, requested_by: str
) -> dict[str, Any]:
    from issuesmith.config import get_config
    from issuesmith.queue import enqueue_payload

    phases = [p.name for p in get_config().phases]
    if phase not in phases:
        raise IssuesmithError(
            f"unknown phase: {phase}",
            code="INVALID_VALUE",
            hint=f"phase must be one of: {', '.join(phases)}",
        )
    if priority not in _PRIORITIES:
        raise IssuesmithError(
            f"unknown priority: {priority}",
            code="INVALID_VALUE",
            hint=f"priority must be one of: {', '.join(_PRIORITIES)}",
        )
    return enqueue_payload(
        issue=issue,
        phase=phase,
        source=source,
        actor_kind="automation",
        priority=priority,
        requested_by=requested_by,
    )


_PRIORITIES = ("high", "normal", "low")


def queue_dequeue_tool(*, request_id: str, reason: str) -> dict[str, Any]:
    from issuesmith.queue import dequeue_payload

    if not reason.strip():
        raise IssuesmithError(
            "reason must not be empty",
            code="INVALID_VALUE",
            hint="say why the request is removed",
        )
    return dequeue_payload(request_id=request_id, reason=reason)


def queue_unblock_tool(*, kind: str | None = None, scope: str | None = None) -> dict[str, Any]:
    from issuesmith.queue import unblock_payload

    if not kind and not scope:
        raise IssuesmithError(
            "kind or scope is required",
            code="MISSING_ARGUMENT",
            hint="pass kind, scope or both; no block was removed",
        )
    return unblock_payload(kind=kind or None, scope=scope or None)


def andon_answer_tool(*, andon_id: str, action: str) -> dict[str, Any]:
    from issuesmith.cli import andon_answer_payload, andon_list_payload

    record = next((r for r in andon_list_payload() if r.get("id") == andon_id), None)
    if record is None:
        raise IssuesmithError(
            f"Andon not found: {andon_id}",
            code="NOT_FOUND",
            hint="run `issuesmith andon list` to see the open andon ids",
        )
    if record.get("issue") == 0:
        return andon_answer_payload(andon_id, action, by="agent", via="mcp")
    actions = [a for a in record.get("actions") or [] if isinstance(a, dict)]
    allowed = [str(a.get("action")) for a in actions if a.get("agent_may_answer") is True]
    if action not in allowed:
        if allowed:
            hint = f"actions an agent may take: {', '.join(allowed)}"
        else:
            hint = (
                "no action of this andon may be answered by an agent; "
                "a person answers with `issuesmith andon answer`"
            )
        raise IssuesmithError(
            f"action {action!r} may not be answered by an agent for {andon_id}",
            code="INVALID_VALUE",
            hint=hint,
        )
    return andon_answer_payload(andon_id, action, by="agent", via="mcp")


def resume_tool(
    *, issue: int, from_step: str | None = None, phase: str | None = None
) -> dict[str, Any]:
    from issuesmith.resume import resume_payload

    if bool(from_step) == bool(phase):
        raise IssuesmithError(
            "give exactly one of from_step and phase",
            code="MISSING_ARGUMENT",
            hint="pass from_step to resume from a step, or phase to resume a phase",
        )
    return resume_payload(issue, from_step=from_step or None, phase=phase or None)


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
    with _stdout_guard():
        return handler(**kwargs), False


@contextlib.contextmanager
def _stdout_guard():
    """Keep everything a tool prints, in this process or a child, off file descriptor 1.

    The JSON-RPC replies share stdout; one stray line would corrupt the stream.
    """
    saved: int | None = None
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        saved = os.dup(1)
        os.dup2(2, 1)
    except (OSError, ValueError):
        saved = None
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        if saved is not None:
            try:
                sys.stderr.flush()
            finally:
                os.dup2(saved, 1)
                os.close(saved)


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
    if arg in _EMPTY_IS_TOOL_ERROR:
        return True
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
    known = {*op.mcp_required_args, *op.mcp_optional_args}
    for arg in arguments:
        if arg not in known:
            return _invalid_params(message["id"], f"Invalid params: unknown argument {arg}")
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
