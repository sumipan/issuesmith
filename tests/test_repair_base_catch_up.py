from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from issuesmith import env
from issuesmith.config import StepConfig, get_config, reset_config_cache
from issuesmith.contract import StepContext
from issuesmith.lines.develop import repair


@pytest.fixture(autouse=True)
def _config(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    for name in list(os.environ):
        if name.startswith("ISSUESMITH_"):
            monkeypatch.delenv(name, raising=False)
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    monkeypatch.setenv(env.CONFIG, str(bundled))
    reset_config_cache()
    monkeypatch.setattr(repair, "get_forge", lambda *a, **k: object())
    yield
    reset_config_cache()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _commit(repo: Path, name: str, content: str, msg: str) -> None:
    (repo / name).write_text(content)
    _git(repo, "add", name)
    _git(repo, "commit", "-m", msg)


def _clone(origin: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    _git(dest, "config", "user.email", "t@example.com")
    _git(dest, "config", "user.name", "t")
    _git(dest, "config", "commit.gpgsign", "false")
    return dest


class Repos:
    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
            check=True,
            capture_output=True,
        )
        self.seed = _clone(self.origin, tmp_path / "seed")
        _git(self.seed, "checkout", "-q", "-B", "main")
        _commit(self.seed, "shared.txt", "base\n", "base")
        _git(self.seed, "push", "-q", "origin", "main")
        self.wt = _clone(self.origin, tmp_path / "wt")
        _git(self.wt, "checkout", "-q", "-b", "issue-1")
        _commit(self.wt, "own.txt", "own\n", "own")
        self.tmp_path = tmp_path

    def advance_main(self, name: str = "fix.txt", content: str = "fix\n") -> None:
        _commit(self.seed, name, content, "main fix")
        _git(self.seed, "push", "-q", "origin", "main")
        _git(self.wt, "fetch", "-q", "origin")

    def head(self) -> str:
        return _git(self.wt, "rev-parse", "HEAD")

    def remote(self, branch: str = "issue-1") -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}")


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    return Repos(tmp_path)


def _ctx(repos: Repos) -> StepContext:
    return StepContext(
        issue_number="1",
        base_branch="main",
        handler_name="develop",
        is_cross_repo="false",
        target_clone_path=str(repos.wt),
        source="t",
        workflow_name="w",
        repair_violations="- X: broken",
        repair_step_origin="verify",
        worktree_path=str(repos.wt),
        branch="issue-1",
    )


def _step() -> StepConfig:
    return StepConfig(template="repair.md")


def _enable_push(monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    steps = get_config().steps
    step = steps["verify"]
    patched = dataclasses.replace(step, repair=dataclasses.replace(step.repair, push=True))
    monkeypatch.setitem(steps, "verify", patched)


def test_base_commit_is_caught_up_before_llm(monkeypatch: pytest.MonkeyPatch, repos: Repos):
    repos.advance_main()
    seen: dict[str, object] = {}

    def fake(*a, **k):
        seen["base_in_head"] = (
            subprocess.run(
                ["git", "-C", str(repos.wt), "merge-base", "--is-ancestor", "origin/main", "HEAD"]
            ).returncode
            == 0
        )
        seen["own"] = (repos.wt / "own.txt").exists()
        return 0, ""

    monkeypatch.setattr(repair, "run_guarded_output", fake)
    result = repair.run(_ctx(repos), _step())
    assert result.status == "done"
    assert seen == {"base_in_head": True, "own": True}


def test_up_to_date_branch_keeps_head(monkeypatch: pytest.MonkeyPatch, repos: Repos):
    before = repos.head()
    seen: list[str] = []

    def fake(*a, **k):
        seen.append(repos.head())
        return 0, ""

    monkeypatch.setattr(repair, "run_guarded_output", fake)
    assert repair.run(_ctx(repos), _step()).status == "done"
    assert seen == [before]


def test_rebase_conflict_skips_llm(monkeypatch: pytest.MonkeyPatch, repos: Repos):
    _commit(repos.wt, "shared.txt", "branch\n", "branch edit")
    before = repos.head()
    repos.advance_main("shared.txt", "main\n")

    def boom(*a, **k):
        raise AssertionError("LLM must not run")

    monkeypatch.setattr(repair, "run_guarded_output", boom)
    result = repair.run(_ctx(repos), _step())
    assert result.status == "andon"
    assert result.andon.rule_id == "p0.base_rebase_conflict"
    git_dir = repos.wt / ".git"
    assert not (git_dir / "rebase-merge").exists()
    assert not (git_dir / "rebase-apply").exists()
    assert repos.head() == before


def test_push_after_rebase_uses_lease(monkeypatch: pytest.MonkeyPatch, repos: Repos):
    _enable_push(monkeypatch)
    _git(repos.wt, "push", "-q", "-u", "origin", "issue-1")
    repos.advance_main()

    def fake(*a, **k):
        _commit(repos.wt, "repair.txt", "r\n", "repair")
        return 0, ""

    monkeypatch.setattr(repair, "run_guarded_output", fake)
    result = repair.run(_ctx(repos), _step())
    assert result.status == "done"
    assert repos.remote() == repos.head()


def test_push_refuses_unknown_remote_update(
    monkeypatch: pytest.MonkeyPatch, repos: Repos, tmp_path: Path
):
    _enable_push(monkeypatch)
    _git(repos.wt, "push", "-q", "-u", "origin", "issue-1")
    repos.advance_main()
    other = _clone(repos.origin, tmp_path / "other")
    _git(other, "checkout", "-q", "issue-1")
    _commit(other, "theirs.txt", "t\n", "theirs")
    _git(other, "push", "-q", "origin", "issue-1")
    theirs = _git(other, "rev-parse", "HEAD")
    # Reset the remote to the commit the step will see, then move it inside the fake.
    _git(other, "push", "-q", "-f", "origin", f"{_git(other, 'rev-parse', 'HEAD~1')}:refs/heads/issue-1")

    def fake(*a, **k):
        _commit(repos.wt, "repair.txt", "r\n", "repair")
        _git(other, "push", "-q", "-f", "origin", f"{theirs}:refs/heads/issue-1")
        return 0, ""

    monkeypatch.setattr(repair, "run_guarded_output", fake)
    result = repair.run(_ctx(repos), _step())
    assert result.status == "andon"
    assert result.andon.rule_id == "repair.push_failed"
    assert repos.remote() == theirs
