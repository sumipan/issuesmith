"""dispatch_one tick flow: dispatch, source window, paused engine, unknown phase."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml
from ghdag.forge import get_forge
from ghdag.quota import QuotaGate

from issuesmith import queue as queue_mod
from issuesmith.config import get_config
from issuesmith.queue_store import QueueStore

NIGHT_SOURCE = "night-queue-seed"
WINDOW = {"start": "01:00", "end": "02:00"}


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    cfg = get_config()
    phase = next(p.name for p in cfg.phases if p.writes_files)
    seed = tmp_path / "seed.yaml"
    seed.write_text(yaml.safe_dump({"window": WINDOW, "idle_minutes": 5}))
    store = QueueStore(
        queue_path=cfg.paths.queue,
        state_path=cfg.paths.queue_state,
        lock_path=cfg.paths.queue_lock,
    )
    tz = ZoneInfo(cfg.timezone)
    return SimpleNamespace(
        cfg=cfg,
        forge=get_forge(),
        store=store,
        seed=seed,
        phase=phase,
        label=cfg.phase_labels(phase)[0],
        inside=datetime(2026, 1, 1, 1, 30, tzinfo=tz),
        outside=datetime(2026, 1, 1, 12, 0, tzinfo=tz),
    )


def make_issue(env, path="src/a.py") -> int:
    repo = sorted(env.cfg.supported_repos)[0]
    body = f"```yaml\ntarget_repo: {repo}\nallow_paths:\n  - {path}\n```\n"
    return env.forge.issue_create("work", body, labels=[])


def enqueue(env, issue, *, source="manual", actor_kind="human", phase=None) -> str:
    return env.store.enqueue(
        issue=issue,
        phase=phase or env.phase,
        source=source,
        actor_kind=actor_kind,
        priority="normal",
        requested_by=["tester"],
    ).request_id


def tick(env, now):
    return queue_mod.dispatch_one(now=now, client=env.forge, store=env.store, seed_path=env.seed)


def labels_of(env, issue) -> set[str]:
    return {x["name"] for x in env.forge.issue_get(issue, fields=["labels"])["labels"]}


def in_flight_issues(env) -> list[int]:
    return [e["issue"] for e in env.store.snapshot().in_flight]


def test_first_ready_request_is_dispatched(env):
    issue = make_issue(env)
    rid = enqueue(env, issue)

    result = tick(env, env.outside)

    assert result.dispatched is True
    assert (result.issue, result.label, result.request_id) == (issue, env.label, rid)
    assert env.label in labels_of(env, issue)
    assert in_flight_issues(env) == [issue]
    assert rid not in env.store.snapshot().active_order


@pytest.mark.parametrize("extra_source", [False, True])
def test_night_source_automation_waits_outside_window(env, extra_source):
    source = NIGHT_SOURCE
    if extra_source:
        source = "custom-night"
        env.seed.write_text(yaml.safe_dump({"window": {**WINDOW, "extra_sources": [source]}, "idle_minutes": 5}))
    issue = make_issue(env)
    rid = enqueue(env, issue, source=source, actor_kind="automation")

    result = tick(env, env.outside)

    assert result.dispatched is False
    assert in_flight_issues(env) == []
    assert env.label not in labels_of(env, issue)
    assert rid in env.store.snapshot().active_order
    assert env.store.snapshot().request_meta[rid]["wait_reason"] == "window"


def test_night_source_automation_dispatches_inside_window(env):
    issue = make_issue(env)
    enqueue(env, issue, source=NIGHT_SOURCE, actor_kind="automation")

    result = tick(env, env.inside)

    assert result.dispatched is True
    assert in_flight_issues(env) == [issue]


def test_human_request_ignores_window(env):
    issue = make_issue(env)
    enqueue(env, issue, source=NIGHT_SOURCE, actor_kind="human")

    result = tick(env, env.outside)

    assert result.dispatched is True
    assert in_flight_issues(env) == [issue]


def test_paused_role_engine_blocks_dispatch(env):
    role = next(p.role for p in env.cfg.phases if p.name == env.phase)
    engine = env.cfg.engines[role].heavy[0][0]
    QuotaGate(state_path=env.cfg.paths.quota_state, pause_ttl_seconds=None).report(
        engine=engine,
        status="paused",
        observed_at=datetime.now(timezone.utc),
        reason="test pause",
        kind="manual",
    )
    issue = make_issue(env)
    rid = enqueue(env, issue)

    result = tick(env, env.outside)

    assert result.dispatched is False
    assert engine in result.reason
    assert in_flight_issues(env) == []
    assert env.label not in labels_of(env, issue)
    assert env.store.snapshot().request_meta[rid]["wait_reason"] == "engine_paused"


def test_unknown_phase_line_is_archived_as_pruned(env):
    issue = make_issue(env)
    enqueue(env, issue)
    line = json.loads(env.cfg.paths.queue.read_text().splitlines()[0])
    stale_id = str(uuid.uuid4())
    stale = {**line, "request_id": stale_id, "phase": "retired-phase"}
    with open(env.cfg.paths.queue, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(stale) + "\n")

    result = tick(env, env.outside)

    assert (stale_id, "retired-phase") in result.pruned
    queue_path = env.cfg.paths.queue
    archive = queue_path.with_name(f"{queue_path.stem}.pruned.jsonl")
    assert stale_id in archive.read_text()
    assert stale_id not in queue_path.read_text()
    assert result.dispatched is True
