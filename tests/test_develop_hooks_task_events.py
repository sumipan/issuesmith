"""Task events handled by ``DevelopLineHooks`` and the failure comment it posts.

Covered: the failure comment and its recovery advice, the ``then`` phase requested from
the queue when a phase finishes (once per run of the previous phase), the running label on
start, the andon after the final rejection, pre-existing failure records, and that no hook
raises.

Only the forge is local (under ``tmp_path``); the queue is the real file queue of the test
config. No engine runs and nothing is triggered.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

import pytest
import yaml
from ghdag.dag import Task
from ghdag.forge import LocalForge, get_forge
from ghdag.metrics import FailureClass, TaskMetrics

from issuesmith.andon import from_comment
from issuesmith.config import get_config, reset_config_cache
from issuesmith.lines.develop import hooks as hooks_mod
from issuesmith.lines.develop.hooks import DevelopLineHooks, format_failure_comment
from issuesmith.ops.redo_check import write_redo_section
from issuesmith.preexisting_failures import parse_blocks, record_path
from issuesmith.task_failure import COMMENT_MARKER, parse_records

_PHASES = [
    {
        "name": "alpha", "role": "design", "entry_step": "a1", "handler": "alpha",
        "steps": ["a1", "a2"], "writes_files": False, "then": "beta",
    },
    {
        "name": "beta", "role": "implementation", "entry_step": "b1", "handler": "beta",
        "steps": ["b1"],
    },
]
_COMMIT = "a" * 40
_PREEXISTING = (
    "```issuesmith-preexisting\n"
    + json.dumps(
        {
            "target_repo": "example/target",
            "base_branch": "main",
            "failures": [
                {
                    "test_id": "t::test_old",
                    "file": "t.py",
                    "base_commit": _COMMIT,
                    "command": ["pytest", "t.py"],
                }
            ],
        }
    )
    + "\n```\n"
)


class Env:
    def __init__(self, root: Path, config_path: Path) -> None:
        self.root = root
        self.config_path = config_path

    @property
    def cfg(self):
        return get_config()

    def exec_records(self) -> list[dict]:
        path = self.cfg.paths.exec_jsonl
        if not path.is_file():
            return []
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]

    def exec_keys(self) -> list[str]:
        return [r["idempotency_key"] for r in self.exec_records()]

    def write_exec(self, *keys: str) -> None:
        path = self.cfg.paths.exec_jsonl
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            for key in keys:
                fh.write(json.dumps({"idempotency_key": key}) + "\n")

    def issue(self, *labels: str) -> int:
        number = get_forge().issue_create("t", "body")
        if labels:
            get_forge().issue_update(number, labels_add=list(labels))
        return number

    def labels(self, issue: int) -> set[str]:
        data = get_forge().issue_get(issue, fields=["labels"])
        return {lb["name"] for lb in data["labels"]}

    def comments(self, issue: int) -> list[str]:
        return [c["body"] for c in get_forge().get_issue_comments(issue)]

    def task(self, issue: int, step: str, *, handler: str = "alpha",
             workflow: str = "issuesmith", result: Path | None = None) -> Task:
        return Task(
            uuid="u1",
            command="true",
            idempotency_key=f"{workflow}:{handler}:{issue}",
            annotations={"step_name": step},
            result_path=str(result) if result else None,
        )


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    state = tmp_path / "state"
    data["paths"] = {
        "workflow": str(tmp_path / "wf" / "develop" / "workflow.yml"),
        "template_dir": str(tmp_path / "wf" / "develop" / "prompts"),
        "worktrees_dir": str(tmp_path / "worktrees"),
        "exec_jsonl": str(state / "exec.jsonl"),
        "metrics": str(state / "metrics.jsonl"),
        "queue": str(state / "queue.jsonl"),
        "queue_state": str(state / "queue_state.json"),
        "queue_lock": str(state / "queue.lock"),
        "done_dir": str(state / "done"),
    }
    data["phases"] = _PHASES
    data["steps"] = {s: {"module": "x.y", "requires": []} for s in ("a1", "a2", "b1")}
    data["metrics"] = {"done_step": "b1"}
    data["terminal_labels"] = ["issuesmith:beta-done"]
    data.pop("milestone_label", None)
    data.pop("milestone_chain", None)
    tmp_config.write_text(yaml.safe_dump(data))
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_TASK_RECORDS"):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    e = Env(tmp_path, tmp_config)
    return e


def _metrics(failure_class=None, *, stderr_path=None) -> TaskMetrics:
    return TaskMetrics(
        uuid="u1", engine="claude", model=None, wall_time_sec=1.0, token_count=None,
        status="failure", started_at=0.0, finished_at=1.0,
        failure_class=failure_class, stderr_path=stderr_path,
    )


def _fail(env: Env, issue: int, step: str = "a1", *, rc: int = 3, stderr: str = "boom",
          failure_class=None, task: Task | None = None) -> None:
    DevelopLineHooks().on_task_failure(
        "u1", task or env.task(issue, step), rc, stderr, _metrics(failure_class)
    )


def _succeed(env: Env, issue: int, step: str, *, uuid: str = "u1", **kw) -> None:
    DevelopLineHooks().on_task_success(uuid, env.task(issue, step, **kw), _metrics())


def _active_requests(issue: int, phase: str):
    from issuesmith.queue_store import QueueStore

    store = QueueStore()
    snap = store.snapshot()
    return [
        r for r in (store.effective_request(snap, rid) for rid in snap.active_order)
        if r is not None and r.issue == issue and r.phase == phase
    ]


def _park(env: Env, issue: int, phase: str) -> None:
    from datetime import datetime, timezone

    from issuesmith.queue_store import QueueStore, ResumePayload, waiting_deps_transition

    store = QueueStore()
    rid = store.enqueue(
        issue=issue, phase=phase, source="resume", actor_kind="human",
        priority="high", requested_by=["resume"],
        resume_payload=ResumePayload(
            from_step="a1", handler="alpha", workflow="issuesmith", force=False,
        ),
    ).request_id
    store.apply_waiting_deps(
        waiting_deps_transition(store.snapshot(), {rid: True}, now=datetime.now(timezone.utc))
    )
    assert [e.issue for e in store.snapshot().waiting_deps] == [issue]


def test_failure_of_run_parked_for_deps_posts_no_comment_and_no_andon(env):
    issue = env.issue("issuesmith:alpha-running")
    _park(env, issue, "alpha")

    _fail(env, issue, "a1", rc=1)

    assert env.comments(issue) == []
    labels = env.labels(issue)
    assert not any(x.startswith("issuesmith:andon") for x in labels)
    assert "issuesmith:alpha-running" not in labels
    assert "issuesmith:alpha-ready" not in labels


def test_failure_with_other_phase_parked_still_posts_comment(env):
    issue = env.issue()
    _park(env, issue, "beta")

    _fail(env, issue, "a1", rc=1)

    assert any(c.startswith(COMMENT_MARKER) for c in env.comments(issue))


# --- failure comment ---------------------------------------------------------


def test_failure_posts_comment_with_step_exit_code_class_and_stderr_tail(env):
    issue = env.issue()
    stderr = "\n".join(f"line {i}" for i in range(100))

    _fail(env, issue, "a2", rc=7, stderr=stderr, failure_class=FailureClass.PROCESS_ERROR)

    (body,) = [c for c in env.comments(issue) if c.startswith(COMMENT_MARKER)]
    assert body.startswith(COMMENT_MARKER)
    assert "- step: `a2`" in body
    assert "- exit code: `7`" in body
    assert "- failure class: `PROCESS_ERROR`" in body
    assert "line 99" in body and "line 70" in body
    assert "line 69" not in body
    (record,) = parse_records(body)
    assert record["step"] == "a2" and record["returncode"] == 7
    assert record["failure_class"] == "PROCESS_ERROR"
    assert body.rstrip().endswith("```")


def test_failure_comment_keeps_only_the_last_1500_characters_of_stderr():
    body = format_failure_comment(
        issue=1, handler="alpha", step="a1", task_uuid="u1", returncode=1,
        failure_class=None, stderr_text="x" * 5000, engine=None, stderr_path=None,
    )

    tail = body.split("```text\n")[1].split("\n```")[0]
    assert tail == "..." + "x" * 1500
    assert "- failure class: `-`" in body


def test_failure_comment_without_stderr_has_no_text_block():
    body = format_failure_comment(
        issue=4, handler="alpha", step="a1", task_uuid="u1", returncode=1,
        failure_class="TIMEOUT", stderr_text="  \n", engine="claude", stderr_path="/x/err",
    )

    assert "```text" not in body
    assert "- stderr path: `/x/err`" in body
    assert "resume 4 --from a1 --handler alpha" in body


@pytest.mark.parametrize(
    ("failure_class", "advice"),
    [
        (FailureClass.TIMEOUT, "the step hit the task time limit"),
        (FailureClass.INTERACTIVE_PROMPT, "the engine stopped on a question"),
        (FailureClass.PROCESS_ERROR, None),
        (None, None),
    ],
)
def test_recovery_advice_matches_the_failure_class(env, failure_class, advice):
    issue = env.issue()

    _fail(env, issue, failure_class=failure_class)

    (body,) = [c for c in env.comments(issue) if c.startswith(COMMENT_MARKER)]
    recovery = [x for x in body.splitlines() if x.startswith("RECOVERY:")]
    if advice is None:
        assert recovery == []
    else:
        assert len(recovery) == 1 and advice in recovery[0]


def test_failure_of_an_unparsable_key_posts_nothing(env):
    issue = env.issue()
    task = env.task(issue, "a1", workflow="other")

    _fail(env, issue, task=task)

    assert env.comments(issue) == []


# --- running label on start --------------------------------------------------


def test_start_marks_phase_running_and_clears_andon_labels(env):
    issue = env.issue("issuesmith:alpha-ready", "issuesmith:andon-decision")

    DevelopLineHooks().on_task_start("u1", env.task(issue, "a1"))

    labels = env.labels(issue)
    assert "issuesmith:alpha-running" in labels
    assert "issuesmith:alpha-ready" not in labels
    assert not any(x.startswith("issuesmith:andon") for x in labels)


def _raise_decision(issue: int, step: str = "a1"):
    from issuesmith.andon import AndonRecord, raise_andon

    andon = AndonRecord(
        id=f"issuesmith:{issue}:{step}:0", kind="decision", issue=issue, step=step,
        summary="needs a call", options=["approve", "reject"],
    )
    raise_andon(get_forge(), andon)
    return andon


def test_start_keeps_the_label_of_an_unanswered_andon(env):
    from issuesmith.andon import answer, list_open

    issue = env.issue("issuesmith:alpha-ready")
    andon = _raise_decision(issue)
    assert "issuesmith:andon-decision" in env.labels(issue)

    DevelopLineHooks().on_task_start("u1", env.task(issue, "a1"))

    labels = env.labels(issue)
    assert "issuesmith:andon-decision" in labels
    assert "issuesmith:alpha-running" in labels
    assert [a.id for a in list_open(get_forge())] == [andon.id]
    answer(get_forge(), andon.id, "approve", answered_by="human", metrics_path=env.root / "m.jsonl")


def test_start_clears_the_label_of_an_answered_andon(env):
    from issuesmith.andon import answer

    issue = env.issue("issuesmith:alpha-ready")
    andon = _raise_decision(issue)
    answer(get_forge(), andon.id, "approve", answered_by="human", metrics_path=env.root / "m.jsonl")
    get_forge().issue_update(issue, labels_add=["issuesmith:andon-decision"])

    DevelopLineHooks().on_task_start("u1", env.task(issue, "a1"))

    assert not any(x.startswith("issuesmith:andon") for x in env.labels(issue))


def test_start_keeps_andon_label_when_comments_cannot_be_read(env, monkeypatch):
    issue = env.issue("issuesmith:alpha-ready", "issuesmith:andon-decision")
    forge = get_forge()

    def boom(*_a, **_k):
        raise RuntimeError("no comments")

    monkeypatch.setattr(type(forge), "get_issue_comments", boom)

    DevelopLineHooks().on_task_start("u1", env.task(issue, "a1"))

    labels = env.labels(issue)
    assert "issuesmith:andon-decision" in labels
    assert "issuesmith:alpha-running" in labels


def test_start_of_an_unknown_step_changes_no_phase_label(env):
    issue = env.issue("issuesmith:alpha-ready")

    DevelopLineHooks().on_task_start("u1", env.task(issue, "-"))

    assert env.labels(issue) == {"issuesmith:alpha-ready"}


# --- then phase --------------------------------------------------------------


def test_last_step_requests_then_phase_and_marks_done(env):
    issue = env.issue("issuesmith:alpha-running")

    _succeed(env, issue, "a2")

    (req,) = _active_requests(issue, "beta")
    assert req.source == "queue-chain"
    labels = env.labels(issue)
    assert "issuesmith:alpha-done" in labels
    assert not labels & {"issuesmith:beta-running", "issuesmith:beta-ready"}


def test_step_that_is_not_the_last_requests_nothing(env):
    issue = env.issue("issuesmith:alpha-running")

    _succeed(env, issue, "a1")

    assert _active_requests(issue, "beta") == []
    assert env.labels(issue) == {"issuesmith:alpha-running"}


def test_then_phase_not_admitting_the_issue_only_marks_phase_done(env):
    issue = env.issue("issuesmith:alpha-running", "issuesmith:beta-ready")

    _succeed(env, issue, "a2")

    assert _active_requests(issue, "beta") == []
    labels = env.labels(issue)
    assert "issuesmith:beta-running" not in labels
    assert "issuesmith:beta-ready" in labels


def test_same_task_uuid_twice_leaves_one_request(env):
    issue = env.issue("issuesmith:alpha-running")

    _succeed(env, issue, "a2")
    _succeed(env, issue, "a2")

    assert len(_active_requests(issue, "beta")) == 1


def test_new_task_uuid_after_completed_request_adds_second_request(env):
    from issuesmith.queue_store import QueueStore

    issue = env.issue("issuesmith:alpha-running")
    _succeed(env, issue, "a2")
    (first,) = _active_requests(issue, "beta")
    store = QueueStore()
    store.complete(first.request_id, outcome="dispatched")
    assert _active_requests(issue, "beta") == []

    get_forge().issue_update(
        issue, labels_remove=["issuesmith:alpha-done"], labels_add=["issuesmith:alpha-running"]
    )
    _succeed(env, issue, "a2", uuid="u2")

    (second,) = _active_requests(issue, "beta")
    assert second.request_id != first.request_id


def test_enqueue_failure_warns_and_still_marks_phase_done(env, monkeypatch, caplog):
    import issuesmith.queue as queue_mod

    issue = env.issue("issuesmith:alpha-running")

    def boom(*a, **k):
        raise RuntimeError("queue locked")

    monkeypatch.setattr(queue_mod, "enqueue_then_phase", boom)

    with caplog.at_level(logging.WARNING):
        _succeed(env, issue, "a2")

    assert any(
        f"[develop_hooks] then: could not enqueue beta for #{issue}" in r.getMessage()
        for r in caplog.records
    )
    assert "issuesmith:alpha-done" in env.labels(issue)


# --- andon after the final rejection ----------------------------------------


def _redo_result(env: Env, payload: dict) -> Path:
    path = env.root / "result.md"
    with path.open("w", encoding="utf-8") as fh:
        fh.write("reply\n")
        write_redo_section(fh, payload)
    return path


def _reject(env: Env, issue: int, result: Path | None, *, is_final: bool, step="b1") -> None:
    task = env.task(issue, step, handler="beta", result=result)
    DevelopLineHooks().on_task_rejected("u1", task, 2, is_final, _metrics())


def _andons(env: Env, issue: int):
    return [a for a in map(from_comment, env.comments(issue)) if a is not None]


def test_final_rejection_with_violations_raises_decision_andon_with_options(env):
    issue = env.issue("issuesmith:beta-running")
    result = _redo_result(env, {
        "step": "b1",
        "violations": [{"rule_id": "pr_scope.out_of_allow", "message": "m", "location": "x.py"}],
    })

    _reject(env, issue, result, is_final=True)

    (andon,) = _andons(env, issue)
    assert andon.kind == "decision" and andon.issue == issue and andon.step == "b1"
    assert andon.options == ["widen:x.py", "redesign", "split", "reject"]
    assert "issuesmith:andon-decision" in env.labels(issue)


def test_final_rejection_without_violations_offers_redesign_and_reject(env):
    issue = env.issue("issuesmith:beta-running")
    result = _redo_result(env, {"step": "b1", "violations": []})

    _reject(env, issue, result, is_final=True)

    (andon,) = _andons(env, issue)
    assert andon.options == ["redesign", "reject"]
    assert "issuesmith:andon-decision" in env.labels(issue)


def test_rejection_that_is_not_final_raises_nothing(env):
    issue = env.issue("issuesmith:beta-running")
    result = _redo_result(env, {"step": "b1", "violations": []})

    _reject(env, issue, result, is_final=False)

    assert env.comments(issue) == []
    assert env.labels(issue) == {"issuesmith:beta-running"}


def _assert_unreadable_andon(env: Env, issue: int, code: str, step: str = "b1") -> None:
    from issuesmith.andon import redesign_options

    (andon,) = _andons(env, issue)
    assert andon.kind == "decision" and andon.step == step
    assert andon.options == [*redesign_options(step), "reject"] == ["redesign", "reject"]
    assert andon.facts["trigger"] == "repair_limit"
    assert andon.facts["redo_result"] == code
    assert "the redo result could not be read" in andon.summary
    assert andon.summary.startswith(f"requires evaluation failed after redo limit in step {step}")


def test_final_rejection_without_result_path_raises_andon(env):
    issue = env.issue("issuesmith:beta-running")

    _reject(env, issue, None, is_final=True)

    _assert_unreadable_andon(env, issue, "no_result_path")


def test_final_rejection_with_missing_result_file_raises_andon(env):
    issue = env.issue("issuesmith:beta-running")

    _reject(env, issue, env.root / "missing.md", is_final=True)

    _assert_unreadable_andon(env, issue, "result_missing")


def test_final_rejection_without_a_redo_section_raises_andon(env):
    issue = env.issue("issuesmith:beta-running")
    plain = env.root / "plain.md"
    plain.write_text("no redo here\n")

    _reject(env, issue, plain, is_final=True)

    _assert_unreadable_andon(env, issue, "no_redo_section")


def test_final_rejection_with_broken_json_raises_andon(env):
    issue = env.issue("issuesmith:beta-running")
    broken = env.root / "broken.md"
    broken.write_text("reply\n```issuesmith-redo\n{not json\n```\n")

    _reject(env, issue, broken, is_final=True)

    _assert_unreadable_andon(env, issue, "no_redo_section")


def test_final_rejection_with_section_without_step_raises_andon(env):
    issue = env.issue("issuesmith:beta-running")
    result = _redo_result(env, {"violations": []})

    _reject(env, issue, result, is_final=True)

    _assert_unreadable_andon(env, issue, "no_step")


def test_final_rejection_with_non_utf8_result_does_not_raise(env):
    issue = env.issue("issuesmith:beta-running")
    bad = env.root / "bad.md"
    bad.write_bytes(b"\xff\xfe\x80 not utf-8\n")

    _reject(env, issue, bad, is_final=True)

    _assert_unreadable_andon(env, issue, "no_redo_section")


def test_unreadable_final_rejection_on_an_issue_with_an_andon_label_adds_nothing(env):
    issue = env.issue("issuesmith:beta-running", "issuesmith:andon-decision")

    _reject(env, issue, None, is_final=True)

    assert _andons(env, issue) == []


def test_final_rejection_of_a_task_not_from_a_configured_line_posts_nothing(env):
    issue = env.issue("issuesmith:beta-running")
    task = Task(
        uuid="u1", command="true", idempotency_key=f"other:beta:{issue}",
        annotations={"step_name": "b1"}, result_path=None,
    )

    DevelopLineHooks().on_task_rejected("u1", task, 2, True, _metrics())

    assert env.comments(issue) == []


# --- task.failed andon -------------------------------------------------------


def test_failure_without_retry_raises_one_task_failed_andon(env):
    from issuesmith.andon import list_open_records

    issue = env.issue("issuesmith:alpha-running")

    _fail(env, issue, "a1", failure_class=FailureClass.PROCESS_ERROR)

    (andon,) = _andons(env, issue)
    assert andon.kind == "broken" and andon.rule_id == "task.failed"
    assert andon.step == "a1"
    assert "a1" in andon.summary and "PROCESS_ERROR" in andon.summary
    assert "python3 -m issuesmith resume" in andon.summary
    assert any(r["issue"] == issue for r in list_open_records(get_forge()))
    labels = env.labels(issue)
    assert "issuesmith:alpha-running" not in labels
    assert "issuesmith:andon-broken" in labels


def test_task_failed_andon_carries_failure_class_and_stderr_tail(env):
    issue = env.issue("issuesmith:alpha-running")

    _fail(env, issue, "a1", stderr="line1\n```fence```\nerror[CONFIG_ERROR]: bad",
          failure_class=FailureClass.PROCESS_ERROR)

    (andon,) = _andons(env, issue)
    assert andon.facts["failure_class"] == "PROCESS_ERROR"
    assert "error[CONFIG_ERROR]: bad" in andon.facts["stderr_tail"]
    assert "```" not in andon.facts["stderr_tail"]
    from issuesmith.andon import classify_cause

    assert classify_cause(andon) == "line_defect"


def test_failure_marked_engine_error_is_retried_and_raises_no_andon(env):
    issue = env.issue("issuesmith:alpha-running")
    done = env.cfg.paths.done_dir
    done.mkdir(parents=True, exist_ok=True)
    (done / "u1").write_text("ENGINE_ERROR\n")

    _fail(env, issue, "a1", failure_class=FailureClass.ENGINE_ERROR)

    assert _andons(env, issue) == []
    assert not any(lb.startswith("issuesmith:andon-") for lb in env.labels(issue))


def test_failure_on_an_issue_with_an_andon_label_raises_no_second_andon(env):
    issue = env.issue("issuesmith:alpha-running", "issuesmith:andon-decision")

    _fail(env, issue, "a1", failure_class=FailureClass.PROCESS_ERROR)

    assert _andons(env, issue) == []


# --- pre-existing failures ---------------------------------------------------


def _preexisting_rows(env: Env) -> list[dict]:
    path = record_path(env.cfg)
    assert path.parent == env.cfg.paths.exec_jsonl.parent
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_preexisting_failures_in_the_result_are_recorded(env, outcome):
    issue = env.issue()
    result = env.root / "result.md"
    result.write_text("reply\n" + _PREEXISTING)
    assert len(parse_blocks(result.read_text())) == 1
    task = env.task(issue, "a1", result=result)

    if outcome == "success":
        DevelopLineHooks().on_task_success("u1", task, _metrics())
    else:
        DevelopLineHooks().on_task_failure("u1", task, 1, "", _metrics())

    (row,) = _preexisting_rows(env)
    assert row["issue"] == issue and row["step"] == "a1"
    assert row["target_repo"] == "example/target"
    assert row["test_id"] == "t::test_old"


def test_result_without_a_preexisting_block_records_nothing(env):
    issue = env.issue()
    result = env.root / "result.md"
    result.write_text("reply only\n")

    DevelopLineHooks().on_task_success("u1", env.task(issue, "a1", result=result), _metrics())

    assert _preexisting_rows(env) == []


# --- hooks never raise -------------------------------------------------------


def _boom(*_a, **_k):
    raise RuntimeError("forge down")


def _break_runner_config(env: Env) -> None:
    env.config_path.write_text("phases: [unclosed\n")
    reset_config_cache()


def _break_line_config(env: Env) -> None:
    line = env.root / "line.yaml"
    line.write_text(env.config_path.read_text())
    data = yaml.safe_load(env.config_path.read_text())
    data["line_configs"] = {"other": str(line)}
    env.config_path.write_text(yaml.safe_dump(data))
    reset_config_cache()
    line.write_text("phases: [unclosed\n")


def _run_hook(env: Env, hook: str, task: Task) -> None:
    hooks = DevelopLineHooks()
    metrics = _metrics(FailureClass.TIMEOUT)
    if hook == "start":
        hooks.on_task_start("u1", task)
    elif hook == "success":
        hooks.on_task_success("u1", task, metrics)
    elif hook == "failure":
        hooks.on_task_failure("u1", task, 1, "err", metrics)
    else:
        hooks.on_task_rejected("u1", task, 2, True, metrics)


@pytest.mark.parametrize(
    ("hook", "breakage", "logged"),
    [
        ("start", "runner_config", "[develop_hooks] on_task_start failed"),
        ("success", "runner_config", "[develop_hooks] preexisting success record failed"),
        ("failure", "runner_config", "[develop_hooks] config load failed"),
        ("start", "line_config", "[develop_hooks] line config 'other' load failed"),
        ("success", "line_config", "[develop_hooks] line config 'other' load failed"),
        ("failure", "line_config", "[develop_hooks] line config 'other' load failed"),
        ("rejected", "line_config", "[develop_hooks] line config 'other' load failed"),
        ("failure", "issue_comment", "[develop_hooks] failure comment failed"),
        ("success", "issue_get", "[develop_hooks] then: issue read failed"),
        ("start", "issue_get", "label projection failed"),
        ("failure", "issue_get", "label projection failed"),
        ("failure", "issue_get", "task failure andon failed"),
        ("start", "issue_update", "label projection failed"),
        ("success", "issue_update", "label projection failed"),
        ("rejected", "issue_update", "attention projection failed"),
    ],
)
def test_hooks_do_not_raise_on_config_or_forge_failures(
    env, monkeypatch, caplog, capsys, hook, breakage, logged
):
    issue = env.issue()
    result = _redo_result(env, {"step": "b1", "violations": []})
    workflow = "issuesmith"
    if breakage == "runner_config":
        _break_runner_config(env)
    elif breakage == "line_config":
        _break_line_config(env)
        workflow = "other"
    else:
        monkeypatch.setattr(LocalForge, breakage, _boom)
    task = env.task(issue, "a2", workflow=workflow, result=result)

    with caplog.at_level(logging.WARNING):
        _run_hook(env, hook, task)

    assert logged in caplog.text or logged in capsys.readouterr().err


def test_rejected_hook_does_not_raise_when_runner_config_is_broken(env):
    issue = env.issue()
    result = _redo_result(env, {"step": "b1", "violations": []})
    task = env.task(issue, "b1", handler="beta", result=result)
    _break_runner_config(env)

    _run_hook(env, "rejected", task)


def test_rejected_hook_warns_when_runner_config_is_broken(env, caplog):
    issue = env.issue()
    result = _redo_result(env, {"step": "b1", "violations": []})
    task = env.task(issue, "b1", handler="beta", result=result)
    _break_runner_config(env)

    with caplog.at_level(logging.WARNING):
        _run_hook(env, "rejected", task)

    assert "[develop_hooks] config load failed" in caplog.text


# --- secrets in stderr -------------------------------------------------------

_TOKEN = "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7aC0eF3hJ6"


def test_failure_redacts_token_in_comment_record_and_andon(env):
    from issuesmith.andon import classify_cause

    issue = env.issue("issuesmith:alpha-running")

    _fail(env, issue, "a1", stderr=f"token {_TOKEN}\nerror[CONFIG_ERROR]: bad",
          failure_class=FailureClass.PROCESS_ERROR)

    comments = env.comments(issue)
    failure = next(c for c in comments if COMMENT_MARKER in c)
    assert _TOKEN not in failure
    assert "[REDACTED:github_token]" in failure
    (record,) = parse_records(failure)
    assert "[REDACTED:github_token]" in record["stderr_tail"]
    (andon,) = _andons(env, issue)
    assert _TOKEN not in andon.facts["stderr_tail"]
    assert "[REDACTED:github_token]" in andon.facts["stderr_tail"]
    assert classify_cause(andon) == "line_defect"


def test_token_across_the_cut_point_leaks_no_fragment(env):
    issue = env.issue("issuesmith:alpha-running")
    filler = "x" * 60
    token_line = "x" * 9 + " " + _TOKEN + " " + "x" * 9
    lines = [filler] * 10 + [token_line] + [filler] * 24
    tail30 = "\n".join(lines[-30:])
    start = len(tail30) - 1500
    assert len(tail30) > 1500
    assert tail30.index(_TOKEN) < start < tail30.index(_TOKEN) + len(_TOKEN)
    stderr = "\n".join(lines)

    _fail(env, issue, "a1", stderr=stderr, failure_class=FailureClass.PROCESS_ERROR)

    texts = env.comments(issue)
    (andon,) = _andons(env, issue)
    texts.append(andon.facts["stderr_tail"])
    for text in texts:
        for k in range(len(_TOKEN) - 7):
            assert _TOKEN[k : k + 8] not in text
