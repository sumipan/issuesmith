"""Tests for AcContractGate: violations from the acceptance contract."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from issuesmith.config import get_config
from issuesmith.gates.ac_contract import AcContractGate

pytestmark = pytest.mark.usefixtures("tmp_config")


def make_worktree(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "wt"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def body(yaml_text: str) -> str:
    heading = get_config().sections["acceptance_criteria"]
    return f"## {heading}\n\n```yaml\n{yaml_text}\n```\n"


def check(root: Path, yaml_text: str):
    return AcContractGate(root).check(body(yaml_text), [])


def test_body_without_contract_has_no_violations(tmp_path):
    root = make_worktree(tmp_path, {})
    assert AcContractGate(root).check("no sections here", []) == []


def test_broken_yaml_gives_yaml_invalid_violation(tmp_path):
    root = make_worktree(tmp_path, {})
    (v,) = check(root, "a: [1, 2\nb: 3")
    assert (v.rule_id, v.location) == ("ac_contract.yaml_invalid", "acceptance_criteria")


def test_satisfied_contract_has_no_violations(tmp_path):
    root = make_worktree(tmp_path, {"a.py": "ok"})
    text = (
        "paths_must_exist: [a.py]\npaths_must_not_exist: [b.py]\n"
        "greps_must_be_empty:\n  - pattern: bad\n    paths: ['.']\n"
    )
    assert check(root, text) == []


def test_missing_required_path_is_a_violation(tmp_path):
    root = make_worktree(tmp_path, {})
    (v,) = check(root, "paths_must_exist: [a.py]")
    assert (v.rule_id, v.location) == ("ac_contract.paths_must_exist", "a.py")


def test_forbidden_path_is_a_violation_per_match(tmp_path):
    root = make_worktree(tmp_path, {"x/a.py": "", "x/b.py": ""})
    vs = check(root, "paths_must_not_exist: ['x/*.py']")
    assert sorted((v.rule_id, v.location) for v in vs) == [
        ("ac_contract.paths_must_not_exist", "x/a.py"),
        ("ac_contract.paths_must_not_exist", "x/b.py"),
    ]


def test_invalid_paths_and_non_list_values_are_dropped(tmp_path):
    root = make_worktree(tmp_path, {})
    text = "paths_must_exist: ['/abs', '../up', 5]\npaths_must_not_exist: nope\n"
    assert check(root, text) == []


def test_grep_match_is_a_violation_per_file(tmp_path):
    root = make_worktree(tmp_path, {"a.txt": "bad", "b.txt": "bad", "c.txt": "ok"})
    vs = check(root, "greps_must_be_empty:\n  - pattern: bad\n    paths: ['.']")
    assert sorted((v.rule_id, v.location) for v in vs) == [
        ("ac_contract.greps_must_be_empty", "a.txt"),
        ("ac_contract.greps_must_be_empty", "b.txt"),
    ]


def test_invalid_grep_entry_fails_closed(tmp_path):
    root = make_worktree(tmp_path, {"a.txt": "x"})
    text = (
        "greps_must_be_empty:\n"
        "  - pattern: ok\n    paths: ['.']\n"
        "  - pattern: '('\n    paths: ['.']\n"
    )
    (v,) = check(root, text)
    assert (v.rule_id, v.location) == (
        "ac_contract.greps_must_be_empty",
        "greps_must_be_empty[1]",
    )


def test_git_grep_failure_fails_closed(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()  # not a git repository: git grep exits non-zero
    (v,) = check(root, "greps_must_be_empty:\n  - pattern: x\n    paths: ['.']")
    assert v.location == "greps_must_be_empty[0]"
    assert "git grep failed" in v.message


def test_non_list_greps_value_is_ignored(tmp_path):
    root = make_worktree(tmp_path, {"a.txt": "bad"})
    assert check(root, "greps_must_be_empty: bad") == []


def test_other_contract_keys_are_not_run_by_the_gate(tmp_path):
    root = make_worktree(tmp_path, {"a.txt": "x"})
    text = "references_must_resolve: [nope.yaml]\nremoved_trees: [a.txt]\n"
    assert check(root, text) == []
