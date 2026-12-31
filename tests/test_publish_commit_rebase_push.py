"""Behaviour tests for ``issuesmith.ops.publish`` against real git repositories.

Each test builds a bare ``origin``, a worktree clone, its own config and a local
forge under ``tmp_path``. Not covered: exhausted fetch retries (``FETCH_FAILED``)
and retried pushes (``PUSH_FAILED``). The waits between those retries are module
constants that no argument or config can change, and no test sleeps.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from ghdag.forge import get_forge

from issuesmith.ops import publish as pub

REPO = "owner/repo"
BRANCH = "feat/work"
BASE = "main"


def git(path: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _clone(origin: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    git(dest, "config", "user.name", "Tester")
    git(dest, "config", "user.email", "tester@example.com")
    return dest


def _commit(repo: Path, name: str, text: str, message: str) -> None:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    git(repo, "add", "--", name)
    git(repo, "commit", "-q", "-m", message)


def _runtime_path() -> str:
    return pub.RUNTIME_DIR_EXCLUDES[0].replace("**", "note.txt")


@pytest.fixture
def world(tmp_path, monkeypatch, tmp_config, local_forge_root):
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(var, raising=False)
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", BASE, str(origin)], check=True, capture_output=True
    )
    seed = _clone(origin, tmp_path / "seed")
    git(seed, "checkout", "-q", "-b", BASE)
    _commit(seed, "README.md", "readme\n", "seed")
    (seed / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n')
    (seed / "CHANGELOG.md").write_text("# Changelog\n\n## Unreleased\n")
    (seed / "other.txt").write_text("other\n")
    (seed / _runtime_path()).parent.mkdir(parents=True, exist_ok=True)
    (seed / _runtime_path()).write_text("runtime\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "files")
    git(seed, "push", "-q", "origin", BASE)
    wt = _clone(origin, tmp_path / "wt")
    git(wt, "checkout", "-q", "-b", BRANCH)
    return SimpleNamespace(origin=origin, seed=seed, wt=wt)


def move_base(world, name: str = "base.txt", text: str = "base\n") -> str:
    _commit(world.seed, name, text, f"base {name}")
    git(world.seed, "push", "-q", "origin", BASE)
    return git(world.seed, "rev-parse", "HEAD")


def run_publish(world, **kw):
    args = dict(
        issue_number=7, branch=BRANCH, base_branch=BASE, worktree=world.wt,
        repo=REPO, issue_repo=REPO,
    )
    args.update(kw)
    return pub.publish(**args)


def remote_sha(world, branch: str = BRANCH) -> str:
    return git(world.origin, "rev-parse", f"refs/heads/{branch}")


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant]
    ).returncode == 0


def test_allow_paths_commits_only_matching_files(world, capsys):
    (world.wt / "feature.txt").write_text("new\n")
    (world.wt / "other.txt").write_text("changed\n")
    result = run_publish(world, allow_paths=["feature.txt"])
    assert result.status == "OK"
    err = capsys.readouterr().err
    assert "excluded from commit:" in err and "other.txt" in err
    changed = git(world.wt, "diff", "--name-only", f"origin/{BASE}..HEAD").splitlines()
    assert changed == ["feature.txt"]
    assert git(world.wt, "status", "--porcelain") == "M other.txt"


def test_no_allow_paths_commits_everything(world):
    (world.wt / "feature.txt").write_text("new\n")
    (world.wt / "other.txt").write_text("changed\n")
    assert run_publish(world).status == "OK"
    changed = git(world.wt, "diff", "--name-only", f"origin/{BASE}..HEAD").splitlines()
    assert sorted(changed) == ["feature.txt", "other.txt"]


def test_allow_paths_excludes_runtime_dir_files(world, capsys):
    (world.wt / "feature.txt").write_text("new\n")
    (world.wt / _runtime_path()).parent.mkdir(exist_ok=True)
    (world.wt / _runtime_path()).write_text("changed\n")
    result = run_publish(world, allow_paths=["feature.txt", pub.RUNTIME_DIR_EXCLUDES[0]])
    assert result.status == "OK"
    changed = git(world.wt, "diff", "--name-only", f"origin/{BASE}..HEAD").splitlines()
    assert _runtime_path() in changed
    (world.wt / _runtime_path()).write_text("again\n")
    (world.wt / "feature.txt").write_text("newer\n")
    run_publish(world, allow_paths=["feature.txt", pub.RUNTIME_DIR_EXCLUDES[0].replace("**", "*")])
    assert _runtime_path() in capsys.readouterr().err


def test_no_diff_makes_no_commit(world):
    head = git(world.wt, "rev-parse", "HEAD")
    result = run_publish(world, allow_paths=["feature.txt"])
    assert (result.status, result.exit_code) == ("NO_DIFF", 1)
    assert git(world.wt, "rev-parse", "HEAD") == head


def test_publish_rebases_onto_moved_base_before_push(world):
    (world.wt / "feature.txt").write_text("new\n")
    base_sha = move_base(world)
    result = run_publish(world, allow_paths=["feature.txt"])
    assert result.status == "OK"
    assert is_ancestor(world.origin, base_sha, f"refs/heads/{BRANCH}")
    assert remote_sha(world) == git(world.wt, "rev-parse", "HEAD")


def test_changelog_only_conflict_keeps_both_sides(world):
    _commit(world.wt, "CHANGELOG.md", "# Changelog\n\n## Unreleased\n- branch entry\n", "branch")
    _commit(world.seed, "CHANGELOG.md", "# Changelog\n\n## Unreleased\n- base entry\n", "base")
    git(world.seed, "push", "-q", "origin", BASE)
    result = run_publish(world)
    assert result.status == "OK"
    text = (world.wt / "CHANGELOG.md").read_text()
    assert "- branch entry" in text and "- base entry" in text
    assert not any(line.startswith(("<<<<<<<", "=======", ">>>>>>>")) for line in text.splitlines())
    assert not Path(git(world.wt, "rev-parse", "--git-path", "rebase-merge")).exists()


def test_other_conflict_aborts_rebase_and_names_file(world):
    _commit(world.wt, "other.txt", "branch\n", "branch")
    head = git(world.wt, "rev-parse", "HEAD")
    _commit(world.seed, "other.txt", "base\n", "base")
    git(world.seed, "push", "-q", "origin", BASE)
    result = run_publish(world)
    assert result.status == "REBASE_CONFLICT"
    assert "other.txt" in result.stderr
    assert git(world.wt, "rev-parse", "HEAD") == head
    assert not Path(git(world.wt, "rev-parse", "--git-path", "rebase-merge")).exists()
    assert git(world.wt, "status", "--porcelain") == ""


def test_changelog_plus_other_conflict_is_reported(world):
    _commit(world.wt, "CHANGELOG.md", "# Changelog\n- b\n", "branch")
    _commit(world.wt, "other.txt", "branch\n", "branch two")
    _commit(world.seed, "CHANGELOG.md", "# Changelog\n- a\n", "base")
    _commit(world.seed, "other.txt", "base\n", "base two")
    git(world.seed, "push", "-q", "origin", BASE)
    result = run_publish(world)
    assert result.status == "REBASE_CONFLICT"
    assert "other.txt" in result.stderr
    assert "Conflicting commits on origin/main" in result.stderr


def test_dirty_allowed_file_blocks_rebase(world):
    move_base(world)
    (world.wt / "feature.txt").write_text("x\n")
    git(world.wt, "add", "feature.txt")
    result = pub.ensure_rebased(world.wt, BASE, ["feature.txt"])
    assert result is not None and result.status == "DIRTY_WORKTREE"
    assert "feature.txt" in result.stderr


def test_runtime_dir_dirt_does_not_stop_rebase_tracked(world):
    _commit(world.wt, "feature.txt", "new\n", "branch")
    base_sha = move_base(world)
    (world.wt / _runtime_path()).write_text("dirty\n")
    assert pub.ensure_rebased(world.wt, BASE, ["feature.txt"]) is None
    assert is_ancestor(world.wt, base_sha, "HEAD")
    assert (world.wt / _runtime_path()).read_text() == "runtime\n"


def test_runtime_dir_dirt_does_not_stop_rebase_untracked(world):
    _commit(world.wt, "feature.txt", "new\n", "branch")
    base_sha = move_base(world)
    stray = world.wt / pub.RUNTIME_DIR_EXCLUDES[0].replace("**", "stray.txt")
    stray.write_text("stray\n")
    assert pub.ensure_rebased(world.wt, BASE, ["feature.txt"]) is None
    assert is_ancestor(world.wt, base_sha, "HEAD")
    assert not stray.exists()


def test_push_with_stale_expected_sha_is_diverged(world):
    _commit(world.wt, "feature.txt", "one\n", "one")
    assert pub.push_branch(world.wt, BRANCH) is None
    old = remote_sha(world)
    other = _clone(world.origin, world.seed.parent / "other")
    git(other, "checkout", "-q", BRANCH)
    _commit(other, "extra.txt", "x\n", "remote move")
    git(other, "push", "-q", "origin", BRANCH)
    moved = remote_sha(world)
    _commit(world.wt, "feature.txt", "two\n", "two")
    result = pub.push_branch(world.wt, BRANCH, expected_remote_sha=old)
    assert result is not None and result.status == "PUSH_DIVERGED"
    assert remote_sha(world) == moved


def test_push_with_current_expected_sha_succeeds(world):
    _commit(world.wt, "feature.txt", "one\n", "one")
    assert pub.push_branch(world.wt, BRANCH) is None
    current = remote_sha(world)
    _commit(world.wt, "feature.txt", "two\n", "two")
    assert pub.push_branch(world.wt, BRANCH, expected_remote_sha=current) is None
    assert remote_sha(world) == git(world.wt, "rev-parse", "HEAD")


def test_push_new_branch_with_empty_expected_sha(world):
    _commit(world.wt, "feature.txt", "one\n", "one")
    assert pub.push_branch(world.wt, BRANCH, expected_remote_sha="") is None
    assert remote_sha(world) == git(world.wt, "rev-parse", "HEAD")


def test_push_after_rebase_uses_lease(world, capsys):
    _commit(world.wt, "feature.txt", "one\n", "one")
    assert pub.push_branch(world.wt, BRANCH) is None
    pushed = remote_sha(world)
    move_base(world)
    assert pub.ensure_rebased(world.wt, BASE, ["feature.txt"]) is None
    head = git(world.wt, "rev-parse", "HEAD")
    assert head != pushed
    assert pub.push_branch(world.wt, BRANCH) is None
    assert remote_sha(world) == head
    assert "rev-list ahead=" in capsys.readouterr().out


def test_version_line_change_fails_gate_and_is_not_pushed(world):
    (world.wt / "pyproject.toml").write_text('[project]\nversion = "9.9.9"\n')
    result = run_publish(world)
    assert result.status == "DIFF_GATE_FAILED"
    assert "version" in result.stderr
    assert subprocess.run(
        ["git", "-C", str(world.origin), "rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}"]
    ).returncode != 0


def test_publish_opens_pull_request_and_second_run_reuses_it(world):
    (world.wt / "feature.txt").write_text("new\n")
    first = run_publish(world)
    assert first.status == "OK" and first.exit_code == 0 and first.pr_url
    second = run_publish(world)
    assert second.status == "OK"
    assert second.pr_url == first.pr_url
    prs = get_forge(repo=REPO).pr_list(head=BRANCH, state="open", limit=10)
    assert len(prs) == 1


def test_cli_main_prints_url_and_status(world, capsys):
    (world.wt / "feature.txt").write_text("new\n")
    argv = [
        "--issue", "7", "--branch", BRANCH, "--base", BASE, "--worktree", str(world.wt),
        "--repo", REPO, "--issue-repo", REPO, "--allow-paths", "- feature.txt",
    ]
    assert pub.main(argv) == 0
    out = capsys.readouterr().out
    url = get_forge(repo=REPO).pr_list(head=BRANCH, state="open", limit=1)[0]["url"]
    assert f"PR_URL: {url}" in out
    assert "PUBLISH_STATUS: OK" in out


def test_cli_main_failure_returns_one(world, capsys):
    argv = [
        "--issue", "7", "--branch", BRANCH, "--base", BASE, "--worktree", str(world.wt),
        "--repo", REPO, "--issue-repo", REPO,
    ]
    assert pub.main(argv) == 1
    captured = capsys.readouterr()
    assert "PUBLISH_STATUS: NO_DIFF" in captured.out
    assert "PR_URL" not in captured.out


def test_cli_main_reports_git_command_failure(tmp_path, capsys, tmp_config, monkeypatch, local_forge_root):
    missing = tmp_path / "not-a-repo"
    missing.mkdir()
    argv = [
        "--issue", "7", "--branch", BRANCH, "--base", BASE, "--worktree", str(missing),
        "--repo", REPO, "--issue-repo", REPO,
    ]
    assert pub.main(argv) == 1
    assert "command failed with exit" in capsys.readouterr().err


def test_build_pr_metadata_cross_repo_references_issue_repo(tmp_config):
    title, body = pub.build_pr_metadata(5, "a/code", "b/issues")
    assert "b/issues#5" in body and "Closes" not in body
    same_title, same_body = pub.build_pr_metadata(5, "a/code", "a/code")
    assert same_body.endswith("Refs #5") and same_title != title


def test_parse_allow_paths_handles_list_and_placeholder():
    assert pub.parse_publish_allow_paths("- a.txt\n- b/*.py\n") == ["a.txt", "b/*.py"]
    assert pub.parse_publish_allow_paths(None) is None
    assert pub.parse_publish_allow_paths("") is None


def test_ensure_rebased_never_succeeds_without_base_ancestor(world):
    _commit(world.wt, "feature.txt", "new\n", "branch")
    base_sha = move_base(world)
    (world.wt / "other.txt").write_text("dirty\n")
    result = pub.ensure_rebased(world.wt, BASE, ["feature.txt"])
    assert result is not None or is_ancestor(world.wt, base_sha, "HEAD")


def test_dirty_file_outside_allow_paths_blocks_rebase(world):
    _commit(world.wt, "feature.txt", "new\n", "branch")
    _commit(world.wt, "other.txt", "tracked\n", "other")
    move_base(world)
    (world.wt / "other.txt").write_text("dirty\n")
    result = pub.ensure_rebased(world.wt, BASE, ["feature.txt"])
    assert result is not None
    assert result.status == "DIRTY_WORKTREE"
    assert "other.txt" in result.stderr
    assert (world.wt / "other.txt").read_text() == "dirty\n"
    git_dir = world.wt / git(world.wt, "rev-parse", "--git-dir")
    assert not (git_dir / "rebase-merge").exists()
    assert not (git_dir / "rebase-apply").exists()
