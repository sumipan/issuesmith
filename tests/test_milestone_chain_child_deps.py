"""Milestone chain children wait for open sibling dependencies before enqueue."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
import yaml

BUNDLED = "src/issuesmith/lines/develop/files/issuesmith.yaml"

from issuesmith import milestone as milestone_mod  # noqa: E402
from issuesmith import queue as queue_mod  # noqa: E402
from issuesmith.config import load_config, reset_config_cache  # noqa: E402
from issuesmith.contract import StepConfig, StepContext  # noqa: E402
from issuesmith.queue_store import QueueStore  # noqa: E402

PARENT = 100
A, B, C = 101, 102, 103
DEPS_BODY = "## Dependencies\n\n| Issue |\n|---|\n| #101 |\n"


@pytest.fixture
def cfg(pytestconfig, tmp_path, monkeypatch):
    data = yaml.safe_load((pytestconfig.rootpath / BUNDLED).read_text())
    data["milestone_chain"] = {"enabled": True, "mode": "auto", "auto_develop": True}
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    config = load_config(path)
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()

    import issuesmith.config as config_mod

    for mod in (config_mod, milestone_mod, queue_mod):
        monkeypatch.setattr(mod, "get_config", lambda: config)
    import issuesmith.dep_extractor as dep_mod

    monkeypatch.setattr(dep_mod, "get_config", lambda: config)
    return config


@pytest.fixture
def store(tmp_path):
    q = tmp_path / "queue.jsonl"
    q.write_text("", encoding="utf-8")
    return QueueStore(queue_path=q, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock")


class Forge:
    def __init__(self, issues: dict[int, dict]):
        self.issues = issues
        self.fail_on: set[int] = set()
        self.comments: list = []

    def issue_get(self, num, fields=None):
        if num in self.fail_on:
            raise RuntimeError(f"boom {num}")
        return dict(self.issues[num])

    def list_sub_issues(self, num):
        return [dict(v) for k, v in self.issues.items() if k != PARENT]

    def get_issue_comments(self, num):
        return []

    def issue_comment(self, *a, **k):
        self.comments.append(a)

    def close(self, num):
        self.issues[num].update(state="CLOSED", state_reason="completed")


def _issue(num, body="", state="OPEN", labels=()):
    return {
        "number": num,
        "state": state,
        "body": body,
        "title": f"t{num}",
        "labels": [{"name": x} for x in labels],
    }


def _forge(children: dict[int, str]) -> Forge:
    issues = {
        PARENT: _issue(
            PARENT,
            labels=["issuesmith:design-done", "issuesmith:split-done", "scope:milestone"],
        )
    }
    for num, body in children.items():
        issues[num] = _issue(num, body)
    return Forge(issues)


@pytest.fixture(autouse=True)
def _fixed_chain(cfg, monkeypatch):
    monkeypatch.setattr(milestone_mod, "_candidate_parents", lambda *a, **k: {PARENT})
    monkeypatch.setattr(
        milestone_mod,
        "validate_children",
        lambda *a, **k: milestone_mod.ValidateChildrenResult(passed=True, results=[]),
    )


def _develop_issues(store) -> set[int]:
    snap = store.snapshot()
    return {snap.requests[rid].issue for rid in snap.active_order if snap.requests[rid].phase == "develop"}


def _tick(store, client, cfg):
    milestone_mod.advance_milestone_chains(store, client, cfg)


def test_dependent_child_not_enqueued_while_sibling_open(cfg, store):
    client = _forge({A: "", B: DEPS_BODY})
    _tick(store, client, cfg)
    assert _develop_issues(store) == {A}


def test_dependent_child_enqueued_after_sibling_closed(cfg, store):
    client = _forge({A: "", B: DEPS_BODY})
    _tick(store, client, cfg)
    client.close(A)
    _tick(store, client, cfg)
    assert B in _develop_issues(store)


def test_independent_children_enqueue_together(cfg, store):
    client = _forge({A: "", B: "", C: ""})
    _tick(store, client, cfg)
    assert _develop_issues(store) == {A, B, C}


def test_dependency_read_error_blocks_enqueue(cfg, store, caplog):
    client = _forge({A: "", B: DEPS_BODY})
    client.fail_on = {A}
    with caplog.at_level(logging.WARNING, logger="issuesmith.milestone"):
        _tick(store, client, cfg)
    assert B not in _develop_issues(store)
    assert any(r.levelno == logging.WARNING and f"#{B}" in r.getMessage() for r in caplog.records)


def test_queued_dependent_child_parked_until_sibling_closed(cfg, store):
    client = _forge({A: "", B: DEPS_BODY})
    milestone_mod._enqueue_chain(store, issue=B, phase="develop", priority="normal")
    queue_mod.sync_waiting_deps(store, client)
    snap = store.snapshot()
    assert [e.issue for e in snap.waiting_deps] == [B]
    client.close(A)
    queue_mod.sync_waiting_deps(store, client)
    snap = store.snapshot()
    assert not snap.waiting_deps
    assert B in _develop_issues(store)


def test_prepare_branches_from_base_at_run_time(cfg, tmp_path, monkeypatch):
    from issuesmith.lines.develop import prepare

    calls: list[tuple] = []
    repo = tmp_path / "clone"
    repo.mkdir()
    worktree = tmp_path / "wt"
    monkeypatch.setattr(
        prepare,
        "get_forge",
        lambda *a, **k: SimpleNamespace(issue_get=lambda n, fields=None: {"labels": [], "body": "b"}),
    )
    monkeypatch.setattr(
        prepare,
        "prepare_worktree",
        lambda repo_dir, base, branch, wt, **k: (calls.append(("prepare", base)), wt.mkdir(exist_ok=True)),
    )
    monkeypatch.setattr(
        prepare,
        "ensure_base_included",
        lambda *a, **k: (calls.append(("ensure", a, k)), None)[1],
    )
    monkeypatch.setattr(prepare.design_snapshot, "write_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(prepare, "_branch_exists", lambda *a, **k: False)
    monkeypatch.setattr(prepare, "_cross_repo", lambda ctx: True)
    ctx = StepContext(
        issue_number="102",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="true",
        target_clone_path=str(repo),
        source="t",
        workflow_name="w",
        worktree_path=str(worktree),
        branch="feat/issue-102-x",
    )
    prepare.run(ctx, StepConfig(name="prepare") if "name" in StepConfig.__dataclass_fields__ else None)
    assert calls[0] == ("prepare", "main")
    ensure = [c for c in calls if c[0] == "ensure"]
    assert ensure and "main" in (*ensure[0][1], *ensure[0][2].values())


def test_empty_listed_body_is_reread_before_deps_are_judged(cfg, store):
    client = _forge({A: "", B: DEPS_BODY})
    real_get = client.issue_get
    listed = client.list_sub_issues

    client.list_sub_issues = lambda num: [
        {**c, "body": ""} if c["number"] == B else c for c in listed(num)
    ]
    assert real_get(B)["body"] == DEPS_BODY
    _tick(store, client, cfg)
    assert _develop_issues(store) == {A}
