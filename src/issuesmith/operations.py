"""Operations table: CLI commands and whether each is offered over MCP."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Operation:
    name: str
    command: tuple[str, ...]
    mcp_tool: str | None = None
    reason: str = ""
    mcp_description: str = ""
    mcp_required_args: tuple[str, ...] = ()
    mcp_handler: str = ""


OPERATIONS: tuple[Operation, ...] = (
    Operation(
        name="andon_list",
        command=("andon", "list"),
        mcp_tool="issuesmith_andon_list",
        mcp_description="Open unanswered andons (same JSON as andon list --json).",
        mcp_handler="issuesmith.cli:andon_list_payload",
    ),
    Operation(
        name="andon",
        command=("andon",),
        reason="undecided",
    ),
    Operation(
        name="context",
        command=("context",),
        reason="engine hook, not a user operation",
    ),
    Operation(
        name="gate_preflight",
        command=("gate-preflight",),
        reason="engine hook, not a user operation",
    ),
    Operation(
        name="verify",
        command=("verify",),
        reason="undecided",
    ),
    Operation(
        name="queue_status",
        command=("queue", "status"),
        mcp_tool="issuesmith_queue_status",
        mcp_description="Queue state (same JSON as queue status --json).",
        mcp_handler="issuesmith.mcp:queue_status_payload",
    ),
    Operation(
        name="queue",
        command=("queue",),
        reason="undecided",
    ),
    Operation(
        name="deps",
        command=("deps",),
        reason="read-only; no MCP tool yet",
    ),
    Operation(
        name="tier",
        command=("tier",),
        reason="read-only; no MCP tool yet",
    ),
    Operation(
        name="comments",
        command=("comments",),
        reason="read-only; no MCP tool yet",
    ),
    Operation(
        name="gh",
        command=("gh",),
        reason="undecided",
    ),
    Operation(
        name="engine",
        command=("engine",),
        reason="undecided",
    ),
    Operation(
        name="dispatch",
        command=("dispatch",),
        reason="undecided",
    ),
    Operation(
        name="publish",
        command=("publish",),
        reason="undecided",
    ),
    Operation(
        name="labels",
        command=("labels",),
        reason="undecided",
    ),
    Operation(
        name="doctor",
        command=("doctor",),
        reason="read-only; no MCP tool yet",
    ),
    Operation(
        name="version_bump",
        command=("version-bump",),
        reason="undecided",
    ),
    Operation(
        name="resume",
        command=("resume",),
        reason="undecided",
    ),
    Operation(
        name="convert_to_milestone",
        command=("convert-to-milestone",),
        reason="undecided",
    ),
    Operation(
        name="milestone",
        command=("milestone",),
        reason="undecided",
    ),
    Operation(
        name="config",
        command=("config",),
        reason="undecided",
    ),
    Operation(
        name="observe",
        command=("observe",),
        reason="undecided",
    ),
    Operation(
        name="metrics_rework",
        command=("metrics", "rework"),
        mcp_tool="issuesmith_metrics_rework",
        mcp_description="Rework metrics for a period (metrics rework --since … --json).",
        mcp_required_args=("since",),
        mcp_handler="issuesmith.metrics_rework:payload",
    ),
    Operation(
        name="metrics_leadtime",
        command=("metrics", "leadtime"),
        mcp_tool="issuesmith_metrics_leadtime",
        mcp_description="Lead-time metrics for a period (metrics leadtime --since … --json).",
        mcp_required_args=("since",),
        mcp_handler="issuesmith.metrics_leadtime:payload",
    ),
    Operation(
        name="main_health",
        command=("main-health",),
        reason="undecided",
    ),
    Operation(
        name="tick",
        command=("tick",),
        reason="runs mutating commands; no MCP tool",
    ),
    Operation(
        name="lanes_check",
        command=("lanes", "check"),
        mcp_tool="issuesmith_lanes_check",
        mcp_description="Lane check without --apply or --out (lanes check --json).",
        mcp_handler="issuesmith.cli:lanes_check_payload",
    ),
    Operation(
        name="lanes",
        command=("lanes",),
        reason="undecided",
    ),
    Operation(
        name="preexisting_failures_list",
        command=("preexisting-failures", "list"),
        mcp_tool="issuesmith_preexisting_failures",
        mcp_description=(
            "Tests failing on the base branch (same JSON as preexisting-failures list --json)."
        ),
        mcp_handler="issuesmith.preexisting_failures:records_payload",
    ),
    Operation(
        name="rehearse",
        command=("rehearse",),
        reason="read-only; no MCP tool yet",
    ),
    Operation(
        name="mcp",
        command=("mcp",),
        reason="is the MCP server itself",
    ),
)


def mcp_operations() -> tuple[Operation, ...]:
    """Rows with mcp_tool set, sorted by tool name."""
    return tuple(sorted((op for op in OPERATIONS if op.mcp_tool is not None), key=lambda o: o.mcp_tool or ""))
