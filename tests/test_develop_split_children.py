"""Behaviour tests for ``issuesmith.lines.develop.split.run``.

Covered: create and link, reuse, body polish (and its two fallbacks), the
refusals that create no child, child labels, and partial failure (a row whose
polished body fails pre-creation validation is skipped together with the rows
that depend on it).

Only the LLM process boundary is replaced (``order_runner``). The forge is the
local one under ``tmp_path``.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Callable

import pytest
from ghdag.forge import LocalForge, get_forge

from issuesmith import config as config_mod
from issuesmith import env as env_mod
from issuesmith import projection
from issuesmith.config import get_config
from issuesmith.contract import StepContext
from issuesmith.engine import OrderRun
from issuesmith.lines.develop import split
from issuesmith.projection import IssueState

_POLISHED = "POLISHED-BODY-MARKER"


def _table(columns: tuple[str, ...], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join(lines)


def _parent_body(*, design: bool = True, plan: bool = True) -> str:
    cfg = get_config()
    lang = cfg.language
    sections = cfg.sections
    repo = sorted(cfg.supported_repos)[0]
    parts = [f"```yaml\ntarget_repo: {repo}\nbase_branch: main\n```", ""]
    if design:
        parts += [f"## {sections['design']}", ""]
        for n in (1, 2):
            parts += [
                f"#### {lang.sub_header_prefix}{n}: Row {n} work",
                "",
                _table(
                    lang.change_table_columns,
                    [[repo, f"`src/pkg/mod_{n}.py`", "new", f"module {n}"]],
                ),
                "",
            ]
        if plan:
            rows = [
                [str(n), f"Row {n} work", repo, f"scope {n}", dep]
                for n, dep in ((1, lang.no_deps_word), (2, "#1"))
            ]
            parts += [
                f"### {sections['sub_plan']}",
                "",
                _table(lang.sub_plan_columns, rows),
                "",
            ]
    parts += [f"## {sections['acceptance_criteria']}", "", "- [ ] works", ""]
    return "\n".join(parts)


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


def _count(client: LocalForge) -> int:
    return len(client.list_all_issues(state="all"))


def _make_parent(
    client: LocalForge, *, labels: list[str] | None = None, **kwargs: bool
) -> int:
    if labels is None:
        labels = [get_config().milestone_label]
    return int(client.issue_create("Parent", _parent_body(**kwargs), labels=labels))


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


def _runner(
    text: str | None = _POLISHED, returncode: int = 0, reported: tuple = ()
) -> Callable[..., OrderRun]:
    def run_order(role, order, *, cwd, template):
        target = next(
            tok for tok in order.split() if tok.endswith(".md") and "issuesmith-child-" in tok
        )
        draft = Path(target).read_text(encoding="utf-8")
        # Deterministic parts are restored from the draft, so append to it.
        Path(target).write_text(draft + text + "\n" if text else "", encoding="utf-8")
        return OrderRun(returncode=returncode, stdout="", reported=reported)

    return run_order


def _bad_path_runner(role, order, *, cwd, template):
    """Polish that adds a change-table path outside allow_paths (row 1 only)."""
    target = Path(next(t for t in order.split() if "issuesmith-child-" in t))
    draft = target.read_text(encoding="utf-8")
    if "Row 1" in order:
        cfg = get_config()
        repo = sorted(cfg.supported_repos)[0]
        table = _table(
            cfg.language.change_table_columns,
            [[repo, "`src/elsewhere/other.py`", "new", "x"]],
        )
        head = f"## {cfg.sections['design']}\n"
        assert head in draft
        draft = draft.replace(head, head + "\n" + table + "\n", 1)
        target.write_text(draft, encoding="utf-8")
    return OrderRun(returncode=0, stdout="", reported=())


def _no_runner(*args, **kwargs):
    raise AssertionError("order_runner must not be called")


def _children(client: LocalForge, parent: int) -> list[dict]:
    return [
        client.issue_get(int(c["number"] if isinstance(c, dict) else c),
                         fields=["number", "title", "body", "labels"])
        for c in client.list_sub_issues(parent)
    ]


def _names(issue: dict) -> set[str]:
    return {x["name"] if isinstance(x, dict) else x for x in issue["labels"]}


def _no_template_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = (tmp_path / "issuesmith.yaml").read_text().splitlines()
    idx = next(i for i, ln in enumerate(lines) if "issuesmith.lines.develop.split" in ln)
    assert lines[idx + 1].strip().startswith("template:")
    del lines[idx + 1]
    path = tmp_path / "no_template" / "issuesmith.yaml"
    path.parent.mkdir()
    path.write_text("\n".join(lines) + "\n")
    monkeypatch.setenv(env_mod.CONFIG, str(path))
    config_mod.reset_config_cache()


def test_creates_and_links_one_child_per_row(forge, tmp_path) -> None:
    parent = _make_parent(forge)
    _write_template()
    before = _count(forge)

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_runner())

    assert result.status == "done"
    assert _count(forge) == before + 2
    titles = sorted(c["title"] for c in _children(forge, parent))
    assert titles == ["Row 1 work", "Row 2 work"]


def test_second_run_reuses_children(forge, tmp_path) -> None:
    parent = _make_parent(forge)
    _write_template()
    split.run(_ctx(parent, tmp_path), _step(), order_runner=_runner())
    after_first = _count(forge)

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_no_runner)

    assert result.status == "done"
    assert _count(forge) == after_first
    assert len(_children(forge, parent)) == 2


def test_polished_body_is_used(forge, tmp_path) -> None:
    parent = _make_parent(forge)
    _write_template()

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_runner())

    assert result.status == "done"
    assert all(_POLISHED in c["body"] for c in _children(forge, parent))


@pytest.mark.parametrize(
    "runner",
    [_runner(returncode=1), _runner(reported=("oops",)), _runner(text=None)],
    ids=["nonzero", "reported", "empty"],
)
def test_polish_fallback_keeps_draft_body(forge, tmp_path, runner) -> None:
    parent = _make_parent(forge)
    _write_template()

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=runner)

    assert result.status == "done"
    children = _children(forge, parent)
    assert len(children) == 2
    assert all(_POLISHED not in c["body"] and c["body"].strip() for c in children)


def test_no_template_skips_polish(forge, tmp_path, monkeypatch) -> None:
    _no_template_config(tmp_path, monkeypatch)
    assert get_config().steps["split"].template is None
    parent = _make_parent(forge)

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_no_runner)

    assert result.status == "done"
    assert len(_children(forge, parent)) == 2


def _refused(forge, parent, tmp_path, rule_id, step=None) -> None:
    before = _count(forge)
    result = split.run(_ctx(parent, tmp_path), step or _step(), order_runner=_no_runner)
    assert result.status == "andon"
    assert result.andon.rule_id == rule_id
    assert _count(forge) == before


def test_refuses_parent_without_milestone_label(forge, tmp_path) -> None:
    _write_template()
    parent = _make_parent(forge, labels=[])
    _refused(forge, parent, tmp_path, "split.not_milestone")


@pytest.mark.parametrize("kwargs", [{"plan": False}, {"design": False}])
def test_refuses_missing_plan(forge, tmp_path, kwargs) -> None:
    _write_template()
    parent = _make_parent(forge, **kwargs)
    _refused(forge, parent, tmp_path, "split.plan_invalid")


def test_refuses_malformed_plan_table(forge, tmp_path) -> None:
    _write_template()
    body = _parent_body().replace("Row 1 work | ", "", 1)
    lines = [ln for ln in body.splitlines()]
    sep = get_config().sections["sub_plan"]
    idx = next(i for i, ln in enumerate(lines) if sep in ln)
    lines[idx + 2] = "not a table"
    parent = int(forge.issue_create("Parent", "\n".join(lines), labels=[get_config().milestone_label]))
    _refused(forge, parent, tmp_path, "split.plan_invalid")


def test_refuses_missing_template_file(forge, tmp_path) -> None:
    parent = _make_parent(forge)
    _refused(forge, parent, tmp_path, "split.misconfigured")


def test_refuses_template_with_unknown_variable(forge, tmp_path) -> None:
    _write_template("$child_body_file $not_allowed\n")
    parent = _make_parent(forge)
    before = _count(forge)

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_runner())

    assert result.status == "andon"
    assert result.andon.rule_id == "split.misconfigured"
    assert _count(forge) == before


def test_refuses_step_not_held_in_settings(forge, tmp_path) -> None:
    _write_template()
    parent = _make_parent(forge)
    _refused(forge, parent, tmp_path, "split.misconfigured", dataclasses.replace(_step()))


def test_child_labels_come_from_config_and_parent(forge, tmp_path) -> None:
    cfg = get_config()
    parent = _make_parent(forge, labels=[cfg.milestone_label, "scope:extra", "unrelated"])
    _write_template()

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_runner())

    assert result.status == "done"
    phases = {cfg.design_phase().name: "done"}
    expected = set(projection.project(IssueState(phases=phases), cfg)) | {"scope:extra"}
    children = _children(forge, parent)
    assert len(children) == 2
    for child in children:
        labels = _names(child)
        assert expected <= labels
        assert cfg.milestone_label not in labels
        assert "unrelated" not in labels


def test_failed_row_skips_its_dependants(forge, tmp_path) -> None:
    parent = _make_parent(forge)
    _write_template()
    before = _count(forge)

    result = split.run(_ctx(parent, tmp_path), _step(), order_runner=_bad_path_runner)

    assert result.status == "andon"
    assert result.andon.rule_id == "split.children_failed"
    assert _count(forge) == before
