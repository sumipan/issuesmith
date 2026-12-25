"""Sub-plan dependency rules of the milestone_subdesign gate and their two auto-fixes."""

from __future__ import annotations

import pytest

from issuesmith.config import get_config
from issuesmith.gate_registry import Violation
from issuesmith.gate_rules.milestone_subdesign_rules import (
    MilestoneSubdesignRules,
    apply_inferred_dependency_fixes,
    apply_sub_plan_dep_format_fixes,
)

pytestmark = pytest.mark.usefixtures("tmp_config")

FORMAT = "milestone_subdesign.sub_plan_dep_format"
MISSING = "milestone_subdesign.sibling_new_file_unreferenced_dependency"
CYCLE = "milestone_subdesign.dependency_cycle"
ORDER = "milestone_subdesign.sub_order_without_dependency"
FORWARD = "milestone_subdesign.sub_plan_forward_dependency"

PATH_1 = "src/pkg/alpha_mod.py"
PATH_2 = "src/pkg/beta_mod.py"


def no_deps() -> str:
    return get_config().language.no_deps_word


def _cell(text: str) -> str:
    return f" {text} "


def _row(*cells: str) -> str:
    return "|" + "|".join(_cell(c) for c in cells) + "|"


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    lines = [_row(*header), "|" + "|".join("---" for _ in header) + "|"]
    lines += [_row(*r) for r in rows]
    return "\n".join(lines)


def build_body(
    subs: list[dict],
    deps: list[str] | None = None,
) -> str:
    """Parent body with one design block per entry of ``subs``.

    Each sub is ``{"files": [(path, change_type)], "policy": str, "ac": str}``;
    ``deps`` holds the raw depends-on cell of every plan row.
    """
    cfg = get_config()
    sec = cfg.sections
    prefix = cfg.language.sub_header_prefix
    scope, policy, changed, ac = cfg.sub_design_subsections
    deps = deps or [cfg.language.no_deps_word] * len(subs)
    all_paths = [p for s in subs for p, _ in s["files"]]
    allow = "\n".join(f"  - {p}" for p in all_paths)
    out = [
        f"```yaml\ntarget_repo: {cfg.repo}\nbase_branch: main\nallow_paths:\n{allow}\n```",
        "",
        f"## {sec['milestone']}",
        "",
        f"### {sec['sub_plan']}",
        "",
        _table(
            cfg.language.sub_plan_columns,
            [
                (str(i), f"title {i}", cfg.repo, f"content {i}", deps[i - 1])
                for i in range(1, len(subs) + 1)
            ],
        ),
        "",
        f"## {sec['changed_files']}",
        "",
        _table(
            cfg.language.change_table_columns,
            [(cfg.repo, p, "modify", "parent row") for p in all_paths],
        ),
        "",
        f"## {sec['design']}",
        "",
    ]
    for i, sub in enumerate(subs, start=1):
        out += [
            f"#### {prefix}{i}: title {i}",
            "",
            f"**{scope}**",
            f"scope of unit {i}",
            "",
            f"**{policy}**",
            sub.get("policy", f"keep unit {i} small"),
            "",
            f"**{changed}**:",
            _table(
                cfg.language.change_table_columns,
                [(cfg.repo, p, t, "row detail") for p, t in sub["files"]],
            ),
            "",
            f"**{ac}**",
            sub.get("ac", "- [ ] first check\n- [ ] second check\n- [ ] third check"),
            "",
        ]
    return "\n".join(out)


def two_subs(policy_2: str = "keep unit 2 small", ac_2: str | None = None) -> list[dict]:
    new_word = get_config().scope_size.new_words[0]
    sub_2: dict = {"files": [(PATH_2, "modify")], "policy": policy_2}
    if ac_2 is not None:
        sub_2["ac"] = ac_2
    return [{"files": [(PATH_1, new_word)]}, sub_2]


def run(body: str) -> list[Violation]:
    return MilestoneSubdesignRules().check(body, [get_config().milestone_label])


def ids(body: str) -> set[str]:
    return {v.rule_id for v in run(body)}


def dep_cells(body: str) -> list[str]:
    """Depends-on cell of every plan row, in row order."""
    rows = [
        line
        for line in body.splitlines()
        if line.startswith("|") and line.split("|")[1].strip().isdigit()
        and cfg_repo() in line and "title" in line
    ]
    return [r.strip().strip("|").split("|")[4].strip() for r in rows]


def cfg_repo() -> str:
    return get_config().repo


def test_clean_parent_has_no_dependency_violations():
    body = build_body(two_subs())
    assert run(body) == []


def test_non_milestone_labels_skip_every_rule():
    body = build_body(two_subs(), deps=["2", "1"])
    assert MilestoneSubdesignRules().check(body, ["unrelated-label"]) == []


def test_bare_row_number_is_reported_and_fixed():
    body = build_body(two_subs(), deps=[no_deps(), "1"])
    assert FORMAT in ids(body)
    fixed, applied = apply_sub_plan_dep_format_fixes(body)
    assert applied == [FORMAT]
    assert dep_cells(fixed) == [no_deps(), "#1"]
    assert FORMAT not in ids(fixed)
    assert apply_sub_plan_dep_format_fixes(fixed) == (fixed, [])


def test_hash_prefixed_and_no_deps_cells_are_not_format_violations():
    body = build_body(two_subs(), deps=[no_deps(), "#1"])
    assert FORMAT not in ids(body)
    assert apply_sub_plan_dep_format_fixes(body) == (body, [])


def test_new_file_referenced_by_sibling_requires_dependency():
    body = build_body(two_subs(policy_2=f"Import the helper from `{PATH_1}`."))
    assert MISSING in ids(body)


def test_new_file_referenced_in_acceptance_criteria_requires_dependency():
    ac = f"- [ ] `{PATH_1}` is imported\n- [ ] second check\n- [ ] third check"
    body = build_body(two_subs(ac_2=ac))
    assert MISSING in ids(body)


def test_inferred_dependency_fix_adds_row_and_clears_violation():
    body = build_body(two_subs(policy_2=f"Import the helper from `{PATH_1}`."))
    fixed, applied = apply_inferred_dependency_fixes(body)
    assert applied == [MISSING]
    assert dep_cells(fixed)[1] == "#1"
    assert MISSING not in ids(fixed)
    assert apply_inferred_dependency_fixes(fixed) == (fixed, [])


def test_declared_dependency_satisfies_new_file_reference():
    body = build_body(
        two_subs(policy_2=f"Import the helper from `{PATH_1}`."), deps=[no_deps(), "#1"]
    )
    assert MISSING not in ids(body)
    assert apply_inferred_dependency_fixes(body) == (body, [])


def test_unreferenced_new_file_needs_no_dependency():
    body = build_body(two_subs())
    assert apply_inferred_dependency_fixes(body) == (body, [])


def test_declared_cycle_is_reported():
    body = build_body(two_subs(), deps=["#2", "#1"])
    assert CYCLE in ids(body)


def test_cycle_from_declared_and_inferred_edge_is_reported_and_not_written():
    body = build_body(
        two_subs(policy_2=f"Import the helper from `{PATH_1}`."), deps=["#2", no_deps()]
    )
    found = ids(body)
    assert CYCLE in found
    assert MISSING not in found
    assert apply_inferred_dependency_fixes(body) == (body, [])
    assert dep_cells(body) == ["#2", no_deps()]


def test_acyclic_dependencies_have_no_cycle():
    body = build_body(two_subs(), deps=[no_deps(), "#1"])
    assert CYCLE not in ids(body)


def test_order_sentence_without_declared_dependency_is_reported():
    prefix = get_config().language.sub_header_prefix
    after = get_config().language.order_after_words[0]
    policy = f"This runs {after} {prefix}1 lands."
    body = build_body(two_subs(policy_2=policy))
    assert ORDER in ids(body)


def test_declared_dependency_clears_order_violation():
    prefix = get_config().language.sub_header_prefix
    after = get_config().language.order_after_words[0]
    policy = f"This runs {after} {prefix}1 lands."
    body = build_body(two_subs(policy_2=policy), deps=[no_deps(), "#1"])
    assert ORDER not in ids(body)


def test_forward_dependency_is_reported():
    body = build_body(two_subs(), deps=["#2", no_deps()])
    assert FORWARD in ids(body)


def test_backward_dependency_is_not_forward():
    body = build_body(two_subs(), deps=[no_deps(), "#1"])
    assert FORWARD not in ids(body)


def test_missing_sub_plan_is_reported():
    cfg = get_config()
    body = build_body(two_subs()).replace(
        f"### {cfg.sections['sub_plan']}", "### something else"
    )
    assert "milestone_subdesign.sub_plan_missing" in ids(body)


def test_plan_rows_must_match_sub_headers():
    cfg = get_config()
    body = build_body(two_subs())
    body = body[: body.index(f"#### {cfg.language.sub_header_prefix}2:")]
    assert "milestone_subdesign.sub_count_mismatch" in ids(body)
