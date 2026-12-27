"""Config-driven phase advance predicates (#4790)."""

from __future__ import annotations

import importlib
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, cast

from ghdag.forge import ForgePort

from issuesmith.config import ConfigError, IssuesmithConfig, PhaseConfig
from issuesmith.forge_api import api_request

logger = logging.getLogger(__name__)

Predicate = Callable[["PreconditionContext", IssuesmithConfig], tuple[bool, str]]

PRECONDITION_REGISTRY: dict[str, Predicate] = {}

_EXTERNAL_REFERENCE_RE = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")


def external_reference_valid(name: str) -> bool:
    """Return True if name matches module.path:attr external reference syntax."""
    return _EXTERNAL_REFERENCE_RE.fullmatch(name) is not None


def resolve_predicate(name: str) -> Predicate:
    """Resolve a registry key or module.path:attr to a predicate callable."""
    if ":" not in name:
        fn = PRECONDITION_REGISTRY.get(name)
        if fn is None:
            raise ConfigError(f"unknown predicate reference {name!r}")
        return fn

    if not external_reference_valid(name):
        raise ConfigError(f"invalid external predicate reference {name!r}")

    module_path, attr = name.split(":", 1)
    try:
        mod = importlib.import_module(module_path)
    except ImportError as exc:
        mod_name = getattr(exc, "name", module_path)
        raise ConfigError(
            f"cannot resolve predicate {name!r}: module {mod_name!r} not found"
        ) from exc

    try:
        obj = getattr(mod, attr)
    except AttributeError:
        raise ConfigError(
            f"cannot resolve predicate {name!r}: attribute {attr!r} not found"
        )

    if not callable(obj):
        raise ConfigError(
            f"cannot resolve predicate {name!r}: attribute {attr!r} is not callable"
        )
    return cast(Predicate, obj)


def register(name: str, fn: Predicate) -> None:
    if name in PRECONDITION_REGISTRY:
        raise ValueError(f"predicate already registered: {name!r}")
    PRECONDITION_REGISTRY[name] = fn


@dataclass(frozen=True)
class PreconditionContext:
    issue: dict[str, Any]
    labels: set[str]
    client: ForgePort
    issue_number: int


def evaluate(
    phase: PhaseConfig,
    ctx: PreconditionContext,
    config: IssuesmithConfig,
) -> tuple[bool, str]:
    state = str(ctx.issue.get("state", "")).upper()
    if state != "OPEN":
        return False, "issue not OPEN"

    from issuesmith.projection import issue_progress

    progress = issue_progress(ctx.labels, None, config)
    phase_status = progress.status(phase.name)
    if phase_status is not None:
        return False, f"{phase.name}-{phase_status} present"

    for req in config.required_labels(phase.name):
        if not progress.has(req):
            return False, f"{req} required"

    for excl in config.excluded_labels(phase.name):
        if progress.has(excl):
            return False, f"{excl} excluded"

    for pred_name in phase.advance_when:
        try:
            fn = resolve_predicate(pred_name)
        except ConfigError as exc:
            return False, f"unknown predicate {pred_name}: {exc}"
        ok, why = fn(ctx, config)
        if not ok:
            return False, why
        if why == "already_merged":
            return True, "already_merged"

    return True, "ok"


DEPS_NOT_SATISFIED = "dependencies not satisfied"
DEPS_UNDECLARED_PREFIX = "dependencies section mentions "


def is_deps_terminal_block(reason: str) -> bool:
    """True when *reason* is a ``deps_terminal`` failure reason."""
    return reason == DEPS_NOT_SATISFIED or reason.startswith(DEPS_UNDECLARED_PREFIX)


def _deps_terminal(ctx: PreconditionContext, config: IssuesmithConfig) -> tuple[bool, str]:
    from issuesmith.dep_extractor import (
        check_dependencies,
        extract_dependencies,
        unparsed_dependency_refs,
    )

    body = str(ctx.issue.get("body") or "")
    unparsed = unparsed_dependency_refs(body, self_issue=ctx.issue_number)
    if unparsed:
        refs = ", ".join(f"#{n}" for n in unparsed)
        return False, f"{DEPS_UNDECLARED_PREFIX}{refs} without declaring them"
    deps = extract_dependencies(body)
    if deps:
        result = check_dependencies(deps, client=ctx.client)
        if result.decision == "BLOCK":
            return False, DEPS_NOT_SATISFIED
    return True, "ok"


def _closes_issue_marker(issue_number: int) -> re.Pattern[str]:
    # Digit boundary: avoid Closes #12 matching #123.
    # publish.py no longer emits "Closes" (to avoid GitHub auto-close side effects;
    # premature closes were observed in #2852 / #2873). Match both "Closes" and "Refs"
    # so this still finds "the PR linked to this issue" for both old-generation
    # (Closes) and new-generation (Refs) PRs.
    return re.compile(rf"(?i)\b(?:closes|refs)\s+#{issue_number}(?!\d)")


def _qualified_closes_issue_marker(issue_number: int, issue_repo: str) -> re.Pattern[str]:
    repo = re.escape(issue_repo)
    return re.compile(rf"(?i)\b(?:closes|refs)\s+{repo}#{issue_number}(?!\d)")


def _feat_issue_head_matches(issue_number: int, head: str) -> bool:
    if not head:
        return False
    pattern = re.compile(rf"^feat/issue-{issue_number}(?:-|$)", re.IGNORECASE)
    return pattern.match(head) is not None


def _pr_head_ref_name(pr: dict[str, Any]) -> str:
    head_name = pr.get("headRefName")
    if isinstance(head_name, str) and head_name:
        return head_name
    head = pr.get("head")
    if isinstance(head, dict):
        ref = head.get("ref")
        if isinstance(ref, str):
            return ref
    return ""


def _pr_closes_issue(
    pr: dict[str, Any],
    issue_number: int,
    *,
    issue_repo: str | None = None,
) -> bool:
    if issue_repo is not None:
        head = _pr_head_ref_name(pr)
        if _feat_issue_head_matches(issue_number, head):
            return True
    marker = _closes_issue_marker(issue_number)
    title = str(pr.get("title") or "")
    body = str(pr.get("body") or "")
    if marker.search(title) or marker.search(body):
        return True
    if issue_repo is not None:
        qmarker = _qualified_closes_issue_marker(issue_number, issue_repo)
        if qmarker.search(title) or qmarker.search(body):
            return True
    return False


def _raw_pr_list(client: ForgePort, state: str) -> list[dict[str, Any]] | None:
    """Raw REST ``pulls?state=...`` (newest 100), or ``None`` when unavailable.

    Unlike the normalized ``pr_list``, raw PRs carry ``body`` and ``merged_at``,
    so matching needs no per-PR request. The per-PR fallback cost up to ~300
    calls per Issue and drained the PAT budget on every tick.
    """
    try:
        raw = api_request(client, f"pulls?state={state}&per_page=100")
    except Exception as exc:
        if isinstance(exc, NotImplementedError):
            logger.debug("preconditions: client has no api_request; using pr_list (%s)", state)
        else:
            logger.warning(
                "preconditions: could not read raw %s PR list (%s: %s); falling back to "
                "pr_list. Check the forge token and rate limit.",
                state,
                type(exc).__name__,
                exc,
            )
        return None
    if not isinstance(raw, list):
        return None
    return [pr for pr in raw if isinstance(pr, dict)]


def _lookup_open_prs_closing_issue(
    client: ForgePort,
    issue_number: int,
    *,
    issue_repo: str | None = None,
) -> tuple[list[dict[str, Any]], Exception | None]:
    """Find open PRs whose title/body contain ``Closes #N``.

    Uses the raw PR list when the client supports ``api_request``. Otherwise
    ``pr_list`` (whose ``_normalize_prs`` strips ``body``) plus ``pr_get`` per
    candidate to read the body.
    """
    raw_prs = _raw_pr_list(client, "open")
    if raw_prs is not None:
        return (
            [
                pr
                for pr in raw_prs
                if _pr_closes_issue(pr, issue_number, issue_repo=issue_repo)
            ],
            None,
        )
    try:
        prs = client.pr_list(state="open", limit=100)
    except Exception as exc:
        logger.warning(
            "preconditions: could not list %s PRs for issue #%s: raw list unavailable and pr_list failed (%s: %s)",
            "open",
            issue_number,
            type(exc).__name__,
            exc,
        )
        return [], exc
    if not isinstance(prs, list):
        return [], None
    matched: list[dict[str, Any]] = []
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        if _pr_closes_issue(pr, issue_number, issue_repo=issue_repo):
            matched.append(pr)
            continue
        number = pr.get("number")
        if not isinstance(number, int):
            continue
        try:
            detail = client.pr_get(number)
        except Exception as exc:
            logger.warning(
                "preconditions: could not read open PR #%s while matching issue #%s (%s); skipping PR",
                number,
                issue_number,
                exc,
            )
            continue
        if not isinstance(detail, dict):
            continue
        if _pr_closes_issue(detail, issue_number, issue_repo=issue_repo):
            matched.append(detail)
    return matched, None


def find_open_prs_closing_issue(
    client: ForgePort,
    issue_number: int,
    *,
    issue_repo: str | None = None,
) -> list[dict[str, Any]]:
    """Like ``_lookup_open_prs_closing_issue`` but returns only the list."""
    return _lookup_open_prs_closing_issue(client, issue_number, issue_repo=issue_repo)[0]


def _pr_is_merged(pr: dict[str, Any]) -> bool:
    """True if PR dict looks merged (GraphQL MERGED, REST merged_at, or merged flag)."""
    if pr.get("merged") is True:
        return True
    for key in ("mergedAt", "merged_at"):
        val = pr.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return str(pr.get("state") or "").upper() == "MERGED"


def _lookup_merged_prs_closing_issue(
    client: ForgePort,
    issue_number: int,
    *,
    issue_repo: str | None = None,
) -> tuple[list[dict[str, Any]], Exception | None]:
    """Find merged PRs whose title/body contain ``Closes #N``.

    Uses the raw closed-PR list (``merged_at`` and ``body`` included) when the
    client supports ``api_request``. Otherwise ``pr_list(state="closed")``, which
    strips ``body`` and merge metadata, plus ``api_request("pulls/{n}")`` /
    ``pr_get`` per PR.
    """
    raw_prs = _raw_pr_list(client, "closed")
    if raw_prs is not None:
        return (
            [
                pr
                for pr in raw_prs
                if _pr_is_merged(pr)
                and _pr_closes_issue(pr, issue_number, issue_repo=issue_repo)
            ],
            None,
        )
    try:
        prs = client.pr_list(state="closed", limit=100)
    except Exception as exc:
        logger.warning(
            "preconditions: could not list %s PRs for issue #%s: raw list unavailable and pr_list failed (%s: %s)",
            "closed",
            issue_number,
            type(exc).__name__,
            exc,
        )
        return [], exc
    if not isinstance(prs, list):
        return [], None
    matched: list[dict[str, Any]] = []
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        number = pr.get("number")
        if not isinstance(number, int):
            continue

        detail: dict[str, Any] = dict(pr)
        if not _pr_is_merged(detail):
            try:
                raw = api_request(client, f"pulls/{number}")
            except Exception:
                raw = None
            if isinstance(raw, dict) and _pr_is_merged(raw):
                detail = {**detail, **raw}
            else:
                continue

        if _pr_closes_issue(detail, issue_number, issue_repo=issue_repo):
            matched.append(detail)
            continue
        try:
            fetched = client.pr_get(number)
        except Exception as exc:
            logger.warning(
                "preconditions: could not read merged PR #%s while matching issue #%s (%s); skipping PR",
                number,
                issue_number,
                exc,
            )
            continue
        if not isinstance(fetched, dict):
            continue
        if _pr_closes_issue(fetched, issue_number, issue_repo=issue_repo):
            matched.append({**detail, **fetched})
    return matched, None


def _find_merged_prs_closing_issue(
    client: ForgePort,
    issue_number: int,
    *,
    issue_repo: str | None = None,
) -> list[dict[str, Any]]:
    """Like ``_lookup_merged_prs_closing_issue`` but returns only the list."""
    return _lookup_merged_prs_closing_issue(client, issue_number, issue_repo=issue_repo)[0]


def _closing_pr_exists(ctx: PreconditionContext, config: IssuesmithConfig) -> tuple[bool, str]:
    from ghdag.forge import get_forge

    from issuesmith.context_hook import parse_issue_metadata

    body = str(ctx.issue.get("body") or "")
    try:
        metadata = parse_issue_metadata(body)
    except ValueError:
        metadata = {}
    target_repo = str(metadata.get("target_repo") or "").strip()
    issue_repo = config.repo

    if target_repo and target_repo != issue_repo:
        client = get_forge(repo=target_repo)
        lookup_issue_repo: str | None = issue_repo
    else:
        client = ctx.client
        lookup_issue_repo = None

    matched, open_error = _lookup_open_prs_closing_issue(
        client,
        ctx.issue_number,
        issue_repo=lookup_issue_repo,
    )
    if matched:
        return True, "ok"
    merged, merged_error = _lookup_merged_prs_closing_issue(
        client,
        ctx.issue_number,
        issue_repo=lookup_issue_repo,
    )
    from issuesmith.projection import issue_progress

    progress = issue_progress(ctx.labels, None, config)
    closing = config.closing_phase()
    if merged and closing is not None and progress.status(closing.name) != "done":
        return True, "already_merged"
    if not merged and (open_error is not None or merged_error is not None):
        failures = [
            f"{state}: {type(exc).__name__}: {exc}"
            for state, exc in (("open", open_error), ("closed", merged_error))
            if exc is not None
        ]
        return False, "could not read PR list: " + "; ".join(failures)
    return False, "no open or merged PR with Closes #N"


register("deps_terminal", _deps_terminal)
register("closing_pr_exists", _closing_pr_exists)
