"""Child-issue verbs — split plan, create, validate, allow_paths widen."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Sequence

from ghdag.forge import ForgePort

from issuesmith import projection
from issuesmith.body_editor import (
    count_heading,
    get_section,
    get_section_by_keyword,
    get_subsections,
    replace_allow_paths,
    split_h2_sections,
)
from issuesmith.config import get_config
from issuesmith.contract import plan_dep_refs, sub_block
from issuesmith.convert_to_milestone import ensure_milestone
from issuesmith.dep_extractor import extract_dependencies
from issuesmith.engine import run_order
from issuesmith.errors import IssuesmithError
from issuesmith.gate_rules.milestone_subdesign_rules import find_dependency_cycles
from issuesmith.milestone import (
    PARENT_SECTION_BLOCK_RE,
    SplitPlanError,
    Sub1State,
    allow_paths_for_row,
    build_child_body,
    ensure_sub1_binding,
    link_sub_issue,
    milestone_number,
    parent_section_violations,
    parse_split_plan,
    prevalidate_child_body,
    read_chain_children,
    resolve_dependencies,
    sub1_safe_metadata,
)
from issuesmith.milestone import (
    validate_children as _validate_children,
)
from issuesmith.ops.labels import project_issue
from issuesmith.pr_scope import normalize_allow_path
from issuesmith.projection import IssueState
from issuesmith.queue_store import QueueStore

_ISSUE_REF_RE = re.compile(r"#(\d+)")

__all__ = [
    "ChildPlan",
    "ChildPlanEntry",
    "ChildPlanError",
    "create_child",
    "plan_children",
    "validate_children",
    "widen_allow_paths",
    "run_order",
]


@dataclass(frozen=True, slots=True)
class ChildPlanEntry:
    row_number: int
    title: str
    repo: str
    existing: int | None
    dependencies: tuple[int, ...]
    allow_paths: tuple[str, ...]
    draft_body: str
    depends_on_rows: tuple[int, ...] = ()
    # Plan rows in the dependency cell that have no Issue yet.
    unresolved_rows: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ChildPlan:
    entries: tuple[ChildPlanEntry, ...]
    milestone_number: int | None


class ChildPlanError(IssuesmithError, RuntimeError):
    code = "INVALID_VALUE"

    def __init__(
        self,
        violations: Sequence[str],
        *,
        hint: str | None = None,
    ) -> None:
        self.violations = tuple(violations)
        message = "; ".join(self.violations) if self.violations else "child plan failed"
        super().__init__(
            message,
            hint=hint or "fix the parent milestone split plan and design sections",
        )


def _label_names(issue: dict[str, Any]) -> list[str]:
    labels = issue.get("labels") or []
    names: list[str] = []
    for item in labels:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
        elif isinstance(item, str):
            names.append(item)
    return names


@dataclass(frozen=True, slots=True)
class _PlanRowDependencies:
    issues: tuple[int, ...]
    unresolved_rows: tuple[int, ...]


def _plan_row_dependencies(
    dep_raw: str,
    resolved: str,
    *,
    row_to_issue: dict[int, int],
    table_row_count: int,
) -> _PlanRowDependencies:
    """Split a plan dependency cell into Issue numbers and rows without an Issue."""
    lang = get_config().language
    dep = (dep_raw or "").strip()
    if not dep or dep == lang.no_deps_word:
        return _PlanRowDependencies(issues=(), unresolved_rows=())
    kept = {int(token) for token in _ISSUE_REF_RE.findall(resolved or "")}
    issues: list[int] = []
    unresolved: list[int] = []
    for ref in plan_dep_refs(dep_raw):
        if ref <= table_row_count:
            if ref in row_to_issue:
                issues.append(row_to_issue[ref])
            else:
                unresolved.append(ref)
        elif ref in kept:
            issues.append(ref)
    return _PlanRowDependencies(
        issues=tuple(dict.fromkeys(issues)),
        unresolved_rows=tuple(dict.fromkeys(unresolved)),
    )


def _parent_plan_gate(body: str) -> list[str]:
    cfg = get_config()
    sections = cfg.sections
    design = sections["design"]
    ac = sections["acceptance_criteria"]
    violations: list[str] = []
    if count_heading(body, design) > 1:
        violations.append(f"duplicate ## {design} section")
        return violations
    design_text = get_section(body, design)
    ac_text = get_section(body, ac) or get_section_by_keyword(body, ac)
    if not design_text or not design_text.strip():
        violations.append(f"missing ## {design}")
    if not ac_text or not ac_text.strip():
        violations.append(f"missing ## {ac}")
    sub_prefix = f"#### {cfg.language.sub_header_prefix}"
    if not get_subsections(body, design, sub_prefix):
        violations.append(f"missing {sub_prefix} blocks under ## {design}")
    return violations


def _find_first_h2_pos(body: str) -> int | None:
    pos = 0
    for line in body.splitlines(keepends=True):
        stripped = line.rstrip("\n\r")
        if stripped.startswith("## ") and not stripped.startswith("###"):
            return pos
        pos += len(line)
    return None


def _extract_preamble(body: str) -> str:
    pos = _find_first_h2_pos(body)
    if pos is None:
        return body
    return body[:pos]


def _child_is_linked(client: ForgePort, parent_number: int, child_number: int) -> bool:
    list_fn = getattr(client, "list_sub_issues", None)
    if not callable(list_fn):
        return False
    try:
        raw = list_fn(parent_number)
    except Exception:
        return False
    if not isinstance(raw, list):
        return False
    return any(
        isinstance(item, dict) and item.get("number") == child_number for item in raw
    )


def _require_child_linked(
    client: ForgePort, parent_number: int, child_number: int
) -> None:
    ensure_sub1_binding(client, parent_number, child_number)
    link_sub_issue(client, parent_number, child_number)
    if not _child_is_linked(client, parent_number, child_number):
        raise ChildPlanError((f"sub-issue link failed for #{child_number}",))


def _dependency_section(body: str, dep_heading: str) -> str | None:
    target = f"## {dep_heading}"
    for heading, section in split_h2_sections(body):
        if heading.rstrip() == target:
            return section
    return None


def _restore_deterministic_parts(original: str, polished: str, *, dep_heading: str) -> str:
    """Align polished preamble, dependency section and parent-section blocks with *original*."""
    polished_sections = split_h2_sections(polished)
    if not polished_sections:
        return original

    target = f"## {dep_heading}"
    kept_sections = [
        (heading, section)
        for heading, section in polished_sections
        if heading.rstrip() != target
    ]

    draft_blocks = [m.group(0).strip("\n") for m in PARENT_SECTION_BLOCK_RE.finditer(original)]
    if draft_blocks:
        kept_sections = _restore_parent_sections(original, kept_sections, draft_blocks)

    preamble = _extract_preamble(original)
    dep_section = _dependency_section(original, dep_heading)

    parts: list[str] = [preamble]
    if dep_section:
        parts.append(dep_section)
    for _, section in kept_sections:
        parts.append(section)
    return "".join(parts)


def _restore_parent_sections(
    original: str,
    sections: list[tuple[str, str]],
    draft_blocks: list[str],
) -> list[tuple[str, str]]:
    """Drop every parent-section block of *sections*; put the draft's once in the design section."""
    design_target = f"## {get_config().sections['design']}"
    cleaned = [
        (heading, PARENT_SECTION_BLOCK_RE.sub("", section))
        for heading, section in sections
    ]
    inserted = "\n".join(draft_blocks) + "\n"
    for idx, (heading, section) in enumerate(cleaned):
        if heading.rstrip() == design_target:
            cleaned[idx] = (heading, section.rstrip("\n") + "\n\n" + inserted)
            return cleaned
    for heading, section in split_h2_sections(original):
        if heading.rstrip() == design_target:
            if cleaned and not cleaned[-1][1].endswith("\n"):
                cleaned[-1] = (cleaned[-1][0], cleaned[-1][1] + "\n")
            cleaned.append((heading, section))
            return cleaned
    return cleaned


def _depends_on_rows_by_row(
    plan_rows: Sequence[Any],
) -> tuple[dict[int, tuple[int, ...]], list[str]]:
    table_row_count = len(plan_rows)
    plan_row_nums = frozenset(row.row_num for row in plan_rows)
    lang = get_config().language
    violations: list[str] = []
    depends_map: dict[int, tuple[int, ...]] = {}
    for row in plan_rows:
        dep_raw = (row.dep_raw or "").strip()
        if not dep_raw or dep_raw == lang.no_deps_word:
            depends_map[row.row_num] = ()
            continue
        in_plan: list[int] = []
        for ref in plan_dep_refs(row.dep_raw):
            if ref in plan_row_nums:
                in_plan.append(ref)
            elif ref <= table_row_count:
                violations.append(
                    f"row {row.row_num} ({row.title}): plan row #{ref} missing"
                )
        depends_map[row.row_num] = tuple(dict.fromkeys(in_plan))
    graph = {num: set(depends_map.get(num, ())) for num in plan_row_nums}
    for component in find_dependency_cycles(graph):
        rows = ", ".join(f"row {n}" for n in sorted(component))
        violations.append(f"circular dependency: {rows}")
    return depends_map, violations


def _order_plan_rows(
    plan_rows: list[Any],
    depends_map: dict[int, tuple[int, ...]],
) -> list[Any]:
    ordered: list[Any] = []
    pending = list(plan_rows)
    while pending:
        progressed = False
        done = {row.row_num for row in ordered}
        for idx, row in enumerate(pending):
            deps = depends_map.get(row.row_num, ())
            if all(dep in done for dep in deps):
                ordered.append(pending.pop(idx))
                progressed = True
                break
        if not progressed:
            raise ChildPlanError(("circular dependency",))
    return ordered


def _design_done_labels(parent_labels: Sequence[str]) -> list[str]:
    cfg = get_config()
    design = cfg.design_phase()
    phases: dict[str, str] = {}
    if design is not None:
        phases[design.name] = "done"
    projected = set(projection.project(IssueState(phases=phases), cfg))
    milestone = cfg.milestone_label
    scope_labels = [
        lab
        for lab in parent_labels
        if lab.startswith("scope:") and (milestone is None or lab != milestone)
    ]
    return sorted(projected | set(scope_labels))


def _record_design_done(
    client: ForgePort,
    issue_number: int,
    *,
    only_when_empty: bool,
) -> None:
    cfg = get_config()
    design = cfg.design_phase()
    if design is None:
        return
    store = QueueStore()
    if only_when_empty:
        existing = store.issue_phases(issue_number)
        if existing:
            return

    def _mark_done(state: IssueState) -> IssueState:
        phases = dict(state.phases)
        phases[design.name] = "done"
        return replace(state, phases=phases)

    project_issue(client, issue_number, _mark_done)


def plan_children(client: ForgePort, parent_number: int, *, repo: str) -> ChildPlan:
    """Parse the parent split plan and materialize :class:`ChildPlanEntry` rows."""
    parent = client.issue_get(
        parent_number,
        fields=["number", "body", "labels", "milestone", "title"],
    )
    parent_body = str(parent.get("body") or "")
    violations = _parent_plan_gate(parent_body)
    if violations:
        raise ChildPlanError(violations)

    if milestone_number(parent) is None:
        try:
            ensure_milestone(client, parent_number, dry_run=False)
            parent = client.issue_get(
                parent_number,
                fields=["number", "body", "labels", "milestone", "title"],
            )
        except Exception as exc:
            raise ChildPlanError((f"milestone ensure failed: {exc}",)) from exc

    parent_milestone = milestone_number(parent)
    parent_meta = sub1_safe_metadata(parent_body)
    parent_target_repo = str(parent_meta.get("target_repo") or repo or "").strip()
    try:
        plan_rows, has_repo_col = parse_split_plan(
            parent_body, parent_target_repo=parent_target_repo or repo
        )
    except SplitPlanError as exc:
        raise ChildPlanError(exc.violations, hint=exc.hint) from exc
    if not plan_rows:
        raise ChildPlanError(
            ("split plan not found or empty",),
            hint="add a milestone split-plan table to the parent issue body",
        )
    if not has_repo_col and not parent_target_repo:
        raise ChildPlanError(("parent YAML missing target_repo",))

    supported = get_config().supported_repos
    labels = _label_names(parent)
    existing_by_title: dict[str, int] = {}
    chain = read_chain_children(client, parent_number, parent)
    if chain.unreadable_reason is not None:
        raise ChildPlanError(
            (
                f"cannot read the child list of parent {parent_number}: "
                f"{chain.unreadable_reason}",
            ),
            hint="retry when the forge listing API answers; no child Issue was created",
        )
    for item in chain.children:
        title = str(item.get("title") or "")
        number = item.get("number")
        if title and isinstance(number, int):
            existing_by_title[title] = number

    row_to_issue: dict[int, int] = {}
    for row in plan_rows:
        if row.title in existing_by_title:
            row_to_issue[row.row_num] = existing_by_title[row.title]

    state = Sub1State()
    table_row_count = len(plan_rows)
    depends_map, dep_violations = _depends_on_rows_by_row(plan_rows)
    if dep_violations:
        raise ChildPlanError(tuple(dep_violations))
    ordered_rows = _order_plan_rows(list(plan_rows), depends_map)

    row_violations: list[str] = []
    entries: list[ChildPlanEntry] = []

    for row in ordered_rows:
        if has_repo_col and not row.repo:
            row_violations.append(f"row {row.row_num} ({row.title}): empty target repository")
            continue
        if row.repo and row.repo not in supported:
            row_violations.append(f"row {row.row_num} ({row.title}): unsupported repo {row.repo!r}")
            continue

        resolved_dep = resolve_dependencies(
            row.dep_raw,
            table_row_count=table_row_count,
            row_to_issue=row_to_issue,
            client=client,
            state=state,
        )
        dep_skip = False
        no_deps = get_config().language.no_deps_word
        if row.dep_raw.strip() and row.dep_raw.strip() != no_deps:
            if not re.search(r"#\d+", resolved_dep):
                row_violations.append(
                    f"row {row.row_num} ({row.title}): dependencies carry no issue ref"
                )
                continue
        if row.dep_raw.strip() and row.dep_raw.strip() != no_deps:
            for match in re.finditer(r"#(\d+)", resolved_dep):
                issue_num = int(match.group(1))
                if issue_num > table_row_count:
                    try:
                        client.issue_get(issue_num, fields=["number"])
                    except Exception:
                        row_violations.append(
                            f"row {row.row_num} ({row.title}): unresolved dependencies"
                        )
                        dep_skip = True
                        break
        if dep_skip:
            continue

        paths = allow_paths_for_row(parent_body, row)
        if not paths:
            row_violations.append(
                f"row {row.row_num} ({row.title}): no allow_paths from change table"
            )
            continue

        section_problems = parent_section_violations(
            parent_body, sub_block(parent_body, row.row_num)
        )
        if section_problems:
            row_violations.extend(
                f"row {row.row_num} ({row.title}): {problem}"
                for problem in section_problems
            )
            continue

        draft = build_child_body(
            parent_body=parent_body,
            parent_number=parent_number,
            row=row,
            resolved_dep=resolved_dep,
            client=client,
            parent_labels=labels,
            allow_paths=paths,
        )
        existing = existing_by_title.get(row.title)
        row_deps = _plan_row_dependencies(
            row.dep_raw,
            resolved_dep,
            row_to_issue=row_to_issue,
            table_row_count=table_row_count,
        )
        entry = ChildPlanEntry(
            row_number=row.row_num,
            title=row.title,
            repo=row.repo,
            existing=existing,
            dependencies=row_deps.issues,
            allow_paths=tuple(paths),
            draft_body=draft,
            depends_on_rows=depends_map.get(row.row_num, ()),
            unresolved_rows=row_deps.unresolved_rows,
        )
        entries.append(entry)
        if existing is not None:
            row_to_issue[row.row_num] = existing

    if row_violations:
        raise ChildPlanError(tuple(row_violations))

    return ChildPlan(entries=tuple(entries), milestone_number=parent_milestone)


def _refresh_entry(
    client: ForgePort,
    parent_number: int,
    entry: ChildPlanEntry,
) -> ChildPlanEntry:
    """Resolve dependencies created by earlier rows without expanding the public API."""
    plan = plan_children(client, parent_number, repo=entry.repo)
    for candidate in plan.entries:
        if candidate.row_number != entry.row_number or candidate.title != entry.title:
            continue
        if candidate.repo != entry.repo or candidate.allow_paths != entry.allow_paths:
            return entry
        return candidate
    return entry


def create_child(
    client: ForgePort,
    parent_number: int,
    entry: ChildPlanEntry,
    *,
    body: str | None = None,
) -> int:
    """Create or reuse a child Issue for *entry*; restore deterministic YAML/deps when *body* is set."""
    entry = _refresh_entry(client, parent_number, entry)
    if entry.existing is not None:
        _require_child_linked(client, parent_number, entry.existing)
        _record_design_done(client, entry.existing, only_when_empty=True)
        return entry.existing
    if entry.unresolved_rows:
        rows = ", ".join(str(n) for n in entry.unresolved_rows)
        raise ChildPlanError(
            (
                f"row {entry.row_number} ({entry.title}): depends on plan row(s) "
                f"{rows} that have no Issue yet",
            ),
            hint="create the rows it depends on first",
        )

    parent = client.issue_get(
        parent_number,
        fields=["number", "body", "labels", "milestone", "title"],
    )
    dep_heading = get_config().sections["dependencies"]
    final_body = (
        entry.draft_body
        if body is None
        else _restore_deterministic_parts(entry.draft_body, body, dep_heading=dep_heading)
    )

    lang = get_config().language
    deps = extract_dependencies(final_body)
    if deps:
        resolved_dep = ", ".join(f"#{n}" for n in deps)
    else:
        resolved_dep = lang.no_deps_word
    supported = get_config().supported_repos
    pre_fail = prevalidate_child_body(
        body=final_body,
        row_repo=entry.repo,
        parent_issue_number=parent_number,
        resolved_dep=resolved_dep,
        client=client,
        supported=supported,
    )
    if pre_fail:
        raise ChildPlanError(tuple(pre_fail))

    parent_milestone = milestone_number(parent)
    labels = _label_names(parent)
    create_labels = _design_done_labels(labels)

    try:
        new_number = int(
            client.issue_create(
                entry.title,
                final_body,
                labels=create_labels,
                milestone=parent_milestone,
            )
        )
    except Exception as exc:
        raise ChildPlanError((f"issue create failed: {exc}",)) from exc

    _record_design_done(client, new_number, only_when_empty=False)
    _require_child_linked(client, parent_number, new_number)
    return new_number


def validate_children(
    client: ForgePort,
    parent_number: int,
    children: Sequence[dict[str, Any]],
) -> tuple[str, ...]:
    """Run milestone child validation; return violation messages (empty means pass)."""
    parent = client.issue_get(
        parent_number,
        fields=["number", "body", "labels", "milestone", "title"],
    )
    result = _validate_children(parent, list(children), client=client)
    violations: list[str] = []
    for item in result.results:
        for failure in item.failures:
            violations.append(f"#{item.issue}: {failure}")
        for text in item.unchecked:
            violations.append(f"#{item.issue}: {text}")
    return tuple(violations)


def widen_allow_paths(
    client: ForgePort,
    issue_number: int,
    files: Sequence[str],
) -> bool:
    """Append normalized *files* to the leading YAML ``allow_paths`` (idempotent)."""
    issue = client.issue_get(issue_number, fields=["body"])
    body = str(issue.get("body") or "")
    if not body.strip():
        return False

    merged_new: list[str] = []
    seen: set[str] = set()
    for raw in files:
        try:
            path = normalize_allow_path(str(raw))
        except ValueError:
            continue
        if path not in seen:
            seen.add(path)
            merged_new.append(path)

    meta = sub1_safe_metadata(body)
    existing_raw = meta.get("allow_paths") or []
    existing = [str(p) for p in existing_raw if isinstance(p, str)]
    merged = list(existing)
    for path in merged_new:
        if path not in merged:
            merged.append(path)

    if not merged_new:
        return False

    if merged == existing:
        return True

    new_body = replace_allow_paths(body, merged)
    if new_body is None:
        return False

    client.issue_update(issue_number, body=new_body)
    return True
