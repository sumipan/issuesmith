"""Redispatch phase inference, redispatch labels and the dependency wait."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from ghdag.forge import get_forge

from issuesmith import queue as queue_mod
from issuesmith.config import get_config
from issuesmith.queue_store import QueueStore

WORKFLOW = "src/issuesmith/lines/develop/files/workflows/develop/workflow.yml"


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    cfg = get_config()
    store = QueueStore(
        queue_path=cfg.paths.queue,
        state_path=cfg.paths.queue_state,
        lock_path=cfg.paths.queue_lock,
    )
    return SimpleNamespace(
        cfg=cfg,
        forge=get_forge(),
        store=store,
        design=cfg.design_phase().name,
        impl=next(p.name for p in cfg.phases if p.role == "implementation" and p.writes_files),
        repo=sorted(cfg.supported_repos)[0],
        now=datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo(cfg.timezone)),
    )


def labels_of(env, issue) -> set[str]:
    return {x["name"] for x in env.forge.issue_get(issue, fields=["labels"])["labels"]}


def phase_steps(cfg):
    return [(p.name, s) for p in cfg.phases for s in p.steps]


def test_failed_step_maps_to_phase_owning_its_handler(env, pytestconfig):
    bundled = pytestconfig.rootpath / WORKFLOW
    env.cfg.paths.workflow.parent.mkdir(parents=True, exist_ok=True)
    env.cfg.paths.workflow.write_text(bundled.read_text())
    pairs = phase_steps(env.cfg)
    assert pairs
    for phase, step in pairs:
        assert queue_mod.infer_redispatch_phase(step, {}) == phase, step


@pytest.mark.parametrize("status", ["ready", "running"])
def test_unknown_step_returns_design_while_design_is_active(env, status):
    assert queue_mod.infer_redispatch_phase("no-such-step", {env.design: status}) == env.design


def test_unknown_step_returns_writing_phase_once_design_is_done(env):
    assert queue_mod.infer_redispatch_phase("no-such-step", {env.design: "done"}) == env.impl


def test_redispatch_labels_add_required_and_clear_own_state(env):
    phase = next(p.name for p in env.cfg.phases if env.cfg.required_labels(p.name))
    required = env.cfg.required_labels(phase)
    own = env.cfg.phase_labels(phase)[1]
    issue = env.forge.issue_create("work", "body", labels=[own])

    changed = queue_mod.apply_redispatch_labels(env.forge, issue, phase, labels_of(env, issue))

    after = labels_of(env, issue)
    assert changed is True
    assert required <= after
    assert own not in after


def test_redispatch_labels_report_no_change_when_labels_match(env):
    phase = next(p.name for p in env.cfg.phases if env.cfg.required_labels(p.name))
    issue = env.forge.issue_create("work", "body", labels=[])
    queue_mod.apply_redispatch_labels(env.forge, issue, phase, set())

    changed = queue_mod.apply_redispatch_labels(env.forge, issue, phase, labels_of(env, issue))

    assert changed is False


def make_dependent(env, dep: int) -> tuple[int, str]:
    body = (
        f"```yaml\ntarget_repo: {env.repo}\nallow_paths:\n  - src/a.py\n```\n\n"
        f"## Dependencies\n\n| Issue |\n|---|\n| #{dep} |\n"
    )
    issue = env.forge.issue_create("dependent", body, labels=[])
    rid = env.store.enqueue(
        issue=issue,
        phase=env.impl,
        source="manual",
        actor_kind="human",
        priority="normal",
        requested_by=["tester"],
    ).request_id
    return issue, rid


def test_request_waits_while_dependency_is_open_then_returns(env):
    waiting = f"{env.cfg.label_namespace}:waiting-deps"
    dep = env.forge.issue_create("dep", "body", labels=[])
    issue, rid = make_dependent(env, dep)

    queue_mod.sync_waiting_deps(env.store, env.forge, now=env.now)

    snap = env.store.snapshot()
    assert rid not in snap.active_order
    assert [e.request_id for e in snap.waiting_deps] == [rid]
    assert waiting in labels_of(env, issue)

    env.forge.issue_close(dep)
    queue_mod.sync_waiting_deps(env.store, env.forge, now=env.now)

    snap = env.store.snapshot()
    assert rid in snap.active_order
    assert not snap.waiting_deps
    assert waiting not in labels_of(env, issue)
