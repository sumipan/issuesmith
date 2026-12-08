"""Develop merge step result and publish metadata tests."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from issuesmith.bump_commits import BUMP_SUBJECT_PREFIX
from issuesmith.config import StepConfig, get_config
from issuesmith.contract import StepContext


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )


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


def _issue_comments(client, number: int) -> list[str]:
    comments = client.get_issue_comments(number)
    return [str(c.get("body") or "") for c in comments if isinstance(c, dict)]


def test_same_repo_merge_uses_publish_metadata(tmp_path: Path, monkeypatch) -> None:
    """refs sumipan/nexus#8011 — merge pr_create uses publish metadata (same repo)."""
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs import pr_title_and_body

    worktree = tmp_path / "wt"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(worktree)],
        check=True,
        capture_output=True,
    )
    issue = 7
    pr_repo = "example/host"
    issue_repo = pr_repo
    title, body = pr_title_and_body(issue, pr_repo, issue_repo)
    captured: dict[str, str] = {}

    def record_create(*, title: str, body: str, **_kwargs: object) -> str:
        captured["title"] = title
        captured["body"] = body
        return "https://example/pull/1"

    client = MagicMock()
    client.pr_create = record_create
    locate = iter([None, 11])

    monkeypatch.setattr(develop_merge, "_commit_gate_autofixes", lambda _w: "")
    monkeypatch.setattr(develop_merge, "_bump_before_publish", lambda *_a, **_k: "")
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: next(locate))
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)
    monkeypatch.setattr(develop_merge, "_merge_via_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_version", lambda *_a, **_k: "1.0.0")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "sha")
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "url")
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "write_result", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)

    lang = get_config().language
    monkeypatch.setattr(
        develop_merge,
        "get_config",
        lambda: SimpleNamespace(
            merges_without_pr=lambda _repo: False,
            host_is_repo_checkout=True,
            root=Path("."),
            language=lang,
        ),
    )

    ctx = StepContext(
        issue_number=str(issue),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        target_repo=pr_repo,
        issue_repo=issue_repo,
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch="feat/issue-7-test",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert captured["title"] == title
    assert captured["body"] == body

def test_cross_repo_merge_uses_publish_metadata(tmp_path: Path, monkeypatch) -> None:
    """refs sumipan/nexus#8011 — merge pr_create uses publish metadata (cross repo)."""
    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs import pr_title_and_body

    worktree = tmp_path / "wt"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(worktree)],
        check=True,
        capture_output=True,
    )
    issue = 7
    pr_repo = "sumipan/issuesmith"
    issue_repo = "example/host"
    title, body = pr_title_and_body(issue, pr_repo, issue_repo)
    captured: dict[str, str] = {}

    def record_create(*, title: str, body: str, **_kwargs: object) -> str:
        captured["title"] = title
        captured["body"] = body
        return "https://example/pull/2"

    client = MagicMock()
    client.pr_create = record_create
    locate = iter([None, 12])

    monkeypatch.setattr(develop_merge, "_commit_gate_autofixes", lambda _w: "")
    monkeypatch.setattr(develop_merge, "_bump_before_publish", lambda *_a, **_k: "")
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: next(locate))
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)
    monkeypatch.setattr(develop_merge, "_merge_via_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_version", lambda *_a, **_k: "1.0.0")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "sha")
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "url")
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "write_result", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)

    lang = get_config().language
    monkeypatch.setattr(
        develop_merge,
        "get_config",
        lambda: SimpleNamespace(
            merges_without_pr=lambda _repo: False,
            host_is_repo_checkout=False,
            root=Path("."),
            language=lang,
            paths=get_config().paths,
        ),
    )

    ctx = StepContext(
        issue_number=str(issue),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="true",
        target_clone_path=".claude/external/issuesmith",
        target_repo=pr_repo,
        issue_repo=issue_repo,
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch="feat/issue-7-cross",
    )
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert captured["title"] == title
    assert captured["body"] == body

def test_merge_step_does_not_bump_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from issuesmith.lines.develop import merge as develop_merge

    seed = tmp_path / "seed"
    worktree = tmp_path / "wt"
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "pyproject.toml").write_text("[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8")
    _git(seed, "add", "pyproject.toml")
    _git(seed, "commit", "-m", "init")
    subprocess.run(["git", "clone", "--bare", str(seed), str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(worktree)], check=True, capture_output=True)
    _git(worktree, "config", "user.email", "t@example.com")
    _git(worktree, "config", "user.name", "T")
    _git(worktree, "fetch", "origin", "main")
    _git(worktree, "checkout", "-b", "feat", "origin/main")
    _git(worktree, "commit", "--allow-empty", "-m", f"{BUMP_SUBJECT_PREFIX}0.0.1")
    run_calls: list[object] = []
    monkeypatch.setattr(develop_merge, "run_bump", lambda *_a, **_k: run_calls.append(1))
    assert develop_merge._bump_before_publish(worktree, "main", target_differs=True) == ""
    assert run_calls == []

def _merge_step_ctx(worktree: Path, issue_number: str) -> StepContext:
    return StepContext(
        issue_number=issue_number,
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch=f"feat/issue-{issue_number}-test",
    )

def test_merge_step_result_comment_not_duplicated_on_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7964 — rerunning merge does not duplicate the result comment."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.finalize import RESULT_MARKER

    forge = LocalForge(tmp_path / "forge")
    number = forge.issue_create("rerun", "b")
    worktree = tmp_path / "wt"
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)
    monkeypatch.setattr(
        forge,
        "pr_checks",
        lambda *_a, **_k: [_PASSING_PR_CHECK],
    )
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "https://example/pull/1")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "abc")
    monkeypatch.setattr(develop_merge, "_result_version", lambda *_a, **_k: "1.0.0")
    ctx = _merge_step_ctx(worktree, str(number))
    assert develop_merge.run(ctx, StepConfig()).status == "done"
    assert develop_merge.run(ctx, StepConfig()).status == "done"
    marked = [
        body
        for body in _issue_comments(forge, number)
        if body.lstrip().startswith(RESULT_MARKER)
    ]
    assert len(marked) == 1

def test_merge_step_writes_result_before_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7964 — result comment is posted while the issue is still open."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge

    forge = LocalForge(tmp_path / "forge")
    number = forge.issue_create("order", "b")
    states: list[str] = []
    real_comment = forge.issue_comment

    def tracking_comment(issue: int, body: str):
        states.append(forge.issue_get(issue, fields=["state"])["state"])
        return real_comment(issue, body)

    forge.issue_comment = tracking_comment  # type: ignore[method-assign]
    worktree = tmp_path / "wt"
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)
    monkeypatch.setattr(
        forge,
        "pr_checks",
        lambda *_a, **_k: [_PASSING_PR_CHECK],
    )
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "-")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "-")
    monkeypatch.setattr(develop_merge, "_result_version", lambda *_a, **_k: "-")
    ctx = _merge_step_ctx(worktree, str(number))
    assert develop_merge.run(ctx, StepConfig()).status == "done"
    assert states == ["OPEN"]

def test_merge_step_closes_when_result_comment_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7964 — merge still closes the issue when write_result raises."""
    from issuesmith.lines.develop import merge as develop_merge

    closed: list[int] = []
    worktree = tmp_path / "wt"
    _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)
    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(
        develop_merge,
        "write_result",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("fail")),
    )
    monkeypatch.setattr(develop_merge, "close_issue", lambda _c, n: closed.append(n))
    ctx = _merge_step_ctx(worktree, "7964")
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert closed == [7964]

def test_merge_step_result_version_from_bump_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7964 — version line reflects publish bump commit or dash."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.finalize import read_result

    def _run_merge_with_bump(worktree: Path, forge: LocalForge, number: int) -> dict[str, str] | None:
        _patch_merge_run_stubs(monkeypatch, develop_merge, worktree)
        monkeypatch.setattr(
            forge,
            "pr_checks",
            lambda *_a, **_k: [_PASSING_PR_CHECK],
        )
        monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
        monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
        monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
        monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)
        monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "-")
        monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "-")
        ctx = _merge_step_ctx(worktree, str(number))
        assert develop_merge.run(ctx, StepConfig()).status == "done"
        return read_result(forge, number)

    def _init_worktree_with_origin(parent: Path) -> Path:
        parent.mkdir(parents=True, exist_ok=True)
        bare = parent / "origin.git"
        worktree = parent / "wt"
        worktree.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(worktree)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.name", "T"], check=True)
        (worktree / "f.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "f.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "remote", "add", "origin", str(bare)], check=True)
        subprocess.run(["git", "-C", str(worktree), "push", "-u", "origin", "main"], check=True, capture_output=True)
        return worktree

    forge = LocalForge(tmp_path / "forge-bump")
    bump_issue = forge.issue_create("bump", "b")
    bump_wt = _init_worktree_with_origin(tmp_path / "bump")
    bump_version = "9.9.9"
    subprocess.run(
        [
            "git",
            "-C",
            str(bump_wt),
            "commit",
            "--allow-empty",
            "-m",
            f"{BUMP_SUBJECT_PREFIX}{bump_version}",
        ],
        check=True,
        capture_output=True,
    )
    with_bump = _run_merge_with_bump(bump_wt, forge, bump_issue)
    assert with_bump is not None
    assert with_bump["version"] == bump_version

    forge_plain = LocalForge(tmp_path / "forge-plain")
    plain_issue = forge_plain.issue_create("plain", "b")
    plain_wt = _init_worktree_with_origin(tmp_path / "plain")
    without_bump = _run_merge_with_bump(plain_wt, forge_plain, plain_issue)
    assert without_bump is not None
    assert without_bump["version"] == "-"
