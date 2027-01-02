"""Behaviour tests for the pipeline-level detectors of ``observe()``.

Covers paused engines, label drift, halted chains, base-branch health, redispatch
handling of known failures, the GitHub API brake and systemic step failures.
All state lives under ``tmp_path``; the forge is the local one.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from ghdag.forge import LocalForge
from ghdag.quota import QuotaGate

from issuesmith import config as config_mod
from issuesmith.config import IssuesmithConfig, get_config
from issuesmith.contract import PHASE_STATUSES
from issuesmith.observe import github_api_status, observe
from issuesmith.observe.events import (
    AllEnginesPausedEvent,
    ChainHaltedEvent,
    DagTerminatedEvent,
    GitHubApiLowEvent,
    GitHubApiRecoveredEvent,
    LabelDriftEvent,
    MainGreenEvent,
    MainRedEvent,
    SystemicStepFailureEvent,
)
from issuesmith.observe.main_health import state_path
from issuesmith.queue_store import QueueBlock, QueueRequest, QueueSnapshot

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
FAR_FUTURE = datetime(2999, 1, 1, tzinfo=timezone.utc)
KEY = "issuesmith:impl:12:3"

EXTRA_CONFIG = """
observe:
  main_health:
    worktree: main-health-worktree
    command: "true"
api_brake:
  enabled: true
  min_remaining: 50
"""


@pytest.fixture(autouse=True)
def _local_forge(local_forge_root: Path) -> None:
    pass


@pytest.fixture
def config(tmp_config: Path) -> IssuesmithConfig:
    tmp_config.write_text(tmp_config.read_text() + EXTRA_CONFIG)
    config_mod.reset_config_cache()
    return get_config()


@pytest.fixture
def forge(tmp_path: Path) -> LocalForge:
    return LocalForge(tmp_path / "forge")


class _RecordingClient:
    """Forge stand-in whose every method records the call and raises."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        def _call(*args, **kwargs):
            self.calls.append(name)
            raise RuntimeError(f"forge call not expected: {name}")

        return _call


def _snapshot(**kw) -> QueueSnapshot:
    base = dict(
        schema_version=1,
        revision=1,
        active_order=[],
        completed_request_ids=[],
        last_triaged_revision=0,
        halt=False,
        halt_reason=None,
        requests={},
    )
    base.update(kw)
    return QueueSnapshot(**base)


def _request(issue: int, phase: str) -> QueueRequest:
    return QueueRequest(
        request_id=f"r{issue}",
        issue=issue,
        phase=phase,
        source="test",
        actor_kind="human",
        priority="normal",
        requested_at=NOW.isoformat(),
        requested_by=("tester",),
    )


def _events(events, cls) -> list:
    return [e for e in events if isinstance(e, cls)]


# --- all engines paused -----------------------------------------------------


def _pause(config: IssuesmithConfig, engines: set[str]) -> None:
    gate = QuotaGate(state_path=config.paths.quota_state)
    for engine in sorted(engines):
        gate.report(
            engine=engine,
            status="paused",
            observed_at=NOW,
            resume_at=FAR_FUTURE,
            reason="quota",
        )


def _engines_of(config: IssuesmithConfig, roles) -> set[str]:
    return {engine for role in roles for engine, _ in config.engines[role].heavy}


def test_all_engines_paused_lists_every_role(config: IssuesmithConfig) -> None:
    _pause(config, _engines_of(config, config.engines))

    events = observe(_snapshot(), _RecordingClient(), config, now=NOW, github_api_low=False)

    (event,) = _events(events, AllEnginesPausedEvent)
    assert event.roles == tuple(sorted(config.engines))


def test_no_paused_event_while_a_role_has_an_engine_available(
    config: IssuesmithConfig,
) -> None:
    role = sorted(config.engines)[-1]
    keep = _engines_of(config, [role])
    _pause(config, _engines_of(config, config.engines) - keep)

    events = observe(_snapshot(), _RecordingClient(), config, now=NOW, github_api_low=False)

    assert _events(events, AllEnginesPausedEvent) == []


# --- label drift ------------------------------------------------------------


def _phase_label(config: IssuesmithConfig, phase: str, status: str) -> str:
    assert status in PHASE_STATUSES
    return f"{config.label_namespace}:{phase}-{status}"


def _drift_events(config, forge, issue, recorded):
    snap = _snapshot(
        in_flight=[{"issue": issue, "dispatched_at": NOW.isoformat()}],
        issue_phases={issue: recorded},
    )
    events = observe(snap, forge, config, now=NOW, github_api_low=False)
    return _events(events, LabelDriftEvent)


def test_label_drift_reports_labels_to_add_and_remove(
    config: IssuesmithConfig, forge: LocalForge
) -> None:
    phase = config.phases[0].name
    ready = _phase_label(config, phase, "ready")
    running = _phase_label(config, phase, "running")
    issue = forge.issue_create("t", "b", labels=[ready])

    (event,) = _drift_events(config, forge, issue, {phase: "running"})

    assert event.issue == issue
    assert event.add == (running,)
    assert event.remove == (ready,)


def test_label_drift_ignores_closed_and_agreeing_issues(
    config: IssuesmithConfig, forge: LocalForge
) -> None:
    phase = config.phases[0].name
    ready = _phase_label(config, phase, "ready")
    running = _phase_label(config, phase, "running")
    agreeing = forge.issue_create("t", "b", labels=[running])
    closed = forge.issue_create("t", "b", labels=[ready])
    forge.issue_close(closed)
    snap = _snapshot(
        in_flight=[
            {"issue": agreeing, "dispatched_at": NOW.isoformat()},
            {"issue": closed, "dispatched_at": NOW.isoformat()},
        ],
        issue_phases={agreeing: {phase: "running"}, closed: {phase: "running"}},
    )

    events = observe(snap, forge, config, now=NOW, github_api_low=False)

    assert _events(events, LabelDriftEvent) == []


# --- halted chains ----------------------------------------------------------


def test_halted_milestone_chain_reports_parent_and_reason(
    config: IssuesmithConfig,
) -> None:
    snap = _snapshot(
        milestone_chains={
            "40": {"stage": "halted", "halted_reason": "child failed"},
            "41": {"stage": "running"},
        }
    )

    events = observe(snap, _RecordingClient(), config, now=NOW, github_api_low=False)

    assert _events(events, ChainHaltedEvent) == [
        ChainHaltedEvent(parent=40, reason="child failed")
    ]


# --- base-branch health -----------------------------------------------------


def _write_health(config: IssuesmithConfig, status: str) -> None:
    path = state_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "sha": "abc123",
                "status": status,
                "reason": "tests failed",
                "failing": ["tests/test_a.py::test_x"],
                "checked_at": NOW.isoformat(),
            }
        )
    )


def _main_block() -> QueueBlock:
    return QueueBlock(
        scope="all", kind="main_red", reason="red", until=None, set_by="observe"
    )


def test_red_base_branch_is_reported_on_every_call_without_forge_calls(
    config: IssuesmithConfig,
) -> None:
    _write_health(config, "red")
    client = _RecordingClient()

    first = observe(_snapshot(), client, config, now=NOW, github_api_low=True)
    second = observe(_snapshot(), client, config, now=NOW, github_api_low=True)

    expected = MainRedEvent(
        sha="abc123", reason="tests failed", failing=("tests/test_a.py::test_x",)
    )
    assert _events(first, MainRedEvent) == [expected]
    assert _events(second, MainRedEvent) == [expected]
    assert client.calls == []


def test_green_base_branch_is_reported_only_while_the_queue_is_blocked(
    config: IssuesmithConfig,
) -> None:
    _write_health(config, "green")
    client = _RecordingClient()

    unblocked = observe(_snapshot(), client, config, now=NOW, github_api_low=True)
    blocked = observe(
        _snapshot(blocks=(_main_block(),)), client, config, now=NOW, github_api_low=True
    )

    assert _events(unblocked, MainGreenEvent) == []
    assert _events(blocked, MainGreenEvent) == [MainGreenEvent(sha="abc123")]
    assert client.calls == []


# --- redispatch handling of known failures ----------------------------------


def _write_failed_dag(config: IssuesmithConfig) -> Path:
    exec_path = config.paths.exec_jsonl
    done = config.paths.done_dir
    exec_path.parent.mkdir(parents=True, exist_ok=True)
    done.mkdir(parents=True, exist_ok=True)
    exec_path.write_text(
        json.dumps(
            {"idempotency_key": KEY, "uuid": "u1", "annotations": {"step_name": "impl"}}
        )
        + "\n"
    )
    marker = done / "u1"
    marker.write_text("1\n")
    return marker


def _sync_events(config, forge, **snapshot_fields) -> list[DagTerminatedEvent]:
    snap = _snapshot(observe_failure_seen=("u1",), **snapshot_fields)
    events = observe(snap, forge, config, now=NOW, github_api_low=False)
    return [e for e in _events(events, DagTerminatedEvent) if e.sync_only]


def test_seen_failure_is_reported_as_sync_only(
    config: IssuesmithConfig, forge: LocalForge
) -> None:
    _write_failed_dag(config)

    (event,) = _sync_events(config, forge)

    assert event.issue == 12
    assert event.failed_uuid == "u1"


def test_seen_failure_is_held_while_the_issue_has_a_queued_request(
    config: IssuesmithConfig, forge: LocalForge
) -> None:
    _write_failed_dag(config)
    request = _request(12, config.phases[0].name)

    found = _sync_events(
        config, forge, requests={request.request_id: request}, active_order=[request.request_id]
    )

    assert found == []


def test_seen_failure_is_held_after_a_later_redispatch_only(
    config: IssuesmithConfig, forge: LocalForge
) -> None:
    marker = _write_failed_dag(config)
    failed_at = datetime.fromtimestamp(marker.stat().st_mtime, tz=timezone.utc)

    later = {"issue": 12, "dispatched_at": (failed_at + timedelta(hours=1)).isoformat()}
    earlier = {"issue": 12, "dispatched_at": (failed_at - timedelta(hours=1)).isoformat()}

    assert _sync_events(config, forge, in_flight=[later]) == []
    assert len(_sync_events(config, forge, in_flight=[earlier])) == 1


def _write_reject_answer(config: IssuesmithConfig, marker: Path) -> None:
    failed_at = datetime.fromtimestamp(marker.stat().st_mtime, tz=timezone.utc)
    row = {
        "event": "andon_answered",
        "andon_id": "andon:12:impl:1",
        "issue": 12,
        "action": "reject",
        "ts": (failed_at - timedelta(minutes=1)).isoformat(),
    }
    config.paths.metrics.parent.mkdir(parents=True, exist_ok=True)
    config.paths.metrics.write_text(json.dumps(row) + "\n")


def test_seen_failure_after_a_reject_answer_is_suppressed(
    config: IssuesmithConfig, forge: LocalForge
) -> None:
    _write_reject_answer(config, _write_failed_dag(config))

    (event,) = _sync_events(config, forge)

    assert event.suppress_andon is True
    assert event.suppressed_by == "andon:12:impl:1"


def test_reduced_mode_failure_after_a_reject_answer_is_suppressed(
    config: IssuesmithConfig, forge: LocalForge
) -> None:
    _write_reject_answer(config, _write_failed_dag(config))
    snap = _snapshot(in_flight=[{"issue": 12, "dispatched_at": NOW.isoformat()}])

    events = observe(snap, forge, config, now=NOW, github_api_low=True)

    (event,) = _events(events, DagTerminatedEvent)
    assert event.suppress_andon is True
    assert event.suppressed_by == "andon:12:impl:1"


# --- GitHub API brake -------------------------------------------------------


def _write_rate_limit(config: IssuesmithConfig, remaining: int) -> None:
    audit = config.paths.exec_jsonl.parent / "audit.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "event_type": "github_rate_limit",
        "remaining": remaining,
        "limit": 5000,
        "reset": int((NOW + timedelta(hours=1)).timestamp()),
        "timestamp": NOW.isoformat(),
    }
    with audit.open("a") as fh:
        fh.write(json.dumps(record) + "\n")


def test_low_api_allowance_runs_reduced_mode_and_reports_every_tick(
    config: IssuesmithConfig,
) -> None:
    low = config.api_brake.min_remaining - 1
    _write_rate_limit(config, low)
    snap = _snapshot(in_flight=[{"issue": 7, "dispatched_at": NOW.isoformat()}])
    client = _RecordingClient()

    first = observe(snap, client, config, now=NOW)
    second = observe(snap, client, config, now=NOW)

    assert _events(first, GitHubApiLowEvent) == [GitHubApiLowEvent(remaining=low)]
    assert _events(second, GitHubApiLowEvent) == [GitHubApiLowEvent(remaining=low)]
    assert client.calls == []


def test_recovered_api_allowance_notifies_once(config: IssuesmithConfig) -> None:
    _write_rate_limit(config, config.api_brake.min_remaining - 1)
    github_api_status(config, NOW)
    _write_rate_limit(config, config.api_brake.min_remaining + 1000)

    first = observe(_snapshot(), _RecordingClient(), config, now=NOW)
    second = observe(_snapshot(), _RecordingClient(), config, now=NOW)

    assert _events(first, GitHubApiRecoveredEvent) == [GitHubApiRecoveredEvent()]
    assert _events(second, GitHubApiRecoveredEvent) == []


def test_github_api_status_reports_low_state_every_call_and_recovery_once(
    config: IssuesmithConfig,
) -> None:
    low = config.api_brake.min_remaining - 1
    _write_rate_limit(config, low)

    is_low, events = github_api_status(config, NOW)
    again, repeated = github_api_status(config, NOW)

    assert is_low is True and again is True
    assert events == [GitHubApiLowEvent(remaining=low)]
    assert repeated == [GitHubApiLowEvent(remaining=low)]
    _write_rate_limit(config, config.api_brake.min_remaining + 1000)
    assert github_api_status(config, NOW)[1] == [GitHubApiRecoveredEvent()]
    assert github_api_status(config, NOW)[1] == []


# --- systemic step failures -------------------------------------------------


def _failure(
    issue: int,
    *,
    age_minutes: float = 1,
    step: str = "impl",
    failure_class: str = "TIMEOUT",
    template: str | None = None,
) -> tuple[dict, dict]:
    """Return ``(metrics kwargs, exec row)`` for one failed task."""
    finished = NOW - timedelta(minutes=age_minutes)
    task_uuid = f"task-{issue}"
    kwargs = {
        "role": "implementer",
        "engine": "claude",
        "model": "m",
        "template": template,
        "status": "failed",
        "started_at": finished.timestamp() - 10,
        "finished_at": finished.timestamp(),
        "usage": None,
        "failure_class": failure_class,
    }
    row = {
        "uuid": task_uuid,
        "idempotency_key": f"issuesmith:impl:{issue}:1",
        "annotations": {"step_name": step},
    }
    return kwargs, row


def _systemic(
    config, tmp_path, records, monkeypatch=None
) -> list[SystemicStepFailureEvent]:
    from ghdag.io import append_jsonl

    from issuesmith.engine import _record_task_metrics

    config.paths.metrics.parent.mkdir(parents=True, exist_ok=True)
    config.paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    for kwargs, row in records:
        mp = pytest.MonkeyPatch()
        try:
            mp.setenv("GHDAG_TASK_UUID", row["uuid"])
            _record_task_metrics(**kwargs)
        finally:
            mp.undo()
        append_jsonl(config.paths.exec_jsonl, row)
    events = observe(
        _snapshot(),
        _RecordingClient(),
        config,
        metrics_path=config.paths.metrics,
        now=NOW,
        github_api_low=False,
    )
    return _events(events, SystemicStepFailureEvent)


def _rows(items):
    return [_failure(*a, **kw) for a, kw in items]


def test_systemic_failure_lists_issues_failing_in_the_same_step_and_class(
    config: IssuesmithConfig, tmp_path: Path
) -> None:
    count = config.observe.systemic_min_issues
    records = [_failure(100 + i) for i in range(count)]

    (event,) = _systemic(config, tmp_path, records)

    assert event.step == "impl"
    assert event.failure_class == "TIMEOUT"
    assert event.issues == tuple(100 + i for i in range(count))


def test_systemic_failure_ignores_failures_older_than_the_window(
    config: IssuesmithConfig, tmp_path: Path
) -> None:
    count = config.observe.systemic_min_issues
    old = config.observe.systemic_window_minutes + 1
    records = [_failure(100 + i, age_minutes=old) for i in range(count)]

    assert _systemic(config, tmp_path, records) == []


def test_systemic_failure_ignores_failures_that_name_a_template(
    config: IssuesmithConfig, tmp_path: Path
) -> None:
    count = config.observe.systemic_min_issues
    records = [_failure(100 + i) for i in range(count)]
    records.append(_failure(100 + count, template="repair"))

    assert _systemic(config, tmp_path, records) == []


def test_systemic_failure_needs_the_configured_number_of_issues(
    config: IssuesmithConfig, tmp_path: Path
) -> None:
    count = config.observe.systemic_min_issues
    records = [_failure(100 + i) for i in range(count - 1)]

    assert _systemic(config, tmp_path, records) == []


def test_terminated_dag_is_reported_when_workflow_name_differs_from_namespace(
    tmp_path: Path, tmp_config: Path, local_forge_root: Path
) -> None:
    wf = tmp_path / "wf.yaml"
    wf.write_text("name: acme-flow\n", encoding="utf-8")
    data = yaml.safe_load(tmp_config.read_text())
    data["paths"] = {**(data.get("paths") or {}), "workflow": str(wf)}
    tmp_config.write_text(yaml.safe_dump(data))
    config_mod.reset_config_cache()
    config = get_config()
    assert config.workflow_name() != config.label_namespace

    forge = LocalForge(tmp_path / "forge")
    number = forge.issue_create("t", "b", labels=[])
    exec_path = config.paths.exec_jsonl
    exec_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.done_dir.mkdir(parents=True, exist_ok=True)
    exec_path.write_text(
        json.dumps(
            {
                "idempotency_key": f"{config.workflow_name()}:impl:{number}:1",
                "uuid": "u1",
                "annotations": {"step_name": "impl"},
            }
        )
        + "\n"
    )
    (config.paths.done_dir / "u1").write_text("1\n")

    from issuesmith.observe.dag_state import load_dag_states

    states = load_dag_states(
        exec_path, config.paths.done_dir, config.paths.done_dir.parent / "running"
    )
    assert states[number].status == "failed"

    events = observe(
        _snapshot(observe_failure_watch_since=(NOW - timedelta(days=1)).isoformat()),
        forge,
        config,
        now=NOW,
        github_api_low=False,
    )
    (event,) = [e for e in _events(events, DagTerminatedEvent)]
    assert event.issue == number
