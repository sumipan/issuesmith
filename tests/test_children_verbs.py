"""Behaviour tests for ``issuesmith.verbs.children`` using a local forge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from ghdag.forge import LocalForge

from issuesmith.body_editor import get_section, split_h2_sections
from issuesmith.config import get_config
from issuesmith.contract import parse_frontmatter_fields
from issuesmith.verbs.children import (
    ChildPlanError,
    create_child,
    plan_children,
    widen_allow_paths,
)


class _HttpForge(LocalForge):
    """LocalForge plus the raw milestone query (fakes only the HTTP boundary)."""

    def api_request(self, path: str, **kwargs: Any) -> Any:
        assert "milestone=" in path
        number = int(path.split("milestone=")[1].split("&")[0])
        return [
            issue
            for issue in self.list_all_issues(state="all")
            if (issue.get("milestone") or {}).get("number") == number
        ]


@pytest.fixture
def forge(tmp_path: Path, tmp_config: Path) -> _HttpForge:
    client = _HttpForge(tmp_path / "forge")
    # Resolved dependency refs need three digits; start real issues past 99.
    while client.issue_create("filler", "") < 99:
        pass
    return client


def _row_file(n: int) -> str:
    return f"src/pkg/mod_{n}.py"


def _row_title(n: int) -> str:
    return f"Row {n} work"


def _table(columns: tuple[str, ...], rows: list[list[str]]) -> str:
    lines = [
        "| " + " | ".join(columns) + " |",
        "|" + "---|" * len(columns),
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join(lines)


def _parent_body(
    *,
    design: bool = True,
    plan: bool = True,
    plan_order: tuple[int, ...] = (1, 2),
    deps: dict[int, str] | None = None,
) -> str:
    cfg = get_config()
    lang = cfg.language
    sections = cfg.sections
    repo = sorted(cfg.supported_repos)[0]
    parts = [f"```yaml\ntarget_repo: {repo}\nbase_branch: main\n```", ""]
    if design:
        parts += [f"## {sections['design']}", ""]
        for n in (1, 2):
            parts += [
                f"#### {lang.sub_header_prefix}{n}: {_row_title(n)}",
                "",
                _table(
                    lang.change_table_columns,
                    [[repo, f"`{_row_file(n)}`", "new", f"module {n}"]],
                ),
                "",
            ]
        if plan:
            row_deps = deps or {1: lang.no_deps_word, 2: "#1"}
            rows = [
                [str(n), _row_title(n), repo, f"scope {n}", row_deps[n]]
                for n in plan_order
            ]
            parts += [
                f"### {sections['sub_plan']}",
                "",
                _table(lang.sub_plan_columns, rows),
                "",
            ]
    parts += [f"## {sections['acceptance_criteria']}", "", "- [ ] works", ""]
    return "\n".join(parts)


def _make_parent(forge: LocalForge, **kwargs: Any) -> int:
    label = get_config().milestone_label
    return int(forge.issue_create("Parent", _parent_body(**kwargs), labels=[label]))


def _entry(forge: LocalForge, parent: int, row: int):
    plan = plan_children(forge, parent, repo=sorted(get_config().supported_repos)[0])
    return next(e for e in plan.entries if e.row_number == row)


def _repo() -> str:
    return sorted(get_config().supported_repos)[0]


def test_plan_orders_entries_by_dependency(forge: LocalForge) -> None:
    parent = _make_parent(
        forge,
        deps={1: "#2", 2: get_config().language.no_deps_word},
    )
    plan = plan_children(forge, parent, repo=_repo())

    assert [e.row_number for e in plan.entries] == [2, 1]
    first, second = plan.entries
    assert first.depends_on_rows == ()
    assert second.depends_on_rows == (2,)
    assert first.allow_paths == (_row_file(2),)
    assert second.allow_paths == (_row_file(1),)
    assert plan.milestone_number is not None
    assert forge.issue_get(parent, fields=["milestone"])["milestone"]["number"] == (
        plan.milestone_number
    )


@pytest.mark.parametrize("missing", ["design", "plan"])
def test_plan_refuses_parent_failing_gate(forge: LocalForge, missing: str) -> None:
    kwargs = {"design": False} if missing == "design" else {"plan": False}
    parent = _make_parent(forge, **kwargs)
    before = len(forge.list_all_issues(state="all"))

    with pytest.raises(ChildPlanError) as exc:
        plan_children(forge, parent, repo=_repo())

    assert exc.value.violations
    if missing == "design":
        heading = get_config().sections["design"]
        assert any(heading in v for v in exc.value.violations)
    assert len(forge.list_all_issues(state="all")) == before


def test_create_child_creates_then_reuses_existing(forge: LocalForge) -> None:
    parent = _make_parent(forge)
    milestone = plan_children(forge, parent, repo=_repo()).milestone_number

    number = create_child(forge, parent, _entry(forge, parent, 1))

    child = forge.issue_get(number)
    assert child["milestone"]["number"] == milestone
    assert number in [i["number"] for i in forge.list_sub_issues(parent)]
    count = len(forge.list_all_issues(state="all"))

    again = create_child(forge, parent, _entry(forge, parent, 1))

    assert again == number
    assert len(forge.list_all_issues(state="all")) == count


def test_create_child_links_reused_unlinked_child(forge: LocalForge) -> None:
    parent = _make_parent(forge)
    milestone = plan_children(forge, parent, repo=_repo()).milestone_number
    other = int(forge.issue_create(_row_title(1), "stray", milestone=milestone))
    assert other not in [i["number"] for i in forge.list_sub_issues(parent)]

    got = create_child(forge, parent, _entry(forge, parent, 1))

    assert got == other
    assert other in [i["number"] for i in forge.list_sub_issues(parent)]


def test_create_child_restores_yaml_and_dependencies_from_draft(
    forge: LocalForge,
) -> None:
    parent = _make_parent(forge)
    create_child(forge, parent, _entry(forge, parent, 1))
    entry = _entry(forge, parent, 2)
    dep_heading = get_config().sections["dependencies"]
    design_heading = get_config().sections["design"]

    edited = entry.draft_body.replace(_row_file(2), "src/elsewhere.py")
    edited = edited.replace(f"## {design_heading}", f"## {design_heading}\n\npolished prose", 1)
    dep_section = dict((h.rstrip(), s) for h, s in split_h2_sections(edited))[
        f"## {dep_heading}"
    ]
    edited = edited.replace(dep_section, f"## {dep_heading}\n\nedited dependencies\n")
    assert parse_frontmatter_fields(edited)["allow_paths"] != [_row_file(2)]

    number = create_child(forge, parent, entry, body=edited)

    created = str(forge.issue_get(number)["body"])
    assert parse_frontmatter_fields(created) == parse_frontmatter_fields(entry.draft_body)
    assert get_section(created, dep_heading) == get_section(entry.draft_body, dep_heading)
    assert "edited dependencies" not in created
    assert "polished prose" in created


def test_widen_allow_paths_is_idempotent(forge: LocalForge) -> None:
    parent = _make_parent(forge)
    number = create_child(forge, parent, _entry(forge, parent, 1))
    extra = "docs/extra.md"
    updates: list[int] = []
    original = forge.issue_update

    def counting_update(num: int, *args: Any, **kwargs: Any) -> Any:
        updates.append(num)
        return original(num, *args, **kwargs)

    forge.issue_update = counting_update  # type: ignore[method-assign]

    assert widen_allow_paths(forge, number, [extra]) is True
    body = str(forge.issue_get(number)["body"])
    paths = parse_frontmatter_fields(body)["allow_paths"]
    assert paths == [_row_file(1), extra]

    updates.clear()
    assert widen_allow_paths(forge, number, [extra]) is True
    assert str(forge.issue_get(number)["body"]) == body
    assert updates == []


def test_widen_allow_paths_rejects_empty_input(forge: LocalForge) -> None:
    parent = _make_parent(forge)
    assert widen_allow_paths(forge, parent, []) is False
    blank = int(forge.issue_create("Blank", ""))
    assert widen_allow_paths(forge, blank, ["a.py"]) is False


def test_existing_child_found_through_sub_issue_link(forge: LocalForge) -> None:
    parent = _make_parent(forge)
    other = int(forge.issue_create(_row_title(1), "stray"))
    forge.add_sub_issue(parent, other)

    assert _entry(forge, parent, 1).existing == other
    assert _entry(forge, parent, 2).existing is None


def test_existing_child_found_through_milestone_without_link(
    forge: LocalForge,
) -> None:
    parent = _make_parent(forge)
    milestone = plan_children(forge, parent, repo=_repo()).milestone_number
    other = int(forge.issue_create(_row_title(1), "stray", milestone=milestone))

    assert _entry(forge, parent, 1).existing == other
