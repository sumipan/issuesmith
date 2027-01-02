"""Milestone chain automation and SUB1 split-plan helpers (#4276)."""

from __future__ import annotations

import fnmatch
import functools
import json
import logging
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ghdag.forge import ForgePort, GitHubApiError, get_forge

from issuesmith.body_editor import (
    filter_section_by_paths,
    get_section,
    get_section_by_keyword,
)
from issuesmith.cli_errors import fail
from issuesmith.comment_trust import CommentKind, trusted_comments
from issuesmith.config import IssuesmithConfig, MilestoneChainConfig, get_config
from issuesmith.context_hook import parse_issue_metadata
from issuesmith.contract import (
    change_paths_for_repo,
    extract_change_table_rows,
    first_section,
    parse_frontmatter_fields,
    parse_table_rows,
    replace_plan_dep_refs,
    sub_block,
    sub_header_re,
)
from issuesmith.dep_extractor import (
    check_dependencies,
    extract_dependencies,
    unparsed_dependency_refs,
)
from issuesmith.errors import IssuesmithError
from issuesmith.forge_api import api_request
from issuesmith.gate_rules.milestone_subdesign_rules import subsection_text
from issuesmith.issue_outcome import issue_outcome
from issuesmith.language import LanguagePack
from issuesmith.projection import IssueProgress, issue_progress
from issuesmith.queue_decision import label_names
from issuesmith.queue_store import QueueSnapshot, QueueStore

__all__ = [
    "ChainChildren",
    "PARENT_SECTION_BLOCK_RE",
    "SplitPlanError",
    "Sub1State",
    "advance_milestone_chains",
    "allow_paths_for_row",
    "build_child_body",
    "ensure_milestone",
    "ensure_sub1_binding",
    "link_sub_issue",
    "list_chain_children",
    "list_scope_milestone_parents",
    "read_chain_children",
    "milestone_consolidate",
    "milestone_number",
    "parent_section_refs",
    "parent_section_violations",
    "resolve_parent_section",
    "milestone_resume",
    "milestone_resume_payload",
    "milestone_status",
    "milestone_status_payload",
    "parse_split_plan",
    "prevalidate_child_body",
    "resolve_dependencies",
    "sub1_safe_metadata",
    "validate_children",
]

logger = logging.getLogger(__name__)


def _today_yyyymmdd() -> str:
    return datetime.now(ZoneInfo(get_config().timezone)).strftime("%Y%m%d")


def ensure_milestone(client: ForgePort, issue: int, *, dry_run: bool) -> str:
    title = f"{issue}-{_today_yyyymmdd()}"
    data = client.issue_get(issue, fields=["milestone"])
    existing = data.get("milestone")
    if isinstance(existing, dict) and existing.get("number") is not None:
        if dry_run:
            print(f"[dry-run] milestone already attached: {existing.get('title') or existing.get('number')}")
        return title

    milestones = client.milestone_list()
    number: int | None = None
    for item in milestones:
        if isinstance(item, dict) and item.get("title") == title:
            number = int(item["number"])
            break

    if number is None:
        if dry_run:
            print(f"[dry-run] create milestone {title}")
            return title
        number = client.milestone_create(title)
    elif dry_run:
        print(f"[dry-run] attach existing milestone {title} (#{number})")
        return title

    client.issue_update(issue, milestone=number)
    return title


def _split_phase_name() -> str | None:
    try:
        return get_config().split_phase().name
    except Exception:
        return None


def _implementation_phase_name() -> str | None:
    try:
        return get_config().implementation_phase().name
    except Exception:
        return None


def _design_phase_name() -> str | None:
    ph = get_config().design_phase()
    return ph.name if ph else None


def _issue_progress(
    issue: dict[str, Any], snap: QueueSnapshot, *, issue_num: int | None = None
) -> IssueProgress:
    num = issue_num if issue_num is not None else issue.get("number")
    if not isinstance(num, int):
        num = 0
    recorded = snap.issue_phases.get(num) if num in snap.issue_phases else None
    return issue_progress(label_names(issue), recorded, get_config())


def _child_phase_token(progress: IssueProgress) -> str:
    latest = progress.latest()
    if latest is None:
        return "-"
    return f"{latest[0]}-{latest[1]}"


def _sub_phase_active(progress: IssueProgress) -> bool:
    split = _split_phase_name()
    if not split:
        return False
    return progress.status(split) is not None


@functools.lru_cache(maxsize=8)
def _compile_placeholder_res(words: tuple[str, ...]) -> tuple[re.Pattern[str], re.Pattern[str]]:
    alternation = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    # V3 ignores words in prose: only standalone lines, YAML and heading-only sections.
    return (
        re.compile(f"({alternation})"),
        re.compile(rf"^(?:[-*]\s*)?(?:{alternation})\s*$"),
    )


def _placeholder_res() -> tuple[re.Pattern[str], re.Pattern[str]]:
    """(any placeholder word, standalone placeholder line) from the language pack."""
    return _compile_placeholder_res(tuple(_lang().placeholder_words))


def _lang() -> LanguagePack:
    return get_config().language


def _msg(key: str, /, **kwargs: Any) -> str:
    """GitHub-posted text ``milestone.<key>`` from the configured language pack."""
    return _lang().message(f"milestone.{key}", **kwargs)


_YAML_FENCE_RE = re.compile(r"```ya?ml\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_HEADING_SPLIT_RE = re.compile(r"(?m)^(#{1,6}\s+.+)$")
_TABLE_ROW_RE = re.compile(r"^\|")
_TABLE_SEPARATOR_RE = re.compile(r"^\|[\s\-:|]+\|$")
_PLAN_REF_RE = re.compile(r"^\|\s*(\d+)\s*\|")
# A resolved Issue reference is any `#N`; a plan row reference has no `#`.
_RESOLVED_ISSUE_REF_RE = re.compile(r"#(\d+)\b")
_TERMINAL_NEGATIVE_OUTCOMES = frozenset({"rejected", "dequeued", "skipped"})


@dataclass
class ChildValidation:
    issue: int
    passed: bool
    failures: list[str]
    # Checks that could not be completed (as opposed to checks that failed).
    unchecked: list[str] = field(default_factory=list)


@dataclass
class ValidateChildrenResult:
    passed: bool
    results: list[ChildValidation]

    @property
    def incomplete(self) -> bool:
        """True when any child has a check that could not be completed."""
        return any(item.unchecked for item in self.results)


def _classify_child_terminal(client: ForgePort, issue_number: int) -> str:
    """Classify a child Issue for C4: open | merged | closed_without_merge."""
    try:
        issue = client.issue_get(issue_number, fields=["state", "state_reason"])
    except Exception:
        return "open"
    outcome = issue_outcome(issue)
    if outcome == "open":
        return "open"
    if outcome == "not_planned":
        return "closed_without_merge"
    return "merged"


def _child_deps_blocked(client: Any, child: dict[str, Any]) -> bool:
    """True when the child's dependencies section lists issues not yet satisfied.

    Mirrors the queue admission gate. Fails closed: any forge error blocks.
    """
    num = child.get("number")
    try:
        body = child.get("body")
        if not body:
            body = client.issue_get(num, fields=["body"]).get("body")
        body = str(body or "")
        unparsed = unparsed_dependency_refs(body, self_issue=num if isinstance(num, int) else None)
        deps = extract_dependencies(body)
        if not deps and not unparsed:
            return False
        result = check_dependencies(deps, client=client, unparsed_refs=unparsed)
        return result.decision == "BLOCK"
    except Exception as exc:
        logger.warning(
            "milestone chain: could not check dependencies of child #%s (%s); not enqueuing this tick",
            num,
            exc,
        )
        return True


def _is_pre_dispatch(child: dict[str, Any], snap: QueueSnapshot) -> bool:
    """True when a child is OPEN and carries no develop-or-later phase label."""
    if str(child.get("state", "")).upper() != "OPEN":
        return False
    cfg = get_config()
    impl = _implementation_phase_name()
    names = [p.name for p in cfg.phases]
    if not impl or impl not in names:
        return True
    later = names[names.index(impl) :]
    child_num = child.get("number")
    progress = _issue_progress(
        child, snap, issue_num=child_num if isinstance(child_num, int) else None
    )
    return all(progress.status(phase) is None for phase in later)


_CONSOLIDATED_RE = re.compile(r"<!-- issuesmith:consolidated-into: #(\d+) -->")


def _consolidated_marker(sibling: int) -> str:
    return f"<!-- issuesmith:consolidated-into: #{sibling} -->"


def _consolidation_kind(body: str) -> CommentKind | None:
    return CommentKind.CONSOLIDATION if _CONSOLIDATED_RE.search(body) else None


def _consolidated_into(client: ForgePort, issue: int) -> int | None:
    """Sibling number from the last consolidation marker comment on ``issue``."""
    try:
        comments = client.get_issue_comments(issue)
    except Exception as exc:
        logger.warning(
            "milestone: could not read comments of #%s to find a consolidation marker "
            "(%s: %s); treating it as not consolidated. Check the forge token and rate limit.",
            issue,
            type(exc).__name__,
            exc,
        )
        return None
    if not isinstance(comments, list):
        return None
    trust = trusted_comments(
        client,
        issue,
        [c for c in comments if isinstance(c, dict)],
        kind_of=_consolidation_kind,
    )
    if trust.trust_blocked:
        return None
    found: int | None = None
    for comment in trust.comments:
        for match in _CONSOLIDATED_RE.finditer(str(comment.get("body") or "")):
            found = int(match.group(1))
    return found


# Canonical extractors live in issuesmith.contract (R1).
_parse_table_rows = parse_table_rows
_extract_change_paths = change_paths_for_repo


def _plan_section(body: str) -> str | None:
    plan = get_config().sections["sub_plan"]
    match = re.search(
        rf"^###\s+{re.escape(plan)}\s*\n(.*?)(?=^##|\Z)",
        body,
        re.MULTILINE | re.DOTALL,
    )
    return match.group(1) if match else None


def normalize_plan_title(title: str) -> str:
    """Normalize plan/child titles for V1 matching (shared with normalize_sub_head style).

    Strips backticks, collapses full-width/half-width spaces, and trims edges.
    """
    text = str(title).replace("`", "")
    text = text.translate({0x3000: " "})
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def _expected_child_target_repo(
    parent_body: str, child: dict[str, Any]
) -> tuple[str | None, str | None]:
    """Resolve V1 expected target_repo from the parent split plan, else parent YAML.

    Returns ``(expected_repo, error)``. When the plan has title+repo columns but no
    normalized title match, ``error`` is set and callers must not fall back.
    """
    parent_repo = _target_repo_from_body(parent_body)
    section = _plan_section(parent_body)
    if section is None:
        return parent_repo, None
    rows = _parse_table_rows(section)
    if len(rows) <= 1:
        return parent_repo, None
    header = rows[0]
    columns = _lang().sub_plan_columns
    try:
        title_idx = next(i for i, cell in enumerate(header) if columns[1] in cell)
    except StopIteration:
        return parent_repo, None
    try:
        repo_idx = next(i for i, cell in enumerate(header) if columns[2] in cell)
    except StopIteration:
        return parent_repo, None

    child_title = str(child.get("title") or "")
    child_norm = normalize_plan_title(child_title)
    for row in rows[1:]:
        if len(row) <= title_idx:
            continue
        if normalize_plan_title(row[title_idx]) != child_norm:
            continue
        if len(row) <= repo_idx:
            return parent_repo, None
        value = row[repo_idx].strip().strip("`")
        return (value or parent_repo), None
    return None, f"V1 plan row not found for title {child_title!r}"


def _allow_paths_from_body(body: str) -> list[str]:
    data = parse_frontmatter_fields(body)
    allow = data.get("allow_paths")
    if isinstance(allow, list):
        return [str(item) for item in allow if isinstance(item, str)]
    return []


def _target_repo_from_body(body: str) -> str | None:
    data = parse_frontmatter_fields(body)
    repo = data.get("target_repo")
    return str(repo).strip() if isinstance(repo, str) and repo.strip() else None


def milestone_number(issue: dict[str, Any]) -> int | None:
    milestone = issue.get("milestone")
    if isinstance(milestone, dict):
        number = milestone.get("number")
        if isinstance(number, int):
            return number
    return None


def link_sub_issue(client: ForgePort, parent_number: int, child_number: int) -> bool:
    """Link ``child_number`` as a GitHub sub-issue of ``parent_number``.

    Resolves the child's Issue ``id`` (not ``number``) via ``issue_get``, then
    calls ``client.add_sub_issue``. Returns True on success (including 422
    duplicate treated as idempotent). Never raises: API failures are logged to
    stderr and return False so the legacy milestone path can still proceed.
    """
    try:
        child = client.issue_get(child_number, fields=["id", "number"])
        child_id = child.get("id")
        if not isinstance(child_id, int):
            print(
                f"warning: link_sub_issue #{parent_number}<-#{child_number}: "
                f"child has no integer id ({child_id!r})",
                file=sys.stderr,
            )
            return False
        add = getattr(client, "add_sub_issue", None)
        if add is None:
            print(
                f"warning: link_sub_issue #{parent_number}<-#{child_number}: "
                "client has no add_sub_issue",
                file=sys.stderr,
            )
            return False
        add(parent_number, child_id)
        return True
    except Exception as exc:
        # Defense in depth: ghdag add_sub_issue already treats 422 as success,
        # but swallow raised 422 the same way for alternate clients / older builds.
        if getattr(exc, "status_code", None) == 422:
            return True
        print(
            f"warning: link_sub_issue #{parent_number}<-#{child_number} failed: {exc}",
            file=sys.stderr,
        )
        return False


def ensure_sub1_binding(client: ForgePort, parent_number: int, child_number: int) -> bool:
    """SUB1 gate: continue when milestone is set and/or sub-issue link succeeds.

    Attempts ``link_sub_issue``. Returns True when the parent has a milestone
    object and/or the link succeeded. When both are unavailable (the #3059
    failure mode with a failed link), posts an error comment and returns False
    so SUB1 can stop. Wiring into the sub-dispatch template is done in a later sub-issue.
    """
    linked = link_sub_issue(client, parent_number, child_number)
    try:
        parent = client.issue_get(parent_number, fields=["milestone", "number"])
    except Exception:
        parent = {}
    if milestone_number(parent) is not None:
        return True
    if linked:
        return True
    _ensure_parent_comment(
        client,
        parent_number,
        _msg("child_no_milestone_no_link", child=child_number),
        "<!-- issuesmith:sub1:no-milestone-no-sub-link -->",
    )
    return False


def _paths_covered(allow_paths: list[str], paths: list[str]) -> list[str]:
    missing: list[str] = []
    for path in paths:
        if not any(fnmatch.fnmatch(path, pattern) for pattern in allow_paths):
            missing.append(path)
    return missing


# Inclusive code point ranges, compared as integers (as gates/worktree.py).
_CJK_PATH_RANGES: tuple[tuple[int, int], ...] = ((0x3000, 0x9FFF), (0xFF00, 0xFFEF))
_PATH_EXT_RE = re.compile(r"\.[A-Za-z0-9]+$")


def is_cjk_placeholder_path(path: str) -> bool:
    """True when ``path`` looks like a CJK placeholder (no slash, no extension)."""
    return (
        any(lo <= ord(ch) <= hi for ch in path for lo, hi in _CJK_PATH_RANGES)
        and "/" not in path
        and not _PATH_EXT_RE.search(path)
    )


def check_v1_target_repo(
    child_repo: str | None,
    expected_repo: str | None,
    supported: frozenset[str] | set[str],
) -> list[str]:
    """V1: child target_repo matches expected and both are in supported_repos."""
    failures: list[str] = []
    if expected_repo and child_repo != expected_repo:
        failures.append(
            f"V1 target_repo mismatch: expected {expected_repo!r}, got {child_repo!r}"
        )
    if child_repo and child_repo not in supported:
        failures.append(
            f"V1 target_repo unsupported: {child_repo!r} not in supported_repos"
        )
    if expected_repo and expected_repo not in supported:
        failures.append(
            f"V1 expected target_repo unsupported: {expected_repo!r} not in supported_repos"
        )
    return failures


def check_v2_allow_paths(allow_paths: list[str], paths: list[str]) -> list[str]:
    """V2: every change-table path must be covered by allow_paths (fnmatch)."""
    missing = _paths_covered(allow_paths, paths)
    if missing:
        return [f"V2 allow_paths missing: {', '.join(missing)}"]
    return []


def _is_placeholder_only_section(text: str) -> bool:
    lines = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("<!--")
    ]
    if not lines:
        return False
    any_re, standalone_re = _placeholder_res()
    return all(standalone_re.match(ln) or bool(any_re.fullmatch(ln)) for ln in lines)


def _body_has_restricted_placeholder(body: str) -> bool:
    """True when placeholder tokens appear in YAML / standalone lines / heading sections."""
    any_re, standalone_re = _placeholder_res()
    for match in _YAML_FENCE_RE.finditer(body):
        if any_re.search(match.group(1)):
            return True
    for line in body.splitlines():
        if standalone_re.match(line.strip()):
            return True
    parts = _HEADING_SPLIT_RE.split(body)
    # parts: [preamble, heading, content, heading, content, ...]
    idx = 1
    while idx < len(parts):
        content = parts[idx + 1] if idx + 1 < len(parts) else ""
        if _is_placeholder_only_section(content):
            return True
        idx += 2
    return False


def check_v3_cjk_placeholders(
    *,
    body: str | None = None,
    allow_paths: list[str] | None = None,
) -> list[str]:
    """V3: reject unfilled placeholder tokens (not prose mentions) and CJK allow_paths."""
    failures: list[str] = []
    if body is not None and _body_has_restricted_placeholder(body):
        failures.append("V3 CJK placeholder detected")
    if allow_paths:
        for path in allow_paths:
            if is_cjk_placeholder_path(path):
                failures.append(_msg("v3_cjk_path", path=path))
    return failures


def _dependency_refs_unresolved(body: str) -> list[str]:
    deps_heading = get_config().sections["dependencies"]
    section = first_section(body, deps_heading)
    if section is None:
        return []
    failures: list[str] = []
    for line in section.splitlines():
        if not _TABLE_ROW_RE.match(line.strip()):
            continue
        if _TABLE_SEPARATOR_RE.match(line.strip()):
            continue
        if _RESOLVED_ISSUE_REF_RE.search(line):
            # Even when the first cell is a row number (the dependencies table SUB1
            # writes), a resolved `#N` on the same row means the dependency is
            # resolved.
            continue
        for match in _PLAN_REF_RE.finditer(line):
            failures.append(f"unresolved plan ref #{match.group(1)} in dependency table")
    return failures


def check_v6_dependency_refs(body: str, resolved_dep: str) -> list[str]:
    """Pre-creation V6: dependency section declares resolved #N refs."""
    lang = _lang()
    dep = (resolved_dep or "").strip()
    if not dep or dep == lang.no_deps_word:
        return []
    failures = list(_dependency_refs_unresolved(body))
    declared = set(extract_dependencies(body))
    for match in _RESOLVED_ISSUE_REF_RE.finditer(dep):
        issue_num = int(match.group(1))
        if issue_num not in declared:
            failures.append(_msg("v6_dep_section_unresolved", issue=issue_num))
    return failures


def validate_children(
    parent: dict[str, Any],
    children: list[dict[str, Any]],
    *,
    client: ForgePort,
    issue_phases: Mapping[int, Mapping[str, str]] | None = None,
) -> ValidateChildrenResult:
    parent_body = str(parent.get("body") or "")
    parent_milestone = milestone_number(parent)
    supported = get_config().supported_repos
    results: list[ChildValidation] = []

    for child in children:
        child_num = child.get("number")
        if not isinstance(child_num, int):
            continue
        body = str(child.get("body") or "")
        failures: list[str] = []
        unchecked: list[str] = []

        child_repo = _target_repo_from_body(body)
        expected_repo, plan_err = _expected_child_target_repo(parent_body, child)
        if plan_err:
            failures.append(plan_err)
        else:
            failures.extend(check_v1_target_repo(child_repo, expected_repo, supported))

        allow_paths = _allow_paths_from_body(body)
        child_paths = _extract_change_paths(body, repo=child_repo)
        failures.extend(check_v2_allow_paths(allow_paths, child_paths))
        failures.extend(check_v3_cjk_placeholders(body=body))

        unresolved = _dependency_refs_unresolved(body)
        if unresolved:
            failures.extend(unresolved)
        deps = extract_dependencies(body)
        for dep in deps:
            try:
                client.issue_get(dep, fields=["number"])
            except GitHubApiError as exc:
                if exc.status_code == 404:
                    failures.append(f"V4 dependency #{dep} not found")
                else:
                    unchecked.append(f"V4 dependency #{dep} could not be checked: {exc}")
            except Exception as exc:
                unchecked.append(f"V4 dependency #{dep} could not be checked: {exc}")

        if issue_phases is not None:
            recorded = issue_phases.get(child_num)
            child_progress = issue_progress(label_names(child), recorded, get_config())
        else:
            child_progress = issue_progress(label_names(child), None, get_config())
        design = _design_phase_name()
        if design and child_progress.status(design) != "done":
            ns = get_config().label_namespace
            failures.append(f"V5 missing {ns}:{design}-done")
        child_milestone = milestone_number(child)
        if parent_milestone is not None and child_milestone != parent_milestone:
            failures.append(
                f"V5 milestone mismatch: child={child_milestone} parent={parent_milestone}"
            )

        results.append(
            ChildValidation(
                issue=child_num,
                passed=not failures and not unchecked,
                failures=failures,
                unchecked=unchecked,
            )
        )

    incomplete = any(item.unchecked for item in results)
    passed = bool(results) and not incomplete and all(item.passed for item in results)
    return ValidateChildrenResult(passed=passed, results=results)


class _ListingReadError(RuntimeError):
    """A forge listing could not be read (as opposed to being empty)."""


@dataclass(frozen=True, slots=True)
class ChainChildren:
    """Children of a chain parent, or the reason they could not be read."""

    children: tuple[dict[str, Any], ...]
    unreadable_reason: str | None

    @classmethod
    def read(cls, children: Sequence[dict[str, Any]]) -> ChainChildren:
        return cls(children=tuple(children), unreadable_reason=None)

    @classmethod
    def unreadable(
        cls, reason: str, children: Sequence[dict[str, Any]] = ()
    ) -> ChainChildren:
        return cls(children=tuple(children), unreadable_reason=reason)


def _list_milestone_children(client: ForgePort, milestone_number: int) -> list[dict[str, Any]]:
    path = f"issues?state=all&milestone={milestone_number}&per_page=100"
    try:
        raw = api_request(client, path, paginate=True)
    except NotImplementedError:
        # No milestone listing on this client: nothing to check, not a read failure.
        return []
    except Exception as first:
        logger.debug("paginated milestone listing failed, retrying once: %s", first)
        try:
            raw = api_request(client, path)
        except Exception as exc:
            logger.warning("milestone listing failed after retry: %s", exc)
            raise _ListingReadError(f"milestone listing failed: {exc}") from exc
    if not isinstance(raw, list):
        raise _ListingReadError(f"milestone listing returned {type(raw).__name__}")
    children: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if item.get("pull_request") is not None:
            continue
        children.append(item)
    return children


def read_chain_children(
    client: ForgePort,
    parent_number: int,
    parent: dict[str, Any],
) -> ChainChildren:
    """Read children via ``list_sub_issues``, with milestone API fallback.

    Unlike :func:`list_chain_children`, a listing that could not be read is
    reported as unreadable instead of being folded into "no children".
    """
    children: list[dict[str, Any]] = []
    primary_failure: str | None = None
    list_fn = getattr(client, "list_sub_issues", None)
    if callable(list_fn):
        try:
            raw = list_fn(parent_number)
        except Exception as exc:
            primary_failure = f"list_sub_issues failed: {exc}"
        else:
            if isinstance(raw, list):
                children = [item for item in raw if isinstance(item, dict)]
            else:
                primary_failure = f"list_sub_issues returned {type(raw).__name__}"

    fallback_failure: str | None = None
    if not children:
        parent_milestone = milestone_number(parent)
        if parent_milestone is not None:
            try:
                children = _list_milestone_children(client, parent_milestone)
            except _ListingReadError as exc:
                fallback_failure = str(exc)

    children = [child for child in children if child.get("number") != parent_number]
    if children:
        return ChainChildren.read(children)
    reasons = [r for r in (primary_failure, fallback_failure) if r]
    if reasons:
        return ChainChildren.unreadable("; ".join(reasons))
    return ChainChildren.read(())


def list_chain_children(
    client: ForgePort,
    parent_number: int,
    parent: dict[str, Any],
) -> list[dict[str, Any]]:
    """List children via ``list_sub_issues``, with milestone API fallback.

    Returns ``[]`` when the listing cannot be read and logs the reason.
    """
    result = read_chain_children(client, parent_number, parent)
    if result.unreadable_reason is not None:
        logger.warning(
            "child list of parent %s is unreadable (%s); "
            "retry when the forge listing API answers",
            parent_number,
            result.unreadable_reason,
        )
    return list(result.children)


def _has_request(
    store: QueueStore | None, snap: QueueSnapshot, issue: int, phase: str
) -> bool:
    """True when an active or successfully-completed request exists for issue+phase.

    Completed requests with outcome in ``rejected`` / ``dequeued`` / ``skipped``
    do not count as already enqueued (chain may re-enqueue after deps resolve),
    except a dequeue made by a person: it counts until a newer request exists.
    """
    _ = store
    if snap.operator_dequeued(issue, phase):
        return True
    positive_completed = {
        rid
        for rid in snap.completed_request_ids
        if (snap.request_meta.get(rid) or {}).get("outcome") not in _TERMINAL_NEGATIVE_OUTCOMES
    }
    seen: set[str] = (
        set(snap.active_order)
        | positive_completed
        | {entry.request_id for entry in snap.waiting_deps}
    )
    for rid in seen:
        req = snap.requests.get(rid)
        if req is not None and req.issue == issue and req.phase == phase:
            return True
    return False


def _enqueue_chain(
    store: QueueStore,
    *,
    issue: int,
    phase: str,
    priority: str,
) -> None:
    store.enqueue(
        issue=issue,
        phase=phase,
        source="milestone-chain",
        actor_kind="automation",
        priority=priority,
        requested_by=["milestone-chain"],
        requested_at=datetime.now(timezone.utc).isoformat(),
    )


def list_scope_milestone_parents(client: ForgePort) -> list[dict[str, Any]]:
    """Open issues labeled with the configured milestone label (candidate chain parents)."""
    milestone = get_config().milestone_label
    if not milestone:
        return []
    query = f"issues?state=open&labels={milestone}&per_page=100"
    try:
        raw = api_request(
            client,
            query,
            paginate=True,
        )
    except Exception:
        try:
            raw = api_request(client, query)
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if item.get("pull_request") is not None:
            continue
        out.append(item)
    return out


def _candidate_parents(
    store: QueueStore,
    snap: QueueSnapshot,
    client: ForgePort,
) -> set[int]:
    candidates: set[int] = set()
    for key, entry in snap.milestone_chains.items():
        if isinstance(entry, dict) and entry.get("closed_parent"):
            continue
        try:
            candidates.add(int(key))
        except ValueError:
            continue
    for entry in snap.in_flight:
        issue = entry.get("issue")
        if isinstance(issue, int):
            candidates.add(issue)
    for item in list_scope_milestone_parents(client):
        number = item.get("number")
        if isinstance(number, int):
            candidates.add(number)
    return candidates


def _halt_chain(store: QueueStore, parent: int, reason: str) -> None:
    before = store.get_milestone_chain(parent).get("stage")
    patch: dict[str, Any] = {"stage": "halted", "halted_reason": reason}
    if before and before != "halted":
        patch["stage_before_halt"] = before
    store.update_milestone_chain(parent, patch)


def _ensure_parent_comment(client: ForgePort, parent: int, body: str, marker: str) -> None:
    try:
        comments = client.get_issue_comments(parent)
    except Exception:
        comments = []
    if not isinstance(comments, list):
        comments = []
    for comment in comments:
        if marker in str(comment.get("body") or ""):
            return
    client.issue_comment(parent, f"{body}\n\n{marker}")


def advance_milestone_chains(
    store: QueueStore,
    client: ForgePort,
    config: IssuesmithConfig | MilestoneChainConfig | None = None,
) -> None:
    if isinstance(config, MilestoneChainConfig):
        chain_cfg = config
    else:
        cfg = config or get_config()
        chain_cfg = cfg.milestone_chain
    if not chain_cfg.enabled:
        return

    pruned = set(store.prune_milestone_chains())
    snap = store.snapshot()
    # C0 (design-phase in_flight release) moved to queue.dispatch_one generic path (#2980).
    parents = _candidate_parents(store, snap, client)
    skipped_closed = 0

    for parent_num in sorted(parents):
        chain = store.get_milestone_chain(parent_num)
        if chain.get("stage") == "halted":
            continue
        if parent_num in pruned or chain.get("closed_parent"):
            skipped_closed += 1
            continue
        try:
            parent = client.issue_get(
                parent_num,
                fields=["state", "labels", "body", "milestone", "number", "title"],
            )
        except Exception as exc:
            logger.warning(
                "milestone chain: could not read parent issue #%s (%s); skipping this tick",
                parent_num,
                exc,
            )
            continue
        parent.setdefault("number", parent_num)
        labels = label_names(parent)
        if not get_config().is_milestone(labels):
            continue

        split_phase = _split_phase_name()
        design_phase = _design_phase_name()
        impl_phase = _implementation_phase_name()
        if not split_phase or not design_phase or not impl_phase:
            continue

        parent_progress = _issue_progress(parent, snap, issue_num=parent_num)
        # C1: design-phase done → enqueue split (creation is host phase responsibility).
        if (
            parent_progress.status(design_phase) == "done"
            and not _sub_phase_active(parent_progress)
            and not _has_request(store, snap, parent_num, split_phase)
        ):
            _enqueue_chain(
                store,
                issue=parent_num,
                phase=split_phase,
                priority=chain_cfg.child_priority,
            )
            store.update_milestone_chain(parent_num, {"stage": "sub_enqueued"})
            snap = store.snapshot()

        snap = store.snapshot()
        parent_progress = _issue_progress(parent, snap, issue_num=parent_num)
        if parent_progress.status(split_phase) != "done":
            continue

        snap = store.snapshot()
        chain = store.get_milestone_chain(parent_num)
        if chain.get("stage") == "halted":
            continue

        chain_children = read_chain_children(client, parent_num, parent)
        if chain_children.unreadable_reason is not None:
            logger.warning(
                "milestone chain: child list of parent #%s is unreadable (%s); "
                "retrying on the next tick",
                parent_num,
                chain_children.unreadable_reason,
            )
            continue
        children = list(chain_children.children)

        # C2: validate children and enqueue develop.
        if chain.get("stage") != "children_validated":
            if not children:
                _ensure_parent_comment(
                    client,
                    parent_num,
                    _msg("chain_no_children"),
                    "<!-- issuesmith:milestone-chain:no-children -->",
                )
                _halt_chain(store, parent_num, "no children")
                continue

            pre_dispatch = [c for c in children if _is_pre_dispatch(c, snap)]
            if pre_dispatch:
                validation = validate_children(
                    parent,
                    pre_dispatch,
                    client=client,
                    issue_phases=snap.issue_phases,
                )
            else:
                validation = ValidateChildrenResult(passed=True, results=[])
            if validation.incomplete:
                logger.warning(
                    "milestone chain: validation of parent #%s is incomplete (%s); "
                    "retrying on the next tick",
                    parent_num,
                    "; ".join(t for item in validation.results for t in item.unchecked),
                )
                continue
            if not validation.passed:
                items = [
                    _msg("chain_validation_item", issue=item.issue, failures="; ".join(item.failures))
                    for item in validation.results
                    if not item.passed
                ]
                _ensure_parent_comment(
                    client,
                    parent_num,
                    _msg("chain_validation_failed", items="\n".join(items)),
                    "<!-- issuesmith:milestone-chain:validation-failed -->",
                )
                _halt_chain(store, parent_num, "validation failed")
                continue

            store.update_milestone_chain(parent_num, {"stage": "children_validated"})
            if not chain_cfg.auto_develop:
                continue

            chain = store.get_milestone_chain(parent_num)

        # C3: enqueue develop for children whose dependencies are done (every tick).
        if chain.get("stage") == "children_validated" and chain_cfg.auto_develop:
            snap = store.snapshot()
            pre_dispatch = [c for c in children if _is_pre_dispatch(c, snap)]
            for child in sorted(pre_dispatch, key=lambda item: int(item.get("number") or 0)):
                child_num = child.get("number")
                if not isinstance(child_num, int):
                    continue
                if _has_request(store, snap, child_num, impl_phase):
                    continue
                if _child_deps_blocked(client, child):
                    continue
                _enqueue_chain(
                    store,
                    issue=child_num,
                    phase=impl_phase,
                    priority=chain_cfg.child_priority,
                )
            snap = store.snapshot()

        # C4: all children terminal → auto-close parent .
        if not children:
            continue
        statuses: list[tuple[int, str]] = []
        for child in children:
            child_num = child.get("number")
            if not isinstance(child_num, int):
                continue
            statuses.append((child_num, _classify_child_terminal(client, child_num)))
        if not statuses or any(status == "open" for _, status in statuses):
            continue

        # A child consolidated into a merged sibling of this chain counts as merged.
        status_by_num = dict(statuses)
        statuses = [
            (
                num,
                "merged"
                if status == "closed_without_merge"
                and status_by_num.get(_consolidated_into(client, num) or -1) == "merged"
                else status,
            )
            for num, status in statuses
        ]

        chain = store.get_milestone_chain(parent_num)
        if chain.get("closed_parent"):
            continue
        merged = [num for num, status in statuses if status == "merged"]
        not_planned = [num for num, status in statuses if status == "closed_without_merge"]
        if not not_planned:
            child_refs = ", ".join(f"#{num}" for num, _ in statuses)
            _ensure_parent_comment(
                client,
                parent_num,
                _msg("chain_all_done_closed", children=child_refs),
                "<!-- issuesmith:milestone-chain:all-done -->",
            )
            client.issue_close(parent_num, reason="completed")
        else:
            none_text = _msg("none_item").removeprefix("- ")

            def _refs(nums: list[int]) -> str:
                return ", ".join(f"#{n}" for n in nums) if nums else none_text

            _ensure_parent_comment(
                client,
                parent_num,
                _msg(
                    "chain_all_terminal_closed",
                    merged=_refs(merged),
                    not_planned=_refs(not_planned),
                ),
                "<!-- issuesmith:milestone-chain:all-terminal -->",
            )
            client.issue_close(
                parent_num, reason="completed" if merged else "not_planned"
            )
        store.update_milestone_chain(
            parent_num,
            {"notified_all_done": True, "closed_parent": True},
        )

    print(
        f"[tick] milestone chains candidates={len(parents)} "
        f"skipped_closed={skipped_closed} pruned={len(pruned)}",
        file=sys.stderr,
    )


def _sub_issues_summary(client: ForgePort, parent: int, parent_issue: dict[str, Any]) -> dict[str, int]:
    """Resolve sub_issues_summary from client helper or issue payload."""
    summary_fn = getattr(client, "sub_issues_summary", None)
    if callable(summary_fn):
        try:
            raw = summary_fn(parent)
        except Exception:
            raw = None
        if isinstance(raw, dict):
            return {
                "total": int(raw.get("total", 0) or 0),
                "completed": int(raw.get("completed", 0) or 0),
                "percent_completed": int(raw.get("percent_completed", 0) or 0),
            }
    embedded = parent_issue.get("sub_issues_summary")
    if isinstance(embedded, dict):
        return {
            "total": int(embedded.get("total", 0) or 0),
            "completed": int(embedded.get("completed", 0) or 0),
            "percent_completed": int(embedded.get("percent_completed", 0) or 0),
        }
    return {"total": 0, "completed": 0, "percent_completed": 0}


def _format_chain_waiting_line(
    *,
    parent: int,
    parent_issue: dict[str, Any],
    chain: dict[str, Any],
    store: QueueStore,
    snap: QueueSnapshot,
    client: ForgePort,
) -> str:
    """One-line summary of what the milestone chain is waiting for next."""
    stage = str(chain.get("stage") or "-")
    if chain.get("halted_reason"):
        return f"chain: halted ({chain['halted_reason']})"

    parent_progress = _issue_progress(parent_issue, snap, issue_num=parent)
    split_phase = _split_phase_name()
    impl_phase = _implementation_phase_name()

    def _active_req(issue: int, phase: str) -> str | None:
        for rid in snap.active_order:
            req = snap.requests.get(rid)
            if req is not None and req.issue == issue and req.phase == phase:
                return rid[:8]
        return None

    if not split_phase or not impl_phase:
        return f"chain: {stage} (phase not configured)"
    if parent_progress.status(split_phase) != "done":
        rid = _active_req(parent, split_phase)
        split_done = f"{split_phase}-done"
        if rid:
            return (
                f"chain: {stage} (sub request {rid} active, waiting for {split_done})"
            )
        return f"chain: {stage} (no sub request yet, waiting to enqueue {split_phase})"

    children = list_chain_children(client, parent, parent_issue)
    waiting_deps: list[int] = []
    pending_develop: list[int] = []
    for child in children:
        child_num = child.get("number")
        if not isinstance(child_num, int):
            continue
        body = str(child.get("body") or "")
        deps = extract_dependencies(body)
        if deps:
            result = check_dependencies(deps, client=client)
            if result.decision != "PASS":
                waiting_deps.append(child_num)
                continue
        if not _has_request(store, snap, child_num, impl_phase):
            pending_develop.append(child_num)

    if waiting_deps:
        deps_txt = ", ".join(f"#{n}" for n in waiting_deps)
        rid = _active_req(parent, split_phase)
        if rid:
            return (
                f"chain: {stage} (sub request {rid} active, waiting for deps {deps_txt})"
            )
        return f"chain: {stage} (waiting for deps {deps_txt})"
    if pending_develop:
        kids = ", ".join(f"#{n}" for n in pending_develop)
        return f"chain: {stage} (ready to enqueue {impl_phase} for {kids})"
    return f"chain: {stage}"


def _milestone_child_row(
    child: dict[str, Any], *, client: ForgePort, snap: QueueSnapshot
) -> dict[str, Any]:
    child_num = int(child.get("number") or 0)
    phase = _child_phase_token(_issue_progress(child, snap, issue_num=child_num))
    body = str(child.get("body") or "")
    target_repo = _target_repo_from_body(body) or ""
    deps = extract_dependencies(body)
    if deps:
        result = check_dependencies(deps, client=client)
        deps_ok = result.decision == "PASS"
    else:
        deps_ok = True
    return {
        "number": child_num,
        "title": str(child.get("title") or ""),
        "target_repo": target_repo,
        "phase": phase,
        "deps_ok": deps_ok,
        "pr": None,
    }


def _milestone_status_data(
    parent: int, client: ForgePort, store: QueueStore
) -> dict[str, Any]:
    """Collect what both the text and the JSON ``milestone status`` render."""
    try:
        parent_issue = client.issue_get(
            parent,
            fields=["state", "labels", "body", "milestone", "number", "title", "sub_issues_summary"],
        )
    except Exception as exc:
        raise IssuesmithError(
            f"failed to fetch parent #{parent}: {exc}",
            code="FAILED",
            hint="verify GitHub API access and the parent issue number",
        ) from exc

    snap = store.snapshot()
    chain = store.get_milestone_chain(parent)
    return {
        "parent_issue": parent_issue,
        "snap": snap,
        "chain": chain,
        "parent_state": str(parent_issue.get("state") or "-"),
        "stage": str(chain.get("stage") or "-"),
        "summary": _sub_issues_summary(client, parent, parent_issue),
        "waiting_line": _format_chain_waiting_line(
            parent=parent,
            parent_issue=parent_issue,
            chain=chain,
            store=store,
            snap=snap,
            client=client,
        ),
        "children_raw": list_chain_children(client, parent, parent_issue),
    }


def _milestone_status_json(
    parent: int, data: dict[str, Any], client: ForgePort
) -> dict[str, Any]:
    children = [
        _milestone_child_row(child, client=client, snap=data["snap"])
        for child in sorted(data["children_raw"], key=lambda item: int(item.get("number") or 0))
    ]
    summary = data["summary"]
    return {
        "parent": parent,
        "state": data["parent_state"],
        "stage": data["stage"],
        "halted_reason": data["chain"].get("halted_reason"),
        "progress": {
            "total": summary["total"],
            "completed": summary["completed"],
            "percent_completed": summary["percent_completed"],
        },
        "children": children,
        "next": data["waiting_line"],
    }


def milestone_status_payload(
    parent: int,
    *,
    client: ForgePort | None = None,
    store: QueueStore | None = None,
) -> dict[str, Any]:
    """Return the dict ``milestone status --json`` prints."""
    client = client or get_forge()
    store = store or QueueStore()
    data = _milestone_status_data(parent, client, store)
    return _milestone_status_json(parent, data, client)


def milestone_status(
    parent: int,
    *,
    as_json: bool = False,
    client: ForgePort | None = None,
    store: QueueStore | None = None,
) -> int:
    client = client or get_forge()
    store = store or QueueStore()
    try:
        data = _milestone_status_data(parent, client, store)
    except IssuesmithError as exc:
        return fail(exc.code, exc.message, exc.hint)
    if as_json:
        print(json.dumps(_milestone_status_json(parent, data, client), ensure_ascii=False))
        return 0

    chain = data["chain"]
    parent_issue = data["parent_issue"]
    snap = data["snap"]
    parent_state = data["parent_state"]
    stage = data["stage"]
    summary = data["summary"]
    waiting_line = data["waiting_line"]
    children_raw = data["children_raw"]

    print(f"milestone chain #{parent}: stage={stage}")
    print(f"  {waiting_line}")
    print(f"  state: {parent_state}")
    if chain.get("halted_reason"):
        print(f"  halted_reason: {chain['halted_reason']}")
    if chain.get("notified_all_done"):
        print("  notified_all_done: true")
    if chain.get("closed_parent"):
        print("  closed_parent: true")

    print(
        "  sub_issues_summary: "
        f"total={summary['total']} "
        f"completed={summary['completed']} "
        f"percent_completed={summary['percent_completed']}"
    )

    if not children_raw and milestone_number(parent_issue) is None:
        print("  children: (none; no sub-issues and no milestone object on parent)")
        return 0

    print(f"{'#':>6}  {'title':<40}  {'target_repo':<28}  {'phase':<12}  {'deps':<8}  pr")
    print("-" * 100)
    for child in sorted(children_raw, key=lambda item: int(item.get("number") or 0)):
        child_num = int(child.get("number") or 0)
        title = str(child.get("title") or "")[:40]
        phase = _child_phase_token(_issue_progress(child, snap, issue_num=child_num))
        body = str(child.get("body") or "")
        target_repo = _target_repo_from_body(body) or ""
        deps = extract_dependencies(body)
        if deps:
            result = check_dependencies(deps, client=client)
            dep_state = "ok" if result.decision == "PASS" else "block"
        else:
            dep_state = "-"
        print(
            f"{child_num:>6}  {title:<40}  {target_repo:<28}  {phase:<12}  {dep_state:<8}  -"
        )
    return 0


def milestone_resume_payload(
    parent: int, *, store: QueueStore | None = None
) -> dict[str, Any]:
    """Resume a halted chain; return ``{"parent": p, "resumed": True}``."""
    store = store or QueueStore()
    if store.resume_milestone_chain(parent):
        return {"parent": parent, "resumed": True}
    raise IssuesmithError(
        f"chain for #{parent} is not halted",
        code="FAILED",
        hint="halt the milestone chain before calling milestone resume",
    )


def milestone_resume(parent: int, *, store: QueueStore | None = None) -> int:
    try:
        milestone_resume_payload(parent, store=store)
    except IssuesmithError as exc:
        return fail(exc.code, exc.message, exc.hint)
    print(f"milestone chain #{parent}: resumed")
    return 0


def milestone_consolidate(child: int, into: int, *, client: ForgePort | None = None) -> int:
    """Mark ``child`` as consolidated into ``into``: marker comment, rejected, closed."""
    if child == into:
        return fail(
            "INVALID_VALUE",
            "child and --into must differ",
            "pass distinct child and --into issue numbers",
        )
    client = client or get_forge()
    try:
        child_issue = client.issue_get(child, fields=["state", "labels", "number"])
        client.issue_get(into, fields=["state", "number"])
    except Exception as exc:
        return fail(
            "FAILED",
            f"failed to fetch issue: {exc}",
            "verify GitHub API access and the child/into issue numbers",
        )
    _ensure_parent_comment(
        client, child, _msg("consolidated_into", sibling=into), _consolidated_marker(into)
    )
    rejected = f"{get_config().label_namespace}:rejected"
    if rejected not in label_names(child_issue):
        client.issue_update(child, labels_add=[rejected], labels_remove=[])
    if str(child_issue.get("state", "")).upper() == "OPEN":
        client.issue_close(child, reason="not_planned")
    print(f"milestone consolidate: #{child} -> #{into}")
    return 0


# ---------------------------------------------------------------------------
# SUB1 split-plan parser, dependency resolution, child body, preflight (#4276)
# ---------------------------------------------------------------------------

_SUB1_DEP_REF_RE = re.compile(r"#(\d+)")
# Not a language pack field (#4469): an English literal, matched as a heading substring.
_BREAKING_CHANGE_HEADING = "Breaking Change Impact"


class SplitPlanError(IssuesmithError, ValueError):
    code = "INVALID_VALUE"

    def __init__(self, violations: Sequence[str]) -> None:
        self.violations = tuple(violations)
        message = "; ".join(self.violations)
        super().__init__(
            message,
            hint=(
                "the number column must be digits only (e.g. 1) and each row "
                "must have as many cells as the header"
            ),
        )


@dataclass
class PlanRow:
    row_num: int
    title: str
    repo: str
    scope: str
    dep_raw: str


@dataclass
class Sub1State:
    resolved_logs: list[str] = field(default_factory=list)
    excluded_milestone_logs: list[str] = field(default_factory=list)
    unresolved_forward_logs: list[str] = field(default_factory=list)
    validation_failures: list[str] = field(default_factory=list)
    created_issues: list[str] = field(default_factory=list)
    row_to_issue: dict[int, int] = field(default_factory=dict)
    created_children: list[dict[str, Any]] = field(default_factory=list)


def sub1_safe_metadata(body: str) -> dict[str, Any]:
    try:
        return parse_issue_metadata(body)
    except ValueError:
        return parse_frontmatter_fields(body) or {}


def parse_split_plan(
    body: str, *, parent_target_repo: str
) -> tuple[list[PlanRow], bool]:
    """Parse the configured split-plan table by header names (column order not fixed)."""
    section = _plan_section(body)
    if section is None:
        return [], False
    rows = _parse_table_rows(section)
    if len(rows) <= 1:
        return [], False
    header = [cell.strip().strip("`") for cell in rows[0]]

    def _idx(*names: str, exact: bool = False) -> int | None:
        for name in names:
            for i, cell in enumerate(header):
                if cell == name or (not exact and name in cell):
                    return i
        return None

    columns = _lang().sub_plan_columns
    num_i = _idx(columns[0], exact=True)
    title_i = _idx(columns[1])
    repo_i = _idx(columns[2])
    scope_i = _idx(columns[3])
    dep_i = _idx(columns[4])
    if num_i is None or title_i is None:
        return [], repo_i is not None

    has_repo = repo_i is not None
    plan_rows: list[PlanRow] = []
    violations: list[str] = []
    for row_idx, row in enumerate(rows[1:], start=1):
        if all(not cell.strip() for cell in row):
            continue
        if len(row) <= max(num_i, title_i):
            violations.append(f'split plan row {row_idx}: {" | ".join(row)}')
            continue
        num_raw = row[num_i].strip()
        if not num_raw.isdigit():
            violations.append(f'split plan row {row_idx}: {" | ".join(row)}')
            continue
        title = row[title_i].strip()
        scope = row[scope_i].strip() if scope_i is not None and len(row) > scope_i else ""
        dep_raw = row[dep_i].strip() if dep_i is not None and len(row) > dep_i else ""
        if has_repo and repo_i is not None and len(row) > repo_i:
            repo = row[repo_i].strip().strip("`")
        else:
            repo = parent_target_repo
        plan_rows.append(
            PlanRow(
                row_num=int(num_raw),
                title=title,
                repo=repo,
                scope=scope,
                dep_raw=dep_raw,
            )
        )
    if violations:
        raise SplitPlanError(violations)
    plan_rows.sort(key=lambda r: r.row_num)
    return plan_rows, has_repo


def resolve_dependencies(
    dep_raw: str,
    *,
    table_row_count: int,
    row_to_issue: dict[int, int],
    client: ForgePort,
    state: Sub1State,
) -> str:
    """Resolve plan-row dependency tokens to concrete Issue numbers."""
    no_deps = _lang().no_deps_word
    dep = (dep_raw or "").strip()
    if not dep or dep == no_deps:
        return no_deps
    seen: list[int] = []
    labels_cache: dict[int, list[str]] = {}

    def _repl(k: int) -> str:
        first = k not in seen
        if first:
            seen.append(k)
        if k <= table_row_count:
            if k in row_to_issue:
                target = f"#{row_to_issue[k]}"
                if first:
                    state.resolved_logs.append(_msg("log_resolved", row=k, target=target))
                return target
            if first:
                state.unresolved_forward_logs.append(_msg("log_unresolved_forward", row=k))
            return f"#{k}"
        if k not in labels_cache:
            try:
                issue = client.issue_get(k, fields=["labels"])
                labels_cache[k] = sorted(label_names(issue))
            except Exception:
                labels_cache[k] = []
        if get_config().is_milestone(labels_cache[k]):
            if first:
                state.excluded_milestone_logs.append(
                    _msg(
                        "log_excluded_milestone",
                        issue=k,
                        milestone_label=get_config().milestone_label or "the milestone label",
                    )
                )
            return ""
        return f"#{k}"

    resolved = replace_plan_dep_refs(dep, _repl)
    resolved = re.sub(r"\s+", " ", resolved).strip(" ,;|")
    if not resolved or resolved == no_deps:
        return no_deps
    return resolved


def allow_paths_for_row(parent_body: str, row: PlanRow) -> list[str]:
    """allow_paths for ROW_REPO from the ``#### <sub_header_prefix>N:`` change table."""
    sub_body = sub_block(parent_body, row.row_num)
    if not sub_body:
        return []
    paths: list[str] = []
    for path in change_paths_for_repo(sub_body, row.repo):
        if path.startswith("/var/tmp/"):
            print(f"WARN: skip invalid allow_path {path!r}", file=sys.stderr)
            continue
        if any(path.startswith(prefix) for prefix in get_config().path_env_prefixes):
            continue
        paths.append(path)
    return paths


def _sub1_build_dep_section(
    resolved_dep: str, *, row_repo: str, client: ForgePort
) -> str:
    lang = _lang()
    if not resolved_dep or resolved_dep == lang.no_deps_word:
        return f"## {lang.sections['dependencies']}\n\n{lang.no_deps_word}\n"
    nums = [int(m.group(1)) for m in _SUB1_DEP_REF_RE.finditer(resolved_dep)]
    if not nums:
        return ""
    header = lang.dependencies_table_header.strip()
    lines = [
        f"## {lang.sections['dependencies']}",
        "",
        header,
        "|" + "---|" * (header.count("|") - 1),
    ]
    cross_repo = False
    for idx, num in enumerate(nums, start=1):
        try:
            data = client.issue_get(num, fields=["title", "state", "body"])
        except Exception:
            data = {"title": "?", "state": "UNKNOWN", "body": ""}
        title = str(data.get("title") or "?")
        state = str(data.get("state") or "?")
        dep_repo = str(sub1_safe_metadata(str(data.get("body") or "")).get("target_repo") or "")
        host_repo = get_config().repo
        if row_repo == host_repo and dep_repo and dep_repo != host_repo:
            cross_repo = True
        lines.append(_msg("child_dependency_row", index=idx, issue=num, title=title, state=state))
    if cross_repo:
        lines.append("")
        lines.append(_msg("child_cross_repo_note"))
    return "\n".join(lines) + "\n"


def _sub1_subsection_value(text: str) -> str:
    return re.sub(r"\A[^\w\s]", "", text.strip()).strip()


def _sub1_section_parts(parent_body: str, row_num: int) -> dict[str, str]:
    block = sub_block(parent_body, row_num)
    if not block:
        return {}
    scope, design, files, ac = _lang().sub_design_subsections
    return {
        "scope": _sub1_subsection_value(subsection_text(block, scope)),
        "design": _sub1_subsection_value(subsection_text(block, design)),
        "files": subsection_text(block, files).strip(),
        "ac": _sub1_subsection_value(subsection_text(block, ac)),
    }


PARENT_SECTION_BEGIN = "<!-- issuesmith:parent-section:begin -->"
PARENT_SECTION_END = "<!-- issuesmith:parent-section:end -->"
PARENT_SECTION_BLOCK_RE = re.compile(
    re.escape(PARENT_SECTION_BEGIN) + r".*?" + re.escape(PARENT_SECTION_END) + r"\n?",
    re.DOTALL,
)
_ATX_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _lines_outside_fences(text: str) -> list[tuple[str, bool]]:
    """(line, in_fence) for each line of *text*; fence delimiter lines count as inside."""
    result: list[tuple[str, bool]] = []
    fence: str | None = None
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if fence is None:
            if m:
                fence = m.group(1)
                result.append((line, True))
            else:
                result.append((line, False))
        else:
            result.append((line, True))
            if m and m.group(1) == fence:
                fence = None
    return result


def parent_section_refs(block: str) -> list[str]:
    """Headings named as ``<parent_issue_label> § "<heading>"`` in *block*.

    In order of first appearance, without duplicates; fenced code is ignored.
    """
    pattern = re.compile(
        re.escape(_lang().parent_issue_label) + r'\s*§\s*"([^"\n]+)"'
    )
    refs: list[str] = []
    for line, in_fence in _lines_outside_fences(block):
        if in_fence:
            continue
        for m in pattern.finditer(line):
            heading = m.group(1).strip()
            if heading and heading not in refs:
                refs.append(heading)
    return refs


def resolve_parent_section(parent_body: str, heading: str) -> tuple[str | None, str]:
    """Content of the parent's H2/H3 section named *heading*.

    Returns ``(text, "")`` on success, else ``(None, reason)`` with reason one of
    ``"not found"``, ``"is ambiguous"``, ``"contains sub blocks"``.
    The text has heading lines demoted by one level.
    """
    lines = _lines_outside_fences(parent_body)
    headings: list[tuple[int, int, str]] = []
    for idx, (line, in_fence) in enumerate(lines):
        if in_fence:
            continue
        m = _ATX_HEADING_RE.match(line)
        if m:
            headings.append((idx, len(m.group(1)), m.group(2).strip()))
    wanted = heading.strip()
    hits = [h for h in headings if h[1] in (2, 3) and h[2] == wanted]
    if not hits:
        return None, "not found"
    if len(hits) > 1:
        return None, "is ambiguous"
    start, level, _text = hits[0]
    end = len(lines)
    for idx, lvl, _t in headings:
        if idx > start and lvl <= level:
            end = idx
            break
    content = lines[start + 1 : end]
    sub_re = sub_header_re()
    if any(not in_fence and sub_re.match(line) for line, in_fence in content):
        return None, "contains sub blocks"
    out: list[str] = []
    for line, in_fence in content:
        if not in_fence:
            m = _ATX_HEADING_RE.match(line)
            if m:
                line = "#" * min(len(m.group(1)) + 1, 6) + line[len(m.group(1)) :]
        out.append(line)
    return "\n".join(out).strip("\n"), ""


def parent_section_violations(parent_body: str, block: str) -> list[str]:
    """``parent section "<heading>" <reason>`` for each unresolvable ref of *block*."""
    problems: list[str] = []
    for heading in parent_section_refs(block):
        text, reason = resolve_parent_section(parent_body, heading)
        if text is None:
            problems.append(f'parent section "{heading}" {reason}')
    return problems


def parent_section_blocks(parent_body: str, block: str) -> list[str]:
    """Marked blocks to append to a child's design section, one per resolvable ref."""
    blocks: list[str] = []
    for heading in parent_section_refs(block):
        text, _reason = resolve_parent_section(parent_body, heading)
        if text is None:
            continue
        blocks.append(
            "\n".join(
                [PARENT_SECTION_BEGIN, f"### {heading}", text, PARENT_SECTION_END]
            )
        )
    return blocks


def build_child_body(
    *,
    parent_body: str,
    parent_number: int,
    row: PlanRow,
    resolved_dep: str,
    client: ForgePort,
    parent_labels: list[str],
    allow_paths: list[str] | None = None,
) -> str:
    """Build a child Issue body from parent design and a split-plan row."""
    parent_meta = sub1_safe_metadata(parent_body)
    if allow_paths is None:
        allow_paths = allow_paths_for_row(parent_body, row)
    yaml_lines = [f"target_repo: {row.repo}"]
    base = parent_meta.get("base_branch")
    if isinstance(base, str) and base.strip():
        yaml_lines.append(f"base_branch: {base.strip()}")
    if allow_paths:
        yaml_lines.append("allow_paths:")
        for path in allow_paths:
            yaml_lines.append(f'  - "{path}"')
    host_allow = parent_meta.get("host_allow_paths")
    if isinstance(host_allow, list) and host_allow:
        yaml_lines.append("host_allow_paths:")
        for path in host_allow:
            if isinstance(path, str):
                yaml_lines.append(f'  - "{path}"')

    lang = _lang()
    sections = lang.sections
    derived = (
        f"> {lang.parent_issue_label} #{parent_number}"
        f" {lang.sub_header_prefix}{row.row_num} {lang.derived_from_phrase}"
    )
    parts = [
        "```yaml",
        *yaml_lines,
        "```",
        "",
        f"{lang.parent_issue_label}: #{parent_number}",
        "",
    ]
    dep_section = _sub1_build_dep_section(resolved_dep, row_repo=row.repo, client=client)
    if dep_section:
        parts.append(dep_section)

    sub = _sub1_section_parts(parent_body, row.row_num)
    scope_heading = lang.sub_design_subsections[0]
    if sub:
        parts.append(f"## {scope_heading}")
        parts.append(sub.get("scope") or row.scope or "")
        parts.append("")
        parts.append(f"## {sections['design']}")
        parts.append(derived)
        parts.append("")
        if sub.get("design"):
            parts.append(sub["design"])
            parts.append("")
        for section_block in parent_section_blocks(
            parent_body, sub_block(parent_body, row.row_num)
        ):
            parts.append(section_block)
            parts.append("")
        if sub.get("files"):
            parts.append(f"## {sections['changed_files']}")
            parts.append(sub["files"])
            parts.append("")
        parts.append(f"## {sections['acceptance_criteria']}")
        parts.append(sub.get("ac") or _msg("child_from_parent_ac"))
        parts.append("")
    else:
        parts.append(f"## {scope_heading}")
        parts.append(row.scope or "")
        parts.append("")
        design = get_section(parent_body, sections["design"]) or ""
        parts.append(f"## {sections['design']}")
        parts.append(derived)
        parts.append("")
        parts.append(design.strip())
        parts.append("")
        ac = get_section(parent_body, sections["acceptance_criteria"]) or get_section_by_keyword(
            parent_body, sections["acceptance_criteria"]
        )
        parts.append(f"## {sections['acceptance_criteria']}")
        parts.append((ac or "").strip())
        parts.append("")

    if "scope:migration" in parent_labels:
        impact = sections["impact_survey"]
        filtered = _sub1_filter_parent_section(parent_body, row.row_num, impact)
        if filtered:
            parts.append(f"## {impact}")
            parts.append(filtered)
            parts.append("")
    breaking = _sub1_filter_parent_section(parent_body, row.row_num, _BREAKING_CHANGE_HEADING)
    if breaking:
        parts.append(f"## {_BREAKING_CHANGE_HEADING}")
        parts.append(breaking)
        parts.append("")

    return "\n".join(parts).rstrip() + "\n"


def _sub1_filter_parent_section(parent_body: str, row_num: int, heading: str) -> str:
    """Rows of the parent's H2 section whose heading contains ``heading``, filtered to
    the paths in the ``#### <sub_header_prefix><row_num>:`` change table."""
    block = sub_block(parent_body, row_num)
    sub_paths = [path for _repo, path, _kind in extract_change_table_rows(block)]
    # Partial match: hosts may suffix the heading, e.g. ``## <impact survey> (...)``.
    section_content = get_section_by_keyword(parent_body, heading)
    if not section_content or not sub_paths:
        return ""
    result = filter_section_by_paths(section_content, sub_paths)
    return "\n".join(result) if result else ""


def prevalidate_child_body(
    *,
    body: str,
    row_repo: str,
    parent_issue_number: int,
    resolved_dep: str,
    client: ForgePort,
    supported: frozenset[str] | set[str],
) -> list[str]:
    """Pre-creation V1–V5. V1–V3 via shared milestone helpers."""
    meta = sub1_safe_metadata(body)
    child_repo = str(meta.get("target_repo") or "").strip() or None
    failures = check_v1_target_repo(child_repo, row_repo, supported)

    allow_paths_raw = meta.get("allow_paths") or []
    allow_paths = [str(p) for p in allow_paths_raw if isinstance(p, str)]
    paths = change_paths_for_repo(body, child_repo or row_repo)
    v2 = check_v2_allow_paths(allow_paths, paths)
    for item in v2:
        if item.startswith("V2 allow_paths missing:"):
            missing = item.split(":", 1)[1].strip()
            for path in [p.strip() for p in missing.split(",") if p.strip()]:
                failures.append(_msg("v2_missing_path", path=path))
        else:
            failures.append(item)

    failures.extend(check_v3_cjk_placeholders(allow_paths=allow_paths))

    lang = _lang()
    deps_heading = lang.sections["dependencies"]
    dep = (resolved_dep or "").strip()
    if dep and dep != lang.no_deps_word:
        if f"## {deps_heading}" not in body:
            failures.append(_msg("v4_missing_dep_section", dependencies=deps_heading))
        for num_str in _SUB1_DEP_REF_RE.findall(dep):
            num = int(num_str)
            if num == parent_issue_number:
                failures.append(_msg("v5_dep_self", issue=num))
                continue
            try:
                labels = sorted(label_names(client.issue_get(num, fields=["labels"])))
            except Exception:
                labels = []
            if get_config().is_milestone(labels):
                failures.append(_msg("v5_dep_milestone", issue=num))
        failures.extend(check_v6_dependency_refs(body, resolved_dep))
    else:
        failures.extend(_dependency_refs_unresolved(body))
    return failures



