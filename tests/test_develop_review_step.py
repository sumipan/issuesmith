"""``run`` and ``main`` of ``issuesmith.lines.develop.review``.

Covered: the branch check that runs before review (``run``), and the
``dispatch`` command that commits gate auto-fixes and hands over to
``python -m issuesmith dispatch review`` (``main``), including its argument errors.

Only the process boundary is replaced: ``os.execv`` records the command instead
of replacing the test process. The forge is the local one under ``tmp_path`` and
the worktrees are real git repositories with a bare ``origin``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from ghdag.forge import get_forge

from issuesmith.andon import from_comment
from issuesmith.config import get_config, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.lines.develop import review as review_step
from issuesmith.ops.dispatch import expand_context_file, parse_context

_BRANCH = "feat/work"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


@pytest.fixture
def env(tmp_path, tmp_config, monkeypatch, local_forge_root):
    reset_config_cache()
    yield tmp_path
    reset_config_cache()


@pytest.fixture
def work(env) -> Path:
    """Worktree on ``feat/work``; ``origin`` has ``main`` and the same branch."""
    origin = env / "origin.git"
    path = env / "target"
    path.mkdir()
    _git(env, "init", "-q", "--bare", str(origin))
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.invalid")
    _git(path, "config", "user.name", "t")
    (path / "tracked.txt").write_text("one\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    _git(path, "remote", "add", "origin", str(origin))
    _git(path, "push", "-q", "origin", "main")
    _git(path, "checkout", "-q", "-b", _BRANCH)
    (path / "feature.txt").write_text("feature\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "feature")
    _git(path, "push", "-q", "origin", _BRANCH)
    _git(path, "fetch", "-q", "origin")
    return path


def _ctx(worktree: str, branch: str = _BRANCH) -> StepContext:
    return StepContext(
        issue_number="1",
        base_branch="main",
        handler_name="review",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="develop",
        worktree_path=worktree,
        branch=branch,
    )


def _run(worktree: str, branch: str = _BRANCH):
    return review_step.run(_ctx(worktree, branch), None)  # type: ignore[arg-type]


def test_head_equal_to_origin_branch_is_ready(work):
    result = _run(str(work))

    assert result.status == "done"
    assert result.markers == ["REVIEW_READY"]


def test_branch_not_on_origin_yet_is_ready(work):
    _git(work, "checkout", "-q", "-b", "feat/unpushed")

    result = _run(str(work), "feat/unpushed")

    assert result.status == "done"
    assert result.markers == ["REVIEW_READY"]


def test_empty_branch_is_ready_without_touching_git(env):
    result = _run(str(env / "does-not-exist"), "")

    assert result.status == "done"
    assert result.markers == ["REVIEW_READY"]


def test_head_differs_from_origin_branch_is_branch_moved_andon(work):
    (work / "local.txt").write_text("local\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "local only")

    result = _run(str(work))

    assert result.status == "andon"
    assert result.markers == []
    assert result.andon.rule_id == "review.branch_moved"
    assert result.andon.kind == "blocked"
    assert _BRANCH in result.andon.summary


def test_missing_origin_remote_is_branch_check_failed(work):
    _git(work, "remote", "remove", "origin")

    result = _run(str(work))

    assert result.status == "andon"
    assert result.andon.rule_id == "review.branch_check_failed"
    assert result.andon.kind == "broken"


def test_invalid_branch_name_is_branch_check_failed(work):
    result = _run(str(work), "bad..name")

    assert result.status == "andon"
    assert result.andon.rule_id == "review.branch_check_failed"
    assert "bad..name" in result.andon.summary


def test_empty_worktree_path_is_branch_check_failed(env):
    result = _run("  ")

    assert result.status == "andon"
    assert result.andon.rule_id == "review.branch_check_failed"
    assert "worktree_path" in result.andon.summary


@pytest.fixture
def execs(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(os, "execv", lambda path, argv: calls.append(list(argv)))
    return calls


def _dispatch_args(work: Path, issue: int) -> list[str]:
    return [
        "dispatch",
        f"issue_number={issue}",
        "base_branch=main",
        f"worktree_path={work}",
        f"branch={_BRANCH}",
    ]


def test_dispatch_commits_tracked_changes_only_and_execs_review(work, execs):
    body = "## Design\nbody with = sign\n"
    issue = get_forge().issue_create("t", body)
    (work / "tracked.txt").write_text("one\nfixed\n")
    (work / "untracked.txt").write_text("stay\n")

    rc = review_step.main(_dispatch_args(work, issue))

    assert rc == 0
    assert _git(work, "log", "-1", "--format=%s") == "Apply gate auto-fixes"
    assert _git(work, "show", "--name-only", "--format=", "HEAD") == "tracked.txt"
    assert _git(work, "status", "--porcelain") == "?? untracked.txt"
    assert len(execs) == 1
    argv = execs[0]
    assert argv[:5] == [sys.executable, "-m", "issuesmith", "dispatch", "review"]
    assert f"issue_number={issue}" in argv
    context = expand_context_file(parse_context(argv[5:]))
    assert context["issue_body"] == body
    assert "+fixed" in context["diff"]
    assert "+feature" in context["diff"]


def test_dispatch_carries_a_large_diff_in_the_context_file(work, execs):
    body = "## Design\nbody\n"
    issue = get_forge().issue_create("t", body)
    (work / "big.txt").write_text("".join(f"line {i} {'x' * 60}\n" for i in range(5000)))
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "big")
    expected = subprocess.run(
        ["git", "diff", "origin/main...HEAD"], cwd=work, check=True,
        capture_output=True, text=True,
    ).stdout
    assert len(expected.encode()) >= 300 * 1024

    rc = review_step.main(_dispatch_args(work, issue))

    assert rc == 0
    argv = execs[0]
    assert all(len(a.encode()) <= 64 * 1024 for a in argv)
    assert not any(a.startswith(("diff=", "issue_body=")) for a in argv)
    context = expand_context_file(parse_context(argv[5:]))
    assert context["diff"] == expected
    assert context["issue_body"] == body


def test_dispatch_without_changes_makes_no_commit(work, execs):
    issue = get_forge().issue_create("t", "body")
    head = _git(work, "rev-parse", "HEAD")

    rc = review_step.main(_dispatch_args(work, issue))

    assert rc == 0
    assert _git(work, "rev-parse", "HEAD") == head
    assert len(execs) == 1


def _andons(issue: int):
    comments = get_forge().get_issue_comments(issue)
    return [r for r in (from_comment(c["body"]) for c in comments) if r is not None]


def test_dispatch_with_empty_diff_stops_with_an_andon(work, execs):
    issue = get_forge().issue_create("t", "body")
    _git(work, "reset", "-q", "--hard", "origin/main")

    rc = review_step.main(_dispatch_args(work, issue))

    assert rc == 1
    assert execs == []
    records = _andons(issue)
    assert len(records) == 1
    record = records[0]
    assert record.rule_id == "review.empty_diff"
    assert record.kind == "blocked"
    assert _BRANCH in record.summary
    assert _git(work, "rev-parse", "HEAD") in record.summary
    assert _git(work, "rev-parse", "origin/main") in record.summary
    assert "--from merge --mark-done review" in record.summary


def _record_no_change(work: Path, issue: int, *, base_commit: str | None = None) -> Path:
    from issuesmith.flaky_tests import FlakyTestCase
    from issuesmith.lines.develop import no_change

    head = _git(work, "rev-parse", "HEAD")
    no_change.write_record(
        issue, no_change.NoChangeCheck.ok(head, [FlakyTestCase("a::b", "tests/x.py")])
    )
    return get_config().paths.exec_jsonl.parent / "no-change" / f"{issue}.json"


def test_dispatch_with_empty_diff_and_accepted_record_passes_review(work, execs, capsys):
    issue = get_forge().issue_create("t", "body")
    _git(work, "reset", "-q", "--hard", "origin/main")
    _record_no_change(work, issue)

    rc = review_step.main(_dispatch_args(work, issue))

    assert rc == 0
    assert execs == []
    assert "code: REVIEW_PASS" in capsys.readouterr().out
    assert _andons(issue) == []


@pytest.mark.parametrize("damage", ["missing", "version", "malformed", "other_head"])
def test_dispatch_with_empty_diff_and_unusable_record_stays_blocked(
    work, execs, damage, caplog
):
    issue = get_forge().issue_create("t", "body")
    _git(work, "reset", "-q", "--hard", "origin/main")
    path = _record_no_change(work, issue)
    if damage == "missing":
        path.unlink()
    elif damage == "version":
        path.write_text(path.read_text().replace('"version": 1', '"version": 9'))
    elif damage == "malformed":
        path.write_text("{oops")
    else:
        path.write_text(path.read_text().replace(_git(work, "rev-parse", "HEAD"), "0" * 40))

    with caplog.at_level("WARNING"):
        rc = review_step.main(_dispatch_args(work, issue))

    assert rc == 1
    assert execs == []
    assert _andons(issue)[0].rule_id == "review.empty_diff"
    if damage == "malformed":
        assert str(path) in caplog.text


def test_dispatch_with_failed_diff_stops_with_an_andon(work, execs):
    issue = get_forge().issue_create("t", "body")
    _git(work, "update-ref", "-d", "refs/remotes/origin/main")

    rc = review_step.main(_dispatch_args(work, issue))

    assert rc == 1
    assert execs == []
    records = _andons(issue)
    assert len(records) == 1
    assert records[0].rule_id == "review.diff_failed"
    assert records[0].kind == "broken"
    assert "origin/main" in records[0].summary


@pytest.mark.parametrize(
    ("argv", "code", "needle"),
    [
        ([], "MISSING_ARGUMENT", "subcommand required"),
        (["bogus", "a=b"], "UNKNOWN_COMMAND", "bogus"),
        (["dispatch"], "MISSING_ARGUMENT", "key=value"),
        (["dispatch", "issue_number"], "INVALID_VALUE", "issue_number"),
        (
            ["dispatch", "issue_number=1", "base_branch=main"],
            "MISSING_ARGUMENT",
            "worktree_path",
        ),
        (
            ["dispatch", "worktree_path=/x", "base_branch=main"],
            "MISSING_ARGUMENT",
            "issue_number",
        ),
        (
            ["dispatch", "worktree_path=/x", "base_branch=main", "issue_number=abc"],
            "INVALID_VALUE",
            "integer",
        ),
        (
            ["dispatch", "worktree_path=/x", "issue_number=1"],
            "MISSING_ARGUMENT",
            "base_branch",
        ),
    ],
    ids=[
        "no-args",
        "unknown-subcommand",
        "no-pairs",
        "token-without-equals",
        "missing-issue-number",
        "missing-worktree-path",
        "non-integer-issue-number",
        "missing-base-branch",
    ],
)
def test_main_argument_errors_return_nonzero_with_coded_message(
    env, execs, capsys, argv, code, needle
):
    # Argument errors are reported before any git or forge access.
    rc = review_step.main(argv)

    err = capsys.readouterr().err
    assert rc != 0
    assert f"error[{code}]" in err
    assert needle in err
    assert execs == []
