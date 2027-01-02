"""recovery: plan (recover vs redispatch), requeue_phase and worktree lookup."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from ghdag.forge import get_forge

from issuesmith import recovery
from issuesmith.config import get_config, reset_config_cache
from issuesmith.queue import handler_for_failed_step, infer_redispatch_phase
from issuesmith.queue_store import QueueStore

CONSUMED = "idempotency key consumed; queue will bump ghdag generation at dispatch"


def _write_cfg(path, tmp_path, *, closing_pr=False):
    data = yaml.safe_load(path.read_text())
    data.setdefault("paths", {}).update(
        {
            "queue": str(tmp_path / "queue.jsonl"),
            "queue_state": str(tmp_path / "state.json"),
            "queue_lock": str(tmp_path / "queue.lock"),
            "metrics": str(tmp_path / "metrics.jsonl"),
            "exec_jsonl": str(tmp_path / "jobs" / "exec.jsonl"),
        }
    )
    handlers = {
        ph["handler"]: {"steps": [{"id": step} for step in ph.get("steps") or [ph["entry_step"]]]}
        for ph in data["phases"]
    }
    workflow = tmp_path / "workflow.yml"
    workflow.write_text(yaml.safe_dump({"handlers": handlers}))
    data["paths"]["workflow"] = str(workflow)
    if closing_pr:
        for ph in data["phases"]:
            if ph.get("role") == "implementation" and ph.get("writes_files", True):
                ph["advance_when"] = [*ph.get("advance_when", []), "closing_pr_exists"]
    path.write_text(yaml.safe_dump(data))
    reset_config_cache()


@pytest.fixture
def env(tmp_config, tmp_path, monkeypatch, local_forge_root):
    _write_cfg(tmp_config, tmp_path)
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS", "ISSUESMITH_READ_ONLY"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def closing_env(env, tmp_config):
    _write_cfg(tmp_config, env, closing_pr=True)
    return env


def _issue():
    return get_forge().issue_create("work", "body")


def _step_for(phase_name):
    return {p.name: p.entry_step for p in get_config().phases}[phase_name]


def _closing():
    return get_config().closing_phase()


def _labelled_phase():
    """A phase whose preconditions name labels (the bundled ``split`` phase)."""
    cfg = get_config()
    name = cfg.split_phase().name
    assert cfg.required_labels(name)
    return name


def _handler(step):
    return handler_for_failed_step(step, None)


def _key(handler, issue, gen=None):
    base = f"{get_config().workflow_name()}:{handler}:{issue}"
    return base if gen is None else f"{base}:{gen}"


def _exec(tmp_path, *records):
    (tmp_path / "jobs").mkdir(parents=True, exist_ok=True)
    with (tmp_path / "jobs" / "exec.jsonl").open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _setup_intact(tmp_path, handler, issue, *, consumed_key=None):
    """Worktree + frozen order + exec record naming both."""
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    jobs = tmp_path / "jobs"
    jobs.mkdir(exist_ok=True)
    order = jobs / "1-shell-order-a.md"
    order.write_text(f"issue_number={issue}\nworktree_path={wt}\n")
    _exec(
        tmp_path,
        {
            "idempotency_key": consumed_key or _key(handler, issue),
            "command": f"bash -o pipefail {order}",
        },
    )
    return wt, order


def _unconsumed_intact(tmp_path, issue, step):
    """Intact prerequisites where the idempotency key has no record."""
    handler = _handler(step)
    wt, order = _setup_intact(tmp_path, handler, issue, consumed_key="other:x:0")
    return handler, wt, order


# 1
def test_plan_recover_when_key_free_and_prerequisites_intact(env):
    issue = _issue()
    step = _step_for(get_config().phases[-1].name)
    _unconsumed_intact(env, issue, step)
    p = recovery.plan(issue, step, set())
    assert p.action == "recover"
    assert p.command == f"python3 -m issuesmith resume {issue} --from {step}"
    assert p.required_labels == frozenset()
    assert p.blocked_by is None


# 2
def test_plan_redispatch_when_nothing_recorded(env):
    issue = _issue()
    step = _step_for(_labelled_phase())
    phase = infer_redispatch_phase(step, None)
    assert phase == _labelled_phase()
    p = recovery.plan(issue, step, set())
    assert p.action == "redispatch"
    assert p.reason == "prerequisites broken: frozen order not found"
    assert p.required_labels == get_config().required_labels(phase)
    assert p.command == f"python3 -m issuesmith resume {issue} --phase {phase}"
    assert p.blocked_by is None


def test_plan_redispatch_when_worktree_path_unknown(env):
    issue = _issue()
    step = _step_for(get_config().phases[-1].name)
    jobs = env / "jobs"
    jobs.mkdir(exist_ok=True)
    (jobs / "1-shell-order-a.md").write_text(f"issue_number={issue}\n")
    p = recovery.plan(issue, step, set())
    assert p.action == "redispatch"
    assert p.reason == "prerequisites broken: worktree path not found"


def test_plan_redispatch_when_worktree_directory_missing(env):
    issue = _issue()
    step = _step_for(get_config().phases[-1].name)
    handler, wt, _order = _unconsumed_intact(env, issue, step)
    wt.rmdir()
    p = recovery.plan(issue, step, set())
    assert p.action == "redispatch"
    assert p.reason == f"prerequisites broken: worktree missing: {wt}"
    assert p.command.endswith(f"--phase {infer_redispatch_phase(step, None)}")


def test_plan_redispatch_when_frozen_order_missing(env):
    issue = _issue()
    step = _step_for(get_config().phases[-1].name)
    handler = _handler(step)
    wt = env / "wt"
    wt.mkdir()
    _exec(
        env,
        {"idempotency_key": "other:x:0", "command": f"run worktree_path={wt}"},
    )
    # a record for the handler exists, but no order file is on disk
    _exec(
        env,
        {
            "idempotency_key": _key(handler, issue, 20),
            "command": f"bash -o pipefail {env}/jobs/gone.md worktree_path={wt}",
        },
    )
    p = recovery.plan(issue, step, set())
    assert p.action == "redispatch"
    assert p.reason == "prerequisites broken: frozen order not found"


# 3
def test_generation_keys_available_with_installed_ghdag():
    assert recovery.generation_keys_available() is True


@pytest.mark.parametrize("suffix", [None, 1, 7, 15])
def test_plan_redispatch_when_key_consumed(env, suffix):
    issue = _issue()
    step = _step_for(_labelled_phase())
    handler = _handler(step)
    phase = infer_redispatch_phase(step, None)
    assert phase == _labelled_phase()
    _setup_intact(env, handler, issue, consumed_key=_key(handler, issue, suffix))
    p = recovery.plan(issue, step, set())
    assert p.action == "redispatch"
    assert p.reason == CONSUMED
    assert p.command == f"python3 -m issuesmith resume {issue} --phase {phase}"
    assert p.required_labels == get_config().required_labels(phase)


def test_generation_suffix_above_15_is_not_consumed(env):
    issue = _issue()
    step = _step_for(get_config().phases[-1].name)
    handler = _handler(step)
    _setup_intact(env, handler, issue, consumed_key=_key(handler, issue, 16))
    assert recovery.plan(issue, step, set()).action == "recover"


# 4
def _closing_step():
    return _step_for(_closing().name)


def _pr(issue, *, merge, body=None):
    forge = get_forge()
    forge.pr_create("main", f"feat/{issue}-{merge}", "change", body or f"Closes #{issue}")
    number = max(
        p["number"] for p in forge.pr_list(state="all")
    )
    if merge:
        forge.pr_merge(number)
    return number


class _RawPullsForge:
    """Local forge plus the raw ``pulls?state=`` REST read GitHub offers.

    The local forge's normalized ``pr_list`` hides merge metadata, so merged
    pull requests are only visible through the raw list.
    """

    def __init__(self, forge, root):
        self._forge = forge
        self._root = root

    def __getattr__(self, name):
        return getattr(self._forge, name)

    def api_request(self, path, *, method="GET", **kwargs):
        assert path.startswith("pulls?state=")
        want = path.split("state=")[1].split("&")[0]
        pulls = [json.loads(f.read_text()) for f in sorted((self._root / ".forge" / "pulls").glob("*.json"))]
        return [p for p in pulls if p["state"] == want]


def _raw_client(env):
    return _RawPullsForge(get_forge(), env / "forge")


def _consumed_closing(env, issue):
    step = _closing_step()
    handler = _handler(step)
    _exec(env, {"idempotency_key": _key(handler, issue), "command": "x"})
    return step


def test_closing_blocked_without_pull_request(closing_env):
    issue = _issue()
    step = _consumed_closing(closing_env, issue)
    assert _closing().name == infer_redispatch_phase(step, None)
    p = recovery.plan(issue, step, set())
    assert p.action == "redispatch"
    assert p.blocked_by == "no open or merged PR with Closes #N"


def test_closing_blocked_ignores_pull_request_of_other_issue(closing_env):
    issue = _issue()
    _pr(issue + 100, merge=False)
    step = _consumed_closing(closing_env, issue)
    assert recovery.plan(issue, step, set()).blocked_by is not None


def test_closing_not_blocked_with_open_pull_request(closing_env):
    issue = _issue()
    _pr(issue, merge=False)
    step = _consumed_closing(closing_env, issue)
    assert recovery.plan(issue, step, set()).blocked_by is None


def test_closing_not_blocked_with_merged_pull_request(closing_env):
    issue = _issue()
    _pr(issue, merge=True)
    step = _consumed_closing(closing_env, issue)
    client = _raw_client(closing_env)
    assert recovery.plan(issue, step, set(), client=client).blocked_by is None


def test_closing_blocked_when_prerequisites_broken_and_no_pull_request(closing_env):
    issue = _issue()
    step = _closing_step()
    p = recovery.plan(issue, step, set())
    assert p.reason.startswith("prerequisites broken:")
    assert p.blocked_by == "no open or merged PR with Closes #N"


def test_done_closing_phase_is_not_blocked_by_a_pr_reason(closing_env):
    issue = _issue()
    _pr(issue, merge=True)
    step = _consumed_closing(closing_env, issue)
    done = f"{get_config().label_namespace}:{_closing().name}-done"
    get_forge().issue_update(issue, labels_add=[done], labels_remove=[])
    p = recovery.plan(issue, step, {done}, client=_raw_client(closing_env))
    # the precondition fails on "<phase>-done present", which is not a PR reason
    assert p.blocked_by is None


def test_no_forge_lookup_without_closing_pr_exists(env):
    class Boom:
        def __getattr__(self, name):
            raise AssertionError(f"forge used: {name}")

    issue = _issue()
    step = _consumed_closing(env, issue)
    p = recovery.plan(issue, step, set(), client=Boom())
    assert p.blocked_by is None


# 5, 6
def _requeue_setup(env, *, consumed):
    issue = _issue()
    phase = _closing().name
    step = _step_for(phase)
    if consumed:
        _exec(env, {"idempotency_key": _key(_handler(step), issue), "command": "x"})
    return issue, phase


def _requests(issue):
    snap = QueueStore().snapshot()
    return [r for r in snap.requests.values() if r.issue == issue]


def test_requeue_adds_high_priority_recovery_request(env, capsys):
    issue, phase = _requeue_setup(env, consumed=True)
    QueueStore().add_in_flight(issue, "engine", phase=phase)
    assert [e["issue"] for e in QueueStore().snapshot().in_flight] == [issue]
    rc = recovery.requeue_phase(issue, phase=phase, reason="operator fix")
    out = capsys.readouterr()
    assert rc == 0
    body = json.loads(out.out)
    assert set(body) == {"request_id", "created"}
    assert body["created"] is True
    reqs = [r for r in _requests(issue) if r.request_id == body["request_id"]]
    assert len(reqs) == 1
    assert reqs[0].priority == "high"
    assert reqs[0].source == "recovery"
    assert list(reqs[0].requested_by) == ["operator fix"]
    labels = {
        lab["name"] for lab in get_forge().issue_get(issue, fields=["labels"])["labels"]
    }
    assert get_config().required_labels(phase) <= labels


def test_requeue_applies_required_labels_of_the_phase(env, capsys):
    issue = _issue()
    phase = _labelled_phase()
    _exec(env, {"idempotency_key": _key(_handler(_step_for(phase)), issue), "command": "x"})
    required = get_config().required_labels(phase)
    before = {
        lab["name"] for lab in get_forge().issue_get(issue, fields=["labels"])["labels"]
    }
    assert not required <= before
    assert recovery.requeue_phase(issue, phase=phase) == 0
    labels = {
        lab["name"] for lab in get_forge().issue_get(issue, fields=["labels"])["labels"]
    }
    assert required <= labels


def test_requeue_default_reason_is_recovery(env, capsys):
    issue, phase = _requeue_setup(env, consumed=True)
    assert recovery.requeue_phase(issue, phase=phase) == 0
    body = json.loads(capsys.readouterr().out)
    req = next(r for r in _requests(issue) if r.request_id == body["request_id"])
    assert list(req.requested_by) == ["recovery"]


def test_requeue_removes_stale_in_flight(env, capsys):
    issue, phase = _requeue_setup(env, consumed=True)
    QueueStore().add_in_flight(issue, "engine", phase=phase)
    assert recovery.requeue_phase(issue, phase=phase) == 0
    assert QueueStore().snapshot().in_flight == []


def test_requeue_refuses_recover_plan(env, capsys):
    issue = _issue()
    phase = get_config().phases[-1].name
    step = _step_for(phase)
    _unconsumed_intact(env, issue, step)
    assert recovery.requeue_phase(issue, phase=phase) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.startswith("requeue not needed:")
    assert f"resume {issue} --from {step}" in out.err
    assert _requests(issue) == []


def test_requeue_refuses_blocked_plan(closing_env, capsys):
    issue = _issue()
    phase = _closing().name
    _exec(closing_env, {"idempotency_key": _key(_handler(_step_for(phase)), issue), "command": "x"})
    assert recovery.requeue_phase(issue, phase=phase) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.strip() == "no open or merged PR with Closes #N"
    assert _requests(issue) == []


# 7
def _plan_after(env, issue, step):
    return recovery.plan(issue, step, set())


def _records_step():
    step = _step_for(get_config().phases[-1].name)
    return step, _handler(step)


def test_worktree_from_worktree_path_in_command(env):
    issue = _issue()
    step, handler = _records_step()
    wt = env / "direct"
    wt.mkdir()
    _exec(env, {"idempotency_key": _key(handler, issue), "command": f'run worktree_path={wt} x'})
    jobs = env / "jobs"
    jobs.mkdir(exist_ok=True)
    (jobs / "1-shell-order-a.md").write_text(f"issue_number={issue}\n")
    recs = recovery._handler_records(handler, issue)
    assert recovery._worktree_path_for_issue(issue, recs) == wt


def test_worktree_from_target_worktree_path_in_command(env):
    issue = _issue()
    _step, handler = _records_step()
    _exec(
        env,
        {"idempotency_key": _key(handler, issue, 2), "command": 'x target_worktree_path=rel/wt'},
    )
    recs = recovery._handler_records(handler, issue)
    assert recovery._worktree_path_for_issue(issue, recs) == env / "rel" / "wt"


def test_worktree_from_order_named_in_command_with_relative_path(env):
    issue = _issue()
    _step, handler = _records_step()
    jobs = env / "jobs"
    jobs.mkdir(exist_ok=True)
    (jobs / "named.md").write_text("target_worktree_path=trees/one\n")
    _exec(
        env,
        {"idempotency_key": _key(handler, issue), "command": "bash -o pipefail ./jobs/named.md"},
    )
    recs = recovery._handler_records(handler, issue)
    assert recovery._worktree_path_for_issue(issue, recs) == env / "trees" / "one"


def test_worktree_from_frozen_order_for_the_issue_only(env):
    issue = _issue()
    jobs = env / "jobs"
    jobs.mkdir(exist_ok=True)
    (jobs / "1-shell-order-a.md").write_text(f"issue_number={issue + 1}\nworktree_path=/other\n")
    assert recovery._worktree_path_for_issue(issue, []) is None
    (jobs / "2-shell-order-b.md").write_text(f"issue_number={issue}\nworktree_path=trees/mine\n")
    assert recovery._worktree_path_for_issue(issue, []) == env / "trees" / "mine"


def test_handler_records_match_base_and_suffixed_keys_only(env):
    _step, handler = _records_step()
    _exec(
        env,
        {"idempotency_key": _key(handler, 5), "command": "a"},
        {"idempotency_key": _key(handler, 5, 3), "command": "b"},
        {"idempotency_key": _key(handler, 55), "command": "c"},
    )
    assert [r["command"] for r in recovery._handler_records(handler, 5)] == ["a", "b"]


_ORDER_FORMS = {
    "end_of_line": "issue_number={n}\nworktree_path={wt}\n",
    "closing_quote": '"issue_number={n}" \\\nworktree_path={wt}\n',
    "before_space": "issue_number={n} target_worktree_path={wt}\n",
}


@pytest.mark.parametrize("form", sorted(_ORDER_FORMS))
def test_frozen_orders_do_not_match_an_issue_number_with_the_same_prefix(env, form):
    jobs = env / "jobs"
    jobs.mkdir(exist_ok=True)
    template = _ORDER_FORMS[form]
    other = jobs / "1-shell-order-a.md"
    other.write_text(template.format(n=123, wt="/other"))
    assert recovery.frozen_orders_for_issue(12) == []
    assert recovery._worktree_path_for_issue(12, []) is None
    mine = jobs / "2-shell-order-b.md"
    mine.write_text(template.format(n=12, wt="trees/mine"))
    assert recovery.frozen_orders_for_issue(12) == [mine]
    assert recovery.frozen_orders_for_issue(123) == [other]
    assert recovery._worktree_path_for_issue(12, []) == env / "trees" / "mine"
    assert recovery._worktree_path_for_issue(123, []) == Path("/other")


def test_plan_does_not_recover_from_the_order_of_a_longer_issue_number(env):
    issue = _issue()
    step = _step_for(get_config().phases[-1].name)
    longer = int(f"{issue}3")
    wt = env / "wt"
    wt.mkdir()
    jobs = env / "jobs"
    jobs.mkdir(exist_ok=True)
    (jobs / "1-shell-order-a.md").write_text(f"issue_number={longer}\nworktree_path={wt}\n")
    p = recovery.plan(issue, step, set())
    assert p.action == "redispatch"
    assert p.reason == "prerequisites broken: frozen order not found"
