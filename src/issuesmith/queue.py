"""issuesmith queue CLI — enqueue, triage, dispatch."""

from __future__ import annotations

import argparse
import fnmatch
import json
import logging
import math
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml
from ghdag.forge import ForgePort, GitHubApiError, get_forge
from ghdag.io import read_jsonl
from ghdag.quota import QuotaGate, QuotaSnapshot

from issuesmith.cli_errors import ContractParser, fail
from issuesmith.config import IssuesmithConfig, get_config
from issuesmith.contract import parse_frontmatter_fields
from issuesmith.engine_route import build_route
from issuesmith.errors import IssuesmithError
from issuesmith.forge_api import api_request
from issuesmith.gate_rules.scope_coupling import (
    deletion_references_for_body,
    format_deletion_references,
)
from issuesmith.gates.dep import dependents_of, on_dep_merge_done
from issuesmith.ghdag_trigger import ghdag_trigger_command
from issuesmith.issue_outcome import issue_outcome
from issuesmith.milestone import advance_milestone_chains
from issuesmith.projection import issue_progress
from issuesmith.queue_decision import (
    apply_deterministic_order_constraints,
    comment_marker,
    deterministic_decision,
    deterministic_order,
    has_marker_comment,
    label_names,
    load_seed_entries,
    seed_extra_sources,
    seed_window,
)
from issuesmith.queue_store import (
    PRIORITY_RANK,
    EnqueueResult,
    QueueBlock,
    QueueRequest,
    QueueSnapshot,
    QueueStore,
    QueueValidationError,
    WaitingDepsTransition,
    in_flight_by_engine,
    parse_resume_payload,
    request_has_resume_payload,
    waiting_deps_transition,
)
from issuesmith.targets import normalize_allow_paths

logger = logging.getLogger(__name__)

_DEPS_NOT_SATISFIED = "dependencies not satisfied"

_LAZY_SETTINGS: dict[str, Callable[[IssuesmithConfig], Any]] = {
    "TZ": lambda c: ZoneInfo(c.timezone),
    "REPO": lambda c: c.repo,
    "REPO_ROOT": lambda c: c.root,
    "JOBS_DIR": lambda c: c.paths.exec_jsonl.parent,
    "DONE_DIR": lambda c: c.paths.done_dir,
    "EXEC_PATH": lambda c: c.paths.exec_jsonl,
    "QUOTA_STATE_PATH": lambda c: c.paths.quota_state,
    "ENGINE_STATE_PATH": lambda c: c.paths.engine_state,
}


def _setting(name: str) -> Any:
    return _LAZY_SETTINGS[name](get_config())


WAITING_DEPS_REASON = "waiting_deps"


def _global_blocks(snap: QueueSnapshot) -> tuple[QueueBlock, ...]:
    return tuple(b for b in snap.blocks if b.scope == "all")


def _blocks_for_request(
    snap: QueueSnapshot,
    *,
    phase: str,
    target_repo: str | None,
) -> tuple[QueueBlock, ...]:
    matched: list[QueueBlock] = []
    for block in snap.blocks:
        if block.scope == "all":
            matched.append(block)
        elif block.scope.startswith("phase:") and phase == block.scope[len("phase:") :]:
            matched.append(block)
        elif block.scope.startswith("repo:"):
            repo = block.scope[len("repo:") :]
            if target_repo and target_repo == repo:
                matched.append(block)
    return tuple(matched)


def _block_wait_detail(blocks: tuple[QueueBlock, ...]) -> str:
    if not blocks:
        return "halted"
    parts = [
        f"{b.kind}@{b.scope}: {b.reason}" if b.reason else f"{b.kind}@{b.scope}"
        for b in blocks
    ]
    return "blocked: " + "; ".join(parts)


def _plan_has_global_halt(snap: QueueSnapshot) -> bool:
    return bool(_global_blocks(snap))


def _configured_phases():
    """Return config phases."""
    return get_config().phases


def _recorded_phases(snap: QueueSnapshot, issue: int) -> Mapping[str, str] | None:
    if issue not in snap.issue_phases:
        return None
    return snap.issue_phases[issue]


def _progress_from_issue(
    issue: dict[str, Any], snap: QueueSnapshot, *, issue_num: int | None = None
) -> Any:
    num = issue_num if issue_num is not None else issue.get("number")
    if not isinstance(num, int):
        num = 0
    recorded = _recorded_phases(snap, num) if num > 0 else None
    return issue_progress(label_names(issue), recorded, get_config())


def _primary_impl_phase_name() -> str | None:
    for ph in get_config().phases:
        if (
            ph.role == "implementation"
            and ph.writes_files
            and "closing_pr_exists" not in ph.advance_when
        ):
            return ph.name
    return None


def _closing_phase_name() -> str | None:
    ph = get_config().closing_phase()
    return ph.name if ph is not None else None


def _design_phase_name() -> str | None:
    design = get_config().design_phase()
    return design.name if design is not None else None


def _phase_role_map() -> dict[str, str]:
    return {p.name: p.role for p in _configured_phases()}


def __getattr__(name: str) -> Any:
    if name == "PHASE_ROLE":
        return _phase_role_map()
    if name in _LAZY_SETTINGS:
        return _setting(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass
class DispatchResult:
    dispatched: bool
    issue: int | None = None
    label: str | None = None
    request_id: str | None = None
    reason: str = ""
    # Every request started in this tick; issue / label / request_id mirror the first one.
    started: tuple[DispatchStarted, ...] = ()
    pruned: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class DispatchStarted:
    issue: int
    label: str
    request_id: str
    engine: str


PlanReason = Literal[
    "ok",
    "api_brake",
    "window",
    "halt",
    "engine_paused",
    "slot_full",
    "issue_fetch_failed",
    "decision_pending",
    "precondition",
    "deletion_refs",
    "allow_paths_conflict",
    "pipeline_not_idle",
    "max_dispatch_reached",
    "priority_barrier",
]

_NON_BARRIER_REASONS: frozenset[PlanReason] = frozenset({
    "halt",
    "decision_pending",
    "precondition",
    "deletion_refs",
})


@dataclass(frozen=True)
class PlanEntry:
    request_id: str
    issue: int
    phase: str
    engine: str | None
    decision: Literal["dispatch", "wait"]
    reason: PlanReason
    detail: str


@dataclass(frozen=True)
class QueuePlan:
    revision: int
    entries: tuple[PlanEntry, ...]
    halt: bool


def _plan_entry_to_dict(entry: PlanEntry) -> dict[str, Any]:
    return {
        "request_id": entry.request_id,
        "issue": entry.issue,
        "phase": entry.phase,
        "engine": entry.engine,
        "decision": entry.decision,
        "reason": entry.reason,
        "detail": entry.detail,
    }


def _now_local() -> datetime:
    """Return the current time in the configured timezone."""
    return datetime.now(_setting("TZ"))


def _parse_hhmm(value: str) -> time:
    hour, minute = value.split(":")
    return time(hour=int(hour), minute=int(minute))


def _in_window(now: datetime, start_str: str, end_str: str) -> bool:
    start = _parse_hhmm(start_str)
    end = _parse_hhmm(end_str)
    current = now.timetz().replace(tzinfo=None)
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end


def _iter_issuesmith_exec_uuids() -> list[str]:
    return [uuid for uuid, _issue in _iter_issuesmith_exec_records()]


def _issue_from_idempotency_key(key: str) -> int | None:
    """Extract the issue number from ``issuesmith:<handler>:<issue>[:<generation>]``.

    Until 2026-09-09 the last element was taken as the issue, so a generation key
    (``issuesmith:impl:2959:1``, added by ghdag on redispatch) was misread as issue=1
    and blocked ``_dispatch_pipeline_ready`` as an "orphan" not in in_flight.
    """
    parts = key.split(":")
    if len(parts) < 3 or parts[0] != get_config().label_namespace:
        return None
    issue_part = parts[2]
    return int(issue_part) if issue_part.isdigit() else None


def _iter_issuesmith_exec_records() -> list[tuple[str, int | None]]:
    """Return (uuid, issue_number) for every issuesmith-prefixed exec.jsonl row.

    ``idempotency_key`` has the form ``issuesmith:<phase>:<issue_number>`` (e.g.
    ``issuesmith:impl:2969``). issue_number is None when the last element is not a
    number (currently issuesmith-prefixed keys always end with the issue number).
    """
    if not _setting("EXEC_PATH").exists():
        return []
    prefix = f"{get_config().label_namespace}:"
    records: list[tuple[str, int | None]] = []
    for row in read_jsonl(_setting("EXEC_PATH"))[0]:
        idempotency_key = str(row.get("idempotency_key", ""))
        uuid = row.get("uuid")
        if idempotency_key.startswith(prefix) and isinstance(uuid, str) and uuid:
            records.append((uuid, _issue_from_idempotency_key(idempotency_key)))
    return records


def _issue_has_incomplete_exec(issue_number: int) -> bool:
    """True when any issuesmith exec UUID for ``issue_number`` lacks a DONE marker.

    Used by design-slot in_flight release so a brief post-design-phase window
    (before the impl watcher dispatch) does not drop tracking
    while brushup or impl DAG rows are still pending (#3092).
    """
    for uuid, issue in _iter_issuesmith_exec_records():
        if issue != issue_number:
            continue
        if not (_setting("DONE_DIR") / uuid).exists():
            return True
    return False


def _issue_exec_all_done(issue_number: int) -> bool:
    """True when at least one exec record exists for ``issue_number`` and all are DONE.

    Zero records returns False to avoid releasing a design slot before B1 even starts.
    """
    found = False
    for uuid, issue in _iter_issuesmith_exec_records():
        if issue != issue_number:
            continue
        found = True
        if not (_setting("DONE_DIR") / uuid).exists():
            return False
    return found


def _issuesmith_latest_done_mtime() -> float | None:
    uuids = _iter_issuesmith_exec_uuids()
    if not uuids:
        return None
    mtimes: list[float] = []
    for uuid in uuids:
        done_path = _setting("DONE_DIR") / uuid
        if done_path.exists():
            mtimes.append(done_path.stat().st_mtime)
    if not mtimes:
        return None
    return max(mtimes)


def _dispatch_pipeline_ready(
    snap: QueueSnapshot, idle_minutes: int, now: datetime
) -> bool:
    """Admission idle gate.

    Requires "no mid-flight steps", but tolerates unfinished steps of an issue
    already tracked in ``snap.in_flight`` since those are expected to be unfinished
    (after the per-engine concurrency of #2867, while other issues ran in parallel,
    the running issue's own pending follow-up steps were misjudged as "pipeline not
    idle" and also blocked new dispatches on other engines). Unfinished steps of
    issues not in in_flight indicate an in_flight leak or orphan tasks after a
    crash, so they still block.

    However, an issue not in in_flight does not block while its DAG is running
    (#3662). The same applies to a CLOSED issue whose DAG is still running (e.g.
    GitHub auto-closed it right after merge). A pending DAG (gap / orphan) still
    blocks as before.
    """
    from issuesmith.observe.dag_state import load_dag_states

    in_flight_issues = {
        entry.get("issue") for entry in snap.in_flight if isinstance(entry, dict)
    }
    dag_states = None  # loaded lazily: only needed when an unfinished row is off in_flight
    for uuid, issue_number in _iter_issuesmith_exec_records():
        if issue_number in in_flight_issues:
            continue
        if not (_setting("DONE_DIR") / uuid).exists():
            if dag_states is None:
                dag_states = load_dag_states(_setting("EXEC_PATH"), _setting("DONE_DIR"), _setting("DONE_DIR").parent / "running")
            state = dag_states.get(issue_number) if issue_number is not None else None
            if state is not None and state.status == "running":
                continue
            return False
    if snap.in_flight:
        return True
    latest = _issuesmith_latest_done_mtime()
    if latest is None:
        return True
    elapsed = now.timestamp() - latest
    return elapsed >= idle_minutes * 60


@dataclass(frozen=True)
class RoleEngineSelection:
    selected_engine: str | None
    paused_required: tuple[str, ...]


def _quota_snapshot(quota_path: Path | None = None) -> QuotaSnapshot:
    resolved = quota_path or _setting("QUOTA_STATE_PATH")
    return QuotaGate(state_path=resolved, pause_ttl_seconds=None).snapshot()


def _paused_engine_names(snapshot: QuotaSnapshot) -> frozenset[str]:
    return frozenset(
        name for name, eng in snapshot.engines.items() if eng.status == "paused"
    )


def _read_engine_state_raw(engine_state_path: Path | None = None) -> dict[str, Any] | None:
    path = engine_state_path or _setting("ENGINE_STATE_PATH")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _explicit_engine_for_role(state_data: dict[str, Any] | None, role: str) -> str | None:
    if state_data is None:
        return None
    value = state_data.get(role)
    if not isinstance(value, dict):
        return None
    engine = value.get("engine")
    if not isinstance(engine, str) or not engine.strip():
        return None
    return engine.strip()


def _explicit_model_for_role(
    state_data: dict[str, Any] | None, role: str, default: str
) -> str:
    if state_data is None:
        return default
    value = state_data.get(role)
    if not isinstance(value, dict):
        return default
    model = value.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return default


def _paused_required_route_engines(
    heavy: Sequence[tuple[str, str]], explicit: str | None
) -> tuple[str, ...]:
    route_engines = tuple(engine for engine, _ in heavy)
    if explicit is not None and explicit not in route_engines:
        return route_engines + (explicit,)
    return route_engines


def _role_engine_selection(
    role: str,
    *,
    quota_path: Path | None = None,
    engine_state_path: Path | None = None,
    snapshot: QuotaSnapshot | None = None,
) -> RoleEngineSelection:
    """Pick the queue dispatch engine for ``role`` from config route, state pin, and quota."""
    engines_cfg = get_config().engines
    role_cfg = engines_cfg[role]
    heavy = role_cfg.heavy

    snap = snapshot or _quota_snapshot(quota_path)
    paused = _paused_engine_names(snap)
    state_data = _read_engine_state_raw(engine_state_path)
    explicit = _explicit_engine_for_role(state_data, role)
    first_eng, first_mod = heavy[0]
    if explicit is not None:
        selected_engine = explicit
        selected_model = _explicit_model_for_role(state_data, role, first_mod)
    else:
        selected_engine = first_eng
        selected_model = first_mod

    route = build_route(
        heavy=heavy,
        light=role_cfg.light,
        selected_engine=selected_engine,
        selected_model=selected_model,
        selected_light_model=None,
        tier=None,
        paused=paused,
    )
    if route:
        return RoleEngineSelection(route[0][0], ())
    return RoleEngineSelection(
        None, _paused_required_route_engines(heavy, explicit)
    )


def _required_engines(
    engine_state_path: Path | None = None,
    quota_path: Path | None = None,
) -> dict[str, str]:
    snap = _quota_snapshot(quota_path)
    result: dict[str, str] = {}
    for role in get_config().engines:
        sel = _role_engine_selection(
            role,
            engine_state_path=engine_state_path,
            quota_path=quota_path,
            snapshot=snap,
        )
        if sel.selected_engine is not None:
            result[role] = sel.selected_engine
    return result


def _resolve_engine(
    phase: str,
    engine_state_path: Path | None = None,
    quota_path: Path | None = None,
) -> str:
    role = _phase_role_map()[phase]
    sel = _role_engine_selection(
        role, engine_state_path=engine_state_path, quota_path=quota_path
    )
    if sel.selected_engine is None:
        raise IssuesmithError(
            f"no available engine for role {role}",
            code="FAILED",
            hint=(
                f"every engine on the {role} route is paused; check issuesmith queue "
                "status, wait for the quota reset, or pin another engine with "
                f"issuesmith engine switch {role} <engine>"
            ),
        )
    return sel.selected_engine


def _serial_concurrency() -> bool:
    concurrency = get_config().concurrency
    if concurrency.per_engine:
        return False
    return concurrency.default <= 1


_TICK_ISSUE_FIELDS = ("state", "labels", "title", "body", "number", "milestone")
_OPEN_ISSUES_PATH = "issues?state=open&per_page=100"
_OPEN_ISSUES_QUERY = re.compile(r"^issues\?(?P<query>[^/]*)$")
# ForgePort methods that mutate Issue state/labels or the open-issue set.
_ISSUE_WRITE_METHODS = frozenset({
    "issue_update", "issue_close", "reopen_issue", "remove_label", "update_label",
    "issue_create",
})


class _TickCachedForge:
    """Tick-scoped ForgePort proxy that memoizes Issue reads (#3759).

    ``issue_get`` fetches the union of fields the tick needs once per Issue
    (errors are memoized too). Open-issue list requests share one unfiltered
    ``issues?state=open`` fetch and apply ``labels=`` locally. Issue writes
    drop the affected cache entries; every other call is delegated as-is.
    """

    def __init__(self, inner: ForgePort) -> None:
        self._inner = inner
        self._issues: dict[int, dict[str, Any] | Exception] = {}
        self._open_lists: dict[bool, Any] = {}

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name not in _ISSUE_WRITE_METHODS or not callable(attr):
            return attr

        def _write(number: int, *args: Any, **kwargs: Any) -> Any:
            self._issues.pop(number, None)
            self._open_lists.clear()
            return attr(number, *args, **kwargs)

        return _write

    def issue_get(self, number: int, fields: list[str] | None = None) -> dict:
        if fields is None or not set(fields) <= set(_TICK_ISSUE_FIELDS):
            return self._inner.issue_get(number, fields=fields)
        cached = self._issues.get(number)
        if cached is None:
            try:
                cached = self._inner.issue_get(number, fields=list(_TICK_ISSUE_FIELDS))
            except Exception as exc:
                cached = exc
            self._issues[number] = cached
        if isinstance(cached, Exception):
            raise cached
        return dict(cached)

    def api_request(self, path: str, *, method: str = "GET", **kwargs: Any) -> Any:
        labels = self._open_issues_labels(path) if method.upper() == "GET" else None
        if labels is None or set(kwargs) - {"paginate"}:
            if method.upper() != "GET":
                self._issues.clear()
                self._open_lists.clear()
            return api_request(self._inner, path, method=method, **kwargs)
        paginate = bool(kwargs.get("paginate", False))
        cached = self._open_lists.get(paginate)
        if cached is None:
            try:
                cached = api_request(self._inner, _OPEN_ISSUES_PATH, paginate=paginate)
            except Exception as exc:
                cached = exc
            self._open_lists[paginate] = cached
        if isinstance(cached, Exception):
            raise cached
        if not isinstance(cached, list):
            return cached
        return [
            item for item in cached
            if not labels or (isinstance(item, dict) and labels <= label_names(item))
        ]

    @staticmethod
    def _open_issues_labels(path: str) -> set[str] | None:
        """Return the ``labels=`` filter for an open-issue list path, else None."""
        m = _OPEN_ISSUES_QUERY.match(path)
        if m is None:
            return None
        params: dict[str, str] = {}
        for part in m.group("query").split("&"):
            key, _, value = part.partition("=")
            params[key] = value
        if params.get("state") != "open" or params.get("per_page") != "100":
            return None
        if set(params) - {"state", "per_page", "labels"}:
            return None
        return {lab for lab in params.get("labels", "").split(",") if lab}


def _issue_target_meta(issue: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    """Return (target_repo, allow_paths) from issue body YAML."""
    meta = parse_frontmatter_fields(str(issue.get("body") or ""))
    repo = str(meta.get("target_repo") or "").strip()
    paths = normalize_allow_paths(meta.get("allow_paths", ()))
    return repo, paths


def _phase_writes_files(phase_name: str | None) -> bool:
    if not isinstance(phase_name, str) or not phase_name:
        return True
    try:
        return get_config().phase(phase_name).writes_files
    except KeyError:
        return True


def _writes_files(entry: dict[str, Any]) -> bool:
    """True unless the in_flight entry is known to be a non-file-writing phase run."""
    phase = entry.get("phase")
    if isinstance(phase, str):
        return _phase_writes_files(phase)
    if entry.get("role") == "design" and phase is None:
        design = get_config().design_phase()
        if design is not None:
            return design.writes_files
        return False
    return True


_FEAT_ISSUE_HEAD_RE = re.compile(r"^feat/issue-(\d+)", re.IGNORECASE)
_ISSUE_REF_IN_TEXT_RE = re.compile(r"(?i)\b(?:closes|refs)\s+#(\d+)(?!\d)")


def _issue_excluded_from_open_pr_occupancy(
    issue: dict[str, Any], snap: QueueSnapshot
) -> bool:
    if issue_outcome(issue) != "open":
        return True
    num = issue.get("number")
    if not isinstance(num, int):
        return False
    progress = _progress_from_issue(issue, snap, issue_num=num)
    return progress.finished()


def _issue_number_from_pr_text(*parts: str) -> int | None:
    for part in parts:
        if not part:
            continue
        match = _ISSUE_REF_IN_TEXT_RE.search(part)
        if match:
            return int(match.group(1))
    return None


def open_pr_issue_refs(client: ForgePort) -> list[tuple[int, int]]:
    """Return ``(issue_number, pr_number)`` for each open PR linked to an Issue."""
    try:
        prs = client.pr_list(state="open", limit=100)
    except Exception as exc:
        print(
            f"warning: open_pr occupancy pr_list failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return []
    if not isinstance(prs, list):
        return []
    by_issue: dict[int, int] = {}
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        pr_number = pr.get("number")
        if not isinstance(pr_number, int):
            continue
        head = str(pr.get("headRefName") or "")
        issue_num: int | None = None
        head_match = _FEAT_ISSUE_HEAD_RE.match(head)
        if head_match:
            issue_num = int(head_match.group(1))
        if issue_num is None:
            title = str(pr.get("title") or "")
            body = str(pr.get("body") or "")
            issue_num = _issue_number_from_pr_text(title, body)
            if issue_num is None:
                try:
                    detail = client.pr_get(pr_number)
                except Exception as exc:
                    print(
                        f"warning: open_pr occupancy pr_get #{pr_number} failed: "
                        f"{type(exc).__name__}: {exc}",
                        file=sys.stderr,
                    )
                    continue
                if isinstance(detail, dict):
                    issue_num = _issue_number_from_pr_text(
                        str(detail.get("title") or ""),
                        str(detail.get("body") or ""),
                    )
        if issue_num is None:
            continue
        existing = by_issue.get(issue_num)
        if existing is None or pr_number < existing:
            by_issue[issue_num] = pr_number
    return sorted((issue, pr) for issue, pr in by_issue.items())


def _open_pr_occupancy(client: ForgePort, snap: QueueSnapshot) -> list[dict[str, Any]]:
    """Synthetic in_flight entries for Issues with open PRs not already in_flight."""
    in_flight_issues = {
        e.get("issue")
        for e in snap.in_flight
        if isinstance(e.get("issue"), int)
    }
    entries: list[dict[str, Any]] = []
    for issue_num, pr_num in open_pr_issue_refs(client):
        if issue_num in in_flight_issues:
            continue
        try:
            issue = client.issue_get(
                issue_num, fields=["state", "labels", "body", "number"]
            )
        except Exception as exc:
            print(
                f"warning: open_pr occupancy issue_get #{issue_num} failed: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            continue
        if _issue_excluded_from_open_pr_occupancy(issue, snap):
            continue
        target_repo, allow_paths = _issue_target_meta(issue)
        if not target_repo:
            continue
        impl_phase = _primary_impl_phase_name()
        entries.append(
            {
                "issue": issue_num,
                "target_repo": target_repo,
                "allow_paths": list(allow_paths),
                "phase": impl_phase,
                "occupancy_source": "open_pr",
                "open_pr_number": pr_num,
            }
        )
    return entries


def _allow_paths_conflict_inputs(
    client: ForgePort, snap: QueueSnapshot
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    occupancy = _open_pr_occupancy(client, snap)
    return list(snap.in_flight) + occupancy, occupancy


def _conflict_entry_for_issue(
    conflict: int,
    in_flight: list[dict[str, Any]],
    occupancy: list[dict[str, Any]],
) -> dict[str, Any]:
    for entry in in_flight:
        if entry.get("issue") == conflict:
            return entry
    for entry in occupancy:
        if entry.get("issue") == conflict:
            return entry
    return {}


def _format_allow_paths_wait_line(
    req_issue: int,
    conflict: int,
    conflict_entry: dict[str, Any],
    overlap: str,
) -> str:
    if conflict_entry.get("occupancy_source") == "open_pr":
        pr = conflict_entry.get("open_pr_number")
        pr_part = f" via open PR #{pr}" if isinstance(pr, int) else " via open PR"
        return (
            f"    waiting: #{req_issue} (conflict with #{conflict}{pr_part} on {overlap})"
        )
    return f"    waiting: #{req_issue} (conflict with #{conflict} on {overlap})"


def _allow_paths_conflict(
    candidate_repo: str,
    candidate_paths: tuple[str, ...],
    in_flight: list[dict[str, Any]],
    *,
    candidate_phase: str | None = None,
    candidate_issue: int | None = None,
) -> int | None:
    """Return conflicting in_flight issue number, or None if no conflict.

    allow_paths conflicts only matter between runs that write files of the
    same target repo: draft (B1) and sub (SUB1) only edit Issue bodies, so a
    draft / sub candidate never conflicts and draft / sub runs in flight never
    block anyone. Legacy entries without ``target_repo`` / ``allow_paths`` are
    treated as conflicts (fail closed) until they leave in_flight naturally.
    """
    if _phase_writes_files(candidate_phase) is False:
        return None
    for entry in in_flight:
        entry_issue = entry.get("issue")
        if (
            candidate_issue is not None
            and isinstance(entry_issue, int)
            and entry_issue == candidate_issue
        ):
            continue
        if not _writes_files(entry):
            continue
        entry_repo = entry.get("target_repo")
        if not isinstance(entry_repo, str) or not entry_repo.strip():
            issue = entry.get("issue")
            return int(issue) if isinstance(issue, int) else None
        if entry_repo != candidate_repo:
            continue
        raw_paths = entry.get("allow_paths")
        if not raw_paths:
            issue = entry.get("issue")
            return int(issue) if isinstance(issue, int) else None
        entry_paths = normalize_allow_paths(raw_paths)
        for cpath in candidate_paths:
            for epath in entry_paths:
                if fnmatch.fnmatch(cpath, epath) or fnmatch.fnmatch(epath, cpath):
                    issue = entry.get("issue")
                    return int(issue) if isinstance(issue, int) else None
    return None


def _conflict_overlap_path(
    candidate_paths: tuple[str, ...],
    entry: dict[str, Any],
) -> str:
    raw_paths = entry.get("allow_paths")
    if not raw_paths:
        return "(legacy in_flight)"
    entry_paths = normalize_allow_paths(raw_paths)
    for cpath in candidate_paths:
        for epath in entry_paths:
            if fnmatch.fnmatch(cpath, epath) or fnmatch.fnmatch(epath, cpath):
                return epath if fnmatch.fnmatch(cpath, epath) else cpath
    return entry_paths[0] if entry_paths else "?"


def _issue_dag_live(issue_number: int) -> bool:
    """True when the issue's current DAG may still run a step.

    That is a running step without a done marker, or a runnable pending step.
    """
    from issuesmith.observe.dag_state import load_dag_states

    try:
        dag_states = load_dag_states(_setting("EXEC_PATH"), _setting("DONE_DIR"), _setting("DONE_DIR").parent / "running")
    except Exception:
        return True
    state = dag_states.get(issue_number)
    if state is None:
        return False
    if state.status in {"running", "pending"}:
        return not state.blocked
    if state.status in {"failed", "succeeded"}:
        return False
    return True


def _issue_step_running(issue_number: int) -> bool:
    """True when a step process of the issue's current DAG is running (marker without done)."""
    from issuesmith.observe.dag_state import load_dag_states

    try:
        dag_states = load_dag_states(_setting("EXEC_PATH"), _setting("DONE_DIR"), _setting("DONE_DIR").parent / "running")
    except Exception as exc:  # noqa: BLE001 — re-checked on the next tick
        logger.warning("could not load DAG states for #%s (%s); keeping it in_flight", issue_number, exc)
        return True
    state = dag_states.get(issue_number)
    return state is not None and state.step_running


def _in_flight_finished_state(
    issue: dict[str, Any], snap: QueueSnapshot, *, issue_num: int
) -> str:
    """Classify an in_flight Issue as ``"active"``, ``"live"`` or ``"stale"``.

    ``"active"``: open and its progress is not finished. Otherwise the Issue is
    finished (closed, or a terminal label) and is ``"live"`` while its DAG may
    still run a step, ``"stale"`` once it cannot. A closed Issue is ``"live"``
    only while a step process is running.
    """
    if issue_outcome(issue) != "open":
        return "live" if _issue_step_running(issue_num) else "stale"
    if not _progress_from_issue(issue, snap, issue_num=issue_num).finished():
        return "active"
    return "live" if _issue_dag_live(issue_num) else "stale"


def _in_flight_should_release(
    client: ForgePort,
    entry: dict[str, Any],
    snap: QueueSnapshot,
    *,
    issue: dict[str, Any] | None = None,
) -> bool:
    """True when an in_flight entry should be dropped.

    Closed or finished issues release once their DAG is not live. Design-slot
    entries also release after the design phase completes once the impl phase
    has not yet started (absorbs former milestone C0), but only when the issue has no incomplete
    issuesmith exec records (#3092).
    """
    issue_num = entry.get("issue")
    if not isinstance(issue_num, int):
        return False
    if issue is None:
        try:
            issue = client.issue_get(
                issue_num, fields=["state", "state_reason", "labels"]
            )
        except Exception:
            return False
    finished_state = _in_flight_finished_state(issue, snap, issue_num=issue_num)
    if finished_state == "live":
        return False
    if finished_state == "stale":
        outcome = issue_outcome(issue)
        reason = "finished" if outcome == "open" else "closed"
        print(
            f"[queue] in_flight released: #{issue_num} {reason} ({outcome})",
            file=sys.stderr,
        )
        return True
    role = entry.get("role")
    cfg = get_config()
    progress = _progress_from_issue(issue, snap, issue_num=issue_num)
    design_name = _design_phase_name()
    for ph in cfg.phases:
        if ph.writes_files:
            continue
        if design_name and ph.name == design_name:
            continue
        st = progress.status(ph.name)
        if st == "done":
            return True
    if design_name:
        design_done = progress.status(design_name) == "done"
    else:
        design_done = False
    if role == "design" and not design_done:
        active = any(
            progress.status(ph.name) in ("ready", "running") for ph in cfg.phases
        )
        if not active and _issue_exec_all_done(issue_num):
            return True
    if not design_done:
        return False
    impl = _primary_impl_phase_name()
    if impl and progress.status(impl) in ("ready", "running"):
        return False
    if _issue_has_incomplete_exec(issue_num):
        return False
    if role is not None and role != "design":
        return False
    return True


_QUEUE_CHAIN_SOURCE = "queue-chain"
_QUEUE_CHAIN_NEGATIVE_OUTCOMES = frozenset(
    {"rejected", "dequeued", "skipped", "superseded"}
)


def _in_flight_entry_phase(entry: dict[str, Any]) -> str | None:
    phase = entry.get("phase")
    if isinstance(phase, str) and phase:
        return phase
    if entry.get("role") == "design":
        return _design_phase_name()
    return None


def _queue_chain_seed_key(issue: int, phase: str) -> str:
    return f"queue-chain:{issue}:{phase}"


def _issue_has_phase_request(snap: QueueSnapshot, issue: int, phase: str) -> bool:
    positive_completed = {
        rid
        for rid in snap.completed_request_ids
        if (snap.request_meta.get(rid) or {}).get("outcome")
        not in _QUEUE_CHAIN_NEGATIVE_OUTCOMES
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


def _waiting_deps_label() -> str:
    return f"{get_config().label_namespace}:waiting-deps"


def _apply_waiting_deps_labels(
    client: ForgePort, transition: WaitingDepsTransition
) -> None:
    label = _waiting_deps_label()
    for issue in transition.label_add:
        try:
            client.issue_update(issue, labels_add=[label], labels_remove=[])
        except Exception as exc:
            print(
                f"warning: failed to add waiting-deps label on #{issue}: {exc}",
                file=sys.stderr,
            )
    for issue in transition.label_remove:
        try:
            client.issue_update(issue, labels_add=[], labels_remove=[label])
        except Exception as exc:
            print(
                f"warning: failed to remove waiting-deps label from #{issue}: {exc}",
                file=sys.stderr,
            )


def phase_deps_blocked(
    phase: str,
    issue: dict[str, Any],
    client: ForgePort,
    issue_number: int,
) -> bool:
    from issuesmith.preconditions import (
        PreconditionContext,
        is_deps_terminal_block,
        resolve_predicate,
    )

    cfg = get_config()
    try:
        ph = cfg.phase(phase)
    except KeyError:
        return False
    advance_when = ph.advance_when
    if "deps_terminal" not in advance_when:
        return False
    fn = resolve_predicate("deps_terminal")
    ctx = PreconditionContext(
        issue=issue,
        labels=set(),
        client=client,
        issue_number=issue_number,
    )
    ok, why = fn(ctx, cfg)
    return not ok and is_deps_terminal_block(why)


def _waiting_deps_verdicts(
    store: QueueStore,
    client: ForgePort,
    snap: QueueSnapshot,
    *,
    only: set[str] | None = None,
) -> dict[str, bool]:
    blocked: dict[str, bool] = {}
    waiting_ids = {entry.request_id for entry in snap.waiting_deps}
    candidates: list[str] = [*snap.active_order, *(e.request_id for e in snap.waiting_deps)]
    if only is not None:
        candidates = [rid for rid in candidates if rid in only]
    seen: set[str] = set()
    for rid in candidates:
        if rid in seen:
            continue
        seen.add(rid)
        meta = snap.request_meta.get(rid) or {}
        if request_has_resume_payload(meta):
            req = store.effective_request(snap, rid)
            if req is None:
                continue
            try:
                issue = client.issue_get(
                    req.issue, fields=["state", "labels", "body", "number"]
                )
            except Exception as exc:
                logger.warning(
                    "waiting_deps check skipped request=%s issue=#%s: issue_get failed: %s",
                    rid,
                    req.issue,
                    exc,
                )
                continue
            if phase_deps_blocked(req.phase, issue, client, req.issue):
                blocked[rid] = True
            elif rid in waiting_ids:
                blocked[rid] = False
            continue
        req = store.effective_request(snap, rid)
        if req is None:
            continue
        try:
            issue = client.issue_get(
                req.issue, fields=["state", "labels", "body", "number"]
            )
        except Exception as exc:
            logger.warning(
                "waiting_deps check skipped request=%s issue=#%s: issue_get failed: %s",
                rid,
                req.issue,
                exc,
            )
            continue
        if phase_deps_blocked(req.phase, issue, client, req.issue):
            blocked[rid] = True
        elif rid in waiting_ids:
            blocked[rid] = False
    return blocked


def _sync_waiting_deps(
    store: QueueStore,
    client: ForgePort,
    *,
    now: datetime,
    only: set[str] | None = None,
) -> WaitingDepsTransition:
    snap = store.snapshot()
    verdicts = _waiting_deps_verdicts(store, client, snap, only=only)
    transition = waiting_deps_transition(snap, verdicts, now=now)
    applied = store.apply_waiting_deps(transition)
    transitions: dict[str, tuple[int, str | None]] = {}
    for entry in applied.park:
        transitions[entry.request_id] = (entry.issue, WAITING_DEPS_REASON)
    for entry in applied.restore:
        transitions[entry.request_id] = (entry.issue, None)
    if transitions:
        store.record_wait_reasons(transitions, _plan_observed_at(now))
    _apply_waiting_deps_labels(client, applied)
    return applied


def sync_waiting_deps(
    store: QueueStore,
    client: ForgePort,
    *,
    now: datetime | None = None,
    only: set[str] | None = None,
) -> WaitingDepsTransition:
    """Public wrapper of ``_sync_waiting_deps``."""
    return _sync_waiting_deps(store, client, now=now or _now_local(), only=only)


def _completed_phase_request(
    snap: QueueSnapshot, issue: int, phase: str
) -> QueueRequest | None:
    for rid in reversed(snap.completed_request_ids):
        req = snap.requests.get(rid)
        if req is None or req.issue != issue or req.phase != phase:
            continue
        outcome = (snap.request_meta.get(rid) or {}).get("outcome")
        if outcome in _QUEUE_CHAIN_NEGATIVE_OUTCOMES:
            continue
        return req
    for rid in snap.active_order:
        req = snap.requests.get(rid)
        if req is not None and req.issue == issue and req.phase == phase:
            return req
    return None


def _chain_priority(
    store: QueueStore, snap: QueueSnapshot, issue: int, completed_phase: str
) -> tuple[str, list[str]]:
    """Priority and ``requested_by`` a chained request inherits from the finished phase."""
    prior = _completed_phase_request(snap, issue, completed_phase)
    eff = store.effective_request(snap, prior.request_id) if prior is not None else None
    priority = eff.priority if eff is not None else "normal"
    requested_by = (
        [f"queue-chain:{prior.request_id}"] if prior is not None else ["queue-chain"]
    )
    return priority, requested_by


def enqueue_then_phase(
    store: QueueStore, *, issue: int, finished_phase: str, next_phase: str, run_key: str
) -> EnqueueResult:
    """Request ``next_phase`` after ``finished_phase`` succeeded; one request per ``run_key``."""
    priority, requested_by = _chain_priority(store, store.snapshot(), issue, finished_phase)
    return store.enqueue(
        issue=issue,
        phase=next_phase,
        source=_QUEUE_CHAIN_SOURCE,
        actor_kind="automation",
        priority=priority,
        requested_by=requested_by,
        seed_key=f"queue-chain:{issue}:{next_phase}:{run_key}",
    )


def _try_enqueue_queue_chain(
    store: QueueStore,
    entry: dict[str, Any],
    snap: QueueSnapshot,
    issue: dict[str, Any],
    recorded: Mapping[str, str] | None,
) -> EnqueueResult | None:
    issue_num = entry.get("issue")
    if not isinstance(issue_num, int):
        return None
    completed_phase = _in_flight_entry_phase(entry)
    if not completed_phase:
        return None
    progress = issue_progress(label_names(issue), recorded, get_config())
    if progress.status(completed_phase) != "done":
        return None
    if progress.finished():
        return None
    design = _design_phase_name()
    if design and completed_phase == design:
        impl = _primary_impl_phase_name()
        if impl:
            excluded = get_config().excluded_labels(impl)
            if any(progress.has(lab) for lab in excluded):
                return None
    next_p = progress.next_phase(after=completed_phase)
    if next_p is None:
        return None
    if progress.status(next_p) is not None or _issue_has_phase_request(
        snap, issue_num, next_p
    ):
        return None
    priority, requested_by = _chain_priority(store, snap, issue_num, completed_phase)
    return store.enqueue(
        issue=issue_num,
        phase=next_p,
        source=_QUEUE_CHAIN_SOURCE,
        actor_kind="automation",
        priority=priority,
        requested_by=requested_by,
        seed_key=_queue_chain_seed_key(issue_num, next_p),
    )


def _recheck_dependents_after_merge(
    client: ForgePort, issue_number: int, open_issues: list[dict[str, Any]]
) -> None:
    """When a released in_flight Issue reaches a terminal label, re-run the scope_coupling
    deletion check on the open Issues that depend on it."""
    closing = _closing_phase_name()
    if closing is None:
        return
    try:
        issue = client.issue_get(issue_number, fields=["state", "labels"])
        snap = QueueStore().snapshot()
        progress = _progress_from_issue(issue, snap, issue_num=issue_number)
        if progress.status(closing) != "done":
            return
        on_dep_merge_done(issue_number, dependents_of(issue_number, open_issues), client=client)
    except Exception as exc:
        print(f"warning: scope_coupling recheck after #{issue_number} failed: {exc}", file=sys.stderr)


def _stopped_issues_from_client(client: ForgePort | None) -> list[dict[str, Any]]:
    if client is None:
        return []
    try:
        from issuesmith.andon import list_open

        return [{"issue": a.issue, "andon": a.id} for a in list_open(client)]
    except Exception:
        return []


def _release_finished_in_flight(
    store: QueueStore, client: ForgePort, open_issues: list[dict[str, Any]]
) -> None:
    from issuesmith.andon import list_open
    from issuesmith.contract import ANDON_KINDS

    ns = get_config().label_namespace
    andon_labels = {f"{ns}:andon-{kind}" for kind in ANDON_KINDS}
    open_by_issue: dict[int, str] | None = None

    def _open_andon_id(issue_num: int) -> str:
        nonlocal open_by_issue
        if open_by_issue is None:
            try:
                open_by_issue = {a.issue: a.id for a in list_open(client)}
            except Exception:
                open_by_issue = {}
        return open_by_issue.get(issue_num, "unknown")

    for entry in list(store.snapshot().in_flight):
        issue_num = entry.get("issue")
        if not isinstance(issue_num, int):
            continue
        try:
            issue = client.issue_get(issue_num, fields=["state", "labels"])
        except Exception as exc:
            logger.warning(
                "in_flight release skipped issue=#%s: issue_get failed: %s",
                issue_num,
                exc,
            )
            # Do not release a design slot until successor enqueue has been decided.
            continue
        if label_names(issue) & andon_labels:
            store.drop_stopped_issue(
                issue_num, f"stopped: andon {_open_andon_id(issue_num)}"
            )
            continue
        snap = store.snapshot()
        recorded = _recorded_phases(snap, issue_num)
        _try_enqueue_queue_chain(store, entry, snap, issue, recorded)
        if _in_flight_should_release(client, entry, snap, issue=issue):
            store.remove_in_flight(issue_num)
            _recheck_dependents_after_merge(client, issue_num, open_issues)


def halted_chain_parents(snap: QueueSnapshot) -> list[dict[str, Any]]:
    """Milestone chain parents with stage == "halted" and no closed_parent, sorted by parent."""
    out: list[dict[str, Any]] = []
    chains = snap.milestone_chains
    if not isinstance(chains, dict):
        return out
    for key, chain in chains.items():
        try:
            parent = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(chain, dict):
            continue
        if chain.get("stage") != "halted" or chain.get("closed_parent"):
            continue
        out.append({"parent": parent, "reason": str(chain.get("halted_reason") or "")})
    return sorted(out, key=lambda item: item["parent"])


def _find_untracked_running(client: ForgePort, snap: QueueSnapshot) -> list[int]:
    """Return impl-phase running issue numbers absent from ``snap.in_flight`` with a live DAG."""
    from issuesmith.observe.dag_state import load_dag_states

    tracked = {
        entry.get("issue") for entry in snap.in_flight if isinstance(entry, dict)
    }
    dag_states = load_dag_states(_setting("EXEC_PATH"), _setting("DONE_DIR"), _setting("DONE_DIR").parent / "running")
    impl_phase = _primary_impl_phase_name()
    if impl_phase is None:
        return []
    untracked: list[int] = []
    for num, state in dag_states.items():
        if state.status != "running" or num in tracked:
            continue
        recorded = snap.issue_phases.get(num)
        if recorded is None:
            continue
        progress = issue_progress(set(), recorded, get_config())
        if progress.status(impl_phase) == "running":
            untracked.append(num)
    return sorted(untracked)


def _recover_untracked_in_flight(
    client: ForgePort, store: QueueStore, snap: QueueSnapshot
) -> int:
    """Re-register impl-phase running Issues missing from in_flight (#3092 AC-2).

    Watcher dispatches impl DAGs without queue participation; if a design slot
    was released in the post-design-phase gap, those Issues vanish from tracking
    and orphan-gate the whole queue. Recover before ``_dispatch_pipeline_ready``.
    """
    untracked = _find_untracked_running(client, snap)
    recovered = 0
    for issue_num in untracked:
        try:
            issue = client.issue_get(
                issue_num, fields=["state", "labels", "body", "number"]
            )
        except Exception as exc:
            logger.debug(
                "in_flight_recovered skipped issue=#%s: issue_get failed: %s",
                issue_num,
                exc,
            )
            continue
        if issue_outcome(issue) != "open":
            # Closed Issues are not re-registered (the old open-only list excluded them).
            continue
        target_repo, allow_paths = _issue_target_meta(issue)
        impl_phase = _primary_impl_phase_name() or get_config().phases[0].name
        engine = _resolve_engine(impl_phase)
        store.add_in_flight(
            issue_num,
            engine,
            role="implementation",
            allow_paths=allow_paths,
            target_repo=target_repo or None,
        )
        logger.info("in_flight_recovered issue=#%s", issue_num)
        recovered += 1
    return recovered



def _required_engines_paused(
    quota_path: Path | None = None,
    engine_state_path: Path | None = None,
    role: str | None = None,
) -> list[str]:
    """Return engines that block dispatch for the given role(s) (quota + route selection)."""
    snapshot = _quota_snapshot(quota_path)
    if not snapshot.engines:
        return []

    if role is not None:
        sel = _role_engine_selection(
            role,
            quota_path=quota_path,
            engine_state_path=engine_state_path,
            snapshot=snapshot,
        )
        return list(sel.paused_required)

    blocked: list[str] = []
    seen: set[str] = set()
    for role_name in get_config().engines:
        sel = _role_engine_selection(
            role_name,
            quota_path=quota_path,
            engine_state_path=engine_state_path,
            snapshot=snapshot,
        )
        for engine_name in sel.paused_required:
            if engine_name in seen:
                continue
            seen.add(engine_name)
            blocked.append(engine_name)
    return blocked


_NIGHT_BUILTIN_SOURCES = frozenset({"night-queue-seed", "night-queue"})


def _source_in_window(
    source: str,
    actor_kind: str,
    now: datetime,
    start: str,
    end: str,
    extra_sources: frozenset[str] | None = None,
) -> bool:
    if actor_kind == "human":
        return True
    extra = extra_sources if extra_sources is not None else frozenset()
    if source in _NIGHT_BUILTIN_SOURCES or source in extra:
        return _in_window(now, start, end)
    return True


def _format_in_flight_status(snap: QueueSnapshot) -> str:
    concurrency = get_config().concurrency
    role_map = _required_engines()
    counts = in_flight_by_engine(snap.in_flight, role_engine_map=role_map)
    engines = sorted(set(counts) | set(concurrency.per_engine))
    if not engines:
        engines = sorted(role_map.values())
    parts: list[str] = []
    for engine in engines:
        limit = concurrency.limit(engine)
        parts.append(f"{engine}: {counts.get(engine, 0)}/{limit}")
    return "{" + ", ".join(parts) + "}"


def _list_open_issues(client: ForgePort) -> list[dict[str, Any]]:
    """List all open Issues (excluding PRs) via the production forge client contract.

    ``list_issues`` requires a label and cannot scan the whole repo for supersede.
    Use ``api_request("issues?state=open&...")`` which returns raw GitHub JSON.
    """
    raw: Any = None
    try:
        raw = api_request(client, "issues?state=open&per_page=100", paginate=True)
    except Exception:
        try:
            raw = api_request(client, "issues?state=open&per_page=100")
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        # GitHub /issues includes pull requests; skip them for supersede.
        if item.get("pull_request") is not None:
            continue
        state = str(item.get("state") or "OPEN").upper()
        out.append(
            {
                "number": item.get("number"),
                "title": item.get("title") or "",
                "state": state,
                "body": item.get("body") or "",
                "labels": item.get("labels") or [],
            }
        )
    return out


MAX_REPAIR_PER_REQUEST = 1


def _workflow_handler_steps() -> dict[str, list[dict]]:
    """Return handler_name -> step dicts from the workflow YAML."""
    from issuesmith.config import get_config

    workflow_path = get_config().paths.workflow
    if not workflow_path.exists():
        return {}
    try:
        import yaml as _yaml

        yml = _yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        result: dict[str, list[dict]] = {}
        for handler_name, handler_cfg in (yml.get("handlers") or {}).items():
            if not isinstance(handler_cfg, dict):
                continue
            steps = handler_cfg.get("steps") or []
            if isinstance(steps, list):
                result[handler_name] = [s for s in steps if isinstance(s, dict)]
        return result
    except Exception:
        return {}


def _step_to_handler_map() -> dict[str, str]:
    """Map step_id to handler_name by reading the workflow YAML."""
    result: dict[str, str] = {}
    for handler_name, steps in _workflow_handler_steps().items():
        for step in steps:
            sid = step.get("id")
            if isinstance(sid, str):
                result[sid] = handler_name
    return result


def step_before(step_id: str) -> str | None:
    """Latest ``depends`` predecessor of ``step_id`` within its handler's step order."""
    handler = _step_to_handler_map().get(step_id)
    if handler is None:
        return None
    steps = _workflow_handler_steps().get(handler, [])
    step_cfg: dict | None = None
    for step in steps:
        if step.get("id") == step_id:
            step_cfg = step
            break
    if step_cfg is None:
        return None
    raw_dep = step_cfg.get("depends")
    if not raw_dep:
        return None
    if isinstance(raw_dep, str):
        deps = [raw_dep]
    elif isinstance(raw_dep, list):
        deps = [d for d in raw_dep if isinstance(d, str)]
    else:
        return None
    order = [s.get("id") for s in steps if isinstance(s.get("id"), str)]
    best: str | None = None
    best_idx = -1
    for dep in deps:
        if dep not in order:
            continue
        idx = order.index(dep)
        if idx > best_idx:
            best_idx = idx
            best = dep
    return best


def _phase_handler_map() -> dict[str, str]:
    """Return phase -> handler mapping from config."""
    return {p.name: p.handler for p in get_config().phases if p.handler}


_MAX_GENERATION_SCAN = 16


def _handler_key_consumed(handler: str, issue: int) -> bool:
    """Whether this handler's idempotency key (including generations) is consumed in exec.jsonl.

    If consumed, re-adding the ready label does not start the ghdag watcher
    ("dispatch skipped (already dispatched)"; observed 2026-09-09 while recovering the
    CP2 FAIL of #2980). The generation must then be bumped to start it again.
    """
    if not _setting("EXEC_PATH").exists():
        return False
    from ghdag.io import check_idempotency

    workflow = get_config().workflow_name()
    base = f"{workflow}:{handler}:{issue}"
    keys = [base] + [f"{base}:{gen}" for gen in range(1, _MAX_GENERATION_SCAN)]
    return any(not check_idempotency(_setting("EXEC_PATH"), key) for key in keys)


def _trigger_ghdag_redispatch(issue: int, handler: str, reason: str) -> int:
    """Bump the ghdag generation and start the handler (same as `ghdag trigger --redispatch`)."""
    cfg = get_config()
    argv, cwd = ghdag_trigger_command(cfg, issue, handler, redispatch_reason=reason)
    proc = subprocess.run(argv, cwd=cwd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        print(
            f"[issuesmith-queue] ghdag redispatch failed for #{issue} handler={handler} "
            f"rc={proc.returncode}: {(proc.stderr or proc.stdout).strip()[-500:]}",
            file=sys.stderr,
        )
    return int(proc.returncode)


def handler_for_failed_step(
    failed_step: str, phases: Mapping[str, str] | None = None
) -> str:
    cfg = get_config()
    progress = issue_progress(set(), phases, cfg)
    step_map = _step_to_handler_map()
    h = step_map.get(failed_step)
    if h:
        return h
    for ph in cfg.phases:
        if progress.status(ph.name) in ("running", "ready"):
            if ph.handler:
                return ph.handler
    for ph in cfg.phases:
        if ph.role == "implementation" and ph.writes_files and ph.handler:
            return ph.handler
    return cfg.phases[0].handler if cfg.phases else ""


def infer_redispatch_phase(
    failed_step: str, phases: Mapping[str, str] | None = None
) -> str:
    cfg = get_config()
    progress = issue_progress(set(), phases, cfg)
    step_map = _step_to_handler_map()
    handler = step_map.get(failed_step)
    if handler:
        phase_name = cfg.phase_for_handler(handler)
        if phase_name:
            return phase_name

    design = cfg.design_phase()
    if design is not None:
        step_phase = cfg.phase_for_handler(handler) if handler else None
        if step_phase == design.name or (
            progress.status(design.name) != "done"
            and progress.status(design.name) in ("ready", "running")
        ):
            return design.name

    for ph in cfg.phases:
        if "closing_pr_exists" in ph.advance_when:
            if progress.status(ph.name) in ("ready", "running"):
                return ph.name

    for ph in cfg.phases:
        if ph.role == "implementation" and ph.writes_files:
            if "closing_pr_exists" not in ph.advance_when:
                return ph.name
    return cfg.phases[-1].name if cfg.phases else ""


def apply_redispatch_labels(
    client: ForgePort,
    issue_number: int,
    phase: str,
    current_labels: set[str],
) -> bool:
    from dataclasses import replace

    from issuesmith.ops.labels import project_issue
    from issuesmith.projection import IssueState, phase_status_of

    cfg = get_config()
    required = cfg.required_labels(phase)

    def change(st: IssueState) -> IssueState:
        phases = {name: status for name, status in st.phases.items() if name != phase}
        for lab in required:
            parsed = phase_status_of(lab, cfg)
            if parsed is not None:
                phases[parsed[0]] = parsed[1]
        return replace(st, phases=phases)

    add, remove = project_issue(client, issue_number, change)
    extra_add = sorted(
        lab
        for lab in required
        if lab not in current_labels and phase_status_of(lab, cfg) is None
    )
    if extra_add:
        client.issue_update(issue_number, labels_add=extra_add, labels_remove=[])
        return True
    return bool(add or remove)


def phase_preconditions(
    phase: str,
    issue: dict[str, Any],
    client: ForgePort,
    issue_number: int,
    *,
    recorded: Mapping[str, str] | None,
) -> tuple[bool, str]:
    from issuesmith.preconditions import PreconditionContext, evaluate

    cfg = get_config()
    try:
        ph = cfg.phase(phase)
    except KeyError:
        return False, f"unknown phase {phase}"
    progress = issue_progress(label_names(issue), recorded, cfg)
    ctx = PreconditionContext(
        issue=issue,
        labels=progress.as_labels(),
        client=client,
        issue_number=issue_number,
    )
    return evaluate(ph, ctx, cfg)


def _ensure_comment(
    client: ForgePort,
    issue_number: int,
    request_id: str,
    outcome: str,
    body: str,
) -> None:
    try:
        comments = client.get_issue_comments(issue_number)
    except Exception:
        comments = []
    if not isinstance(comments, list):
        comments = []
    if has_marker_comment(comments, request_id, outcome):
        return
    marker = comment_marker(request_id, outcome)
    client.issue_comment(issue_number, f"{body}\n\n{marker}")


def _post_or_defer_comment(
    store: QueueStore,
    client: ForgePort,
    request_id: str,
    issue_number: int,
    outcome: str,
    body: str,
) -> None:
    try:
        _ensure_comment(client, issue_number, request_id, outcome, body)
    except Exception as exc:
        logger.warning(
            "queue comment deferred issue=#%s request=%s outcome=%s: %s",
            issue_number,
            request_id,
            outcome,
            exc,
        )
        store.update_meta(
            request_id,
            {"pending_comment": {"issue": issue_number, "outcome": outcome, "body": body}},
        )


def _retry_pending_comments(store: QueueStore, client: ForgePort) -> None:
    for request_id, meta in list(store.snapshot().request_meta.items()):
        pending = meta.get("pending_comment") if isinstance(meta, dict) else None
        if not isinstance(pending, dict):
            continue
        try:
            _ensure_comment(
                client,
                int(pending["issue"]),
                request_id,
                str(pending["outcome"]),
                str(pending["body"]),
            )
        except Exception as exc:
            logger.warning(
                "queue pending comment still failing issue=#%s request=%s: %s",
                pending.get("issue"),
                request_id,
                exc,
            )
            continue
        store.update_meta(request_id, {"pending_comment": None})


def _apply_pass_through(
    store: QueueStore,
    client: ForgePort,
    request_id: str,
    req: QueueRequest,
    issue: dict[str, Any],
    reason: str,
) -> None:
    meta = store.snapshot().request_meta.get(request_id) or {}
    if meta.get("outcome") == "passed_through":
        return
    from dataclasses import replace

    from issuesmith.ops.labels import project_issue

    try:
        project_issue(
            client,
            req.issue,
            lambda st: replace(st, phases={**st.phases, req.phase: "done"}),
        )
    except Exception as exc:
        print(f"warning: failed to add done label: {exc}", file=sys.stderr)
    _ensure_comment(client, req.issue, request_id, "passed_through", reason)
    _record_wait_reason_ended(store, request_id, req.issue, now=_now_local())
    store.complete(request_id, "passed_through", extra_meta={"reason": reason})
    snap = store.snapshot()
    stored = snap.issue_phases.get(req.issue)
    recorded_overlay = {**(stored or {}), req.phase: "done"}
    _try_enqueue_queue_chain(
        store,
        {"issue": req.issue, "phase": req.phase},
        snap,
        issue,
        recorded_overlay,
    )


def _apply_repair(
    store: QueueStore,
    client: ForgePort,
    request_id: str,
    req: QueueRequest,
    issue: dict[str, Any],
    reason: str,
) -> None:
    snap = store.snapshot()
    count = int((snap.request_meta.get(request_id) or {}).get("repair_count", 0))
    if count >= MAX_REPAIR_PER_REQUEST:
        _apply_terminal(
            store,
            client,
            request_id,
            req.issue,
            "rejected",
            get_config().language.message("queue.repair_limit", reason=reason),
            add_rejected_label=True,
            comment=True,
        )
        return

    body = get_config().language.message("queue.intake_repair", reason=reason)
    _ensure_comment(client, req.issue, request_id, "repair", body)
    design_phase = _design_phase_name()
    if design_phase is None:
        return
    apply_redispatch_labels(client, req.issue, design_phase, label_names(issue))
    store.enqueue(
        issue=req.issue,
        phase=design_phase,
        source="queue-repair",
        actor_kind="automation",
        priority=req.priority,
        requested_by=[f"queue-repair:{request_id}"],
    )
    store.update_meta(
        request_id,
        {"repair_count": count + 1, "repair_reason": reason},
    )


def _apply_terminal(
    store: QueueStore,
    client: ForgePort,
    request_id: str,
    issue_number: int,
    decision_kind: str,
    reason: str,
    *,
    close_issue: bool = False,
    add_rejected_label: bool = False,
    comment: bool = True,
) -> None:
    meta = store.snapshot().request_meta.get(request_id) or {}
    if meta.get("outcome") == decision_kind:
        # Already terminal.
        return
    if comment:
        _ensure_comment(client, issue_number, request_id, decision_kind, reason)
    cfg = get_config()
    if add_rejected_label:
        try:
            client.issue_update(
                issue_number,
                labels_add=[f"{cfg.label_namespace}:rejected"],
                labels_remove=[],
            )
        except Exception as exc:
            print(f"warning: failed to add rejected label: {exc}", file=sys.stderr)
    if close_issue:
        close_reason = "not_planned" if add_rejected_label else "completed"
        try:
            client.issue_close(issue_number, reason=close_reason)
        except Exception as exc:
            print(f"warning: failed to close issue: {exc}", file=sys.stderr)
    _record_wait_reason_ended(store, request_id, issue_number, now=_now_local())
    store.complete(request_id, decision_kind, extra_meta={"reason": reason})


def ensure_seeds_enqueued(store: QueueStore, *, seed_path: Path | None = None, now: datetime | None = None) -> int:
    now = now or _now_local()
    count = 0
    for entry in load_seed_entries(seed_path):
        result = store.enqueue(
            issue=int(entry["issue"]),
            phase=str(entry["phase"]),
            source="night-queue-seed",
            actor_kind="automation",
            priority="low",
            requested_by=["night-queue"],
            requested_at=now.isoformat(),
            seed_key=str(entry["seed_key"]),
        )
        if result.created:
            count += 1
    return count


def _github_api_brake_reason(now: datetime) -> str:
    """Return a skip reason when the GitHub API budget is below api_brake (#3769), else ''."""
    from issuesmith.config import ApiBrakeConfig
    from issuesmith.quota_gate import is_github_api_low, read_github_api_state

    cfg = get_config()
    brake = getattr(cfg, "api_brake", None) or ApiBrakeConfig()
    if not brake.enabled:
        return ""
    state = read_github_api_state(cfg.paths.exec_jsonl.parent / "audit.jsonl")
    if state is None or not is_github_api_low(state, brake.min_remaining, now):
        return ""
    reset_str = state.reset_at.astimezone(now.tzinfo).strftime("%H:%M")
    return f"github_api_low (remaining={state.remaining}, reset={reset_str})"


def _evaluate_global_plan_wait(
    snap: QueueSnapshot,
    idle_minutes: int,
    now: datetime,
) -> tuple[PlanReason | None, str]:
    global_blocks = _global_blocks(snap)
    if global_blocks:
        return "halt", _block_wait_detail(global_blocks)
    if not _dispatch_pipeline_ready(snap, idle_minutes, now):
        return "pipeline_not_idle", "pipeline not idle"
    return None, ""


def _plan_wait_entry(
    req: QueueRequest,
    reason: PlanReason,
    detail: str,
    engine: str | None = None,
) -> PlanEntry:
    return PlanEntry(
        request_id=req.request_id,
        issue=req.issue,
        phase=req.phase,
        engine=engine,
        decision="wait",
        reason=reason,
        detail=detail,
    )


def _plan_observed_at(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=_setting("TZ")).astimezone(timezone.utc)
    return now.astimezone(timezone.utc)


def _record_plan_wait_reasons(
    store: QueueStore,
    queue_plan: QueuePlan,
    *,
    now: datetime,
) -> None:
    transitions: dict[str, tuple[int, str | None]] = {}
    for entry in queue_plan.entries:
        if entry.decision == "wait":
            transitions[entry.request_id] = (entry.issue, entry.reason)
        else:
            transitions[entry.request_id] = (entry.issue, None)
    if transitions:
        store.record_wait_reasons(transitions, _plan_observed_at(now))


def _record_wait_reason_ended(
    store: QueueStore,
    request_id: str,
    issue: int,
    *,
    now: datetime,
) -> None:
    store.record_wait_reasons({request_id: (issue, None)}, _plan_observed_at(now))


def _global_wait_plan(
    store: QueueStore,
    snap: QueueSnapshot,
    reason: PlanReason,
    detail: str,
) -> QueuePlan:
    entries: list[PlanEntry] = []
    for rid in list(snap.active_order):
        req = store.effective_request(snap, rid)
        if req is None:
            continue
        try:
            engine = _resolve_engine(req.phase)
        except Exception:
            engine = None
        entries.append(_plan_wait_entry(req, reason, detail, engine))
    return QueuePlan(
        revision=snap.revision,
        entries=tuple(entries),
        halt=reason == "halt",
    )


def _plan_with_window(
    store: QueueStore,
    client: ForgePort,
    *,
    now: datetime,
    window: tuple[str, str, int],
    extra_sources: frozenset[str] | None = None,
) -> QueuePlan:
    snap = store.snapshot()
    start, end, idle_minutes = window

    brake = _github_api_brake_reason(now)
    if brake:
        return _global_wait_plan(store, snap, "api_brake", brake)

    global_reason, global_detail = _evaluate_global_plan_wait(
        snap, idle_minutes, now
    )
    if global_reason is not None:
        return _global_wait_plan(store, snap, global_reason, global_detail)

    conflict_inputs, open_pr_occupancy = _allow_paths_conflict_inputs(client, snap)
    virtual_conflict = list(conflict_inputs)

    concurrency = get_config().concurrency
    role_map = _required_engines()
    counts = in_flight_by_engine(snap.in_flight, role_engine_map=role_map)
    max_per_tick = 1 if _serial_concurrency() else concurrency.max_dispatch_per_tick
    dispatched_this_tick = 0
    entries: list[PlanEntry] = []
    high_rids: set[str] = set()

    def _plan_order_rank(rid: str) -> int:
        eff = store.effective_request(snap, rid)
        return PRIORITY_RANK.get(eff.priority, 99) if eff is not None else 99

    ordered_rids = sorted(list(snap.active_order), key=_plan_order_rank)

    for rid in ordered_rids:
        req = store.effective_request(snap, rid)
        if req is None:
            continue
        try:
            engine = _resolve_engine(req.phase)
        except Exception:
            engine = None

        if req.priority == "high":
            high_rids.add(req.request_id)

        if req.priority == "low":
            barrier_high: list[int] = []
            seen_barrier_high: set[int] = set()
            for prior in entries:
                if prior.request_id not in high_rids:
                    continue
                if prior.reason in _NON_BARRIER_REASONS:
                    continue
                if prior.issue in seen_barrier_high:
                    continue
                barrier_high.append(prior.issue)
                seen_barrier_high.add(prior.issue)
            if barrier_high:
                detail = "waiting high: " + ", ".join(f"#{n}" for n in barrier_high)
                entries.append(_plan_wait_entry(req, "priority_barrier", detail, engine))
                continue

        if not _source_in_window(
            req.source, req.actor_kind, now, start, end, extra_sources
        ):
            entries.append(_plan_wait_entry(req, "window", "outside source window", engine))
            continue

        meta = snap.request_meta.get(rid) or {}
        is_resume_request = request_has_resume_payload(meta)
        target_repo = meta.get("target_repo")
        target_repo_str = str(target_repo) if target_repo else None
        req_blocks = _blocks_for_request(
            snap, phase=req.phase, target_repo=target_repo_str
        )
        if req_blocks:
            entries.append(
                _plan_wait_entry(req, "halt", _block_wait_detail(req_blocks), engine)
            )
            continue

        role = _phase_role_map()[req.phase]
        paused_for_role = _required_engines_paused(role=role)
        if paused_for_role:
            detail = (
                f"required engine paused: {', '.join(paused_for_role)} (role={role})"
            )
            entries.append(_plan_wait_entry(req, "engine_paused", detail, engine))
            continue

        own_slots = 0
        if engine is not None:
            own_slots = in_flight_by_engine(
                [e for e in snap.in_flight if e.get("issue") == req.issue],
                role_engine_map=role_map,
            ).get(engine, 0)
        if engine is not None and counts.get(engine, 0) - own_slots >= concurrency.limit(engine):
            detail = f"engine slot full ({engine})"
            entries.append(_plan_wait_entry(req, "slot_full", detail, engine))
            continue

        try:
            issue = client.issue_get(
                req.issue, fields=["state", "labels", "title", "body", "number"]
            )
        except Exception as exc:
            detail = f"issue_get #{req.issue} failed: {exc}"
            entries.append(_plan_wait_entry(req, "issue_fetch_failed", detail, engine))
            continue

        if not is_resume_request:
            recorded = _recorded_phases(snap, req.issue)
            decision = deterministic_decision(
                req,
                issue,
                recorded=recorded,
                force=store.is_force(snap, rid),
            )
            if decision.kind == "repair" or decision.kind != "keep":
                detail = decision.reason or decision.kind
                entries.append(_plan_wait_entry(req, "decision_pending", detail, engine))
                continue

            ok, why = phase_preconditions(
                req.phase, issue, client, req.issue, recorded=recorded
            )
            if not ok:
                entries.append(
                    _plan_wait_entry(req, "precondition", why or "precondition failed", engine)
                )
                continue

            impl_phase = _primary_impl_phase_name()
            if impl_phase and req.phase == impl_phase:
                refs = deletion_references_for_body(str(issue.get("body") or ""))
                if refs:
                    lang = get_config().language
                    references = format_deletion_references(
                        refs, lang.message("queue.deletion_refs_lead_dispatch")
                    )
                    detail = lang.message(
                        "queue.deletion_refs_before_dispatch", references=references
                    )
                    entries.append(_plan_wait_entry(req, "deletion_refs", detail, engine))
                    continue

        candidate_repo, candidate_paths = _issue_target_meta(issue)
        conflict = _allow_paths_conflict(
            candidate_repo,
            candidate_paths,
            virtual_conflict,
            candidate_phase=req.phase,
            candidate_issue=req.issue,
        )
        if conflict is not None:
            conflict_entry = _conflict_entry_for_issue(
                conflict, list(snap.in_flight), open_pr_occupancy
            )
            overlap = _conflict_overlap_path(candidate_paths, conflict_entry)
            detail = _format_allow_paths_wait_line(
                req.issue, conflict, conflict_entry, overlap
            ).strip()
            entries.append(
                _plan_wait_entry(req, "allow_paths_conflict", detail, engine)
            )
            continue

        if dispatched_this_tick >= max_per_tick:
            entries.append(
                _plan_wait_entry(req, "max_dispatch_reached", "max dispatch per tick", engine)
            )
            continue

        entries.append(
            PlanEntry(
                request_id=req.request_id,
                issue=req.issue,
                phase=req.phase,
                engine=engine,
                decision="dispatch",
                reason="ok",
                detail="dispatched",
            )
        )
        dispatched_this_tick += 1
        if engine is not None:
            counts[engine] = counts.get(engine, 0) + 1
        virtual_conflict.append(
            {
                "issue": req.issue,
                "engine": engine,
                "role": role,
                "phase": req.phase,
                "allow_paths": list(candidate_paths),
                "target_repo": candidate_repo or None,
            }
        )

    return QueuePlan(
        revision=snap.revision,
        entries=tuple(entries),
        halt=_plan_has_global_halt(snap),
    )


def plan(
    store: QueueStore,
    client: ForgePort,
    *,
    now: datetime,
) -> QueuePlan:
    return _plan_with_window(
        store,
        client,
        now=now,
        window=seed_window(None),
        extra_sources=seed_extra_sources(None),
    )


def _apply_resume_plan_dispatch(
    store: QueueStore,
    client: ForgePort,
    entry: PlanEntry,
    req: QueueRequest,
    issue: dict[str, Any],
) -> DispatchStarted | None:
    from issuesmith.resume import dispatch_queued_from_step_resume

    lang = get_config().language

    def _report_failure(reason: str) -> None:
        _post_or_defer_comment(
            store,
            client,
            entry.request_id,
            req.issue,
            "resume_failed",
            lang.message(
                "queue.resume_failed",
                request_id=entry.request_id,
                issue=req.issue,
                reason=reason,
            ),
        )

    snap = store.snapshot()
    meta = snap.request_meta.get(entry.request_id) or {}
    try:
        payload = parse_resume_payload(meta)
    except QueueValidationError as exc:
        store.complete(
            entry.request_id,
            "failed",
            extra_meta={"reason": str(exc)},
        )
        _report_failure(str(exc))
        return None

    candidate_repo, candidate_paths = _issue_target_meta(issue)
    role = _phase_role_map()[req.phase]
    engine = entry.engine or _resolve_engine(req.phase)
    store.add_in_flight(
        req.issue,
        engine,
        role=role,
        phase=req.phase,
        allow_paths=candidate_paths,
        target_repo=candidate_repo or None,
    )
    rc = dispatch_queued_from_step_resume(req.issue, payload)
    if rc != 0:
        store.remove_in_flight(req.issue)
        store.complete(
            entry.request_id,
            "failed",
            extra_meta={"reason": f"resume recover failed (rc={rc})"},
        )
        logger.error(
            "queue resume failed issue=#%s request=%s from_step=%s rc=%s",
            req.issue,
            entry.request_id,
            payload.from_step,
            rc,
        )
        _report_failure(f"resume from step {payload.from_step} failed (rc={rc})")
        return None
    store.complete(
        entry.request_id,
        "dispatched",
        extra_meta={"resume_from": payload.from_step},
    )
    return DispatchStarted(
        issue=req.issue, label="", request_id=entry.request_id, engine=engine
    )


def _apply_plan_dispatch(
    store: QueueStore,
    client: ForgePort,
    entry: PlanEntry,
) -> DispatchStarted | None:
    snap = store.snapshot()
    req = store.effective_request(snap, entry.request_id)
    if req is None:
        raise RuntimeError(f"missing request {entry.request_id}")
    issue = client.issue_get(
        req.issue, fields=["state", "labels", "title", "body", "number"]
    )
    meta = snap.request_meta.get(entry.request_id) or {}
    if request_has_resume_payload(meta):
        return _apply_resume_plan_dispatch(store, client, entry, req, issue)
    candidate_repo, candidate_paths = _issue_target_meta(issue)
    role = _phase_role_map()[req.phase]
    engine = entry.engine or _resolve_engine(req.phase)
    from dataclasses import replace

    from issuesmith.ops.labels import project_issue

    lang = get_config().language
    label = get_config().phase_labels(req.phase)[0]
    previous: list[str | None] = []

    def _to_ready(st: Any) -> Any:
        previous.append(st.phases.get(req.phase))
        return replace(st, phases={**st.phases, req.phase: "ready"})

    project_issue(client, req.issue, _to_ready, raise_on_error=True)
    handler = _phase_handler_map().get(req.phase)
    redispatch_note = ""
    if handler and _handler_key_consumed(handler, req.issue):
        rc = _trigger_ghdag_redispatch(
            req.issue, handler, reason=f"queue request {entry.request_id} ({req.source})"
        )
        if rc != 0:
            store.complete(
                entry.request_id,
                "failed",
                extra_meta={"reason": f"ghdag redispatch failed (rc={rc})"},
            )
            prior = previous[0] if previous else None

            def _restore(st: Any) -> Any:
                phases = dict(st.phases)
                if prior is None:
                    phases.pop(req.phase, None)
                else:
                    phases[req.phase] = prior
                return replace(st, phases=phases)

            project_issue(client, req.issue, _restore)
            logger.error(
                "queue start failed issue=#%s request=%s: ghdag redispatch rc=%s",
                req.issue,
                entry.request_id,
                rc,
            )
            _post_or_defer_comment(
                store,
                client,
                entry.request_id,
                req.issue,
                "dispatch_failed",
                lang.message(
                    "queue.dispatch_failed",
                    request_id=entry.request_id,
                    note=lang.message(
                        "queue.redispatch_failed", rc=rc, issue=req.issue, handler=handler
                    ),
                ),
            )
            return None
        redispatch_note = lang.message("queue.redispatch_ok")
    store.add_in_flight(
        req.issue,
        engine,
        role=role,
        phase=req.phase,
        allow_paths=candidate_paths,
        target_repo=candidate_repo or None,
    )
    store.complete(entry.request_id, "dispatched", extra_meta={"label": label})
    _post_or_defer_comment(
        store,
        client,
        entry.request_id,
        req.issue,
        "dispatched",
        lang.message(
            "queue.dispatched", label=label, request_id=entry.request_id, note=redispatch_note
        ),
    )
    return DispatchStarted(
        issue=req.issue, label=label, request_id=entry.request_id, engine=engine
    )


def _sync_deletion_refs_comments(
    store: QueueStore,
    client: ForgePort,
    queue_plan: QueuePlan,
) -> None:
    for entry in queue_plan.entries:
        if entry.reason != "deletion_refs":
            continue
        try:
            issue = client.issue_get(entry.issue, fields=["body"])
        except Exception as exc:
            logger.warning(
                "deletion_refs comment skipped issue=#%s: issue_get failed: %s",
                entry.issue,
                exc,
            )
            continue
        refs = deletion_references_for_body(str(issue.get("body") or ""))
        if not refs:
            continue
        lang = get_config().language
        references = format_deletion_references(
            refs, lang.message("queue.deletion_refs_lead_dispatch")
        )
        _ensure_comment(
            client,
            entry.issue,
            entry.request_id,
            "scope_coupling_blocked",
            lang.message("queue.deletion_refs_before_dispatch", references=references),
        )


def apply(
    store: QueueStore,
    client: ForgePort,
    queue_plan: QueuePlan,
) -> list[DispatchStarted]:
    _retry_pending_comments(store, client)
    if store.snapshot().revision != queue_plan.revision:
        return []
    from issuesmith.ops.labels import LabelProjectionError

    started: list[DispatchStarted] = []
    for entry in queue_plan.entries:
        if entry.decision != "dispatch":
            continue
        try:
            result = _apply_plan_dispatch(store, client, entry)
            if result is not None:
                started.append(result)
        except LabelProjectionError as exc:
            store.update_meta(
                entry.request_id,
                {
                    "label_projection_error": {
                        "issue": entry.issue,
                        "message": str(exc),
                    }
                },
            )
    return started


def _dispatch_result_reason_from_plan(
    queue_plan: QueuePlan,
    started: list[DispatchStarted],
) -> str:
    if started:
        return "dispatched"
    last_paused: str | None = None
    for entry in queue_plan.entries:
        if entry.reason == "engine_paused":
            last_paused = entry.detail
    if last_paused:
        return last_paused
    global_reason, global_detail = None, ""
    for entry in queue_plan.entries:
        if entry.reason in (
            "halt",
            "pipeline_not_idle",
        ):
            global_reason = entry.reason
            global_detail = entry.detail
            break
    if global_reason == "halt":
        return global_detail if global_detail.startswith("halted") else f"halted: {global_detail}"
    if global_reason == "pipeline_not_idle":
        return global_detail
    return "no dispatchable request"


def _pruned_phase_message(pruned: tuple[tuple[str, str], ...]) -> str:
    phases = ", ".join(sorted({phase for _, phase in pruned}))
    return f"queue: pruned {len(pruned)} request(s) with unknown phase: {phases}"


def dispatch_one(
    now: datetime | None = None,
    client: ForgePort | None = None,
    *,
    store: QueueStore | None = None,
    seed_path: Path | None = None,
    skip_seed: bool = False,
) -> DispatchResult:
    now = now or _now_local()
    store = store or QueueStore()
    pruned: tuple[tuple[str, str], ...] = tuple(store.prune_unknown_phase_requests())
    # One tick = one read per Issue / one open-issue list (#3759).
    client = _TickCachedForge(client or get_forge(repo=_setting("REPO")))
    start, end, idle_minutes = seed_window(seed_path)
    extra_sources = seed_extra_sources(seed_path)

    if not skip_seed:
        ensure_seeds_enqueued(store, seed_path=seed_path, now=now)

    brake = _github_api_brake_reason(now)
    if brake:
        snap = store.snapshot()
        if snap.active_order:
            brake_plan = _global_wait_plan(store, snap, "api_brake", brake)
            _record_plan_wait_reasons(store, brake_plan, now=now)
        return DispatchResult(dispatched=False, reason=brake, pruned=pruned)

    _retry_pending_comments(store, client)
    advance_milestone_chains(store, client, get_config())

    snap = store.snapshot()
    if snap.active_order or snap.waiting_deps:
        _sync_waiting_deps(store, client, now=now)

    # Fetch issues for active requests.
    snap = store.snapshot()
    issues: dict[int, dict[str, Any]] = {}
    for rid in list(snap.active_order):
        req = store.effective_request(snap, rid)
        if req is None:
            continue
        if req.issue not in issues:
            try:
                data = client.issue_get(
                    req.issue, fields=["state", "labels", "title", "body", "number"]
                )
                data.setdefault("number", req.issue)
                issues[req.issue] = data
            except GitHubApiError as exc:
                if exc.status_code == 404:
                    _record_wait_reason_ended(
                        store, rid, req.issue, now=now
                    )
                    store.complete(
                        rid,
                        "not_found",
                        extra_meta={"reason": f"issue #{req.issue} does not exist (404)"},
                    )
                    print(f"not_found: #{req.issue} (404)", file=sys.stderr)
                    continue
                print(f"warning: issue_get #{req.issue} failed: {exc}", file=sys.stderr)
                continue
            except Exception as exc:
                print(f"warning: issue_get #{req.issue} failed: {exc}", file=sys.stderr)
                continue

    open_issues = _list_open_issues(client)
    if not open_issues:
        open_issues = [
            iss for iss in issues.values() if str(iss.get("state", "")).upper() == "OPEN"
        ]
    else:
        seen = {i.get("number") for i in open_issues}
        for iss in issues.values():
            if str(iss.get("state", "")).upper() != "OPEN":
                continue
            num = iss.get("number")
            if num not in seen:
                open_issues.append(iss)

    # Deterministic decisions first.
    snap = store.snapshot()
    pass_through_this_tick = False
    for rid in list(snap.active_order):
        req = store.effective_request(snap, rid)
        if req is None:
            continue
        issue = issues.get(req.issue)
        if issue is None:
            continue
        triage_meta = snap.request_meta.get(rid) or {}
        if request_has_resume_payload(triage_meta):
            continue
        recorded = _recorded_phases(snap, req.issue)
        decision = deterministic_decision(
            req,
            issue,
            recorded=recorded,
            force=store.is_force(snap, rid),
        )
        if decision.kind == "keep":
            continue
        if decision.kind == "pass_through":
            _apply_pass_through(store, client, rid, req, issue, decision.reason)
            pass_through_this_tick = True
            continue
        if decision.kind == "repair":
            _apply_repair(store, client, rid, req, issue, decision.reason)
            continue
        _apply_terminal(
            store,
            client,
            rid,
            req.issue,
            decision.kind,
            decision.reason,
            close_issue=decision.close_issue,
            add_rejected_label=decision.add_rejected_label,
            comment=decision.comment,
        )

    if pass_through_this_tick:
        return DispatchResult(False, reason="phase passed through", pruned=pruned)

    snap = store.snapshot()
    triage_revision = snap.revision
    if triage_revision > snap.last_triaged_revision and snap.active_order:
        active_reqs = []
        for rid in snap.active_order:
            req = store.effective_request(snap, rid)
            if req is not None:
                active_reqs.append(req)
        fallback_order = deterministic_order(active_reqs)
        fallback_order = apply_deterministic_order_constraints(
            fallback_order,
            {r.request_id: r for r in active_reqs},
            now=now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc),
        )
        adopted_fallback = store.replace_order(triage_revision, fallback_order)
        if not adopted_fallback:
            store.mark_triaged(triage_revision)

    snap = store.snapshot()
    # Release finished in_flight even when the queue is empty (absorbs milestone C0).
    if snap.in_flight:
        with store.dispatch_lock():
            _release_finished_in_flight(store, client, open_issues)
            snap = store.snapshot()

    if not snap.active_order:
        return DispatchResult(False, reason="empty queue", pruned=pruned)

    with store.dispatch_lock():
        _release_finished_in_flight(store, client, open_issues)
        snap = store.snapshot()

        global_blocks = _global_blocks(snap)
        if global_blocks:
            halt_plan = _global_wait_plan(
                store,
                snap,
                "halt",
                _block_wait_detail(global_blocks),
            )
            _record_plan_wait_reasons(store, halt_plan, now=now)
            return DispatchResult(
                False, reason=_block_wait_detail(global_blocks), pruned=pruned
            )
            # Non-"all" scopes are checked per-request in the dispatch loop below.

        # AC-2: re-register impl-phase running Issues missing from in_flight before
        # orphan detection in _dispatch_pipeline_ready can halt the whole queue.
        recovered = _recover_untracked_in_flight(client, store, snap)
        if recovered:
            snap = store.snapshot()

        if not _dispatch_pipeline_ready(snap, idle_minutes, now):
            idle_plan = _global_wait_plan(
                store,
                snap,
                "pipeline_not_idle",
                "pipeline not idle",
            )
            _record_plan_wait_reasons(store, idle_plan, now=now)
            return DispatchResult(False, reason="pipeline not idle", pruned=pruned)

        queue_plan = _plan_with_window(
            store,
            client,
            now=now,
            window=(start, end, idle_minutes),
            extra_sources=extra_sources,
        )
        _record_plan_wait_reasons(store, queue_plan, now=now)
        _sync_deletion_refs_comments(store, client, queue_plan)
        started = apply(store, client, queue_plan)
        if started:
            first = started[0]
            return DispatchResult(
                True,
                issue=first.issue,
                label=first.label,
                request_id=first.request_id,
                reason="dispatched",
                started=tuple(started),
                pruned=pruned,
            )
        return DispatchResult(
            False,
            reason=_dispatch_result_reason_from_plan(queue_plan, started),
            pruned=pruned,
        )

    return DispatchResult(False, reason="no dispatchable request", pruned=pruned)


def enqueue_payload(
    *,
    issue: int,
    phase: str,
    source: str,
    actor_kind: str,
    priority: str,
    requested_by: str,
    force: bool = False,
) -> dict[str, Any]:
    """Enqueue a request and return the result dict ``queue enqueue`` prints."""
    store = QueueStore()
    try:
        result = store.enqueue(
            issue=issue,
            phase=phase,
            source=source,
            actor_kind=actor_kind,
            priority=priority,
            requested_by=[requested_by],
            force=bool(force),
        )
    except QueueValidationError as exc:
        raise IssuesmithError(str(exc), code="INVALID_VALUE", hint=exc.hint) from exc
    parked = bool(result.waiting_deps)
    message = result.message
    try:
        forge = get_forge(repo=_setting("REPO"))
    except Exception:
        forge = None
    if forge is not None and result.request_id:
        applied = _sync_waiting_deps(
            store, forge, now=_now_local(), only={result.request_id}
        )
        if any(entry.request_id == result.request_id for entry in applied.park):
            parked = True
            if not result.merged:
                message = "parked: dependencies not satisfied"
    return {
        "request_id": result.request_id,
        "created": result.created,
        "merged": result.merged,
        "message": message,
        "waiting_deps": parked,
    }


def _cmd_enqueue(args: argparse.Namespace) -> int:
    try:
        payload = enqueue_payload(
            issue=args.issue,
            phase=args.phase,
            source=args.source,
            actor_kind=args.actor_kind,
            priority=args.priority,
            requested_by=args.requested_by,
            force=bool(args.force),
        )
    except IssuesmithError as exc:
        return fail(exc.code, exc.message, exc.hint)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _cmd_tick(args: argparse.Namespace) -> int:
    store = QueueStore()
    result = dispatch_one(store=store, seed_path=Path(args.seed) if getattr(args, "seed", None) else None)
    if result.pruned:
        print(_pruned_phase_message(result.pruned))
    if result.dispatched:
        for item in result.started or (
            DispatchStarted(result.issue or 0, result.label or "", result.request_id or "", ""),
        ):
            print(f"dispatched #{item.issue} {item.label} request={item.request_id}")
    else:
        print(f"no dispatch: {result.reason}")
    return 0


_WAIT_REASON_LABELS: dict[str, str] = {
    "slot_full": "slot not free",
    "allow_paths_conflict": "overlaps another request",
    "engine_paused": "engine paused",
    "pipeline_not_idle": "waiting for line to settle",
    "precondition": "precondition not met",
}


def _idle_remaining_minutes(
    idle_minutes: int, latest_done: float | None, now: datetime
) -> int | None:
    """Minutes until the settle wait ends, or None without a done time."""
    if latest_done is None:
        return None
    return max(0, math.ceil((latest_done + idle_minutes * 60 - now.timestamp()) / 60))


def _wait_reason_fields(
    meta: Mapping[str, Any],
    *,
    idle_minutes: int,
    latest_done: float | None,
    now: datetime,
) -> dict[str, Any] | None:
    reason = meta.get("wait_reason")
    if not reason:
        return None
    reason = str(reason)
    fields: dict[str, Any] = {
        "wait_reason": reason,
        "wait_reason_observed_at": meta.get("wait_reason_observed_at"),
        "wait_label": _WAIT_REASON_LABELS.get(reason, reason),
    }
    if reason == "pipeline_not_idle":
        fields["idle_remaining_minutes"] = _idle_remaining_minutes(
            idle_minutes, latest_done, now
        )
    return fields


def _format_wait_suffix(fields: Mapping[str, Any] | None) -> str:
    if fields is None:
        return ""
    out = f" wait={fields['wait_label']}"
    remaining = fields.get("idle_remaining_minutes")
    if isinstance(remaining, int) and not isinstance(remaining, bool):
        out += f" ({remaining} min left)"
    return out


def status_payload(
    *,
    queue_path: Path | None = None,
    state_path: Path | None = None,
    lock_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or _now_local()
    store = QueueStore(
        queue_path=queue_path,
        state_path=state_path,
        lock_path=lock_path,
    )
    snap = store.snapshot()
    status_client: ForgePort | None = None
    try:
        status_client = get_forge(repo=_setting("REPO"))
    except Exception:
        status_client = None
    stopped_issues = _stopped_issues_from_client(status_client)
    if status_client is None:
        queue_plan = QueuePlan(
            revision=snap.revision, entries=(), halt=_plan_has_global_halt(snap)
        )
    else:
        queue_plan = plan(store, status_client, now=now)
    waiting = sorted(snap.waiting_deps, key=lambda e: (e.parked_at, e.request_id))
    _start, _end, idle_minutes = seed_window(None)
    latest_done = _issuesmith_latest_done_mtime()
    wait_reasons: list[dict[str, Any]] = []
    for rid in snap.active_order:
        fields = _wait_reason_fields(
            snap.request_meta.get(rid) or {},
            idle_minutes=idle_minutes,
            latest_done=latest_done,
            now=now,
        )
        if fields is None:
            continue
        req = store.effective_request(snap, rid)
        wait_reasons.append(
            {"request_id": rid, "issue": req.issue if req else None, **fields}
        )
    return {
        "revision": snap.revision,
        "active": len(snap.active_order),
        "blocks": [b.to_dict() for b in snap.blocks],
        "in_flight": list(snap.in_flight),
        "stopped": stopped_issues,
        "plan": [_plan_entry_to_dict(e) for e in queue_plan.entries],
        "waiting_deps": [entry.to_dict() for entry in waiting],
        "halted_chains": halted_chain_parents(snap),
        "wait_reasons": wait_reasons,
        "observe_andons": [
            {"id": e["id"], "kind": e.get("kind", ""), "summary": e.get("summary", "")}
            for e in store.observe_open_andons()
        ],
    }


def _cmd_status(args: argparse.Namespace, *, now: datetime | None = None) -> int:
    now = now or _now_local()
    store = QueueStore()
    snap = store.snapshot()
    if getattr(args, "json", False):
        print(
            json.dumps(
                status_payload(
                    queue_path=store.queue_path,
                    state_path=store.state_path,
                    lock_path=store.lock_path,
                    now=now,
                ),
                ensure_ascii=False,
            )
        )
        return 0
    status_client: ForgePort | None = None
    try:
        status_client = get_forge(repo=_setting("REPO"))
    except Exception:
        status_client = None
    stopped_issues = _stopped_issues_from_client(status_client)
    print(
        "issuesmith-queue status: "
        f"revision={snap.revision} "
        f"active={len(snap.active_order)} "
        f"blocks={len(snap.blocks)}"
    )
    print(f"  in_flight: {_format_in_flight_status(snap)}")
    if snap.waiting_deps:
        ordered = sorted(snap.waiting_deps, key=lambda e: (e.parked_at, e.request_id))
        nums = ", ".join(f"#{entry.issue}" for entry in ordered)
        print(f"  waiting_deps: {len(ordered)} ({nums})")
    halted = halted_chain_parents(snap)
    if halted:
        print(f"  halted_chains: {len(halted)}")
        for item in halted:
            print(f"  - halted chain parent=#{item['parent']} reason={item['reason']}")
    for oa in store.observe_open_andons():
        print(
            f"  - observe andon id={oa['id']} kind={oa.get('kind', '')} "
            f"summary={oa.get('summary', '')}"
        )
    for entry in snap.in_flight:
        issue_num = entry.get("issue")
        engine = entry.get("engine", "")
        role = entry.get("role")
        role_part = f" role={role}" if role else ""
        print(f"  - in_flight issue=#{issue_num} engine={engine}{role_part}")
    for stopped in stopped_issues:
        issue_num = stopped.get("issue")
        andon_id = stopped.get("andon", "")
        if isinstance(issue_num, int):
            print(f"  - stopped issue=#{issue_num} andon={andon_id}")
    for block in snap.blocks:
        print(
            f"  block scope={block.scope} kind={block.kind} reason={block.reason!r}"
            f" until={block.until} set_by={block.set_by}"
        )
    client: ForgePort | None = None
    try:
        client = get_forge(repo=_setting("REPO"))
    except Exception:
        client = None
    open_pr_occupancy: list[dict[str, Any]] = []
    conflict_inputs: list[dict[str, Any]] = list(snap.in_flight)
    if client is not None:
        conflict_inputs, open_pr_occupancy = _allow_paths_conflict_inputs(client, snap)
    _start, _end, idle_minutes = seed_window(None)
    latest_done = _issuesmith_latest_done_mtime()
    for rid in snap.active_order:
        req = store.effective_request(snap, rid)
        if not req:
            continue
        wait_suffix = _format_wait_suffix(
            _wait_reason_fields(
                snap.request_meta.get(rid) or {},
                idle_minutes=idle_minutes,
                latest_done=latest_done,
                now=now,
            )
        )
        role = _phase_role_map().get(req.phase, "")
        try:
            engine = _resolve_engine(req.phase)
        except Exception:
            engine = "?"
        print(
            f"  - {rid[:8]}… issue=#{req.issue} phase={req.phase} "
            f"engine={engine} role={role} priority={req.priority} source={req.source}"
            f"{wait_suffix}"
        )
        if role and engine not in ("", "?"):
            pinned = _explicit_engine_for_role(_read_engine_state_raw(), role)
            if pinned is not None and pinned != engine:
                print(
                    f"    fallback: pinned engine {pinned} paused (role={role})"
                )
        if role:
            paused_for_role = _required_engines_paused(role=role)
            if paused_for_role:
                print(
                    f"    waiting: required engine paused: "
                    f"{', '.join(paused_for_role)} (role={role})"
                )
        if client is None:
            continue
        try:
            issue = client.issue_get(
                req.issue, fields=["state", "labels", "body", "number"]
            )
        except Exception as exc:
            logger.warning(
                "queue status: allow_paths conflict check skipped issue=#%s: issue_get failed: %s",
                req.issue,
                exc,
            )
            continue
        candidate_repo, candidate_paths = _issue_target_meta(issue)
        conflict = _allow_paths_conflict(
            candidate_repo,
            candidate_paths,
            conflict_inputs,
            candidate_phase=req.phase,
            candidate_issue=req.issue,
        )
        if conflict is None:
            continue
        conflict_entry = _conflict_entry_for_issue(
            conflict, snap.in_flight, open_pr_occupancy
        )
        overlap = _conflict_overlap_path(candidate_paths, conflict_entry)
        print(
            _format_allow_paths_wait_line(req.issue, conflict, conflict_entry, overlap)
        )
    if client is not None:
        try:
            untracked = _find_untracked_running(client, snap)
            if untracked:
                nums = ", ".join(f"#{n}" for n in sorted(untracked))
                print(f"  warning: untracked running issues: {nums}")
        except Exception as exc:
            print(f"  warning: untracked check failed: {exc}", file=sys.stderr)
    return 0


def _doctor_unavailable(raise_errors: bool, message: str, hint: str) -> None:
    if raise_errors:
        raise IssuesmithError(message, code="FAILED", hint=hint)
    fail("FAILED", message, hint)


def _queue_doctor_collect(
    args: argparse.Namespace, *, raise_errors: bool = False
) -> tuple[int, dict[str, Any], bool]:
    """Collect doctor findings, an exit code and whether the check could run.

    With ``raise_errors`` an unavailable check raises :class:`IssuesmithError`
    instead of printing to stderr.
    """
    store = QueueStore()
    # Raw state may retain request_ids missing from the JSONL (snapshot filters them).
    state_path = store.state_path
    orphan_ids: list[str] = []
    if state_path.exists():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        if isinstance(raw, dict):
            with store.lock():
                requests = store._read_requests_unlocked()
            for rid in raw.get("active_order") or []:
                if isinstance(rid, str) and rid not in requests:
                    orphan_ids.append(rid)
    if orphan_ids:
        payload = {
            "ok": False,
            "orphan_active_order_ids": orphan_ids,
            "untracked_running_issues": [],
            "stale_in_flight_issues": [],
            "halted_chain_parents": [],
        }
        return 1, payload, True

    snap = store.snapshot()
    try:
        client = get_forge(repo=_setting("REPO"))
    except Exception as exc:
        _doctor_unavailable(
            raise_errors,
            f"forge client unavailable: {exc}",
            "set GITHUB_TOKEN (or GH_TOKEN), or set forge: local and "
            "forge_root in .ghdag/config.yml, then rerun 'issuesmith queue doctor'",
        )
        return 1, {
            "ok": False,
            "orphan_active_order_ids": [],
            "untracked_running_issues": [],
            "stale_in_flight_issues": [],
            "halted_chain_parents": [],
        }, False
    try:
        untracked = _find_untracked_running(client, snap)
    except Exception as exc:
        _doctor_unavailable(
            raise_errors,
            f"untracked check failed: {exc}",
            "check that the exec log and done directory in the issuesmith config "
            "are readable, then rerun 'issuesmith queue doctor'",
        )
        return 1, {
            "ok": False,
            "orphan_active_order_ids": [],
            "untracked_running_issues": [],
            "stale_in_flight_issues": [],
            "halted_chain_parents": [],
        }, False

    stale: set[int] = set()
    for entry in snap.in_flight:
        issue_num = entry.get("issue") if isinstance(entry, dict) else None
        if not isinstance(issue_num, int):
            continue
        try:
            issue = client.issue_get(issue_num, fields=["state", "state_reason", "labels"])
        except Exception as exc:
            logger.warning(
                "queue doctor: stale in_flight check skipped issue=#%s: issue_get failed: %s",
                issue_num,
                exc,
            )
            continue
        if _in_flight_finished_state(issue, snap, issue_num=issue_num) == "stale":
            stale.add(issue_num)

    halted = halted_chain_parents(snap)
    ok = not untracked and not stale and not halted
    payload = {
        "ok": ok,
        "orphan_active_order_ids": [],
        "untracked_running_issues": sorted(untracked),
        "stale_in_flight_issues": sorted(stale),
        "halted_chain_parents": halted,
    }
    return (0 if ok else 1), payload, True


def doctor_payload() -> dict[str, Any]:
    """Return the queue health findings ``queue doctor --json`` prints."""
    _code, payload, _ran = _queue_doctor_collect(argparse.Namespace(), raise_errors=True)
    return payload


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Report queue health; flags orphan active_order ids, untracked running Issues
    and stale in_flight entries of finished Issues. Never writes queue state."""
    code, payload, check_ran = _queue_doctor_collect(args)
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
        return code
    if not check_ran:
        return code
    orphan_ids = list(payload.get("orphan_active_order_ids") or [])
    if orphan_ids:
        print(f"orphan active_order ids: {', '.join(orphan_ids)}")
        return code
    untracked = list(payload.get("untracked_running_issues") or [])
    if untracked:
        nums = ", ".join(f"#{n}" for n in untracked)
        print(f"untracked running issues: {nums}")
    stale = list(payload.get("stale_in_flight_issues") or [])
    if stale:
        nums = ", ".join(f"#{n}" for n in stale)
        print(f"stale in_flight issues: {nums}")
        for n in stale:
            print(f"  run: issuesmith queue release --issue {n}")
    halted = list(payload.get("halted_chain_parents") or [])
    for item in halted:
        print(f"halted milestone chain: #{item['parent']} ({item['reason']})")
        print(f"  run: issuesmith milestone status {item['parent']}")
    if untracked or stale or halted:
        return code
    print("doctor ok: no untracked running issues or stale in_flight entries")
    return code


def unblock_payload(*, kind: str | None = None, scope: str | None = None) -> dict[str, Any]:
    """Remove matching queue blocks; return ``{"removed": n}``."""
    removed = QueueStore().remove_blocks(kind=kind, scope=scope)
    return {"removed": removed}


def _cmd_unblock(args: argparse.Namespace) -> int:
    payload = unblock_payload(
        kind=getattr(args, "kind", None), scope=getattr(args, "scope", None)
    )
    print(f"issuesmith-queue unblock: removed {payload['removed']} block(s)")
    return 0


def dequeue_payload(*, request_id: str, reason: str = "") -> dict[str, Any]:
    """Dequeue a request; return the result dict ``queue dequeue`` prints."""
    store = QueueStore()
    request_id = str(request_id)
    reason = str(reason) if reason else ""
    snap = store.snapshot()
    waiting_ids = {entry.request_id for entry in snap.waiting_deps}
    if request_id not in snap.active_order and request_id not in waiting_ids:
        raise IssuesmithError(
            f"request {request_id} is not queued",
            code="NOT_FOUND",
            hint="run 'issuesmith queue status' to list the queued request ids",
        )

    req = store.effective_request(snap, request_id)
    issue_num = req.issue if req is not None else None
    if req is not None:
        _record_wait_reason_ended(store, request_id, req.issue, now=_now_local())
    store.dequeue_by_operator(request_id, reason)

    if req is not None:
        try:
            client = get_forge(repo=_setting("REPO"))
        except Exception:
            client = None
        if client is not None and issue_num is not None:
            snap_after = store.snapshot()
            if not any(entry.issue == issue_num for entry in snap_after.waiting_deps):
                label = _waiting_deps_label()
                try:
                    client.issue_update(issue_num, labels_add=[], labels_remove=[label])
                except Exception as exc:
                    print(
                        f"warning: failed to remove waiting-deps label from #{issue_num}: {exc}",
                        file=sys.stderr,
                    )
        try:
            if client is None:
                client = get_forge(repo=_setting("REPO"))
            client.issue_get(req.issue, fields=["number", "state"])
        except GitHubApiError as exc:
            if exc.status_code == 404:
                print(
                    f"dequeue: skipped comment for #{req.issue} (404 not found)",
                    file=sys.stderr,
                )
            else:
                print(
                    f"warning: issue_get #{req.issue} failed during dequeue: {exc}",
                    file=sys.stderr,
                )
        except Exception as exc:
            print(
                f"warning: issue_get #{req.issue} failed during dequeue: {exc}",
                file=sys.stderr,
            )
        else:
            body = get_config().language.message(
                "queue.dequeued", request_id=request_id, reason=reason
            )
            try:
                client.issue_comment(req.issue, body)
            except Exception as exc:
                print(f"warning: failed to comment on #{req.issue}: {exc}", file=sys.stderr)

    return {"request_id": request_id, "outcome": "dequeued", "reason": reason}


def _cmd_dequeue(args: argparse.Namespace) -> int:
    try:
        payload = dequeue_payload(request_id=args.request_id, reason=args.reason)
    except IssuesmithError as exc:
        return fail(exc.code, exc.message, exc.hint)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def audit_payload() -> dict[str, Any]:
    """Audit the queue state; return ``{"ok", "purged", "errors"}``."""
    store = QueueStore()
    purged = store.purge_orphan_ids()

    snap = store.snapshot()
    with store.lock():
        raw_state = store._load_state_unlocked()
    raw_active = set(raw_state.get("active_order") or [])
    completed = set(snap.completed_request_ids)
    errors: list[str] = []
    if raw_active & completed:
        errors.append("active_order intersects completed_request_ids")
    # Same issue+phase uniqueness
    seen: dict[tuple[int, str], str] = {}
    for rid in snap.active_order:
        req = store.effective_request(snap, rid)
        if req is None:
            continue
        key = (req.issue, req.phase)
        if key in seen:
            errors.append(f"duplicate active {key}")
        seen[key] = rid
    if snap.last_triaged_revision > snap.revision:
        errors.append("last_triaged_revision > revision")

    return {"ok": not errors, "purged": purged, "errors": errors}


def _cmd_audit(args: argparse.Namespace) -> int:
    payload = audit_payload()
    purged = payload["purged"]
    errors = payload["errors"]
    if bool(getattr(args, "json", False)):
        print(json.dumps(payload, ensure_ascii=False))
        return 1 if errors else 0

    if purged:
        print(f"purged orphan active_order ids: {', '.join(purged)}")
    if errors:
        for e in errors:
            print(f"AUDIT FAIL: {e}")
        return 1
    print("AUDIT OK")
    return 0


def release_payload(*, issue: int) -> dict[str, Any]:
    """Release an in-flight entry; return ``{"issue", "role", "dispatched_at"}``."""
    from issuesmith.observe.dag_state import load_dag_states

    store = QueueStore()
    issue = int(issue)
    snap = store.snapshot()
    entry = next(
        (e for e in snap.in_flight if isinstance(e, dict) and e.get("issue") == issue),
        None,
    )
    if entry is None:
        raise IssuesmithError(
            f"no in_flight entry for issue #{issue}",
            code="NOT_FOUND",
            hint="run 'queue status' to list in_flight entries",
        )
    dag_states = load_dag_states(_setting("EXEC_PATH"), _setting("DONE_DIR"), _setting("DONE_DIR").parent / "running")
    state = dag_states.get(issue)
    if state is not None and state.status == "running":
        raise IssuesmithError(
            f"issue #{issue} DAG is currently running; cannot release in_flight",
            code="CONFLICT",
            hint="wait for the DAG to finish (or cancel it), then retry",
        )
    store.remove_in_flight(issue)
    return {
        "issue": issue,
        "role": entry.get("role", "unknown"),
        "dispatched_at": entry.get("dispatched_at", "unknown"),
    }


def _cmd_release(args: argparse.Namespace) -> int:
    try:
        payload = release_payload(issue=args.issue)
    except IssuesmithError as exc:
        return fail(exc.code, exc.message, exc.hint)
    if getattr(args, "json", False):
        print(json.dumps(payload))
    else:
        print(
            f"released in_flight #{payload['issue']} (role={payload['role']}, "
            f"dispatched_at={payload['dispatched_at']})"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = ContractParser(command="queue")
    sub = parser.add_subparsers(dest="command", required=True)

    p_enq = sub.add_parser("enqueue")
    p_enq.add_argument("--issue", type=int, required=True)
    p_enq.add_argument(
        "--phase",
        required=True,
        choices=[p.name for p in _configured_phases()],
    )
    p_enq.add_argument("--source", required=True)
    p_enq.add_argument("--actor-kind", required=True, choices=["human", "automation"])
    p_enq.add_argument("--priority", required=True, choices=["high", "normal", "low"])
    p_enq.add_argument("--requested-by", required=True)
    p_enq.add_argument("--force", action="store_true")
    p_enq.set_defaults(func=_cmd_enqueue)

    p_tick = sub.add_parser("tick")
    p_tick.add_argument("--seed", default=str(get_config().paths.seed))
    p_tick.set_defaults(func=_cmd_tick)

    p_status = sub.add_parser("status")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=_cmd_status)

    p_doctor = sub.add_parser(
        "doctor",
        help="Check for untracked or stale in-flight Issues (queue health)",
    )
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.set_defaults(func=_cmd_doctor)


    p_unblock = sub.add_parser("unblock")
    p_unblock.add_argument("--kind")
    p_unblock.add_argument("--scope")
    p_unblock.set_defaults(func=_cmd_unblock)
    p_deq = sub.add_parser("dequeue")
    p_deq.add_argument("--request-id", required=True)
    p_deq.add_argument("--reason", default="")
    p_deq.set_defaults(func=_cmd_dequeue)

    p_audit = sub.add_parser("audit")
    p_audit.add_argument("--json", action="store_true")
    p_audit.set_defaults(func=_cmd_audit)

    p_release = sub.add_parser(
        "release",
        help=(
            "Release an in-flight entry of any role when its DAG is not running "
            "(recovery only)"
        ),
    )
    p_release.add_argument("--issue", type=int, required=True)
    p_release.add_argument("--json", action="store_true")
    p_release.set_defaults(func=_cmd_release)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

def issue_target_meta(issue: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    """Public wrapper of ``_issue_target_meta`` for resume / dispatch callers."""
    return _issue_target_meta(issue)


def resolve_engine(phase: str) -> str:
    """Public wrapper of ``_resolve_engine``: engine currently assigned to ``phase``'s role."""
    return _resolve_engine(phase)


def phase_role_map() -> dict[str, str]:
    """Public wrapper of ``_phase_role_map``: configured phase name -> role."""
    return _phase_role_map()


def required_engines() -> dict[str, str]:
    """Public wrapper of ``_required_engines``: role -> currently selected engine."""
    return _required_engines()


__all__ = [
    "QueueBlock",
    "QueuePlan",
    "QueueStore",
    "apply_redispatch_labels",
    "audit_payload",
    "dequeue_payload",
    "doctor_payload",
    "enqueue_then_phase",
    "enqueue_payload",
    "handler_for_failed_step",
    "infer_redispatch_phase",
    "issue_target_meta",
    "main",
    "open_pr_issue_refs",
    "phase_deps_blocked",
    "phase_preconditions",
    "phase_role_map",
    "plan",
    "required_engines",
    "release_payload",
    "resolve_engine",
    "status_payload",
    "step_before",
    "sync_waiting_deps",
    "unblock_payload",
]
