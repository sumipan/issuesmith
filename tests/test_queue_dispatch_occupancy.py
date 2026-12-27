"""dispatch_one slots: release, allow_paths overlap, recovery, open pull requests."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from ghdag.forge import get_forge

from issuesmith import queue as queue_mod
from issuesmith.config import get_config
from issuesmith.queue_store import QueueStore


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    cfg = get_config()
    phase = next(p for p in cfg.phases if p.writes_files)
    store = QueueStore(
        queue_path=cfg.paths.queue,
        state_path=cfg.paths.queue_state,
        lock_path=cfg.paths.queue_lock,
    )
    return SimpleNamespace(
        cfg=cfg,
        forge=get_forge(),
        store=store,
        seed=tmp_path / "seed.yaml",
        phase=phase.name,
        role=phase.role,
        repo=sorted(cfg.supported_repos)[0],
        now=datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo(cfg.timezone)),
    )


def make_issue(env, path="src/a.py") -> int:
    body = f"```yaml\ntarget_repo: {env.repo}\nallow_paths:\n  - {path}\n```\n"
    return env.forge.issue_create("work", body, labels=[])


def enqueue(env, issue) -> str:
    return env.store.enqueue(
        issue=issue,
        phase=env.phase,
        source="manual",
        actor_kind="human",
        priority="normal",
        requested_by=["tester"],
    ).request_id


def occupy(env, issue, path="src/a.py") -> None:
    # No role and another engine: the entry takes no slot of the candidate's
    # engine, so only allow_paths can block a request.
    env.store.add_in_flight(
        issue,
        "spare-" + env.cfg.engines[env.role].heavy[0][0],
        phase=env.phase,
        allow_paths=(path,),
        target_repo=env.repo,
    )


def tick(env):
    return queue_mod.dispatch_one(now=env.now, client=env.forge, store=env.store, seed_path=env.seed)


def in_flight_issues(env) -> list[int]:
    return [e["issue"] for e in env.store.snapshot().in_flight]


def write_live_dag(env, issue) -> None:
    """Exec row plus running marker (no done marker): a DAG that may still run."""
    paths = env.cfg.paths
    paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    key = f"{env.cfg.label_namespace}:{env.phase}:{issue}"
    paths.exec_jsonl.write_text(json.dumps({"uuid": "step-1", "idempotency_key": key}) + "\n")
    running = paths.done_dir.parent / "running"
    running.mkdir(parents=True, exist_ok=True)
    (running / "step-1.json").write_text("{}")


def write_pending_dag(env, issue) -> None:
    """Exec row with neither marker: a runnable pending step, no process."""
    paths = env.cfg.paths
    paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    key = f"{env.cfg.label_namespace}:{env.phase}:{issue}"
    paths.exec_jsonl.write_text(json.dumps({"uuid": "step-1", "idempotency_key": key}) + "\n")


def plan_detail(env, rid) -> str:
    entries = queue_mod.plan(env.store, env.forge, now=env.now).entries
    return next(e.detail for e in entries if e.request_id == rid)


def test_in_flight_released_when_issue_closed(env):
    done, running = make_issue(env), make_issue(env, "src/b.py")
    occupy(env, done)
    occupy(env, running, "src/b.py")
    env.forge.issue_close(done)

    tick(env)

    assert in_flight_issues(env) == [running]


def test_in_flight_released_when_issue_has_terminal_label(env):
    issue = make_issue(env)
    occupy(env, issue)
    env.forge.issue_update(issue, labels_add=[env.cfg.terminal_labels[0]])

    tick(env)

    assert in_flight_issues(env) == []


def test_in_flight_kept_when_closed_issue_dag_is_live(env):
    issue = make_issue(env)
    occupy(env, issue)
    write_live_dag(env, issue)
    env.forge.issue_close(issue)

    tick(env)

    assert in_flight_issues(env) == [issue]


def test_in_flight_released_when_closed_issue_has_only_a_pending_step(env):
    issue = make_issue(env)
    occupy(env, issue)
    write_pending_dag(env, issue)
    env.forge.issue_close(issue)

    tick(env)

    assert in_flight_issues(env) == []


def test_in_flight_of_closed_issue_released_after_its_step_ends(env):
    issue = make_issue(env)
    occupy(env, issue)
    write_live_dag(env, issue)
    env.forge.issue_close(issue)

    tick(env)
    assert in_flight_issues(env) == [issue]

    done_dir = env.cfg.paths.done_dir
    done_dir.mkdir(parents=True, exist_ok=True)
    (done_dir / "step-1").write_text("0")
    tick(env)

    assert in_flight_issues(env) == []


def test_overlapping_allow_paths_wait_for_in_flight_issue(env):
    holder = make_issue(env, "src/a.py")
    waiter = make_issue(env, "src/*.py")
    occupy(env, holder)
    rid = enqueue(env, waiter)

    result = tick(env)

    assert result.dispatched is False
    assert in_flight_issues(env) == [holder]
    assert env.store.snapshot().request_meta[rid]["wait_reason"] == "allow_paths_conflict"
    assert f"#{holder}" in plan_detail(env, rid)


def test_disjoint_allow_paths_dispatch_beside_in_flight_issue(env):
    holder = make_issue(env, "src/a.py")
    other = make_issue(env, "docs/b.md")
    occupy(env, holder)
    enqueue(env, other)

    result = tick(env)

    assert result.dispatched is True
    assert sorted(in_flight_issues(env)) == sorted([holder, other])


def test_untracked_running_issue_is_put_back_in_flight(env):
    running = make_issue(env, "src/a.py")
    other = make_issue(env, "docs/b.md")
    env.store.set_issue_phases(running, {env.phase: "running"})
    write_live_dag(env, running)
    enqueue(env, other)

    tick(env)

    entries = {e["issue"]: e for e in env.store.snapshot().in_flight}
    assert running in entries
    assert entries[running]["allow_paths"] == ["src/a.py"]
    assert entries[running]["target_repo"] == env.repo


def open_pr_for(env, issue) -> None:
    env.forge.pr_create("main", f"feat/issue-{issue}-work", "work", f"Closes #{issue}")


def test_open_pull_request_occupies_slot_of_its_issue(env):
    holder = make_issue(env, "src/a.py")
    waiter = make_issue(env, "src/*.py")
    open_pr_for(env, holder)
    rid = enqueue(env, waiter)

    result = tick(env)

    assert result.dispatched is False
    assert in_flight_issues(env) == []
    assert env.store.snapshot().request_meta[rid]["wait_reason"] == "allow_paths_conflict"
    assert f"#{holder}" in plan_detail(env, rid)


def test_open_pull_request_of_closed_issue_does_not_occupy(env):
    holder = make_issue(env, "src/a.py")
    waiter = make_issue(env, "src/*.py")
    open_pr_for(env, holder)
    env.forge.issue_close(holder)
    enqueue(env, waiter)

    result = tick(env)

    assert result.dispatched is True
    assert in_flight_issues(env) == [waiter]


# then phase requested from the queue


def chain(env, issue, run_key="run-1") -> str:
    result = queue_mod.enqueue_then_phase(
        env.store, issue=issue, finished_phase="design", next_phase=env.phase, run_key=run_key
    )
    return result.request_id


def test_chain_request_waits_for_in_flight_implementation_of_overlapping_issue(env, monkeypatch):
    monkeypatch.setattr(type(env.cfg.concurrency), "limit", lambda self, e: 5)
    first = make_issue(env, "src/a.py")
    second = make_issue(env, "src/*.py")
    chain(env, first)
    assert tick(env).dispatched is True
    (entry,) = env.store.snapshot().in_flight
    assert entry["issue"] == first and entry["phase"] == env.phase
    rid = chain(env, second)

    assert tick(env).dispatched is False

    assert env.store.snapshot().request_meta[rid]["wait_reason"] == "allow_paths_conflict"
    assert plan_entry_reason(env, rid) == "allow_paths_conflict"


def plan_entry_reason(env, rid) -> str:
    entries = queue_mod.plan(env.store, env.forge, now=env.now).entries
    return next(e.reason for e in entries if e.request_id == rid)


def test_chain_request_dispatches_after_conflicting_entry_is_removed(env):
    holder = make_issue(env, "src/a.py")
    waiter = make_issue(env, "src/*.py")
    occupy(env, holder)
    rid = chain(env, waiter)
    assert plan_entry_reason(env, rid) == "allow_paths_conflict"

    env.store.remove_in_flight(holder)
    result = tick(env)

    assert result.dispatched is True
    assert in_flight_issues(env) == [waiter]


def test_own_finished_design_entry_does_not_take_the_slot_of_its_next_phase(env, monkeypatch):
    issue = make_issue(env, "src/a.py")
    design = next(p.name for p in env.cfg.phases if p.role == "design")
    engine = queue_mod._resolve_engine(env.phase)
    env.store.add_in_flight(issue, engine, phase=design)
    monkeypatch.setattr(type(env.cfg.concurrency), "limit", lambda self, e: 1)
    chain(env, issue)

    result = tick(env)

    assert result.dispatched is True
    (entry,) = env.store.snapshot().in_flight
    assert entry["issue"] == issue
    assert entry["phase"] == env.phase
    assert tuple(entry["allow_paths"]) == ("src/a.py",)
    assert entry["target_repo"] == env.repo
