"""Tests for the PR path of ``lines.develop.merge.run``.

The origin is a non-bare repository that is also the ``LocalForge`` root, because
``LocalForge.pr_merge`` runs ``git merge --no-ff`` inside it. The feature branch
is pushed there from the worktree.

``get_forge()`` builds a ``LocalForge`` without ``checks_command``, so its checks
always pass. The failed-check test therefore replaces ``merge.get_forge`` with a
real ``LocalForge`` configured with a failing check command (ghdag's own
implementation, not a fake of an issuesmith part).

Left out because ``LocalForge.run_get`` always raises: rerun of failed Actions
jobs, the ``merge.ci_rerun_passed`` comment and the pending-check timeout.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from ghdag.forge import LocalForge

from issuesmith import config as config_mod
from issuesmith.config import StepConfig
from issuesmith.contract import StepContext
from issuesmith.lines.develop import merge
from issuesmith.verbs.finalize import read_result

REPO = "example/reference-host"
BRANCH = "feat/issue-1-abc"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _identity(repo: Path) -> None:
    git(repo, "config", "user.name", "tester")
    git(repo, "config", "user.email", "tester@example.invalid")


def commit_file(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-m", f"add {name}")
    return git(repo, "rev-parse", "HEAD")


class Setup:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_config: Path):
        self.origin = tmp_path / "origin"
        self.worktree = tmp_path / "work"
        self.origin.mkdir()
        git(self.origin, "init", "-b", "main")
        _identity(self.origin)
        commit_file(self.origin, "base.txt", "base\n")
        git(tmp_path, "clone", str(self.origin), str(self.worktree))
        _identity(self.worktree)
        git(self.worktree, "checkout", "-b", BRANCH)
        commit_file(self.worktree, "feature.txt", "feature\n")
        config_mod.reset_config_cache()
        monkeypatch.setenv("GHDAG_FORGE", "local")
        monkeypatch.setenv("GHDAG_FORGE_ROOT", str(self.origin))
        for name in ("GHDAG_REDO_ATTEMPT", "GHDAG_REDO_REASON_PATH", "GHDAG_REDO_PREVIOUS_RESULT"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(merge, "_CHECK_WAIT_SECONDS", 0)
        monkeypatch.setattr(merge, "_STATE_WAIT_SECONDS", 0)
        self.forge = LocalForge(self.origin)
        # the forge keeps its data in .forge; keep it out of merges
        (self.origin / ".git" / "info" / "exclude").write_text(".forge/\n")
        self.issue = self.forge.issue_create("t", "b")

    def run(self):
        ctx = StepContext(
            issue_number=str(self.issue),
            base_branch="main",
            handler_name="develop",
            is_cross_repo="false",
            target_clone_path="",
            source="",
            workflow_name="develop",
            worktree_path=str(self.worktree),
            branch=BRANCH,
            target_repo=REPO,
            issue_repo=REPO,
        )
        return merge.run(ctx, StepConfig(module="issuesmith.lines.develop.merge"))

    def on_origin_main(self, sha: str) -> bool:
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, "main"],
            cwd=self.origin, capture_output=True,
        )
        return proc.returncode == 0


@pytest.fixture
def setup(tmp_path, monkeypatch, tmp_config):
    return Setup(tmp_path, monkeypatch, tmp_config)


def test_pr_path_creates_pr_waits_for_checks_and_merges(setup):
    result = setup.run()

    assert result.status == "done"
    pulls = setup.forge.pr_list(state="all", repo=REPO)
    assert len(pulls) == 1
    assert pulls[0]["headRefName"] == BRANCH
    assert git(setup.origin, "show", "main:feature.txt") == "feature"
    assert str(setup.forge.issue_get(setup.issue)["state"]).lower() == "closed"


def test_pr_path_reuses_existing_pr(setup):
    git(setup.worktree, "push", "origin", BRANCH)
    setup.forge.pr_create("main", BRANCH, "existing", "body", repo=REPO)

    result = setup.run()

    assert result.status == "done"
    assert len(setup.forge.pr_list(state="all", repo=REPO)) == 1


def test_pr_path_records_merge_commit_on_origin_main(setup):
    result = setup.run()

    assert result.status == "done"
    recorded = read_result(setup.forge, setup.issue)
    assert recorded["merge_commit"] != "-"
    assert recorded["pr"] != "-"
    assert setup.on_origin_main(recorded["merge_commit"])
    assert git(setup.origin, "rev-parse", "main") == recorded["merge_commit"]


def test_pr_path_catches_branch_up_when_base_moved(setup):
    git(setup.worktree, "push", "origin", BRANCH)
    git(setup.origin, "checkout", "main")
    moved = commit_file(setup.origin, "moved.txt", "moved\n")

    result = setup.run()

    assert result.status == "done"
    # the worktree branch was rebased onto the moved base before merging
    git(setup.worktree, "merge-base", "--is-ancestor", moved, "HEAD")
    assert git(setup.origin, "show", "main:moved.txt") == "moved"
    assert git(setup.origin, "show", "main:feature.txt") == "feature"
    assert setup.on_origin_main(read_result(setup.forge, setup.issue)["merge_commit"])


def test_failed_check_raises_andon_naming_the_check(setup, monkeypatch):
    failing = LocalForge(
        setup.origin, checks_command=[sys.executable, "-c", "raise SystemExit(1)"]
    )
    monkeypatch.setattr(merge, "get_forge", lambda *a, **k: failing)

    result = setup.run()

    assert result.status == "andon"
    assert result.andon.rule_id == "merge.pr_checks_failed"
    assert "local" in result.andon.summary
    assert not setup.on_origin_main(git(setup.worktree, "rev-parse", "HEAD"))
