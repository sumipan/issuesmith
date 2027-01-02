"""Task-level event detection in ``observe()``.

Each test drives the public ``observe`` entry point with a hand-built queue
snapshot, a local ghdag forge, and exec/done/running state under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from ghdag.io import mark_done

from issuesmith import config as config_mod
from issuesmith.andon import AndonRecord, _answer_comment, to_comment
from issuesmith.observe import observe
from issuesmith.observe.events import (
    DagTerminatedEvent,
    IssueStallEvent,
    ObserveLedgerPatchEvent,
    OrphanExecEvent,
    TaskTimeoutEvent,
    UnstartedTaskEvent,
)
from issuesmith.observe.policy import evaluate
from issuesmith.queue_store import QueueRequest, QueueSnapshot
from issuesmith.task_failure import format_record

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

FAILED_UUID = "00000000-0000-0000-0000-00000000000f"
DEP_UUID = "00000000-0000-0000-0000-0000000000d1"
TASK_UUID = "00000000-0000-0000-0000-0000000000a1"


def _minutes_ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    data.setdefault("paths", {}).update(
        {
            "exec_jsonl": str(jobs / "exec.jsonl"),
            "done_dir": str(jobs / "done"),
            "metrics": str(tmp_path / "metrics.jsonl"),
            "quota_state": str(jobs / "quota-gate.json"),
        }
    )
    tmp_config.write_text(yaml.safe_dump(data))
    config_mod.reset_config_cache()
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    from ghdag.forge import get_forge

    config = config_mod.load_config()
    forge = get_forge()
    issue = forge.issue_create("task events", "body")
    (jobs / "done").mkdir()
    (jobs / "running").mkdir()
    yield SimpleNamespace(
        config=config,
        forge=forge,
        issue=issue,
        jobs=jobs,
        done=jobs / "done",
        running=jobs / "running",
        exec_path=jobs / "exec.jsonl",
        quota_state=jobs / "quota-gate.json",
        monkeypatch=monkeypatch,
    )
    config_mod.reset_config_cache()


def _key(env, handler: str = "develop") -> str:
    return f"{env.config.label_namespace}:{handler}:{env.issue}"


def _add_row(
    env,
    uuid: str,
    *,
    step: str = "implement",
    depends=(),
    key=None,
    engine: str | None = None,
    route: list[str] | None = None,
) -> None:
    row = {
        "idempotency_key": key or _key(env),
        "uuid": uuid,
        "depends": list(depends),
        "annotations": {"step_name": step},
    }
    if engine is not None:
        row["engine"] = engine
    if route is not None:
        row["annotations"]["route"] = [
            {"engine": e, "command": "true"} for e in route
        ]
    with env.exec_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def _set_mtime(path: Path, when: datetime) -> None:
    os.utime(path, (when.timestamp(), when.timestamp()))


def _mark_failed(env, uuid: str, *, finished: datetime, first_line: str = "1") -> None:
    marker = env.done / uuid
    marker.write_text(first_line + "\n", encoding="utf-8")
    _set_mtime(marker, finished)


def _snapshot(
    *,
    in_flight=(),
    requests=(),
    watch_since: str | None = None,
    failure_seen=(),
    unstarted_first_seen=(),
) -> QueueSnapshot:
    return QueueSnapshot(
        schema_version=1,
        revision=1,
        active_order=[r.request_id for r in requests],
        completed_request_ids=[],
        last_triaged_revision=0,
        halt=False,
        halt_reason=None,
        requests={r.request_id: r for r in requests},
        in_flight=list(in_flight),
        observe_failure_watch_since=watch_since,
        observe_failure_seen=tuple(failure_seen),
        observe_unstarted_first_seen=tuple(unstarted_first_seen),
    )


def _request(issue: int) -> QueueRequest:
    return QueueRequest(
        request_id="req-1",
        issue=issue,
        phase="develop",
        source="test",
        actor_kind="human",
        priority="normal",
        requested_at=_minutes_ago(5).isoformat(),
        requested_by=("tester",),
    )


def _run(env, snapshot: QueueSnapshot) -> list:
    return observe(snapshot, env.forge, env.config, now=NOW, github_api_low=False)


def _of(events: list, cls: type) -> list:
    return [e for e in events if isinstance(e, cls)]


def _failure_comment(env, *, failure_class: str = "timeout", tail: str = "boom") -> None:
    env.forge.issue_comment(
        env.issue,
        format_record(
            task_uuid=FAILED_UUID,
            step="implement",
            returncode=1,
            failure_class=failure_class,
            stderr_tail=tail,
        ),
    )


def _failed_dag(env, *, finished: datetime | None = None) -> datetime:
    finished = finished or _minutes_ago(30)
    _add_row(env, FAILED_UUID, step="implement")
    _mark_failed(env, FAILED_UUID, finished=finished)
    return finished


def _watching(env) -> str:
    return _minutes_ago(60).isoformat()


def _new_failures(events: list) -> list[DagTerminatedEvent]:
    return [
        e
        for e in _of(events, DagTerminatedEvent)
        if e.failed_uuid == FAILED_UUID and not e.sync_only
    ]


# 1. DAG failure -----------------------------------------------------------


def test_dag_failure_reported_once_with_failure_comment_details(env):
    _failed_dag(env)
    _failure_comment(env, failure_class="timeout", tail="boom")

    events = _run(env, _snapshot(watch_since=_watching(env)))

    found = _new_failures(events)
    assert len(found) == 1
    event = found[0]
    assert event.issue == env.issue
    assert event.failed_step == "implement"
    assert event.failure_class == "timeout"
    assert event.stderr_tail == "boom"
    assert event.mark_seen is True

    again = _run(
        env,
        _snapshot(watch_since=_watching(env), failure_seen=(FAILED_UUID,)),
    )
    assert _new_failures(again) == []
    synced = [
        e
        for e in _of(again, DagTerminatedEvent)
        if e.failed_uuid == FAILED_UUID and e.sync_only
    ]
    assert [(e.issue, e.failed_step) for e in synced] == [(env.issue, "implement")]


def test_dag_failure_before_watch_start_is_not_reported(env):
    _failed_dag(env, finished=_minutes_ago(120))
    events = _run(env, _snapshot(watch_since=_watching(env)))
    assert _new_failures(events) == []


# 2. Redispatch hold -------------------------------------------------------


@pytest.mark.parametrize("how", ["in_flight_after_failure", "queued_request"])
def test_redispatch_suppresses_andon_for_open_issue(env, how):
    _failed_dag(env, finished=_minutes_ago(30))
    if how == "in_flight_after_failure":
        snapshot = _snapshot(
            watch_since=_watching(env),
            in_flight=[
                {
                    "issue": env.issue,
                    "uuid": TASK_UUID,
                    "phase": "develop",
                    "dispatched_at": _minutes_ago(10).isoformat(),
                }
            ],
        )
    else:
        snapshot = _snapshot(
            watch_since=_watching(env), requests=[_request(env.issue)]
        )

    found = _new_failures(_run(env, snapshot))

    assert len(found) == 1
    assert found[0].issue == env.issue
    assert found[0].suppress_andon is True


def test_dispatch_before_failure_does_not_hold(env):
    _failed_dag(env, finished=_minutes_ago(30))
    snapshot = _snapshot(
        watch_since=_watching(env),
        in_flight=[
            {
                "issue": env.issue,
                "uuid": TASK_UUID,
                "phase": "develop",
                "dispatched_at": _minutes_ago(50).isoformat(),
            }
        ],
    )
    found = _new_failures(_run(env, snapshot))
    assert len(found) == 1
    assert found[0].suppress_andon is False


# 3. Pipeline andon during the task ---------------------------------------


def test_pipeline_andon_inside_task_window_suppresses(env):
    _failed_dag(env, finished=_minutes_ago(30))
    env.monkeypatch.setattr(
        "ghdag.forge.local._utcnow", lambda: _stamp(_minutes_ago(35))
    )
    env.forge.issue_comment(
        env.issue,
        to_comment(
            AndonRecord(
                id="andon-1",
                kind="broken",
                issue=env.issue,
                step="implement",
                summary="stage failed",
            )
        ),
    )

    found = _new_failures(_run(env, _snapshot(watch_since=_watching(env))))

    assert len(found) == 1
    assert found[0].suppress_andon is True
    assert found[0].suppressed_by == "andon-1"


def test_andon_outside_task_window_does_not_suppress(env):
    _failed_dag(env, finished=_minutes_ago(30))
    window = env.config.observe.task_timeout_minutes
    env.monkeypatch.setattr(
        "ghdag.forge.local._utcnow", lambda: _stamp(_minutes_ago(30 + window + 30))
    )
    env.forge.issue_comment(
        env.issue,
        to_comment(
            AndonRecord(
                id="andon-old",
                kind="broken",
                issue=env.issue,
                step="implement",
                summary="old",
            )
        ),
    )

    found = _new_failures(_run(env, _snapshot(watch_since=_watching(env))))

    assert len(found) == 1
    assert found[0].suppress_andon is False
    assert found[0].suppressed_by == ""


# 3b. Answer that ended the task -------------------------------------------

ANSWERED_ID = "andon:645:implement:1"


def _answered_row(env, minutes_ago: float, action: str) -> None:
    row = {
        "event": "andon_answered",
        "andon_id": ANSWERED_ID,
        "issue": env.issue,
        "action": action,
        "ts": _minutes_ago(minutes_ago).isoformat(),
    }
    with env.config.paths.metrics.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def _step_started_row(env, minutes_ago: float) -> None:
    row = {
        "event": "step_started",
        "parent_uuid": FAILED_UUID,
        "ts": _minutes_ago(minutes_ago).isoformat(),
    }
    with env.config.paths.metrics.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


@pytest.mark.parametrize("action", ["reject", "resume", "widen:a.py"])
def test_answer_ending_the_task_suppresses(env, action):
    _failed_dag(env, finished=_minutes_ago(30))
    _answered_row(env, 31, action)

    found = _new_failures(_run(env, _snapshot(watch_since=_watching(env))))

    assert len(found) == 1
    assert found[0].suppress_andon is True
    assert found[0].suppressed_by == ANSWERED_ID
    actions = evaluate(found, env.config.observe)
    assert [a.seen_add for a in actions] == [(FAILED_UUID,)]


def test_answer_comment_alone_suppresses(env):
    _failed_dag(env, finished=_minutes_ago(30))
    env.monkeypatch.setattr(
        "ghdag.forge.local._utcnow", lambda: _stamp(_minutes_ago(31))
    )
    env.forge.issue_comment(
        env.issue, _answer_comment(ANSWERED_ID, "resume_from_implement", "someone")
    )

    found = _new_failures(_run(env, _snapshot(watch_since=_watching(env))))

    assert len(found) == 1
    assert found[0].suppress_andon is True
    assert found[0].suppressed_by == ANSWERED_ID


def test_task_started_after_the_answer_still_raises(env):
    _failed_dag(env, finished=_minutes_ago(30))
    _answered_row(env, 40, "reject")
    _step_started_row(env, 35)

    found = _new_failures(_run(env, _snapshot(watch_since=_watching(env))))

    assert len(found) == 1
    assert found[0].suppress_andon is False


def test_no_answer_still_raises(env):
    _failed_dag(env, finished=_minutes_ago(30))

    found = _new_failures(_run(env, _snapshot(watch_since=_watching(env))))

    assert found[0].suppress_andon is False


def test_auto_resolve_answer_does_not_suppress(env):
    _failed_dag(env, finished=_minutes_ago(30))
    _answered_row(env, 31, "auto-resolved: condition cleared")

    found = _new_failures(_run(env, _snapshot(watch_since=_watching(env))))

    assert found[0].suppress_andon is False


# 4. Unstarted task --------------------------------------------------------


def _unstarted_rows(env, *, dep_done: bool) -> None:
    _add_row(env, DEP_UUID, step="design")
    _add_row(env, TASK_UUID, step="implement", depends=[DEP_UUID])
    if dep_done:
        mark_done(env.done, DEP_UUID, 0)


def _ledger_sets(events: list) -> set[str]:
    return {
        uuid
        for e in _of(events, ObserveLedgerPatchEvent)
        for uuid, _ts in e.unstarted_set
    }


def test_unstarted_task_first_seen_then_reported_after_timeout(env):
    _unstarted_rows(env, dep_done=True)
    timeout = env.config.observe.task_timeout_minutes

    first = _run(env, _snapshot(watch_since=_watching(env)))
    assert TASK_UUID in _ledger_sets(first)
    assert _of(first, UnstartedTaskEvent) == []

    first_seen = _minutes_ago(timeout).isoformat()
    second = _run(
        env,
        _snapshot(
            watch_since=_watching(env),
            unstarted_first_seen=[(TASK_UUID, first_seen)],
        ),
    )
    found = [e for e in _of(second, UnstartedTaskEvent) if e.uuid == TASK_UUID]
    assert len(found) == 1
    assert found[0].issue == env.issue
    assert found[0].step == "implement"
    assert found[0].first_seen == first_seen


def test_unstarted_task_not_reported_before_timeout(env):
    _unstarted_rows(env, dep_done=True)
    timeout = env.config.observe.task_timeout_minutes
    events = _run(
        env,
        _snapshot(
            watch_since=_watching(env),
            unstarted_first_seen=[(TASK_UUID, _minutes_ago(timeout - 1).isoformat())],
        ),
    )
    assert [e for e in _of(events, UnstartedTaskEvent) if e.uuid == TASK_UUID] == []


def test_task_with_unfinished_dependency_is_not_unstarted(env):
    _unstarted_rows(env, dep_done=False)
    timeout = env.config.observe.task_timeout_minutes

    first = _run(env, _snapshot(watch_since=_watching(env)))
    assert TASK_UUID not in _ledger_sets(first)

    second = _run(
        env,
        _snapshot(
            watch_since=_watching(env),
            unstarted_first_seen=[(TASK_UUID, _minutes_ago(timeout).isoformat())],
        ),
    )
    assert [e for e in _of(second, UnstartedTaskEvent) if e.uuid == TASK_UUID] == []


def _pause(env, engine: str, *, resume_at: datetime | None = None) -> None:
    from ghdag.quota import QuotaGate

    QuotaGate(state_path=env.quota_state).report(
        engine=engine,
        status="paused",
        observed_at=_minutes_ago(5),
        resume_at=resume_at or NOW + timedelta(hours=1),
    )


def _run_timed_out(env):
    timeout = env.config.observe.task_timeout_minutes
    return _run(
        env,
        _snapshot(
            watch_since=_watching(env),
            unstarted_first_seen=[(TASK_UUID, _minutes_ago(timeout).isoformat())],
        ),
    )


def _unstarted_for_task(events) -> list:
    return [e for e in _of(events, UnstartedTaskEvent) if e.uuid == TASK_UUID]


def test_task_on_paused_engine_is_not_unstarted_and_leaves_ledger(env):
    _add_row(env, TASK_UUID, engine="claude")
    _pause(env, "claude")
    events = _run_timed_out(env)
    assert _unstarted_for_task(events) == []
    removed = {
        u for e in _of(events, ObserveLedgerPatchEvent) for u in e.unstarted_remove
    }
    assert TASK_UUID in removed


def test_task_on_paused_engine_is_not_added_to_ledger(env):
    _add_row(env, TASK_UUID, engine="claude")
    _pause(env, "claude")
    events = _run(env, _snapshot(watch_since=_watching(env)))
    assert TASK_UUID not in _ledger_sets(events)


def test_task_without_pause_is_reported(env):
    _add_row(env, TASK_UUID, engine="claude")
    assert len(_unstarted_for_task(_run_timed_out(env))) == 1


def test_pause_on_other_engine_does_not_suppress(env):
    _add_row(env, TASK_UUID, engine="claude")
    _pause(env, "codex")
    assert len(_unstarted_for_task(_run_timed_out(env))) == 1


def test_route_with_one_free_engine_is_reported(env):
    _add_row(env, TASK_UUID, route=["claude", "codex"])
    _pause(env, "claude")
    assert len(_unstarted_for_task(_run_timed_out(env))) == 1


def test_route_with_all_engines_paused_is_not_reported(env):
    _add_row(env, TASK_UUID, route=["claude", "codex"])
    _pause(env, "claude")
    _pause(env, "codex")
    assert _unstarted_for_task(_run_timed_out(env)) == []


def test_expired_pause_does_not_suppress(env):
    _add_row(env, TASK_UUID, engine="claude")
    _pause(env, "claude", resume_at=NOW - timedelta(minutes=1))
    assert len(_unstarted_for_task(_run_timed_out(env))) == 1


def test_corrupt_quota_state_does_not_suppress_and_warns(env, caplog):
    _add_row(env, TASK_UUID, engine="claude")
    env.quota_state.write_text("{not json", encoding="utf-8")
    with caplog.at_level("WARNING", logger="issuesmith.observe"):
        events = _run_timed_out(env)
    assert len(_unstarted_for_task(events)) == 1
    warnings = [r for r in caplog.records if str(env.quota_state) in r.getMessage()]
    assert len(warnings) == 1


# 5. Stall -----------------------------------------------------------------


@pytest.mark.parametrize("stalled", [True, False])
def test_stall_reported_at_threshold_only(env, stalled):
    stall = env.config.observe.stall_minutes
    age = stall if stalled else stall - 1
    snapshot = _snapshot(
        in_flight=[
            {
                "issue": env.issue,
                "phase": "develop",
                "dispatched_at": _minutes_ago(age).isoformat(),
            }
        ],
    )

    found = _of(_run(env, snapshot), IssueStallEvent)

    if stalled:
        assert len(found) == 1
        assert found[0].issue == env.issue
        assert found[0].phase == "develop"
        assert found[0].minutes == stall
    else:
        assert found == []


# 6. Task timeout ----------------------------------------------------------


@pytest.mark.parametrize("timed_out", [True, False])
def test_task_timeout_reported_at_threshold_only(env, timed_out):
    timeout = env.config.observe.task_timeout_minutes
    age = timeout if timed_out else timeout - 1
    snapshot = _snapshot(
        in_flight=[
            {
                "issue": env.issue,
                "uuid": TASK_UUID,
                "phase": "develop",
                "dispatched_at": _minutes_ago(age).isoformat(),
            }
        ],
    )

    found = _of(_run(env, snapshot), TaskTimeoutEvent)

    if timed_out:
        assert found == [TaskTimeoutEvent(uuid=TASK_UUID, elapsed=timeout)]
    else:
        assert found == []


# 7. Orphan exec -----------------------------------------------------------


def test_orphan_exec_reported_when_nothing_tracks_it(env):
    _add_row(env, TASK_UUID)

    found = _of(_run(env, _snapshot()), OrphanExecEvent)

    assert [(e.uuid, e.issue) for e in found] == [(TASK_UUID, env.issue)]


@pytest.mark.parametrize("tracked_by", ["done", "running", "in_flight"])
def test_exec_row_with_state_is_not_orphan(env, tracked_by):
    _add_row(env, TASK_UUID)
    in_flight = []
    if tracked_by == "done":
        mark_done(env.done, TASK_UUID, 0)
    elif tracked_by == "running":
        (env.running / f"{TASK_UUID}.json").write_text("{}", encoding="utf-8")
    else:
        in_flight = [
            {
                "issue": env.issue,
                "phase": "develop",
                "dispatched_at": _minutes_ago(1).isoformat(),
            }
        ]

    found = _of(_run(env, _snapshot(in_flight=in_flight)), OrphanExecEvent)

    assert [e for e in found if e.uuid == TASK_UUID] == []


# 8. Result enrichment -----------------------------------------------------


def test_failed_reply_code_and_reason_enrich_dag_terminated(env):
    _failed_dag(env)
    result = env.jobs / f"20260101110000-claude-result-{FAILED_UUID}.md"
    result.write_text(
        "partial output\n\n```ghdag\n"
        "status: failed\n"
        "code: TESTS_BROKEN\n"
        "reason: unit tests failed on main\n"
        "```\n",
        encoding="utf-8",
    )

    found = _new_failures(_run(env, _snapshot(watch_since=_watching(env))))

    assert len(found) == 1
    assert found[0].result_code == "TESTS_BROKEN"
    assert found[0].result_reason == "unit tests failed on main"
