"""Tests for ``gates.worktree.undo_wip_commits`` with a real git repository."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest

from issuesmith import engine
from issuesmith.gates import worktree as wt_gate
from issuesmith.gates.worktree import WIP_TRAILER, undo_wip_commits

BASE = "origin/main"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


@pytest.fixture
def repo(tmp_path, tmp_config, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.name", "tester")
    _git(work, "config", "user.email", "tester@example.invalid")
    _git(work, "config", "commit.gpgsign", "false")
    _git(work, "checkout", "-q", "-B", "main")
    (work / "keep.txt").write_text("keep\n")
    (work / "change.txt").write_text("old\n")
    (work / "gone.txt").write_text("gone\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "base")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", "issue")
    return work


def _wip(work: Path, name: str, text: str = "x\n") -> None:
    (work / name).write_text(text)
    engine._try_wip_commit(work, "test")


def _normal(work: Path, name: str) -> None:
    (work / name).write_text("n\n")
    _git(work, "add", name)
    _git(work, "commit", "-q", "-m", f"add {name}")


def test_undoes_two_wip_commits(repo):
    _wip(repo, "a.txt")
    _wip(repo, "b.txt")
    assert undo_wip_commits(repo, BASE) == 2
    assert _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "origin/main")
    assert (repo / "a.txt").exists() and (repo / "b.txt").exists()


def test_wip_below_normal_commit_is_untouched(repo):
    _wip(repo, "a.txt")
    _normal(repo, "n.txt")
    head = _git(repo, "rev-parse", "HEAD")
    assert undo_wip_commits(repo, BASE) == 0
    assert _git(repo, "rev-parse", "HEAD") == head


def test_added_changed_deleted_files_and_prior_changes_survive(repo):
    (repo / "added.txt").write_text("added\n")
    (repo / "change.txt").write_text("new\n")
    (repo / "gone.txt").unlink()
    engine._try_wip_commit(repo, "test")
    (repo / "keep.txt").write_text("dirty\n")
    assert undo_wip_commits(repo, BASE) == 1
    assert (repo / "added.txt").read_text() == "added\n"
    assert (repo / "change.txt").read_text() == "new\n"
    assert not (repo / "gone.txt").exists()
    assert (repo / "keep.txt").read_text() == "dirty\n"
    status = [line.strip() for line in _git(repo, "status", "--porcelain").splitlines()]
    assert "?? added.txt" in status
    assert "M change.txt" in status
    assert "D gone.txt" in status


def test_wip_reachable_from_base_is_left_alone(repo):
    _git(repo, "checkout", "-q", "main")
    _wip(repo, "a.txt")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "fetch", "-q", "origin")
    head = _git(repo, "rev-parse", "HEAD")
    assert undo_wip_commits(repo, BASE) == 0
    assert _git(repo, "rev-parse", "HEAD") == head


def test_reset_failure_warns_and_keeps_head(repo, monkeypatch, caplog):
    _wip(repo, "a.txt")
    head = _git(repo, "rev-parse", "HEAD")
    real = subprocess.run

    def fake(cmd, *args, **kwargs):
        if "reset" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt_gate.subprocess, "run", fake)
    with caplog.at_level(logging.WARNING, logger=wt_gate.logger.name):
        assert undo_wip_commits(repo, BASE) == 0
    assert "skipped" in caplog.text and "boom" in caplog.text
    assert _git(repo, "rev-parse", "HEAD") == head


def test_trailer_written_by_engine(repo):
    _wip(repo, "a.txt")
    assert WIP_TRAILER in _git(repo, "log", "-1", "--format=%B").splitlines()
