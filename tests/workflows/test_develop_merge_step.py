"""Develop merge step result and publish metadata tests."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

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
    from issuesmith.verbs.publish import pr_title_and_body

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
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: next(locate))
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)
    monkeypatch.setattr(develop_merge, "_merge_via_pr", lambda *_a, **_k: None)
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
    from issuesmith.verbs.publish import pr_title_and_body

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
    monkeypatch.setattr(develop_merge, "publish_branch", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: next(locate))
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)
    monkeypatch.setattr(develop_merge, "_merge_via_pr", lambda *_a, **_k: None)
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
    ctx = _merge_step_ctx(worktree, str(number))
    assert develop_merge.run(ctx, StepConfig()).status == "done"
    assert states == ["OPEN"]

def _target_origin_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "README").write_text("base\n", encoding="utf-8")
    _git(seed, "add", "README")
    _git(seed, "commit", "-m", "init")
    subprocess.run(["git", "clone", "--bare", str(seed), str(origin)], check=True, capture_output=True)
    clone = tmp_path / "target_clone"
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "T")
    return origin, clone


def _patch_merge_cross_repo_config(
    monkeypatch: pytest.MonkeyPatch, develop_merge, root: Path
) -> None:
    lang = get_config().language
    monkeypatch.setattr(
        develop_merge,
        "get_config",
        lambda: SimpleNamespace(
            merges_without_pr=lambda _repo: False,
            host_is_repo_checkout=False,
            root=root,
            language=lang,
            paths=get_config().paths,
        ),
    )


def _missing_worktree_merge_ctx(
    issue_number: str,
    *,
    target_clone: Path,
    host_root: Path,
) -> StepContext:
    missing = host_root / "missing-worktree"
    return StepContext(
        issue_number=issue_number,
        base_branch="main",
        handler_name="develop",
        is_cross_repo="true",
        target_clone_path=str(target_clone),
        target_repo="example/target",
        issue_repo="example/host",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(missing),
        branch=f"feat/issue-{issue_number}",
    )


def test_merge_step_worktree_missing_done_when_merge_commit_on_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10220 — merge step finishes when result merge_commit is already on origin/main."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.finalize import close_issue, write_result

    _target_origin_and_clone(tmp_path)
    target_clone = tmp_path / "target_clone"
    _git(target_clone, "checkout", "main")
    (target_clone / "README").write_text("merged\n", encoding="utf-8")
    _git(target_clone, "add", "README")
    _git(target_clone, "commit", "-m", "merge")
    _git(target_clone, "push", "origin", "main")
    merge_sha = _git(target_clone, "rev-parse", "HEAD").stdout.strip()

    forge = LocalForge(tmp_path / "forge")
    number = forge.issue_create("done", "b")
    write_result(
        forge,
        number,
        target_repo="example/target",
        pr="-",
        merge_commit=merge_sha,
        version="-",
    )
    close_issue(forge, number)

    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    _patch_merge_cross_repo_config(monkeypatch, develop_merge, tmp_path)

    ctx = _missing_worktree_merge_ctx(str(number), target_clone=target_clone, host_root=tmp_path)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert result.irreversible is True
    assert result.andon is None


def test_merge_step_worktree_missing_andon_when_merge_commit_not_on_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10220 — missing worktree with off-base merge_commit raises merge.worktree_missing."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.finalize import write_result

    _target_origin_and_clone(tmp_path)
    target_clone = tmp_path / "target_clone"
    _git(target_clone, "checkout", "-b", "side")
    (target_clone / "side.txt").write_text("side\n", encoding="utf-8")
    _git(target_clone, "add", "side.txt")
    _git(target_clone, "commit", "-m", "side")
    _git(target_clone, "push", "-u", "origin", "side")
    side_sha = _git(target_clone, "rev-parse", "HEAD").stdout.strip()

    forge = LocalForge(tmp_path / "forge2")
    number = forge.issue_create("andon", "b")
    write_result(
        forge,
        number,
        target_repo="example/target",
        pr="-",
        merge_commit=side_sha,
        version="-",
    )

    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    _patch_merge_cross_repo_config(monkeypatch, develop_merge, tmp_path)

    ctx = _missing_worktree_merge_ctx(str(number), target_clone=target_clone, host_root=tmp_path)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.rule_id == "merge.worktree_missing"
    assert f"merge_commit {side_sha}" in result.andon.summary
    assert "origin/main" in result.andon.summary


def test_merge_step_worktree_missing_closes_when_result_all_dash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10220 — missing worktree with empty result still closes the issue."""
    from ghdag.forge import LocalForge

    from issuesmith.lines.develop import merge as develop_merge
    from issuesmith.verbs.finalize import write_result

    _target_origin_and_clone(tmp_path)
    target_clone = tmp_path / "target_clone"

    forge = LocalForge(tmp_path / "forge3")
    number = forge.issue_create("dash", "b")
    write_result(
        forge,
        number,
        target_repo="example/target",
        pr="-",
        merge_commit="-",
        version="-",
    )

    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: forge)
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    _patch_merge_cross_repo_config(monkeypatch, develop_merge, tmp_path)

    ctx = _missing_worktree_merge_ctx(str(number), target_clone=target_clone, host_root=tmp_path)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert forge.issue_get(number, fields=["state"])["state"] == "CLOSED"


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


_FAILED_PR_CHECK = {
    "name": "ci",
    "status": "completed",
    "conclusion": "failure",
    "html_url": "https://github.com/example/repo/actions/runs/101/job/9",
}


def _patch_same_repo_pr_merge_config(
    monkeypatch: pytest.MonkeyPatch, develop_merge, root: Path
) -> None:
    lang = get_config().language
    monkeypatch.setattr(
        develop_merge,
        "get_config",
        lambda: SimpleNamespace(
            merges_without_pr=lambda _repo: False,
            host_is_repo_checkout=True,
            root=root,
            language=lang,
            steps={},
            paths=get_config().paths,
        ),
    )


def _advance_origin_main(seed: Path, bare: Path, worktree: Path) -> None:
    _git(seed, "checkout", "main")
    (seed / "ahead.txt").write_text("ahead\n", encoding="utf-8")
    _git(seed, "add", "ahead.txt")
    _git(seed, "commit", "-m", "advance main")
    subprocess.run(
        ["git", "-C", str(bare), "fetch", str(seed), "main:main"],
        check=True,
        capture_output=True,
    )
    _git(worktree, "fetch", "origin", "main")


def _pr_merge_bare_worktree(
    tmp_path: Path, issue_num: int
) -> tuple[Path, Path, Path, str]:
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "README").write_text("base\n", encoding="utf-8")
    _git(seed, "add", "README")
    _git(seed, "commit", "-m", "init")
    subprocess.run(["git", "clone", "--bare", str(seed), str(origin)], check=True, capture_output=True)
    worktree = tmp_path / "worktree"
    subprocess.run(["git", "clone", str(origin), str(worktree)], check=True, capture_output=True)
    _git(worktree, "config", "user.email", "t@example.com")
    _git(worktree, "config", "user.name", "T")
    branch = f"feat/issue-{issue_num}-x"
    _git(worktree, "checkout", "-b", branch)
    return seed, origin, worktree, branch


def _origin_branch_sha(worktree: Path, branch: str) -> str:
    _git(worktree, "fetch", "origin", branch)
    proc = _git(worktree, "rev-parse", f"refs/remotes/origin/{branch}")
    assert proc.returncode == 0
    return proc.stdout.strip()


def _pr_merge_step_ctx(worktree: Path, issue_num: int, branch: str) -> StepContext:
    return StepContext(
        issue_number=str(issue_num),
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path="",
        target_repo="example/repo",
        issue_repo="example/repo",
        source="",
        workflow_name="issuesmith",
        worktree_path=str(worktree),
        branch=branch,
    )


def _stub_pr_merge_finalize(monkeypatch: pytest.MonkeyPatch, develop_merge) -> None:
    monkeypatch.setattr(develop_merge, "_commit_gate_autofixes", lambda _w: "")
    monkeypatch.setattr(develop_merge, "_locate_pr", lambda *_a, **_k: 7)
    monkeypatch.setattr(develop_merge, "_sleep", lambda _sec: None)
    monkeypatch.setattr(develop_merge, "merge_state", lambda *_a, **_k: {"mergeable": "MERGEABLE"})
    monkeypatch.setattr(develop_merge, "cleanup_worktrees", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "cleanup_branches", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "close_issue", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "write_result", lambda *_a, **_k: None)
    monkeypatch.setattr(develop_merge, "_result_pr_url", lambda *_a, **_k: "-")
    monkeypatch.setattr(develop_merge, "_result_merge_commit_after_pr", lambda *_a, **_k: "-")


def test_pr_merge_rebases_behind_branch_before_waiting_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Refs #10320 AC1 — m1 rebases a behind branch before PR checks."""
    from issuesmith.lines.develop import merge as develop_merge

    issue_num = 103201
    seed, origin, worktree, branch = _pr_merge_bare_worktree(tmp_path, issue_num)
    (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(worktree, "add", "feature.txt")
    _git(worktree, "commit", "-m", "feature")
    _git(worktree, "push", "-u", "origin", branch)
    remote_before = _origin_branch_sha(worktree, branch)
    _advance_origin_main(seed, origin, worktree)

    check_shas: list[str] = []
    client = MagicMock()

    def _record_checks(*_a, **_k):
        check_shas.append(_origin_branch_sha(worktree, branch))
        return [_FAILED_PR_CHECK]

    client.pr_checks.side_effect = _record_checks
    client.run_get.return_value = {"status": "completed", "run_attempt": 2}

    _stub_pr_merge_finalize(monkeypatch, develop_merge)
    _patch_same_repo_pr_merge_config(monkeypatch, develop_merge, tmp_path)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)

    ctx = _pr_merge_step_ctx(worktree, issue_num, branch)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.rule_id == "merge.pr_checks_failed"
    assert remote_before != _origin_branch_sha(worktree, branch)
    assert check_shas
    assert check_shas[0] != remote_before
    assert f"MERGE_REBASE: {branch}" in capsys.readouterr().err


def test_pr_merge_merges_after_rebased_commit_checks_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10320 AC2 — merge succeeds when checks pass on the rebased tip."""
    from issuesmith.lines.develop import merge as develop_merge

    issue_num = 103202
    seed, origin, worktree, branch = _pr_merge_bare_worktree(tmp_path, issue_num)
    (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(worktree, "add", "feature.txt")
    _git(worktree, "commit", "-m", "feature")
    _git(worktree, "push", "-u", "origin", branch)
    _advance_origin_main(seed, origin, worktree)

    client = MagicMock()
    client.pr_checks.return_value = [_PASSING_PR_CHECK]
    merge_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        develop_merge,
        "merge_pr",
        lambda *args: merge_calls.append(args),
    )

    _stub_pr_merge_finalize(monkeypatch, develop_merge)
    _patch_same_repo_pr_merge_config(monkeypatch, develop_merge, tmp_path)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)

    ctx = _pr_merge_step_ctx(worktree, issue_num, branch)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert merge_calls == [(client, "example/repo", 7)]


def test_pr_merge_up_to_date_branch_keeps_pr_checks_failed_andon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Refs #10320 AC3 — up-to-date branch with failing checks does not rebase."""
    from issuesmith.lines.develop import merge as develop_merge

    issue_num = 103203
    _seed, _origin, worktree, branch = _pr_merge_bare_worktree(tmp_path, issue_num)
    (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(worktree, "add", "feature.txt")
    _git(worktree, "commit", "-m", "feature")
    _git(worktree, "push", "-u", "origin", branch)
    remote_before = _origin_branch_sha(worktree, branch)

    client = MagicMock()
    client.pr_checks.return_value = [_FAILED_PR_CHECK]
    client.run_get.return_value = {"status": "completed", "run_attempt": 2}

    _stub_pr_merge_finalize(monkeypatch, develop_merge)
    _patch_same_repo_pr_merge_config(monkeypatch, develop_merge, tmp_path)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: None)

    ctx = _pr_merge_step_ctx(worktree, issue_num, branch)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.rule_id == "merge.pr_checks_failed"
    assert _origin_branch_sha(worktree, branch) == remote_before
    assert "MERGE_REBASE:" not in capsys.readouterr().err


def test_pr_merge_up_to_date_branch_merges_without_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Refs #10320 AC4 — up-to-date branch merges without rebasing or extra push."""
    from issuesmith.lines.develop import merge as develop_merge

    issue_num = 103204
    _seed, _origin, worktree, branch = _pr_merge_bare_worktree(tmp_path, issue_num)
    (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(worktree, "add", "feature.txt")
    _git(worktree, "commit", "-m", "feature")
    _git(worktree, "push", "-u", "origin", branch)
    remote_before = _origin_branch_sha(worktree, branch)

    client = MagicMock()
    client.pr_checks.return_value = [_PASSING_PR_CHECK]
    merge_calls: list[int] = []
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: merge_calls.append(1))

    _stub_pr_merge_finalize(monkeypatch, develop_merge)
    _patch_same_repo_pr_merge_config(monkeypatch, develop_merge, tmp_path)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)

    ctx = _pr_merge_step_ctx(worktree, issue_num, branch)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "done"
    assert result.markers == ["MERGE_DONE"]
    assert merge_calls == [1]
    assert _origin_branch_sha(worktree, branch) == remote_before
    assert "MERGE_REBASE:" not in capsys.readouterr().err


def test_pr_merge_rebase_conflict_andons_and_restores_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10320 AC5 — rebase conflict leaves HEAD and remote branch unchanged."""
    from issuesmith.lines.develop import merge as develop_merge

    issue_num = 103205
    seed, origin, worktree, branch = _pr_merge_bare_worktree(tmp_path, issue_num)
    (worktree / "README").write_text("feature line\n", encoding="utf-8")
    _git(worktree, "add", "README")
    _git(worktree, "commit", "-m", "feature readme")
    _git(worktree, "push", "-u", "origin", branch)
    head_before = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    remote_before = _origin_branch_sha(worktree, branch)
    _git(seed, "checkout", "main")
    (seed / "README").write_text("main line\n", encoding="utf-8")
    _git(seed, "add", "README")
    _git(seed, "commit", "-m", "main readme")
    subprocess.run(
        ["git", "-C", str(origin), "fetch", str(seed), "main:main"],
        check=True,
        capture_output=True,
    )
    _git(worktree, "fetch", "origin", "main")

    client = MagicMock()
    merge_calls: list[int] = []
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: merge_calls.append(1))

    _stub_pr_merge_finalize(monkeypatch, develop_merge)
    _patch_same_repo_pr_merge_config(monkeypatch, develop_merge, tmp_path)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)

    ctx = _pr_merge_step_ctx(worktree, issue_num, branch)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.rule_id == "merge.rebase_conflict"
    assert _git(worktree, "rev-parse", "HEAD").stdout.strip() == head_before
    assert not (worktree / ".git" / "rebase-merge").exists()
    assert _origin_branch_sha(worktree, branch) == remote_before
    assert merge_calls == []


def test_pr_merge_push_rejected_after_rebase_andons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10320 AC6 — rejected push after rebase surfaces merge.push_rejected."""
    from issuesmith.lines.develop import merge as develop_merge

    issue_num = 103206
    seed, origin, worktree, branch = _pr_merge_bare_worktree(tmp_path, issue_num)
    (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(worktree, "add", "feature.txt")
    _git(worktree, "commit", "-m", "feature")
    _git(worktree, "push", "-u", "origin", branch)
    _advance_origin_main(seed, origin, worktree)
    hook = origin / "hooks" / "pre-receive"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    client = MagicMock()
    merge_calls: list[int] = []
    monkeypatch.setattr(develop_merge, "merge_pr", lambda *_a, **_k: merge_calls.append(1))

    _stub_pr_merge_finalize(monkeypatch, develop_merge)
    _patch_same_repo_pr_merge_config(monkeypatch, develop_merge, tmp_path)
    monkeypatch.setattr(develop_merge, "get_forge", lambda **_k: client)

    ctx = _pr_merge_step_ctx(worktree, issue_num, branch)
    result = develop_merge.run(ctx, StepConfig())
    assert result.status == "andon"
    assert result.andon is not None
    assert result.andon.rule_id == "merge.push_rejected"
    assert merge_calls == []

