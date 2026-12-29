"""Review findings carried into a resumed implement step."""

# ruff: noqa: F811
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest
import yaml
from ghdag.status import StepStatus

from issuesmith import engine, resume
from issuesmith.config import get_config, reset_config_cache
from issuesmith.lines.develop import implement
from issuesmith.ops.redo_check import run_check
from issuesmith.resume_findings import (
    arm_for_resume,
    clear_check_findings,
    head_of,
    pending_findings,
    record_check_findings,
)
from test_develop_implement_design_steps import (  # noqa: F401  (fixtures)
    _KEY,
    _commit,
    _ctx,
    _step,
    _template,
    env,
    issue,
    worktree,
)

FINDINGS = [
    SimpleNamespace(rule_id="rev.one", message="first problem", location="a.py:1"),
    SimpleNamespace(rule_id="rev.two", message="second problem", location=None),
]


@pytest.fixture
def with_check(env, tmp_config):  # noqa: F811
    data = yaml.safe_load(tmp_config.read_text())
    data["steps"]["review"] = {"module": "x.y", "check_of": "implement"}
    tmp_config.write_text(yaml.safe_dump(data))
    reset_config_cache()


def _status(name, status, uuid, depends=()):
    return StepStatus(
        uuid=uuid, step_name=name, depends=list(depends), status=status,
        started_at=None, elapsed_sec=None, result_path=None,
    )


def _steps(review_status="failed"):
    return [_status("implement", "failed", "u-i"), _status("review", review_status, "u-r", ["u-i"])]


def _git_head(wt):
    return head_of(str(wt))


def _arm(issue, wt, review_status="failed"):
    record_check_findings(issue, "review", "implement", _git_head(wt), FINDINGS)
    arm_for_resume(issue, _steps(review_status), "implement")


def test_findings_reach_the_order(with_check, worktree, issue):
    _template(worktree.parent, "Issue $issue_number\n")
    _commit(worktree)
    _arm(issue, worktree)
    order, _, err = implement._render_order(
        _ctx(worktree, issue), _step(), "b", pending_findings(issue, "implement")
    )
    assert err is None
    for text in ("rev.one", "first problem", "a.py:1", "rev.two", "second problem"):
        assert text in order
    assert "## Review findings to fix" in order


def test_custom_template_without_placeholder_still_gets_findings(with_check, worktree, issue):
    _template(worktree.parent, "custom order only\n")
    _commit(worktree)
    _arm(issue, worktree)
    order, _, _ = implement._render_order(
        _ctx(worktree, issue), _step(), "b", pending_findings(issue, "implement")
    )
    assert order.startswith("custom order only")
    assert "rev.two" in order


def test_no_pending_leaves_order_unchanged(with_check, worktree, issue):
    _template(worktree.parent, "Issue $issue_number\n")
    order, _, _ = implement._render_order(_ctx(worktree, issue), _step(), "b")
    assert order == f"Issue {issue}\n"


def test_unchanged_head_gives_findings_unaddressed(with_check, worktree, issue):
    _template(worktree.parent, "Issue $issue_number\n")
    _commit(worktree)
    _arm(issue, worktree)
    with engine.scripted_replies({_KEY: "nothing\n"}):
        result = implement.run(_ctx(worktree, issue), _step())
    assert result.status == "andon"
    assert result.andon.rule_id == "implement.findings_unaddressed"
    assert "rev.one: first problem" in result.andon.summary
    assert "rev.two: second problem" in result.andon.summary
    assert pending_findings(issue, "implement") is not None


def test_new_commit_is_done_and_next_order_is_plain(with_check, worktree, issue):
    _template(worktree.parent, "Issue $issue_number\n")
    _commit(worktree)
    _arm(issue, worktree)
    (worktree / "more.txt").write_text("m\n")
    subprocess.run(["git", "add", "more.txt"], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fix"], cwd=worktree, check=True)
    with engine.scripted_replies({_KEY: "fixed\n"}):
        result = implement.run(_ctx(worktree, issue), _step())
    assert result.status == "done" and result.markers == ["IMPL_DONE"]
    assert pending_findings(issue, "implement") is None
    order, _, _ = implement._render_order(
        _ctx(worktree, issue), _step(), "b", pending_findings(issue, "implement")
    )
    assert "rev.one" not in order


def test_successful_check_is_not_armed(with_check, worktree, issue):
    _commit(worktree)
    _arm(issue, worktree, review_status="success")
    assert pending_findings(issue, "implement") is None


def test_findings_are_deduplicated(with_check, worktree, issue):
    record_check_findings(issue, "review", "implement", "h1", FINDINGS + FINDINGS)
    arm_for_resume(issue, _steps(), "implement")
    assert len(pending_findings(issue, "implement").findings) == 2


def test_clear_removes_record(with_check, issue):
    record_check_findings(issue, "review", "implement", "h", FINDINGS)
    clear_check_findings(issue, "review")
    arm_for_resume(issue, _steps(), "implement")
    assert pending_findings(issue, "implement") is None


def test_head_of_handles_bad_path(tmp_path):
    assert head_of("") is None
    assert head_of(str(tmp_path / "missing")) is None


def _limit_setup(tmp_config, worktree, tmp_path, monkeypatch):
    import io

    from issuesmith import env as env_vars
    from issuesmith.ops.redo_check import write_redo_section

    data = yaml.safe_load(tmp_config.read_text())
    data["steps"]["review"] = {
        "module": "x.y",
        "check_of": "implement",
        "requires": ["pr_scope"],
        "repair": {"max": 2},
    }
    tmp_config.write_text(yaml.safe_dump(data))
    reset_config_cache()
    _commit(worktree)
    (worktree / "stray.txt").write_text("s\n")
    subprocess.run(["git", "add", "stray.txt"], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "stray"], cwd=worktree, check=True)
    buf = io.StringIO()
    other = [{"rule_id": "r", "message": "m", "location": "", "fingerprint": ["r", "m", "other"]}]
    write_redo_section(buf, {"step": "review", "violations": other, "no_progress": 1})
    prev = tmp_path / "previous.md"
    prev.write_text(buf.getvalue(), encoding="utf-8")
    monkeypatch.setenv(env_vars.REDO_ATTEMPT, "2")
    monkeypatch.setenv(env_vars.REDO_PREVIOUS_RESULT, str(prev))


def _context(worktree, issue):
    return {
        "issue_number": str(issue),
        "base_branch": "main",
        "workflow_name": "issuesmith",
        "allow_paths": "- own.txt",
        "worktree_path": str(worktree),
    }


def test_repair_limit_andon_findings_reach_the_order(
    env, tmp_config, worktree, issue, tmp_path, monkeypatch
):
    _limit_setup(tmp_config, worktree, tmp_path, monkeypatch)
    code = run_check("review", get_config().steps["review"], _context(worktree, issue))
    assert code == 1
    arm_for_resume(issue, _steps(), "implement")
    pending = pending_findings(issue, "implement")
    assert pending is not None and pending.heads == (head_of(str(worktree)),)
    _template(env, "Issue $issue_number\n")
    order, _, _ = implement._render_order(_ctx(worktree, issue), _step(), "b", pending)
    assert "pr_scope.out_of_allow" in order
    assert "stray.txt" in order


def test_record_findings_false_writes_nothing(
    env, tmp_config, worktree, issue, tmp_path, monkeypatch
):
    _limit_setup(tmp_config, worktree, tmp_path, monkeypatch)
    jobs = get_config().paths.exec_jsonl.parent
    run_check(
        "review", get_config().steps["review"], _context(worktree, issue), record_findings=False
    )
    assert not (jobs / "resume-findings").exists()


def test_resume_from_implement_arms_findings_for_the_order(with_check, worktree, issue, monkeypatch):
    monkeypatch.setattr(resume, "_run_ghdag_recover", lambda *a, **k: 0)
    monkeypatch.setattr(resume, "_restore_running_state", lambda *a, **k: None)
    _template(worktree.parent, "Issue $issue_number\n")
    _commit(worktree)
    record_check_findings(issue, "review", "implement", _git_head(worktree), FINDINGS)
    assert resume._recover_and_restore(issue, "develop", "implement", "w", _steps()) == 0
    order, _, err = implement._render_order(
        _ctx(worktree, issue), _step(), "b", pending_findings(issue, "implement")
    )
    assert err is None
    for text in ("rev.one", "first problem", "rev.two", "second problem"):
        assert text in order


def test_wip_on_rejected_head_still_gives_findings_unaddressed(with_check, worktree, issue):
    _template(worktree.parent, "Issue $issue_number\n")
    _commit(worktree)
    _arm(issue, worktree)
    (worktree / "extra.txt").write_text("x\n")
    engine._try_wip_commit(worktree, "test")
    with engine.scripted_replies({_KEY: "nothing\n"}):
        result = implement.run(_ctx(worktree, issue), _step())
    assert result.status == "andon"
    assert result.andon.rule_id == "implement.findings_unaddressed"
