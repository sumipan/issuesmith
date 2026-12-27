"""Queue planning and dispatch: priority barrier, blocks, engine pin, release, chain, commands."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml
from ghdag.forge import get_forge
from ghdag.quota import QuotaGate

from issuesmith import queue as queue_mod
from issuesmith.config import get_config, reset_config_cache
from issuesmith.contract import ANDON_KINDS
from issuesmith.queue_store import QueueBlock, QueueStore


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    cfg = get_config()
    phase = next(p for p in cfg.phases if p.writes_files)
    design = next(p for p in cfg.phases if p.role == "design")
    seed = tmp_path / "seed.yaml"
    seed.write_text(yaml.safe_dump({"window": {"start": "01:00", "end": "02:00"}, "idle_minutes": 5}))
    store = QueueStore(
        queue_path=cfg.paths.queue,
        state_path=cfg.paths.queue_state,
        lock_path=cfg.paths.queue_lock,
    )
    return SimpleNamespace(
        cfg=cfg,
        forge=get_forge(),
        store=store,
        seed=seed,
        phase=phase.name,
        role=phase.role,
        design=design.name,
        repo=sorted(cfg.supported_repos)[0],
        config_path=tmp_config,
        tmp=tmp_path,
        now=datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo(cfg.timezone)),
    )


def make_issue(env, path="src/a.py", extra="") -> int:
    body = f"```yaml\ntarget_repo: {env.repo}\nallow_paths:\n  - {path}\n```\n{extra}"
    return env.forge.issue_create("work", body, labels=[])


def enqueue(env, issue, *, priority="normal", phase=None) -> str:
    return env.store.enqueue(
        issue=issue,
        phase=phase or env.phase,
        source="manual",
        actor_kind="human",
        priority=priority,
        requested_by=["tester"],
    ).request_id


def tick(env, seed=None):
    return queue_mod.dispatch_one(
        now=env.now, client=env.forge, store=env.store, seed_path=seed or env.seed
    )


def plan_entry(env, rid):
    entries = queue_mod.plan(env.store, env.forge, now=env.now).entries
    return next(e for e in entries if e.request_id == rid)


def in_flight(env) -> list[dict]:
    return env.store.snapshot().in_flight


def meta(env, rid) -> dict:
    return env.store.snapshot().request_meta[rid]


def pause(env, engine) -> None:
    QuotaGate(state_path=env.cfg.paths.quota_state, pause_ttl_seconds=None).report(
        engine=engine,
        status="paused",
        observed_at=datetime.now(timezone.utc),
        reason="test pause",
        kind="manual",
    )


# 1. priority barrier


def test_low_request_waits_behind_high_request(env):
    high_issue, low_issue = make_issue(env), make_issue(env, "src/b.py")
    low = enqueue(env, low_issue, priority="low")
    high = enqueue(env, high_issue, priority="high")

    entries = queue_mod.plan(env.store, env.forge, now=env.now).entries
    by_rid = {e.request_id: e for e in entries}

    assert entries[0].request_id == high
    assert by_rid[low].reason == "priority_barrier"
    assert f"#{high_issue}" in by_rid[low].detail
    assert by_rid[high].reason != "priority_barrier"


def test_halted_high_request_does_not_hold_back_low_request(env):
    other_phase = next(p.name for p in env.cfg.phases if p.name != env.phase)
    high = enqueue(env, make_issue(env), priority="high", phase=other_phase)
    low = enqueue(env, make_issue(env, "src/b.py"), priority="low")
    env.store.add_block(
        QueueBlock(scope=f"phase:{other_phase}", kind="manual", reason="", until=None, set_by="t")
    )

    assert plan_entry(env, high).reason == "halt"
    assert plan_entry(env, low).reason != "priority_barrier"


def test_priority_barrier_names_each_high_issue_once(env):
    other_phase = next(p.name for p in env.cfg.phases if p.name != env.phase)
    held = make_issue(env)
    enqueue(env, held, priority="high")
    enqueue(env, held, priority="high", phase=other_phase)
    low = enqueue(env, make_issue(env, "src/b.py"), priority="low")

    assert plan_entry(env, low).detail == f"waiting high: #{held}"


# 2. queue blocks


@pytest.mark.parametrize("scope_kind", ["phase", "repo"])
def test_block_halts_matching_request(env, scope_kind):
    rid = enqueue(env, make_issue(env))
    env.store.update_meta(rid, {"target_repo": env.repo})
    scope = f"phase:{env.phase}" if scope_kind == "phase" else f"repo:{env.repo}"
    env.store.add_block(
        QueueBlock(scope=scope, kind="manual", reason="hold", until=None, set_by="tester")
    )

    entry = plan_entry(env, rid)

    assert entry.reason == "halt"
    assert "manual" in entry.detail and scope in entry.detail


def test_block_for_other_phase_or_repo_does_not_halt(env):
    other_phase = next(p.name for p in env.cfg.phases if p.name != env.phase)
    rid = enqueue(env, make_issue(env))
    env.store.update_meta(rid, {"target_repo": env.repo})
    env.store.add_block(
        QueueBlock(scope=f"phase:{other_phase}", kind="manual", reason="", until=None, set_by="t")
    )
    env.store.add_block(
        QueueBlock(scope="repo:someone/else", kind="manual", reason="", until=None, set_by="t")
    )

    assert plan_entry(env, rid).reason != "halt"


# 3. engine-state pin


def test_pinned_engine_paused_blocks_dispatch(env):
    pinned = "pinned-engine"
    env.cfg.paths.engine_state.parent.mkdir(parents=True, exist_ok=True)
    env.cfg.paths.engine_state.write_text(
        yaml.safe_dump({env.role: {"engine": pinned, "model": "m"}})
    )
    pause(env, pinned)
    pause(env, env.cfg.engines[env.role].heavy[0][0])
    issue = make_issue(env)
    rid = enqueue(env, issue)

    result = tick(env)

    assert result.dispatched is False
    assert pinned in result.reason
    assert in_flight(env) == []
    assert meta(env, rid)["wait_reason"] == "engine_paused"


# 4. design-slot release


def write_exec_rows(env, issue, uuids) -> None:
    paths = env.cfg.paths
    paths.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
    key = f"{env.cfg.label_namespace}:{env.design}:{issue}"
    rows = [{"uuid": u, "idempotency_key": key} for u in uuids]
    paths.exec_jsonl.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_design_slot_released_once_all_runs_are_done(env):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "spare-engine", role="design", phase=env.design)
    write_exec_rows(env, issue, ["run-1", "run-2"])
    done_dir = env.cfg.paths.done_dir
    done_dir.mkdir(parents=True, exist_ok=True)
    (done_dir / "run-1").write_text("")

    tick(env)
    assert [e["issue"] for e in in_flight(env)] == [issue]

    (done_dir / "run-2").write_text("")
    tick(env)
    assert in_flight(env) == []


# 5. andon stop


@pytest.mark.parametrize("kind", ANDON_KINDS)
def test_andon_label_drops_in_flight_issue(env, kind):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "spare-engine", phase=env.phase)
    rid = enqueue(env, issue)
    env.forge.issue_update(issue, labels_add=[f"{env.cfg.label_namespace}:andon-{kind}"])

    tick(env)

    snap = env.store.snapshot()
    assert in_flight(env) == []
    assert rid not in snap.active_order
    assert snap.request_meta[rid]["outcome"] == "dequeued"
    assert snap.request_meta[rid]["reason"].startswith("stopped: andon")


# 6. queue chain


def test_done_phase_enqueues_next_phase(env):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "spare-engine", role="design", phase=env.design)
    done = f"{env.cfg.label_namespace}:{env.design}-done"
    env.forge.issue_update(issue, labels_add=[done])

    tick(env)

    snap = env.store.snapshot()
    chained = [snap.requests[r] for r in snap.active_order if snap.requests[r].issue == issue]
    assert [(r.phase, r.source) for r in chained] == [(env.phase, "queue-chain")]


# 7. open PR issue reference from title or body


def open_pr(env, head, title, body=""):
    env.forge.pr_create("main", head, title, body)


@pytest.mark.parametrize(
    ("title", "body"),
    [("Closes #{n}", ""), ("work", "Refs #{n}")],
)
def test_pr_text_reference_occupies_issue(env, title, body):
    holder, later = make_issue(env), make_issue(env, "src/a.py")
    open_pr(env, "topic/x", title.format(n=holder), body.format(n=holder))
    rid = enqueue(env, later)

    result = tick(env)

    assert result.dispatched is False
    assert meta(env, rid)["wait_reason"] == "allow_paths_conflict"
    assert [issue for issue, _ in queue_mod.open_pr_issue_refs(env.forge)] == [holder]


def test_pr_without_reference_occupies_nothing(env):
    make_issue(env)
    later = make_issue(env, "src/a.py")
    open_pr(env, "topic/x", "unrelated change", "no link here")
    rid = enqueue(env, later)

    result = tick(env)

    assert result.dispatched is True
    assert result.request_id == rid
    assert queue_mod.open_pr_issue_refs(env.forge) == []


# 8. seed entries


def test_seed_queue_entries_enqueue_once(env):
    issues = [make_issue(env, "src/a.py"), make_issue(env, "src/b.py")]
    env.seed.write_text(
        yaml.safe_dump(
            {
                "window": {"start": "01:00", "end": "02:00"},
                "idle_minutes": 5,
                "queue": [{"issue": n} for n in issues],
            }
        )
    )

    tick(env)
    snap = env.store.snapshot()
    seeded = [r for r in snap.requests.values() if r.source == "night-queue-seed"]
    assert sorted(r.issue for r in seeded) == issues
    count = len(snap.requests)

    tick(env)
    assert len(env.store.snapshot().requests) == count


# 9. missing issue


def test_request_for_missing_issue_is_completed_not_found(env):
    rid = enqueue(env, 9999)

    tick(env)

    snap = env.store.snapshot()
    assert rid not in snap.active_order
    assert snap.request_meta[rid]["outcome"] == "not_found"


# 10. GitHub API brake


def test_low_github_api_allowance_stops_dispatch(env):
    env.config_path.write_text(
        env.config_path.read_text() + "\napi_brake:\n  enabled: true\n  min_remaining: 800\n"
    )
    reset_config_cache()
    audit = get_config().paths.exec_jsonl.parent / "audit.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "event_type": "github_rate_limit",
        "remaining": 10,
        "limit": 5000,
        "reset": int(datetime(2026, 1, 1, 13, 0, tzinfo=timezone.utc).timestamp()),
        "timestamp": env.now.isoformat(),
    }
    audit.write_text(json.dumps(record) + "\n")
    rid = enqueue(env, make_issue(env))

    result = tick(env)

    assert result.dispatched is False
    assert result.reason.startswith("github_api_low")
    assert in_flight(env) == []
    assert rid in env.store.snapshot().active_order


# 11. tick and unblock commands


def test_tick_command_reports_dispatch_and_idle(env, capsys):
    issue = make_issue(env)
    enqueue(env, issue)

    assert queue_mod.main(["tick", "--seed", str(env.seed)]) == 0
    assert f"dispatched #{issue}" in capsys.readouterr().out

    assert queue_mod.main(["tick", "--seed", str(env.seed)]) == 0
    assert "no dispatch:" in capsys.readouterr().out


def test_unblock_command_removes_blocks_of_kind(env, capsys):
    for scope, kind in (("all", "manual"), (f"phase:{env.phase}", "manual"), ("all", "other")):
        env.store.add_block(QueueBlock(scope=scope, kind=kind, reason="", until=None, set_by="t"))

    assert queue_mod.main(["unblock", "--kind", "manual"]) == 0

    assert "removed 2 block(s)" in capsys.readouterr().out
    assert [b.kind for b in env.store.snapshot().blocks] == ["other"]


# Fallback: plan reasons that stay uncovered otherwise


def test_unmet_phase_precondition_waits(env):
    split = next(p.name for p in env.cfg.phases if p.preconditions)
    issue = make_issue(env)
    env.forge.issue_update(issue, labels_add=["scope:milestone"])
    rid = enqueue(env, issue, phase=split)

    entry = plan_entry(env, rid)

    assert entry.reason == "precondition"
    assert "design-done" in entry.detail
    assert tick(env).dispatched is False
    assert in_flight(env) == []


def test_plan_marks_request_for_missing_issue(env):
    rid = enqueue(env, 9999)

    entry = plan_entry(env, rid)

    assert entry.reason == "issue_fetch_failed"
    assert "#9999" in entry.detail


def test_design_slot_kept_after_design_done_while_run_is_incomplete(env):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "spare-engine", role="design", phase=env.design)
    env.forge.issue_update(issue, labels_add=[f"{env.cfg.label_namespace}:{env.design}-done"])
    write_exec_rows(env, issue, ["run-1"])
    env.cfg.paths.done_dir.mkdir(parents=True, exist_ok=True)

    tick(env)
    assert [e["issue"] for e in in_flight(env)] == [issue]

    (env.cfg.paths.done_dir / "run-1").write_text("")
    tick(env)
    assert in_flight(env) == []


def test_chain_request_inherits_priority_of_completed_request(env):
    issue = make_issue(env)
    prior = enqueue(env, issue, priority="high", phase=env.design)
    env.store.complete(prior, "dispatched")
    env.store.add_in_flight(issue, "spare-engine", role="design", phase=env.design)
    env.forge.issue_update(issue, labels_add=[f"{env.cfg.label_namespace}:{env.design}-done"])

    tick(env)

    snap = env.store.snapshot()
    chained = [snap.requests[r] for r in snap.active_order if snap.requests[r].issue == issue]
    assert [(r.phase, r.source, r.priority) for r in chained] == [
        (env.phase, "queue-chain", "high")
    ]
    assert chained[0].requested_by == (f"queue-chain:{prior}",)


def test_global_block_halts_dispatch(env):
    rid = enqueue(env, make_issue(env))
    env.store.add_block(
        QueueBlock(scope="all", kind="manual", reason="hold", until=None, set_by="tester")
    )

    result = tick(env)

    assert result.dispatched is False
    assert "manual@all" in result.reason
    assert in_flight(env) == []
    assert meta(env, rid)["wait_reason"] == "halt"


def test_status_command_lists_conflict_pause_and_block(env, capsys):
    held, later = make_issue(env), make_issue(env, "src/a.py")
    env.store.add_in_flight(held, "spare-engine", phase=env.phase, allow_paths=("src/a.py",), target_repo=env.repo)
    enqueue(env, later)
    pause(env, env.cfg.engines[env.role].heavy[0][0])
    env.store.add_block(
        QueueBlock(scope="all", kind="manual", reason="hold", until=None, set_by="tester")
    )

    assert queue_mod.main(["status"]) == 0

    out = capsys.readouterr().out
    assert f"#{later}" in out
    assert "required engine paused" in out
    assert "manual" in out


def test_doctor_reports_stale_in_flight_issue(env, capsys):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "spare-engine", phase=env.phase)
    env.forge.issue_close(issue)

    assert queue_mod.main(["doctor"]) == 1

    out = capsys.readouterr().out
    assert f"stale in_flight issues: #{issue}" in out
    assert f"issuesmith queue release --issue {issue}" in out


def test_doctor_json_is_ok_for_healthy_queue(env, capsys):
    issue = make_issue(env)
    env.store.add_in_flight(issue, "spare-engine", phase=env.phase)

    assert queue_mod.main(["doctor", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["stale_in_flight_issues"] == []


def test_doctor_reports_orphan_active_order_id(env, capsys):
    enqueue(env, make_issue(env))
    state = json.loads(env.cfg.paths.queue_state.read_text())
    state["active_order"].append("missing-request-id")
    env.cfg.paths.queue_state.write_text(json.dumps(state))

    assert queue_mod.main(["doctor"]) == 1

    assert "orphan active_order ids: missing-request-id" in capsys.readouterr().out


def test_pr_referencing_missing_issue_occupies_nothing(env):
    open_pr(env, "topic/x", "Closes #9999")
    rid = enqueue(env, make_issue(env))

    result = tick(env)

    assert result.dispatched is True
    assert result.request_id == rid


def test_status_command_reports_pinned_engine_fallback(env, capsys):
    env.cfg.paths.engine_state.parent.mkdir(parents=True, exist_ok=True)
    env.cfg.paths.engine_state.write_text(yaml.safe_dump({env.role: {"engine": "pinned-engine"}}))
    pause(env, "pinned-engine")
    enqueue(env, make_issue(env))

    assert queue_mod.main(["status"]) == 0

    assert "fallback: pinned engine pinned-engine paused" in capsys.readouterr().out


def test_enqueue_command_parks_request_with_open_dependency(env, capsys):
    dep = env.forge.issue_create("dep", "body", labels=[])
    body = (
        f"```yaml\ntarget_repo: {env.repo}\nallow_paths:\n  - src/a.py\n```\n\n"
        f"## Dependencies\n\n| Issue |\n|---|\n| #{dep} |\n"
    )
    issue = env.forge.issue_create("dependent", body, labels=[])

    code = queue_mod.main(
        [
            "enqueue", "--issue", str(issue), "--phase", env.phase, "--source", "manual",
            "--actor-kind", "human", "--priority", "normal", "--requested-by", "tester",
        ]
    )

    out = json.loads(capsys.readouterr().out)
    snap = env.store.snapshot()
    assert code == 0
    assert out["waiting_deps"] is True
    assert out["request_id"] not in snap.active_order
    assert [e.request_id for e in snap.waiting_deps] == [out["request_id"]]


def test_hook_request_and_tick_chain_for_same_run_give_one_request(env):
    issue = make_issue(env)
    queue_mod.enqueue_then_phase(
        env.store, issue=issue, finished_phase=env.design, next_phase=env.phase, run_key="run-1"
    )
    entry = {"issue": issue, "role": "design", "phase": env.design}
    done = f"{env.cfg.label_namespace}:{env.design}-done"
    env.forge.issue_update(issue, labels_add=[done])
    data = env.forge.issue_get(issue, fields=["state", "labels", "body", "number"])

    attempt = queue_mod._try_enqueue_queue_chain(
        env.store, entry, env.store.snapshot(), data, None
    )

    assert attempt is None
    snap = env.store.snapshot()
    chained = [snap.requests[r] for r in snap.active_order if snap.requests[r].issue == issue]
    assert [(r.phase, r.source) for r in chained] == [(env.phase, "queue-chain")]
