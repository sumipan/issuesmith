"""Canonical contract types and extractors for issuesmith (#3487, #4272).

Workflow design rule (workflow design conventions R1):
every gate that validates a contract section and every step that consumes it
MUST call the same function from this module. Defining a second parser for
the same section anywhere else is a convention violation.

Sections covered here:

* the changed-files section (change table) — bold-label form
  ``**<changed_files>**:`` used inside ``#### <sub_header_prefix>N:`` blocks and the
  H2/H3 heading form used at Issue top level. Both forms resolve through
  :func:`extract_change_table_rows`. Heading words and table columns come from the
  configured language pack (``get_config().language``).

Step contract types (:class:`StepContext`, :class:`StepResult`, :class:`Andon`,
:class:`StepVerdict`) are the canonical definitions for dispatch and step runners.
Import them from this module.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

import yaml

from issuesmith.config import get_config
from issuesmith.errors import InvalidValueError, IssuesmithError

_SECTION_END = r"(?=^##(?!#)|\Z)"

# Acceptance checkbox line: group 1 = indent + bullet (- or *) + space, group 2 = mark.
AC_CHECKBOX_RE = re.compile(r"^(\s*[-*]\s+)\[([ xX])\]", re.MULTILINE)


@lru_cache(maxsize=8)
def _compile_sub_header(prefix: str) -> re.Pattern[str]:
    return re.compile(rf"^####\s+{re.escape(prefix)}[ \t]*(\d+):", re.MULTILINE)


def sub_header_re() -> re.Pattern[str]:
    """Regex of a sub-design header ``#### <sub_header_prefix>N:`` (group 1 = N).

    The prefix comes from the configured language pack, read at call time.
    """
    return _compile_sub_header(get_config().language.sub_header_prefix)


_H1_H3_RE = re.compile(r"^#{1,3}\s", re.MULTILINE)
_TABLE_ROW_RE = re.compile(r"^\|")
_TABLE_SEP_RE = re.compile(r"^\|[\s\-:|]+\|$")

# Split-plan depends-on column tokens (#4929): shared by B1 verify and SUB1.
PLAN_DEP_REF_RE = re.compile(r"#?(\d+)")


def plan_dep_refs(cell: str) -> list[int]:
    """Dependency cell refs in order, deduplicated (``#4, 2, #4`` → ``[4, 2]``)."""
    seen: set[int] = set()
    out: list[int] = []
    for match in PLAN_DEP_REF_RE.finditer(cell or ""):
        n = int(match.group(1))
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def has_bare_plan_dep_ref(cell: str) -> bool:
    """True when a dependency ref in ``cell`` has no leading ``#`` (``1, #2`` → True)."""
    return any(not m.group(0).startswith("#") for m in PLAN_DEP_REF_RE.finditer(cell or ""))


def replace_plan_dep_refs(cell: str, repl: Callable[[int], str]) -> str:
    """Replace every dependency ref in ``cell`` with ``repl(n)``."""
    return PLAN_DEP_REF_RE.sub(lambda m: repl(int(m.group(1))), cell or "")


# Canonical extractor names. A ``def`` with one of these names outside this
# module is a duplicate parser (R1).
CONTRACT_EXTRACTORS: frozenset[str] = frozenset(
    {
        "first_section",
        "acceptance_criteria_span",
        "acceptance_criteria_section",
        "parse_table_rows",
        "_parse_table_rows",
        "extract_change_table_rows",
        "_extract_paths_from_table_section",
        "_extract_paths_from_change_table",
        "_extract_change_paths",
        "change_paths_for_repo",
        "_change_paths_for_repo",
        "iter_sub_blocks",
    }
)


def first_section(body: str, heading: str) -> str | None:
    """Return the body of the first H2 section ``## <heading>`` (heading line excluded)."""
    match = re.search(
        rf"^##\s+{re.escape(heading)}\s*\n(.*?){_SECTION_END}",
        body,
        re.MULTILINE | re.DOTALL,
    )
    return match.group(1) if match else None


def acceptance_criteria_span(body: str) -> tuple[int, int] | None:
    """Return (start, end) offsets of the acceptance criteria section body, or None.

    The heading line is excluded. Decorated headings (``## 7. Acceptance Criteria (AC)``)
    match. The section ends at the next H2 heading or the end of the body.
    """
    heading = get_config().sections["acceptance_criteria"]
    match = re.search(
        rf"^##[^#\n]*{re.escape(heading)}[^\n]*\n(.*?){_SECTION_END}",
        body,
        re.MULTILINE | re.DOTALL,
    )
    return match.span(1) if match else None


def acceptance_criteria_section(body: str) -> str | None:
    """Return the acceptance criteria section body, or None when it is missing."""
    span = acceptance_criteria_span(body)
    if span is None:
        return None
    return body[span[0] : span[1]]


def _backtick_run_len(line: str, i: int) -> int:
    n = 0
    while i + n < len(line) and line[i + n] == "`":
        n += 1
    return n


def _has_closing_backtick_run(line: str, start: int, open_len: int) -> bool:
    """Whether a matching-length backtick run appears later on ``line``."""
    i = start
    while i < len(line):
        if line[i] == "`":
            run_len = _backtick_run_len(line, i)
            if run_len == open_len:
                return True
            i += run_len
        else:
            i += 1
    return False


def table_cell_spans(line: str) -> list[tuple[int, int]]:
    """``(start, end)`` slice bounds for each cell of a ``| a | b |`` row (#6247)."""
    bounds: list[int] = []
    in_code = False
    open_len = 0
    i = 0
    while i < len(line):
        if line[i] == "`":
            run_len = _backtick_run_len(line, i)
            if in_code:
                if run_len == open_len:
                    in_code = False
                    open_len = 0
            elif _has_closing_backtick_run(line, i + run_len, run_len):
                in_code = True
                open_len = run_len
            i += run_len
            continue
        if line[i] == "|" and not in_code:
            bounds.append(i)
        i += 1
    edges = [-1, *bounds, len(line)]
    spans = [(a + 1, b) for a, b in zip(edges, edges[1:])]
    if spans and not line[slice(*spans[0])].strip():
        spans = spans[1:]
    if spans and not line[slice(*spans[-1])].strip():
        spans = spans[:-1]
    return spans


def _split_table_row(line: str) -> list[str]:
    """Split a ``| a | b |`` row, ignoring ``|`` inside inline-code spans (#3481)."""
    return [line[s:e].strip() for s, e in table_cell_spans(line)]


def parse_table_rows(section: str) -> list[list[str]]:
    """Parse markdown table rows (header included, separator excluded)."""
    rows: list[list[str]] = []
    for line in section.splitlines():
        stripped = line.strip()
        if not _TABLE_ROW_RE.match(stripped):
            continue
        if _TABLE_SEP_RE.match(stripped):
            continue
        cells = _split_table_row(stripped)
        if cells:
            rows.append(cells)
    return rows


def normalize_path(path: str) -> str:
    path = path.strip()
    first_end = path.find("`", 1) if path.startswith("`") else -1
    if first_end != -1 and "`" not in path[first_end + 1 :]:
        path = path[1:first_end].strip()
    else:
        path = path.strip("`").strip()
    # "src/x.py (new)" style annotations
    return re.sub(r"\([^)]*\)", "", path).strip()


def _change_table_bodies(text: str) -> list[str]:
    """Return every change-table candidate region in ``text``.

    Recognised markers (all resolve to the same table):
    * ``**<changed_files>**:`` bold label (sub-design blocks)
    * ``## <changed_files>`` / ``### <changed_files>`` headings
    When no marker is present the whole text is treated as one candidate so a
    bare table block still parses.
    """
    changed = re.escape(get_config().sections["changed_files"])
    marker = re.compile(
        rf"(?:\*\*{changed}\*\*:?|^#{{2,4}}\s+{changed})\s*\n",
        re.MULTILINE,
    )
    regions: list[str] = []
    matches = list(marker.finditer(text))
    if not matches:
        return [text]
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        region = text[start:end]
        # stop at the next bold label / heading inside the region
        cut = re.search(r"^(?:\*\*[^*\n]+\*\*:?\s*$|#{1,4}\s)", region, re.MULTILINE)
        if cut:
            region = region[: cut.start()]
        regions.append(region)
    return regions


def extract_change_table_rows(text: str) -> list[tuple[str, str, str]]:
    """Return ``(repo, path, change_type)`` for every row of every change table in ``text``.

    ``repo`` is ``""`` only when the repository cell is empty. A table whose header
    lacks the repository, path or type column contributes no rows.
    """
    columns = get_config().language.change_table_columns
    result: list[tuple[str, str, str]] = []
    for region in _change_table_bodies(text):
        rows = parse_table_rows(region)
        if len(rows) <= 1:
            continue
        header = [c.lower() for c in rows[0]]
        repo_col, path_col, type_col = (c.lower() for c in columns[:3])
        try:
            repo_idx = next(i for i, c in enumerate(header) if repo_col in c)
            path_idx = next(i for i, c in enumerate(header) if path_col in c)
            type_idx = next(i for i, c in enumerate(header) if type_col in c)
        except StopIteration:
            continue
        for row in rows[1:]:
            if len(row) <= max(repo_idx, path_idx, type_idx):
                continue
            repo = row[repo_idx].strip().strip("`")
            path = normalize_path(row[path_idx])
            change_type = row[type_idx].strip()
            if path:
                result.append((repo, path, change_type))
    return result


def change_paths_for_repo(text: str, repo: str | None = None) -> list[str]:
    """Paths from the change table(s) in ``text``.

    With ``repo`` only rows whose repository cell equals ``repo`` are kept;
    rows whose repository cell is empty are kept for any ``repo``.
    Order preserved, duplicates removed. Empty list means the contract section
    is unreadable for that repo — callers MUST fail, never substitute.
    """
    paths: list[str] = []
    for row_repo, path, _ in extract_change_table_rows(text):
        if repo is not None and row_repo and row_repo != repo:
            continue
        if path not in paths:
            paths.append(path)
    return paths


def iter_sub_blocks(text: str) -> list[tuple[int, str]]:
    """Return (sub_num, block_text) for every sub_header_re() header in text, in order.

    A block runs from its header to the earliest of: the next sub_header_re() header,
    the next heading of level 1-3 (^#{1,3}\\s), or the end of text.
    ``####`` and deeper headings do not terminate a block.
    """
    headers = list(sub_header_re().finditer(text))
    if not headers:
        return []
    result: list[tuple[int, str]] = []
    for idx, match in enumerate(headers):
        sub_num = int(match.group(1))
        start = match.start()
        next_sub_start = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        next_h = _H1_H3_RE.search(text, match.end())
        next_h_start = next_h.start() if next_h else len(text)
        end = min(next_sub_start, next_h_start)
        result.append((sub_num, text[start:end]))
    return result


def parse_frontmatter_fields(body: str) -> dict[str, Any]:
    """Extract leading YAML block fields used by issuesmith."""
    text = body or ""
    m = re.match(r"^\s*```ya?ml\s*\n(.*?)\n```", text, re.DOTALL | re.IGNORECASE)
    raw = m.group(1) if m else ""
    if not raw.strip():
        return {}
    try:
        data = yaml.safe_load(raw) or {}
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def validate_frontmatter(body: str) -> list[str]:
    """Return missing YAML contract field names (empty list when valid)."""
    data = parse_frontmatter_fields(body)
    missing: list[str] = []
    if not data.get("target_repo"):
        missing.append("target_repo")
    if not data.get("base_branch"):
        missing.append("base_branch")
    allow = data.get("allow_paths")
    if not isinstance(allow, list) or not allow:
        missing.append("allow_paths")
    return missing


def sub_block(body: str, sub_num: int) -> str:
    """Text of the ``#### <sub_header_prefix><sub_num>:`` block ("" if absent).

    Shared by the B1 gate (per-block checks) and SUB1 (child allow_paths) so both
    look at the same text. Block ends at the next sub header, next H1-H3 heading,
    or end of body — whichever comes first.
    """
    for num, block in iter_sub_blocks(body):
        if num == sub_num:
            return block
    return ""


# ---------------------------------------------------------------------------
# Step contract types (#4272) — canonical definitions for dispatch / runners
# ---------------------------------------------------------------------------


class RetryReason(str, enum.Enum):
    """Reason carried by RetrySignal to classify the deferred retry cause."""

    QUOTA_PAUSED = "QUOTA_PAUSED"
    BRAKE_PAUSED = "BRAKE_PAUSED"
    ENGINE_ENVIRONMENT_ERROR = "ENGINE_ENVIRONMENT_ERROR"
    ENGINE_TRANSIENT = "ENGINE_TRANSIENT"
    RATE_LIMITED = "RATE_LIMITED"


class RetrySignal(RuntimeError):
    """Raised by _execute() when the step must be deferred for retry.

    Replaces the old 6h wait loop: engine detects a paused / rate-limited state
    and immediately signals dispatch.py to hand the task back to ghdag as a quota wait
    (a top-level ``ghdag`` reply block with ``status: wait_quota``) and apply the
    <ns>:waiting label (exit 0, no DEP_FAILED).

    The ``engine`` CLI converts ``RetrySignal`` to a wait_quota reply block and exit
    code 0. Direct Python API callers of ``_execute()`` still receive ``RetrySignal`` as
    raised. Other runtime errors remain ``REJECTED:`` on stderr with exit code 1.
    """

    def __init__(
        self,
        *,
        reason: RetryReason,
        after: datetime | None = None,
        role: str = "",
        engines: tuple[str, ...] = (),
        cause: str = "",
    ) -> None:
        self.reason = reason
        self.after = after
        self.role = role
        self.engines = tuple(engines)
        self.cause = cause
        if reason == RetryReason.QUOTA_PAUSED and role:
            msg = f"All engines paused for role {role}"
        else:
            msg = f"retry deferred: {reason.value}"
        super().__init__(msg)


@dataclass(frozen=True)
class StepContext:
    issue_number: str
    base_branch: str
    handler_name: str
    is_cross_repo: str  # "true" | "false"
    target_clone_path: str
    source: str
    workflow_name: str
    # context_hook / workflow vars (defaults keep m2_finalize callers compatible)
    worktree_path: str = ""
    target_worktree_path: str = ""
    branch: str = ""
    target_repo: str = ""
    allow_paths: str = ""
    pipeline_id: str = ""
    host_worktree_path: str = ""
    has_host_changes: str = ""
    host_allow_paths: str = ""
    issue_repo: str = ""
    execution_constraints: str = ""
    repair_violations: str = ""
    repair_step_origin: str = ""
    repair_violation_summary: str = ""
    repair_widen_candidates: str = ""
    repair_base_failures: str = ""
    derived_allow_paths: str = ""
    repair_history: str = ""


def check_andon_kind(kind: str) -> None:
    if kind not in ANDON_KINDS:
        raise InvalidValueError(
            f"unknown andon kind {kind!r}; expected one of: {', '.join(ANDON_KINDS)}"
        )


@dataclass
class Andon:
    """Lightweight Andon spec returned from step implementations.

    Dispatch constructs the full issuesmith.andon.AndonRecord from context fields.
    """
    kind: str  # "decision" | "blocked" | "broken"
    summary: str = ""
    rule_id: str = ""
    options: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        check_andon_kind(self.kind)


@dataclass
class StepVerdict:
    """Gate verdict for irreversible step pre-checks."""
    passed: bool
    reason: str = ""


@dataclass(frozen=True)
class StepResult:
    status: Literal["done", "retry", "andon"] = "done"
    markers: list[str] = field(default_factory=list)
    retry: RetrySignal | None = None
    andon: Andon | None = None
    artifacts: dict = field(default_factory=dict)
    irreversible: bool = False

    def __post_init__(self) -> None:
        if self.status not in ("done", "retry", "andon"):
            raise InvalidValueError(
                f"invalid status {self.status!r}",
                hint=(
                    'status must be "done", "retry" or "andon"; build the result with StepResult.done(), '
                    "StepResult.from_andon(andon), or "
                    'StepResult(status="retry", retry=RetrySignal(...))'
                ),
            )
        if self.retry is not None and self.status != "retry":
            raise InvalidValueError(
                f"retry set but status is {self.status!r}",
                hint=(
                    'pass status="retry" together with a RetrySignal: '
                    'StepResult(status="retry", retry=RetrySignal(...))'
                ),
            )
        if self.status == "retry" and self.retry is None:
            raise InvalidValueError(
                f"status is {self.status!r} but retry is not set",
                hint=(
                    'pass status="retry" together with a RetrySignal: '
                    'StepResult(status="retry", retry=RetrySignal(...))'
                ),
            )
        if self.andon is not None and self.status != "andon":
            raise InvalidValueError(
                f"andon set but status is {self.status!r}",
                hint='build the result with StepResult.from_andon(andon)',
            )
        if self.status == "andon" and self.andon is None:
            raise InvalidValueError(
                f"status is {self.status!r} but andon is not set",
                hint='build the result with StepResult.from_andon(andon)',
            )
        if self.markers and self.status != "done":
            raise InvalidValueError(
                f"markers set but status is {self.status!r}",
                hint='markers are only allowed on done results; use StepResult.done(markers)',
            )

    @classmethod
    def done(cls, markers: Iterable[str] = ()) -> StepResult:
        return cls(status="done", markers=list(markers))

    @classmethod
    def from_andon(cls, andon: Andon) -> StepResult:
        return cls(status="andon", andon=andon)


# ---------------------------------------------------------------------------
# Label vocabulary (#4807) — suffixes after ``<label_namespace>:``
# ---------------------------------------------------------------------------

# Phase-axis statuses, least to most advanced (``<phase>-<status>``).
PHASE_STATUSES: tuple[str, ...] = ("ready", "running", "done")
QUEUED = "queued"
WAITING = "waiting"
ANDON_PREFIX = "andon-"
# Andon kinds, most urgent first: the attention axis shows only the first one present.
ANDON_KINDS: tuple[str, ...] = ("broken", "decision", "blocked")


class LabelWriteForbidden(IssuesmithError, RuntimeError):
    """A step wrote labels through the forge while ``label_write_guard`` is ``enforce``."""

    code = "CONFLICT"

    def __init__(
        self,
        step_id: str,
        labels: list[str],
        *,
        hint: str | None = None,
    ) -> None:
        self.step_id = step_id
        self.labels = list(labels)
        super().__init__(
            f"step {step_id} wrote labels {self.labels}; labels are projected by the runner",
            hint=hint or "remove label writes from the step; the runner applies labels",
        )


from issuesmith.body_editor import get_section  # noqa: E402
from issuesmith.config import StepConfig  # noqa: E402
from issuesmith.context_hook import (  # noqa: E402
    MetadataViolation,
    parse_issue_metadata,
    validate_issue_metadata,
)
from issuesmith.scope_gate import parse_allow_paths_from_ctx  # noqa: E402

__all__ = [
    "StepContext",
    "StepResult",
    "StepConfig",
    "Andon",
    "RetrySignal",
    "RetryReason",
    "parse_issue_metadata",
    "validate_issue_metadata",
    "MetadataViolation",
    "parse_allow_paths_from_ctx",
    "get_section",
    "ANDON_KINDS",
    "ANDON_PREFIX",
    "LabelWriteForbidden",
    "PHASE_STATUSES",
    "QUEUED",
    "StepVerdict",
    "WAITING",
    "change_paths_for_repo",
    "extract_change_table_rows",
    "AC_CHECKBOX_RE",
    "acceptance_criteria_section",
    "acceptance_criteria_span",
    "first_section",
    "iter_sub_blocks",
    "normalize_path",
    "parse_frontmatter_fields",
    "parse_table_rows",
    "plan_dep_refs",
    "sub_block",
    "sub_header_re",
    "table_cell_spans",
    "validate_frontmatter",
    "check_andon_kind",
    "has_bare_plan_dep_ref",
    "replace_plan_dep_refs",
]
