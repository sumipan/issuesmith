"""Milestone chain progress, halting, child listing, child bodies and SUB1 binding.

The forge is ghdag's ``LocalForge``; only the raw REST boundary (milestone and
label listing) is faked. Labels, headings and namespaces come from the config.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from ghdag.forge import GitHubApiError, LocalForge

from issuesmith.config import get_config
from issuesmith.contract import parse_frontmatter_fields
from issuesmith.milestone import (
    PlanRow,
    advance_milestone_chains,
    build_child_body,
    ensure_sub1_binding,
    milestone_consolidate,
    milestone_resume,
    parse_split_plan,
    validate_children,
)
from issuesmith.queue_store import QueueStore

PR_NUMBER = 5000


class _Forge(LocalForge):
    """LocalForge plus the raw REST listing; flags make single API calls fail.

    Only HTTP-level behaviour is faked (raw REST, link and listing endpoints).
    """

    link = "ok"  # "ok" | "fail" | "duplicate" (HTTP 422)
    rest = "ok"  # "ok" | "down" | "scalar" (200 with a non-list body)
    paginate = True
    sub_issues = True
    flaky_comments = False
    fail_issue_get_once: int | None = None  # next issue_get(n) raises a 502

    def api_request(self, path: str, **kwargs: Any) -> Any:
        if self.rest == "down" or (kwargs.get("paginate") and not self.paginate):
            raise RuntimeError("HTTP unavailable")
        if self.rest == "scalar":
            return {}
        query = dict(p.split("=", 1) for p in path.split("?", 1)[1].split("&"))
        issues = self.list_all_issues(state="all")
        if "milestone" in query:
            found = [i for i in issues if (i.get("milestone") or {}).get("number") == int(query["milestone"])]
        else:
            found = [i for i in issues if query["labels"] in [x["name"] for x in i.get("labels", [])]]
            found = [i for i in found if query["state"] == "all" or i["state"] == query["state"]]
        # The issues endpoint also returns pull requests (and the odd junk row).
        return [*found, {"number": PR_NUMBER, "pull_request": {"url": "x"}}, "junk"]

    def add_sub_issue(self, parent_number: int, child_id: int) -> Any:
        if self.link != "ok":
            err = RuntimeError("sub-issue API error")
            err.status_code = 422 if self.link == "duplicate" else 500  # type: ignore[attr-defined]
            raise err
        return super().add_sub_issue(parent_number, child_id)

    def list_sub_issues(self, parent_number: int) -> Any:
        if not self.sub_issues:
            raise RuntimeError("sub-issue API unavailable")
        return super().list_sub_issues(parent_number)

    def issue_get(self, number: int, *args: Any, **kwargs: Any) -> Any:
        if self.fail_issue_get_once == number:
            self.fail_issue_get_once = None
            raise GitHubApiError("Bad Gateway", status_code=502)
        return super().issue_get(number, *args, **kwargs)

    def get_issue_comments(self, number: int) -> Any:
        if self.flaky_comments:
            self.flaky_comments = False  # fail the first listing only
            raise RuntimeError("comments unavailable")
        return super().get_issue_comments(number)


@pytest.fixture(autouse=True)
def _config(tmp_config: Path) -> None:
    """Every test reads the bundled config copy (chain enabled)."""


def _make_forge(tmp_path: Path, *, filler: bool = True, **flags: Any) -> _Forge:
    forge = _Forge(tmp_path / "forge")
    for name, value in flags.items():
        setattr(forge, name, value)
    # Kept only for existing tests; new tests pass filler=False so numbers start at 1.
    while filler and forge.issue_create("filler", "") < 99:
        pass
    return forge


@pytest.fixture
def forge(tmp_path: Path) -> _Forge:
    return _make_forge(tmp_path)


@pytest.fixture
def store(tmp_path: Path) -> QueueStore:
    queue = tmp_path / "queue.jsonl"
    queue.write_text("", encoding="utf-8")
    return QueueStore(queue_path=queue, state_path=tmp_path / "state.json", lock_path=tmp_path / "queue.lock")


# --- config-derived names ---------------------------------------------------


def _repo() -> str:
    return sorted(get_config().supported_repos)[0]


def _other_repo() -> str:
    return ([r for r in sorted(get_config().supported_repos) if r != _repo()] or ["example/other"])[0]


def _phases() -> tuple[str, str, str]:
    cfg = get_config()
    return cfg.design_phase().name, cfg.split_phase().name, cfg.implementation_phase().name


def _done(phase: str) -> str:
    return get_config().phase_labels(phase)[2]


# --- bodies -----------------------------------------------------------------


def _table(columns: tuple[str, ...], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


def _parent_body(*, with_repo: bool = True, extra_yaml: str = "", impact: str = "") -> str:
    lang = get_config().language
    sec = get_config().sections
    scope, design, files, ac = lang.sub_design_subsections
    parts = [f"```yaml\ntarget_repo: {_repo()}\nbase_branch: main\n{extra_yaml}```", ""]
    if impact:
        parts += [f"## {sec['impact_survey']}", "", impact, ""]
    parts += [f"## {sec['design']}", "", "parent design prose", ""]
    for n in (1, 2):
        parts += [
            f"#### {lang.sub_header_prefix}{n}: Row {n}",
            "",
            f"**{scope}**\n\nscope text {n}\n",
            f"**{design}**\n\ndesign text {n}\n",
            f"**{files}**\n",
            _table(lang.change_table_columns, [[_repo(), f"src/mod_{n}.py", "new", "d"]]),
            "",
            f"**{ac}**\n\n- [ ] ac text {n}\n",
        ]
    cols = list(lang.sub_plan_columns)
    rows = [
        ["1", "Row 1", _repo(), "scope 1", lang.no_deps_word],
        ["2", "Row 2", _repo(), "scope 2", lang.no_deps_word],
    ]
    if not with_repo:
        del cols[2]
        rows = [r[:2] + r[3:] for r in rows]
    parts += [f"### {sec['sub_plan']}", "", _table(tuple(cols), rows), ""]
    parts += [f"## {sec['acceptance_criteria']}", "", "- [ ] parent ac", ""]
    return "\n".join(parts)


def _row(n: int, parent_body: str) -> PlanRow:
    rows, _ = parse_split_plan(parent_body, parent_target_repo=_repo())
    return next(r for r in rows if r.row_num == n)


def _child_body(forge: LocalForge, parent: int, parent_body: str, n: int, dep: str = "") -> str:
    return build_child_body(
        parent_body=parent_body,
        parent_number=parent,
        row=_row(n, parent_body),
        resolved_dep=dep or get_config().language.no_deps_word,
        client=forge,
        parent_labels=[],
    )


# --- scenario builders -------------------------------------------------------


def _parent(forge: LocalForge, *, design_done=True, split_done=False, body=None, milestone=None) -> int:
    design, split, _ = _phases()
    labels = [get_config().milestone_label]
    labels += [_done(design)] if design_done else []
    labels += [_done(split)] if split_done else []
    body = _parent_body() if body is None else body
    return int(forge.issue_create("Parent", body, labels=labels, milestone=milestone))


def _child(forge: LocalForge, parent: int, n: int, *, milestone=None, link=True, dep="", design_done=True, title=None):
    body = _child_body(forge, parent, str(forge.issue_get(parent)["body"]), n, dep)
    labels = [_done(_phases()[0])] if design_done else []
    num = int(forge.issue_create(title or f"Row {n}", body, labels=labels, milestone=milestone))
    if link:
        forge.add_sub_issue(parent, num)
    return num


def _requests(store: QueueStore, issue: int, phase: str) -> int:
    return sum(1 for r in store.snapshot().requests.values() if r.issue == issue and r.phase == phase)


def _total_requests(store: QueueStore) -> int:
    return len(store.snapshot().requests)


def _comments(forge: LocalForge, issue: int) -> int:
    return len(forge.get_issue_comments(issue))


def _closed(forge: LocalForge, issue: int) -> bool:
    return str(forge.issue_get(issue)["state"]).lower() == "closed"


def _chain_with_children(forge: LocalForge, *, deps: bool = False) -> tuple[int, int, int]:
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)
    a = _child(forge, parent, 1, milestone=milestone)
    b = _child(forge, parent, 2, milestone=milestone, dep=f"#{a}" if deps else "")
    return parent, a, b


# --- 1. chain progress -------------------------------------------------------


def test_design_done_parent_gets_one_split_request(forge, store) -> None:
    _, split, _ = _phases()
    parent = _parent(forge)

    advance_milestone_chains(store, forge)
    advance_milestone_chains(store, forge)

    assert _requests(store, parent, split) == 1
    assert store.get_milestone_chain(parent)["stage"] == "sub_enqueued"


def test_validated_children_each_get_one_implementation_request(forge, store) -> None:
    _, _, impl = _phases()
    parent, a, b = _chain_with_children(forge)

    advance_milestone_chains(store, forge)
    advance_milestone_chains(store, forge)

    assert _requests(store, a, impl) == 1
    assert _requests(store, b, impl) == 1
    assert store.get_milestone_chain(parent)["stage"] == "children_validated"
    assert _total_requests(store) == 2


def test_dependent_child_waits_for_sibling_to_close(forge, store) -> None:
    _, _, impl = _phases()
    _, a, b = _chain_with_children(forge, deps=True)

    advance_milestone_chains(store, forge)
    assert _requests(store, a, impl) == 1
    assert _requests(store, b, impl) == 0

    forge.issue_close(a, reason="completed")
    advance_milestone_chains(store, forge)
    assert _requests(store, b, impl) == 1
    assert _requests(store, a, impl) == 1


def test_parent_closes_when_all_children_merged(forge, store) -> None:
    parent, a, b = _chain_with_children(forge)
    advance_milestone_chains(store, forge)
    forge.issue_close(a, reason="completed")
    forge.issue_close(b, reason="completed")

    advance_milestone_chains(store, forge)

    assert _closed(forge, parent)
    assert forge.issue_get(parent)["state_reason"] == "completed"
    assert store.get_milestone_chain(parent)["closed_parent"] is True
    assert _comments(forge, parent) == 1


# --- 2. halting and resume ----------------------------------------------------


def test_no_children_halts_once_and_resume_continues(forge, store) -> None:
    _, _, impl = _phases()
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)

    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent)["stage"] == "halted"
    assert _comments(forge, parent) == 1

    advance_milestone_chains(store, forge)
    assert _comments(forge, parent) == 1
    assert _total_requests(store) == 0

    child = _child(forge, parent, 1, milestone=milestone)
    advance_milestone_chains(store, forge)
    assert _requests(store, child, impl) == 0

    assert milestone_resume(parent, store=store) == 0
    advance_milestone_chains(store, forge)
    assert _requests(store, child, impl) == 1


def test_resume_restores_stage_before_halt(forge, store) -> None:
    parent = _parent(forge)
    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent)["stage"] == "sub_enqueued"

    forge.issue_update(parent, labels_add=[_done(_phases()[1])])
    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent)["stage"] == "halted"

    assert milestone_resume(parent, store=store) == 0
    assert store.get_milestone_chain(parent)["stage"] == "sub_enqueued"


def test_invalid_child_halts_chain_with_single_comment(forge, store) -> None:
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)
    bad = _child(forge, parent, 1, milestone=milestone, design_done=False)

    advance_milestone_chains(store, forge)
    advance_milestone_chains(store, forge)

    assert store.get_milestone_chain(parent)["stage"] == "halted"
    assert _comments(forge, parent) == 1
    assert _total_requests(store) == 0

    forge.issue_update(bad, labels_add=[_done(_phases()[0])])
    assert milestone_resume(parent, store=store) == 0
    advance_milestone_chains(store, forge)
    assert _requests(store, bad, _phases()[2]) == 1


def test_resume_of_chain_that_is_not_halted_fails(forge, store) -> None:
    parent = _parent(forge)
    advance_milestone_chains(store, forge)

    assert milestone_resume(parent, store=store) != 0
    assert milestone_resume(parent + 1, store=store) != 0


# --- 3. child listing and consolidation ----------------------------------------


def test_children_come_from_sub_issue_links(forge, store) -> None:
    parent = _parent(forge, split_done=True)
    child = _child(forge, parent, 1)

    advance_milestone_chains(store, forge)

    assert _requests(store, child, _phases()[2]) == 1


@pytest.mark.parametrize("flags", [{}, {"sub_issues": False}, {"paginate": False}])
def test_children_fall_back_to_milestone_and_skip_pull_requests(tmp_path, store, flags) -> None:
    forge = _make_forge(tmp_path, **flags)
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)
    child = _child(forge, parent, 1, milestone=milestone, link=False)

    advance_milestone_chains(store, forge)

    assert store.get_milestone_chain(parent)["stage"] == "children_validated"
    assert _requests(store, child, _phases()[2]) == 1
    assert _total_requests(store) == 1  # the pull request in the listing is left out


@pytest.mark.parametrize("rest", ["down", "scalar"])
def test_unusable_rest_listing_means_no_children_and_no_candidates(tmp_path, store, rest) -> None:
    forge = _make_forge(tmp_path, rest=rest)
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)
    child = _child(forge, parent, 1, milestone=milestone, link=False)

    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent) == {}

    store.update_milestone_chain(parent, {"stage": "active"})
    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent)["stage"] == "active"
    assert _comments(forge, parent) == 0
    assert _total_requests(store) == 0

    forge.rest = "ok"
    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent)["stage"] == "children_validated"
    assert _requests(store, child, _phases()[2]) == 1


def test_transient_dependency_error_does_not_halt_chain(forge, store) -> None:
    _, _, impl = _phases()
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)
    dep = int(forge.issue_create("dep", ""))
    child = _child(forge, parent, 1, milestone=milestone, dep=f"#{dep}")
    forge.issue_close(dep, reason="completed")
    forge.fail_issue_get_once = dep

    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent).get("stage") != "halted"
    assert _comments(forge, parent) == 0
    assert _requests(store, child, impl) == 0

    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent)["stage"] == "children_validated"
    assert _requests(store, child, impl) == 1


def test_missing_dependency_still_halts_chain(forge, store) -> None:
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)
    _child(forge, parent, 1, milestone=milestone, dep="#98765")

    advance_milestone_chains(store, forge)

    assert store.get_milestone_chain(parent)["stage"] == "halted"
    assert _comments(forge, parent) == 1
    assert "V4 dependency #98765 not found" in forge.get_issue_comments(parent)[0]["body"]


def test_unchecked_dependency_is_not_reported_as_passed(forge) -> None:
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)
    dep = int(forge.issue_create("dep", ""))
    child = _child(forge, parent, 1, milestone=milestone, dep=f"#{dep}")
    forge.fail_issue_get_once = dep

    result = validate_children(
        forge.issue_get(parent), [forge.issue_get(child)], client=forge
    )

    assert result.incomplete
    assert not result.passed
    assert "could not be checked" in result.results[0].unchecked[0]


def test_dependency_on_low_numbered_issue_passes_validation(tmp_path, store) -> None:
    _, _, impl = _phases()
    forge = _make_forge(tmp_path, filler=False)
    milestone = forge.milestone_create("m")
    parent = _parent(forge, split_done=True, milestone=milestone)
    a = _child(forge, parent, 1, milestone=milestone)
    b = _child(forge, parent, 2, milestone=milestone, dep=f"#{a}")
    assert a < 100

    advance_milestone_chains(store, forge)
    assert store.get_milestone_chain(parent)["stage"] == "children_validated"
    assert _requests(store, a, impl) == 1
    assert _requests(store, b, impl) == 0

    forge.issue_close(a, reason="completed")
    advance_milestone_chains(store, forge)
    assert _requests(store, b, impl) == 1


def _request_id(store: QueueStore, issue: int, phase: str) -> str:
    return next(
        rid for rid, r in store.snapshot().requests.items() if r.issue == issue and r.phase == phase
    )


def test_operator_dequeue_keeps_child_out_until_enqueued_again(forge, store) -> None:
    _, _, impl = _phases()
    _, a, _ = _chain_with_children(forge)
    advance_milestone_chains(store, forge)
    store.dequeue_by_operator(_request_id(store, a, impl), "not now")

    advance_milestone_chains(store, forge)
    advance_milestone_chains(store, forge)
    assert _requests(store, a, impl) == 1

    store.enqueue(issue=a, phase=impl, source="cli", actor_kind="human", priority="normal", requested_by=["tester"])
    advance_milestone_chains(store, forge)
    snap = store.snapshot()
    active = [r for r in snap.active_requests if r.issue == a and r.phase == impl]
    assert len(active) == 1


def test_dropped_rejected_and_skipped_children_are_queued_again(forge, store) -> None:
    _, _, impl = _phases()
    _, a, b = _chain_with_children(forge)
    advance_milestone_chains(store, forge)

    store.drop_stopped_issue(a, "stopped")
    store.complete(_request_id(store, b, impl), "rejected")
    advance_milestone_chains(store, forge)
    assert _requests(store, a, impl) == 2
    assert _requests(store, b, impl) == 2

    store.complete(_request_id_active(store, b, impl), "skipped")
    advance_milestone_chains(store, forge)
    assert _requests(store, b, impl) == 3


def _request_id_active(store: QueueStore, issue: int, phase: str) -> str:
    snap = store.snapshot()
    return next(r.request_id for r in snap.active_requests if r.issue == issue and r.phase == phase)


def test_consolidated_child_counts_as_merged_sibling(forge, store) -> None:
    parent, a, b = _chain_with_children(forge)
    forge.issue_close(a, reason="completed")

    assert milestone_consolidate(b, into=a, client=forge) == 0
    advance_milestone_chains(store, forge)

    assert _closed(forge, b)
    assert _closed(forge, parent)
    assert forge.issue_get(parent)["state_reason"] == "completed"
    assert store.get_milestone_chain(parent)["closed_parent"] is True


# --- 4. build_child_body ---------------------------------------------------------


def _body_for(forge, n, *, labels=(), dep=None, **kw) -> str:
    body = _parent_body(**kw)
    return build_child_body(
        parent_body=body,
        parent_number=7,
        row=_row(n, body),
        resolved_dep=dep or get_config().language.no_deps_word,
        client=forge,
        parent_labels=list(labels),
    )


def test_child_body_uses_design_row_and_host_allow_paths(forge) -> None:
    dep = forge.issue_create("sibling", "")

    child = _body_for(forge, 2, dep=f"#{dep}", extra_yaml='host_allow_paths:\n  - "host/**"\n')

    meta = parse_frontmatter_fields(child)
    assert meta["host_allow_paths"] == ["host/**"]
    assert meta["allow_paths"] == ["src/mod_2.py"]
    assert meta["target_repo"] == _repo()
    assert "design text 2" in child and "design text 1" not in child
    deps = child.split(f"## {get_config().sections['dependencies']}", 1)[1]
    assert f"#{dep}" in deps.split("##", 1)[0]


@pytest.mark.parametrize("labels,present", [(["scope:migration"], True), ([], False)])
def test_impact_survey_only_for_migration_scope(forge, labels, present) -> None:
    impact = "- `src/mod_1.py` is used by callers\n- `src/mod_2.py` too"

    child = _body_for(forge, 1, labels=labels, impact=impact)

    assert (f"## {get_config().sections['impact_survey']}" in child) is present
    if present:
        assert "src/mod_1.py` is used" in child and "src/mod_2.py` too" not in child


# --- 5. validate_children target_repo ---------------------------------------------


def _validate(forge, parent_body, *, title="Row 1", child_repo=None):
    parent = _parent(forge, split_done=True, body=parent_body)
    child = _child(forge, parent, 1, title=title)
    if child_repo:
        body = str(forge.issue_get(child)["body"]).replace(f"target_repo: {_repo()}", f"target_repo: {child_repo}", 1)
        forge.issue_update(child, body=body)
    return validate_children(forge.issue_get(parent), [forge.issue_get(child)], client=forge)


def test_expected_target_repo_comes_from_plan_row(forge) -> None:
    # Parent metadata names an unsupported repo; only the plan row names a valid one.
    body = _parent_body().replace(f"target_repo: {_repo()}", f"target_repo: {_other_repo()}", 1)

    assert _validate(forge, body).passed is True
    wrong = _validate(forge, _parent_body(), child_repo=_other_repo())
    assert wrong.passed is False and any("V1" in f for f in wrong.results[0].failures)


def test_expected_target_repo_falls_back_to_parent_metadata(forge) -> None:
    body = _parent_body(with_repo=False)

    assert _validate(forge, body).passed is True
    wrong = _validate(forge, body, child_repo=_other_repo())
    assert wrong.passed is False and any("V1" in f for f in wrong.results[0].failures)


def test_child_title_missing_from_plan_fails_validation(forge) -> None:
    result = _validate(forge, _parent_body(), title="Unplanned work")

    assert result.passed is False
    assert any("Unplanned work" in f for f in result.results[0].failures)


# --- 6. ensure_sub1_binding ----------------------------------------------------------


def test_binding_true_when_parent_has_milestone(tmp_path) -> None:
    forge = _make_forge(tmp_path, link="fail")
    milestone = forge.milestone_create("m")
    parent = _parent(forge, milestone=milestone)
    child = _child(forge, parent, 1, link=False)

    assert ensure_sub1_binding(forge, parent, child) is True
    assert _comments(forge, parent) == 0


@pytest.mark.parametrize("link", ["ok", "duplicate"])
def test_binding_true_when_sub_issue_link_works(tmp_path, link) -> None:
    forge = _make_forge(tmp_path, link=link)
    parent = _parent(forge)
    child = _child(forge, parent, 1, link=False)

    assert ensure_sub1_binding(forge, parent, child) is True
    assert _comments(forge, parent) == 0


@pytest.mark.parametrize("flaky", [False, True])
def test_binding_false_comments_once_without_milestone_or_link(tmp_path, flaky) -> None:
    forge = _make_forge(tmp_path, link="fail")
    parent = _parent(forge)
    child = _child(forge, parent, 1, link=False)
    forge.flaky_comments = flaky

    assert ensure_sub1_binding(forge, parent, child) is False
    assert ensure_sub1_binding(forge, parent, child) is False

    assert _comments(forge, parent) == 1


# --- 7. parent candidates ---------------------------------------------------------------


def test_candidate_from_open_milestone_label_issue(forge, store) -> None:
    parent = _parent(forge)

    advance_milestone_chains(store, forge)

    assert _requests(store, parent, _phases()[1]) == 1


def test_candidate_from_recorded_chain(forge, store) -> None:
    parent = _parent(forge)
    forge.issue_close(parent)  # no longer listed as an open milestone issue
    store.update_milestone_chain(parent, {"stage": "active"})

    advance_milestone_chains(store, forge)

    assert _requests(store, parent, _phases()[1]) == 1


def test_candidate_from_in_flight_entry(forge, store) -> None:
    parent = _parent(forge)
    forge.issue_close(parent)
    store.add_in_flight(parent, "engine")

    advance_milestone_chains(store, forge)

    assert _requests(store, parent, _phases()[1]) == 1


def test_chain_config_argument_can_disable_or_enable(forge, store) -> None:
    parent = _parent(forge)
    chain = get_config().milestone_chain

    advance_milestone_chains(store, forge, replace(chain, enabled=False))
    assert _total_requests(store) == 0

    advance_milestone_chains(store, forge, chain)
    assert _requests(store, parent, _phases()[1]) == 1


def test_closed_parent_chain_is_not_read_again(tmp_path, store) -> None:
    reads: list[int] = []

    class _Counting(_Forge):
        def issue_get(self, number, fields=None):
            reads.append(number)
            return super().issue_get(number, fields)

    forge = _Counting(tmp_path / "forge")
    parent = _parent(forge)  # still open and labelled, so it is a candidate
    store.update_milestone_chain(parent, {"stage": "active", "closed_parent": True})
    reads.clear()

    advance_milestone_chains(store, forge)

    assert parent not in reads
    assert _total_requests(store) == 0
