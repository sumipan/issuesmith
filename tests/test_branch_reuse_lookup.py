"""Tests for finding a reusable earlier branch and reading its recorded history.

Real git repositories under ``tmp_path``; commit order is fixed with explicit
committer dates passed only to the ``git commit`` subprocess.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from issuesmith.branch_reuse import (
    BASE_CONFIG_KEY,
    BASE_MOVED_CONFIG_KEY,
    base_moved_from,
    find_reusable_branch,
    is_base_recorded,
    previous_commits,
    record_base_moved,
)

ISSUE = 5
OLD = "feat/issue-5-a1a1"
NEW = "feat/issue-5-b2b2"
MERGED = "feat/issue-5-c3c3"
OTHER_BASE = "feat/issue-5-d4d4"
NOT_HEX = "feat/issue-5-zzzz"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def commit_file(repo: Path, name: str, when: int) -> str:
    (repo / name).write_text(f"{name}\n")
    git(repo, "add", name)
    stamp = f"{when} +0000"
    env = {**os.environ, "GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp}
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-m", f"add {name}"],
        cwd=repo, env=env, capture_output=True, check=True,
    )
    return git(repo, "rev-parse", "HEAD")


def branch_with_commit(repo: Path, name: str, name_file: str, when: int) -> str:
    git(repo, "switch", "-q", "-c", name, "origin/main")
    sha = commit_file(repo, name_file, when)
    git(repo, "switch", "-q", "main")
    return sha


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(
        ["git", "init", "--bare", "--ref-format=files", "-b", "main", str(origin)], check=True, capture_output=True
    )
    git(tmp_path, "clone", "--ref-format=files", str(origin), str(work))
    git(work, "config", "user.name", "tester")
    git(work, "config", "user.email", "tester@example.invalid")
    git(work, "checkout", "-b", "main")
    commit_file(work, "base.txt", 1_700_000_300)
    git(work, "push", "origin", "main")
    git(work, "fetch", "origin")
    return work


def test_find_reusable_branch_returns_the_newest_qualifying_branch(repo: Path):
    branch_with_commit(repo, OLD, "old.txt", 1_700_000_100)
    branch_with_commit(repo, NEW, "new.txt", 1_700_000_200)
    git(repo, "config", f"branch.{NEW}.{BASE_CONFIG_KEY}", "main")
    # Newest tip is the base commit itself: already contained in the base.
    git(repo, "branch", MERGED, "origin/main")
    branch_with_commit(repo, OTHER_BASE, "other.txt", 1_700_000_250)
    git(repo, "config", f"branch.{OTHER_BASE}.{BASE_CONFIG_KEY}", "release")
    branch_with_commit(repo, NOT_HEX, "nothex.txt", 1_700_000_280)

    assert find_reusable_branch(repo, ISSUE, "main") == NEW


def test_find_reusable_branch_falls_back_to_older_branch_when_newer_is_unusable(repo: Path):
    branch_with_commit(repo, OLD, "old.txt", 1_700_000_100)
    branch_with_commit(repo, OTHER_BASE, "other.txt", 1_700_000_250)
    git(repo, "config", f"branch.{OTHER_BASE}.{BASE_CONFIG_KEY}", "release")

    assert find_reusable_branch(repo, ISSUE, "main") == OLD


def test_find_reusable_branch_returns_none_when_nothing_qualifies(repo: Path):
    git(repo, "branch", MERGED, "origin/main")
    branch_with_commit(repo, "feat/issue-6-e5e5", "six.txt", 1_700_000_100)

    assert find_reusable_branch(repo, ISSUE, "main") is None
    assert find_reusable_branch(repo, ISSUE, "no-such-base") is None


def test_find_reusable_branch_returns_none_outside_a_git_repository(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()

    assert find_reusable_branch(plain, ISSUE, "main") is None
    assert find_reusable_branch(tmp_path / "absent", ISSUE, "main") is None


def test_base_moved_from_returns_recorded_sha_or_none(repo: Path):
    assert base_moved_from(repo, OLD) is None

    git(repo, "config", f"branch.{OLD}.{BASE_MOVED_CONFIG_KEY}", "abc1234")

    assert base_moved_from(repo, OLD) == "abc1234"
    assert base_moved_from(repo, NEW) is None


def test_previous_commits_lists_branch_commits_newest_first(repo: Path):
    git(repo, "switch", "-q", "-c", OLD, "origin/main")
    first = commit_file(repo, "one.txt", 1_700_000_100)
    second = commit_file(repo, "two.txt", 1_700_000_200)
    git(repo, "switch", "-q", "main")
    short = [git(repo, "rev-parse", "--short", sha) for sha in (second, first)]

    assert previous_commits(repo, OLD, "main") == [
        f"{short[0]} add two.txt",
        f"{short[1]} add one.txt",
    ]


def test_is_base_recorded_reflects_the_branch_config(repo: Path, tmp_path: Path):
    assert is_base_recorded(repo, OLD) is False

    git(repo, "config", f"branch.{OLD}.{BASE_CONFIG_KEY}", "main")

    assert is_base_recorded(repo, OLD) is True
    assert is_base_recorded(tmp_path / "absent", OLD) is False


def test_record_base_moved_round_trips_and_tolerates_a_non_repository(
    repo: Path, tmp_path: Path
):
    record_base_moved(repo, OLD, "abc1234")
    assert base_moved_from(repo, OLD) == "abc1234"

    plain = tmp_path / "plain"
    plain.mkdir()
    record_base_moved(plain, OLD, "abc1234")
    assert base_moved_from(plain, OLD) is None
