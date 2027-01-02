"""issuesmith queue store — JSONL requests, state, and exclusive lock."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from ghdag.io import atomic_write_text, file_lock, read_jsonl

from issuesmith.config import ConfigError, get_config
from issuesmith.contract import PHASE_STATUSES
from issuesmith.errors import IssuesmithError

logger = logging.getLogger(__name__)

# The installed issuesmith package folder (this module sits directly in it).
_PACKAGE_DIR = Path(__file__).resolve().parent
_ANDON_ANSWER_LOCK_TIMEOUT_SEC = 30.0

Phase = str
ActorKind = Literal["human", "automation"]
Priority = Literal["high", "normal", "low"]

ACTOR_KINDS: tuple[str, ...] = ("human", "automation")
PRIORITIES: tuple[str, ...] = ("high", "normal", "low")
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}

RESUME_PAYLOAD_META_KEY = "resume_payload"
# request_meta mark for a request completed as ``dequeued`` by a person.
DEQUEUED_BY_KEY = "dequeued_by"
DEQUEUED_BY_OPERATOR = "operator"

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ResumePayload:
    from_step: str
    handler: str
    workflow: str
    force: bool
    mark_done: tuple[str, ...] = ()


def resume_payload_to_dict(payload: ResumePayload) -> dict[str, Any]:
    data: dict[str, Any] = {
        "from_step": payload.from_step,
        "handler": payload.handler,
        "workflow": payload.workflow,
        "force": payload.force,
    }
    if payload.mark_done:
        data["mark_done"] = list(payload.mark_done)
    return data


def merge_resume_payload_dict(
    existing: Mapping[str, Any] | None, payload: ResumePayload
) -> dict[str, Any]:
    base = dict(existing or {})
    prev_force = bool(base.get("force"))
    prior_mark = base.get("mark_done") or ()
    if isinstance(prior_mark, list):
        prior_mark = tuple(prior_mark)
    merged_mark = tuple(dict.fromkeys([*prior_mark, *payload.mark_done]))
    return resume_payload_to_dict(
        ResumePayload(
            from_step=payload.from_step,
            handler=payload.handler,
            workflow=payload.workflow,
            force=prev_force or payload.force,
            mark_done=merged_mark,
        )
    )


def parse_resume_payload(entry: Mapping[str, Any]) -> ResumePayload:
    raw = entry.get(RESUME_PAYLOAD_META_KEY)
    if not isinstance(raw, dict):
        raise QueueValidationError("resume_payload must be a mapping")
    from_step = raw.get("from_step")
    handler = raw.get("handler")
    workflow = raw.get("workflow")
    if not isinstance(from_step, str) or not from_step:
        raise QueueValidationError("resume_payload.from_step must be a non-empty string")
    if not isinstance(handler, str) or not handler:
        raise QueueValidationError("resume_payload.handler must be a non-empty string")
    if not isinstance(workflow, str) or not workflow:
        raise QueueValidationError("resume_payload.workflow must be a non-empty string")
    force = raw.get("force")
    if not isinstance(force, bool):
        raise QueueValidationError("resume_payload.force must be a boolean")
    mark_done_raw = raw.get("mark_done", [])
    if mark_done_raw is None:
        mark_done_raw = []
    if not isinstance(mark_done_raw, list):
        raise QueueValidationError("resume_payload.mark_done must be a list")
    mark_done: list[str] = []
    for item in mark_done_raw:
        if not isinstance(item, str) or not item:
            raise QueueValidationError("resume_payload.mark_done entries must be strings")
        mark_done.append(item)
    return ResumePayload(
        from_step=from_step,
        handler=handler,
        workflow=workflow,
        force=force,
        mark_done=tuple(mark_done),
    )


def request_has_resume_payload(meta: Mapping[str, Any]) -> bool:
    return RESUME_PAYLOAD_META_KEY in meta

_LAZY_SETTINGS: dict[str, Callable[[Any], Any]] = {
    "REPO_ROOT": lambda c: c.root,
    "DEFAULT_QUEUE_PATH": lambda c: c.paths.queue,
    "DEFAULT_STATE_PATH": lambda c: c.paths.queue_state,
    "DEFAULT_LOCK_PATH": lambda c: c.paths.queue_lock,
    "DEFAULT_SEED_PATH": lambda c: c.paths.seed,
    "PHASES": lambda c: tuple(p.name for p in c.phases),
}


def __getattr__(name: str) -> Any:
    try:
        resolver = _LAZY_SETTINGS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    return resolver(get_config())


def _setting(name: str) -> Any:
    return _LAZY_SETTINGS[name](get_config())


class QueueValidationError(IssuesmithError, ValueError):
    """Invalid queue request input (exit 2)."""

    code = "INVALID_VALUE"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message, hint=hint or f"fix the invalid queue value: {message}")


LEGACY_HALT_KEYS = ("halt", "halt_reason", "halt_scope", "halt_event")


class QueueStateLegacyError(ConfigError):
    """The queue state file still holds the old halt keys (exit 1)."""

    code = "CONFIG_ERROR"


class QueueStateBrokenError(ConfigError):
    """The queue state file exists but cannot be read as a JSON object (exit 1)."""

    code = "CONFIG_ERROR"


_REPO_BLOCK_SCOPE_RE = re.compile(r"^repo:[^/]+/[^/]+$")
_BLOCK_SCOPE_HINT = "use all, phase:<name>, or repo:owner/name"
_BLOCK_UNTIL_HINT = "use null or an ISO 8601 time with a timezone, e.g. 2030-01-01T00:00:00+00:00"


@dataclass(frozen=True)
class QueueBlock:
    scope: str
    kind: str
    reason: str
    until: str | None
    set_by: str

    def __post_init__(self) -> None:
        _check_block_scope_form(self.scope)
        _parse_block_until(self.until)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "kind": self.kind,
            "reason": self.reason,
            "until": self.until,
            "set_by": self.set_by,
        }


def _check_block_scope_form(scope: str) -> None:
    """Check the shape of a block scope without reading the config."""
    if isinstance(scope, str):
        if scope == "all":
            return
        if scope.startswith("phase:") and scope[len("phase:") :]:
            return
        if _REPO_BLOCK_SCOPE_RE.match(scope):
            return
    raise QueueValidationError(
        f"invalid block scope: {scope!r}; expected all, phase:<name>, or repo:owner/name",
        hint=_BLOCK_SCOPE_HINT,
    )


def _validate_block_scope(scope: str) -> None:
    if scope == "all":
        return
    if scope.startswith("phase:"):
        phase = scope[len("phase:") :]
        if phase in tuple(p.name for p in get_config().phases):
            return
        raise QueueValidationError(
            f"invalid block scope: {scope!r}",
            hint=_BLOCK_SCOPE_HINT,
        )
    if scope.startswith("repo:"):
        if _REPO_BLOCK_SCOPE_RE.match(scope):
            return
        raise QueueValidationError(
            f"invalid block scope: {scope!r}",
            hint=_BLOCK_SCOPE_HINT,
        )
    raise QueueValidationError(
        f"invalid block scope: {scope!r}",
        hint=_BLOCK_SCOPE_HINT,
    )


def _parse_block_until(value: str | None) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise QueueValidationError(
            f"invalid block until: {value!r}; expected null or an ISO 8601 time with a timezone",
            hint=_BLOCK_UNTIL_HINT,
        )
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise QueueValidationError(
            f"invalid block until: {value!r}; expected null or an ISO 8601 time with a timezone",
            hint=_BLOCK_UNTIL_HINT,
        ) from exc
    if dt.tzinfo is None:
        raise QueueValidationError(
            f"invalid block until: {value!r}; expected null or an ISO 8601 time with a timezone",
            hint=_BLOCK_UNTIL_HINT,
        )
    return dt


def _block_from_dict(data: dict[str, Any]) -> QueueBlock:
    scope = str(data.get("scope", ""))
    kind = str(data.get("kind", ""))
    reason = str(data.get("reason", ""))
    set_by = str(data.get("set_by", ""))
    until_raw = data.get("until")
    until = None if until_raw is None else str(until_raw)
    if not kind.strip():
        raise QueueValidationError("block kind must be non-empty")
    if not set_by.strip():
        raise QueueValidationError("block set_by must be non-empty")
    _validate_block_scope(scope)
    _parse_block_until(until)
    return QueueBlock(scope=scope, kind=kind, reason=reason, until=until, set_by=set_by)


MALFORMED_BLOCK_KIND = "malformed"


def _malformed_block(where: str, reason: str) -> QueueBlock:
    return QueueBlock(
        scope="all",
        kind=MALFORMED_BLOCK_KIND,
        reason=f"malformed queue block {where}: {reason}; fix or remove this entry in the queue state file",
        until=None,
        set_by="issuesmith",
    )


def _blocks_effective(raw_blocks: Any, *, now: datetime) -> tuple[QueueBlock, ...]:
    if raw_blocks is None:
        return ()
    if not isinstance(raw_blocks, list):
        return (_malformed_block("blocks", f"expected a list, got {type(raw_blocks).__name__}"),)
    effective: list[QueueBlock] = []
    for idx, item in enumerate(raw_blocks):
        where = f"blocks[{idx}]"
        if not isinstance(item, dict):
            effective.append(_malformed_block(where, f"expected an object, got {type(item).__name__}"))
            continue
        try:
            block = _block_from_dict(item)
        except QueueValidationError as exc:
            effective.append(_malformed_block(where, str(exc)))
            continue
        until_dt = _parse_block_until(block.until)
        if until_dt is not None and until_dt <= now:
            continue
        effective.append(block)
    return tuple(effective)


def _derive_halt_fields(blocks: tuple[QueueBlock, ...]) -> tuple[bool, str, str | None, str | None]:
    if not blocks:
        return False, "all", None, None
    all_scope = next((b for b in blocks if b.scope == "all"), None)
    primary = all_scope or blocks[0]
    return True, primary.scope, primary.reason or None, primary.kind or None


def _ensure_blocks_in_state(state: dict[str, Any]) -> list[Any]:
    raw = state.get("blocks")
    if raw is None:
        return []
    if isinstance(raw, list):
        return [dict(x) if isinstance(x, dict) else x for x in raw]
    return [raw]


@dataclass(frozen=True)
class QueueRequest:
    request_id: str
    issue: int
    phase: Phase
    source: str
    actor_kind: ActorKind
    priority: Priority
    requested_at: str
    requested_by: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "issue": self.issue,
            "phase": self.phase,
            "source": self.source,
            "actor_kind": self.actor_kind,
            "priority": self.priority,
            "requested_at": self.requested_at,
            "requested_by": list(self.requested_by),
        }


@dataclass
class EnqueueResult:
    request_id: str
    created: bool
    merged: bool = False
    message: str = ""
    waiting_deps: bool = False


@dataclass(frozen=True)
class WaitingDepsEntry:
    request_id: str
    issue: int
    phase: str
    priority: str
    source: str
    parked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "issue": self.issue,
            "phase": self.phase,
            "priority": self.priority,
            "source": self.source,
            "parked_at": self.parked_at,
        }


@dataclass(frozen=True)
class WaitingDepsTransition:
    park: tuple[WaitingDepsEntry, ...]
    restore: tuple[WaitingDepsEntry, ...]
    label_add: tuple[int, ...]
    label_remove: tuple[int, ...]


def _waiting_deps_entry_from_dict(data: Mapping[str, Any]) -> WaitingDepsEntry | None:
    rid = data.get("request_id")
    issue = data.get("issue")
    phase = data.get("phase")
    priority = data.get("priority")
    source = data.get("source")
    parked_at = data.get("parked_at")
    if (
        not isinstance(rid, str)
        or not isinstance(issue, int)
        or isinstance(issue, bool)
        or not isinstance(phase, str)
        or not isinstance(priority, str)
        or not isinstance(source, str)
        or not isinstance(parked_at, str)
    ):
        return None
    return WaitingDepsEntry(
        request_id=rid,
        issue=issue,
        phase=phase,
        priority=priority,
        source=source,
        parked_at=parked_at,
    )


def _waiting_deps_from_state(state: Mapping[str, Any]) -> tuple[WaitingDepsEntry, ...]:
    raw = state.get("waiting_deps") or []
    if not isinstance(raw, list):
        return ()
    out: list[WaitingDepsEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry = _waiting_deps_entry_from_dict(item)
        if entry is not None:
            out.append(entry)
    return tuple(out)


def waiting_deps_transition(
    snap: QueueSnapshot,
    blocked: Mapping[str, bool],
    *,
    now: datetime,
) -> WaitingDepsTransition:
    parked_at = now.astimezone(timezone.utc).isoformat()
    park: list[WaitingDepsEntry] = []
    for rid in snap.active_order:
        if blocked.get(rid) is not True:
            continue
        req = snap.requests.get(rid)
        if req is None:
            continue
        meta = snap.request_meta.get(rid) or {}
        priority = meta.get("priority")
        eff_priority = priority if priority in PRIORITIES else req.priority
        park.append(
            WaitingDepsEntry(
                request_id=rid,
                issue=req.issue,
                phase=req.phase,
                priority=eff_priority,
                source=req.source,
                parked_at=parked_at,
            )
        )

    restore: list[WaitingDepsEntry] = [
        entry for entry in snap.waiting_deps if blocked.get(entry.request_id) is False
    ]
    restore.sort(key=lambda e: (e.parked_at, e.request_id))

    before_issues = {entry.issue for entry in snap.waiting_deps}
    after_issues = (before_issues - {entry.issue for entry in restore}) | {
        entry.issue for entry in park
    }
    label_add = tuple(sorted(after_issues - before_issues))
    label_remove = tuple(sorted(before_issues - after_issues))
    return WaitingDepsTransition(
        park=tuple(park),
        restore=tuple(restore),
        label_add=label_add,
        label_remove=label_remove,
    )


def _issue_phases_from_state(state: Mapping[str, Any]) -> dict[int, dict[str, str]]:
    raw = state.get("issue_phases") or {}
    out: dict[int, dict[str, str]] = {}
    if not isinstance(raw, dict):
        return out
    for key, entry in raw.items():
        try:
            num = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        out[num] = {str(k): str(v) for k, v in entry.items()}
    return out


@dataclass
class QueueSnapshot:
    schema_version: int
    revision: int
    active_order: list[str]
    completed_request_ids: list[str]
    last_triaged_revision: int
    halt: bool
    halt_reason: str | None
    requests: dict[str, QueueRequest]
    in_flight: list[dict[str, Any]] = field(default_factory=list)
    request_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    milestone_chains: dict[str, dict[str, Any]] = field(default_factory=dict)
    halt_scope: str = "all"
    halt_event: str | None = None
    blocks: tuple[QueueBlock, ...] = ()
    observe_failure_watch_since: str | None = None
    observe_failure_seen: tuple[str, ...] = ()
    observe_reopened: tuple[str, ...] = ()
    observe_guard_commented: tuple[str, ...] = ()
    observe_unstarted_first_seen: tuple[tuple[str, str], ...] = ()
    waiting_deps: tuple[WaitingDepsEntry, ...] = ()
    issue_phases: Mapping[int, Mapping[str, str]] = field(default_factory=dict)

    @property
    def active_requests(self) -> list[QueueRequest]:
        return [self.requests[rid] for rid in self.active_order if rid in self.requests]

    def operator_dequeued(self, issue: int, phase: str) -> bool:
        """True when the latest request for issue+phase was dequeued by a person."""
        latest_id: str | None = None
        latest_at: datetime | None = None
        for rid, req in self.requests.items():
            if req.issue != issue or req.phase != phase:
                continue
            at = _parse_requested_at(req.requested_at)
            if latest_at is None or at >= latest_at:
                latest_id, latest_at = rid, at
        if latest_id is None or latest_id not in self.completed_request_ids:
            return False
        meta = self.request_meta.get(latest_id) or {}
        return (
            meta.get("outcome") == "dequeued"
            and meta.get(DEQUEUED_BY_KEY) == DEQUEUED_BY_OPERATOR
        )


def _parse_requested_at(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise QueueValidationError(f"invalid requested_at: {value!r}") from exc
    if dt.tzinfo is None:
        raise QueueValidationError("requested_at must include timezone")
    return dt


def validate_request_fields(
    *,
    issue: int,
    phase: str,
    source: str,
    actor_kind: str,
    priority: str,
    requested_at: str,
    requested_by: list[str] | tuple[str, ...],
    request_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    if extra:
        raise QueueValidationError(f"unknown fields: {sorted(extra)}")
    if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
        raise QueueValidationError(f"issue must be positive int, got {issue!r}")
    if phase not in tuple(p.name for p in get_config().phases):
        raise QueueValidationError(f"unknown phase: {phase!r}")
    if actor_kind not in ACTOR_KINDS:
        raise QueueValidationError(f"unknown actor_kind: {actor_kind!r}")
    if priority not in PRIORITIES:
        raise QueueValidationError(f"unknown priority: {priority!r}")
    if not isinstance(source, str) or not source.strip():
        raise QueueValidationError("source must be non-empty string")
    if not isinstance(requested_by, (list, tuple)) or not requested_by:
        raise QueueValidationError("requested_by must be non-empty list")
    if any(not isinstance(x, str) or not x.strip() for x in requested_by):
        raise QueueValidationError("requested_by entries must be non-empty strings")
    _parse_requested_at(requested_at)
    if request_id is not None:
        try:
            uuid.UUID(request_id)
        except ValueError as exc:
            raise QueueValidationError(f"invalid request_id: {request_id!r}") from exc


def _configured_phase_names() -> frozenset[str]:
    return frozenset(p.name for p in get_config().phases)


def _stale_phase_only_substitute(data: dict[str, Any]) -> dict[str, Any]:
    phases = sorted(_configured_phase_names())
    if not phases:
        raise QueueValidationError("no phases configured")
    patched = dict(data)
    patched["phase"] = phases[0]
    return patched


def is_stale_phase_only_data(data: dict[str, Any]) -> bool:
    """True when the only validation failure is an unconfigured phase name."""
    if not isinstance(data, dict):
        return False
    phase = data.get("phase")
    if not isinstance(phase, str) or not phase:
        return False
    if phase in _configured_phase_names():
        return False
    try:
        request_from_dict(_stale_phase_only_substitute(data))
        return True
    except QueueValidationError:
        return False


def request_from_dict(data: dict[str, Any]) -> QueueRequest:
    known = {
        "request_id",
        "issue",
        "phase",
        "source",
        "actor_kind",
        "priority",
        "requested_at",
        "requested_by",
    }
    extra = {k: v for k, v in data.items() if k not in known}
    validate_request_fields(
        issue=data.get("issue"),  # type: ignore[arg-type]
        phase=str(data.get("phase", "")),
        source=str(data.get("source", "")),
        actor_kind=str(data.get("actor_kind", "")),
        priority=str(data.get("priority", "")),
        requested_at=str(data.get("requested_at", "")),
        requested_by=data.get("requested_by") or [],
        request_id=str(data.get("request_id", "")) or None,
        extra=extra,
    )
    return QueueRequest(
        request_id=str(data["request_id"]),
        issue=int(data["issue"]),
        phase=data["phase"],
        source=str(data["source"]),
        actor_kind=data["actor_kind"],
        priority=data["priority"],
        requested_at=str(data["requested_at"]),
        requested_by=tuple(str(x) for x in data["requested_by"]),
    )


def default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "active_order": [],
        "completed_request_ids": [],
        "last_triaged_revision": 0,
        "blocks": [],
        "request_meta": {},
        "seeded_keys": [],
        "in_flight": [],
        "milestone_chains": {},
        "issue_phases": {},
        "observe_andons": [],
        "observe_open_andons": [],
        "observe_failure_watch_since": None,
        "observe_failure_seen": [],
        "observe_reopened": [],
        "observe_guard_commented": [],
        "observe_unstarted_first_seen": {},
        "waiting_deps": [],
    }


def in_flight_by_engine(
    in_flight: list[dict[str, Any]],
    role_engine_map: dict[str, str] | None = None,
) -> dict[str, int]:
    """Count in_flight entries per engine.

    When ``role_engine_map`` is provided and an entry has ``role``, count against
    the current engine for that role (so engine switches after dispatch are
    reflected). Otherwise use the stored ``engine`` field (legacy / no map).
    """
    counts: dict[str, int] = {}
    for entry in in_flight:
        role = entry.get("role")
        if role_engine_map is not None and isinstance(role, str) and role in role_engine_map:
            eng = str(role_engine_map[role])
        else:
            eng = str(entry.get("engine", ""))
        counts[eng] = counts.get(eng, 0) + 1
    return counts


def higher_priority(a: str, b: str) -> str:
    return a if PRIORITY_RANK.get(a, 99) <= PRIORITY_RANK.get(b, 99) else b


class QueueStore:
    def __init__(
        self,
        *,
        queue_path: Path | None = None,
        state_path: Path | None = None,
        lock_path: Path | None = None,
    ) -> None:
        self.queue_path = queue_path or _setting("DEFAULT_QUEUE_PATH")
        self.state_path = state_path or _setting("DEFAULT_STATE_PATH")
        self.lock_path = lock_path or _setting("DEFAULT_LOCK_PATH")
        self._default_paths: tuple[tuple[str, Path], ...] = tuple(
            (name, path)
            for name, given, path in (
                ("paths.queue", queue_path, self.queue_path),
                ("paths.queue_state", state_path, self.state_path),
                ("paths.queue_lock", lock_path, self.lock_path),
            )
            if given is None
        )
        # Separate from lock_path so dispatch_one can hold this while calling
        # snapshot()/complete() which acquire lock() on another FD.
        self.dispatch_lock_path = self.lock_path.with_name("dispatch.lock")

    def _refuse_package_paths(self) -> None:
        for name, path in self._default_paths:
            resolved = Path(path).resolve()
            if resolved == _PACKAGE_DIR or _PACKAGE_DIR in resolved.parents:
                raise ConfigError(
                    f"queue path {name} resolves inside the installed issuesmith package: {resolved}",
                    hint=(
                        "copy the bundled issuesmith.yaml into your project "
                        "and point ISSUESMITH_CONFIG at the copy"
                    ),
                )

    @contextmanager
    def lock(self) -> Iterator[None]:
        self._refuse_package_paths()
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock_path):
            yield

    @contextmanager
    def dispatch_lock(self) -> Iterator[None]:
        """Exclusive lock for the dispatch critical section (separate file from lock())."""
        self._refuse_package_paths()
        self.dispatch_lock_path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.dispatch_lock_path):
            yield

    @contextmanager
    def andon_answer_lock(self, issue: int) -> Iterator[None]:
        """Exclusive per-Issue lock serializing andon answers (separate file from lock())."""
        self._refuse_package_paths()
        path = self.lock_path.with_name(f"andon-answer-{issue}.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(path, timeout=_ANDON_ANSWER_LOCK_TIMEOUT_SEC):
            yield

    def _load_state_unlocked(self) -> dict[str, Any]:
        state = default_state()
        if not self.state_path.exists():
            return state
        def _broken(reason: str, exc: Exception | None = None) -> QueueStateBrokenError:
            err = QueueStateBrokenError(
                f"queue state file {self.state_path} {reason}",
                hint=(
                    f"repair {self.state_path} by hand or restore it from a backup; "
                    "delete it only to start with an empty queue state"
                ),
            )
            err.__cause__ = exc
            return err

        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except UnicodeDecodeError as exc:
            raise _broken(f"is not valid UTF-8: {exc}", exc) from exc
        except OSError as exc:
            raise _broken(f"cannot be read: {exc}", exc) from exc
        except json.JSONDecodeError as exc:
            raise _broken(f"is not valid JSON: {exc}", exc) from exc
        if not isinstance(payload, dict):
            raise _broken(f"top level is {type(payload).__name__}, expected an object")
        found = [k for k in LEGACY_HALT_KEYS if k in payload]
        if found:
            raise QueueStateLegacyError(
                f"queue state file {self.state_path} has legacy keys: "
                f"{', '.join(found)} (no longer read)",
                hint=(
                    f"remove the keys halt, halt_reason, halt_scope and halt_event from "
                    f"{self.state_path}; to keep the queue stopped, add an entry to "
                    '"blocks" (for example {"scope": "all", "kind": "manual", '
                    '"reason": "...", "until": null, "set_by": "<you>"})'
                ),
            )
        state.update(payload)
        state.setdefault("schema_version", SCHEMA_VERSION)
        state.setdefault("revision", 0)
        state.setdefault("active_order", [])
        state.setdefault("completed_request_ids", [])
        state.setdefault("last_triaged_revision", 0)
        state.setdefault("blocks", [])
        if state["blocks"] is None:
            state["blocks"] = []
        state.setdefault("request_meta", {})
        state.setdefault("seeded_keys", [])
        state.setdefault("in_flight", [])
        state.setdefault("milestone_chains", {})
        state.setdefault("issue_phases", {})
        state.setdefault("observe_open_andons", [])
        if state["observe_open_andons"] is None:
            state["observe_open_andons"] = []
        return state

    def _save_state_unlocked(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        to_save = dict(state)
        raw_blocks = state.get("blocks")
        if raw_blocks is not None and not isinstance(raw_blocks, list):
            to_save["blocks"] = raw_blocks
        else:
            to_save["blocks"] = _ensure_blocks_in_state(state)
        payload = json.dumps(to_save, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.state_path, payload)

    def _append_request_unlocked(self, request: QueueRequest) -> None:
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(request.to_dict(), ensure_ascii=False) + "\n"
        with open(self.queue_path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def _append_wait_reason_event_unlocked(
        self,
        *,
        request_id: str,
        issue: int,
        reason: str | None,
        observed_at: datetime,
    ) -> None:
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "event": "queue_wait_reason",
            "request_id": request_id,
            "issue": issue,
            "reason": reason,
            "observed_at": observed_at.isoformat(),
        }
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with open(self.queue_path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def record_wait_reasons(
        self,
        transitions: Mapping[str, tuple[int, str | None]],
        observed_at: datetime,
    ) -> None:
        if observed_at.tzinfo is None:
            raise QueueValidationError("observed_at must include timezone")
        with self.lock():
            state = self._load_state_unlocked()
            meta = dict(state.get("request_meta") or {})
            changed = False
            for request_id, (issue, reason) in transitions.items():
                if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
                    raise QueueValidationError(f"issue must be positive int, got {issue!r}")
                entry = dict(meta.get(request_id) or {})
                current = entry.get("wait_reason")
                if reason == current:
                    continue
                self._append_wait_reason_event_unlocked(
                    request_id=request_id,
                    issue=issue,
                    reason=reason,
                    observed_at=observed_at,
                )
                if reason is None:
                    entry.pop("wait_reason", None)
                    entry.pop("wait_reason_observed_at", None)
                else:
                    entry["wait_reason"] = reason
                    entry["wait_reason_observed_at"] = observed_at.isoformat()
                meta[request_id] = entry
                changed = True
            if changed:
                state["request_meta"] = meta
                self._save_state_unlocked(state)

    def _read_requests_unlocked(
        self, completed_request_ids: set[str] | None = None
    ) -> dict[str, QueueRequest]:
        completed = completed_request_ids if completed_request_ids is not None else set()
        configured_phases = frozenset(p.name for p in get_config().phases)
        requests: dict[str, QueueRequest] = {}
        records, _skipped = read_jsonl(self.queue_path)
        for data in records:
            if is_stale_phase_only_data(data):
                continue
            if data.get("event") == "queue_wait_reason":
                continue
            rid = data.get("request_id")
            phase = data.get("phase")
            if (
                isinstance(rid, str)
                and rid in completed
                and isinstance(phase, str)
                and phase not in configured_phases
            ):
                continue
            try:
                req = request_from_dict(data)
            except QueueValidationError as exc:
                logger.warning(
                    "skipping invalid queue record %s in %s: %s",
                    rid or "<no request_id>",
                    self.queue_path,
                    exc,
                )
                continue
            requests[req.request_id] = req
        return requests

    def snapshot(self) -> QueueSnapshot:
        with self.lock():
            return self._snapshot_unlocked()

    def _snapshot_unlocked(self) -> QueueSnapshot:
        state = self._load_state_unlocked()
        completed = set(state.get("completed_request_ids") or [])
        waiting_deps = _waiting_deps_from_state(state)
        waiting_ids = {entry.request_id for entry in waiting_deps}
        requests = self._read_requests_unlocked(completed)
        active_order = [
            rid for rid in (state.get("active_order") or []) if rid in requests and rid not in completed
        ]
        for rid, req in requests.items():
            if rid not in completed and rid not in active_order and rid not in waiting_ids:
                active_order.append(rid)
        now = datetime.now(timezone.utc)
        blocks = _blocks_effective(state.get("blocks"), now=now)
        halt, halt_scope, halt_reason, halt_event = _derive_halt_fields(blocks)
        return QueueSnapshot(
            schema_version=int(state.get("schema_version", SCHEMA_VERSION)),
            revision=int(state.get("revision", 0)),
            active_order=list(active_order),
            completed_request_ids=list(state.get("completed_request_ids") or []),
            last_triaged_revision=int(state.get("last_triaged_revision", 0)),
            halt=halt,
            halt_reason=halt_reason,
            requests=requests,
            in_flight=list(state.get("in_flight") or []),
            request_meta=dict(state.get("request_meta") or {}),
            milestone_chains=dict(state.get("milestone_chains") or {}),
            halt_scope=halt_scope,
            halt_event=halt_event,
            blocks=blocks,
            observe_failure_watch_since=state.get("observe_failure_watch_since"),
            observe_failure_seen=tuple(state.get("observe_failure_seen") or []),
            observe_reopened=tuple(state.get("observe_reopened") or []),
            observe_guard_commented=tuple(state.get("observe_guard_commented") or []),
            observe_unstarted_first_seen=tuple(
                (str(k), str(v))
                for k, v in (state.get("observe_unstarted_first_seen") or {}).items()
            ),
            waiting_deps=waiting_deps,
            issue_phases=_issue_phases_from_state(state),
        )

    def apply_waiting_deps(self, transition: WaitingDepsTransition) -> WaitingDepsTransition:
        with self.lock():
            state = self._load_state_unlocked()
            before_waiting = _waiting_deps_from_state(state)
            before_issues = {entry.issue for entry in before_waiting}
            waiting_by_id = {entry.request_id: entry for entry in before_waiting}
            active_order = list(state.get("active_order") or [])

            applied_park: list[WaitingDepsEntry] = []
            for entry in transition.park:
                rid = entry.request_id
                if rid not in active_order:
                    continue
                while rid in active_order:
                    active_order.remove(rid)
                waiting_by_id[rid] = entry
                applied_park.append(entry)

            applied_restore: list[WaitingDepsEntry] = []
            for entry in transition.restore:
                rid = entry.request_id
                if rid not in waiting_by_id:
                    continue
                del waiting_by_id[rid]
                if rid not in active_order:
                    active_order.append(rid)
                applied_restore.append(entry)

            if not applied_park and not applied_restore:
                return WaitingDepsTransition((), (), (), ())

            after_issues = {entry.issue for entry in waiting_by_id.values()}
            label_add = tuple(sorted(after_issues - before_issues))
            label_remove = tuple(sorted(before_issues - after_issues))

            state["active_order"] = active_order
            state["waiting_deps"] = [
                waiting_by_id[rid].to_dict()
                for rid in sorted(
                    waiting_by_id,
                    key=lambda rid: (waiting_by_id[rid].parked_at, rid),
                )
            ]
            state["revision"] = int(state.get("revision", 0)) + 1
            self._save_state_unlocked(state)
            return WaitingDepsTransition(
                park=tuple(applied_park),
                restore=tuple(applied_restore),
                label_add=label_add,
                label_remove=label_remove,
            )

    def _merge_waiting_enqueue(
        self,
        state: dict[str, Any],
        snap: QueueSnapshot,
        *,
        issue: int,
        phase: str,
        requested_by: list[str],
        priority: str,
        force: bool,
        resume_payload: ResumePayload | None,
        seed_key: str | None,
    ) -> EnqueueResult | None:
        for entry in snap.waiting_deps:
            if entry.issue != issue or entry.phase != phase:
                continue
            rid = entry.request_id
            req = snap.requests.get(rid)
            if req is None:
                continue
            meta = dict(state.get("request_meta") or {})
            entry_meta = dict(meta.get(rid) or {})
            by = list(dict.fromkeys([*req.requested_by, *requested_by]))
            if isinstance(entry_meta.get("requested_by"), list):
                by = list(dict.fromkeys([*entry_meta["requested_by"], *by]))
            merge_priority = priority
            if resume_payload is not None:
                merge_priority = "high"
            new_priority = higher_priority(
                str(entry_meta.get("priority") or entry.priority or req.priority),
                merge_priority,
            )
            entry_meta["requested_by"] = by
            entry_meta["priority"] = new_priority
            if force:
                entry_meta["force"] = True
            if resume_payload is not None:
                prior_raw = entry_meta.get(RESUME_PAYLOAD_META_KEY)
                prior = prior_raw if isinstance(prior_raw, dict) else None
                entry_meta[RESUME_PAYLOAD_META_KEY] = merge_resume_payload_dict(
                    prior, resume_payload
                )
            meta[rid] = entry_meta
            state["request_meta"] = meta
            state["revision"] = int(state.get("revision", 0)) + 1
            if seed_key:
                seeded = list(state.get("seeded_keys") or [])
                if seed_key not in seeded:
                    seeded.append(seed_key)
                    state["seeded_keys"] = seeded
            self._save_state_unlocked(state)
            return EnqueueResult(
                request_id=rid,
                created=False,
                merged=True,
                message="merged into waiting-deps request",
                waiting_deps=True,
            )
        return None

    def enqueue(
        self,
        *,
        issue: int,
        phase: str,
        source: str,
        actor_kind: str,
        priority: str,
        requested_by: list[str],
        requested_at: str | None = None,
        request_id: str | None = None,
        force: bool = False,
        seed_key: str | None = None,
        resume_payload: ResumePayload | None = None,
    ) -> EnqueueResult:
        at = requested_at or datetime.now().astimezone().isoformat()
        validate_request_fields(
            issue=issue,
            phase=phase,
            source=source,
            actor_kind=actor_kind,
            priority=priority,
            requested_at=at,
            requested_by=requested_by,
        )
        with self.lock():
            state = self._load_state_unlocked()
            if seed_key:
                seeded = list(state.get("seeded_keys") or [])
                if seed_key in seeded:
                    snap = self._snapshot_unlocked()
                    for rid in snap.active_order:
                        req = snap.requests[rid]
                        if req.issue == issue and req.phase == phase:
                            return EnqueueResult(
                                request_id=rid,
                                created=False,
                                merged=False,
                                message="seed already present",
                            )
                    return EnqueueResult(
                        request_id="",
                        created=False,
                        merged=False,
                        message="seed already recorded",
                    )

            snap = self._snapshot_unlocked()
            merged_waiting = self._merge_waiting_enqueue(
                state,
                snap,
                issue=issue,
                phase=phase,
                requested_by=requested_by,
                priority=priority,
                force=force,
                resume_payload=resume_payload,
                seed_key=seed_key,
            )
            if merged_waiting is not None:
                return merged_waiting
            for rid in snap.active_order:
                existing = snap.requests[rid]
                if existing.issue == issue and existing.phase == phase:
                    meta = dict(state.get("request_meta") or {})
                    entry = dict(meta.get(rid) or {})
                    by = list(dict.fromkeys([*existing.requested_by, *requested_by]))
                    # Also merge previous meta requested_by if present
                    if isinstance(entry.get("requested_by"), list):
                        by = list(dict.fromkeys([*entry["requested_by"], *by]))
                    merge_priority = priority
                    if resume_payload is not None:
                        merge_priority = "high"
                    new_priority = higher_priority(
                        str(entry.get("priority") or existing.priority), merge_priority
                    )
                    entry["requested_by"] = by
                    entry["priority"] = new_priority
                    if force:
                        entry["force"] = True
                    if resume_payload is not None:
                        prior_raw = entry.get(RESUME_PAYLOAD_META_KEY)
                        prior = prior_raw if isinstance(prior_raw, dict) else None
                        entry[RESUME_PAYLOAD_META_KEY] = merge_resume_payload_dict(
                            prior, resume_payload
                        )
                    meta[rid] = entry
                    state["request_meta"] = meta
                    state["revision"] = int(state.get("revision", 0)) + 1
                    if seed_key:
                        seeded = list(state.get("seeded_keys") or [])
                        if seed_key not in seeded:
                            seeded.append(seed_key)
                            state["seeded_keys"] = seeded
                    self._save_state_unlocked(state)
                    return EnqueueResult(
                        request_id=rid,
                        created=False,
                        merged=True,
                        message="merged into existing request",
                    )

            rid = request_id or str(uuid.uuid4())
            req = QueueRequest(
                request_id=rid,
                issue=issue,
                phase=phase,
                source=source,
                actor_kind=actor_kind,  # type: ignore[arg-type]
                priority=priority,  # type: ignore[arg-type]
                requested_at=at,
                requested_by=tuple(requested_by),
            )
            self._append_request_unlocked(req)
            order = list(state.get("active_order") or [])
            order.append(rid)
            state["active_order"] = order
            state["revision"] = int(state.get("revision", 0)) + 1
            meta = dict(state.get("request_meta") or {})
            new_entry: dict[str, Any] = {}
            if force:
                new_entry["force"] = True
            if resume_payload is not None:
                new_entry[RESUME_PAYLOAD_META_KEY] = resume_payload_to_dict(resume_payload)
            if new_entry:
                meta[rid] = new_entry
                state["request_meta"] = meta
            if seed_key:
                seeded = list(state.get("seeded_keys") or [])
                if seed_key not in seeded:
                    seeded.append(seed_key)
                    state["seeded_keys"] = seeded
            self._save_state_unlocked(state)
            return EnqueueResult(request_id=rid, created=True, merged=False, message="enqueued")

    def effective_request(self, snap: QueueSnapshot, request_id: str) -> QueueRequest | None:
        req = snap.requests.get(request_id)
        if req is None:
            return None
        meta = snap.request_meta.get(request_id) or {}
        by = meta.get("requested_by")
        priority = meta.get("priority")
        return QueueRequest(
            request_id=req.request_id,
            issue=req.issue,
            phase=req.phase,
            source=req.source,
            actor_kind=req.actor_kind,
            priority=priority if priority in PRIORITIES else req.priority,
            requested_at=req.requested_at,
            requested_by=tuple(by) if isinstance(by, list) else req.requested_by,
        )

    def is_force(self, snap: QueueSnapshot, request_id: str) -> bool:
        meta = snap.request_meta.get(request_id) or {}
        return bool(meta.get("force"))

    def dequeue_by_operator(self, request_id: str, reason: str) -> None:
        """Complete *request_id* as dequeued by a person (the chain keeps it out)."""
        self.complete(
            request_id,
            "dequeued",
            extra_meta={"reason": reason, DEQUEUED_BY_KEY: DEQUEUED_BY_OPERATOR},
        )

    def complete(self, request_id: str, outcome: str, *, extra_meta: dict[str, Any] | None = None) -> None:
        with self.lock():
            state = self._load_state_unlocked()
            completed = list(state.get("completed_request_ids") or [])
            if request_id not in completed:
                completed.append(request_id)
            state["completed_request_ids"] = completed
            order = [rid for rid in (state.get("active_order") or []) if rid != request_id]
            state["active_order"] = order
            waiting = list(state.get("waiting_deps") or [])
            state["waiting_deps"] = [
                item
                for item in waiting
                if not (
                    isinstance(item, dict) and str(item.get("request_id")) == request_id
                )
            ]
            meta = dict(state.get("request_meta") or {})
            entry = dict(meta.get(request_id) or {})
            entry["outcome"] = outcome
            if extra_meta:
                entry.update(extra_meta)
            meta[request_id] = entry
            state["request_meta"] = meta
            state["revision"] = int(state.get("revision", 0)) + 1
            self._save_state_unlocked(state)

    def replace_order(self, expected_revision: int, request_ids: list[str]) -> bool:
        with self.lock():
            state = self._load_state_unlocked()
            if int(state.get("revision", 0)) != expected_revision:
                return False
            completed = set(state.get("completed_request_ids") or [])
            active = [rid for rid in request_ids if rid not in completed]
            current = {rid for rid in (state.get("active_order") or []) if rid not in completed}
            if set(active) != current:
                missing = current - set(active)
                if missing:
                    return False
            known = current | set(self._read_requests_unlocked(completed))
            if set(active) - known:
                return False
            state["active_order"] = active
            state["revision"] = expected_revision + 1
            # Triage produced this new revision; do not re-triage until another mutation.
            state["last_triaged_revision"] = state["revision"]
            self._save_state_unlocked(state)
            return True

    def add_block(self, block: QueueBlock) -> bool:
        _validate_block_scope(block.scope)
        _parse_block_until(block.until)
        with self.lock():
            state = self._load_state_unlocked()
            blocks = _ensure_blocks_in_state(state)
            new_dict = block.to_dict()
            replaced = False
            for idx, existing in enumerate(blocks):
                if not isinstance(existing, dict):
                    continue
                if existing.get("scope") == block.scope and existing.get("kind") == block.kind:
                    if existing != new_dict:
                        blocks[idx] = new_dict
                        replaced = True
                    state["blocks"] = blocks
                    if replaced:
                        self._save_state_unlocked(state)
                    return replaced
            blocks.append(new_dict)
            state["blocks"] = blocks
            self._save_state_unlocked(state)
            return True

    def remove_blocks(
        self,
        *,
        kind: str | None = None,
        scope: str | None = None,
    ) -> int:
        with self.lock():
            state = self._load_state_unlocked()
            blocks = _ensure_blocks_in_state(state)
            kept: list[Any] = []
            removed = 0
            for item in blocks:
                if not isinstance(item, dict):
                    kept.append(item)
                    continue
                item_kind = str(item.get("kind", ""))
                item_scope = str(item.get("scope", ""))
                if kind is not None and item_kind != kind:
                    kept.append(item)
                    continue
                if scope is not None and item_scope != scope:
                    kept.append(item)
                    continue
                removed += 1
            if removed:
                state["blocks"] = kept
                self._save_state_unlocked(state)
            return removed

    def add_in_flight(
        self,
        issue: int,
        engine: str,
        *,
        role: str | None = None,
        allow_paths: tuple[str, ...] = (),
        target_repo: str | None = None,
        phase: str | None = None,
    ) -> None:
        with self.lock():
            state = self._load_state_unlocked()
            in_flight = [
                entry
                for entry in (state.get("in_flight") or [])
                if entry.get("issue") != issue
            ]
            entry: dict[str, Any] = {
                "issue": issue,
                "engine": engine,
                "dispatched_at": datetime.now().astimezone().isoformat(),
            }
            if role is not None:
                entry["role"] = role
            if phase is not None:
                entry["phase"] = phase
            if allow_paths:
                entry["allow_paths"] = list(allow_paths)
            if target_repo is not None:
                entry["target_repo"] = target_repo
            in_flight.append(entry)
            state["in_flight"] = in_flight
            self._save_state_unlocked(state)

    def remove_in_flight(self, issue: int) -> None:
        with self.lock():
            state = self._load_state_unlocked()
            state["in_flight"] = [
                entry
                for entry in (state.get("in_flight") or [])
                if entry.get("issue") != issue
            ]
            self._save_state_unlocked(state)

    def drop_stopped_issue(self, issue: int, reason: str) -> list[str]:
        """Drop in_flight and dequeue all pending requests for ``issue``.

        Records ``outcome=dequeued`` and ``reason`` in request_meta. Returns dequeued
        request ids; does not write state when nothing was removed.
        """
        if reason.startswith("stopped: andon observe:"):
            return []
        with self.lock():
            state = self._load_state_unlocked()
            completed_ids = set(state.get("completed_request_ids") or [])
            requests = self._read_requests_unlocked(completed_ids)
            dequeued: list[str] = []
            changed = False

            in_flight = list(state.get("in_flight") or [])
            new_in_flight = [e for e in in_flight if e.get("issue") != issue]
            if len(new_in_flight) != len(in_flight):
                state["in_flight"] = new_in_flight
                changed = True

            meta = dict(state.get("request_meta") or {})
            completed = list(state.get("completed_request_ids") or [])
            active = list(state.get("active_order") or [])
            new_active: list[str] = []
            for rid in active:
                req = requests.get(rid)
                if req is not None and req.issue == issue:
                    entry = dict(meta.get(rid) or {})
                    entry["outcome"] = "dequeued"
                    entry["reason"] = reason
                    meta[rid] = entry
                    if rid not in completed:
                        completed.append(rid)
                    dequeued.append(rid)
                    changed = True
                    continue
                new_active.append(rid)
            if new_active != active:
                state["active_order"] = new_active
                state["request_meta"] = meta
                state["completed_request_ids"] = completed

            if not changed:
                return []
            state["revision"] = int(state.get("revision", 0)) + 1
            self._save_state_unlocked(state)
            logger.info(
                "dropped stopped issue #%s (%s): dequeued %s", issue, reason, dequeued
            )
            return dequeued

    def sync_observe_andons(self, active_ids: set[str]) -> tuple[set[str], set[str]]:
        """Remember which observe andons are currently raised; return (new_ids, resolved_ids).

        new_ids: ids new in this call (active_ids - known)
        resolved_ids: ids that were known but are no longer active (known - active_ids)
        Ids missing from ``active_ids`` are forgotten so a recurring condition is raised again.
        """
        with self.lock():
            state = self._load_state_unlocked()
            known = set(state.get("observe_andons") or [])
            new_ids = set(active_ids) - known
            resolved_ids = known - set(active_ids)
            state["observe_andons"] = sorted(active_ids)
            self._save_state_unlocked(state)
            return new_ids, resolved_ids

    def set_observe_open_andons(self, entries: list[dict[str, str]], *, now: str) -> None:
        """Replace the open andons that belong to no Issue (sorted by id).

        An id stored before keeps its ``raised_at``; a new id gets ``now``. ``summary`` and
        ``evidence`` take the latest value. Saves only when the list changes.
        """
        with self.lock():
            state = self._load_state_unlocked()
            old = state.get("observe_open_andons")
            old_list = old if isinstance(old, list) else []
            raised = {
                str(e["id"]): e.get("raised_at")
                for e in old_list
                if isinstance(e, dict) and isinstance(e.get("id"), str)
            }
            new_list = []
            for entry in sorted(entries, key=lambda e: e["id"]):
                item = dict(entry)
                item["raised_at"] = raised.get(item["id"]) or now
                new_list.append(item)
            if new_list == old_list:
                return
            state["observe_open_andons"] = new_list
            self._save_state_unlocked(state)

    def observe_open_andons(self) -> list[dict[str, str]]:
        """Return a copy of the stored open andons that belong to no Issue."""
        with self.lock():
            state = self._load_state_unlocked()
        raw = state.get("observe_open_andons")
        if not isinstance(raw, list):
            return []
        return [
            dict(e) for e in raw if isinstance(e, dict) and isinstance(e.get("id"), str)
        ]

    def retain_observe_andons(self, ids: set[str]) -> None:
        """Keep ``ids`` known so they are reported as resolved again on the next sync."""
        if not ids:
            return
        with self.lock():
            state = self._load_state_unlocked()
            known = set(state.get("observe_andons") or [])
            state["observe_andons"] = sorted(known | set(ids))
            self._save_state_unlocked(state)

    def forget_observe_andons(self, ids: set[str]) -> None:
        """Forget ``ids`` so the next sync sees them as new and raises them again."""
        if not ids:
            return
        with self.lock():
            state = self._load_state_unlocked()
            known = set(state.get("observe_andons") or [])
            state["observe_andons"] = sorted(known - set(ids))
            self._save_state_unlocked(state)

    def sync_open_andon_issues(
        self, numbers: set[int], *, commit: bool = True
    ) -> dict[int, str] | None:
        """Remember open andon Issues; return dropped issues and closed-through times."""
        with self.lock():
            state = self._load_state_unlocked()
            if "open_andon_issues" not in state:
                if commit:
                    state["open_andon_issues"] = sorted(numbers)
                    self._save_state_unlocked(state)
                return None
            previous = set(state.get("open_andon_issues") or [])
            dropped = previous - numbers
            through = state.get("andon_closed_through") or {}
            if commit:
                state["open_andon_issues"] = sorted(numbers)
                self._save_state_unlocked(state)
            if not dropped:
                return {}
            return {
                issue: str(through.get(str(issue), "")) for issue in sorted(dropped)
            }

    def mark_andon_closed(self, issue: int, through: str) -> None:
        """Remember the newest raised_at already written as andon_closed for ``issue``."""
        with self.lock():
            state = self._load_state_unlocked()
            closed_through = dict(state.get("andon_closed_through") or {})
            closed_through[str(issue)] = through
            state["andon_closed_through"] = closed_through
            self._save_state_unlocked(state)

    def merge_observe_ledger(
        self,
        *,
        watch_since: str | None = None,
        seen_add: tuple[str, ...] = (),
        seen_remove: tuple[str, ...] = (),
        reopened_add: tuple[str, ...] = (),
        unstarted_set: tuple[tuple[str, str], ...] = (),
        unstarted_remove: tuple[str, ...] = (),
        guard_commented_add: tuple[str, ...] = (),
    ) -> None:
        """Atomically merge observe failure / unstarted ledger fields."""
        if (
            watch_since is None
            and not seen_add
            and not seen_remove
            and not reopened_add
            and not unstarted_set
            and not unstarted_remove
            and not guard_commented_add
        ):
            return
        with self.lock():
            state = self._load_state_unlocked()
            if watch_since is not None:
                state["observe_failure_watch_since"] = watch_since
            if seen_add or seen_remove:
                known = list(state.get("observe_failure_seen") or [])
                known_set = set(known)
                known_set -= set(seen_remove)
                known_set |= set(seen_add)
                state["observe_failure_seen"] = sorted(known_set)
            if reopened_add:
                reopened_known = set(state.get("observe_reopened") or [])
                reopened_known |= set(reopened_add)
                state["observe_reopened"] = sorted(reopened_known)
            if guard_commented_add or unstarted_remove:
                guard = set(state.get("observe_guard_commented") or [])
                guard |= set(guard_commented_add)
                guard -= {str(u) for u in unstarted_remove}
                state["observe_guard_commented"] = sorted(guard)
            if unstarted_set or unstarted_remove:
                raw = dict(state.get("observe_unstarted_first_seen") or {})
                for task_uuid, ts in unstarted_set:
                    raw[str(task_uuid)] = str(ts)
                for task_uuid in unstarted_remove:
                    raw.pop(str(task_uuid), None)
                state["observe_unstarted_first_seen"] = raw
            self._save_state_unlocked(state)

    def mark_triaged(self, revision: int) -> None:
        with self.lock():
            state = self._load_state_unlocked()
            state["last_triaged_revision"] = revision
            self._save_state_unlocked(state)

    def purge_orphan_ids(self) -> list[str]:
        """Remove active_order ids that are absent from the queue JSONL.

        Returns the list of removed request ids (empty when nothing to purge).
        """
        with self.lock():
            state = self._load_state_unlocked()
            completed = set(state.get("completed_request_ids") or [])
            requests = self._read_requests_unlocked(completed)
            active = list(state.get("active_order") or [])
            orphans = [rid for rid in active if rid not in requests]
            if not orphans:
                return []
            state["active_order"] = [rid for rid in active if rid in requests]
            self._save_state_unlocked(state)
            return orphans

    def update_meta(self, request_id: str, patch: dict[str, Any]) -> None:
        with self.lock():
            state = self._load_state_unlocked()
            meta = dict(state.get("request_meta") or {})
            entry = dict(meta.get(request_id) or {})
            entry.update(patch)
            meta[request_id] = entry
            state["request_meta"] = meta
            self._save_state_unlocked(state)

    def issue_phases(self, issue: int) -> dict[str, str] | None:
        """Return stored phase progress for ``issue``, or ``None`` if never recorded."""
        with self.lock():
            state = self._load_state_unlocked()
            phases = _issue_phases_from_state(state)
            return phases.get(issue)

    def set_issue_phases(self, issue: int, phases: Mapping[str, str]) -> None:
        """Replace phase progress for ``issue`` and bump ``revision``."""
        for status in phases.values():
            if status not in PHASE_STATUSES:
                raise QueueValidationError(
                    f"phase status must be one of {PHASE_STATUSES}, got {status!r}"
                )
        with self.lock():
            state = self._load_state_unlocked()
            all_phases = dict(state.get("issue_phases") or {})
            all_phases[str(issue)] = {str(k): str(v) for k, v in phases.items()}
            state["issue_phases"] = all_phases
            state["revision"] = int(state.get("revision", 0)) + 1
            self._save_state_unlocked(state)

    def get_milestone_chain(self, parent: int) -> dict[str, Any]:
        with self.lock():
            state = self._load_state_unlocked()
            chains = state.get("milestone_chains") or {}
            entry = chains.get(str(parent)) or chains.get(parent)
            return dict(entry) if isinstance(entry, dict) else {}

    def update_milestone_chain(self, parent: int, patch: dict[str, Any]) -> None:
        with self.lock():
            state = self._load_state_unlocked()
            chains = dict(state.get("milestone_chains") or {})
            key = str(parent)
            entry = dict(chains.get(key) or {})
            entry.update(patch)
            chains[key] = entry
            state["milestone_chains"] = chains
            self._save_state_unlocked(state)

    def resume_milestone_chain(self, parent: int) -> bool:
        with self.lock():
            state = self._load_state_unlocked()
            chains = dict(state.get("milestone_chains") or {})
            key = str(parent)
            entry = chains.get(key)
            if not isinstance(entry, dict) or entry.get("stage") != "halted":
                return False
            entry = dict(entry)
            entry.pop("halted_reason", None)
            entry["stage"] = entry.pop("stage_before_halt", None) or "active"
            chains[key] = entry
            state["milestone_chains"] = chains
            self._save_state_unlocked(state)
            return True

    def prune_unknown_phase_requests(
        self, *, dry_run: bool = False
    ) -> list[tuple[str, str]]:
        """Archive otherwise-valid queue lines whose phase is no longer configured."""
        archive_path = self.queue_path.with_name(f"{self.queue_path.stem}.pruned.jsonl")
        with self.lock():
            if not self.queue_path.exists():
                return []
            state = self._load_state_unlocked()
            active_order = set(state.get("active_order") or [])
            waiting_order = {
                entry.request_id for entry in _waiting_deps_from_state(state)
            }
            in_flight_issues = {
                entry.get("issue")
                for entry in (state.get("in_flight") or [])
                if isinstance(entry, dict) and isinstance(entry.get("issue"), int)
            }
            raw_lines = self.queue_path.read_text(encoding="utf-8").splitlines(keepends=True)
            kept: list[str] = []
            archive_lines: list[str] = []
            pruned: list[tuple[str, str]] = []
            for raw in raw_lines:
                stripped = raw.strip()
                if not stripped:
                    kept.append(raw)
                    continue
                try:
                    # unreadable lines must be written back unchanged, which read_jsonl cannot do
                    data = json.loads(stripped)
                except json.JSONDecodeError:
                    kept.append(raw)
                    continue
                if not isinstance(data, dict) or not is_stale_phase_only_data(data):
                    kept.append(raw)
                    continue
                rid = data.get("request_id")
                phase = data.get("phase")
                issue = data.get("issue")
                if not isinstance(rid, str) or not isinstance(phase, str):
                    kept.append(raw)
                    continue
                protected: str | None = None
                if rid in active_order:
                    protected = "active_order"
                elif rid in waiting_order:
                    protected = "waiting_deps"
                elif isinstance(issue, int) and issue in in_flight_issues:
                    protected = f"in_flight issue #{issue}"
                if protected:
                    print(
                        "warning: not pruning stale phase queue request "
                        f"{rid}: protected by {protected}",
                        file=sys.stderr,
                        flush=True,
                    )
                    kept.append(raw)
                    continue
                archive_lines.append(raw if raw.endswith("\n") else raw + "\n")
                pruned.append((rid, phase))
            if dry_run or not pruned:
                return pruned
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            with open(archive_path, "a", encoding="utf-8") as archive_fh:
                for line in archive_lines:
                    archive_fh.write(line)
                archive_fh.flush()
                os.fsync(archive_fh.fileno())
            atomic_write_text(self.queue_path, "".join(kept))
            return pruned

    def prune_milestone_chains(self, *, dry_run: bool = False) -> list[int]:
        """Remove milestone chains whose parent was already closed.

        Returns parent Issue numbers with ``closed_parent: true``, sorted
        ascending. When ``dry_run`` is True, or when there are no targets,
        state is left unchanged.
        """
        with self.lock():
            state = self._load_state_unlocked()
            chains = dict(state.get("milestone_chains") or {})
            to_prune: list[int] = []
            for key, entry in chains.items():
                if not isinstance(entry, dict) or not entry.get("closed_parent"):
                    continue
                try:
                    to_prune.append(int(key))
                except (TypeError, ValueError):
                    continue
            to_prune.sort()
            if dry_run or not to_prune:
                return to_prune
            for parent in to_prune:
                chains.pop(str(parent), None)
            state["milestone_chains"] = chains
            self._save_state_unlocked(state)
            return to_prune
