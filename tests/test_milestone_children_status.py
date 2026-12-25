"""Behaviour tests for child validation, chain status, linking and consolidation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ghdag.forge import LocalForge

from issuesmith.config import get_config
from issuesmith.milestone import (
    link_sub_issue,
    milestone_consolidate,
    milestone_status,
    validate_children,
)
from issuesmith.queue_store import QueueStore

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


@pytest.fixture
def store(tmp_path: Path) -> QueueStore:
    queue = tmp_path / "queue.jsonl"
    queue.write_text("", encoding="utf-8")
    return QueueStore(
        queue_path=queue, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock"
    )


def _lang():
    return get_config().language


def _label(phase: str, suffix: str = "done") -> str:
    return f"{get_config().label_namespace}:{phase}-{suffix}"


def _design_done() -> str:
    return _label(get_config().design_phase().name)


def _split_done() -> str:
    return _label(get_config().split_phase().name)


def _plan_table(rows: list[tuple[int, str, str]]) -> str:
    cols = _lang().sub_plan_columns
    lines = [
        f"### {_lang().sections['sub_plan']}",
        "",
        "| " + " | ".join(cols) + " |",
        "|" + "---|" * len(cols),
    ]
    for num, title, repo in rows:
        lines.append(f"| {num} | {title} | {repo} | scope | {_lang().no_deps_word} |")
    return "\n".join(lines) + "\n"


def _parent_body() -> str:
    return (
        f"```yaml\ntarget_repo: {HOST}\n```\n\n"
        + _plan_table([(1, "First", HOST), (2, "Second", HOST)])
    )


def _child_body(
    *,
    repo: str = HOST,
    allow: tuple[str, ...] = ("src/a.py",),
    paths: tuple[str, ...] = ("src/a.py",),
    dep_issue: int | None = None,
) -> str:
    cols = _lang().change_table_columns
    allow_lines = "".join(f'  - "{p}"\n' for p in allow)
    rows = "".join(f"| {repo} | {p} | new | d |\n" for p in paths)
    body = (
        f"```yaml\ntarget_repo: {repo}\nallow_paths:\n{allow_lines}```\n\n"
        f"## {_lang().sections['changed_files']}\n\n"
        f"| {' | '.join(cols)} |\n|{'---|' * len(cols)}\n{rows}"
    )
    if dep_issue is not None:
        body += (
            f"\n## {_lang().sections['dependencies']}\n\n"
            f"{_lang().dependencies_table_header.strip()}\n"
            f"|---|---|---|\n| 1 | #{dep_issue} (dep) | OPEN |\n"
        )
    return body


def _get(forge: LocalForge, number: int) -> dict:
    return forge.issue_get(number)


def _validate(forge, parent_body, *children: tuple[str, str, list[str]]):
    parent = forge.issue_create("parent", parent_body)
    nums = [forge.issue_create(t, b, labels=labels) for t, b, labels in children]
    result = validate_children(
        _get(forge, parent), [_get(forge, n) for n in nums], client=forge
    )
    return result


# --- 5. validate_children -------------------------------------------------


def test_validate_passes_for_well_formed_child(forge: LocalForge) -> None:
    result = _validate(forge, _parent_body(), ("First", _child_body(), [_design_done()]))
    assert result.passed is True
    assert len(result.results) == 1
    assert result.results[0].passed is True
    assert result.results[0].failures == []


def test_validate_one_result_per_child(forge: LocalForge) -> None:
    result = _validate(
        forge,
        _parent_body(),
        ("First", _child_body(), [_design_done()]),
        ("Second", _child_body(), [_design_done()]),
    )
    assert len(result.results) == 2
    assert [r.issue for r in result.results] == sorted(r.issue for r in result.results)


def test_validate_flags_target_repo_not_matching_plan_row(forge: LocalForge) -> None:
    result = _validate(
        forge, _parent_body(), ("First", _child_body(repo=OTHER), [_design_done()])
    )
    assert result.passed is False
    assert result.results[0].passed is False
    assert result.results[0].failures


def test_validate_flags_change_path_outside_allow_paths(forge: LocalForge) -> None:
    body = _child_body(allow=("src/a.py",), paths=("src/a.py", "src/extra.py"))
    result = _validate(forge, _parent_body(), ("First", body, [_design_done()]))
    item = result.results[0]
    assert item.passed is False
    assert any("src/extra.py" in f for f in item.failures)


def test_validate_flags_missing_dependency(forge: LocalForge) -> None:
    body = _child_body(dep_issue=99999)
    result = _validate(forge, _parent_body(), ("First", body, [_design_done()]))
    item = result.results[0]
    assert item.passed is False
    assert any("99999" in f for f in item.failures)


def test_validate_accepts_existing_dependency(forge: LocalForge) -> None:
    dep = forge.issue_create("dep", "d")
    body = _child_body(dep_issue=dep)
    result = _validate(forge, _parent_body(), ("First", body, [_design_done()]))
    assert result.results[0].failures == []


def test_validate_flags_missing_design_done_label(forge: LocalForge) -> None:
    result = _validate(forge, _parent_body(), ("First", _child_body(), []))
    item = result.results[0]
    assert item.passed is False
    assert any(_design_done() in f for f in item.failures)


def test_validate_empty_children_does_not_pass(forge: LocalForge) -> None:
    parent = forge.issue_create("parent", _parent_body())
    result = validate_children(_get(forge, parent), [], client=forge)
    assert result.results == []
    assert result.passed is False


# --- 6. milestone_status --------------------------------------------------


def _parent(forge: LocalForge, *, labels: list[str]) -> int:
    return forge.issue_create(
        "parent", _parent_body(), labels=[get_config().milestone_label, *labels]
    )


def _child(forge: LocalForge, parent: int, body: str, title: str = "child") -> int:
    num = forge.issue_create(title, body, labels=[_design_done()])
    assert forge.add_sub_issue(parent, _get(forge, num)["id"])
    return num


def _next_line(forge, store, parent, capsys) -> str:
    assert milestone_status(parent, as_json=True, client=forge, store=store) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["parent"] == parent
    return payload["next"]


def test_status_halted_chain(forge, store, capsys) -> None:
    parent = _parent(forge, labels=[_split_done()])
    store.update_milestone_chain(parent, {"stage": "halted", "halted_reason": "boom reason"})
    line = _next_line(forge, store, parent, capsys)
    assert "halted (boom reason)" in line


def test_status_text_output_carries_waiting_line(forge, store, capsys) -> None:
    parent = _parent(forge, labels=[_split_done()])
    store.update_milestone_chain(parent, {"stage": "halted", "halted_reason": "boom reason"})
    assert milestone_status(parent, client=forge, store=store) == 0
    out = capsys.readouterr().out
    assert f"#{parent}" in out
    assert "halted (boom reason)" in out
    assert "halted_reason: boom reason" in out


def test_status_waits_for_split_phase(forge, store, capsys) -> None:
    parent = _parent(forge, labels=[])
    line = _next_line(forge, store, parent, capsys)
    assert get_config().split_phase().name in line
    assert "waiting" in line


def test_status_waits_for_open_dependencies(forge, store, capsys) -> None:
    parent = _parent(forge, labels=[_split_done()])
    dep = forge.issue_create("open dep", "d")
    child = _child(forge, parent, _child_body(dep_issue=dep))
    line = _next_line(forge, store, parent, capsys)
    assert "waiting for deps" in line
    assert f"#{child}" in line


def test_status_ready_to_enqueue_implementation(forge, store, capsys) -> None:
    parent = _parent(forge, labels=[_split_done()])
    child = _child(forge, parent, _child_body())
    line = _next_line(forge, store, parent, capsys)
    assert "ready to enqueue" in line
    assert get_config().implementation_phase().name in line
    assert f"#{child}" in line


def test_status_json_lists_children(forge, store, capsys) -> None:
    parent = _parent(forge, labels=[_split_done()])
    child = _child(forge, parent, _child_body(), title="kid")
    assert milestone_status(parent, as_json=True, client=forge, store=store) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [c["number"] for c in payload["children"]] == [child]
    assert payload["children"][0]["target_repo"] == HOST
    assert payload["children"][0]["deps_ok"] is True


def test_status_text_lists_children_table(forge, store, capsys) -> None:
    parent = _parent(forge, labels=[_split_done()])
    child = _child(forge, parent, _child_body(), title="kid")
    assert milestone_status(parent, client=forge, store=store) == 0
    out = capsys.readouterr().out
    assert str(child) in out and "kid" in out and HOST in out


def test_status_fetch_failure_returns_nonzero(forge, store) -> None:
    assert milestone_status(999999, client=forge, store=store) != 0


# --- 7. link_sub_issue / milestone_consolidate ----------------------------


def test_link_sub_issue_links_child(forge: LocalForge) -> None:
    parent = forge.issue_create("parent", "p")
    child = forge.issue_create("child", "c")
    assert link_sub_issue(forge, parent, child) is True
    assert [i["number"] for i in forge.list_sub_issues(parent)] == [child]


def test_link_sub_issue_false_when_client_lacks_add_sub_issue(forge: LocalForge) -> None:
    child = forge.issue_create("child", "c")

    class NoSubIssueClient:
        def issue_get(self, number, fields=None):
            return forge.issue_get(number, fields=fields)

    assert link_sub_issue(NoSubIssueClient(), 1, child) is False  # type: ignore[arg-type]


def test_link_sub_issue_false_when_child_missing(forge: LocalForge) -> None:
    parent = forge.issue_create("parent", "p")
    assert link_sub_issue(forge, parent, 999999) is False
    assert forge.list_sub_issues(parent) == []


def test_consolidate_marks_child_rejected_and_closed(forge: LocalForge) -> None:
    child = forge.issue_create("child", "c")
    into = forge.issue_create("sibling", "s")
    assert milestone_consolidate(child, into, client=forge) == 0
    comments = forge.get_issue_comments(child)
    assert len(comments) == 1
    assert "consolidated-into" in comments[0]["body"]
    assert f"#{into}" in comments[0]["body"]
    issue = _get(forge, child)
    assert f"{get_config().label_namespace}:rejected" in [l["name"] for l in issue["labels"]]
    assert str(issue["state"]).upper() == "CLOSED"


def test_consolidate_twice_keeps_single_comment(forge: LocalForge) -> None:
    child = forge.issue_create("child", "c")
    into = forge.issue_create("sibling", "s")
    assert milestone_consolidate(child, into, client=forge) == 0
    assert milestone_consolidate(child, into, client=forge) == 0
    assert len(forge.get_issue_comments(child)) == 1


def test_consolidate_into_itself_is_rejected(forge: LocalForge) -> None:
    child = forge.issue_create("child", "c")
    assert milestone_consolidate(child, child, client=forge) != 0
    assert forge.get_issue_comments(child) == []
    assert str(_get(forge, child)["state"]).upper() == "OPEN"
