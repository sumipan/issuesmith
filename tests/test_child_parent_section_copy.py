"""A ``#### Sub N`` block that names a parent section gets that section in the child.

Covered: the reference parser, the section resolver, the child body, the order
the implementation step renders for that child, the polish step that rewrites or
drops the copied block, and a plan that names a section the parent lacks.

Only the LLM process boundary is replaced (``order_runner``). The forge is the
local one under ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ghdag.forge import LocalForge, get_forge

from issuesmith import config as config_mod
from issuesmith.config import get_config
from issuesmith.contract import StepContext
from issuesmith.engine import OrderRun
from issuesmith.lines.develop import implement, split
from issuesmith.milestone import (
    parent_section_refs,
    resolve_parent_section,
)

_SECTION_TEXT = "The shared contract: every worker returns a Result."

def _table(columns: tuple[str, ...], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join(lines)


def _count(client: LocalForge) -> int:
    return len(client.list_all_issues(state="all"))


def _ctx(parent: int, tmp_path: Path) -> StepContext:
    return StepContext(
        issue_number=str(parent),
        base_branch="main",
        handler_name="split",
        is_cross_repo="false",
        target_clone_path="",
        source="",
        workflow_name="develop",
        worktree_path=str(tmp_path),
    )


def _step():
    return get_config().steps["split"]


def _write_template(content: str = "Row $row_number -> $child_body_file\n") -> None:
    path = get_config().paths.template_dir / _step().template
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _no_runner(*args, **kwargs):
    raise AssertionError("order_runner must not be called")


def _children(client: LocalForge, parent: int) -> list[dict]:
    return [
        client.issue_get(
            int(c["number"] if isinstance(c, dict) else c),
            fields=["number", "title", "body", "labels"],
        )
        for c in client.list_sub_issues(parent)
    ]


@pytest.fixture
def forge(tmp_path: Path, tmp_config: Path, monkeypatch: pytest.MonkeyPatch) -> LocalForge:
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))
    config_mod.reset_config_cache()
    client = get_forge()
    # Resolved dependency refs need three digits; start real issues past 99.
    while client.issue_create("filler", "") < 99:
        pass
    return client


def _parent_body(*, ref: str = "Shared contract", heading: str = "Shared contract") -> str:
    cfg = get_config()
    lang = cfg.language
    sections = cfg.sections
    repo = sorted(cfg.supported_repos)[0]
    label = lang.parent_issue_label
    parts = [f"```yaml\ntarget_repo: {repo}\nbase_branch: main\n```", ""]
    parts += [f"## {sections['design']}", ""]
    for n in (1, 2):
        parts += [
            f"#### {lang.sub_header_prefix}{n}: Row {n} work",
            "",
            f'See {label} § "{ref}" for the contract.' if n == 1 else "Independent.",
            "",
            _table(
                lang.change_table_columns,
                [[repo, f"`src/pkg/mod_{n}.py`", "new", f"module {n}"]],
            ),
            "",
        ]
    parts += [f"### {heading}", "", _SECTION_TEXT, "", "#### Detail", "", "more detail", ""]
    rows = [
        [str(n), f"Row {n} work", repo, f"scope {n}", dep]
        for n, dep in ((1, lang.no_deps_word), (2, "#1"))
    ]
    parts += [
        f"### {sections['sub_plan']}",
        "",
        _table(lang.sub_plan_columns, rows),
        "",
        f"## {sections['acceptance_criteria']}",
        "",
        "- [ ] works",
        "",
    ]
    return "\n".join(parts)


def _make_parent(client, **kwargs: str) -> int:
    return int(
        client.issue_create(
            "Parent", _parent_body(**kwargs), labels=[get_config().milestone_label]
        )
    )


def _row1(forge_, parent: int) -> dict:
    return next(c for c in _children(forge_, parent) if c["title"] == "Row 1 work")


def _render(body: str, tmp_path: Path) -> str:
    cfg = get_config()
    step = cfg.steps["implement"]
    template = cfg.paths.template_dir / step.template
    template.parent.mkdir(parents=True, exist_ok=True)
    if not template.exists():
        template.write_text("Order:\n$issue_body\n", encoding="utf-8")
    order, _path, error = implement._render_order(_ctx(1, tmp_path), step, body)
    assert error is None
    assert order is not None
    return order


def test_refs_in_order_without_duplicates_and_not_in_fences(tmp_config) -> None:
    label = get_config().language.parent_issue_label
    block = (
        f'{label} § "B" and {label} § "A" and {label} § "B"\n'
        f'```\n{label} § "Fenced"\n```\n'
    )
    assert parent_section_refs(block) == ["B", "A"]


def test_resolver_reports_missing_ambiguous_and_sub_blocks(tmp_config) -> None:
    lang = get_config().language
    body = (
        "## Alpha\n\ntext\n\n### Dup\n\nx\n\n### Dup\n\ny\n\n"
        f"### Holder\n\n#### {lang.sub_header_prefix}1: t\n\nz\n"
    )
    assert resolve_parent_section(body, "Nope") == (None, "not found")
    assert resolve_parent_section(body, "Dup") == (None, "is ambiguous")
    assert resolve_parent_section(body, "Holder") == (None, "contains sub blocks")
    assert resolve_parent_section(body, "Alpha") == (None, "contains sub blocks")
    text, reason = resolve_parent_section("## Alpha\n\ntext\n\n## Beta\n", "Alpha")
    assert reason == "" and text == "text"


def test_child_order_contains_parent_section(forge, tmp_path) -> None:
    parent = _make_parent(forge)
    _write_template()

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_no_runner_polish())

    assert result.status == "done"
    row1 = _row1(forge, parent)
    order = _render(row1["body"], tmp_path)
    assert _SECTION_TEXT in order
    assert "##### Detail" in order  # headings demoted by one level
    assert "issuesmith:parent-section:begin" in order
    row2 = next(c for c in _children(forge, parent) if c["title"] == "Row 2 work")
    assert _SECTION_TEXT not in row2["body"]


def _no_runner_polish():
    # No template is written for this test's runner use; polish is a no-op.
    def run_order(role, order, *, cwd, template):
        return OrderRun(returncode=0, stdout="", reported=())

    return run_order


@pytest.mark.parametrize("mode", ["drop", "rewrite", "duplicate"])
def test_polish_that_rewrites_or_drops_block_keeps_section(forge, tmp_path, mode) -> None:
    parent = _make_parent(forge)
    _write_template()

    def run_order(role, order, *, cwd, template):
        target = Path(
            next(t for t in order.split() if "issuesmith-child-" in t and t.endswith(".md"))
        )
        draft = target.read_text(encoding="utf-8")
        if "Row 1" in order:
            begin = "<!-- issuesmith:parent-section:begin -->"
            end = "<!-- issuesmith:parent-section:end -->"
            start = draft.index(begin)
            stop = draft.index(end) + len(end)
            if mode == "drop":
                draft = draft[:start] + draft[stop:]
            elif mode == "rewrite":
                draft = draft[:start] + begin + "\nREWRITTEN\n" + end + draft[stop:]
            else:
                draft = draft + "\n" + draft[start:stop] + "\n"
            target.write_text(draft, encoding="utf-8")
        return OrderRun(returncode=0, stdout="", reported=())

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=run_order)

    assert result.status == "done"
    body = _row1(forge, parent)["body"]
    assert body.count(_SECTION_TEXT) == 1
    assert body.count("issuesmith:parent-section:begin") == 1
    assert "REWRITTEN" not in body
    assert _SECTION_TEXT in _render(body, tmp_path)


def test_missing_parent_section_blocks_split(forge, tmp_path) -> None:
    parent = _make_parent(forge, ref="Absent", heading="Shared contract")
    _write_template()
    before = _count(forge)

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_no_runner)

    assert result.status == "andon"
    assert result.andon.rule_id == "split.plan_invalid"
    assert 'parent section "Absent" not found' in result.andon.summary
    assert _count(forge) == before
