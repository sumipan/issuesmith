"""Tests for the worktree helpers: base fetch retry, worktree preparation, base inclusion.

Everything runs real git against a bare ``origin`` under ``tmp_path``. The only
replaced part is the module's own ``_sleep``, recorded instead of waited on.

Left out because it needs a hung process: the fetch timeout.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from issuesmith import config as config_mod
from issuesmith import env as env_vars
from issuesmith import worktree
from issuesmith.contract import StepResult
from issuesmith.worktree import (
    WorktreeError,
    assert_jobs_clean,
    clone_if_missing,
    ensure_base_included,
    fetch_base_or_raise,
    fetch_base_with_retry,
    prepare_worktree,
    resolve_base_ref,
    validate_branch,
)

REPO = "example/reference-host"
BRANCH = "feat/issue-1-abc"
_DATE = iter(range(1_600_000_000, 1_700_000_000))


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def identify(repo: Path) -> None:
    git(repo, "config", "user.name", "tester")
    git(repo, "config", "user.email", "tester@example.invalid")


def commit_file(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    stamp = f"{next(_DATE)} +0000"
    env = {**os.environ, "GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp}
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-m", f"change {name}"],
        cwd=repo, env=env, capture_output=True, check=True,
    )
    return git(repo, "rev-parse", "HEAD")


class Repos:
    """A bare origin, a second clone that advances it, and the working clone."""

    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        self.other = tmp_path / "other"
        self.work = tmp_path / "work"
        subprocess.run(
            ["git", "init", "--bare", "--ref-format=files", "-b", "main", str(self.origin)],
            check=True, capture_output=True,
        )
        git(tmp_path, "clone", "--ref-format=files", str(self.origin), str(self.other))
        identify(self.other)
        git(self.other, "checkout", "-b", "main")
        commit_file(self.other, "a.txt", "one\ntwo\n")
        git(self.other, "push", "origin", "main")
        git(tmp_path, "clone", "--ref-format=files", str(self.origin), str(self.work))
        identify(self.work)

    def advance_origin(self, name: str = "new.txt", text: str = "new\n") -> str:
        sha = commit_file(self.other, name, text)
        git(self.other, "push", "origin", "main")
        return sha

    def lock_file(self) -> Path:
        lock = self.work / ".git" / "refs" / "remotes" / "origin" / "main.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("")
        return lock


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    return Repos(tmp_path)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(worktree, "_sleep", recorded.append)
    return recorded


def test_fetch_retries_after_transient_ref_lock_and_succeeds(
    repos: Repos, monkeypatch: pytest.MonkeyPatch
):
    new_sha = repos.advance_origin()
    lock = repos.lock_file()
    delays: list[float] = []

    def release_lock(seconds: float) -> None:
        delays.append(seconds)
        lock.unlink(missing_ok=True)

    monkeypatch.setattr(worktree, "_sleep", release_lock)

    assert fetch_base_with_retry(repos.work, "main") is True
    assert len(delays) >= 1
    assert git(repos.work, "rev-parse", "origin/main") == new_sha


def test_fetch_gives_up_when_ref_lock_persists(repos: Repos, sleeps: list[float]):
    repos.advance_origin()
    repos.lock_file()

    assert fetch_base_with_retry(repos.work, "main") is False
    assert sleeps
    with pytest.raises(WorktreeError):
        fetch_base_or_raise(repos.work, "main")


def test_fetch_waits_for_a_held_fetch_lock_then_proceeds(repos: Repos, sleeps: list[float]):
    new_sha = repos.advance_origin()
    (repos.work / ".git" / "issuesmith-fetch.lock").mkdir()

    assert fetch_base_with_retry(repos.work, "main") is True
    assert sleeps
    assert git(repos.work, "rev-parse", "origin/main") == new_sha


def test_fetch_fails_without_a_usable_git_directory(tmp_path: Path, sleeps: list[float]):
    broken = tmp_path / "broken"
    (broken / ".git").mkdir(parents=True)

    assert fetch_base_with_retry(broken, "main") is False


def test_fetch_or_raise_reports_a_reason_for_a_non_transient_failure(
    repos: Repos, tmp_path: Path, sleeps: list[float]
):
    git(repos.work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))

    with pytest.raises(WorktreeError) as info:
        fetch_base_or_raise(repos.work, "main")

    assert re.search(r"origin:main: \S", str(info.value))
    assert sleeps == []


def test_prepare_worktree_creates_missing_worktree_on_new_branch(repos: Repos, tmp_path: Path):
    target = tmp_path / "trees" / "one"

    prepare_worktree(repos.work, target, BRANCH, "origin/main")

    assert git(target, "branch", "--show-current") == BRANCH
    assert git(target, "rev-parse", "HEAD") == git(repos.work, "rev-parse", "origin/main")


def test_prepare_worktree_attaches_existing_local_branch(repos: Repos, tmp_path: Path):
    git(repos.work, "branch", BRANCH, "origin/main")
    target = tmp_path / "trees" / "attached"

    prepare_worktree(repos.work, target, BRANCH, "origin/main")

    assert git(target, "branch", "--show-current") == BRANCH


def test_prepare_worktree_keeps_existing_worktree_on_same_branch(repos: Repos, tmp_path: Path):
    target = tmp_path / "trees" / "again"
    prepare_worktree(repos.work, target, BRANCH, "origin/main")
    marker = target / "marker.txt"
    marker.write_text("keep\n")

    prepare_worktree(repos.work, target, BRANCH, "origin/main")

    assert marker.read_text() == "keep\n"
    assert git(target, "branch", "--show-current") == BRANCH


def test_prepare_worktree_rejects_existing_worktree_on_another_branch(
    repos: Repos, tmp_path: Path
):
    target = tmp_path / "trees" / "other"
    prepare_worktree(repos.work, target, BRANCH, "origin/main")

    with pytest.raises(WorktreeError):
        prepare_worktree(repos.work, target, "feat/issue-2-def", "origin/main")


@pytest.mark.parametrize("is_dir", [True, False])
def test_prepare_worktree_rejects_existing_path_that_is_not_a_worktree(
    repos: Repos, tmp_path: Path, is_dir: bool
):
    target = tmp_path / "plain"
    if is_dir:
        target.mkdir()
    else:
        target.write_text("x\n")

    with pytest.raises(WorktreeError):
        prepare_worktree(repos.work, target, BRANCH, "origin/main")


def test_prepare_worktree_rejects_worktree_of_another_repository(repos: Repos, tmp_path: Path):
    stranger = tmp_path / "stranger"
    git(tmp_path, "clone", "--ref-format=files", str(repos.origin), str(stranger))
    git(stranger, "checkout", "-q", "-b", BRANCH)

    with pytest.raises(WorktreeError):
        prepare_worktree(repos.work, stranger, BRANCH, "origin/main")


def test_prepare_worktree_fails_when_base_ref_is_missing(repos: Repos, tmp_path: Path):
    with pytest.raises(WorktreeError):
        prepare_worktree(repos.work, tmp_path / "trees" / "x", BRANCH, "origin/nope")


def test_prepare_worktree_fails_when_branch_is_checked_out_elsewhere(
    repos: Repos, tmp_path: Path
):
    git(repos.work, "checkout", "-q", "-b", BRANCH)

    with pytest.raises(WorktreeError):
        prepare_worktree(repos.work, tmp_path / "trees" / "busy", BRANCH, "origin/main")


def test_resolve_base_ref_prefers_remote_then_local_then_raises(repos: Repos):
    assert resolve_base_ref(repos.work, "main") == "origin/main"

    git(repos.work, "update-ref", "-d", "refs/remotes/origin/main")
    assert resolve_base_ref(repos.work, "main") == "refs/heads/main"

    with pytest.raises(WorktreeError):
        resolve_base_ref(repos.work, "no-such-base")


def test_validate_branch_rejects_malformed_name_and_accepts_valid_one():
    validate_branch(BRANCH)
    with pytest.raises(WorktreeError):
        validate_branch("feat/issue..1")


def _worktree(repos: Repos, tmp_path: Path) -> Path:
    target = tmp_path / "trees" / "branch"
    prepare_worktree(repos.work, target, BRANCH, "origin/main")
    return target


def _ensure(target: Path, caller_step: str = "design", **kwargs) -> StepResult | None:
    return ensure_base_included(
        target, "main", None, 7,  # type: ignore[arg-type]
        stale_base_comment_template="", caller_step=caller_step, **kwargs,
    )


def test_ensure_base_included_returns_none_when_base_is_already_in_head(
    repos: Repos, tmp_path: Path
):
    target = _worktree(repos, tmp_path)
    before = git(target, "rev-parse", "HEAD")

    assert _ensure(target) is None
    assert git(target, "rev-parse", "HEAD") == before


def test_ensure_base_included_rebases_when_the_rebase_is_clean(repos: Repos, tmp_path: Path):
    target = _worktree(repos, tmp_path)
    commit_file(target, "feature.txt", "feature\n")
    repos.advance_origin()
    fetch_base_or_raise(repos.work, "main")

    assert _ensure(target) is None

    git(target, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    assert (target / "feature.txt").exists()
    assert (target / "new.txt").exists()


def _conflicted(repos: Repos, tmp_path: Path) -> Path:
    """A branch worktree whose commit and the fetched base change the same line."""
    target = _worktree(repos, tmp_path)
    commit_file(target, "a.txt", "one\nbranch side\n")
    repos.advance_origin("a.txt", "one\nbase side\n")
    fetch_base_or_raise(repos.work, "main")
    return target


@pytest.mark.parametrize("caller_step", ["design", "prepare", "no-such-step", ""])
def test_ensure_base_included_reports_conflict_and_leaves_no_rebase(
    repos: Repos, tmp_path: Path, tmp_config: Path, caller_step: str
):
    target = _conflicted(repos, tmp_path)

    result = _ensure(target, caller_step, discard_local_only=False)

    assert isinstance(result, StepResult)
    assert result.andon is not None
    assert "resume 7" in result.andon.summary
    git_dir = Path(git(target, "rev-parse", "--absolute-git-dir"))
    assert not (git_dir / "rebase-merge").exists()
    assert not (git_dir / "rebase-apply").exists()
    assert git(target, "diff", "--name-only", "--diff-filter=U") == ""
    assert git(target, "branch", "--show-current") == BRANCH


def test_ensure_base_included_reads_caller_step_from_environment(
    repos: Repos, tmp_path: Path, tmp_config: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(env_vars.CALLER_STEP, "prepare")
    target = _conflicted(repos, tmp_path)

    result = ensure_base_included(
        target, "main", None, 7,  # type: ignore[arg-type]
        stale_base_comment_template="", discard_local_only=False,
    )

    assert result is not None and result.andon is not None
    assert "resume 7" in result.andon.summary


def test_ensure_base_included_keeps_both_sides_of_a_changelog_only_conflict(
    repos: Repos, tmp_path: Path
):
    commit_file(repos.other, "CHANGELOG.md", "# Log\n- start\n")
    git(repos.other, "push", "origin", "main")
    fetch_base_or_raise(repos.work, "main")
    target = _worktree(repos, tmp_path)
    commit_file(target, "CHANGELOG.md", "# Log\n- branch entry\n")
    repos.advance_origin("CHANGELOG.md", "# Log\n- base entry\n")
    fetch_base_or_raise(repos.work, "main")

    assert _ensure(target) is None

    git(target, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    text = (target / "CHANGELOG.md").read_text()
    assert "branch entry" in text and "base entry" in text


def test_ensure_base_included_reports_conflict_for_a_detached_head(
    repos: Repos, tmp_path: Path, tmp_config: Path
):
    target = _conflicted(repos, tmp_path)
    git(target, "checkout", "-q", "--detach")

    result = _ensure(target)

    assert result is not None and result.andon is not None
    assert "resume 7" in result.andon.summary


def test_ensure_base_included_returns_none_without_a_base_ref(repos: Repos, tmp_path: Path):
    target = _worktree(repos, tmp_path)
    git(target, "update-ref", "-d", "refs/remotes/origin/main")

    assert _ensure(target) is None


def test_ensure_base_included_restarts_a_local_only_branch_on_conflict(
    repos: Repos, tmp_path: Path, tmp_config: Path
):
    target = _worktree(repos, tmp_path)
    commit_file(target, "a.txt", "one\nbranch side\n")
    base_sha = repos.advance_origin("a.txt", "one\nbase side\n")
    fetch_base_or_raise(repos.work, "main")

    assert _ensure(target) is None

    assert git(target, "rev-parse", "HEAD") == base_sha
    assert git(target, "branch", "--show-current") == BRANCH


def test_assert_jobs_clean_rejects_untracked_and_modified_files(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--ref-format=files", "-b", "main")
    identify(repo)
    (repo / "jobs").mkdir()
    commit_file(repo, "jobs/tracked.txt", "tracked\n")

    assert_jobs_clean(repo, "jobs")

    (repo / "jobs" / "new.txt").write_text("new\n")
    with pytest.raises(WorktreeError):
        assert_jobs_clean(repo, "jobs")
    (repo / "jobs" / "new.txt").unlink()
    assert_jobs_clean(repo, "jobs")

    (repo / "jobs" / "tracked.txt").write_text("changed\n")
    with pytest.raises(WorktreeError):
        assert_jobs_clean(repo, "jobs")


def test_assert_jobs_clean_fails_outside_a_git_repository(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()

    with pytest.raises(WorktreeError):
        assert_jobs_clean(plain, "jobs")


def _map_remote(tmp_config: Path, remote: Path) -> None:
    tmp_config.write_text(tmp_config.read_text() + f"\ntarget_remotes:\n  {REPO}: {remote}\n")
    config_mod.reset_config_cache()


def test_clone_if_missing_clones_base_branch_from_local_remote(
    repos: Repos, tmp_path: Path, tmp_config: Path
):
    _map_remote(tmp_config, repos.origin)
    target = tmp_path / "clones" / "fresh"

    clone_if_missing(target, REPO, "main")

    assert git(target, "branch", "--show-current") == "main"
    assert (target / "a.txt").exists()


def test_clone_if_missing_leaves_existing_directory_alone(
    repos: Repos, tmp_path: Path, tmp_config: Path
):
    _map_remote(tmp_config, repos.origin)
    target = tmp_path / "clones" / "existing"
    target.mkdir(parents=True)
    (target / "marker.txt").write_text("keep\n")

    clone_if_missing(target, REPO, "main")

    assert (target / "marker.txt").read_text() == "keep\n"
    assert not (target / ".git").exists()


def test_clone_if_missing_raises_when_the_remote_cannot_be_cloned(
    tmp_path: Path, tmp_config: Path
):
    _map_remote(tmp_config, tmp_path / "missing.git")

    with pytest.raises(WorktreeError):
        clone_if_missing(tmp_path / "clones" / "broken", REPO, "main")
