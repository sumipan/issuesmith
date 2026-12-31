"""Readers of git path output return literal non-ASCII names (real repositories)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from issuesmith.ac_contract import grep_matches
from issuesmith.config import get_config
from issuesmith.gate_rules import scope_coupling
from issuesmith.gate_rules.scope_coupling import ScopeCouplingRules
from issuesmith.gates.worktree import changed_files
from issuesmith.ops import publish as pub
from issuesmith.ops import version_bump

JP = "\u65e5\u672c.md"
JP_PY = "\u65e5.py"
RULE = "scope_coupling.deletion_reference_uncovered"


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(var, raising=False)


def _init(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    git(path, "config", "user.name", "T")
    git(path, "config", "user.email", "t@example.com")
    return path


def _commit_all(path: Path, msg: str = "c") -> None:
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", msg)


def _origin_and_clone(tmp_path: Path) -> Path:
    seed = _init(tmp_path / "seed")
    (seed / "README.md").write_text("r\n")
    _commit_all(seed)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "clone", "-q", str(origin), str(wt)], check=True)
    git(wt, "config", "user.name", "T")
    git(wt, "config", "user.email", "t@example.com")
    git(wt, "checkout", "-q", "-b", "feat/x")
    return wt


# --- scope_coupling ---------------------------------------------------------------


def _scope_body(allow: list[str], out_of_scope: str = "") -> str:
    cfg = get_config()
    cols = cfg.language.change_table_columns
    meta = yaml.safe_dump({"target_repo": "example/repo", "allow_paths": allow})
    table = "\n".join(
        [
            "| " + " | ".join(cols) + " |",
            "|" + "---|" * len(cols),
            "| example/repo | src/pkg/old_mod.py | delete | d |",
        ]
    )
    parts = [f"```yaml\n{meta}```\n", f"## {cfg.sections['changed_files']}\n\n{table}\n"]
    if out_of_scope:
        parts.append(f"## {cfg.language.out_of_scope_heading}\n\n- {out_of_scope}\n")
    return "\n".join(parts)


@pytest.fixture
def scope_repo(tmp_path, monkeypatch, tmp_config):
    repo = _init(tmp_path / "scope")
    (repo / "src/pkg").mkdir(parents=True)
    (repo / "src/pkg/old_mod.py").write_text("x = 1\n")
    (repo / "tests").mkdir()
    (repo / f"tests/{JP}").write_text("see src/pkg/old_mod.py\n", encoding="utf-8")
    _commit_all(repo)
    monkeypatch.setattr(scope_coupling, "resolve_scope_root", lambda *_a, **_k: repo)
    return repo


def _ids(body: str) -> list:
    return [v for v in ScopeCouplingRules().check(body, []) if v.rule_id == RULE]


def test_scope_coupling_referrer_in_allow_paths_is_covered(scope_repo):
    assert _ids(_scope_body(["src/pkg/old_mod.py", f"tests/{JP}"])) == []


def test_scope_coupling_uncovered_message_has_literal_name(scope_repo):
    found = _ids(_scope_body(["src/pkg/old_mod.py"]))
    assert len(found) == 1
    assert f"tests/{JP}" in found[0].message
    assert "\\346" not in found[0].message


def test_scope_coupling_out_of_scope_section_covers_referrer(scope_repo):
    assert _ids(_scope_body(["src/pkg/old_mod.py"], out_of_scope=f"tests/{JP}")) == []


# --- changed_files ------------------------------------------------------------------


def test_changed_files_returns_committed_and_untracked_literal_names(tmp_path):
    wt = _origin_and_clone(tmp_path)
    (wt / f"docs/{JP}").parent.mkdir()
    (wt / f"docs/{JP}").write_text("c\n", encoding="utf-8")
    _commit_all(wt)
    (wt / f"docs/u{JP}").write_text("u\n", encoding="utf-8")
    assert changed_files(wt, "main") == sorted([f"docs/{JP}", f"docs/u{JP}"])


# --- publish ------------------------------------------------------------------------


def test_publish_commit_includes_dirty_non_ascii_allowed_file(tmp_path):
    wt = _origin_and_clone(tmp_path)
    (wt / JP).write_text("n\n", encoding="utf-8")
    pub._commit_if_needed(wt, 7, allow_paths=[JP])
    names = git(wt, "diff", "--name-only", "-z", "origin/main..HEAD").split("\0")
    assert JP in names


# --- ac_contract ----------------------------------------------------------------------


def test_grep_matches_literal_names_working_tree_and_ref(tmp_path):
    repo = _init(tmp_path / "ac")
    (repo / "docs").mkdir()
    (repo / f"docs/{JP}").write_text("needle\n", encoding="utf-8")
    _commit_all(repo)
    entry = {"pattern": "needle", "paths": ["docs"]}
    assert grep_matches(repo, entry) == [f"docs/{JP}"]
    assert grep_matches(repo, entry, ref="HEAD") == [f"docs/{JP}"]


# --- version_bump ---------------------------------------------------------------------


def test_changed_src_py_files_returns_literal_name(tmp_path):
    repo = _init(tmp_path / "vb")
    (repo / "README.md").write_text("r\n")
    _commit_all(repo)
    base = git(repo, "rev-parse", "HEAD")
    (repo / "src/pkg").mkdir(parents=True)
    (repo / f"src/pkg/{JP_PY}").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)
    assert version_bump._changed_src_py_files(repo, base) == [f"src/pkg/{JP_PY}"]
