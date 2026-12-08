"""Develop review step tests."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from issuesmith.config import RepairConfig, ReviewConfig, StepConfig
from issuesmith.contract import StepContext


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )

def _init_feature_seed(repo: Path) -> None:
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        capture_output=True,
        check=True,
    )
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "src").mkdir()
    (repo / "src" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_feature.py").write_text(
        "from src import feature\n\n\ndef test_value():\n    assert feature.VALUE == 1\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "ref-host"\nversion = "0.0.0"\n\n'
        "[tool.pytest.ini_options]\ntestpaths = ['tests']\n\n"
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nextend-select = ["W291"]\n',
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("__pycache__/\n*.py[cod]\n", encoding="utf-8")
    (repo / "jobs").mkdir()
    (repo / "logs").mkdir()

def test_commit_tracked_changes_is_noop_on_clean_tree(tmp_path: Path) -> None:
    """refs #7408 AC2: no tracked changes -> no commit, untracked files stay untracked."""
    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "untracked.txt").write_text("scratch\n", encoding="utf-8")
    from issuesmith.lines.develop.review import _commit_tracked_changes

    assert _commit_tracked_changes(str(repo)) == ""
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == before
    status = _git(repo, "status", "--porcelain").stdout
    assert "?? untracked.txt" in status

def test_commit_tracked_changes_commits_tracked_edits_only(tmp_path: Path) -> None:
    """refs #7408: tracked edits are committed as one fixed-subject commit."""
    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    (repo / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("scratch\n", encoding="utf-8")
    from issuesmith.lines.develop.review import _commit_tracked_changes

    assert _commit_tracked_changes(str(repo)) == ""
    assert _git(repo, "show", "HEAD:src/feature.py").stdout == "VALUE = 2\n"
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "Apply gate auto-fixes"
    files = _git(repo, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert files == ["src/feature.py"]

def _review_step_context(worktree: Path, *, branch: str = "feat/x") -> StepContext:
    return StepContext(
        issue_number="1",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="test",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch=branch,
    )

def _dispatch_context(worktree: Path, *, branch: str = "feat/x") -> dict[str, str]:
    return {
        "issue_number": "1",
        "base_branch": "main",
        "worktree_path": str(worktree),
        "branch": branch,
        "workflow_name": "issuesmith",
    }

def _bare_origin_with_worktree(
    tmp_path: Path, *, branch: str = "feat/x"
) -> tuple[Path, Path]:
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    _init_feature_seed(seed)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "init")
    subprocess.run(
        ["git", "clone", "--bare", str(seed), str(origin)],
        check=True,
        capture_output=True,
    )
    worktree = tmp_path / "worktree"
    subprocess.run(
        ["git", "clone", str(origin), str(worktree)],
        check=True,
        capture_output=True,
    )
    _git(worktree, "config", "user.email", "t@example.com")
    _git(worktree, "config", "user.name", "T")
    _git(worktree, "checkout", "-b", branch)
    return origin, worktree

def test_review_blocks_before_gate_when_remote_branch_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/nexus#7400 AC3 — moved remote branch blocks before review gate."""
    from issuesmith.lines.develop import review as develop_review
    from issuesmith.ops.dispatch import map_step_result

    _origin, worktree = _bare_origin_with_worktree(tmp_path)
    (worktree / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "impl")
    _git(worktree, "push", "-u", "origin", "feat/x")

    mover = tmp_path / "mover"
    subprocess.run(
        ["git", "clone", str(_origin), str(mover)],
        check=True,
        capture_output=True,
    )
    _git(mover, "config", "user.email", "t@example.com")
    _git(mover, "config", "user.name", "T")
    _git(mover, "checkout", "feat/x")
    (mover / "remote-only.txt").write_text("x\n", encoding="utf-8")
    _git(mover, "add", "remote-only.txt")
    _git(mover, "commit", "-m", "advance remote")
    _git(mover, "push", "origin", "feat/x")

    gate_calls: list[int] = []
    monkeypatch.setattr(
        "issuesmith.ops.dispatch.run_requires_loop",
        lambda *args, **kwargs: gate_calls.append(1) or 1,
    )
    monkeypatch.setattr(
        "issuesmith.ops.dispatch.get_forge",
        lambda: MagicMock(),
    )
    ctx = _review_step_context(worktree)
    result = develop_review.run(ctx, StepConfig())
    assert result.andon is not None
    assert result.andon.rule_id == "review.branch_moved"
    assert result.andon.kind == "blocked"
    assert map_step_result(
        result, step_id="review", context=_dispatch_context(worktree)
    ) == 1
    assert gate_calls == []

    fresh = tmp_path / "fresh"
    subprocess.run(
        ["git", "clone", str(_origin), str(fresh)],
        check=True,
        capture_output=True,
    )
    _git(fresh, "config", "user.email", "t@example.com")
    _git(fresh, "config", "user.name", "T")
    _git(fresh, "checkout", "-b", "feat/unpushed")
    unpushed = develop_review.run(
        _review_step_context(fresh, branch="feat/unpushed"),
        StepConfig(),
    )
    assert unpushed.status == "done"
    assert unpushed.markers == ["REVIEW_READY"]

def test_review_repair_rechecks_gate_without_rerunning_branch_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/nexus#7400 AC4 — repair re-runs review gate only, not branch check."""
    from issuesmith.gate_registry import Violation
    from issuesmith.lines.develop import review as develop_review
    from issuesmith.ops.dispatch import map_step_result
    from issuesmith.repair import RequiresResult

    _origin, worktree = _bare_origin_with_worktree(tmp_path)
    (worktree / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "impl")
    _git(worktree, "push", "-u", "origin", "feat/x")

    ls_remote_calls: list[int] = []
    real_git = develop_review._git_in_worktree

    def _counting_git(
        wt: Path, args: list[str], *, timeout: int = develop_review._BRANCH_CHECK_TIMEOUT_SEC
    ):
        if "ls-remote" in args:
            ls_remote_calls.append(1)
        return real_git(wt, args, timeout=timeout)

    monkeypatch.setattr(develop_review, "_git_in_worktree", _counting_git)

    blocking = Violation(
        rule_id="review.review",
        severity="fail",
        message="needs fix",
        location=None,
        auto_fixable=False,
        fix_hint=None,
    )
    eval_calls: list[int] = []

    def _eval_side_effect(*_args, **_kwargs):
        eval_calls.append(1)
        if len(eval_calls) == 1:
            return RequiresResult(blocking=[blocking])
        return RequiresResult(blocking=[])

    step_cfg = StepConfig(
        requires=("review",),
        review=ReviewConfig(
            role="review",
            template="review.md",
            success_status="REVIEW_PASS",
            failure_status="REVIEW_FAILED",
        ),
        repair=RepairConfig(max=1),
    )

    with (
        patch(
            "issuesmith.ops.dispatch._build_requires_gates",
            return_value={"review": MagicMock()},
        ),
        patch("issuesmith.ops.dispatch._fetch_fresh_issue_body", return_value=""),
        patch("issuesmith.ops.dispatch._get_issue_labels", return_value=[]),
        patch("issuesmith.repair.evaluate_requires", side_effect=_eval_side_effect),
        patch("issuesmith.ops.dispatch._run_repair_step", return_value=None),
        patch("issuesmith.ops.dispatch.get_forge", return_value=MagicMock()),
    ):
        ctx = _review_step_context(worktree)
        ready = develop_review.run(ctx, step_cfg)
        assert ready.markers == ["REVIEW_READY"]
        assert (
            map_step_result(
                ready,
                step_id="review",
                context=_dispatch_context(worktree),
                step_cfg=step_cfg,
            )
            == 0
        )

    assert len(ls_remote_calls) == 1
    assert len(eval_calls) == 2

@pytest.mark.parametrize(
    "git_side_effect",
    [
        pytest.param("rev_parse_fail", id="rev_parse_fail"),
        pytest.param("ls_remote_fail", id="ls_remote_fail"),
        pytest.param("timeout", id="timeout"),
        pytest.param("invalid_output", id="invalid_output"),
    ],
)
def test_review_returns_broken_andon_when_branch_check_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_side_effect: str,
) -> None:
    """Refs sumipan/nexus#7400 AC5 — branch check failures become broken andon."""
    from issuesmith.lines.develop import review as develop_review

    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/x")
    ctx = _review_step_context(repo)

    def _runner(wt: Path, args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if git_side_effect == "rev_parse_fail":
            return subprocess.CompletedProcess(args, 1, "", "git failed")
        if git_side_effect == "ls_remote_fail":
            if args[:1] == ["rev-parse"]:
                return subprocess.CompletedProcess(args, 0, "a" * 40, "")
            return subprocess.CompletedProcess(args, 1, "", "remote failed")
        if git_side_effect == "timeout":
            if args[:1] == ["rev-parse"]:
                return subprocess.CompletedProcess(args, 0, "a" * 40, "")
            raise subprocess.TimeoutExpired("git", develop_review._BRANCH_CHECK_TIMEOUT_SEC)
        if args[:1] == ["rev-parse"]:
            return subprocess.CompletedProcess(args, 0, "a" * 40, "")
        return subprocess.CompletedProcess(args, 0, "not-a-remote-line", "")

    monkeypatch.setattr(develop_review, "_git_in_worktree", _runner)
    result = develop_review.run(ctx, StepConfig())
    assert result.andon is not None
    assert result.andon.rule_id == "review.branch_check_failed"
    assert result.markers != ["REVIEW_READY"]

@pytest.mark.parametrize(
    "git_side_effect",
    [
        pytest.param("invalid_remote_sha", id="invalid_remote_sha"),
        pytest.param("short_remote_sha", id="short_remote_sha"),
        pytest.param("wrong_remote_ref", id="wrong_remote_ref"),
        pytest.param("invalid_local_sha", id="invalid_local_sha"),
    ],
)
def test_review_branch_check_invalid_refs_not_branch_moved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_side_effect: str,
) -> None:
    """Refs sumipan/nexus#7400 — malformed ls-remote output is branch_check_failed."""
    from issuesmith.lines.develop import review as develop_review

    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/x")
    ctx = _review_step_context(repo)

    def _runner(wt: Path, args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if args[:1] == ["rev-parse"]:
            sha = "ghij" if git_side_effect == "invalid_local_sha" else "a" * 40
            return subprocess.CompletedProcess(args, 0, sha, "")
        if git_side_effect == "invalid_remote_sha":
            return subprocess.CompletedProcess(
                args, 0, "not-a-sha\trefs/heads/feat/x", ""
            )
        if git_side_effect == "short_remote_sha":
            return subprocess.CompletedProcess(
                args, 0, "def5678\trefs/heads/feat/x", ""
            )
        if git_side_effect == "wrong_remote_ref":
            return subprocess.CompletedProcess(
                args, 0, f"{'b' * 40}\trefs/heads/other", ""
            )
        raise AssertionError(f"unexpected git args: {args}")

    monkeypatch.setattr(develop_review, "_git_in_worktree", _runner)
    result = develop_review.run(ctx, StepConfig())
    assert result.andon is not None
    assert result.andon.rule_id == "review.branch_check_failed"
    assert result.andon.rule_id != "review.branch_moved"

def test_review_dispatch_missing_values_uses_contract(capsys) -> None:
    """refs #8140 — review dispatch without key=value uses MISSING_ARGUMENT."""
    from issuesmith.lines.develop import review as develop_review

    assert develop_review.main(["dispatch"]) == 2
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[MISSING_ARGUMENT]:")

def test_review_unknown_command_uses_contract(capsys) -> None:
    """refs #8140 — review rejects unknown subcommands with UNKNOWN_COMMAND."""
    from issuesmith.lines.develop import review as develop_review

    assert develop_review.main(["unknown"]) == 2
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[UNKNOWN_COMMAND]:")

@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["dispatch", "invalid"], "INVALID_VALUE"),
        (["dispatch", "worktree_path=/tmp/example"], "MISSING_ARGUMENT"),
        (
            [
                "dispatch",
                "worktree_path=/tmp/example",
                "issue_number=invalid",
                "base_branch=main",
            ],
            "INVALID_VALUE",
        ),
        (
            [
                "dispatch",
                "worktree_path=/tmp/example",
                "issue_number=8140",
            ],
            "MISSING_ARGUMENT",
        ),
    ],
)
def test_review_invalid_dispatch_context_uses_contract(
    args: list[str], code: str, capsys
) -> None:
    """Review dispatch input errors must not leak Python exceptions."""
    from issuesmith.lines.develop import review as develop_review

    assert develop_review.main(args) == 2
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith(f"error[{code}]:")
    assert "Traceback" not in err

def test_cli_dispatch_raises_broken_andon_when_commit_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """refs #7408 AC3: commit failure -> broken andon with git stderr, no execv."""
    repo = tmp_path / "repo"
    _init_feature_seed(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    (repo / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho hook-refused >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    from issuesmith.lines.develop import review as develop_review

    captured: list = []
    execv_calls: list = []

    def _fake_map(result, *, step_id, context):
        captured.append((result, step_id, context))
        return 1

    monkeypatch.setattr(develop_review, "map_step_result", _fake_map)
    monkeypatch.setattr(develop_review.os, "execv", lambda *a, **k: execv_calls.append(a))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "review",
            "dispatch",
            "issue_number=1",
            f"worktree_path={repo}",
            "base_branch=main",
            "branch=feat/x",
        ],
    )
    assert develop_review._cli_dispatch() == 1
    assert execv_calls == []
    assert len(captured) == 1
    result, step_id, _context = captured[0]
    assert step_id == "review"
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "hook-refused" in result.andon.summary
