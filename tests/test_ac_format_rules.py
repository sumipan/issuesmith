from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from issuesmith.config import get_config
from issuesmith.gate_rules.ac_format_rules import AcFormatRules, check_greps_against_base

PREFIX = "ac_format."
GREP_RULE = PREFIX + "grep_outside_allow_paths"


@pytest.fixture(autouse=True)
def _local_env(tmp_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))


def _body(yaml_text: str) -> str:
    heading = get_config().sections["acceptance_criteria"]
    return f"## {heading}\n\n```yaml\n{yaml_text}\n```\n"


def _ids(body: str, labels: list[str] | None = None) -> list[str]:
    return [v.rule_id for v in AcFormatRules().check(body, labels or [])]


@pytest.mark.parametrize(
    "yaml_text",
    ["key: [unclosed", "- a\n- b", "unknown_key:\n  - a"],
    ids=["unparsable", "not_mapping", "unknown_key"],
)
def test_acceptance_yaml_must_be_mapping_with_allowed_keys(yaml_text):
    assert _ids(_body(yaml_text)) == [PREFIX + "yaml_invalid"]


@pytest.mark.parametrize(
    ("yaml_text", "rule"),
    [
        ("paths_must_exist: a.py", "path_entry_invalid"),
        ("paths_must_exist:\n  - ''", "path_entry_invalid"),
        ("paths_must_not_exist:\n  - /abs/a.py", "path_entry_invalid"),
        ("paths_must_not_exist:\n  - a/../b.py", "path_entry_invalid"),
        ("references_must_resolve:\n  - a.py::symbol", "reference_symbol_form"),
        ("references_must_resolve: a.py", "reference_entry_invalid"),
        ("references_must_resolve:\n  - A -> B", "reference_entry_invalid"),
        ("references_must_resolve:\n  - {file: a.py, bogus: 1}", "reference_entry_invalid"),
        ("greps_must_be_empty: x", "grep_entry_invalid"),
        ("greps_must_be_empty:\n  - plain", "grep_entry_invalid"),
        ("greps_must_be_empty:\n  - {pattern: '', paths: [a]}", "grep_entry_invalid"),
        ("greps_must_be_empty:\n  - {pattern: '(', paths: [a]}", "grep_entry_invalid"),
        ("greps_must_be_empty:\n  - {pattern: x, paths: []}", "grep_entry_invalid"),
    ],
)
def test_invalid_contract_entries_give_matching_rule(yaml_text, rule):
    assert _ids(_body(yaml_text)) == [PREFIX + rule]


def test_empty_contract_lists_are_accepted():
    keys = ("paths_must_exist", "paths_must_not_exist", "references_must_resolve", "greps_must_be_empty")
    assert _ids(_body("".join(f"{k}: []\n" for k in keys))) == []


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in ("src/a.py", "docs/b.md"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("FORBIDDEN\n")
    _git(root.parent, "init", "-q", "-b", "main", str(root))
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_grep_hits_outside_allow_paths_are_flagged(repo: Path):
    entries = [{"pattern": "FORBIDDEN", "paths": ["src", "docs"], "exclude": []}]
    outside = check_greps_against_base(entries, repo, "main", ["src/*"])
    assert [(v.rule_id, v.location) for v in outside] == [(GREP_RULE, "docs/b.md")]
    assert check_greps_against_base(entries, repo, "main", ["src/*", "docs/*"]) == []
    missing = check_greps_against_base(entries, repo, "no-such-ref", ["src/*"])
    assert [v.rule_id for v in missing] == [GREP_RULE]
    assert "git grep failed" in missing[0].message


def test_section_is_required_only_for_milestone_label():
    body = "no sections here\n"
    assert _ids(body, [get_config().milestone_label]) == [PREFIX + "section_missing"]
    assert _ids(body) == []


def test_milestone_section_without_yaml_hints_new_paths_from_design_table():
    cfg = get_config()
    cols = cfg.language.change_table_columns
    rows = [("pkg/added.py", cfg.language.new_words[0]), ("pkg/removed.py", cfg.language.delete_words[0])]
    table = "| " + " | ".join(cols) + " |\n|" + "---|" * len(cols) + "\n"
    table += "".join(f"| o/r | `{p}` | {k} | d |\n" for p, k in rows)
    body = (
        f"## {cfg.sections['design']}\n\n{table}\n"
        f"## {cfg.sections['acceptance_criteria']}\n\n- [ ] something\n"
    )
    violations = AcFormatRules().check(body, [cfg.milestone_label])
    assert [v.rule_id for v in violations] == [PREFIX + "yaml_block_missing"]
    assert "pkg/added.py" in violations[0].fix_hint
    assert "pkg/removed.py" not in violations[0].fix_hint
