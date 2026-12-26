"""resume / recovery honour the configured workflow name and the exec.jsonl directory."""

from __future__ import annotations

import json
import subprocess

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith import recovery, resume
from issuesmith.config import get_config, reset_config_cache
from issuesmith.design_snapshot import write_snapshot
from issuesmith.queue import handler_for_failed_step

WORKFLOW = "factory"


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    data = yaml.safe_load(tmp_config.read_text())
    handlers = {
        ph["handler"]: {"steps": [{"id": s} for s in ph.get("steps") or [ph["entry_step"]]]}
        for ph in data["phases"]
    }
    workflow = tmp_path / "workflow.yml"
    workflow.write_text(yaml.safe_dump({"name": WORKFLOW, "handlers": handlers}))
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "queue_state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
            "metrics": str(tmp_path / "metrics.jsonl"),
            "exec_jsonl": str(state / "exec.jsonl"),
            "workflow": str(workflow),
        }
    )
    tmp_config.write_text(yaml.safe_dump(data))
    reset_config_cache()
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS", "ISSUESMITH_READ_ONLY"):
        monkeypatch.delenv(name, raising=False)
    assert get_config().workflow_name() == WORKFLOW
    return tmp_path


def _write_exec(state, *records):
    with (state / "exec.jsonl").open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _stopped_issue(tmp_path):
    state = tmp_path / "state"
    issue = get_forge().issue_create("work", "body")
    step = get_config().phases[-1].entry_step
    handler = handler_for_failed_step(step, None)
    wt = tmp_path / "wt"
    wt.mkdir()
    order = state / "1-shell-order-a.md"
    order.write_text(f"issue_number={issue}\nworktree_path={wt}\n")
    _write_exec(
        state,
        {
            "idempotency_key": f"{WORKFLOW}:{handler}:{issue}",
            "command": f"bash -o pipefail {order}",
            "annotations": {"step_name": step},
        },
    )
    return issue, step, handler, wt, order


def test_exec_step_handlers_use_configured_workflow(env):
    issue, step, handler, _wt, _order = _stopped_issue(env)
    _write_exec(env / "state", {"idempotency_key": f"issuesmith:{handler}:{issue}",
                                "annotations": {"step_name": "other"}})
    assert resume._exec_step_handlers(issue) == [(handler, step)]


def test_design_state_finds_worktree(env):
    issue, _step, _handler, wt, _order = _stopped_issue(env)
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    write_snapshot(wt, "body")
    assert resume.design_state(issue, "body") == "match"


def test_frozen_orders_in_configured_dir(env):
    issue, _step, _handler, _wt, order = _stopped_issue(env)
    assert recovery.frozen_orders_for_issue(issue) == [order]


def test_plan_recover_with_configured_dir(env):
    issue, step, *_ = _stopped_issue(env)
    # a consumed key would redispatch; plan against a fresh generation-less issue state
    exec_path = env / "state" / "exec.jsonl"
    exec_path.write_text("")
    p = recovery.plan(issue, step, set())
    assert p.action == "recover"
    assert not (p.reason or "").startswith("prerequisites broken")


@pytest.mark.parametrize("relative", [False, True])
def test_worktree_path_from_named_order(env, relative):
    state = env / "state"
    wt = env / "wt"
    wt.mkdir()
    order = state / "named.md"
    order.write_text(f"worktree_path={wt}\n")
    token = str(order.relative_to(get_config().root)) if relative else str(order)
    rec = {"idempotency_key": "x:y:1", "command": f"bash -o pipefail {token}"}
    assert recovery._worktree_path_for_issue(1, [rec]) == wt
    assert resume._worktree_path_for_resume(1, [rec]) == wt


def test_named_order_outside_dir_ignored(env):
    other = env / "elsewhere"
    other.mkdir()
    order = other / "named.md"
    order.write_text(f"worktree_path={env / 'wt'}\n")
    rec = {"idempotency_key": "x:y:1", "command": f"bash -o pipefail {order}"}
    assert recovery.order_path_in_command(rec["command"]) is None
    assert recovery._worktree_path_for_issue(1, [rec]) is None
    assert resume._worktree_path_for_resume(1, [rec]) is None
