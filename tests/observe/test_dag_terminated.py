"""Tests for DagTerminatedEvent detection, evaluate, and execute.

Failure marks are the entry point (refs #8073); in_flight is retained (nexus #4137).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith.andon import list_open
from issuesmith.config import get_config, reset_config_cache
from issuesmith.observe.dag_state import DagState
from issuesmith.observe.events import DagTerminatedEvent
from issuesmith.observe.policy import (
    AndonAction,
    ObserveLedgerPatchAction,
    RemoveRunningLabelAction,
    evaluate,
    execute,
)
from issuesmith.queue_store import QueueStore
from issuesmith.task_failure import format_record

_NOW = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / 'issuesmith.yaml'
    cfg_path.write_text(yaml.safe_dump({'repo': 'example/repo'}), encoding='utf-8')
    monkeypatch.setenv('ISSUESMITH_CONFIG', str(cfg_path))
    monkeypatch.setenv('GHDAG_FORGE', 'local')
    monkeypatch.setenv('GHDAG_FORGE_ROOT', str(tmp_path / 'forge'))
    reset_config_cache()
    store = QueueStore(queue_path=tmp_path / 'q.jsonl', state_path=tmp_path / 'state.json', lock_path=tmp_path / 'q.lock')
    client = get_forge()
    yield (store, client, tmp_path)
    reset_config_cache()

def _make_dirs(tmp_path: Path):
    done_dir = tmp_path / 'done'
    done_dir.mkdir(exist_ok=True)
    running_dir = tmp_path / 'running'
    running_dir.mkdir(exist_ok=True)
    return (done_dir, running_dir)

def _dag_failed_states(issue_num: int) -> dict[int, DagState]:
    """Return dag_states dict representing a failed DAG for the given issue."""
    key = f'issuesmith:impl:{issue_num}'
    return {issue_num: DagState(issue=issue_num, key=key, status='failed', failed_step='p2', failed_uuid='p2', failed_result_path='/jobs/done/p2')}

def _dag_running_states(issue_num: int) -> dict[int, DagState]:
    key = f'issuesmith:impl:{issue_num}'
    return {issue_num: DagState(issue=issue_num, key=key, status='running')}

def test_observe_releases_failed_dag_from_done_markers(env):
    """observe() with real exec.jsonl and done markers releases a failed DAG."""
    from dataclasses import replace

    from issuesmith.observe import observe
    store, client, tmp_path = env
    cfg = get_config()
    ns = cfg.label_namespace
    done_dir, _running_dir = _make_dirs(tmp_path)
    exec_path = tmp_path / 'exec.jsonl'
    issue_num = client.issue_create('title6', 'body')
    client.issue_update(issue_num, labels_add=[f'{ns}:draft-done', f'{ns}:develop-running'])
    seed_time = _NOW
    store.add_in_flight(issue_num, 'claude', role='implementation')
    _set_in_flight_dispatched_at(store, issue_num, seed_time)
    key = f'issuesmith:impl:{issue_num}'
    patched_cfg = replace(cfg, paths=replace(cfg.paths, exec_jsonl=exec_path, done_dir=done_dir))
    exec_path.write_text('', encoding='utf-8')
    seed_evts = observe(store.snapshot(), client, patched_cfg, now=seed_time)
    execute(evaluate(seed_evts, cfg.observe), store, sinks=[], client=client)
    fail_time = seed_time + timedelta(seconds=5)
    rows = [{'uuid': 'u-p1', 'idempotency_key': key, 'depends': [], 'annotations': {'step_name': 'p1'}}, {'uuid': 'u-p2', 'idempotency_key': key, 'depends': ['u-p1'], 'annotations': {'step_name': 'p2'}}]
    exec_path.write_text(''.join((json.dumps(r) + '\n' for r in rows)), encoding='utf-8')
    (done_dir / 'u-p1').write_text('0', encoding='utf-8')
    (done_dir / 'u-p2').write_text('1', encoding='utf-8')
    os.utime(done_dir / 'u-p2', (fail_time.timestamp(), fail_time.timestamp()))

    def _tick(now: datetime):
        evts = [
            e
            for e in observe(store.snapshot(), client, patched_cfg, now=now)
            if isinstance(e, DagTerminatedEvent)
        ]
        execute(evaluate(evts, cfg.observe), store, sinks=[], client=client)
        return evts
    evts = _tick(fail_time + timedelta(seconds=5))
    assert len([e for e in evts if e.failed_step == 'p2' and not e.sync_only]) == 1
    main = next(e for e in evts if e.failed_step == 'p2' and not e.sync_only)
    assert main.phase == 'develop'
    assert any((e.get('issue') == issue_num for e in store.snapshot().in_flight)), 'in_flight must be retained after DagTerminatedEvent (nexus #4137)'
    labels_after = {lbl['name'] if isinstance(lbl, dict) else str(lbl) for lbl in client.issue_get(issue_num, fields=['labels']).get('labels', [])}
    assert f'{ns}:develop-running' not in labels_after
    assert f'{ns}:develop-ready' not in labels_after
    assert f'{ns}:draft-done' in labels_after
    assert len(list_open(client)) == 1
    comments_first = client.get_issue_comments(issue_num)
    second_evts = _tick(fail_time + timedelta(seconds=10))
    assert any(isinstance(e, DagTerminatedEvent) for e in second_evts)
    assert len(client.get_issue_comments(issue_num)) == len(comments_first)


def _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, when):
    from dataclasses import replace

    from issuesmith.observe import observe

    patched = replace(cfg, paths=replace(cfg.paths, exec_jsonl=exec_path, done_dir=done_dir))
    evts = observe(store.snapshot(), client, patched, now=when)
    execute(evaluate(evts, cfg.observe), store, sinks=[], client=client)
    return patched


def _write_impl_failure(exec_path, done_dir, issue: int, failed_uuid: str, when: datetime):
    key = f"issuesmith:impl:{issue}"
    rows = [
        {"uuid": "u-p1", "idempotency_key": key, "depends": [], "annotations": {"step_name": "p1"}},
        {
            "uuid": failed_uuid,
            "idempotency_key": key,
            "depends": ["u-p1"],
            "annotations": {"step_name": "p2"},
        },
    ]
    exec_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (done_dir / "u-p1").write_text("0", encoding="utf-8")
    (done_dir / failed_uuid).write_text("1", encoding="utf-8")
    os.utime(done_dir / failed_uuid, (when.timestamp(), when.timestamp()))


def test_failure_mark_detection_uses_latest_matching_record(env):
    """Refs #8076 AC5."""
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("records", "body")
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    failed_uuid = "u2"
    _write_impl_failure(exec_path, done_dir, issue, failed_uuid, fail_time)
    client.issue_comment(
        issue,
        format_record(
            task_uuid="other",
            step="p0",
            returncode=1,
            failure_class="ENGINE_ERROR",
            stderr_tail="other",
        ),
    )
    client.issue_comment(
        issue,
        format_record(
            task_uuid=failed_uuid,
            step="p1",
            returncode=1,
            failure_class="ENGINE_ERROR",
            stderr_tail="older",
        ),
    )
    client.issue_comment(
        issue,
        format_record(
            task_uuid=failed_uuid,
            step="p2",
            returncode=124,
            failure_class="TIMEOUT",
            stderr_tail="newest",
        ),
    )
    evts = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
        if isinstance(e, DagTerminatedEvent) and not e.sync_only
    ]
    assert len(evts) == 1
    assert evts[0].failure_class == "TIMEOUT"
    assert evts[0].stderr_tail == "newest"


def test_failure_mark_detection_without_record_keeps_empty_fields(env):
    """Refs #8076 AC6."""
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    ns = cfg.label_namespace
    issue = client.issue_create("no record", "body")
    client.issue_update(issue, labels_add=[f"{ns}:develop-running"])
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    _write_impl_failure(exec_path, done_dir, issue, "u-miss", fail_time)
    evts = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
        if isinstance(e, DagTerminatedEvent) and not e.sync_only
    ]
    assert len(evts) == 1
    assert evts[0].failure_class == ""
    assert evts[0].stderr_tail == ""
    execute(evaluate(evts, cfg.observe), store, sinks=[], client=client)
    labels = {
        lbl["name"] if isinstance(lbl, dict) else str(lbl)
        for lbl in client.issue_get(issue, fields=["labels"]).get("labels", [])
    }
    assert f"{ns}:develop-running" not in labels
    assert len(list_open(client)) == 1


def test_failure_mark_detection_fetches_comments_once_per_issue(env, monkeypatch):
    """Refs #8076 AC7."""
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("comment budget", "body")
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    _write_impl_failure(exec_path, done_dir, issue, "u-once", fail_time)
    client.issue_comment(
        issue,
        format_record(
            task_uuid="u-once",
            step="p2",
            returncode=1,
            failure_class="TIMEOUT",
            stderr_tail="tail",
        ),
    )
    original = client.get_issue_comments
    calls = {"n": 0}

    def _counting(num: int):
        calls["n"] += 1
        return original(num)

    monkeypatch.setattr(client, "get_issue_comments", _counting)
    observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
    assert calls["n"] == 1


def _set_in_flight_dispatched_at(
    store: QueueStore,
    issue: int,
    when: datetime,
) -> None:
    state = json.loads(store.state_path.read_text(encoding="utf-8"))
    for entry in state.get("in_flight") or []:
        if entry.get("issue") == issue:
            entry["dispatched_at"] = when.isoformat()
    store.state_path.write_text(json.dumps(state), encoding="utf-8")


def _enqueue_issue(store: QueueStore, issue: int, *, phase: str = "develop") -> str:
    result = store.enqueue(
        issue=issue,
        phase=phase,
        source="skill",
        actor_kind="human",
        priority="normal",
        requested_by=["observer"],
        requested_at=_NOW.isoformat(),
    )
    assert result.created
    return result.request_id


def test_sync_dag_terminated_skips_issue_with_queued_request(env):
    """Refs #9052 AC1: sync detector stays quiet while a queue request is active."""
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("queued sync", "body")
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    failed_uuid = "u-sync"
    _write_impl_failure(exec_path, done_dir, issue, failed_uuid, fail_time)
    first = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
        if isinstance(e, DagTerminatedEvent) and not e.sync_only
    ]
    assert len(first) == 1
    execute(evaluate(first, cfg.observe), store, sinks=[], client=client)
    _enqueue_issue(store, issue)
    second = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=10))
        if isinstance(e, DagTerminatedEvent) and e.sync_only
    ]
    assert second == []


def test_reduced_dag_terminated_skips_issue_with_queued_request(env, monkeypatch):
    """Refs #9052 AC2: reduced-mode detector skips issues waiting in the queue."""
    from dataclasses import replace

    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("queued reduced", "body")
    store.add_in_flight(issue, "claude", role="implementation")
    key = f"issuesmith:impl:{issue}"
    exec_path.write_text(
        json.dumps({"uuid": "u1", "idempotency_key": key, "depends": []}) + "\n",
        encoding="utf-8",
    )
    patched = replace(cfg, paths=replace(cfg.paths, exec_jsonl=exec_path, done_dir=done_dir))
    monkeypatch.setattr(
        "issuesmith.observe.load_dag_states",
        lambda *_a, **_k: _dag_failed_states(issue),
    )
    _enqueue_issue(store, issue)
    events = observe(
        store.snapshot(),
        client,
        patched,
        now=_NOW,
        github_api_low=True,
    )
    assert not any(isinstance(e, DagTerminatedEvent) for e in events)


def test_failure_mark_suppresses_andon_while_request_is_queued(env):
    """Refs #9052 AC3: first failure is seen but no monitor andon while queued."""
    from issuesmith.andon import list_open
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    ns = cfg.label_namespace
    issue = client.issue_create("suppress while queued", "body")
    client.issue_update(issue, labels_add=[f"{ns}:develop-running"])
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    _enqueue_issue(store, issue, phase="develop")
    fail_time = seed_time + timedelta(seconds=5)
    _write_impl_failure(exec_path, done_dir, issue, "u-held", fail_time)
    events = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
        if isinstance(e, DagTerminatedEvent) and not e.sync_only
    ]
    assert len(events) == 1
    assert events[0].suppress_andon
    execute(evaluate(events, cfg.observe), store, sinks=[], client=client)
    assert not list_open(client)
    assert "u-held" in store.snapshot().observe_failure_seen


def test_sync_dag_terminated_resumes_after_request_leaves_queue(env):
    """Refs #9052 AC4: sync andon path returns once the queue request is gone."""
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("sync after dequeue", "body")
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    failed_uuid = "u-return"
    _write_impl_failure(exec_path, done_dir, issue, failed_uuid, fail_time)
    first = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
        if isinstance(e, DagTerminatedEvent) and not e.sync_only
    ]
    execute(evaluate(first, cfg.observe), store, sinks=[], client=client)
    request_id = _enqueue_issue(store, issue)
    assert not [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=8))
        if isinstance(e, DagTerminatedEvent) and e.sync_only
    ]
    store.complete(request_id, "cancelled")
    after = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=12))
        if isinstance(e, DagTerminatedEvent) and e.sync_only
    ]
    assert len(after) == 1


_RESULT_TASK_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def _write_done_marker(done_dir: Path, uuid: str, first_line: str) -> None:
    done_dir.mkdir(parents=True, exist_ok=True)
    (done_dir / uuid).write_text(first_line + "\n", encoding="utf-8")


def _write_jobs_result(jobs_dir: Path, uuid: str, body: str) -> None:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    name = f"20260101120000-shell-result-{uuid}.md"
    (jobs_dir / name).write_text(body, encoding="utf-8")


def test_observe_exposes_failure_code_and_reason_from_result_file(env):
    """Refs #9808 AC1."""
    from issuesmith.observe import observe

    store, client, wt = env
    done_dir, _running = _make_dirs(wt)
    exec_path = wt / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("result reason", "body")
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, wt, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    failed_uuid = _RESULT_TASK_UUID
    _write_impl_failure(exec_path, done_dir, issue, failed_uuid, fail_time)
    _write_done_marker(done_dir, failed_uuid, "1")
    _write_jobs_result(
        exec_path.parent,
        failed_uuid,
        "build failed\n"
        "REASON: no bump commit\n"
        "\n"
        "```ghdag\n"
        "status: failed\n"
        "code: PIN_FAILED\n"
        "```\n",
    )
    evts = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
        if isinstance(e, DagTerminatedEvent) and not e.sync_only
    ]
    assert len(evts) == 1
    assert evts[0].result_code == "PIN_FAILED"
    assert evts[0].result_reason == "REASON: no bump commit"


def test_result_reason_prefers_reply_block_over_body(tmp_path):
    """Refs #9808 AC2."""
    from issuesmith.observe import _result_reason

    done_dir = tmp_path / "done"
    jobs_dir = tmp_path / "jobs"
    done_dir.mkdir()
    uuid = _RESULT_TASK_UUID
    _write_done_marker(done_dir, uuid, "1")
    _write_jobs_result(
        jobs_dir,
        uuid,
        "REASON: other\n"
        "\n"
        "```ghdag\n"
        "status: failed\n"
        "code: IMPL\n"
        "reason: tests broke\n"
        "```\n",
    )
    assert _result_reason(done_dir, jobs_dir, uuid) == ("IMPL", "tests broke")


def test_result_reason_uses_last_non_empty_body_line(tmp_path):
    """Refs #9808 AC3."""
    from issuesmith.observe import _result_reason

    done_dir = tmp_path / "done"
    jobs_dir = tmp_path / "jobs"
    done_dir.mkdir()
    uuid = _RESULT_TASK_UUID
    _write_done_marker(done_dir, uuid, "1")
    _write_jobs_result(jobs_dir, uuid, "checking...\nFound 3 errors in 2 files\n\n")
    assert _result_reason(done_dir, jobs_dir, uuid) == ("", "Found 3 errors in 2 files")


def test_result_reason_truncates_long_body_to_300_chars(tmp_path):
    """Refs #9808 AC4."""
    from issuesmith.observe import _result_reason

    done_dir = tmp_path / "done"
    jobs_dir = tmp_path / "jobs"
    done_dir.mkdir()
    uuid = _RESULT_TASK_UUID
    _write_done_marker(done_dir, uuid, "1")
    _write_jobs_result(jobs_dir, uuid, "x" * 400 + "\n")
    assert _result_reason(done_dir, jobs_dir, uuid) == ("", "x" * 300)


def test_result_reason_falls_back_to_done_marker_without_result_file(tmp_path):
    """Refs #9808 AC5."""
    from issuesmith.observe import _result_reason

    done_dir = tmp_path / "done"
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    uuid = _RESULT_TASK_UUID
    _write_done_marker(done_dir, uuid, "DEP_FAILED")
    assert _result_reason(done_dir, jobs_dir, uuid) == ("", "DEP_FAILED")


def test_result_reason_returns_empty_when_done_marker_missing(tmp_path):
    """Refs #9808 AC6."""
    from issuesmith.observe import _result_reason

    done_dir = tmp_path / "done"
    jobs_dir = tmp_path / "jobs"
    done_dir.mkdir()
    jobs_dir.mkdir()
    uuid = _RESULT_TASK_UUID
    assert _result_reason(done_dir, jobs_dir, uuid) == ("", "")


def test_sync_dag_terminated_holds_issue_redispatched_after_failure(env):
    """Refs sumipan/nexus#9361 AC1."""
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("sync hold redispatch", "body")
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    failed_uuid = "u-hold-sync"
    _write_impl_failure(exec_path, done_dir, issue, failed_uuid, fail_time)
    first = observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
    execute(evaluate(first, cfg.observe), store, sinks=[], client=client)
    redispatch_time = fail_time + timedelta(seconds=10)
    store.add_in_flight(issue, "claude", role="implementation")
    _set_in_flight_dispatched_at(store, issue, redispatch_time)
    tick_time = redispatch_time + timedelta(seconds=5)
    second = observe(store.snapshot(), client, patched, now=tick_time)
    assert not any(
        isinstance(e, DagTerminatedEvent) and e.issue == issue for e in second
    )
    actions = evaluate(second, cfg.observe)
    assert not any(isinstance(a, AndonAction) for a in actions)
    assert not any(isinstance(a, RemoveRunningLabelAction) for a in actions)


def test_sync_dag_terminated_still_fires_when_dispatch_predates_failure(env):
    """Refs sumipan/nexus#9361 AC2."""
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("sync old dispatch", "body")
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    failed_uuid = "u-old-sync"
    store.add_in_flight(issue, "claude", role="implementation")
    _set_in_flight_dispatched_at(store, issue, seed_time)
    _write_impl_failure(exec_path, done_dir, issue, failed_uuid, fail_time)
    first = observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=5))
    execute(evaluate(first, cfg.observe), store, sinks=[], client=client)
    second = [
        e
        for e in observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=10))
        if isinstance(e, DagTerminatedEvent) and e.sync_only
    ]
    assert len(second) == 1
    actions = evaluate(second, cfg.observe)
    assert any(isinstance(a, RemoveRunningLabelAction) for a in actions)
    assert any(
        isinstance(a, AndonAction) and a.key.startswith("dag_terminated:")
        for a in actions
    )


def test_reduced_dag_terminated_holds_issue_redispatched_after_failure(env, monkeypatch):
    """Refs sumipan/nexus#9361 AC3."""
    from dataclasses import replace

    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    issue = client.issue_create("reduced hold", "body")
    key = f"issuesmith:impl:{issue}"
    fail_time = _NOW + timedelta(seconds=5)
    failed_uuid = "u-reduced-hold"
    exec_path.write_text(
        json.dumps({"uuid": failed_uuid, "idempotency_key": key, "depends": []}) + "\n",
        encoding="utf-8",
    )
    (done_dir / failed_uuid).write_text("1", encoding="utf-8")
    os.utime(done_dir / failed_uuid, (fail_time.timestamp(), fail_time.timestamp()))
    patched = replace(cfg, paths=replace(cfg.paths, exec_jsonl=exec_path, done_dir=done_dir))
    monkeypatch.setattr(
        "issuesmith.observe.load_dag_states",
        lambda *_a, **_k: {
            issue: DagState(
                issue=issue,
                key=key,
                status="failed",
                failed_step="p2",
                failed_uuid=failed_uuid,
                failed_result_path=str(done_dir / failed_uuid),
            )
        },
    )
    store.add_in_flight(issue, "claude", role="implementation")
    _set_in_flight_dispatched_at(store, issue, fail_time + timedelta(seconds=10))
    events = observe(
        store.snapshot(),
        client,
        patched,
        now=fail_time + timedelta(seconds=20),
        github_api_low=True,
    )
    assert not any(isinstance(e, DagTerminatedEvent) and e.issue == issue for e in events)


def test_failure_mark_redispatched_after_failure_marks_seen_without_andon(env):
    """Refs sumipan/nexus#9361 AC4."""
    from issuesmith.observe import observe

    store, client, tmp_path = env
    done_dir, _running = _make_dirs(tmp_path)
    exec_path = tmp_path / "exec.jsonl"
    cfg = get_config()
    ns = cfg.label_namespace
    issue = client.issue_create("mark seen hold", "body")
    client.issue_update(issue, labels_add=[f"{ns}:develop-running"])
    seed_time = _NOW
    patched = _seed_failure_watch(store, client, cfg, exec_path, done_dir, tmp_path, seed_time)
    fail_time = seed_time + timedelta(seconds=5)
    failed_uuid = "u-mark-hold"
    _write_impl_failure(exec_path, done_dir, issue, failed_uuid, fail_time)
    store.add_in_flight(issue, "claude", role="implementation")
    _set_in_flight_dispatched_at(store, issue, fail_time + timedelta(seconds=10))
    evts = observe(store.snapshot(), client, patched, now=fail_time + timedelta(seconds=15))
    dag = [
        e
        for e in evts
        if isinstance(e, DagTerminatedEvent) and not e.sync_only
    ]
    assert len(dag) == 1
    assert dag[0].suppress_andon
    assert dag[0].mark_seen
    actions = evaluate(dag, cfg.observe)
    assert actions
    assert all(isinstance(a, ObserveLedgerPatchAction) for a in actions)
    assert not any(isinstance(a, AndonAction) for a in actions)


def test_dag_terminated_copy_shares_step_incident(env, monkeypatch):
    """Refs #10377 AC2."""
    from issuesmith.andon import Andon, raise_step_andon
    from issuesmith.config import ObserveConfig, get_config

    store, client, _tmp_path = env
    task_uuid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    monkeypatch.setenv("GHDAG_TASK_UUID", task_uuid)
    cfg = get_config()
    metrics = cfg.paths.metrics
    issue = client.issue_create("shared incident", "body")
    from unittest.mock import patch

    from issuesmith.andon import answer

    step_id = f"issuesmith:{issue}:p1:0"
    raise_step_andon(
        client,
        Andon(
            id=step_id,
            kind="blocked",
            issue=issue,
            step="p1",
            summary="step stop",
            facts={"failed_step": "p1", "trigger": "step"},
        ),
        metrics_path=metrics,
    )
    shared = f"task:{task_uuid}"
    with patch("issuesmith.andon._call_resume_hook", return_value=None):
        answer(client, step_id, "resume_from_p1", metrics_path=metrics)
    event = DagTerminatedEvent(
        issue=issue,
        key=f"issuesmith:impl:{issue}",
        failed_step="p1",
        failed_uuid=task_uuid,
        namespace=cfg.label_namespace,
    )
    execute(evaluate([event], ObserveConfig()), store, sinks=[], client=client)
    raised = [
        json.loads(line)
        for line in metrics.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("event") == "andon_raised"
    ]
    assert len(raised) >= 2
    assert raised[-2]["incident"] == shared
    assert raised[-1]["incident"] == shared

    other_uuid = "bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    issue_v = client.issue_create("other uuid", "body")
    event_v = DagTerminatedEvent(
        issue=issue_v,
        key=f"issuesmith:impl:{issue_v}",
        failed_step="p1",
        failed_uuid=other_uuid,
        namespace=cfg.label_namespace,
    )
    execute(evaluate([event_v], ObserveConfig()), store, sinks=[], client=client)
    last = json.loads(metrics.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert last["event"] == "andon_raised"
    assert last["incident"] == f"task:{other_uuid}"
