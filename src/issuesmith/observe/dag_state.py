"""issuesmith.observe.dag_state — read DAG liveness from exec.jsonl and done/running markers.

``DagState.status`` summarizes the current DAG of an Issue. ``DagState.blocked``
marks a ``running`` or ``pending`` DAG in which no step can still run: every
running marker belongs to a step that already has a done marker, and no pending
step has all of its dependencies succeeded.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ghdag.io import read_jsonl

from issuesmith.observe.jsonl import issue_from_exec_key, workflow_from_exec_key

logger = logging.getLogger(__name__)

DagStatus = Literal["running", "pending", "failed", "succeeded"]


@dataclass(frozen=True)
class DagState:
    """Status of an Issue's current DAG.

    ``blocked`` is True when ``status`` is ``running`` or ``pending`` but no step
    can still run (a step can run when it has a running marker and no done
    marker, or has neither marker and all its dependencies succeeded). It is
    always False for ``failed`` and ``succeeded``.
    """

    issue: int
    key: str
    status: DagStatus
    failed_step: str = ""
    failed_uuid: str = ""
    failed_result_path: str = ""
    blocked: bool = False
    step_running: bool = False


def main_workflow_heads(config) -> frozenset[str]:
    """Workflow heads that belong to the main workflow of ``config``."""
    return frozenset({config.label_namespace, config.workflow_name()})


def load_dag_states(
    exec_jsonl: Path,
    done_dir: Path,
    running_dir: Path,
    *,
    workflow: str | None = None,
) -> dict[int, DagState]:
    """Return a mapping of issue number to DagState.

    Reads exec.jsonl, done markers, and running markers — no GitHub API calls.
    """
    if not exec_jsonl.exists():
        return {}

    # Group rows by issue number; keep all rows in order.
    # For each issue, only the last idempotency_key (latest generation) is current.
    issue_last_key: dict[int, str] = {}
    issue_rows: dict[int, list[dict]] = {}

    from issuesmith.config import get_config as _get_config
    accepted_heads = (
        main_workflow_heads(_get_config()) if workflow is None else frozenset({workflow})
    )

    try:
        rows, _skipped = read_jsonl(exec_jsonl)
    except OSError:
        return {}

    for row in rows:
        key = str(row.get("idempotency_key", ""))
        if workflow_from_exec_key(key) not in accepted_heads:
            continue
        if not _is_pipeline_dag_key(key):
            continue
        uuid = row.get("uuid")
        if not isinstance(uuid, str) or not uuid:
            continue
        issue = _issue_from_key(key)
        if issue is None:
            continue
        issue_last_key[issue] = key
        if issue not in issue_rows:
            issue_rows[issue] = []
        issue_rows[issue].append(row)

    result: dict[int, DagState] = {}
    for issue, current_key in issue_last_key.items():
        rows = [r for r in issue_rows[issue] if r.get("idempotency_key") == current_key]
        state = _compute_dag_state(issue, current_key, rows, done_dir, running_dir)
        result[issue] = state

    return result


def _issue_from_key(key: str) -> int | None:
    return issue_from_exec_key(key)


def _is_pipeline_dag_key(key: str) -> bool:
    """Return False for handler DAG keys with an empty phase segment (e.g. ``issuesmith::8373:1``)."""
    parts = key.split(":")
    if len(parts) >= 2 and parts[1] == "":
        return False
    return True


def _step_name_from_row(row: dict) -> str:
    annotations = row.get("annotations") or {}
    if isinstance(annotations, dict):
        name = annotations.get("step_name")
        if name:
            return str(name)
    return str(row.get("uuid", ""))


def _compute_dag_state(
    issue: int,
    key: str,
    rows: list[dict],
    done_dir: Path,
    running_dir: Path,
) -> DagState:
    from ghdag.io import interpret_done, read_done_content

    if not rows:
        return DagState(issue=issue, key=key, status="pending")

    # First pass: collect per-step status
    step_results: dict[str, str] = {}  # uuid -> "running" | "success" | "failed" | "pending"
    has_running_marker: dict[str, bool] = {}
    done_outcomes: dict[str, str | None] = {}

    for row in rows:
        uuid = str(row.get("uuid", ""))
        if not uuid:
            continue
        running = (running_dir / f"{uuid}.json").exists()
        outcome = interpret_done(read_done_content(done_dir, uuid))
        has_running_marker[uuid] = running
        done_outcomes[uuid] = outcome
        if running:
            step_results[uuid] = "running"
        elif outcome is None:
            step_results[uuid] = "pending"
        elif outcome == "success":
            step_results[uuid] = "success"
        else:
            step_results[uuid] = "failed"

    blocked = not _any_step_can_run(rows, has_running_marker, done_outcomes)
    step_running = any(
        has_running_marker.get(str(r.get("uuid", ""))) and done_outcomes.get(str(r.get("uuid", ""))) is None
        for r in rows
        if r.get("uuid")
    )

    # Check if any step is running
    if any(s == "running" for s in step_results.values()):
        return DagState(issue=issue, key=key, status="running", blocked=blocked, step_running=step_running)

    # Find first failed step (by order in rows)
    first_failed_uuid: str | None = None
    first_failed_step: str = ""
    first_failed_result: str = ""
    for row in rows:
        uuid = str(row.get("uuid", ""))
        if step_results.get(uuid) == "failed":
            first_failed_uuid = uuid
            first_failed_step = _step_name_from_row(row)
            first_failed_result = str(done_dir / uuid)
            break

    # Determine if any pending step has all dependencies succeeded (ready to run)
    # Step is "runnable-pending" if its depends are all success
    has_runnable_pending = False
    for row in rows:
        uuid = str(row.get("uuid", ""))
        if step_results.get(uuid) != "pending":
            continue
        depends = row.get("depends") or []
        if not isinstance(depends, list):
            depends = []
        if all(
            step_results.get(dep_uuid) == "success"
            for dep_uuid in depends
        ):
            has_runnable_pending = True
            break

    # has_any_pending
    has_any_pending = any(s == "pending" for s in step_results.values())

    # Priority order: running (handled above), then pending with runnable deps, then failed,
    # then pending (with unmet deps), then succeeded
    if has_runnable_pending:
        return DagState(issue=issue, key=key, status="pending", blocked=blocked, step_running=step_running)

    if first_failed_uuid is not None:
        return DagState(
            issue=issue,
            key=key,
            status="failed",
            failed_step=first_failed_step,
            failed_uuid=first_failed_uuid,
            failed_result_path=first_failed_result,
        )

    if has_any_pending:
        return DagState(issue=issue, key=key, status="pending", blocked=blocked, step_running=step_running)

    return DagState(issue=issue, key=key, status="succeeded")


def _any_step_can_run(
    rows: list[dict],
    has_running_marker: dict[str, bool],
    done_outcomes: dict[str, str | None],
) -> bool:
    """True when a step is running without a done marker, or is a runnable pending step."""
    for row in rows:
        uuid = str(row.get("uuid", ""))
        if not uuid:
            continue
        if done_outcomes.get(uuid) is not None:
            continue
        if has_running_marker.get(uuid):
            return True
        depends = row.get("depends") or []
        if not isinstance(depends, list):
            depends = []
        if all(done_outcomes.get(str(dep)) == "success" for dep in depends):
            return True
    return False
