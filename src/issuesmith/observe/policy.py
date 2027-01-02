"""issuesmith.observe.policy — evaluate events into actions, execute actions."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from issuesmith.observe.dag_state import load_dag_states
from issuesmith.observe.events import (
    AllEnginesPausedEvent,
    ChainHaltedEvent,
    DagTerminatedEvent,
    GitHubApiLowEvent,
    GitHubApiRecoveredEvent,
    IssueStallEvent,
    LabelDriftEvent,
    MainGreenEvent,
    MainRedEvent,
    ObserveEvent,
    ObserveFailureWatchSeedEvent,
    ObserveLedgerPatchEvent,
    OrphanExecEvent,
    SystemicStepFailureEvent,
    TaskTimeoutEvent,
    UnstartedTaskEvent,
)
from issuesmith.queue_store import QueueBlock

if TYPE_CHECKING:
    from issuesmith.andon import AndonSink
    from issuesmith.config import ObserveConfig
    from issuesmith.queue_store import QueueStore

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Action types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WaitAction:
    reason: str = ""


@dataclass(frozen=True)
class AndonAction:
    kind: str
    issue: int = 0
    summary: str = ""
    evidence: str = ""
    # Stable identity of the condition (independent of counters in ``summary``), used to
    # raise the andon once per occurrence. Empty means "one andon per issue".
    key: str = ""
    namespace: str = ""
    rule_id: str = ""
    facts: dict[str, Any] = field(default_factory=dict)
    incident: str = ""
    # Task uuid to mark seen only once this andon was raised.
    failed_uuid: str = ""

    @property
    def andon_id(self) -> str:
        return f"observe:{self.issue}:{self.key or 'observe'}:0"


@dataclass(frozen=True)
class HaltAction:
    scope: str = "all"
    reason: str = ""
    event_kind: str = ""


@dataclass(frozen=True)
class ResumeAction:
    reason: str = ""
    # Non-empty: clear the halt only when it was raised by this event kind.
    event_kind: str = ""


@dataclass(frozen=True)
class IssueCommentAction:
    issue: int
    body: str
    # Non-empty: post once per uuid (recorded in the observe ledger after a successful post).
    once_uuid: str = ""


@dataclass(frozen=True)
class ReopenIssueAction:
    issue: int


@dataclass(frozen=True)
class ObserveLedgerPatchAction:
    watch_since: str | None = None
    seen_add: tuple[str, ...] = ()
    seen_remove: tuple[str, ...] = ()
    reopened_add: tuple[str, ...] = ()
    unstarted_set: tuple[tuple[str, str], ...] = ()
    unstarted_remove: tuple[str, ...] = ()


@dataclass(frozen=True)
class RemoveRunningLabelAction:
    """Remove the -running label of a terminated DAG.

    Used by DagTerminatedEvent. Queue tracking (in_flight and pending requests)
    is dropped by the accompanying AndonAction via ``raise_andon``.
    """

    issue: int
    phase: str = ""


Action = (
    WaitAction
    | AndonAction
    | HaltAction
    | ResumeAction
    | RemoveRunningLabelAction
    | IssueCommentAction
    | ReopenIssueAction
    | ObserveLedgerPatchAction
)


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def evaluate(
    events: list[ObserveEvent],
    config: "ObserveConfig",
) -> list[Action]:
    actions: list[Action] = []
    for event in events:
        actions.extend(_evaluate_one(event, config))
    return actions


def _workflow_name_from_key(key: str, ns: str) -> str:
    if key.startswith(f"{ns}:") or key.startswith(":".join(("issuesmith", ""))):
        return ns
    return key.split(":", 1)[0] if ":" in key else ns


def _ledger_patch_for_seen(uuid: str) -> ObserveLedgerPatchAction:
    return ObserveLedgerPatchAction(seen_add=(uuid,))


def _ledger_patch_reopened(issue: int, step: str) -> ObserveLedgerPatchAction:
    return ObserveLedgerPatchAction(reopened_add=(f"{issue}:{step}",))


def _dag_terminated_facts(event: DagTerminatedEvent) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "failed_step": event.failed_step,
        "trigger": "dag_terminated",
    }
    if event.failure_class:
        facts["failure_class"] = event.failure_class
    if event.stderr_tail:
        facts["stderr_tail"] = event.stderr_tail
    if event.result_code:
        facts["result_code"] = event.result_code
    if event.result_reason:
        facts["result_reason"] = event.result_reason
    return facts


def _dag_terminated_andon(event: DagTerminatedEvent, *, reason: str) -> AndonAction:
    summary = reason
    if event.result_reason:
        summary = f"{reason}\n{event.result_reason}"
    incident = f"task:{event.failed_uuid}" if event.failed_uuid else ""
    return AndonAction(
        kind="blocked",
        issue=event.issue,
        summary=summary,
        evidence=f"uuid={event.failed_uuid} result={event.result_path}",
        key=f"dag_terminated:{_strip_generation(event.key)}",
        namespace=event.namespace,
        rule_id=event.result_code,
        facts=_dag_terminated_facts(event),
        incident=incident,
        failed_uuid=event.failed_uuid,
    )


def _evaluate_dag_terminated(event: DagTerminatedEvent, config: "ObserveConfig") -> list[Action]:
    from issuesmith.config import get_config as _get_config

    cfg = _get_config()
    ns = cfg.label_namespace
    workflow = _workflow_name_from_key(event.key, ns)
    actions: list[Action] = []
    reopened_patch: ObserveLedgerPatchAction | None = None
    reason = f"DAG {event.key} terminated at step {event.failed_step}"

    if event.not_planned:
        if event.mark_seen and event.failed_uuid:
            actions.append(_ledger_patch_for_seen(event.failed_uuid))
        return actions

    if event.reopen_guard:
        body = cfg.language.message(
            "policy.reopened_guard",
            issue=event.issue,
            workflow=workflow,
            step=event.failed_step,
            uuid=event.failed_uuid,
        )
        actions.append(
            IssueCommentAction(
                issue=event.issue, body=body, once_uuid=event.failed_uuid
            )
        )
        if event.mark_seen and event.failed_uuid:
            actions.append(_ledger_patch_for_seen(event.failed_uuid))
        return actions

    if event.suppress_andon:
        if event.mark_seen and event.failed_uuid:
            actions.append(_ledger_patch_for_seen(event.failed_uuid))
        return actions

    if event.sync_only:
        if event.namespace:
            actions.append(_dag_terminated_andon(event, reason=reason))
        else:
            actions.append(RemoveRunningLabelAction(issue=event.issue, phase=event.phase))
            actions.append(
                _dag_terminated_andon(event, reason=f"{reason}; running label removed")
            )
        return actions

    if event.needs_reopen:
        closed_at = event.closed_at or "unknown"
        body = cfg.language.message(
            "policy.reopened_after_failure",
            workflow=workflow,
            step=event.failed_step,
            uuid=event.failed_uuid,
            result_line=event.result_first_line or "",
            closed_at=closed_at,
            failed_at=event.failed_at,
        )
        actions.append(IssueCommentAction(issue=event.issue, body=body))
        actions.append(ReopenIssueAction(issue=event.issue))
        reopened_patch = _ledger_patch_reopened(event.issue, event.failed_step)

    if not event.suppress_andon and not event.not_planned and not event.reopen_guard:
        summary = reason
        if event.namespace:
            actions.append(_dag_terminated_andon(event, reason=summary))
        else:
            if str(event.issue_state).upper() == "OPEN":
                actions.append(
                    RemoveRunningLabelAction(issue=event.issue, phase=event.phase)
                )
                summary = f"{reason}; running label removed"
            actions.append(_dag_terminated_andon(event, reason=summary))

    if reopened_patch is not None:
        actions.append(reopened_patch)
    if event.mark_seen and event.failed_uuid:
        actions.append(_ledger_patch_for_seen(event.failed_uuid))
    return actions


def _evaluate_unstarted(event: UnstartedTaskEvent, config: "ObserveConfig") -> list[Action]:
    from issuesmith.config import get_config as _get_config

    cfg = _get_config()
    ns = cfg.label_namespace
    workflow = event.namespace or _workflow_name_from_key(event.key, ns)
    actions: list[Action] = []
    reopened_patch: ObserveLedgerPatchAction | None = None

    if event.not_planned:
        return actions

    if event.reopen_guard:
        body = cfg.language.message(
            "policy.reopened_guard",
            issue=event.issue,
            workflow=workflow,
            step=event.step,
            uuid=event.uuid,
        )
        actions.append(
            IssueCommentAction(issue=event.issue, body=body, once_uuid=event.uuid)
        )
        return actions

    if event.needs_reopen:
        body = cfg.language.message(
            "policy.reopened_after_failure",
            workflow=workflow,
            step=event.step,
            uuid=event.uuid,
            result_line="no completion marker",
            closed_at=event.closed_at or "unknown",
            failed_at=event.timeout_at,
        )
        actions.append(IssueCommentAction(issue=event.issue, body=body))
        actions.append(ReopenIssueAction(issue=event.issue))
        reopened_patch = _ledger_patch_reopened(event.issue, event.step)

    summary = cfg.language.message(
        "policy.unstarted_task",
        minutes=cfg.observe.task_timeout_minutes,
        workflow=workflow,
        step=event.step,
        uuid=event.uuid,
        key=event.key,
    )
    actions.append(
        AndonAction(
            kind="blocked",
            issue=event.issue,
            summary=summary,
            evidence=f"uuid={event.uuid}",
            key=f"unstarted:{event.uuid}",
            namespace=event.namespace,
        )
    )
    if reopened_patch is not None:
        actions.append(reopened_patch)
    return actions


def _evaluate_one(event: ObserveEvent, config: "ObserveConfig") -> list[Action]:
    if isinstance(event, ObserveFailureWatchSeedEvent):
        return [
            ObserveLedgerPatchAction(
                watch_since=event.watch_since,
                seen_add=event.failed_uuids,
            )
        ]

    if isinstance(event, ObserveLedgerPatchEvent):
        return [
            ObserveLedgerPatchAction(
                watch_since=event.watch_since,
                seen_add=event.seen_add,
                seen_remove=event.seen_remove,
                reopened_add=event.reopened_add,
                unstarted_set=event.unstarted_set,
                unstarted_remove=event.unstarted_remove,
            )
        ]

    if isinstance(event, DagTerminatedEvent):
        return _evaluate_dag_terminated(event, config)

    if isinstance(event, UnstartedTaskEvent):
        return _evaluate_unstarted(event, config)

    if isinstance(event, IssueStallEvent):
        return [
            WaitAction(
                reason=(
                    f"issue #{event.issue} stalled in {event.phase} "
                    f"for {event.minutes} minutes"
                ),
            )
        ]

    if isinstance(event, OrphanExecEvent):
        issue = event.issue or 0
        return [
            WaitAction(
                reason=(
                    f"orphan exec UUID {event.uuid} has no in_flight tracking "
                    f"(issue #{issue})"
                ),
            )
        ]

    if isinstance(event, LabelDriftEvent):
        return [WaitAction(reason=f"label drift on issue #{event.issue}: add={event.add} remove={event.remove}")]

    if isinstance(event, ChainHaltedEvent):
        return [
            AndonAction(
                kind="blocked",
                issue=event.parent,
                summary=f"milestone chain parent #{event.parent} is halted: {event.reason}",
                key="chain_halted",
            )
        ]

    if isinstance(event, TaskTimeoutEvent):
        return [
            AndonAction(
                kind="blocked",
                issue=0,
                summary=f"task {event.uuid} timed out after {event.elapsed} minutes",
                key=f"timeout:{event.uuid}",
            )
        ]

    if isinstance(event, SystemicStepFailureEvent):
        scope = _resolve_phase_scope(event.step, config)
        return [
            HaltAction(
                scope=scope,
                reason=(
                    f"systemic failure at step {event.step}: "
                    f"{event.failure_class} across {len(event.issues)} issues"
                ),
                event_kind="systemic_step_failure",
            ),
            AndonAction(
                kind="broken",
                issue=event.issues[0] if event.issues else 0,
                summary=f"systemic step failure: {event.step} {event.failure_class}",
                evidence=f"affected issues: {list(event.issues)}",
                key=f"systemic:{event.step}:{event.failure_class}",
            ),
        ]

    # GitHub API brake (#3769): notify only; dispatch_one already holds new work back.
    if isinstance(event, GitHubApiLowEvent):
        return [
            AndonAction(
                kind="blocked",
                issue=0,
                summary=f"GitHub API rate limit low: {event.remaining} remaining",
                key="github_api_low",
            )
        ]

    if isinstance(event, GitHubApiRecoveredEvent):
        return [
            AndonAction(
                kind="recovered",
                issue=0,
                summary="GitHub API rate limit recovered",
                key="github_api_recovered",
            )
        ]

    if isinstance(event, MainRedEvent):
        sha12 = event.sha[:12]
        andon = AndonAction(
            kind="broken",
            issue=0,
            summary=f"main is red at {sha12}: {event.reason}",
            evidence=f"failing: {', '.join(event.failing)}",
            key="main_red",
        )
        mh = config.main_health
        if mh is None or mh.halt_on_red:
            scopes = _main_red_halt_scopes()
            if not scopes:
                from issuesmith.config import get_config as _get_config

                cfg = _get_config()
                return [
                    andon,
                    AndonAction(
                        kind="broken",
                        issue=0,
                        summary=cfg.language.message(
                            "policy.main_red_no_halt_phase",
                            steps=", ".join(cfg.metrics.done_steps) or "(unset)",
                        ),
                        key="main_red_halt_phase",
                    ),
                ]
            halts: list[Action] = [
                HaltAction(
                    scope=scope,
                    reason=f"main red at {sha12}: {event.reason}",
                    event_kind="main_red",
                )
                for scope in scopes
            ]
            return [*halts, andon]
        return [
            ResumeAction(
                reason=f"main red at {sha12}: halt_on_red disabled",
                event_kind="main_red",
            ),
            andon,
        ]

    if isinstance(event, MainGreenEvent):
        return [ResumeAction(reason=f"main green at {event.sha[:12]}", event_kind="main_red")]

    if isinstance(event, AllEnginesPausedEvent):
        return [WaitAction(reason=f"all engines paused: {list(event.roles)}")]

    return [WaitAction(reason=f"unknown event: {event.kind}")]


def _strip_generation(key: str) -> str:
    """Remove trailing :N generation suffix from an idempotency key when present.

    Production keys follow the pattern ``{workflow}:{phase}:{issue}:{gen}`` where
    ``gen`` is a non-negative integer.  Stripping it yields a stable,
    generation-independent dedup key (e.g. ``issuesmith:impl:3628:3`` →
    ``issuesmith:impl:3628``).  Keys without a digit-only last segment are
    returned unchanged.
    """
    parts = key.split(":")
    if len(parts) >= 4 and parts[-1].isdigit():
        return ":".join(parts[:-1])
    return key


def _main_red_halt_scopes() -> tuple[str, ...]:
    """Phase scopes holding the configured completion (merge-producing) steps."""
    from issuesmith.config import get_config as _get_config
    from issuesmith.projection import phase_for_step

    cfg = _get_config()
    scopes: list[str] = []
    for step in cfg.metrics.done_steps:
        name = phase_for_step(step, cfg)
        if name is not None and f"phase:{name}" not in scopes:
            scopes.append(f"phase:{name}")
    return tuple(scopes)


def _resolve_phase_scope(step: str, config: "ObserveConfig") -> str:
    from issuesmith.config import get_config as _get_config

    cfg = _get_config()
    for phase in cfg.phases:
        if phase.entry_step == step:
            return f"phase:{phase.name}"
    return "all"


def _andon_actions_for_sync(
    andon_actions: list[AndonAction],
    client: Any | None,
) -> list[AndonAction]:
    """Drop dag_terminated andons for issues that already have a pipeline andon open."""
    if client is None:
        return andon_actions
    if not any(a.key.startswith("dag_terminated:") for a in andon_actions):
        return andon_actions
    from issuesmith.andon import list_open

    try:
        open_andons = list_open(client)
    except Exception:
        logger.exception("list_open failed; not suppressing dag_terminated")
        return andon_actions

    pipeline_issues: set[int] = set()
    for andon in open_andons:
        if andon.id.startswith("observe:"):
            continue
        if andon.issue:
            pipeline_issues.add(andon.issue)

    if not pipeline_issues:
        return andon_actions

    active: list[AndonAction] = []
    for action in andon_actions:
        if action.key.startswith("dag_terminated:") and action.issue in pipeline_issues:
            logger.debug(
                "dag_terminated suppressed: issue #%s has open pipeline andon",
                action.issue,
            )
            continue
        active.append(action)
    return active


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def execute(
    actions: list[Action],
    store: "QueueStore",
    sinks: list["AndonSink"],
    *,
    client: Any | None = None,
) -> None:
    """Apply policy actions.

    Andons are raised **once per occurrence**: ``store`` remembers the ids of the andons whose
    condition is still present, and only ids that are new in this call are raised. When the
    condition disappears the id is forgotten, so a later recurrence is reported once more.
    With ``client`` the andon is canonical (Issue comment + attention label via
    ``raise_andon``, sinks included) for actions bound to an Issue; without ``client`` or for
    ``issue == 0`` it is only emitted to ``sinks``.
    Open andons with ``issue == 0`` (not ``recovered``) are also stored in the queue state so
    ``andon list`` and ``queue status`` show them until their condition clears.
    """
    from issuesmith.andon import AndonRecord, answer_if_open, raise_andon

    andon_actions = [a for a in actions if isinstance(a, AndonAction)]
    sync_andon_actions = _andon_actions_for_sync(andon_actions, client)
    sync_ids = {a.andon_id for a in sync_andon_actions}
    suppressed_dag_ids = {
        a.andon_id
        for a in andon_actions
        if a.andon_id not in sync_ids and a.key.startswith("dag_terminated:")
    }
    new_ids, resolved_ids = store.sync_observe_andons(sync_ids)
    suppressed_resolved = resolved_ids & suppressed_dag_ids
    resolved_ids -= suppressed_dag_ids

    if resolved_ids and client is not None:
        # dag_terminated andons auto-resolve only when the event clears AND the latest DAG
        # state for the issue is running or succeeded. Missing state or failed/pending/deferred
        # means the condition may have disappeared because execution records were cleaned up.
        deferred: set[str] = set()
        # Same set as observe._live_request_issues (private; not imported across modules).
        live_issues = {req.issue for req in store.snapshot().active_requests}
        from issuesmith.config import get_config as _get_config

        cfg = _get_config()
        exec_jsonl = cfg.paths.exec_jsonl
        done_dir = cfg.paths.done_dir
        running_dir = cfg.paths.done_dir.parent / "running"
        enumerated_workflows = {wf.name: wf for wf in cfg.observe.workflows}
        for resolved_id in resolved_ids:
            if ":dag_terminated:" in resolved_id:
                parts = resolved_id.split(":")
                try:
                    issue_num: int | None = int(parts[1]) if len(parts) >= 2 else None
                except (ValueError, IndexError):
                    issue_num = None
                wf = enumerated_workflows.get(parts[3]) if len(parts) > 3 else None
                workflow_arg: str | None = wf.name if wf is not None else None
                dag_states = load_dag_states(
                    exec_jsonl,
                    done_dir,
                    running_dir,
                    workflow=workflow_arg,
                )
                ds = dag_states.get(issue_num) if issue_num is not None else None
                held_by_queue = wf is None and issue_num in live_issues
                if not held_by_queue and (
                    ds is None or ds.status not in ("running", "succeeded")
                ):
                    logger.debug(
                        "defer auto-resolve: dag_terminated %s, dag status=%s",
                        resolved_id,
                        ds.status if ds is not None else "missing",
                    )
                    deferred.add(resolved_id)
                    continue
                try:
                    if wf is not None:
                        answer_if_open(
                            client,
                            resolved_id,
                            "auto-resolved: condition cleared",
                            namespace=wf.label_namespace,
                        )
                    else:
                        answer_if_open(
                            client, resolved_id, "auto-resolved: condition cleared"
                        )
                except Exception:
                    logger.exception("answer_if_open failed for %s", resolved_id)
                continue
            try:
                answer_if_open(client, resolved_id, "auto-resolved: condition cleared")
            except Exception:
                logger.exception("answer_if_open failed for %s", resolved_id)
        store.retain_observe_andons(deferred)
    # dag_terminated andons dropped only because a pipeline andon is open stay known
    # (not auto-resolved) even when they are the only resolved ids this tick.
    store.retain_observe_andons(suppressed_resolved)

    issueless = {
        a.andon_id: {
            "id": a.andon_id,
            "kind": a.kind,
            "summary": a.summary,
            "evidence": a.evidence,
        }
        for a in sync_andon_actions
        if a.issue == 0 and a.kind != "recovered"
    }
    store.set_observe_open_andons(
        list(issueless.values()), now=datetime.now(timezone.utc).isoformat()
    )

    unraised: set[str] = set()
    unseen: set[str] = set()
    ledger_patches: list[ObserveLedgerPatchAction] = []

    for action in actions:
        if isinstance(action, HaltAction):
            store.add_block(
                QueueBlock(
                    scope=action.scope,
                    kind=action.event_kind or "legacy",
                    reason=action.reason,
                    until=None,
                    set_by="observe",
                )
            )
            logger.info("block added: scope=%s kind=%s", action.scope, action.event_kind)

        elif isinstance(action, ResumeAction):
            if action.event_kind:
                removed = store.remove_blocks(kind=action.event_kind)
                if not removed:
                    logger.debug("no blocks removed for kind=%s", action.event_kind)
            else:
                store.remove_blocks()
            logger.info("blocks cleared: %s", action.reason)

        elif isinstance(action, AndonAction):
            if action.andon_id not in new_ids:
                logger.debug("andon already raised: %s", action.andon_id)
                continue
            if action.kind == "recovered":
                # Not an open andon (AndonRecord rejects the kind); never raised or stored.
                continue
            andon = AndonRecord(
                id=action.andon_id,
                kind=action.kind,
                issue=action.issue,
                step="observe",
                summary=action.summary,
                evidence=action.evidence,
                rule_id=action.rule_id,
                namespace=action.namespace,
                facts=dict(action.facts),
                incident=action.incident,
            )
            if client is not None and action.issue:
                try:
                    raise_andon(client, andon, sinks=sinks)
                except Exception:
                    logger.exception(
                        "raise_andon failed for %s on issue #%s; "
                        "retrying on the next observe run",
                        action.andon_id,
                        action.issue,
                    )
                    unraised.add(action.andon_id)
                    if action.failed_uuid:
                        unseen.add(action.failed_uuid)
                continue
            for sink in sinks:
                try:
                    sink.emit(andon)
                except Exception:
                    logger.exception("andon sink emit failed")

        elif isinstance(action, RemoveRunningLabelAction):
            logger.info("running label removed: issue=#%s", action.issue)
            if client is not None and action.phase:
                from dataclasses import replace

                from issuesmith.ops.labels import project_issue
                from issuesmith.projection import IssueState

                def change(st: IssueState) -> IssueState:
                    phases = dict(st.phases)
                    if phases.get(action.phase) == "running":
                        phases.pop(action.phase, None)
                    return replace(st, phases=phases)

                try:
                    project_issue(client, action.issue, change)
                except Exception:
                    logger.exception(
                        "project_issue failed removing running label for #%s", action.issue
                    )

        elif isinstance(action, IssueCommentAction):
            if action.once_uuid and action.once_uuid in store.snapshot().observe_guard_commented:
                logger.debug("comment already posted for %s", action.once_uuid)
            elif client is not None:
                try:
                    client.issue_comment(action.issue, action.body)
                except Exception:
                    logger.exception(
                        "issue_comment failed for #%s", action.issue,
                    )
                else:
                    if action.once_uuid:
                        store.merge_observe_ledger(guard_commented_add=(action.once_uuid,))

        elif isinstance(action, ReopenIssueAction):
            if client is not None:
                try:
                    client.reopen_issue(action.issue)
                except Exception:
                    logger.exception("reopen_issue failed for #%s", action.issue)

        elif isinstance(action, ObserveLedgerPatchAction):
            ledger_patches.append(action)

        elif isinstance(action, WaitAction):
            logger.debug("wait: %s", action.reason)

    for patch in ledger_patches:
        store.merge_observe_ledger(
            watch_since=patch.watch_since,
            seen_add=tuple(u for u in patch.seen_add if u not in unseen),
            seen_remove=patch.seen_remove,
            reopened_add=patch.reopened_add,
            unstarted_set=patch.unstarted_set,
            unstarted_remove=patch.unstarted_remove,
        )
    store.forget_observe_andons(unraised)

    if client is not None:
        try:
            from issuesmith.andon import iter_open_andon_issues, write_closed_andons

            open_numbers = {int(issue["number"]) for issue in iter_open_andon_issues(client)}
            dropped = store.sync_open_andon_issues(open_numbers, commit=False)
            if dropped is None:
                store.sync_open_andon_issues(open_numbers, commit=True)
            else:
                retain: set[int] = set()
                if dropped:
                    for issue_num, closed_after in dropped.items():
                        try:
                            through = write_closed_andons(
                                client, issue_num, after=closed_after
                            )
                            store.mark_andon_closed(issue_num, through)
                        except Exception:
                            logger.exception(
                                "write_closed_andons failed for #%s", issue_num
                            )
                            retain.add(issue_num)
                store.sync_open_andon_issues(open_numbers | retain, commit=True)
        except Exception:
            logger.exception("sync_open_andon_issues / write_closed_andons failed")
