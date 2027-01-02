"""Queue failure accounting: malformed blocks, failed starts, deferred comments."""

from __future__ import annotations

import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from datetime import datetime

import pytest
from ghdag.forge import get_forge

from issuesmith import queue as queue_mod
from issuesmith import resume as resume_mod
from issuesmith.config import get_config
from issuesmith.queue_decision import comment_marker
from issuesmith.queue_store import QueueStore, ResumePayload


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch, local_forge_root):
    cfg = get_config()
    phase = next(p.name for p in cfg.phases if p.writes_files)
    store = QueueStore(
        queue_path=cfg.paths.queue,
        state_path=cfg.paths.queue_state,
        lock_path=cfg.paths.queue_lock,
    )
    seed = tmp_path / "seed.yaml"
    seed.write_text("window: {start: '01:00', end: '02:00'}\nidle_minutes: 5\n")
    return SimpleNamespace(
        cfg=cfg,
        forge=get_forge(),
        store=store,
        seed=seed,
        phase=phase,
        now=datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo(cfg.timezone)),
    )


def _issue(env) -> int:
    repo = sorted(env.cfg.supported_repos)[0]
    body = f"```yaml\ntarget_repo: {repo}\nallow_paths:\n  - src/a.py\n```\n"
    return env.forge.issue_create("work", body, labels=[])


def _enqueue(env, issue, **kw) -> str:
    return env.store.enqueue(
        issue=issue,
        phase=env.phase,
        source="manual",
        actor_kind="human",
        priority="normal",
        requested_by=["t"],
        **kw,
    ).request_id


def _tick(env):
    return queue_mod.dispatch_one(
        now=env.now, client=env.forge, store=env.store, seed_path=env.seed
    )


def _write_blocks(env, value) -> None:
    env.store.state_path.parent.mkdir(parents=True, exist_ok=True)
    env.store.state_path.write_text(json.dumps({"blocks": value}))


def _stored_blocks(env):
    return json.loads(env.store.state_path.read_text())["blocks"]


def _comments_with(env, issue, rid, outcome):
    needle = comment_marker(rid, outcome)
    return [c for c in env.forge.get_issue_comments(issue) if needle in c.get("body", "")]


def test_non_list_blocks_is_one_malformed_block_and_stops_dispatch(env):
    value = {"scope": "all"}
    _write_blocks(env, value)
    issue = _issue(env)
    _enqueue(env, issue)

    blocks = env.store.snapshot().blocks
    assert len(blocks) == 1
    assert (blocks[0].scope, blocks[0].kind) == ("all", "malformed")
    assert "blocks" in blocks[0].reason
    plan = queue_mod.plan(env.store, env.forge, now=env.now)
    assert all(e.decision != "dispatch" for e in plan.entries)
    assert _tick(env).dispatched is False
    assert _stored_blocks(env) == value


def test_malformed_items_are_reported_and_survive_save(env):
    value = ["x", {"scope": "all", "reason": "r", "until": None, "set_by": "t"}]
    _write_blocks(env, value)
    issue = _issue(env)
    rid = _enqueue(env, issue)

    blocks = env.store.snapshot().blocks
    assert [b.kind for b in blocks] == ["malformed", "malformed"]
    assert "blocks[0]" in blocks[0].reason
    assert "blocks[1]" in blocks[1].reason
    plan = queue_mod.plan(env.store, env.forge, now=env.now)
    assert all(e.decision != "dispatch" for e in plan.entries)

    env.store.complete(rid, "dequeued")
    assert _stored_blocks(env) == value


def test_status_lists_malformed_block(env, capsys):
    _write_blocks(env, ["x"])
    queue_mod.main(["status", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert any(b["kind"] == "malformed" and b["scope"] == "all" for b in data["blocks"])

    queue_mod.main(["status"])
    lines = capsys.readouterr().out.splitlines()
    assert any("block scope=all kind=malformed" in line for line in lines)


def test_failed_redispatch_completes_as_failed(env, monkeypatch):
    issue = _issue(env)
    rid = _enqueue(env, issue)
    monkeypatch.setattr(queue_mod, "_handler_key_consumed", lambda h, i: True)
    monkeypatch.setattr(queue_mod, "_phase_handler_map", lambda: {env.phase: "h"})
    monkeypatch.setattr(queue_mod, "_trigger_ghdag_redispatch", lambda *a, **k: 3)

    result = _tick(env)

    assert result.dispatched is False
    assert result.started == ()
    snap = env.store.snapshot()
    assert snap.request_meta[rid]["outcome"] == "failed"
    assert [e for e in snap.in_flight if e["issue"] == issue] == []
    assert len(_comments_with(env, issue, rid, "dispatch_failed")) == 1
    assert env.store.issue_phases(issue).get(env.phase) != "ready"


def test_failed_resume_completes_as_failed(env, monkeypatch):
    issue = _issue(env)
    payload = ResumePayload(from_step="s", handler="h", workflow="w", force=False)
    rid = _enqueue(env, issue, resume_payload=payload)
    monkeypatch.setattr(resume_mod, "dispatch_queued_from_step_resume", lambda *a, **k: 1)

    result = _tick(env)

    assert result.started == ()
    assert result.dispatched is False
    snap = env.store.snapshot()
    assert snap.request_meta[rid]["outcome"] == "failed"
    assert [e for e in snap.in_flight if e["issue"] == issue] == []
    assert len(_comments_with(env, issue, rid, "resume_failed")) == 1


def test_comment_failure_keeps_bookkeeping_and_retries(env, monkeypatch):
    issue = _issue(env)
    rid = _enqueue(env, issue)
    real = env.forge.issue_comment
    state = {"fail": True}

    def flaky(number, body):
        if state["fail"]:
            raise RuntimeError("forge down")
        return real(number, body)

    monkeypatch.setattr(env.forge, "issue_comment", flaky)
    _tick(env)

    snap = env.store.snapshot()
    assert [e for e in snap.in_flight if e["issue"] == issue]
    assert snap.request_meta[rid]["outcome"] == "dispatched"
    assert snap.request_meta[rid]["pending_comment"]

    state["fail"] = False
    _tick(env)
    _tick(env)

    assert len(_comments_with(env, issue, rid, "dispatched")) == 1
    assert env.store.snapshot().request_meta[rid]["pending_comment"] is None
