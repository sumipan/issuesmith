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
    mcp_optional_args: tuple[str, ...] = ()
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
        name="deps_check",
        command=("deps", "check"),
        mcp_tool="issuesmith_deps_check",
        mcp_description="Dependency check for an issue (same JSON as deps check N).",
        mcp_required_args=("issue",),
        mcp_handler="issuesmith.cli:deps_check_payload",
    ),
    Operation(
        name="deps",
        command=("deps",),
        reason="undecided",
    ),
    Operation(
        name="tier",
        command=("tier",),
        mcp_tool="issuesmith_tier",
        mcp_description=(
            "Declared step tier (same JSON as tier STEP ... --json). "
            "design_doc steps take issue or body_file; "
            "pr_diff steps take diff_lines, unchecked_ac and gates_pass."
        ),
        mcp_required_args=("step_id",),
        mcp_optional_args=("issue", "body_file", "diff_lines", "unchecked_ac", "gates_pass"),
        mcp_handler="issuesmith.step_tier:tier_payload",
    ),
    Operation(
        name="comments",
        command=("comments",),
        mcp_tool="issuesmith_comments",
        mcp_description=(
            "Drop pipeline-generated comments "
            "(same JSON as the comments command given body and comments on stdin)."
        ),
        mcp_optional_args=("comments", "body"),
        mcp_handler="issuesmith.pipeline_comments:comments_payload",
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
        mcp_tool="issuesmith_doctor",
        mcp_description="Preflight check rows (same JSON as doctor --json); a failing check is reported with ok false.",
        mcp_handler="issuesmith.ops.preflight:payload",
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
        name="rehearse_check_steps",
        command=("rehearse", "check-steps"),
        mcp_tool="issuesmith_rehearse_check_steps",
        mcp_description=(
            "Rehearse check steps (same JSON as rehearse check-steps --json); "
            "unmatched scenarios are a normal result."
        ),
        mcp_optional_args=("config",),
        mcp_handler="issuesmith.cli:rehearse_check_steps_payload",
    ),
    Operation(
        name="rehearse",
        command=("rehearse",),
        reason="undecided",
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
