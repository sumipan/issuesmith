"""issuesmith.observe -- pipeline observation layer.

observe() reads queue state, exec records, labels, and metrics to produce
a list of typed events. Its only side effect is the api_brake notification flag
(see github_api_status).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ghdag.io import read_jsonl

from issuesmith.observe.dag_state import load_dag_states, main_workflow_heads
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
from issuesmith.observe.jsonl import issue_from_exec_key, workflow_from_exec_key

if TYPE_CHECKING:
    from ghdag.forge import ForgePort

    from issuesmith.config import IssuesmithConfig
    from issuesmith.queue_store import QueueSnapshot

logger = logging.getLogger(__name__)

_ISSUE_FIELDS = ["labels", "number", "state", "state_reason", "closed_at"]


@dataclass
class ObserveSnapshot:
    """Per-tick forge read cache shared by the API-backed detectors (#3768).

    Each issue is fetched at most once per tick; every forge call is charged against
    ``max_api_calls``. Once the budget is spent, further calls are skipped with one WARN.
    """

    issues: dict[int, dict] = field(default_factory=dict)
    comments: dict[int, list[dict]] = field(default_factory=dict)
    max_api_calls: int = 0
    api_calls: int = 0
    _attempted: set[int] = field(default_factory=set)
    _comments_attempted: set[int] = field(default_factory=set)
    _warned: bool = False

    def take_api_call(self, *, reserve: int = 0) -> bool:
        """Charge one forge call; ``reserve`` keeps that many calls for later callers."""
        if self.api_calls + reserve >= self.max_api_calls:
            if not self._warned:
                logger.warning(
                    "observe: max_api_calls=%d reached; skipping remaining forge reads; "
                    "raise observe.max_api_calls if more forge reads are needed",
                    self.max_api_calls,
                )
                self._warned = True
            return False
        self.api_calls += 1
        return True

    def get_issue(
        self, client: "ForgePort", issue_num: int, *, reserve: int = 0,
    ) -> dict | None:
        """Return the cached issue, fetching it once if the budget allows."""
        if issue_num not in self._attempted:
            if not self.take_api_call(reserve=reserve):
                return None
            self._attempted.add(issue_num)
            try:
                self.issues[issue_num] = client.issue_get(issue_num, fields=_ISSUE_FIELDS)
            except Exception as exc:
                logger.warning("observe: failed to read issue #%s (%s)", issue_num, exc)
        return self.issues.get(issue_num)

    def get_issue_comments(
        self, client: "ForgePort", issue_num: int, *, reserve: int = 0,
    ) -> list[dict] | None:
        if issue_num not in self._comments_attempted:
            if not self.take_api_call(reserve=reserve):
                return None
            self._comments_attempted.add(issue_num)
            try:
                from issuesmith.andon import trusted_andon_comments

                fetched = list(client.get_issue_comments(issue_num))
                trust = trusted_andon_comments(client, issue_num, fetched)
                if not trust.trust_blocked:
                    self.comments[issue_num] = list(trust.comments)
            except Exception:
                logger.debug(
                    "observe: failed to read comments for issue #%s",
                    issue_num,
                    exc_info=True,
                )
        return self.comments.get(issue_num)


def _live_request_issues(snapshot: "QueueSnapshot") -> set[int]:
    """Issues that still have at least one active queue request (any phase)."""
    return {req.issue for req in snapshot.active_requests}


def _redispatched_after(
    snapshot: "QueueSnapshot",
    issue: int,
    failed_at: datetime | None,
) -> bool:
    """True when an in_flight row was dispatched after the failed-task marker mtime."""
    if failed_at is None:
        return False
    for entry in snapshot.in_flight:
        if not isinstance(entry, dict):
            continue
        if entry.get("issue") != issue:
            continue
        dispatched_raw = entry.get("dispatched_at")
        if not dispatched_raw:
            continue
        dispatched = _parse_issue_time(str(dispatched_raw))
        if dispatched is None:
            continue
        if dispatched > failed_at:
            return True
    return False


def _issue_awaits_redispatch(
    snapshot: "QueueSnapshot",
    issue: int,
    failed_at: datetime | None,
) -> bool:
    if issue in _live_request_issues(snapshot):
        return True
    return _redispatched_after(snapshot, issue, failed_at)


def _failed_marker_time(
    config: "IssuesmithConfig",
    failed_uuid: str,
) -> datetime | None:
    if not failed_uuid:
        return None
    done_dir, _, _ = _done_dir_paths(config)
    return _marker_mtime(done_dir / failed_uuid)


def _hold_dag_terminated(
    events: list[ObserveEvent],
    snapshot: "QueueSnapshot",
    config: "IssuesmithConfig",
) -> list[ObserveEvent]:
    """Suppress or drop dag_terminated events while a redispatch is in progress (#9361)."""
    held: list[ObserveEvent] = []
    for event in events:
        if not isinstance(event, DagTerminatedEvent):
            held.append(event)
            continue
        if event.namespace != "":
            held.append(event)
            continue

        failed_at: datetime | None = None
        if event.failed_at:
            failed_at = _parse_issue_time(event.failed_at)
        if failed_at is None and event.failed_uuid:
            failed_at = _failed_marker_time(config, event.failed_uuid)
        if not _issue_awaits_redispatch(snapshot, event.issue, failed_at):
            held.append(event)
            continue

        if event.mark_seen and event.issue_state == "OPEN":
            held.append(dataclass_replace(event, suppress_andon=True))
            continue
        if event.mark_seen:
            held.append(event)
            continue
    return held


def _observed_issues(snapshot: "QueueSnapshot") -> list[int]:
    """in_flight issues first (sorted), then queued-only issues (sorted)."""
    in_flight = {
        entry["issue"]
        for entry in snapshot.in_flight
        if isinstance(entry, dict) and isinstance(entry.get("issue"), int)
    }
    queued = _live_request_issues(snapshot) - in_flight
    return sorted(in_flight) + sorted(queued)


def _prefetch_into(
    snapshot: "QueueSnapshot",
    client: "ForgePort",
    obs_snapshot: ObserveSnapshot,
) -> None:
    """Fetch every observed issue once into an existing cache."""
    for issue_num in _observed_issues(snapshot):
        obs_snapshot.get_issue(client, issue_num, reserve=1)


def _as_obs_snapshot(obs_snapshot: "ObserveSnapshot | int") -> ObserveSnapshot:
    """Accept a bare ``max_api_calls`` budget (direct detector calls) as an empty cache."""
    if isinstance(obs_snapshot, ObserveSnapshot):
        return obs_snapshot
    return ObserveSnapshot(max_api_calls=obs_snapshot)


def observe(
    snapshot: "QueueSnapshot",
    client: "ForgePort",
    config: "IssuesmithConfig",
    *,
    metrics_path: Path | None = None,
    now: datetime | None = None,
    github_api_low: bool | None = None,
) -> list[ObserveEvent]:
    """Collect pipeline events.

    ``github_api_low=True`` runs the reduced mode: no forge calls, only ``dag_terminated``
    (in_flight candidates, local DAG state), ``orphan_exec`` (#3769) and the local
    ``main_red`` / ``main_green`` state file (#3664). ``None`` (default)
    derives it from audit.jsonl via :func:`github_api_status` when ``api_brake`` is enabled
    — the only side effect of observe(), persisting the low/recovered notification flag.
    With ``api_brake`` disabled, ``None`` behaves as ``False`` and observe() is read-only.
    """
    if now is None:
        now = datetime.now(timezone.utc)

    transition_events: list[ObserveEvent] = []
    if github_api_low is None:
        github_api_low, transition_events = github_api_status(config, now)

    dag_states = load_dag_states(
        config.paths.exec_jsonl,
        config.paths.done_dir,
        config.paths.done_dir.parent / "running",
    )

    from issuesmith.metrics_rework import load_jsonl

    answer_rows = load_jsonl(metrics_path or config.paths.metrics)

    if github_api_low:
        reduced: list[ObserveEvent] = []
        reduced.extend(
            _detect_dag_terminated_local(snapshot, config, dag_states, answer_rows)
        )
        reduced.extend(_detect_orphan_exec(snapshot, config, dag_states))
        reduced.extend(_detect_main_health(snapshot, config))
        reduced.extend(transition_events)
        return _enrich_dag_terminated_events(
            _hold_dag_terminated(reduced, snapshot, config),
            config,
        )

    obs = config.observe
    events: list[ObserveEvent] = []

    events.extend(
        _detect_stall(snapshot, config, now, obs.stall_minutes),
    )
    events.extend(_detect_task_timeout(snapshot, now, obs.task_timeout_minutes))
    events.extend(_detect_orphan_exec(snapshot, config, dag_states))
    obs_snapshot = ObserveSnapshot(max_api_calls=obs.max_api_calls)
    events.extend(
        _detect_failure_marks(
            snapshot,
            client,
            config,
            obs_snapshot,
            now,
            metrics_path or config.paths.metrics,
        ),
    )
    events.extend(
        _detect_unstarted_tasks(snapshot, client, config, obs_snapshot, now),
    )
    _prefetch_into(snapshot, client, obs_snapshot)
    events.extend(_detect_dag_terminated_sync(snapshot, config, dag_states, answer_rows))
    events.extend(_detect_label_drift(snapshot, client, config, obs_snapshot))
    events.extend(_detect_chain_halted(snapshot))
    events.extend(_detect_systemic_failure(
        snapshot,
        config,
        metrics_path=metrics_path,
        window_minutes=obs.systemic_window_minutes,
        min_issues=obs.systemic_min_issues,
        now=now,
    ))
    events.extend(_detect_all_engines_paused(config))
    events.extend(_detect_main_health(snapshot, config))
    events.extend(transition_events)

    return _enrich_dag_terminated_events(
        _hold_dag_terminated(events, snapshot, config),
        config,
    )


def github_api_status(
    config: "IssuesmithConfig", now: datetime,
) -> tuple[bool, list[ObserveEvent]]:
    """Return ``(github_api_low, transition_events)`` for the api_brake (#3769).

    ``GitHubApiLowEvent`` is emitted on every call while the allowance is low (level-triggered,
    so the open andon stays listed); ``GitHubApiRecoveredEvent`` only on the call where the
    flag in quota-gate.json ``resources.github_api_notified`` changes from low to not low.
    Disabled brake → ``(False, [])`` without I/O.
    """
    from issuesmith.config import ApiBrakeConfig
    from issuesmith.quota_gate import (
        is_github_api_low,
        read_github_api_state,
        write_github_api_notified,
    )

    brake = getattr(config, "api_brake", None) or ApiBrakeConfig()
    if not brake.enabled:
        return False, []

    state = read_github_api_state(config.paths.exec_jsonl.parent / "audit.jsonl")
    low = is_github_api_low(state, brake.min_remaining, now)
    try:
        changed = write_github_api_notified(config.paths.quota_state, low)
    except (OSError, ValueError):
        logger.warning(
            "observe: failed to persist github_api_notified at %s; "
            "ensure the path is writable",
            config.paths.quota_state,
            exc_info=True,
        )
        changed = False
    if low and state is not None:
        return low, [GitHubApiLowEvent(remaining=state.remaining)]
    if not changed:
        return low, []
    return low, [GitHubApiRecoveredEvent()]


# ---------------------------------------------------------------------------
# Detectors
# ---------------------------------------------------------------------------


def _detect_stall(
    snapshot: "QueueSnapshot",
    config: "IssuesmithConfig",
    now: datetime,
    stall_minutes: int,
) -> list[ObserveEvent]:
    events: list[ObserveEvent] = []
    phase_by_issue = _active_phase_by_issue(snapshot)

    for entry in snapshot.in_flight:
        if not isinstance(entry, dict):
            continue
        issue = entry.get("issue")
        if not isinstance(issue, int):
            continue
        dispatched_raw = entry.get("dispatched_at")
        if not dispatched_raw:
            continue
        try:
            dispatched = datetime.fromisoformat(str(dispatched_raw))
        except ValueError:
            continue
        if dispatched.tzinfo is None:
            dispatched = dispatched.replace(tzinfo=timezone.utc)
        elapsed_min = int((now.timestamp() - dispatched.timestamp()) / 60)
        if elapsed_min >= stall_minutes:
            if issue in phase_by_issue:
                phase = phase_by_issue[issue]
            else:
                entry_phase = entry.get("phase")
                if isinstance(entry_phase, str) and entry_phase:
                    phase = entry_phase
                else:
                    phase = _role_to_phase(entry.get("role", ""), config)
            events.append(IssueStallEvent(issue=issue, phase=phase, minutes=elapsed_min))

    return events


def _detect_task_timeout(
    snapshot: "QueueSnapshot",
    now: datetime,
    task_timeout_minutes: int,
) -> list[ObserveEvent]:
    events: list[ObserveEvent] = []
    for entry in snapshot.in_flight:
        if not isinstance(entry, dict):
            continue
        uuid_val = str(entry.get("uuid") or "")
        dispatched_raw = entry.get("dispatched_at")
        if not dispatched_raw or not uuid_val:
            continue
        try:
            dispatched = datetime.fromisoformat(str(dispatched_raw))
        except ValueError:
            continue
        if dispatched.tzinfo is None:
            dispatched = dispatched.replace(tzinfo=timezone.utc)
        elapsed_min = int((now.timestamp() - dispatched.timestamp()) / 60)
        if elapsed_min >= task_timeout_minutes:
            events.append(TaskTimeoutEvent(uuid=uuid_val, elapsed=elapsed_min))
    return events


def _workflow_key_prefixes(config: "IssuesmithConfig") -> set[str]:
    prefixes = set(main_workflow_heads(config))
    for wf in config.observe.workflows:
        prefixes.add(wf.name)
    return prefixes


def _workflow_name_from_key(idempotency_key: str, prefixes: set[str]) -> str | None:
    head = workflow_from_exec_key(idempotency_key)
    return head if head in prefixes else None


def _detect_orphan_exec(
    snapshot: "QueueSnapshot",
    config: "IssuesmithConfig",
    dag_states: "dict | None" = None,
) -> list[ObserveEvent]:
    from issuesmith.observe.dag_state import DagState, load_dag_states

    exec_path = config.paths.exec_jsonl
    done_dir = config.paths.done_dir
    running_dir = config.paths.done_dir.parent / "running"
    if not exec_path.exists():
        return []

    in_flight_issues = {
        entry.get("issue")
        for entry in snapshot.in_flight
        if isinstance(entry, dict) and isinstance(entry.get("issue"), int)
    }

    prefixes = _workflow_key_prefixes(config)
    external_dag_states: dict[str, dict[int, DagState]] = {}

    events: list[ObserveEvent] = []
    for row in read_jsonl(exec_path)[0]:
        idempotency_key = str(row.get("idempotency_key", ""))
        workflow_name = _workflow_name_from_key(idempotency_key, prefixes)
        if workflow_name is None:
            continue
        uuid_val = row.get("uuid")
        if not isinstance(uuid_val, str) or not uuid_val:
            continue
        if (done_dir / uuid_val).exists():
            continue
        issue = _issue_from_key(idempotency_key)
        if workflow_name in main_workflow_heads(config):
            if issue in in_flight_issues:
                continue
            if dag_states is not None and issue is not None:
                state = dag_states.get(issue)
                if isinstance(state, DagState) and state.status == "running":
                    continue
        else:
            if workflow_name not in external_dag_states:
                external_dag_states[workflow_name] = load_dag_states(
                    exec_path,
                    done_dir,
                    running_dir,
                    workflow=workflow_name,
                )
            ext_states = external_dag_states[workflow_name]
            if issue is not None:
                state = ext_states.get(issue)
                if isinstance(state, DagState) and state.status == "running":
                    continue
        events.append(OrphanExecEvent(uuid=uuid_val, issue=issue))

    return events


def _issue_from_key(key: str) -> int | None:
    """Return the issue number from ``<workflow>:<handler>:<issue>[:<generation>]``.

    Recovery / redispatch may append a generation suffix as a fourth ``:``-separated
    segment; the issue number is always the third segment, never the last one.
    """
    return issue_from_exec_key(key)


def _done_dir_paths(config: "IssuesmithConfig") -> tuple[Path, Path, Path]:
    done_dir = config.paths.done_dir
    parent = done_dir.parent
    return done_dir, parent / "running", parent / "quota-waiting"


def _marker_mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


_RESULT_REASON_MAX_LEN = 300


def _truncate_result_reason(reason: str) -> str:
    stripped = reason.strip()
    if len(stripped) > _RESULT_REASON_MAX_LEN:
        return stripped[:_RESULT_REASON_MAX_LEN]
    return stripped


def _result_reason(done_dir: Path, jobs_dir: Path, uuid: str) -> tuple[str, str]:
    """Return the failure code and reason text of a finished ghdag task."""
    from ghdag.pipeline import read_result

    from issuesmith.engine import failure_reason

    try:
        result = read_result(done_dir, jobs_dir, uuid)
    except OSError:
        return "", ""
    if result is None:
        return "", ""
    code = reason = ""
    if result.reply is not None and result.reply.status == "failed":
        code = result.reply.code or ""
        reason = result.reply.reason or ""
    reason = reason or failure_reason(result.body) or result.done
    return code, _truncate_result_reason(reason)


def _enrich_dag_terminated_events(
    events: list[ObserveEvent],
    config: "IssuesmithConfig",
) -> list[ObserveEvent]:
    enriched: list[ObserveEvent] = []
    jobs_dir = config.paths.exec_jsonl.parent
    for event in events:
        if isinstance(event, DagTerminatedEvent) and event.failed_uuid:
            result_code, result_reason_text = _result_reason(
                config.paths.done_dir,
                jobs_dir,
                event.failed_uuid,
            )
            event = dataclass_replace(
                event,
                result_code=result_code,
                result_reason=result_reason_text,
            )
        enriched.append(event)
    return enriched


def _done_first_line(done_dir: Path, uuid: str) -> str:
    path = done_dir / uuid
    if not path.exists():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    if not text:
        return ""
    return text.splitlines()[0].strip()


def _namespace_for_key(key: str, config: "IssuesmithConfig") -> str:
    head = key.split(":", 1)[0]
    for wf in config.observe.workflows:
        if head == wf.name:
            return wf.label_namespace
    if head in main_workflow_heads(config):
        return ""
    return head


def _collect_failed_by_namespace(
    config: "IssuesmithConfig",
):
    from issuesmith.observe.dag_state import DagState, load_dag_states

    done_dir, running_dir, _ = _done_dir_paths(config)
    exec_path = config.paths.exec_jsonl
    rows: list[tuple[str, int, DagState]] = []
    main = load_dag_states(exec_path, done_dir, running_dir)
    for issue, state in main.items():
        if isinstance(state, DagState) and state.status == "failed":
            rows.append((config.label_namespace, issue, state))
    for wf in config.observe.workflows:
        wf_states = load_dag_states(
            exec_path, done_dir, running_dir, workflow=wf.name,
        )
        for issue, state in wf_states.items():
            if isinstance(state, DagState) and state.status == "failed":
                rows.append((wf.label_namespace, issue, state))
    return rows


def _known_exec_uuids(config: "IssuesmithConfig") -> set[str]:
    exec_path = config.paths.exec_jsonl
    if not exec_path.exists():
        return set()
    prefixes = _workflow_key_prefixes(config)
    uuids: set[str] = set()
    for row in read_jsonl(exec_path)[0]:
        key = str(row.get("idempotency_key", ""))
        if _workflow_name_from_key(key, prefixes) is None:
            continue
        uuid = row.get("uuid")
        if isinstance(uuid, str) and uuid:
            uuids.add(uuid)
    return uuids


def _parse_issue_time(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _task_started_at(
    metrics_rows: list[dict],
    task_uuid: str,
    before: datetime,
) -> datetime | None:
    latest: datetime | None = None
    for row in metrics_rows:
        if str(row.get("event", "")) != "step_started":
            continue
        if str(row.get("parent_uuid", "")) != task_uuid:
            continue
        ts = _parse_issue_time(row.get("ts"))
        if ts is None or ts > before:
            continue
        if latest is None or ts > latest:
            latest = ts
    return latest


def _pipeline_andon_during_task(
    comments: list[dict],
    started_at: datetime | None,
    failed_at: datetime,
    timeout_minutes: int,
) -> str | None:
    from issuesmith.andon import from_comment

    if started_at is not None:
        window_start = started_at
    else:
        window_start = failed_at - timedelta(minutes=timeout_minutes)
    window_end = failed_at + timedelta(minutes=5)
    for comment in comments:
        body = str(comment.get("body") or "")
        parsed = from_comment(body)
        if parsed is None or parsed.step == "observe":
            continue
        created = _parse_issue_time(comment.get("created_at"))
        if created is None:
            continue
        if window_start <= created <= window_end:
            return parsed.id
    return None


def _answer_ending_task(
    issue: int,
    metrics_rows: list[dict],
    comments: list[dict] | None,
    started_at: datetime | None,
    failed_at: datetime,
    timeout_minutes: int,
) -> str | None:
    from issuesmith.andon import answer_ends_run, answer_from_comment

    if started_at is not None:
        window_start = started_at
    else:
        window_start = failed_at - timedelta(minutes=timeout_minutes)
    window_end = failed_at + timedelta(minutes=5)
    for row in metrics_rows:
        if str(row.get("event", "")) != "andon_answered":
            continue
        try:
            if int(row.get("issue", "")) != issue:
                continue
        except (TypeError, ValueError):
            continue
        if not answer_ends_run(row.get("action")):
            continue
        ts = _parse_issue_time(row.get("ts"))
        if ts is None or not (window_start <= ts <= window_end):
            continue
        andon_id = str(row.get("andon_id") or "")
        if andon_id:
            return andon_id
    for comment in comments or []:
        parsed = answer_from_comment(str(comment.get("body") or ""))
        if parsed is None or not answer_ends_run(parsed[1]):
            continue
        created = _parse_issue_time(comment.get("created_at"))
        if created is None or not (window_start <= created <= window_end):
            continue
        return parsed[0]
    return None


def _closed_reason(issue_data: dict | None) -> str | None:
    if issue_data is None:
        return None
    if str(issue_data.get("state", "")).upper() != "CLOSED":
        return None
    reason = issue_data.get("state_reason")
    if reason is None or reason == "":
        return "completed"
    return str(reason).casefold()


def _detect_failure_marks(
    snapshot: "QueueSnapshot",
    client: "ForgePort",
    config: "IssuesmithConfig",
    obs_snapshot: ObserveSnapshot,
    now: datetime,
    metrics_path: Path,
) -> list[ObserveEvent]:
    from issuesmith.metrics_rework import load_jsonl
    from issuesmith.observe.dag_state import DagState

    done_dir, _, _ = _done_dir_paths(config)
    watch_since = snapshot.observe_failure_watch_since
    seen = set(snapshot.observe_failure_seen)
    reopened = set(snapshot.observe_reopened)
    failed_rows = _collect_failed_by_namespace(config)

    if watch_since is None:
        uuids = tuple(
            st.failed_uuid
            for _ns, _issue, st in failed_rows
            if st.failed_uuid
        )
        return [
            ObserveFailureWatchSeedEvent(
                watch_since=now.isoformat(),
                failed_uuids=uuids,
            )
        ]

    try:
        since_dt = datetime.fromisoformat(watch_since)
    except ValueError:
        since_dt = now
    if since_dt.tzinfo is None:
        since_dt = since_dt.replace(tzinfo=timezone.utc)

    stale = seen - _known_exec_uuids(config)
    events: list[ObserveEvent] = []
    if stale:
        events.append(ObserveLedgerPatchEvent(seen_remove=tuple(sorted(stale))))

    metrics_rows: list[dict] | None = None
    for _wf_ns, issue, st in sorted(failed_rows, key=lambda r: (r[1], r[0])):
        if not isinstance(st, DagState) or not st.failed_uuid:
            continue
        marker = done_dir / st.failed_uuid
        mtime = _marker_mtime(marker)
        if st.failed_uuid in seen:
            continue
        if mtime is None or mtime < since_dt:
            continue

        issue_data = obs_snapshot.get_issue(client, issue, reserve=1)
        if issue_data is None:
            continue
        comments = obs_snapshot.get_issue_comments(client, issue)
        if comments is None:
            continue

        failed_at = mtime.isoformat()
        result_line = _done_first_line(done_dir, st.failed_uuid)
        state_upper = str(issue_data.get("state", "OPEN")).upper()
        state_reason = issue_data.get("state_reason")
        closed_at = issue_data.get("closed_at")
        if not closed_at:
            closed_at = "unknown"

        recorded = (
            snapshot.issue_phases.get(issue)
            if issue in snapshot.issue_phases
            else None
        )
        from issuesmith.projection import issue_progress
        from issuesmith.queue_decision import label_names

        progress = issue_progress(label_names(issue_data), recorded, config)
        phase = ""
        for ph in config.phases:
            if progress.status(ph.name) == "running":
                phase = ph.name
                break
        namespace = _namespace_for_key(st.key, config)
        from issuesmith.task_failure import failure_details_from_comments

        failure_class, stderr_tail = failure_details_from_comments(
            comments, st.failed_uuid
        )

        event = DagTerminatedEvent(
            issue=issue,
            key=st.key,
            phase=phase,
            failed_step=st.failed_step,
            failed_uuid=st.failed_uuid,
            result_path=st.failed_result_path,
            namespace=namespace,
            result_first_line=result_line,
            failed_at=failed_at,
            failure_class=failure_class,
            stderr_tail=stderr_tail,
            issue_state=state_upper,
            state_reason=str(state_reason) if state_reason is not None else None,
            closed_at=str(closed_at) if closed_at else None,
            mark_seen=True,
        )

        if metrics_rows is None:
            metrics_rows = load_jsonl(metrics_path)
        started_at = _task_started_at(metrics_rows, st.failed_uuid, mtime)
        suppressed_by = _pipeline_andon_during_task(
            comments,
            started_at,
            mtime,
            config.observe.task_timeout_minutes,
        )
        if suppressed_by is not None:
            event = dataclass_replace(
                event,
                suppress_andon=True,
                suppressed_by=suppressed_by,
            )
            events.append(event)
            continue

        answered_by = _answer_ending_task(
            issue,
            metrics_rows,
            comments,
            started_at,
            mtime,
            config.observe.task_timeout_minutes,
        )
        if answered_by is not None:
            events.append(
                dataclass_replace(
                    event, suppress_andon=True, suppressed_by=answered_by
                )
            )
            continue

        if state_upper == "CLOSED":
            reason = _closed_reason(issue_data)
            guard_key = f"{issue}:{st.failed_step}"
            if reason == "not_planned":
                events.append(dataclass_replace(event, not_planned=True))
                continue
            if guard_key in reopened:
                events.append(dataclass_replace(event, reopen_guard=True))
                continue
            if reason in (None, "completed"):
                events.append(dataclass_replace(event, needs_reopen=True))
                continue

        events.append(event)

    return events


def dataclass_replace(obj: DagTerminatedEvent, **changes: Any) -> DagTerminatedEvent:
    from dataclasses import replace

    return replace(obj, **changes)


def _detect_dag_terminated_sync(
    snapshot: "QueueSnapshot",
    config: "IssuesmithConfig",
    dag_states: dict,
    metrics_rows: list[dict],
) -> list[ObserveEvent]:
    seen = set(snapshot.observe_failure_seen)
    if not seen:
        return []
    done_dir, _, _ = _done_dir_paths(config)
    events: list[ObserveEvent] = []
    for _wf_ns, issue, st in _collect_failed_by_namespace(config):
        if st.failed_uuid not in seen or st.status != "failed":
            continue
        namespace = _namespace_for_key(st.key, config)
        event = DagTerminatedEvent(
            issue=issue,
            key=st.key,
            phase="",
            failed_step=st.failed_step,
            failed_uuid=st.failed_uuid,
            result_path=st.failed_result_path,
            namespace=namespace,
            sync_only=True,
        )
        answered_by = _answer_for_failed_task(
            issue, st.failed_uuid, done_dir, metrics_rows, config
        )
        if answered_by is not None:
            event = dataclass_replace(
                event, suppress_andon=True, suppressed_by=answered_by
            )
        events.append(event)
    return events


def _answer_for_failed_task(
    issue: int,
    failed_uuid: str,
    done_dir: Path,
    metrics_rows: list[dict],
    config: "IssuesmithConfig",
) -> str | None:
    if not failed_uuid:
        return None
    failed_at = _marker_mtime(done_dir / failed_uuid)
    if failed_at is None:
        return None
    started_at = _task_started_at(metrics_rows, failed_uuid, failed_at)
    return _answer_ending_task(
        issue,
        metrics_rows,
        None,
        started_at,
        failed_at,
        config.observe.task_timeout_minutes,
    )


def _row_step(row: dict) -> str:
    ann = row.get("annotations") or {}
    if isinstance(ann, dict) and ann.get("step_name"):
        return str(ann["step_name"])
    return str(row.get("uuid", ""))


def _row_engines(row: dict) -> tuple[str, ...]:
    """Engines a task may launch on: route candidates, else the row's own engine."""
    ann = row.get("annotations")
    route = ann.get("route") if isinstance(ann, dict) else None
    if isinstance(route, list) and route:
        engines: list[str] = []
        for entry in route:
            if not isinstance(entry, dict):
                continue
            name = entry.get("engine")
            if isinstance(name, str) and name and name not in engines:
                engines.append(name)
        return tuple(engines)
    engine = row.get("engine")
    if isinstance(engine, str) and engine:
        return (engine,)
    return ()


def _detect_unstarted_tasks(
    snapshot: "QueueSnapshot",
    client: "ForgePort",
    config: "IssuesmithConfig",
    obs_snapshot: ObserveSnapshot,
    now: datetime,
) -> list[ObserveEvent]:
    from ghdag.io import interpret_done, read_done_content

    if snapshot.observe_failure_watch_since is None:
        return []

    done_dir, running_dir, quota_dir = _done_dir_paths(config)
    exec_path = config.paths.exec_jsonl
    if not exec_path.exists():
        stale = tuple(uuid for uuid, _ts in snapshot.observe_unstarted_first_seen)
        if not stale:
            return []
        return [ObserveLedgerPatchEvent(unstarted_remove=stale)]
    prefixes = _workflow_key_prefixes(config)

    dag_rows: dict[tuple[str, int], list[dict]] = {}
    dag_last_key: dict[tuple[str, int], str] = {}
    for row in read_jsonl(exec_path)[0]:
        key = str(row.get("idempotency_key", ""))
        workflow = _workflow_name_from_key(key, prefixes)
        if workflow is None:
            continue
        issue = _issue_from_key(key)
        if issue is None:
            continue
        dag = (workflow, issue)
        dag_last_key[dag] = key
        dag_rows.setdefault(dag, []).append(row)

    first_seen_map = dict(snapshot.observe_unstarted_first_seen)
    ledger_sets: list[tuple[str, str]] = []
    ledger_remove: list[str] = []
    events: list[ObserveEvent] = []
    timeout = config.observe.task_timeout_minutes
    quota_snap: Any = None
    quota_read = False

    latest_uuids = {
        str(row.get("uuid", ""))
        for dag, rows in dag_rows.items()
        for row in rows
        if row.get("idempotency_key") == dag_last_key[dag]
        and str(row.get("uuid", ""))
    }
    ledger_remove.extend(sorted(set(first_seen_map) - latest_uuids))

    for dag in sorted(dag_rows):
        _workflow, issue = dag
        current_key = dag_last_key[dag]
        rows = [r for r in dag_rows[dag] if r.get("idempotency_key") == current_key]
        for row in rows:
            uuid = str(row.get("uuid", ""))
            if not uuid:
                continue
            has_done = (done_dir / uuid).exists()
            has_running = (running_dir / f"{uuid}.json").exists()
            has_quota = (quota_dir / f"{uuid}.json").exists()
            depends = row.get("depends") or []
            deps_ok = True
            if isinstance(depends, list):
                for dep in depends:
                    raw_dep = read_done_content(done_dir, str(dep))
                    if interpret_done(raw_dep) != "success":
                        deps_ok = False
                        break
            if has_done or has_running or has_quota or not deps_ok:
                if uuid in first_seen_map:
                    ledger_remove.append(uuid)
                continue
            row_engines = _row_engines(row)
            if row_engines:
                if not quota_read:
                    quota_read = True
                    quota_snap = _read_quota_snapshot(config, now)
                if quota_snap is not None and all(
                    _engine_is_paused(quota_snap.engines.get(e))
                    for e in row_engines
                ):
                    if uuid in first_seen_map:
                        ledger_remove.append(uuid)
                    continue
            if uuid not in first_seen_map:
                ledger_sets.append((uuid, now.isoformat()))
                first_seen_map[uuid] = now.isoformat()
                continue
            try:
                first_dt = datetime.fromisoformat(first_seen_map[uuid])
            except ValueError:
                continue
            if first_dt.tzinfo is None:
                first_dt = first_dt.replace(tzinfo=timezone.utc)
            elapsed = (now - first_dt).total_seconds() / 60
            if elapsed < timeout:
                continue
            namespace = _namespace_for_key(current_key, config)
            issue_data = obs_snapshot.get_issue(client, issue, reserve=1)
            if issue_data is None:
                continue
            state_upper = str(issue_data.get("state", "OPEN")).upper()
            closed_at = issue_data.get("closed_at") or "unknown"
            step = _row_step(row)
            ev = UnstartedTaskEvent(
                issue=issue,
                key=current_key,
                step=step,
                uuid=uuid,
                first_seen=first_seen_map[uuid],
                timeout_at=now.isoformat(),
                namespace=namespace,
                issue_state=state_upper,
                state_reason=issue_data.get("state_reason"),
                closed_at=str(closed_at),
            )
            if state_upper == "CLOSED":
                reason = _closed_reason(issue_data)
                guard_key = f"{issue}:{step}"
                if reason == "not_planned":
                    ledger_remove.append(uuid)
                    continue
                if guard_key in snapshot.observe_reopened:
                    ev = dataclass_replace_unstarted(ev, reopen_guard=True)
                elif reason in (None, "completed"):
                    ev = dataclass_replace_unstarted(ev, needs_reopen=True)
            events.append(ev)

    if ledger_sets or ledger_remove:
        events.insert(
            0,
            ObserveLedgerPatchEvent(
                unstarted_set=tuple(ledger_sets),
                unstarted_remove=tuple(ledger_remove),
            ),
        )
    return events


def _read_quota_snapshot(config: "IssuesmithConfig", now: datetime) -> Any:
    """Return the quota snapshot, or None (with one warning) when it cannot be read."""
    from ghdag import GhdagError
    from ghdag.quota import QuotaGate

    path = config.paths.quota_state
    try:
        return QuotaGate(state_path=path).snapshot(now=now)
    except (GhdagError, OSError) as exc:  # ConfigError is a GhdagError
        logger.warning(
            "cannot read quota state %s: %s; unstarted-task detection ignores "
            "engine pauses until the file is fixed",
            path,
            exc,
        )
        return None


def dataclass_replace_unstarted(obj: UnstartedTaskEvent, **changes: Any) -> UnstartedTaskEvent:
    from dataclasses import replace
    return replace(obj, **changes)


def _detect_dag_terminated_local(
    snapshot: "QueueSnapshot",
    config: "IssuesmithConfig",
    dag_states: "dict",
    metrics_rows: list[dict],
) -> list[ObserveEvent]:
    """API-free dag_terminated detection for the github_api_low reduced mode (#3769).

    Candidates are in_flight only (no ``list_issues``); ``phase`` is empty because the
    running label is not read from the forge.
    """
    from issuesmith.observe.dag_state import DagState

    candidates = sorted({
        entry["issue"]
        for entry in snapshot.in_flight
        if isinstance(entry, dict) and isinstance(entry.get("issue"), int)
    })
    done_dir, _, _ = _done_dir_paths(config)
    events: list[ObserveEvent] = []
    for issue_num in candidates:
        state = dag_states.get(issue_num)
        if not isinstance(state, DagState) or state.status != "failed":
            continue
        event = DagTerminatedEvent(
            issue=issue_num,
            key=state.key,
            phase="",
            failed_step=state.failed_step,
            failed_uuid=state.failed_uuid,
            result_path=state.failed_result_path,
        )
        answered_by = _answer_for_failed_task(
            issue_num, state.failed_uuid, done_dir, metrics_rows, config
        )
        if answered_by is not None:
            event = dataclass_replace(
                event, suppress_andon=True, suppressed_by=answered_by
            )
        events.append(event)
    return events


def _detect_label_drift(
    snapshot: "QueueSnapshot",
    client: "ForgePort",
    config: "IssuesmithConfig",
    obs_snapshot: "ObserveSnapshot | int",
) -> list[ObserveEvent]:
    from issuesmith.ops.labels import label_delta

    obs_snapshot = _as_obs_snapshot(obs_snapshot)
    events: list[ObserveEvent] = []
    queued_issues = _live_request_issues(snapshot)

    for issue_num in sorted(_observed_issues(snapshot)):
        issue = obs_snapshot.get_issue(client, issue_num)
        if issue is None:
            continue
        if str(issue.get("state", "")).upper() != "OPEN":
            continue

        current_labels = [
            lbl["name"] if isinstance(lbl, dict) else str(lbl)
            for lbl in issue.get("labels", [])
        ]
        recorded = (
            snapshot.issue_phases.get(issue_num)
            if issue_num in snapshot.issue_phases
            else None
        )
        to_add, to_remove = label_delta(
            current_labels,
            recorded,
            config,
            queued=issue_num in queued_issues,
        )
        if to_add or to_remove:
            events.append(LabelDriftEvent(
                issue=issue_num,
                add=tuple(to_add),
                remove=tuple(to_remove),
            ))

    return events


def _detect_chain_halted(snapshot: "QueueSnapshot") -> list[ObserveEvent]:
    events: list[ObserveEvent] = []
    for key, chain in snapshot.milestone_chains.items():
        if not isinstance(chain, dict):
            continue
        if chain.get("stage") == "halted":
            try:
                parent = int(key)
            except (ValueError, TypeError):
                continue
            reason = str(chain.get("halted_reason") or "")
            events.append(ChainHaltedEvent(parent=parent, reason=reason))
    return events


def _detect_systemic_failure(
    snapshot: "QueueSnapshot",
    config: "IssuesmithConfig",
    *,
    metrics_path: Path | None,
    window_minutes: int,
    min_issues: int,
    now: datetime,
) -> list[ObserveEvent]:
    path = metrics_path or config.paths.metrics
    if not path.exists():
        return []

    from ghdag.metrics import read_metrics_records

    cutoff = now.timestamp() - window_minutes * 60
    groups: dict[tuple[str, str], set[int]] = {}
    groups_no_template: dict[tuple[str, str], bool] = {}

    prefixes = _workflow_key_prefixes(config)
    exec_rows: dict[str, dict] = {}
    exec_path = config.paths.exec_jsonl
    if exec_path.exists():
        for row in read_jsonl(exec_path)[0]:
            uuid_val = row.get("uuid")
            if not isinstance(uuid_val, str) or not uuid_val:
                continue
            if _workflow_name_from_key(str(row.get("idempotency_key", "")), prefixes) is None:
                continue
            exec_rows[uuid_val] = row

    for record in read_metrics_records(path):
        if record.status not in ("failed", "timeout", "failure"):
            continue
        if record.failure_class is None or record.finished_at < cutoff:
            continue
        tags = record.additional_tags or {}
        failure_class = record.failure_class.value
        template = tags.get("template") or ""

        task_uuid = tags.get("parent_uuid") or record.uuid
        exec_row = exec_rows.get(task_uuid)
        step = ""
        issue_num: int | None = None
        if exec_row is not None:
            step = _row_step(exec_row)
            issue_num = _issue_from_key(str(exec_row.get("idempotency_key", "")))
        if issue_num is None:
            issue_num = issue_from_exec_key(record.correlation_id)
        if not step:
            continue

        key = (step, failure_class)
        if key not in groups:
            groups[key] = set()
            groups_no_template[key] = True

        if issue_num is not None:
            groups[key].add(issue_num)

        if template:
            groups_no_template[key] = False

    events: list[ObserveEvent] = []
    for (step, failure_class), issues in groups.items():
        if len(issues) >= min_issues and groups_no_template.get((step, failure_class), False):
            events.append(SystemicStepFailureEvent(
                step=step,
                failure_class=failure_class,
                issues=tuple(sorted(issues)),
            ))

    return events


def _detect_all_engines_paused(config: "IssuesmithConfig") -> list[ObserveEvent]:
    try:
        from ghdag.quota import QuotaGate
    except ImportError:
        return []

    try:
        quota_gate = QuotaGate(state_path=config.paths.quota_state)
        snap = quota_gate.snapshot()
    except Exception:
        return []

    paused_roles: list[str] = []
    for role, role_cfg in config.engines.items():
        role_engines = [engine for engine, _ in role_cfg.heavy]
        if not role_engines:
            continue
        all_paused = all(
            _engine_is_paused(snap.engines.get(engine)) for engine in role_engines
        )
        if all_paused:
            paused_roles.append(role)

    if paused_roles and len(paused_roles) == len(config.engines):
        return [AllEnginesPausedEvent(roles=tuple(sorted(paused_roles)))]

    return []


def _detect_main_health(
    snapshot: "QueueSnapshot", config: "IssuesmithConfig",
) -> list[ObserveEvent]:
    """Read the ``issuesmith main-health`` state file (#3664); no forge call, no test run.

    Red is reported on every tick (execute() deduplicates the andon); green only while the
    queue is still halted by ``main_red``, so it resumes that halt exactly once.
    """
    from issuesmith.config import MainHealthConfig
    from issuesmith.observe.main_health import load_state, state_path

    if not isinstance(getattr(config.observe, "main_health", None), MainHealthConfig):
        return []

    state = load_state(state_path(config))
    if state is None:
        return []
    if state.status == "red":
        return [MainRedEvent(sha=state.sha, reason=state.reason, failing=state.failing)]
    if any(block.kind == "main_red" for block in snapshot.blocks):
        return [MainGreenEvent(sha=state.sha)]
    return []


def _engine_is_paused(engine_state: Any) -> bool:
    if engine_state is None:
        return False
    return getattr(engine_state, "status", None) == "paused"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _active_phase_by_issue(snapshot: "QueueSnapshot") -> dict[int, str]:
    result: dict[int, str] = {}
    for req in snapshot.active_requests:
        result[req.issue] = req.phase
    return result


def _role_to_phase(role: str, config: "IssuesmithConfig") -> str:
    for phase in config.phases:
        if phase.role == role:
            return phase.name
    return role
