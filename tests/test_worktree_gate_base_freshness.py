"""Tests for BaseFreshnessGate, changed_files, ExternalLeakGate and external_target_state."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from issuesmith.gates.base import ContractInput
from issuesmith.gates.worktree import (
    BaseFreshnessGate,
    ExternalLeakGate,
    changed_files,
    external_target_state,
    is_external_target,
)
from issuesmith.repair import AutoFixIncomplete

TEMP_SUBJECT = "issuesmith base_freshness: uncommitted changes"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _commit(repo: Path, name: str, content: str, msg: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", msg)


def _clone(origin: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    _git(dest, "config", "user.email", "t@example.com")
    _git(dest, "config", "user.name", "t")
    _git(dest, "config", "commit.gpgsign", "false")
    return dest


class Repos:
    """Bare origin, a seed clone that pushes to it, and a worktree clone on a work branch."""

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
        _commit(self.seed, "tracked.txt", "tracked\n", "tracked")
        _git(self.seed, "push", "-q", "origin", "main")
        self.wt = _clone(self.origin, tmp_path / "wt")
        _git(self.wt, "checkout", "-q", "-b", "work")

    def advance_main(self, name: str = "fix.txt", content: str = "fix\n") -> None:
        _commit(self.seed, name, content, "main fix")
        _git(self.seed, "push", "-q", "origin", "main")

    def head(self) -> str:
        return _git(self.wt, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    return Repos(tmp_path)


def _rules(violations) -> list[str]:
    return [v.rule_id for v in violations]


def test_up_to_date_branch_has_no_violation(repos: Repos) -> None:
    _commit(repos.wt, "own.txt", "own\n", "own")
    assert BaseFreshnessGate(repos.wt, "main").check("", []) == []


def test_branch_behind_base_is_auto_fixable(repos: Repos) -> None:
    repos.advance_main()
    violations = BaseFreshnessGate(repos.wt, "main").check("", [])
    assert _rules(violations) == ["base_freshness.behind_base"]
    assert violations[0].auto_fixable is True


def test_merge_commit_of_base_is_reported(repos: Repos) -> None:
    _commit(repos.wt, "own.txt", "own\n", "own")
    repos.advance_main()
    _git(repos.wt, "fetch", "-q", "origin")
    _git(repos.wt, "merge", "--no-ff", "-q", "-m", "merge main", "origin/main")
    violations = BaseFreshnessGate(repos.wt, "main").check("", [])
    assert _rules(violations) == ["base_freshness.merge_commit"]
    assert violations[0].auto_fixable is True


def test_fetch_failure_is_reported(repos: Repos, tmp_path: Path) -> None:
    _git(repos.wt, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    violations = BaseFreshnessGate(repos.wt, "main").check("", [])
    assert _rules(violations) == ["base_freshness.fetch_failed"]
    assert violations[0].auto_fixable is False


def test_fix_rebases_and_keeps_uncommitted_edit(repos: Repos) -> None:
    _commit(repos.wt, "own.txt", "own\n", "own")
    repos.advance_main()
    (repos.wt / "tracked.txt").write_text("edited\n")
    gate = BaseFreshnessGate(repos.wt, "main")
    assert _rules(gate.check("", [])) == ["base_freshness.behind_base"]

    gate.fix(ContractInput(body=""))

    assert gate.check("", []) == []
    assert (repos.wt / "tracked.txt").read_text() == "edited\n"
    assert _git(repos.wt, "diff", "--name-only", "HEAD") == "tracked.txt"
    assert _git(repos.wt, "log", "-1", "--format=%s") != TEMP_SUBJECT
    assert (repos.wt / "fix.txt").exists()


def test_fix_removes_merge_commit(repos: Repos) -> None:
    _commit(repos.wt, "own.txt", "own\n", "own")
    repos.advance_main()
    _git(repos.wt, "fetch", "-q", "origin")
    _git(repos.wt, "merge", "--no-ff", "-q", "-m", "merge main", "origin/main")
    gate = BaseFreshnessGate(repos.wt, "main")
    gate.fix(ContractInput(body=""))
    assert gate.check("", []) == []


def test_rebase_conflict_restores_state(repos: Repos) -> None:
    _commit(repos.wt, "shared.txt", "branch\n", "branch change")
    repos.advance_main("shared.txt", "main\n")
    (repos.wt / "tracked.txt").write_text("edited\n")
    before = repos.head()
    gate = BaseFreshnessGate(repos.wt, "main")
    assert _rules(gate.check("", [])) == ["base_freshness.behind_base"]

    with pytest.raises(AutoFixIncomplete) as excinfo:
        gate.fix(ContractInput(body=""))

    remaining = excinfo.value.remaining
    assert _rules(remaining) == ["base_freshness.rebase_conflict"]
    assert "shared.txt" in remaining[0].message
    assert repos.head() == before
    for name in ("rebase-merge", "rebase-apply"):
        assert not (repos.wt / ".git" / name).exists()
    assert (repos.wt / "tracked.txt").read_text() == "edited\n"
    assert _rules(gate.check("", [])) == ["base_freshness.behind_base"]


def test_changed_files_lists_committed_edited_and_untracked(repos: Repos) -> None:
    _commit(repos.wt, "own.txt", "own\n", "own")
    (repos.wt / "tracked.txt").write_text("edited\n")
    (repos.wt / "new" / "deep").mkdir(parents=True)
    (repos.wt / "new" / "deep" / "u.txt").write_text("u\n")
    for excluded in ("jobs/a.txt", "logs/b.txt", ".pipeline-state/c.txt"):
        (repos.wt / excluded).parent.mkdir(parents=True, exist_ok=True)
        (repos.wt / excluded).write_text("x\n")
    (repos.wt / "shared.txt").unlink()

    assert changed_files(repos.wt, "main") == ["new/deep/u.txt", "own.txt", "tracked.txt"]


def test_changed_files_is_empty_for_clean_branch(repos: Repos) -> None:
    assert changed_files(repos.wt, "main") == []


def _token() -> str:
    return "ghp_" + "A" * 36


def test_secret_in_changed_file_is_reported(repos: Repos) -> None:
    _commit(repos.wt, "leak.txt", f"key = {_token()}\n", "leak")
    (repos.wt / "clean.txt").write_text("nothing\n")
    violations = ExternalLeakGate(repos.wt, [], "main").check("", [])
    assert _rules(violations) == ["external_leak.secret_pattern"]
    assert violations[0].location == "leak.txt"


def test_secret_in_uncommitted_file_is_reported(repos: Repos) -> None:
    (repos.wt / "tracked.txt").write_text("AKIA" + "B" * 16 + "\n")
    violations = ExternalLeakGate(repos.wt, [], "main").check("", [])
    assert [v.location for v in violations] == ["tracked.txt"]


def test_secret_in_unchanged_file_is_ignored(repos: Repos) -> None:
    _commit(repos.seed, "old.txt", f"{_token()}\n", "old secret")
    _git(repos.seed, "push", "-q", "origin", "main")
    _git(repos.wt, "pull", "-q", "origin", "main")
    _commit(repos.wt, "own.txt", "own\n", "own")
    assert ExternalLeakGate(repos.wt, [], "main").check("", []) == []


def test_external_leak_fix_returns_input_unchanged(repos: Repos) -> None:
    inp = ContractInput(body="b")
    assert ExternalLeakGate(repos.wt, [], "main").fix(inp) is inp


@pytest.mark.usefixtures("tmp_config")
def test_external_target_state() -> None:
    def body(repo: str) -> str:
        return f"```yaml\ntarget_repo: {repo}\n```\n\ntext\n"

    assert external_target_state(body("example/reference-host")) == "host"
    assert external_target_state(body("other/repo")) == "external"
    assert external_target_state("") == "unknown"
    assert external_target_state("   \n") == "unknown"
    assert external_target_state("```yaml\nfoo: bar\n```\n") == "unknown"
    assert is_external_target(body("other/repo")) is True
    assert is_external_target(body("example/reference-host")) is False
    assert is_external_target("") is False


_SECRET_FORMATS = {
    "slack_xox": lambda: "xoxb-" + "1" * 12,
    "slack_xapp": lambda: "xapp-" + "1" * 12,
    "ghp": lambda: "ghp_" + "A" * 36,
    "github_token_o": lambda: "gho_" + "A" * 36,
    "github_token_s": lambda: "ghs_" + "A" * 36,
    "github_pat": lambda: "github_pat_" + "A" * 30,
    "google": lambda: "AIza" + "B" * 35,
    "private_key": lambda: "-----BEGIN " + "RSA PRIVATE KEY-----",
    "anthropic": lambda: "sk-ant-" + "a" * 30,
    "openai_project": lambda: "sk-proj-" + "a" * 30,
    "openai": lambda: "key = sk-" + "a" * 48,
    "aws": lambda: "AKIA" + "B" * 16,
    "x_access_token": lambda: "https://x-access-token:" + "a" * 30 + "@github.com",
}


@pytest.mark.parametrize("name", sorted(_SECRET_FORMATS))
def test_each_secret_format_is_reported(repos: Repos, name: str) -> None:
    _commit(repos.wt, "leak.txt", _SECRET_FORMATS[name]() + "\n", "leak")
    violations = ExternalLeakGate(repos.wt, [], "main").check("", [])
    assert _rules(violations) == ["external_leak.secret_pattern"]


def test_placeholder_urls_and_own_source_are_not_secrets(repos: Repos) -> None:
    import issuesmith.gates.worktree as module

    text = (
        "https://x-access-token:{token}@github.com\n"
        "x-access-token:$TOKEN@\n"
        "x-access-token:${GH_TOKEN}@\n"
    )
    _commit(repos.wt, "urls.txt", text, "urls")
    _commit(repos.wt, "src_copy.py", Path(module.__file__).read_text(), "src")
    assert ExternalLeakGate(repos.wt, [], "main").check("", []) == []


def test_changed_files_raises_when_base_is_unreadable(repos: Repos) -> None:
    from issuesmith.gates import GateBuildError

    with pytest.raises(GateBuildError, match="origin/no-such-branch"):
        changed_files(repos.wt, "no-such-branch")


def test_external_leak_raises_when_base_is_unreadable(repos: Repos) -> None:
    from issuesmith.gates import GateBuildError

    _commit(repos.wt, "leak.txt", _token() + "\n", "leak")
    with pytest.raises(GateBuildError, match="origin/no-such-branch"):
        ExternalLeakGate(repos.wt, [], "no-such-branch").check("", [])


def test_base_freshness_raises_with_unborn_head(tmp_path: Path) -> None:
    from issuesmith.gates import GateBuildError

    origin = Repos(tmp_path).origin
    wt = tmp_path / "unborn"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "work")
    _git(wt, "remote", "add", "origin", str(origin))
    with pytest.raises(GateBuildError, match="origin/main"):
        BaseFreshnessGate(wt, "main").check("", [])
