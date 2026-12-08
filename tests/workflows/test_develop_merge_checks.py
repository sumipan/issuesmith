"""Develop merge waits for PR checks (refs sumipan/issuesmith#8791)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop import merge as develop_merge
from issuesmith.verbs.publish import RebumpResult


def _passing_check(**overrides: object) -> dict:
    base = {
        "name": "ok",
        "status": "completed",
        "conclusion": "success",
        "html_url": "",
    }
    base.update(overrides)
    return base


def _merge_via_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: MagicMock,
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
    rebump_calls: list[int] = []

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
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: rebump_calls.append(1),
    )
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
    assert rebump_calls == []


def test_rebump_rereads_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs sumipan/issuesmith#8791 — checks after rebump can still block merge."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    states = iter([{"mergeable": "CONFLICTING"}, {"mergeable": "MERGEABLE"}])
    rebumped: list[int] = []
    failing = {
        "name": "ci",
        "status": "completed",
        "conclusion": "failure",
        "html_url": "https://example.test/run/2",
    }
    client = MagicMock()
    client.pr_checks.side_effect = lambda *_a, **_k: (
        [failing] if rebumped else [_passing_check()]
    )

    def fake_rebump(*_a, **_k) -> RebumpResult:
        rebumped.append(1)
        return RebumpResult(status="rebumped")

    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: next(states))
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "rebump_onto_base", fake_rebump)
    merge_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *_a, **_k: merge_calls.append(1),
    )
    result = develop_merge._merge_via_pr(
        worktree,
        client,
        "example/repo",
        13,
        "feat/x",
        "main",
    )
    assert rebumped == [1]
    assert merge_calls == []
    assert result is not None
    assert result.andon is not None
    assert result.andon.kind == "blocked"
    assert "https://example.test/run/2" in result.andon.summary
    assert "not mergeable" not in result.andon.summary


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


def test_merge_step_rebumps_once_then_merges(tmp_path: Path, monkeypatch) -> None:
    """refs #7398 AC8: merge step rebump once then merges when PR becomes mergeable."""

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(worktree)],
        check=True,
        capture_output=True,
    )
    state_calls: list[str] = []

    def fake_merge_state(_client, _repo, _pr) -> dict:
        state_calls.append("state")
        if len(state_calls) == 1:
            return {"mergeable": "CONFLICTING"}
        return {"mergeable": "MERGEABLE"}

    monkeypatch.setattr(develop_merge, "merge_state", fake_merge_state)
    merge_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda _client, _repo, pr: merge_calls.append(pr),
    )
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 42)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: _merge_forge_with_passing_checks())
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: RebumpResult(status="rebumped"),
    )
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)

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
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert len(state_calls) == 2
    assert merge_calls == [42]

def test_merge_step_andons_when_rebump_not_bump_only(tmp_path: Path, monkeypatch) -> None:
    """refs #7398 AC9: not_bump_only rebump keeps blocked andon without merge."""

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "CONFLICTING"},
    )
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no merge")))
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 7)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: _merge_forge_with_passing_checks())
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: RebumpResult(
            status="not_bump_only", conflict_files=("src/x.py",), detail=""
        ),
    )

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
    assert result.andon.kind == "blocked"
    assert "src/x.py" in result.andon.summary

def test_merge_step_generic_merge_error_stays_broken(tmp_path: Path, monkeypatch) -> None:
    """refs #7398: only 405 / base-modified merge errors trigger a rebump."""

    from issuesmith.lines.develop import merge as develop_merge

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(
        develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"}
    )

    def _boom(*_a, **_k):
        raise RuntimeError("403 Forbidden")

    rebump_calls: list[object] = []
    monkeypatch.setattr(develop_merge, "merge_pr", _boom)
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 7)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: _merge_forge_with_passing_checks())
    monkeypatch.setattr(
        develop_merge, "rebump_onto_base", lambda *a, **_k: rebump_calls.append(a)
    )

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
    assert rebump_calls == []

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
    from issuesmith.verbs.publish import RebumpResult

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
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: RebumpResult(
            status="not_bump_only", conflict_files=("src/x.py",), detail=""
        ),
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
    assert "src/x.py" in result.andon.summary
    assert merge_calls == []

def test_merge_step_rebumps_until_mergeable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    states = iter(
        [
            {"mergeable": "CONFLICTING"},
            {"mergeable": "CONFLICTING"},
            {"mergeable": "MERGEABLE"},
        ]
    )
    rebump_calls: list[int] = []
    merge_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: next(states),
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: rebump_calls.append(1) or RebumpResult(status="rebumped"),
    )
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
    assert result.status == "done"
    assert len(rebump_calls) == 2
    assert merge_calls == [1]

def test_merge_step_andons_after_rebump_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.publish import RebumpResult

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(develop_merge, "_STATE_WAIT_ATTEMPTS", 5)
    monkeypatch.setattr(develop_merge, "_STATE_WAIT_SECONDS", 0)
    monkeypatch.setattr(develop_merge, "_REBUMP_MAX", 2)
    rebump_calls: list[int] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_state",
        lambda *_a, **_k: {"mergeable": "CONFLICTING"},
    )
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: rebump_calls.append(1) or RebumpResult(status="rebumped"),
    )
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no merge")),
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
    assert len(rebump_calls) == 2
    assert "rebumped 2 time(s)" in result.andon.summary

def test_merge_step_retries_merge_after_base_modified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from issuesmith.lines.develop import merge as develop_merge

    worktree = tmp_path / "wt"
    worktree.mkdir()
    merge_calls: list[int] = []
    rebump_calls: list[int] = []

    def fake_merge_pr(_client, _repo, _pr) -> None:
        merge_calls.append(1)
        if len(merge_calls) == 1:
            raise RuntimeError("405 Base branch was modified")

    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_pr", fake_merge_pr)
    monkeypatch.setattr(
        develop_merge,
        "rebump_onto_base",
        lambda *_a, **_k: rebump_calls.append(1),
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
    assert merge_calls == [1, 1]
    assert rebump_calls == []
