"""Develop merge waits for PR checks (refs sumipan/issuesmith#8791)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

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
