"""Develop merge waits for PR checks (refs sumipan/issuesmith#8791)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop import merge as develop_merge


def _passing_check(**overrides: object) -> dict:
    base = {
        "name": "ok",
        "status": "completed",
        "conclusion": "success",
        "html_url": "",
    }
    base.update(overrides)
    return base


def _failed_actions_check(**overrides: object) -> dict:
    base = {
        "name": "test (3.15)",
        "status": "completed",
        "conclusion": "failure",
        "html_url": "https://github.com/example/repo/actions/runs/101/job/9",
    }
    base.update(overrides)
    return base


def _merge_via_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: MagicMock,
    *,
    issue_client: MagicMock | None = None,
    issue: int = 0,
) -> tuple[object, list[tuple[object, ...]]]:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    merge_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "MERGEABLE"},
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *args: merge_calls.append(args),
    )
    result = develop_merge._merge_via_pr(
        worktree,
        client,
        "example/repo",
        7,
        "feat/x",
        "main",
        issue_client=issue_client,
        issue=issue,
    )
    return result, merge_calls


def test_no_checks_merges_after_grace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs sumipan/issuesmith#8791 — empty pr_checks grace then merge."""
    client = MagicMock()
    client.pr_checks.side_effect = [[], [], []]
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert result is None
    assert merge_calls == [(client, "example/repo", 7)]
    assert client.pr_checks.call_count == 3


def test_waits_until_checks_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs sumipan/issuesmith#8791 — pending check then success."""
    client = MagicMock()
    client.pr_checks.side_effect = [
        [],
        [{"name": "ci", "status": "in_progress"}],
        [_passing_check()],
    ]
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert result is None
    assert merge_calls == [(client, "example/repo", 7)]
    assert client.pr_checks.call_count == 3


def test_neutral_and_skipped_count_as_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#8791 — neutral and skipped conclusions pass."""
    client = MagicMock()
    client.pr_checks.return_value = [
        _passing_check(name="a", conclusion="neutral"),
        _passing_check(name="b", conclusion="skipped"),
    ]
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert result is None
    assert merge_calls == [(client, "example/repo", 7)]
    assert client.pr_checks.call_count == 1


def test_reruns_failed_ci_once_then_merges_and_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10152 — failed Actions run is rerun once; passing CI posts a comment."""
    client = MagicMock()
    issue_client = MagicMock()
    client.pr_checks.side_effect = [[_failed_actions_check()], [_passing_check()]]
    client.run_get.return_value = {"status": "completed", "run_attempt": 1}
    result, merge_calls = _merge_via_pr(
        tmp_path,
        monkeypatch,
        client,
        issue_client=issue_client,
        issue=99,
    )
    assert result is None
    assert merge_calls == [(client, "example/repo", 7)]
    client.run_rerun_failed.assert_called_once_with(101, repo="example/repo")
    issue_client.issue_comment.assert_called_once()
    assert "test (3.15)" in issue_client.issue_comment.call_args[0][1]


def test_still_failing_after_rerun_raises_andon_with_ci_rerun_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10152 — after one rerun, still-failing checks set ci_rerun_done."""
    client = MagicMock()
    client.pr_checks.side_effect = [[_failed_actions_check()], [_failed_actions_check()]]
    client.run_get.side_effect = [
        {"status": "completed", "run_attempt": 1},
        {"status": "completed", "run_attempt": 2},
    ]
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert merge_calls == []
    assert result is not None
    assert result.andon is not None
    assert result.andon.rule_id == "merge.pr_checks_failed"
    assert result.andon.facts.get("ci_rerun_done") is True
    assert client.run_rerun_failed.call_count == 1


def test_run_already_rerun_skips_rerun_and_marks_ci_rerun_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10152 — run_attempt 2 means CI was already rerun."""
    client = MagicMock()
    client.pr_checks.return_value = [_failed_actions_check()]
    client.run_get.return_value = {"status": "completed", "run_attempt": 2}
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert merge_calls == []
    client.run_rerun_failed.assert_not_called()
    assert result is not None
    assert result.andon is not None
    assert result.andon.facts.get("ci_rerun_done") is True


def test_failed_check_without_run_id_skips_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10152 — checks without an Actions run id are not rerun."""
    client = MagicMock()
    client.pr_checks.return_value = [_failed_actions_check(html_url="")]
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert merge_calls == []
    client.run_get.assert_not_called()
    client.run_rerun_failed.assert_not_called()
    assert result is not None
    assert result.andon is not None
    assert result.andon.facts.get("ci_rerun_done") is False


def test_rerun_api_failure_surfaces_in_andon_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10152 — run_rerun_failed errors become a blocked andon."""
    client = MagicMock()
    client.pr_checks.return_value = [_failed_actions_check()]
    client.run_get.return_value = {"status": "completed", "run_attempt": 1}
    client.run_rerun_failed.side_effect = RuntimeError("boom")
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert merge_calls == []
    assert result is not None
    assert result.andon is not None
    assert "boom" in result.andon.summary
    assert result.andon.facts.get("ci_rerun_done") is False


def test_in_progress_run_waits_before_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10152 — in-progress runs are polled before rerun_failed."""
    client = MagicMock()
    client.pr_checks.side_effect = [
        [_failed_actions_check()],
        [_failed_actions_check()],
        [_passing_check()],
    ]
    client.run_get.side_effect = [
        {"status": "in_progress", "run_attempt": 1},
        {"status": "completed", "run_attempt": 1},
    ]
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert result is None
    assert merge_calls == [(client, "example/repo", 7)]
    client.run_rerun_failed.assert_called_once_with(101, repo="example/repo")
    assert client.pr_checks.call_count == 3


def test_failed_check_stops_with_andon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs sumipan/issuesmith#8791 — failed check blocks without redo wording."""
    client = MagicMock()
    client.pr_checks.return_value = [
        {
            "name": "lint",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://example.test/run/1",
        }
    ]
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert merge_calls == []
    assert result is not None
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    summary = result.andon.summary
    assert "lint" in summary
    assert "https://example.test/run/1" in summary
    assert "not mergeable" not in summary


def test_pending_checks_time_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs sumipan/issuesmith#8791 — in_progress checks exhaust poll budget."""
    client = MagicMock()
    client.pr_checks.return_value = [{"name": "test", "status": "in_progress"}]
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert merge_calls == []
    assert result is not None
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert "test" in result.andon.summary
    assert client.pr_checks.call_count == 28


def test_required_check_405_waits_instead_of_rebump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#8791 — required-check 405 retries without rebump."""
    client = MagicMock()
    client.pr_checks.return_value = [_passing_check()]
    worktree = tmp_path / "wt"
    worktree.mkdir()
    merge_calls: list[int] = []
    def fake_merge(_client, _repo, _pr) -> None:
        merge_calls.append(1)
        if len(merge_calls) == 1:
            raise RuntimeError('405 Required status check "ok" is expected.')

    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "MERGEABLE"},
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_pr", fake_merge)
    result = develop_merge._merge_via_pr(
        worktree,
        client,
        "example/repo",
        11,
        "feat/x",
        "main",
    )
    assert result is None
    assert merge_calls == [1, 1]


def test_merge_step_andons_when_conflicting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs #9042 — conflicting PR returns blocked andon without rebase or merge."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    merge_calls: list[int] = []
    push_calls: list[int] = []

    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "CONFLICTING"},
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *_a, **_k: merge_calls.append(1),
    )
    monkeypatch.setattr(
        develop_merge,
        "publish_branch",
        lambda *_a, **_k: push_calls.append(1),
    )
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="9042",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch="feat/issue-9042",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert "not mergeable" in result.andon.summary.lower()
    assert merge_calls == []
    assert push_calls == []


def test_pr_checks_error_stops_with_broken_andon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/issuesmith#8791 — pr_checks exception is broken andon."""
    client = MagicMock()
    client.pr_checks.side_effect = RuntimeError("api down")
    result, merge_calls = _merge_via_pr(tmp_path, monkeypatch, client)
    assert merge_calls == []
    assert result is not None
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "pr_checks failed" in result.andon.summary


def test_merge_step_generic_merge_error_stays_broken(tmp_path: Path, monkeypatch) -> None:
    """refs #7398: generic merge API errors return broken andon."""

    from issuesmith.lines.develop import merge as develop_merge

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(
        develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"}
    )

    def _boom(*_a, **_k):
        raise RuntimeError("403 Forbidden")

    monkeypatch.setattr(develop_merge, "merge_pr", _boom)
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 7)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: _merge_forge_with_passing_checks())

    ctx = StepContext(
        issue_number="7398",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch="feat/issue-7398-test",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "broken"
    assert "403 Forbidden" in result.andon.summary

_PASSING_PR_CHECK = {
    "name": "ok",
    "status": "completed",
    "conclusion": "success",
    "html_url": "",
}

def _merge_forge_with_passing_checks() -> MagicMock:
    client = MagicMock()
    client.pr_checks.return_value = [_PASSING_PR_CHECK]
    return client

def _patch_merge_run_stubs(monkeypatch: pytest.MonkeyPatch, develop_merge, worktree: Path) -> None:
    if not (worktree / ".git").exists():
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(worktree)],
            check=True,
            capture_output=True,
        )
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 42)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: _merge_forge_with_passing_checks())
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_commit_gate_autofixes", lambda *_a, **_k: "")

def test_merge_step_waits_while_mergeable_unknown(tmp_path: Path, monkeypatch) -> None:
    from issuesmith.lines.develop import merge as develop_merge

    worktree = tmp_path / "wt"
    worktree.mkdir()
    states = iter(
        [
            {"mergeable": "UNKNOWN"},
            {"mergeable": "UNKNOWN"},
            {"mergeable": "MERGEABLE"},
        ]
    )
    state_calls: list[int] = []

    def fake_merge_state(_client, _repo, _pr) -> dict:
        state_calls.append(1)
        return next(states)

    sleeps: list[float] = []
    monkeypatch.setattr(develop_merge, "merge_state", fake_merge_state)
    monkeypatch.setattr(develop_merge, "_sleep", lambda sec: sleeps.append(sec))
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert len(state_calls) == 3
    assert sleeps == [3.0, 3.0]

def test_merge_step_merges_when_unknown_but_merge_tree_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.merge import LocalMergeVerifyResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    state_calls: list[int] = []

    def fake_merge_state(_client, _repo, _pr) -> dict:
        state_calls.append(1)
        return {"mergeable": "UNKNOWN"}

    merge_calls: list[int] = []
    verify_calls: list[int] = []
    monkeypatch.setattr(develop_merge, "merge_state", fake_merge_state)
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: merge_calls.append(1))
    monkeypatch.setattr(
        develop_merge,
        "verify_local_merge",
        lambda *_a, **_k: verify_calls.append(1)
        or LocalMergeVerifyResult("CLEAN", True, None, None, str(worktree)),
    )
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert len(state_calls) == 5
    assert verify_calls == [1]
    assert merge_calls == [1]

def test_merge_step_andons_when_unknown_and_merge_tree_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.merge import LocalMergeVerifyResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "UNKNOWN"},
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(
        develop_merge,
        "verify_local_merge",
        lambda *_a, **_k: LocalMergeVerifyResult("CONFLICT", False, None, None, str(worktree)),
    )
    merge_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *_a, **_k: merge_calls.append(1),
    )
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert "not mergeable" in result.andon.summary.lower()
    assert merge_calls == []

def test_merge_step_retries_merge_after_base_modified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from issuesmith.lines.develop import merge as develop_merge

    worktree = tmp_path / "wt"
    worktree.mkdir()
    merge_calls: list[int] = []

    def fake_merge_pr(_client, _repo, _pr) -> None:
        merge_calls.append(1)
        if len(merge_calls) == 1:
            raise RuntimeError("405 Base branch was modified")

    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_pr", fake_merge_pr)
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)

    ctx = StepContext(
        issue_number="7797",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch="feat/issue-7797",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert merge_calls == [1, 1]
