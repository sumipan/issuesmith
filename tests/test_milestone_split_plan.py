"""Behaviour tests for the split-plan side of ``issuesmith.milestone``.

Covers reading the split plan, building child bodies, the pre-creation check
and dependency resolution. Expected strings come from the active config and
its language pack, never from copies.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ghdag.forge import LocalForge

from issuesmith.config import get_config
from issuesmith.milestone import (
    PlanRow,
    SplitPlanError,
    Sub1State,
    allow_paths_for_row,
    build_child_body,
    parse_split_plan,
    prevalidate_child_body,
    resolve_dependencies,
)

HOST = "example/reference-host"
OTHER = "example/other-repo"


@pytest.fixture(autouse=True)
def _config(tmp_config: Path) -> None:
    """Every test reads the config copy in ``tmp_path``."""


@pytest.fixture
def forge(tmp_path: Path) -> LocalForge:
    """Local forge whose next issue number is 100, so refs read as issue refs."""
    f = LocalForge(tmp_path / "forge")
    for i in range(99):
        f.issue_create(f"filler {i}", "")
    return f


def _lang():
    return get_config().language


def _cols() -> tuple[str, ...]:
    return _lang().sub_plan_columns


def _sec(key: str) -> str:
    return _lang().sections[key]


def _plan(header: list[str], *rows: list[str]) -> str:
    lines = [
        f"### {_sec('sub_plan')}",
        "",
        "| " + " | ".join(header) + " |",
        "|" + "---|" * len(header),
    ]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines) + "\n"


def _change_table(rows: list[tuple[str, str]]) -> str:
    cols = _lang().change_table_columns
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += [f"| {repo} | {path} | new | desc |" for repo, path in rows]
    return "\n".join(lines)


def _sub_block(n: int, repo: str, paths: list[str]) -> str:
    scope, design, files, ac = _lang().sub_design_subsections
    prefix = _lang().sub_header_prefix
    return (
        f"#### {prefix}{n}: title {n}\n\n"
        f"**{scope}**\n\nscope text {n}\n\n"
        f"**{design}**\n\ndesign text {n}\n\n"
        f"**{files}**\n\n{_change_table([(repo, p) for p in paths])}\n\n"
        f"**{ac}**\n\n- [ ] ac text {n}\n"
    )


def _parent_body(*, with_block: bool = True, repo: str = HOST) -> str:
    head = (
        "```yaml\n"
        f"target_repo: {repo}\nbase_branch: develop\n"
        "allow_paths:\n  - \"parent/**\"\n"
        "```\n\n"
    )
    body = (
        head
        + f"## {_sec('design')}\n\nparent design text\n\n"
        + f"## {_sec('acceptance_criteria')}\n\n- [ ] parent ac text\n\n"
    )
    body += _plan(
        list(_cols()),
        ["1", "First", repo, "first scope", _lang().no_deps_word],
        ["2", "Second", repo, "second scope", "#1"],
    )
    if with_block:
        body += "\n" + _sub_block(1, repo, ["src/a.py", "tests/test_a.py"])
        body += "\n" + _sub_block(2, repo, ["src/b.py"])
    return body


def _row(n: int = 1, repo: str = HOST, scope: str = "row scope") -> PlanRow:
    return PlanRow(row_num=n, title=f"title {n}", repo=repo, scope=scope, dep_raw="")


# --- 1. parse_split_plan --------------------------------------------------


def test_parse_reads_rows_with_repo_column() -> None:
    num, title, repo, scope, dep = _cols()
    body = _plan(
        [num, title, repo, scope, dep],
        ["2", "Two", f"`{OTHER}`", "s2", "#1"],
        ["1", "One", HOST, "s1", "none"],
    )
    rows, has_repo = parse_split_plan(body, parent_target_repo="fallback/x")
    assert has_repo is True
    assert [r.row_num for r in rows] == [1, 2]
    assert rows[0].repo == HOST and rows[0].title == "One" and rows[0].scope == "s1"
    assert rows[1].repo == OTHER and rows[1].dep_raw == "#1"


def test_parse_finds_columns_in_any_order() -> None:
    num, title, repo, scope, dep = _cols()
    body = _plan(
        [dep, scope, repo, title, num],
        ["#1", "sc", OTHER, "Two", "2"],
    )
    rows, has_repo = parse_split_plan(body, parent_target_repo="fallback/x")
    assert has_repo is True
    assert len(rows) == 1
    row = rows[0]
    assert (row.row_num, row.title, row.repo, row.scope, row.dep_raw) == (
        2, "Two", OTHER, "sc", "#1",
    )


def test_parse_without_repo_column_falls_back_to_parent_repo() -> None:
    num, title, _repo, scope, dep = _cols()
    body = _plan([num, title, scope, dep], ["1", "One", "s", "none"])
    rows, has_repo = parse_split_plan(body, parent_target_repo="fallback/x")
    assert has_repo is False
    assert [r.repo for r in rows] == ["fallback/x"]


@pytest.mark.parametrize("drop", [0, 1])
def test_parse_without_number_or_title_column_returns_no_rows(drop: int) -> None:
    cols = list(_cols())
    del cols[drop]
    body = _plan(cols, ["x"] * len(cols))
    rows, _has_repo = parse_split_plan(body, parent_target_repo="fallback/x")
    assert rows == []


def test_parse_non_digit_number_raises_naming_row() -> None:
    num, title, repo, scope, dep = _cols()
    body = _plan(
        [num, title, repo, scope, dep],
        ["1", "One", HOST, "s", "none"],
        ["two", "Bad", HOST, "s", "none"],
    )
    with pytest.raises(SplitPlanError) as err:
        parse_split_plan(body, parent_target_repo=HOST)
    assert len(err.value.violations) == 1
    assert "row 2" in err.value.violations[0]
    assert "Bad" in err.value.violations[0]


def test_parse_short_row_raises_naming_row() -> None:
    num, title, repo, scope, dep = _cols()
    body = _plan([num, title, repo, scope, dep], ["1"])
    with pytest.raises(SplitPlanError) as err:
        parse_split_plan(body, parent_target_repo=HOST)
    assert "row 1" in err.value.violations[0]


def test_parse_body_without_plan_section() -> None:
    body = f"## {_sec('design')}\n\nno plan here\n"
    assert parse_split_plan(body, parent_target_repo=HOST) == ([], False)


# --- 2. build_child_body / allow_paths_for_row ----------------------------


def test_allow_paths_come_from_sub_block_change_table() -> None:
    assert allow_paths_for_row(_parent_body(), _row(1)) == ["src/a.py", "tests/test_a.py"]


def test_allow_paths_empty_without_block_or_for_other_repo() -> None:
    assert allow_paths_for_row(_parent_body(with_block=False), _row(1)) == []
    assert allow_paths_for_row(_parent_body(), _row(1, repo=OTHER)) == []


def test_child_body_with_sub_block(forge: LocalForge) -> None:
    lang = _lang()
    body = build_child_body(
        parent_body=_parent_body(),
        parent_number=77,
        row=_row(1),
        resolved_dep=lang.no_deps_word,
        client=forge,
        parent_labels=[],
    )
    assert body.startswith("```yaml\n")
    head = body.split("```", 2)[1]
    assert f"target_repo: {HOST}" in head
    assert "base_branch: develop" in head
    assert '  - "src/a.py"' in head and '  - "tests/test_a.py"' in head
    assert f"{lang.parent_issue_label}: #77" in body
    scope, _design, _files, _ac = lang.sub_design_subsections
    assert f"## {scope}\nscope text 1" in body
    assert "design text 1" in body
    assert f"## {_sec('changed_files')}" in body
    assert "src/a.py" in body
    assert f"## {_sec('acceptance_criteria')}" in body
    assert "ac text 1" in body
    assert "parent design text" not in body
    assert f"## {_sec('dependencies')}\n\n{lang.no_deps_word}" in body


def test_child_body_without_block_falls_back_to_parent_sections(forge: LocalForge) -> None:
    body = build_child_body(
        parent_body=_parent_body(with_block=False),
        parent_number=77,
        row=_row(1, scope="row scope"),
        resolved_dep=_lang().no_deps_word,
        client=forge,
        parent_labels=[],
    )
    assert "parent design text" in body
    assert "parent ac text" in body
    assert "row scope" in body
    assert "allow_paths:" not in body


def test_child_body_explicit_allow_paths_override(forge: LocalForge) -> None:
    body = build_child_body(
        parent_body=_parent_body(),
        parent_number=77,
        row=_row(1),
        resolved_dep=_lang().no_deps_word,
        client=forge,
        parent_labels=[],
        allow_paths=["only/this.py"],
    )
    head = body.split("```", 2)[1]
    assert '  - "only/this.py"' in head
    assert "src/a.py\"" not in head


def test_child_body_dependency_table(forge: LocalForge) -> None:
    dep = forge.issue_create("dep issue", "dep body")
    body = build_child_body(
        parent_body=_parent_body(),
        parent_number=77,
        row=_row(2),
        resolved_dep=f"#{dep}",
        client=forge,
        parent_labels=[],
    )
    section = body.split(f"## {_sec('dependencies')}", 1)[1]
    assert _lang().dependencies_table_header.strip() in section
    assert f"#{dep}" in section
    assert "dep issue" in section


# --- 3. prevalidate_child_body --------------------------------------------


def _good_child(forge: LocalForge, *, dep: str | None = None) -> str:
    return build_child_body(
        parent_body=_parent_body(),
        parent_number=77,
        row=_row(1),
        resolved_dep=dep or _lang().no_deps_word,
        client=forge,
        parent_labels=[],
    )


def _prevalidate(forge, body, *, repo=HOST, dep=None, parent=77, supported=None):
    return prevalidate_child_body(
        body=body,
        row_repo=repo,
        parent_issue_number=parent,
        resolved_dep=dep or _lang().no_deps_word,
        client=forge,
        supported=supported if supported is not None else {HOST},
    )


def test_prevalidate_well_formed_body_passes(forge: LocalForge) -> None:
    assert _prevalidate(forge, _good_child(forge)) == []


def test_prevalidate_target_repo_differs_from_row(forge: LocalForge) -> None:
    body = _good_child(forge)
    assert _prevalidate(forge, body, repo=OTHER, supported={HOST, OTHER})


def test_prevalidate_target_repo_not_supported(forge: LocalForge) -> None:
    body = _good_child(forge)
    assert _prevalidate(forge, body, supported={OTHER})


def test_prevalidate_cjk_placeholder_allow_path(forge: LocalForge) -> None:
    body = _good_child(forge).replace('"src/a.py"', '"\u672a\u5b9a"', 1)
    assert _prevalidate(forge, body)


def test_prevalidate_change_path_not_in_allow_paths(forge: LocalForge) -> None:
    body = _good_child(forge).replace('  - "tests/test_a.py"\n', "", 1)
    failures = _prevalidate(forge, body)
    assert any("tests/test_a.py" in f for f in failures)


def test_prevalidate_dependency_on_parent(forge: LocalForge) -> None:
    parent = forge.issue_create("parent", "p")
    body = _good_child(forge, dep=f"#{parent}")
    assert _prevalidate(forge, body, dep=f"#{parent}", parent=parent)


def test_prevalidate_dependency_on_milestone_issue(forge: LocalForge) -> None:
    ms = forge.issue_create("ms", "m", labels=[get_config().milestone_label])
    body = _good_child(forge, dep=f"#{ms}")
    assert _prevalidate(forge, body, dep=f"#{ms}", parent=ms + 100)


def test_prevalidate_dependency_missing_from_section(forge: LocalForge) -> None:
    dep = forge.issue_create("dep", "d")
    body = _good_child(forge)  # built with no deps, so no section lists dep
    assert _prevalidate(forge, body, dep=f"#{dep}", parent=dep + 100)


def test_prevalidate_declared_dependency_passes(forge: LocalForge) -> None:
    dep = forge.issue_create("dep", "d")
    body = _good_child(forge, dep=f"#{dep}")
    assert _prevalidate(forge, body, dep=f"#{dep}", parent=dep + 100) == []


# --- 4. resolve_dependencies ----------------------------------------------


def _resolve(forge, dep_raw, *, rows=3, mapping=None):
    state = Sub1State()
    out = resolve_dependencies(
        dep_raw,
        table_row_count=rows,
        row_to_issue=mapping or {},
        client=forge,
        state=state,
    )
    return out, state


def test_resolve_row_reference_to_created_issue(forge: LocalForge) -> None:
    out, state = _resolve(forge, "#1", mapping={1: 501})
    assert out == "#501"
    assert len(state.resolved_logs) == 1 and "501" in state.resolved_logs[0]
    assert state.unresolved_forward_logs == [] and state.excluded_milestone_logs == []


def test_resolve_forward_reference_stays(forge: LocalForge) -> None:
    out, state = _resolve(forge, "#2", mapping={1: 501})
    assert out == "#2"
    assert len(state.unresolved_forward_logs) == 1
    assert state.resolved_logs == []


def test_resolve_drops_external_milestone_issue(forge: LocalForge) -> None:
    ms = forge.issue_create("ms", "m", labels=[get_config().milestone_label])
    out, state = _resolve(forge, f"#{ms}", rows=0)
    assert out == _lang().no_deps_word
    assert len(state.excluded_milestone_logs) == 1
    assert str(ms) in state.excluded_milestone_logs[0]


def test_resolve_keeps_external_plain_issue(forge: LocalForge) -> None:
    plain = forge.issue_create("plain", "x")
    out, state = _resolve(forge, f"#{plain}", rows=0)
    assert out == f"#{plain}"
    assert state.excluded_milestone_logs == []


@pytest.mark.parametrize("raw", ["", "   "])
def test_resolve_empty_input_is_no_deps(forge: LocalForge, raw: str) -> None:
    assert _resolve(forge, raw)[0] == _lang().no_deps_word


def test_resolve_no_deps_word_is_no_deps(forge: LocalForge) -> None:
    assert _resolve(forge, _lang().no_deps_word)[0] == _lang().no_deps_word
