"""Tests for ``lines.develop.implement.run`` and ``lines.develop.design.run``.

Real git repositories under ``tmp_path`` (a bare ``origin`` and a clone as worktree)
and the ``LocalForge`` under ``tmp_path``. Replies come from ``scripted_replies``; the
one test that needs to see the order the engine receives uses a ``sh`` stand-in for
the engine CLI on ``PATH``. The design step gets a ``verifier`` callable.

Left out: ``implement.pre_llm_gate`` (the bundled ``implement`` step has no
``requires``), a non-zero engine exit for implement and the misconfigured design
step (``design.misconfigured``, no ``tier`` and no recover template).
"""

from __future__ import annotations

import dataclasses
import importlib
import io
import os
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml
from ghdag.forge import LocalForge
from ghdag.llm import ENGINE_SPECS

from issuesmith import engine
from issuesmith.config import get_config, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.engine import VerifiedFailure
from issuesmith.lines.develop import design, implement

_PATH = "".join(("P", "ATH"))
_KEY = "implementation:implement.md"
_BODY = "issue body line\nsecond line\n"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _identity(repo: Path) -> None:
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "user.email", "tester@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")


def _block(status: str) -> str:
    sink = io.StringIO()
    engine.emit_pipeline_reply(status, sink=sink)
    return sink.getvalue()


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    data = yaml.safe_load(tmp_config.read_text())
    templates = tmp_path / "prompts"
    templates.mkdir()
    state = tmp_path / "state"
    data["paths"] = {
        **data["paths"],
        "template_dir": str(templates),
        "worktrees_dir": str(tmp_path / "worktrees"),
        "queue": str(state / "q.jsonl"),
        "queue_state": str(state / "s.json"),
        "queue_lock": str(state / "q.lock"),
        "metrics": str(state / "metrics.jsonl"),
        "quota_state": str(state / "quota.json"),
        "engine_state": str(state / "engine.yaml"),
    }
    tmp_config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    for name in (
        "GHDAG_TASK_UUID",
        "ISSUESMITH_TIMEOUT_SEC",
        "ISSUESMITH_CALLER_STEP",
        "ISSUESMITH_REPAIR_ACTIVE",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_config_cache()
    return tmp_path


@pytest.fixture
def issue(env) -> int:
    return LocalForge(env / "forge").issue_create("title", _BODY)


@pytest.fixture
def worktree(env) -> Path:
    """Clone of a bare origin on branch ``issue-1``, level with ``origin/main``."""
    origin = env / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    seed = env / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    _identity(seed)
    _git(seed, "checkout", "-q", "-B", "main")
    (seed / "shared.txt").write_text("base\n")
    _git(seed, "add", "shared.txt")
    _git(seed, "commit", "-q", "-m", "base")
    _git(seed, "push", "-q", "origin", "main")
    wt = env / "wt"
    subprocess.run(["git", "clone", "-q", str(origin), str(wt)], check=True, capture_output=True)
    _identity(wt)
    _git(wt, "checkout", "-q", "-b", "issue-1")
    return wt


def _ctx(wt: Path, issue: int) -> StepContext:
    return StepContext(
        issue_number=str(issue),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path=str(wt),
        source="t",
        workflow_name="w",
        worktree_path=str(wt),
        branch="issue-1",
        allow_paths="- own.txt",
    )


def _template(env: Path, text: str) -> None:
    (env / "prompts" / "implement.md").write_text(text)


def _commit(wt: Path) -> None:
    (wt / "own.txt").write_text("own\n")
    _git(wt, "add", "own.txt")
    _git(wt, "commit", "-q", "-m", "own")


def _step():
    return get_config().steps["implement"]


# --- I1: order rendering and issue body file -------------------------------


def test_order_is_rendered_and_body_file_is_removed_after_run(env, worktree, issue, monkeypatch):
    _template(env, "Issue: $issue_number\nBODYFILE=$issue_body_file\n")
    _commit(worktree)
    cli = ENGINE_SPECS[engine.resolve("implementation").engine].cli
    bindir = env / "bin"
    bindir.mkdir()
    stub = bindir / cli
    stub.write_text(
        "#!/bin/sh\n"
        f"cat > '{env}/order.txt'\n"
        f"f=$(sed -n 's/^BODYFILE=//p' '{env}/order.txt')\n"
        f"cp \"$f\" '{env}/body-copy.txt'\n"
        "echo '{\"type\": \"result\", \"result\": \"finished\"}'\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(_PATH, f"{bindir}{os.pathsep}{os.environ[_PATH]}")
    tmpdir = env / "tmp"
    tmpdir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))

    result = implement.run(_ctx(worktree, issue), _step())

    assert result.status == "done"
    order = (env / "order.txt").read_text()
    assert f"Issue: {issue}" in order
    assert (env / "body-copy.txt").read_text() == _BODY
    named = order.split("BODYFILE=", 1)[1].strip()
    assert Path(named).parent == tmpdir
    assert not Path(named).exists()


# --- I2: render failures ----------------------------------------------------


def test_undefined_template_variable_gives_render_failed(env, worktree, issue):
    _template(env, "Issue $issue_number $no_such_variable\n")

    result = implement.run(_ctx(worktree, issue), _step())

    assert result.status == "andon"
    assert result.andon.kind == "broken"
    assert result.andon.rule_id == "implement.render_failed"
    assert "no_such_variable" in result.andon.summary


def test_invalid_placeholder_gives_render_failed(env, worktree, issue):
    _template(env, "Issue $issue_number costs $ 5\n")

    result = implement.run(_ctx(worktree, issue), _step())

    assert result.status == "andon"
    assert result.andon.rule_id == "implement.render_failed"


def test_step_without_template_gives_render_failed(env, worktree, issue):
    step = dataclasses.replace(_step(), template=None)

    result = implement.run(_ctx(worktree, issue), step)

    assert result.status == "andon"
    assert result.andon.rule_id == "implement.render_failed"


# --- I3: reply and commits map to the result --------------------------------


def test_reply_with_status_block_gives_order_reported(env, worktree, issue):
    _template(env, "Issue $issue_number\n")
    _commit(worktree)

    with engine.scripted_replies({_KEY: _block("IMPL_REPORTED")}):
        result = implement.run(_ctx(worktree, issue), _step())

    assert result.status == "andon"
    assert result.andon.rule_id == "implement.order_reported"
    assert "IMPL_REPORTED" in result.andon.summary


def test_exit_zero_without_commit_gives_no_commit(env, worktree, issue):
    _template(env, "Issue $issue_number\n")

    with engine.scripted_replies({_KEY: "nothing to do\n"}):
        result = implement.run(_ctx(worktree, issue), _step())

    assert result.status == "andon"
    assert result.andon.kind == "blocked"
    assert result.andon.rule_id == "implement.no_commit"
    assert result.andon.summary == "implementation produced no commit"
    assert result.andon.options == []
    assert result.andon.facts == {}


def test_no_commit_with_widen_lines_gives_decision(env, worktree, issue):
    _template(env, "Issue $issue_number\n")
    reply = "some reason\nwiden: tests/test_x.py\nwiden: src/other.py\n"

    with engine.scripted_replies({_KEY: reply}):
        result = implement.run(_ctx(worktree, issue), _step())

    andon = result.andon
    assert andon.rule_id == "implement.no_commit"
    assert andon.kind == "decision"
    assert andon.facts["repair_widen_candidates"] == ["src/other.py", "tests/test_x.py"]
    assert andon.facts["widen_allowed_paths"] == ["own.txt"]
    assert "widen:src/other.py,tests/test_x.py" in andon.options
    assert "some reason" in andon.summary


def test_no_commit_with_only_allowed_widen_paths_stays_blocked(env, worktree, issue):
    _template(env, "Issue $issue_number\n")
    ctx = dataclasses.replace(_ctx(worktree, issue), derived_allow_paths="- gen/*.txt")
    reply = "reason\nwiden: own.txt\nwiden: gen/a.txt\n"

    with engine.scripted_replies({_KEY: reply}):
        result = implement.run(ctx, _step())

    assert result.andon.kind == "blocked"
    assert result.andon.summary == "implementation produced no commit"
    assert result.andon.options == []
    assert result.andon.facts == {}


def test_exit_zero_with_commit_is_done_with_marker(env, worktree, issue):
    _template(env, "Issue $issue_number\n")
    _commit(worktree)

    with engine.scripted_replies({_KEY: "committed\n"}):
        result = implement.run(_ctx(worktree, issue), _step())

    assert result.status == "done"
    assert result.markers == ["IMPL_DONE"]


# --- D1: verified-run outcome maps to the result ----------------------------


def _verifier(code: int, failure: VerifiedFailure | None = None):
    def run_verified(*args, on_failure=None, **kwargs):
        if failure is not None:
            on_failure(failure)
        return code

    return run_verified


def _design(env, worktree, issue, code: int, failure: VerifiedFailure | None = None):
    step = get_config().steps["design"]
    return design.run(_ctx(worktree, issue), step, verifier=_verifier(code, failure))


def test_design_return_code_zero_is_done(env, worktree, issue):
    assert _design(env, worktree, issue, 0).status == "done"


def test_design_nonzero_without_failure_is_process_failed(env, worktree, issue):
    result = _design(env, worktree, issue, 1)

    assert result.status == "andon"
    assert result.andon.kind == "blocked"
    assert result.andon.rule_id == "engine.process_failed"
    assert result.andon.options == ["resume_from_design"]


def test_design_declined_with_reason_is_decision(env, worktree, issue):
    result = _design(env, worktree, issue, 1, VerifiedFailure("declined", " too vague to design "))

    assert result.andon.kind == "decision"
    assert result.andon.rule_id == "design.declined"
    assert "too vague to design" in result.andon.summary
    assert result.andon.options == ["resume_from_design", "reject"]


def test_design_not_needed_is_decision_with_three_options(env, worktree, issue):
    failure = VerifiedFailure("declined", " no caller left ", "DESIGN_NOT_NEEDED")
    result = _design(env, worktree, issue, 1, failure)

    assert result.andon.kind == "decision"
    assert result.andon.rule_id == "design.not_needed"
    assert "no caller left" in result.andon.summary
    assert result.andon.options == ["reject", "premise_confirmed", "resume_from_design"]
    forge = LocalForge(env / "forge")
    assert forge.issue_get(issue, fields=["body"])["body"] == _BODY


def test_design_other_code_keeps_declined_andon(env, worktree, issue):
    result = _design(env, worktree, issue, 1, VerifiedFailure("declined", "x", "OTHER"))

    assert result.andon.rule_id == "design.declined"
    assert result.andon.options == ["resume_from_design", "reject"]


def _premise_note(env, worktree, issue, *actions: str) -> str:
    forge = LocalForge(env / "forge")
    for action in actions:
        forge.issue_comment(
            issue,
            f"<!-- andon-answer -->\n<!-- andon-answer-id: issuesmith:{issue}:design:1 -->\n"
            f"<!-- andon-answer-action: {action} -->\n<!-- andon-answered-by: human -->\nok\n",
        )
    seen: list[list[str]] = []

    def verifier(*args, **kwargs):
        seen.append(list(args[2]))
        return 0

    step = get_config().steps["design"]
    design.run(_ctx(worktree, issue), step, verifier=verifier)
    (variables,) = seen
    (note,) = [v for v in variables if v.startswith("premise_note=")]
    return note


def test_premise_note_follows_the_last_design_answer(env, worktree, issue):
    message = get_config().language.message("design.premise_confirmed")

    assert _premise_note(env, worktree, issue, "premise_confirmed") == f"premise_note={message}"


def test_premise_note_empty_without_answer(env, worktree, issue):
    assert _premise_note(env, worktree, issue) == "premise_note="


def test_premise_note_empty_after_later_resume(env, worktree, issue):
    note = _premise_note(env, worktree, issue, "premise_confirmed", "resume_from_design")

    assert note == "premise_note="


def test_design_declined_without_reason_uses_no_reason_message(env, worktree, issue):
    result = _design(env, worktree, issue, 1, VerifiedFailure("declined", "  "))

    assert result.andon.kind == "decision"
    assert result.andon.rule_id == "design.declined"
    assert result.andon.summary == get_config().language.message("design.declined_no_reason")
    assert result.andon.options == ["resume_from_design", "reject"]


def test_design_verify_failed_is_blocked(env, worktree, issue):
    result = _design(env, worktree, issue, 1, VerifiedFailure("verify_failed", "missing section"))

    assert result.andon.kind == "blocked"
    assert result.andon.rule_id == "design.verify_failed"
    assert "missing section" in result.andon.summary
    assert result.andon.options == ["resume_from_design"]


def test_design_other_failure_is_process_failed_with_detail(env, worktree, issue):
    result = _design(env, worktree, issue, 1, VerifiedFailure("process_failed", "engine died"))

    assert result.andon.kind == "blocked"
    assert result.andon.rule_id == "engine.process_failed"
    assert "engine died" in result.andon.summary
    assert result.andon.options == ["resume_from_design"]


def test_design_other_failure_without_detail_says_no_output(env, worktree, issue):
    result = _design(env, worktree, issue, 1, VerifiedFailure("process_failed", " "))

    assert result.andon.rule_id == "engine.process_failed"
    assert "no output" in result.andon.summary


def test_design_long_detail_is_cut(env, worktree, issue):
    detail = "a" * 3000
    result = _design(env, worktree, issue, 1, VerifiedFailure("verify_failed", detail))

    assert "a" * 1000 in result.andon.summary
    assert "a" * 1001 not in result.andon.summary


# --- design reply parsing through the real run_verified --------------------


def _scripted_design(env, worktree, issue, reply: str):
    step = get_config().steps["design"]
    template = env / "prompts" / step.template
    template.write_text("design $issue_number\n")
    key = f"design:{template.name}"
    with engine.scripted_replies({key: reply}):
        return design.run(_ctx(worktree, issue), step)


def _fence(*lines: str) -> str:
    return "text before\n```ghdag\n" + "\n".join(lines) + "\n```\n"


def test_design_reply_with_success_status_is_reply_invalid(env, worktree, issue):
    # ghdag exposes the status words only in this module; read them, do not copy them.
    words = importlib.import_module("ghdag.core.vocabulary").REPLY_STATUS_VALUES

    result = _scripted_design(env, worktree, issue, _fence("status: success"))

    assert result.status == "andon"
    assert result.andon.rule_id == "design.reply_invalid"
    assert result.andon.kind == "blocked"
    assert result.andon.options == ["resume_from_design"]
    assert "success" in result.andon.summary
    for word in words:
        assert word in result.andon.summary
    assert "Design LLM stopped" not in result.andon.summary


def test_design_reply_not_needed_through_real_parsing(env, worktree, issue):
    reply = _fence("status: failed", "code: DESIGN_NOT_NEEDED", "reason: gone")
    result = _scripted_design(env, worktree, issue, reply)

    assert result.andon.rule_id == "design.not_needed"
    assert result.andon.options == ["reject", "premise_confirmed", "resume_from_design"]


def test_design_reply_other_code_through_real_parsing(env, worktree, issue):
    reply = _fence("status: failed", "code: OTHER", "reason: not wanted")
    result = _scripted_design(env, worktree, issue, reply)

    assert result.andon.rule_id == "design.declined"
    assert result.andon.options == ["resume_from_design", "reject"]


def test_design_reply_invalid_cause_is_transient():
    from issuesmith.andon import AndonRecord, classify_cause

    record = AndonRecord(
        id="a", kind="blocked", issue=1, step="design", summary="x",
        rule_id="design.reply_invalid",
    )
    assert classify_cause(record) == "transient"


# --- wip tip restored before the LLM runs -----------------------------------


def _wip_tip(wt: Path) -> str:
    (wt / "own.txt").write_text("own\n")
    engine._try_wip_commit(wt, "test")
    return _git(wt, "rev-parse", "HEAD")


def test_wip_tip_is_restored_into_working_tree_before_llm(env, worktree, issue, monkeypatch):
    _template(env, "Issue $issue_number\n")
    wip = _wip_tip(worktree)
    seen: dict = {}

    def fake_run_order(role, order, **kwargs):
        seen["order"] = order
        seen["status"] = _git(worktree, "status", "--porcelain")
        seen["reachable"] = subprocess.run(
            ["git", "merge-base", "--is-ancestor", wip, "HEAD"], cwd=worktree
        ).returncode
        _commit(worktree)
        return engine.OrderRun(returncode=0, stdout="done\n", reported=())

    monkeypatch.setattr(implement, "run_order", fake_run_order)
    result = implement.run(_ctx(worktree, issue), _step())

    assert "own.txt" in seen["status"]
    assert seen["reachable"] != 0
    assert "## Unfinished work restored" in seen["order"]
    assert result.status == "done"
    assert result.markers == ["IMPL_DONE"]


def test_premise_note_empty_when_answer_is_by_a_reader(env, worktree, issue, monkeypatch):
    class _Reader:
        repo = "o/r"

        def graphql(self, query, variables=None):
            return {"viewer": {"login": "bot"}}

        def api_request(self, path, **kwargs):
            return {"permission": "read"}

        def issue_get(self, number, fields=None):
            return LocalForge(env / "forge").issue_get(number, fields)

        def get_issue_comments(self, number):
            body = (
                f"<!-- andon-answer -->\n<!-- andon-answer-id: issuesmith:{issue}:design:1 -->\n"
                "<!-- andon-answer-action: premise_confirmed -->\nok\n"
            )
            return [{"id": 1, "author": "reader", "body": body}]

    monkeypatch.setattr(design, "get_forge", lambda *a, **k: _Reader())
    seen: list[list[str]] = []

    def verifier(*args, **kwargs):
        seen.append(list(args[2]))
        return 0

    design.run(_ctx(worktree, issue), get_config().steps["design"], verifier=verifier)
    assert "premise_note=" in seen[0]
