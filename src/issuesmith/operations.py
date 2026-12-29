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
    mcp_changes_state: bool = False


OPERATIONS: tuple[Operation, ...] = (
    Operation(
        name="andon_list",
        command=("andon", "list"),
        mcp_tool="issuesmith_andon_list",
        mcp_description="Read-only: Open unanswered andons (same JSON as andon list --json).",
        mcp_handler="issuesmith.cli:andon_list_payload",
    ),
    Operation(
        name="andon_answer",
        command=("andon", "answer"),
        mcp_tool="issuesmith_andon_answer",
        mcp_description=(
            "Changes state: Answer an open andon as an agent (answered_by agent, via mcp). Only an "
            "action whose agent_may_answer is true is accepted; returns {andon_id, action}."
        ),
        mcp_required_args=("andon_id", "action"),
        mcp_handler="issuesmith.mcp:andon_answer_tool",
        mcp_changes_state=True,
    ),
    Operation(
        name="andon_auto_answer",
        command=("andon", "auto-answer"),
        reason="called on a timer by the host",
    ),
    Operation(
        name="andon_diagnose",
        command=("andon", "diagnose"),
        mcp_tool="issuesmith_andon_diagnose",
        mcp_description=(
            "Changes state: Plan andon diagnoses (same JSON as andon diagnose --json); with apply true, also run them."
        ),
        mcp_optional_args=("apply",),
        mcp_handler="issuesmith.cli:andon_diagnose_payload",
        mcp_changes_state=True,
    ),
    Operation(
        name="comments",
        command=("comments",),
        mcp_tool="issuesmith_comments",
        mcp_description=(
            "Read-only: Drop pipeline-generated comments (same JSON as the comments command given "
            "body and comments on stdin)."
        ),
        mcp_optional_args=("comments", "body"),
        mcp_handler="issuesmith.pipeline_comments:comments_payload",
    ),
    Operation(
        name="config_extract_line",
        command=("config", "extract-line"),
        reason="one-off, or cannot be undone",
    ),
    Operation(
        name="config_schema",
        command=("config", "schema"),
        mcp_tool="issuesmith_config_schema",
        mcp_description=(
            "Read-only: JSON schema of an issuesmith file, issuesmith-config by default "
            "(same JSON as config schema [name])."
        ),
        mcp_handler="issuesmith.cli:config_schema_payload",
        mcp_optional_args=("name",),
    ),
    Operation(
        name="config_show",
        command=("config", "show"),
        mcp_tool="issuesmith_config_show",
        mcp_description="Read-only: Effective config (same JSON as config show).",
        mcp_handler="issuesmith.cli:config_show_payload",
    ),
    Operation(
        name="context",
        command=("context",),
        reason="engine hook, not a user operation",
    ),
    Operation(
        name="convert_to_milestone",
        command=("convert-to-milestone",),
        reason="one-off, or cannot be undone",
    ),
    Operation(
        name="deps_check",
        command=("deps", "check"),
        mcp_tool="issuesmith_deps_check",
        mcp_description="Read-only: Dependency check for an issue (same JSON as deps check N).",
        mcp_required_args=("issue",),
        mcp_handler="issuesmith.cli:deps_check_payload",
    ),
    Operation(
        name="dispatch",
        command=("dispatch",),
        reason="called by the line inside a step",
    ),
    Operation(
        name="doctor",
        command=("doctor",),
        mcp_tool="issuesmith_doctor",
        mcp_description=(
            "Read-only: Preflight check rows (same JSON as doctor --json); a failing check is reported with ok false."
        ),
        mcp_handler="issuesmith.ops.preflight:payload",
    ),
    Operation(
        name="engine_check",
        command=("engine", "check"),
        mcp_tool="issuesmith_engine_check",
        mcp_description=(
            "Read-only: Engine state validation (same JSON as engine check --json); errors are returned as data."
        ),
        mcp_handler="issuesmith.engine:check_payload",
    ),
    Operation(
        name="engine_clear",
        command=("engine", "clear"),
        reason="lifts a budget or quota stop, or changes which engine runs; a person decides that",
    ),
    Operation(
        name="engine_exec",
        command=("engine", "exec"),
        reason="called by the line inside a step",
    ),
    Operation(
        name="engine_resolve",
        command=("engine", "resolve"),
        reason="called by the line inside a step",
    ),
    Operation(
        name="engine_run",
        command=("engine", "run"),
        reason="called by the line inside a step",
    ),
    Operation(
        name="engine_run_guarded",
        command=("engine", "run-guarded"),
        reason="called by the line inside a step",
    ),
    Operation(
        name="engine_run_verified",
        command=("engine", "run-verified"),
        reason="called by the line inside a step",
    ),
    Operation(
        name="engine_show",
        command=("engine", "show"),
        mcp_tool="issuesmith_engine_show",
        mcp_description="Read-only: Engine and model per role (same JSON as engine show --json).",
        mcp_handler="issuesmith.engine:show_payload",
    ),
    Operation(
        name="engine_switch",
        command=("engine", "switch"),
        reason="lifts a budget or quota stop, or changes which engine runs; a person decides that",
    ),
    Operation(
        name="gate_preflight",
        command=("gate-preflight",),
        reason="engine hook, not a user operation",
    ),
    Operation(
        name="gh",
        command=("gh",),
        reason="pass-through that writes to the forge",
    ),
    Operation(
        name="labels_reconcile",
        command=("labels", "reconcile"),
        mcp_tool="issuesmith_labels_reconcile",
        mcp_description=(
            "Changes state: Label divergences (same JSON as labels reconcile --json); with fix true, also repair them."
        ),
        mcp_optional_args=("fix",),
        mcp_handler="issuesmith.cli:labels_reconcile_payload",
        mcp_changes_state=True,
    ),
    Operation(
        name="labels_reset",
        command=("labels", "reset"),
        reason="one-off, or cannot be undone",
    ),
    Operation(
        name="lanes_check",
        command=("lanes", "check"),
        mcp_tool="issuesmith_lanes_check",
        mcp_description="Read-only: Lane check without --apply or --out (lanes check --json).",
        mcp_handler="issuesmith.cli:lanes_check_payload",
    ),
    Operation(
        name="main_health",
        command=("main-health",),
        reason="called on a timer by the host",
    ),
    Operation(
        name="mcp",
        command=("mcp",),
        reason="is the MCP server itself",
    ),
    Operation(
        name="metrics_leadtime",
        command=("metrics", "leadtime"),
        mcp_tool="issuesmith_metrics_leadtime",
        mcp_description="Read-only: Lead-time metrics for a period (metrics leadtime --since … --json).",
        mcp_required_args=("since",),
        mcp_handler="issuesmith.metrics_leadtime:payload",
    ),
    Operation(
        name="metrics_rework",
        command=("metrics", "rework"),
        mcp_tool="issuesmith_metrics_rework",
        mcp_description="Read-only: Rework metrics for a period (metrics rework --since … --json).",
        mcp_required_args=("since",),
        mcp_handler="issuesmith.metrics_rework:payload",
    ),
    Operation(
        name="milestone_consolidate",
        command=("milestone", "consolidate"),
        reason="one-off, or cannot be undone",
    ),
    Operation(
        name="milestone_resume",
        command=("milestone", "resume"),
        mcp_tool="issuesmith_milestone_resume",
        mcp_description="Changes state: Resume a halted milestone chain; returns {parent, resumed}.",
        mcp_required_args=("parent",),
        mcp_handler="issuesmith.milestone:milestone_resume_payload",
        mcp_changes_state=True,
    ),
    Operation(
        name="milestone_status",
        command=("milestone", "status"),
        mcp_tool="issuesmith_milestone_status",
        mcp_description="Read-only: Milestone chain status (same JSON as milestone status N --json).",
        mcp_required_args=("parent",),
        mcp_handler="issuesmith.milestone:milestone_status_payload",
    ),
    Operation(
        name="observe",
        command=("observe",),
        reason="called on a timer by the host",
    ),
    Operation(
        name="preexisting_failures_list",
        command=("preexisting-failures", "list"),
        mcp_tool="issuesmith_preexisting_failures",
        mcp_description="Read-only: Tests failing on the base branch (same JSON as preexisting-failures list --json).",
        mcp_handler="issuesmith.preexisting_failures:records_payload",
    ),
    Operation(
        name="publish",
        command=("publish",),
        reason="called by the line inside a step",
    ),
    Operation(
        name="queue_audit",
        command=("queue", "audit"),
        mcp_tool="issuesmith_queue_audit",
        mcp_description=(
            "Changes state: Queue integrity audit (same JSON as queue audit --json); purges orphan "
            "active_order ids like the CLI."
        ),
        mcp_handler="issuesmith.queue:audit_payload",
        mcp_changes_state=True,
    ),
    Operation(
        name="queue_dequeue",
        command=("queue", "dequeue"),
        mcp_tool="issuesmith_queue_dequeue",
        mcp_description="Changes state: Remove a queued request; a non-empty reason is required.",
        mcp_required_args=("request_id", "reason"),
        mcp_handler="issuesmith.mcp:queue_dequeue_tool",
        mcp_changes_state=True,
    ),
    Operation(
        name="queue_doctor",
        command=("queue", "doctor"),
        mcp_tool="issuesmith_queue_doctor",
        mcp_description=(
            "Read-only: Queue health findings (same JSON as queue doctor --json); findings are returned as data."
        ),
        mcp_handler="issuesmith.queue:doctor_payload",
    ),
    Operation(
        name="queue_enqueue",
        command=("queue", "enqueue"),
        mcp_tool="issuesmith_queue_enqueue",
        mcp_description=(
            "Changes state: Queue an issue for a configured phase as automation (same JSON as queue "
            "enqueue); force is not accepted. priority is high, normal or low."
        ),
        mcp_required_args=("issue", "phase", "source", "priority", "requested_by"),
        mcp_handler="issuesmith.mcp:queue_enqueue_tool",
        mcp_changes_state=True,
    ),
    Operation(
        name="queue_migrate",
        command=("queue", "migrate"),
        reason="one-off, or cannot be undone",
    ),
    Operation(
        name="queue_release",
        command=("queue", "release"),
        mcp_tool="issuesmith_queue_release",
        mcp_description=(
            "Changes state: Remove an in-flight entry when its DAG is not running (same JSON as queue release --json)."
        ),
        mcp_required_args=("issue",),
        mcp_handler="issuesmith.queue:release_payload",
        mcp_changes_state=True,
    ),
    Operation(
        name="queue_status",
        command=("queue", "status"),
        mcp_tool="issuesmith_queue_status",
        mcp_description="Read-only: Queue state (same JSON as queue status --json).",
        mcp_handler="issuesmith.mcp:queue_status_payload",
    ),
    Operation(
        name="queue_tick",
        command=("queue", "tick"),
        reason="called on a timer by the host",
    ),
    Operation(
        name="queue_unblock",
        command=("queue", "unblock"),
        mcp_tool="issuesmith_queue_unblock",
        mcp_description=(
            "Changes state: Remove matching queue blocks; returns {removed}. At least one of kind and"
            " scope is required."
        ),
        mcp_optional_args=("kind", "scope"),
        mcp_handler="issuesmith.mcp:queue_unblock_tool",
        mcp_changes_state=True,
    ),
    Operation(
        name="rehearse_check_steps",
        command=("rehearse", "check-steps"),
        mcp_tool="issuesmith_rehearse_check_steps",
        mcp_description=(
            "Read-only: Rehearse check steps (same JSON as rehearse check-steps --json); unmatched "
            "scenarios are a normal result."
        ),
        mcp_optional_args=("config",),
        mcp_handler="issuesmith.cli:rehearse_check_steps_payload",
    ),
    Operation(
        name="resume",
        command=("resume",),
        mcp_tool="issuesmith_resume",
        mcp_description=(
            "Changes state: Resume an issue from a step or phase (same result as resume); exactly one"
            " of from_step and phase is required; force and rebuild are not accepted."
        ),
        mcp_required_args=("issue",),
        mcp_optional_args=("from_step", "phase"),
        mcp_handler="issuesmith.mcp:resume_tool",
        mcp_changes_state=True,
    ),
    Operation(
        name="tick",
        command=("tick",),
        reason="runs mutating commands; no MCP tool",
    ),
    Operation(
        name="tier",
        command=("tier",),
        mcp_tool="issuesmith_tier",
        mcp_description=(
            "Read-only: Declared step tier (same JSON as tier STEP ... --json). design_doc steps take"
            " issue or body_file; pr_diff steps take diff_lines, unchecked_ac and gates_pass."
        ),
        mcp_required_args=("step_id",),
        mcp_optional_args=("issue", "body_file", "diff_lines", "unchecked_ac", "gates_pass"),
        mcp_handler="issuesmith.step_tier:tier_payload",
    ),
    Operation(
        name="verify",
        command=("verify",),
        reason="called by the line inside a step",
    ),
    Operation(
        name="version_bump",
        command=("version-bump",),
        reason="called by the line inside a step",
    ),
)


def mcp_operations() -> tuple[Operation, ...]:
    """Rows with mcp_tool set, sorted by tool name."""
    return tuple(sorted((op for op in OPERATIONS if op.mcp_tool is not None), key=lambda o: o.mcp_tool or ""))
