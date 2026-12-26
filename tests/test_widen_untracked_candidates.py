"""Untracked and ignored files are not widen candidates."""
from __future__ import annotations

import os
import subprocess

import pytest

from issuesmith import env
from issuesmith.config import reset_config_cache
from issuesmith.gate_registry import Violation
from issuesmith.gates.worktree import untracked_or_ignored
from issuesmith.ops.dispatch import _build_andon_options


@pytest.fixture(autouse=True)
def _config(monkeypatch, pytestconfig, tmp_path_factory):
    for name in list(os.environ):
        if name.startswith("ISSUESMITH_"):
            monkeypatch.delenv(name, raising=False)
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    cfg = tmp_path_factory.mktemp("cfg") / "issuesmith.yaml"
    cfg.write_text(bundled.read_text())
    monkeypatch.setenv(env.CONFIG, str(cfg))
    reset_config_cache()
    yield
    reset_config_cache()


def _repo(path):
    def git(*a):
        subprocess.run(["git", *a], cwd=path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (path / "tracked.py").write_text("x = 1\n")
    (path / ".gitignore").write_text("*.log\n")
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    (path / ".coverage").write_text("d")
    (path / "a.log").write_text("d")


def test_untracked_or_ignored(tmp_path):
    _repo(tmp_path)
    got = untracked_or_ignored(
        tmp_path, [".coverage", "a.log", "missing.log", "tracked.py", "missing.py"]
    )
    assert got == {".coverage", "a.log", "missing.log"}
    assert untracked_or_ignored(tmp_path, []) == set()


def test_not_a_git_repo_returns_empty(tmp_path):
    (tmp_path / "f").write_text("x")
    assert untracked_or_ignored(tmp_path, ["f"]) == set()


def _v(loc):
    return Violation(rule_id="pr_scope.out_of_allow", message="m", location=loc,
                     severity="blocking", auto_fixable=False, fix_hint="")


def test_andon_options_filter_untracked(tmp_path):
    _repo(tmp_path)
    blocking = [_v(".coverage"), _v("tracked.py")]
    opts = _build_andon_options(blocking, "verify", worktree_path=str(tmp_path))
    assert "widen:tracked.py" in opts
    only = _build_andon_options([_v(".coverage")], "verify", worktree_path=str(tmp_path))
    assert not any(o.startswith("widen:") for o in only)
    plain = _build_andon_options(blocking, "verify")
    assert "widen:.coverage,tracked.py" in plain
