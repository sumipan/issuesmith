"""Answering an andon: redesign, reject cleanup, restarts, history and closed rows.

Only process boundaries are replaced: ``ghdag`` child processes (``subprocess.run``)
and the forge's raw REST call (``api_request``).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from ghdag.forge import LocalForge

from issuesmith.andon import (
    AndonRecord,
    answer,
    answer_actions,
    answer_if_open,
    list_open_records,
    note,
    raise_andon,
    write_closed_andons,
)
from issuesmith.config import get_config, reset_config_cache
from issuesmith.contract import parse_frontmatter_fields
from issuesmith.queue_store import QueueStore

_REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLED = _REPO_ROOT / "src/issuesmith/lines/develop/files/issuesmith.yaml"
STEP = "implement"
RULE = "step.exit_nonzero"
TRANSIENT = {"failure_class": "TIMEOUT", "failed_step": STEP}


class _HttpForge(LocalForge):
    """LocalForge plus the raw REST call used to close a pull request."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.fail_api = False

    def api_request(self, path: str, *, method: str = "GET", **kwargs: Any) -> Any:
        self.calls.append((path, method, kwargs))
        if self.fail_api:
            raise RuntimeError("api down")
        if method == "PATCH" and path.startswith("pulls/") and kwargs.get("fields") == {
            "state": "closed"
        }:
            number = int(path.split("/")[1])
            pull = self._read_json(self._pull_path(number))
            pull["state"] = "closed"
            self._write_json(self._pull_path(number), pull)
        return {}


class _Ghdag:
    """Replacement for ``subprocess.run`` on ``ghdag`` argv; other argv run for real."""

    def __init__(self) -> None:
        self.rc = 0
        self.calls: list[list[str]] = []
        self._real = subprocess.run

    def __call__(self, argv, *args, **kwargs):
        if "ghdag" in list(argv):
            self.calls.append([str(a) for a in argv])
            return subprocess.CompletedProcess(argv, self.rc, stdout="", stderr="")
        return self._real(argv, *args, **kwargs)

    def verb(self, name: str) -> list[list[str]]:
        return [c for c in self.calls if name in c]


def _configure(tmp_path: Path, monkeypatch, *, drop_design: bool = False) -> None:
    data = yaml.safe_load(BUNDLED.read_text())
    paths = data.setdefault("paths", {})
    for key, name in {
        "queue": "queue.jsonl",
        "queue_state": "state.json",
        "queue_lock": "queue.lock",
        "exec_jsonl": "exec.jsonl",
        "done_dir": "done",
        "metrics": "metrics.jsonl",
    }.items():
        paths[key] = str(tmp_path / name)
    paths["workflow"] = str(BUNDLED.parent / "workflows/develop/workflow.yml")
    if drop_design:
        data["phases"] = [p for p in data["phases"] if p.get("role") != "design"]
    path = tmp_path / "issuesmith.yaml"
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(path))
    reset_config_cache()


@pytest.fixture
def env(tmp_path, monkeypatch, local_forge_root):
    _configure(tmp_path, monkeypatch)
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    yield tmp_path
    reset_config_cache()


@pytest.fixture
def forge(env) -> _HttpForge:
    return _HttpForge(env / "forge")


@pytest.fixture
def ghdag(env, monkeypatch) -> _Ghdag:
    rec = _Ghdag()
    monkeypatch.setattr(subprocess, "run", rec)
    return rec


def _metrics(env) -> list[dict]:
    path = env / "metrics.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def _issue(forge, body: str = "") -> int:
    return forge.issue_create("work", body)


def _labels(forge, issue: int) -> set[str]:
    return {lab["name"] for lab in forge.issue_get(issue, fields=["labels"])["labels"]}


def _label(phase: str, status: str) -> str:
    return f"{get_config().label_namespace}:{phase}-{status}"


def _raise(forge, env, issue, gen, *, step=STEP, rule=RULE, facts=None, kind="blocked") -> str:
    andon_id = f"issuesmith:{issue}:{step}:{gen}"
    raise_andon(
        forge,
        AndonRecord(
            id=andon_id,
            kind=kind,
            issue=issue,
            step=step,
            summary="stopped",
            rule_id=rule,
            facts=dict(facts or {}),
        ),
        metrics_path=env / "metrics.jsonl",
    )
    return andon_id


def _ans(forge, env, andon_id, action):
    return answer(forge, andon_id, action, metrics_path=env / "metrics.jsonl")


def _enqueue(issue: int) -> None:
    store = QueueStore()
    store.enqueue(
        issue=issue,
        phase=get_config().phases[-1].name,
        source="test",
        actor_kind="human",
        priority="high",
        requested_by=["test"],
    )
    store.add_in_flight(issue, "cursor")


def _in_flight(issue: int) -> bool:
    return any(e.get("issue") == issue for e in QueueStore().snapshot().in_flight)


def _queue_has(issue: int) -> bool:
    snap = QueueStore().snapshot()
    return _in_flight(issue) or any(
        r.issue == issue for rid, r in snap.requests.items() if rid in snap.active_order
    )


def _seed_exec(issue: int, step: str = STEP) -> None:
    path = get_config().paths.exec_jsonl
    row = {
        "uuid": f"uuid-{step}",
        "idempotency_key": f"issuesmith:develop:{issue}",
        "command": f"python3 -m issuesmith step {step}",
        "depends": [],
        "annotations": {"step_name": step},
    }
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


# --- redesign -----------------------------------------------------------------


def test_new_design_generation_drops_design_and_later_labels_and_triggers_design(forge, env, ghdag):
    cfg = get_config()
    design = cfg.design_phase()
    issue = _issue(forge)
    andon_id = _raise(forge, env, issue, 1)
    names = [p.name for p in cfg.phases]
    later = names[names.index(design.name) :]
    forge.issue_update(issue, labels_add=[_label(later[0], "done"), _label(later[-1], "running")])
    _enqueue(issue)

    assert _ans(forge, env, andon_id, "redesign") is None

    assert not any(_label(p, s) in _labels(forge, issue) for p in later for s in ("done", "running"))
    assert not _in_flight(issue)
    (argv,) = ghdag.verb("trigger")
    assert argv[argv.index("--handler") + 1] == design.handler
    assert str(issue) in argv


@pytest.mark.parametrize("case", ["trigger_fails", "no_design_phase", "step_not_after_design"])
def test_new_design_generation_failure_is_a_one_line_reason(forge, env, ghdag, monkeypatch, case):
    step = STEP
    if case == "no_design_phase":
        _configure(env, monkeypatch, drop_design=True)
    elif case == "step_not_after_design":
        step = get_config().design_phase().entry_step
    elif case == "trigger_fails":
        ghdag.rc = 4
    issue = _issue(forge)
    andon_id = _raise(forge, env, issue, 1, step=step)

    reason = _ans(forge, env, andon_id, "redesign")

    assert isinstance(reason, str) and reason and "\n" not in reason
    if case != "trigger_fails":
        assert ghdag.calls == []


# --- reject -------------------------------------------------------------------


def _rejectable(forge, env):
    issue = _issue(forge)
    andon_id = _raise(forge, env, issue, 1)
    pr = int(forge.pr_create("main", f"feat/issue-{issue}", "t", "b").rsplit("/", 1)[1])
    forge.issue_update(issue, labels_add=[_label(get_config().phases[-1].name, "running")])
    _enqueue(issue)
    return issue, andon_id, pr


def test_reject_closes_pull_request_issue_and_clears_labels_and_queue(forge, env, ghdag):
    issue, andon_id, pr = _rejectable(forge, env)

    assert _ans(forge, env, andon_id, "reject") is None

    assert forge.pr_get(pr)["state"].lower() == "closed"
    assert any(c["body"] for c in forge.get_issue_comments(pr))
    assert forge.calls[0][:2] == (f"pulls/{pr}", "PATCH")
    data = forge.issue_get(issue, fields=["state", "state_reason", "labels"])
    assert data["state"].lower() == "closed" and data["state_reason"] == "not_planned"
    ns = get_config().label_namespace
    assert not [n for n in _labels(forge, issue) if n.startswith(f"{ns}:")]
    assert not _queue_has(issue)


def test_reject_cleans_up_the_rest_when_closing_the_pull_request_fails(forge, env, ghdag):
    issue, andon_id, pr = _rejectable(forge, env)
    forge.fail_api = True

    assert _ans(forge, env, andon_id, "reject") is None

    assert forge.pr_get(pr)["state"].lower() != "closed"
    assert forge.issue_get(issue, fields=["state"])["state"].lower() == "closed"
    assert not [n for n in _labels(forge, issue) if n.endswith("-running") or "andon" in n]
    assert not _queue_has(issue)


# --- resume / widen -----------------------------------------------------------


def test_resume_restarts_the_andon_step(forge, env, ghdag):
    issue = _issue(forge)
    _seed_exec(issue)
    andon_id = _raise(forge, env, issue, 1)

    assert _ans(forge, env, andon_id, "resume") is None

    (argv,) = ghdag.verb("recover")
    assert argv[argv.index("--from") + 1] == STEP
    assert argv[argv.index("--issue") + 1] == str(issue)


def test_widen_adds_each_file_once_then_restarts(forge, env, ghdag):
    body = "```yaml\nbase_branch: main\nallow_paths:\n  - a.py\n```\n\ntext\n"
    issue = _issue(forge, body)
    _seed_exec(issue)
    andon_id = _raise(forge, env, issue, 1)

    assert _ans(forge, env, andon_id, "widen:a.py,b.py") is None

    new_body = forge.issue_get(issue, fields=["body"])["body"]
    assert parse_frontmatter_fields(new_body)["allow_paths"] == ["a.py", "b.py"]
    (argv,) = ghdag.verb("recover")
    assert argv[argv.index("--from") + 1] == STEP


@pytest.mark.parametrize("action", ["resume", f"resume_from_{STEP}"])
@pytest.mark.parametrize("failure", ["no_exec_state", "recover_fails"])
def test_failed_restart_is_a_one_line_reason_naming_the_step(forge, env, ghdag, failure, action):
    issue = _issue(forge)
    if failure == "recover_fails":
        _seed_exec(issue)
        ghdag.rc = 3
    andon_id = _raise(forge, env, issue, 1)

    reason = _ans(forge, env, andon_id, action)

    assert isinstance(reason, str) and STEP in reason and "\n" not in reason


def test_widen_on_an_issue_without_body_does_not_restart(forge, env, ghdag):
    issue = _issue(forge)
    _seed_exec(issue)
    andon_id = _raise(forge, env, issue, 1)

    reason = _ans(forge, env, andon_id, "widen:a.py")

    assert isinstance(reason, str) and f"#{issue}" in reason and "\n" not in reason
    assert ghdag.verb("recover") == []


def test_widen_on_a_body_without_yaml_block_names_the_issue(forge, env, ghdag):
    issue = _issue(forge, "no metadata here\n")
    _seed_exec(issue)
    andon_id = _raise(forge, env, issue, 1)

    reason = _ans(forge, env, andon_id, "widen:a.py")

    assert isinstance(reason, str) and f"#{issue}" in reason and "\n" not in reason
    assert ghdag.verb("recover") == []


def test_widen_with_failing_restart_is_a_one_line_reason(forge, env, ghdag):
    body = "```yaml\nbase_branch: main\nallow_paths:\n  - a.py\n```\n"
    issue = _issue(forge, body)
    _seed_exec(issue)
    ghdag.rc = 3
    andon_id = _raise(forge, env, issue, 1)

    reason = _ans(forge, env, andon_id, "widen:b.py")

    assert isinstance(reason, str) and f"#{issue}" in reason and STEP in reason
    assert "\n" not in reason


def test_answer_records_the_job_that_answered(forge, env, ghdag):
    issue = _issue(forge)
    andon_id = _raise(forge, env, issue, 1)

    answer(forge, andon_id, "reject", metrics_path=env / "metrics.jsonl", via="cli", via_job="job-1")

    (row,) = [r for r in _metrics(env) if r["event"] == "andon_answered"]
    assert row["via_job"] == "job-1" and row["via"] == "cli" and row["action"] == "reject"
    assert row["incident"]


# --- write_closed_andons ------------------------------------------------------


@pytest.mark.parametrize(
    ("close", "reason", "state_reason"),
    [(True, "issue_closed", "not_planned"), (False, "label_removed", None)],
)
def test_closed_andon_row_written_once_with_reason(forge, env, close, reason, state_reason):
    issue = _issue(forge)
    andon_id = _raise(forge, env, issue, 1)
    forge.issue_update(issue, labels_remove=[f"{get_config().label_namespace}:andon-blocked"])
    if close:
        forge.issue_close(issue, reason="not_planned")
    path = env / "metrics.jsonl"

    newest = write_closed_andons(forge, issue, metrics_path=path)
    again = write_closed_andons(forge, issue, after=newest, metrics_path=path)

    rows = [r for r in _metrics(env) if r["event"] == "andon_closed"]
    assert len(rows) == 1
    assert rows[0]["andon_id"] == andon_id and rows[0]["reason"] == reason
    assert rows[0].get("state_reason") == state_reason
    assert newest == forge.get_issue_comments(issue)[0]["created_at"]
    assert again == newest


# --- repeat history and answer_actions -----------------------------------------


def _default_resume(row: dict) -> str | None:
    return next(
        (a["action"] for a in row["actions"] if a["source"] == "default" and a["op"] == "resume"),
        None,
    )


def _open_row(forge, andon_id: str) -> dict:
    return next(r for r in list_open_records(forge) if r["id"] == andon_id)


def test_repeated_restarts_of_same_step_and_rule_change_the_default(forge, env, ghdag):
    issue = _issue(forge)
    first = _raise(forge, env, issue, 1, facts=TRANSIENT)
    default_first = _default_resume(_open_row(forge, first))
    _ans(forge, env, first, f"resume_from_{STEP}")
    second = _raise(forge, env, issue, 2, facts=TRANSIENT)
    row_second = _open_row(forge, second)
    _ans(forge, env, second, f"resume_from_{STEP}")
    third = _raise(forge, env, issue, 3, facts=TRANSIENT)
    row_third = _open_row(forge, third)

    assert default_first == f"resume_from_{STEP}"
    assert row_second["repeated"] and row_second["prior_reruns"] == 1
    assert _default_resume(row_second) not in (None, default_first)
    assert row_third["prior_reruns"] == 2 and _default_resume(row_third) is None
    assert not any(a["agent_may_answer"] for a in row_third["actions"])


@pytest.mark.parametrize("breaker", ["other_rule", "not_a_restart"])
def test_repeat_count_stops_at_other_rule_or_non_restart_answer(forge, env, ghdag, breaker):
    issue = _issue(forge)
    first = _raise(forge, env, issue, 1, facts=TRANSIENT)
    _ans(forge, env, first, f"resume_from_{STEP}")
    if breaker == "other_rule":
        mid = _raise(forge, env, issue, 2, rule="tests.interrupted", facts=TRANSIENT)
        _ans(forge, env, mid, f"resume_from_{STEP}")
    else:
        mid = _raise(forge, env, issue, 2, facts=TRANSIENT)
        _ans(forge, env, mid, "reject")
        forge.reopen_issue(issue)
    last = _raise(forge, env, issue, 3, facts=TRANSIENT)

    row = _open_row(forge, last)

    assert not row["repeated"]
    assert _default_resume(row) == f"resume_from_{STEP}"


def test_answer_actions_follow_the_repeat_count(env):
    andon = AndonRecord(
        id=f"issuesmith:1:{STEP}:1",
        kind="blocked",
        issue=1,
        step=STEP,
        summary="s",
        rule_id=RULE,
        facts=dict(TRANSIENT),
    )

    by_repeats = {n: answer_actions(andon, repeats=n) for n in (0, 1, 2)}

    defaults = {n: _default_resume({"actions": acts}) for n, acts in by_repeats.items()}
    assert defaults[0] == f"resume_from_{STEP}"
    assert defaults[1] not in (None, defaults[0])
    assert defaults[2] is None
    may = {n: any(a["agent_may_answer"] for a in acts) for n, acts in by_repeats.items()}
    assert may == {0: True, 1: False, 2: False}
    assert not any(a["agent_may_answer"] for a in answer_actions(andon, prior_reruns=1))


# --- answer_if_open -----------------------------------------------------------


def test_answer_if_open_with_unknown_id_changes_nothing(forge, env):
    issue = _issue(forge)
    _raise(forge, env, issue, 1)
    comments = forge.get_issue_comments(issue)
    labels = _labels(forge, issue)
    rows = _metrics(env)

    answer_if_open(forge, "issuesmith:999:implement:1", "resume", metrics_path=env / "metrics.jsonl")

    assert forge.get_issue_comments(issue) == comments
    assert _labels(forge, issue) == labels
    assert _metrics(env) == rows


def test_answer_if_open_answers_an_open_andon(forge, env):
    issue = _issue(forge)
    andon_id = _raise(forge, env, issue, 1)

    answer_if_open(forge, andon_id, "resume", metrics_path=env / "metrics.jsonl")

    assert not [r for r in list_open_records(forge) if r["id"] == andon_id]
    assert [r for r in _metrics(env) if r["event"] == "andon_answered"]


def test_answer_if_open_in_another_namespace_removes_that_namespaces_label(forge, env):
    issue = _issue(forge)
    other = "other"
    raise_andon(
        forge,
        AndonRecord(
            id=f"{other}:{issue}:{STEP}:1",
            kind="blocked",
            issue=issue,
            step=STEP,
            summary="s",
            namespace=other,
        ),
        metrics_path=env / "metrics.jsonl",
    )
    assert f"{other}:andon-blocked" in _labels(forge, issue)

    answer_if_open(
        forge,
        f"{other}:{issue}:{STEP}:1",
        "ack",
        metrics_path=env / "metrics.jsonl",
        namespace=other,
    )

    assert f"{other}:andon-blocked" not in _labels(forge, issue)
    assert [r for r in _metrics(env) if r["event"] == "andon_answered"]


def test_reject_still_closes_the_issue_when_the_queue_cannot_be_updated(forge, env, ghdag):
    issue, andon_id, pr = _rejectable(forge, env)
    lock = get_config().paths.queue_lock
    lock.unlink(missing_ok=True)
    lock.mkdir()

    assert _ans(forge, env, andon_id, "reject") is None

    assert forge.pr_get(pr)["state"].lower() == "closed"
    assert forge.issue_get(issue, fields=["state"])["state"].lower() == "closed"


def test_answer_if_open_without_a_client_does_nothing(env):
    assert answer_if_open(None, "issuesmith:1:implement:1", "resume") is None


def test_note_rejects_an_empty_key_and_an_unknown_andon(forge, env):
    issue = _issue(forge)
    andon_id = _raise(forge, env, issue, 1)

    with pytest.raises(ValueError):
        note(forge, andon_id, "", "v")
    with pytest.raises(KeyError):
        note(forge, "issuesmith:999:implement:1", "k", "v")


def test_answer_if_open_in_another_namespace_skips_an_unknown_andon(forge, env):
    issue = _issue(forge)
    comments = forge.get_issue_comments(issue)

    answer_if_open(
        forge,
        f"other:{issue}:{STEP}:1",
        "ack",
        metrics_path=env / "metrics.jsonl",
        namespace="other",
    )

    assert forge.get_issue_comments(issue) == comments
    assert _metrics(env) == []


def test_premise_confirmed_resumes_the_andon_step_with_force(forge, env, monkeypatch):
    import issuesmith.andon as andon_mod

    calls: list[tuple[int, str, bool]] = []

    def fake_resume(issue, from_step=None, force=False, **kwargs):
        calls.append((issue, from_step, force))
        return 0

    monkeypatch.setattr(andon_mod, "resume", fake_resume)
    issue = _issue(forge)
    andon_id = _raise(forge, env, issue, 1, step="design", rule="design.not_needed", kind="decision")

    assert _ans(forge, env, andon_id, "premise_confirmed") is None

    assert calls == [(issue, "design", True)]


# --- the label follows the andons still open ----------------------------------


def _raise_ns(forge, env, issue, gen, kind, namespace):
    andon_id = f"{namespace}:{issue}:{STEP}:{gen}"
    raise_andon(
        forge,
        AndonRecord(
            id=andon_id, kind=kind, issue=issue, step=STEP, summary="s", namespace=namespace
        ),
        metrics_path=env / "metrics.jsonl",
    )
    return andon_id


def _andon_labels(forge, issue):
    return {n for n in _labels(forge, issue) if ":andon-" in n}


@pytest.mark.parametrize("fn", ["answer", "answer_if_open"])
def test_answering_one_of_two_same_kind_keeps_the_other_listed(forge, env, ghdag, fn):
    issue = _issue(forge)
    first = _raise(forge, env, issue, 1)
    second = _raise(forge, env, issue, 2)
    call = answer if fn == "answer" else answer_if_open
    call(forge, first, "split", metrics_path=env / "metrics.jsonl")
    assert _andon_labels(forge, issue)
    assert [r["id"] for r in list_open_records(forge)] == [second]
    call(forge, second, "split", metrics_path=env / "metrics.jsonl")
    assert not _andon_labels(forge, issue)


@pytest.mark.parametrize("fn", ["answer", "answer_if_open"])
def test_answering_the_labelled_kind_restores_the_other_kind(forge, env, ghdag, fn):
    issue = _issue(forge)
    low = _raise(forge, env, issue, 1, kind="blocked")
    high = _raise(forge, env, issue, 2, kind="broken")
    assert _andon_labels(forge, issue) == {f"{get_config().label_namespace}:andon-broken"}
    call = answer if fn == "answer" else answer_if_open
    call(forge, high, "split", metrics_path=env / "metrics.jsonl")
    assert _andon_labels(forge, issue) == {f"{get_config().label_namespace}:andon-blocked"}
    assert [r["id"] for r in list_open_records(forge)] == [low]


def test_external_namespace_label_stays_while_another_of_its_kind_is_open(forge, env):
    issue = _issue(forge)
    other = "other"
    first = _raise_ns(forge, env, issue, 1, "blocked", other)
    second = _raise_ns(forge, env, issue, 2, "blocked", other)
    label = f"{other}:andon-blocked"
    answer_if_open(forge, first, "ack", metrics_path=env / "metrics.jsonl", namespace=other)
    assert label in _labels(forge, issue)
    answer_if_open(forge, second, "ack", metrics_path=env / "metrics.jsonl", namespace=other)
    assert label not in _labels(forge, issue)
