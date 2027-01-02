"""Scope checks report a warning when the clone or git cannot be read."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from issuesmith.config import get_config
from issuesmith.gate_rules import milestone_subdesign_rules, scope_breadth, scope_coupling
from issuesmith.gate_rules.allow_paths_forbidden import AllowPathsForbiddenRules
from issuesmith.gate_rules.milestone_subdesign_rules import MilestoneSubdesignRules
from issuesmith.gate_rules.scope_breadth import ScopeBreadthRules
from issuesmith.gate_rules.scope_coupling import (
    ScopeCheckUnavailable,
    ScopeCouplingRules,
    _git_grep_lines,
    _tracked_files,
    _tracked_path_exists,
    deletion_references_for_body,
)
from issuesmith.gates.scope import ScopeGate, check_scope
from issuesmith.scope_gate import ScopeMeasureError, measure_scope


@pytest.fixture(autouse=True)
def _git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(var, raising=False)


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _init(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    _git(path, "config", "user.name", "T")
    _git(path, "config", "user.email", "t@example.com")
    return path


@pytest.fixture
def plain_dir(tmp_path) -> Path:
    path = tmp_path / "plain"
    path.mkdir()
    (path / "a.py").write_text("x = 1\n")
    return path


@pytest.fixture
def good_repo(tmp_path) -> Path:
    repo = _init(tmp_path / "good")
    (repo / "src").mkdir()
    (repo / "src/old_mod.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")
    return repo


def _body(rows: list[tuple[str, str]], *, allow=("src/other.py",), must_not_exist=()) -> str:
    cfg = get_config()
    cols = cfg.language.change_table_columns
    meta = yaml.safe_dump({"target_repo": "example/repo", "allow_paths": list(allow)})
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for path, change in rows:
        lines.append(f"| example/repo | {path} | {change} | d |")
    parts = [f"```yaml\n{meta}```\n"]
    if rows:
        parts.append(f"## {cfg.sections['changed_files']}\n\n" + "\n".join(lines) + "\n")
    if must_not_exist:
        contract = yaml.safe_dump({"paths_must_not_exist": list(must_not_exist)})
        parts.append(f"## {cfg.sections['acceptance_criteria']}\n\n```yaml\n{contract}```\n")
    return "\n".join(parts)


def _root(monkeypatch, root: Path | None) -> None:
    monkeypatch.setattr(scope_coupling, "resolve_scope_root", lambda *_a, **_k: root)
    monkeypatch.setattr(scope_breadth, "resolve_scope_root", lambda *_a, **_k: root)


DELETE_BODY_ROWS = [("src/old_mod.py", "delete")]


def _only(violations, rule_id):
    found = [v for v in violations if v.rule_id == rule_id]
    assert len(found) == 1, violations
    assert found[0].severity == "warn"
    assert found[0].auto_fixable is False
    return found[0]


# --- scope_coupling ---------------------------------------------------------------


def test_coupling_root_none_with_deletion_warns(tmp_config, monkeypatch):
    _root(monkeypatch, None)
    found = _only(ScopeCouplingRules().check(_body(DELETE_BODY_ROWS), []), "scope_coupling.root_unavailable")
    assert "example/repo" in found.message
    assert str(get_config().paths.external_dir) in found.message


def test_coupling_root_none_with_must_not_exist_warns(tmp_config, monkeypatch):
    _root(monkeypatch, None)
    body = _body([], must_not_exist=["src/old_mod.py"])
    _only(ScopeCouplingRules().check(body, []), "scope_coupling.root_unavailable")


def test_coupling_root_none_without_work_is_silent(tmp_config, monkeypatch):
    _root(monkeypatch, None)
    assert ScopeCouplingRules().check(_body([("src/new.py", "add")]), []) == []


def test_coupling_directory_without_git_warns(tmp_config, monkeypatch, plain_dir):
    _root(monkeypatch, plain_dir)
    violations = ScopeCouplingRules().check(_body(DELETE_BODY_ROWS), [])
    found = _only(violations, "scope_coupling.git_unavailable")
    assert "git" in found.message


def test_coupling_real_repo_without_match_is_silent(tmp_config, monkeypatch, good_repo):
    _root(monkeypatch, good_repo)
    got = ScopeCouplingRules().check(_body(DELETE_BODY_ROWS), [])
    assert got == [], got[0].message


def test_git_grep_no_match_is_empty_and_failure_raises(good_repo, plain_dir):
    assert _git_grep_lines(good_repo, "no_such_text_anywhere", "src") == []
    with pytest.raises(ScopeCheckUnavailable) as info:
        _git_grep_lines(plain_dir, "x", "")
    assert info.value.reason


def test_tracked_files_failure_raises(plain_dir):
    with pytest.raises(ScopeCheckUnavailable):
        _tracked_files(plain_dir)


def test_tracked_files_oserror_raises(monkeypatch, good_repo):
    def boom(*_a, **_k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(scope_coupling.subprocess, "run", boom)
    with pytest.raises(ScopeCheckUnavailable):
        _tracked_files(good_repo)


def test_tracked_path_exists_without_commit_raises(tmp_path):
    repo = _init(tmp_path / "empty")
    with pytest.raises(ScopeCheckUnavailable):
        _tracked_path_exists(repo, "main", "src/old_mod.py")


def test_tracked_path_exists_readable_ref(good_repo):
    assert _tracked_path_exists(good_repo, "main", "src/old_mod.py") is True
    assert _tracked_path_exists(good_repo, "main", "src/absent.py") is False


def test_deletion_references_for_body_logs_and_returns_empty(tmp_config, monkeypatch, caplog):
    _root(monkeypatch, None)
    with caplog.at_level(logging.WARNING):
        assert deletion_references_for_body(_body(DELETE_BODY_ROWS)) == {}
    assert any(r.levelno == logging.WARNING for r in caplog.records)


# --- milestone_subdesign ----------------------------------------------------------


def _sub_blocks() -> list[tuple[int, str]]:
    cols = get_config().language.change_table_columns
    block = "\n".join(
        [
            "| " + " | ".join(cols) + " |",
            "|" + "---|" * len(cols),
            "| example/repo | src/old_mod.py | delete | d |",
        ]
    )
    return [(1, block)]


RULE = "milestone_subdesign.deletion_check_unavailable"


def test_milestone_deletion_checks_warn_without_root(tmp_config, monkeypatch):
    _root(monkeypatch, None)
    body = _body(DELETE_BODY_ROWS)
    dep = milestone_subdesign_rules._check_deletion_referrer_dependency(body, _sub_blocks(), {})
    found = _only(dep, RULE)
    assert "referrer dependency" in found.message and "example/repo" in found.message
    orphan = MilestoneSubdesignRules()._check_deletion_reference_orphan(body, _sub_blocks())
    found = _only(orphan, RULE)
    assert "reference orphan" in found.message and found.location.startswith("## ")


def test_milestone_deletion_checks_warn_without_git(tmp_config, monkeypatch, plain_dir):
    _root(monkeypatch, plain_dir)
    body = _body(DELETE_BODY_ROWS)
    _only(milestone_subdesign_rules._check_deletion_referrer_dependency(body, _sub_blocks(), {}), RULE)
    _only(MilestoneSubdesignRules()._check_deletion_reference_orphan(body, _sub_blocks()), RULE)


def test_milestone_deletion_checks_warn_on_unparseable_metadata(tmp_config):
    body = "```yaml\n: : [\n```\n"
    _only(milestone_subdesign_rules._check_deletion_referrer_dependency(body, _sub_blocks(), {}), RULE)
    _only(MilestoneSubdesignRules()._check_deletion_reference_orphan(body, _sub_blocks()), RULE)


def test_milestone_without_deletion_row_is_silent(tmp_config, monkeypatch):
    _root(monkeypatch, None)
    cols = get_config().language.change_table_columns
    block = "\n".join(
        ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols), "| example/repo | a.py | add | d |"]
    )
    blocks = [(1, block)]
    assert milestone_subdesign_rules._check_deletion_referrer_dependency("x", blocks, {}) == []
    assert MilestoneSubdesignRules()._check_deletion_reference_orphan("x", blocks) == []


# --- scope measure ----------------------------------------------------------------


def test_measure_scope_raises_without_git_and_skips_git_when_empty(plain_dir):
    with pytest.raises(ScopeMeasureError):
        measure_scope(plain_dir, ["*.py"])
    assert measure_scope(plain_dir, []).files == 0


def test_breadth_warns_when_measure_fails(tmp_config, monkeypatch, plain_dir):
    _root(monkeypatch, plain_dir)
    violations = ScopeBreadthRules().check(_body([], allow=["*.py"]), [])
    _only(violations, "scope_breadth.measure_failed")


def test_breadth_keeps_too_large_when_narrowed_measure_fails(tmp_config, monkeypatch, plain_dir):
    _root(monkeypatch, plain_dir)
    calls = []

    def fake(root, paths):
        calls.append(paths)
        if len(calls) == 2:
            raise ScopeMeasureError("boom")
        from issuesmith.scope_gate import ScopeMeasure

        return ScopeMeasure(files=10_000, lines=10_000_000, by_dir={"src": 10_000},
                            skipped_binary=0, skipped_jsonl=0)

    monkeypatch.setattr(scope_breadth, "measure_scope", fake)
    violations = ScopeBreadthRules().check(_body([("src/new.py", "add")], allow=["src/**"]), [])
    assert {v.rule_id for v in violations} == {
        "scope_breadth.measure_failed",
        "scope_breadth.too_large",
    }
    assert next(v for v in violations if v.rule_id == "scope_breadth.too_large").severity == "fail"


def test_scope_gate_warns_and_check_scope_fails_closed(tmp_config, plain_dir):
    found = _only(ScopeGate(plain_dir, ["*.py"]).check("", []), "scope.measure_failed")
    assert found.message
    verdict = check_scope(plain_dir, ["*.py"], get_config().scope_gate)
    assert verdict.passed is False
    assert verdict.reasons[0].startswith("scope not measured: ")


# --- allow_paths_forbidden --------------------------------------------------------


def test_allow_paths_forbidden_warns_on_unparseable_metadata(tmp_config):
    violations = AllowPathsForbiddenRules().check("```yaml\n: : [\n```\n", [])
    _only(violations, "allow_paths_forbidden.metadata_unreadable")
