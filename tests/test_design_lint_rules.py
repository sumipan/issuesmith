from __future__ import annotations

from pathlib import Path

import pytest

from issuesmith.config import get_config
from issuesmith.gate_rules.design_lint_rules import (
    DesignLintRules,
    check_version_line_in_diff,
)

PREFIX = "design_lint."


@pytest.fixture(autouse=True)
def _local_env(tmp_config: Path, local_forge_root: Path) -> None:
    """Use the bundled config and the local forge."""


def _meta(extra: str = "") -> str:
    repo = get_config().repo
    return f"```yaml\ntarget_repo: {repo}\nbase_branch: main\nallow_paths:\n  - src/x.py\n{extra}```\n\n"


def _ids(body: str, labels: list[str] | None = None) -> list[str]:
    return [v.rule_id for v in DesignLintRules().check(body, labels or [])]


def _table(rows: list[tuple[str, str]]) -> str:
    cols = get_config().language.change_table_columns
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += [f"| o/r | `{path}` | {kind} | d |" for path, kind in rows]
    return "\n".join(lines)


def _sub(n: int, rows=(), ac_items=(), ac_yaml: bool = True, ac_section: bool = True, prose="") -> str:
    cfg = get_config()
    out = f"#### {cfg.language.sub_header_prefix}{n}: title\n\n{prose}\n"
    if rows:
        out += f"**{cfg.sections['changed_files']}**:\n\n{_table(list(rows))}\n\n"
    if ac_section:
        out += f"**{cfg.sections['acceptance_criteria']}**\n\n"
        if ac_yaml:
            out += "```yaml\npaths_must_exist:\n  - a.py\n```\n"
        out += "".join(f"- [ ] {item}\n" for item in ac_items) + "\n"
    return out


def _milestone(subs: list[str], parent_yaml: str = "", parent_items=()) -> str:
    sections = get_config().sections
    body = _meta() + f"## {sections['design']}\n\n" + "\n".join(subs)
    body += f"\n## {sections['acceptance_criteria']}\n\n"
    if parent_yaml:
        body += f"```yaml\n{parent_yaml}```\n"
    body += "".join(f"- [ ] {item}\n" for item in parent_items)
    return body



def _label() -> list[str]:
    return [get_config().milestone_label]


def test_milestone_flags_parent_paths_no_sub_maps_to_new_or_modified_row():
    cfg = get_config().language
    new, delete = cfg.new_words[0], cfg.delete_words[0]
    subs = [
        _sub(1, rows=[("pkg/added.py", new), ("pkg/removed.py", delete)]),
        _sub(2, rows=[("pkg/changed.py", "modify")]),
    ]
    parent = "paths_must_exist:\n" + "".join(
        f"  - {p}\n" for p in ("pkg/added.py", "pkg/changed.py", "pkg/removed.py", "pkg/unlisted.py")
    )
    violations = [
        v for v in DesignLintRules().check(_milestone(subs, parent), _label())
        if v.rule_id == PREFIX + "milestone.paths_must_exist_unmapped"
    ]
    assert len(violations) == 2
    text = " ".join(v.message for v in violations)
    assert "pkg/removed.py" in text and "pkg/unlisted.py" in text
    assert "pkg/added.py" not in text and "pkg/changed.py" not in text


def test_milestone_flags_only_parent_criteria_no_sub_criterion_covers():
    subs = [_sub(1, ac_items=["Widget parser handles input"])]
    items = [
        "Widget rendering works",
        "Telemetry exporter flushes buffers",
        "(optional) Zebra striping applied",
        "all sub-issues are implemented",
    ]
    violations = [
        v for v in DesignLintRules().check(_milestone(subs, parent_items=items), _label())
        if v.rule_id == PREFIX + "milestone.parent_ac_orphan"
    ]
    assert len(violations) == 1
    assert "Telemetry" in violations[0].message


def test_milestone_flags_sub_without_acceptance_yaml():
    subs = [
        _sub(1, ac_section=False),
        _sub(2, ac_yaml=False, ac_items=["x item"]),
        _sub(3),
    ]
    prefix = get_config().language.sub_header_prefix
    locations = [
        v.location for v in DesignLintRules().check(_milestone(subs), _label())
        if v.rule_id == PREFIX + "milestone.sub_ac_yaml_missing"
    ]
    assert sorted(locations) == [f"#### {prefix}1", f"#### {prefix}2"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("no metadata at all\n", True),
        ("```yaml\nkey: [unclosed\n```\n", True),
        ("---\ntarget_repo: o/r\n---\n", True),
        (None, False),
    ],
)
def test_leading_yaml_block_is_required_and_parsable(body, expected):
    body = _meta() if body is None else body
    assert (PREFIX + "yaml_contract.missing_block" in _ids(body)) is expected


@pytest.mark.parametrize(
    ("offset", "flagged"),
    [(1, True), (0, False), ("many", True)],
)
def test_scope_gate_max_files_is_limited_to_hard_max(offset, flagged):
    hard = get_config().scope_gate.hard_max_files
    max_files = offset if isinstance(offset, str) else hard + offset
    ids = _ids(_meta(f"scope_gate:\n  max_files: {max_files}\n"))
    assert (PREFIX + "yaml_contract.scope_gate_over_hard_max" in ids) is flagged


def test_split_must_be_atomic_within_hard_max():
    hard = get_config().scope_gate.hard_max_files
    paths = "".join(f"  - f{i}.py\n" for i in range(hard + 1))
    over = _meta().replace("  - src/x.py\n", paths)
    assert PREFIX + "yaml_contract.split_invalid" in _ids(_meta("split: halves\n"))
    assert PREFIX + "yaml_contract.split_atomic_over_hard_max" in _ids(over.replace("```\n\n", "split: atomic\n```\n\n", 1))
    ok = _ids(_meta("split: atomic\n"))
    assert not [i for i in ok if "split" in i]


_SAMPLES = {
    "design_lint.forbidden_word.todo": "TODO: later",
    "design_lint.forbidden_word.tbd": "owner TBD",
    "design_lint.forbidden_word.youkakunin": "this needs confirmation",
    "design_lint.forbidden_word.mitei": "scope is undecided",
    "design_lint.forbidden_word.kentouchuu": "still under consideration",
    "design_lint.forbidden_word.user_confirm": "confirm with the user first",
}


@pytest.mark.parametrize("rule_id", [p[1] for p in DesignLintRules.FAIL_PATTERNS])
def test_forbidden_word_is_reported_in_prose_but_not_in_code_fence(rule_id):
    sample = _SAMPLES[rule_id]
    assert rule_id in _ids(_meta() + f"## Notes\n\n{sample}\n")
    assert rule_id not in _ids(_meta() + f"## Notes\n\n```\n{sample}\n```\n")


def test_forbidden_word_in_milestone_sub_carries_sub_suffix():
    body = _milestone([_sub(1, prose="TODO: fill in"), _sub(2)])
    ids = _ids(body, _label())
    assert "design_lint.forbidden_word.todo.sub1" in ids
    assert not [i for i in ids if i.endswith(".sub2") and "forbidden_word" in i]


def test_cp1_must_fail_in_leading_block_holds_the_design():
    assert PREFIX + "intentional_hold" in _ids(_meta("cp1_must_fail: true\n"))
    assert PREFIX + "intentional_hold" not in _ids(_meta())


_PYPROJECT = (
    "diff --git a/pyproject.toml b/pyproject.toml\n--- a/pyproject.toml\n+++ b/pyproject.toml\n"
    "@@ -1,3 +1,3 @@\n name = \"x\"\n{change}\n"
)


@pytest.mark.parametrize(
    ("diff", "flagged"),
    [
        (_PYPROJECT.format(change='+version = "1.0.1"'), True),
        (_PYPROJECT.format(change='-version = "1.0.0"'), True),
        (_PYPROJECT.format(change='+description = "d"\n version = "1.0.0"'), False),
        (
            "diff --git a/other.toml b/other.toml\n--- a/other.toml\n+++ b/other.toml\n"
            '@@ -1 +1 @@\n+version = "2"\n',
            False,
        ),
    ],
)
def test_version_line_change_in_pyproject_diff_is_rejected(diff, flagged):
    result = check_version_line_in_diff(diff)
    assert [v.rule_id for v in result] == ([PREFIX + "version_line_in_diff"] if flagged else [])


def test_star_checkbox_items_are_extracted():
    from issuesmith.gate_rules.design_lint_rules import _extract_ac_checkbox_items

    assert _extract_ac_checkbox_items("- [ ] a\n* [x] b\n  * [ ] c\n") == ["a", "b", "c"]
