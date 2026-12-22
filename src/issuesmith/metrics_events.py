"""Centralized metrics JSONL event writers (#4422)."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from ghdag import config as ghdag_config

from issuesmith.gate_registry import Violation


def metrics_sink(default: Path) -> Path:
    """Return the ghdag task-records path when set, else ``default``."""
    task_records = ghdag_config.env.ghdag_task_records()
    if task_records:
        return Path(task_records)
    return default


def utc_ts() -> str:
    return datetime.now(timezone.utc).isoformat()


def parent_uuid() -> str:
    return os.environ.get("GHDAG_TASK_UUID", "").strip()


def serialize_violations(
    violations: Sequence[Violation],
) -> list[dict[str, str | None]]:
    """Map gate violations to the shared metrics JSON shape."""
    out: list[dict[str, str | None]] = []
    for v in violations:
        message = v.message
        if len(message) > 300:
            message = message[:300]
        out.append(
            {
                "rule_id": v.rule_id,
                "location": v.location,
                "message": message,
            }
        )
    return out


def append_event(path: Path, event: dict) -> None:
    """Append one metrics line with ``ts`` and optional ``parent_uuid``."""
    path = metrics_sink(path)
    record = dict(event)
    record["ts"] = utc_ts()
    parent = parent_uuid()
    if parent:
        record["parent_uuid"] = parent
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError:
        pass


def _parse_idempotency_key(key: str) -> tuple[str, int] | None:
    parts = key.split(":")
    if len(parts) < 3 or parts[0] != "issuesmith":
        return None
    workflow = parts[1]
    issue_part = parts[2]
    if not issue_part.isdigit():
        return None
    return workflow, int(issue_part)


def _find_exec_row(exec_path: Path, task_uuid: str) -> dict | None:
    try:
        text = exec_path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if str(row.get("uuid", "")) == task_uuid:
            return row
    return None


class _PathsLike(Protocol):
    @property
    def exec_jsonl(self) -> Path: ...

    @property
    def metrics(self) -> Path: ...


def running_step(paths: _PathsLike | None = None) -> str | None:
    """Return ``annotations.step_name`` for the current GHDAG task, if any."""
    task_uuid = parent_uuid()
    if not task_uuid:
        return None
    try:
        if paths is None:
            from issuesmith.config import get_config

            exec_path = get_config().paths.exec_jsonl
        else:
            exec_path = paths.exec_jsonl
        row = _find_exec_row(exec_path, task_uuid)
        if row is None:
            return None
        annotations = row.get("annotations")
        if not isinstance(annotations, dict):
            return None
        step = annotations.get("step_name")
        if not step:
            return None
        return str(step)
    except Exception:
        return None


def record_step_started(
    paths: _PathsLike,
    *,
    step: str | None = None,
    issue: int | None = None,
) -> None:
    """Write ``step_started`` for the current GHDAG task."""
    task_uuid = parent_uuid()
    if not task_uuid:
        return
    try:
        row = _find_exec_row(paths.exec_jsonl, task_uuid)

        row_step: str | None = None
        row_issue: int | None = None
        workflow = ""
        if row is not None:
            annotations = row.get("annotations")
            if isinstance(annotations, dict):
                step_name = annotations.get("step_name")
                if step_name:
                    row_step = str(step_name)
            parsed = _parse_idempotency_key(str(row.get("idempotency_key", "")))
            if parsed is not None:
                workflow, row_issue = parsed

        final_step = row_step if row_step is not None else step
        final_issue = row_issue if row_issue is not None else issue
        if not final_step or final_issue is None:
            return
        append_event(
            paths.metrics,
            {
                "event": "step_started",
                "issue": final_issue,
                "step": final_step,
                "workflow": workflow,
            },
        )
    except Exception:
        return


__all__ = ["append_event", "record_step_started", "running_step", "serialize_violations"]
