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


def commit_all(root: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "-q", "-m", "c"],
        cwd=root, check=True,
    )


def test_removed_tree_still_tracked_is_a_violation(tmp_path):
    root = make_worktree(tmp_path, {"old/a.txt": "x"})
    commit_all(root)
    violations = check(root, "removed_trees: [old]")
    assert [v.rule_id for v in violations] == ["ac_contract.removed_trees"]
    assert violations[0].location == "old"
    assert "removed_trees" in violations[0].fix_hint


def test_removed_tree_gone_has_no_violation(tmp_path):
    root = make_worktree(tmp_path, {"keep.txt": "x"})
    commit_all(root)
    assert check(root, "removed_trees: [old]") == []


def test_missing_reference_file_is_a_violation(tmp_path):
    root = make_worktree(tmp_path, {})
    violations = check(root, "references_must_resolve: [nope.yaml]")
    assert [v.rule_id for v in violations] == ["ac_contract.references_must_resolve"]
    assert "referenced file" in violations[0].fix_hint


def test_reference_key_path_target_missing_and_present(tmp_path):
    root = make_worktree(tmp_path, {"c.yaml": "items:\n  - gone.py\n  - here.py\n", "here.py": ""})
    violations = check(
        root, "references_must_resolve:\n  - {file: c.yaml, key_path: items}"
    )
    assert [v.location for v in violations] == ["c.yaml#items=gone.py"]
    (root / "gone.py").write_text("")
    assert check(root, "references_must_resolve:\n  - {file: c.yaml, key_path: items}") == []


def test_malformed_values_fail_closed(tmp_path):
    root = make_worktree(tmp_path, {})
    v = check(root, "removed_trees: bad\nreferences_must_resolve: bad")
    assert sorted(x.rule_id for x in v) == [
        "ac_contract.references_must_resolve",
        "ac_contract.removed_trees",
    ]
    v = check(root, "removed_trees: [1, '']")
    assert [x.location for x in v if x.location.startswith("removed_trees[")] == [
        "removed_trees[0]",
        "removed_trees[1]",
    ]


def test_invalid_yaml_reference_source_is_a_violation(tmp_path):
    root = make_worktree(tmp_path, {"bad.yaml": "a: [unclosed\n"})
    v = check(root, "references_must_resolve:\n  - {file: bad.yaml, key_path: a}")
    assert [x.rule_id for x in v] == ["ac_contract.references_must_resolve"]
    assert "cannot read" in v[0].message
