"""Carry review findings and a fresh redo count across ``issuesmith resume``.

A check step (``check_of: X``) that rejects leaves its findings in a record. When the
line is resumed from ``X`` the records of the downstream check steps are merged into a
pending file that the implement step reads, and the ghdag redo counters of the steps
that run again are set back to zero.

All files live under ``<jobs>/resume-findings/<issue>/`` and go through ``ghdag.io``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ghdag.io import atomic_write_json

from issuesmith.config import get_config


@dataclass(frozen=True)
class PendingFindings:
    step: str
    heads: tuple[str, ...]
    findings: tuple[dict[str, str], ...]


def _jobs_dir() -> Path:
    return get_config().paths.exec_jsonl.parent


def _dir(issue: int) -> Path:
    return _jobs_dir() / "resume-findings" / str(issue)


def _record_path(issue: int, check_step: str) -> Path:
    return _dir(issue) / f"{check_step}.json"


def _pending_path(issue: int, step: str) -> Path:
    return _dir(issue) / f"pending-{step}.json"


def _write(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, payload)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def head_of(worktree: str) -> str | None:
    if not worktree:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", worktree, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return proc.stdout.strip() or None


def record_check_findings(
    issue: int, check_step: str, check_of: str, head: str | None, violations
) -> None:
    findings = [
        {
            "rule_id": str(v.rule_id),
            "message": str(v.message),
            "location": str(v.location or ""),
        }
        for v in violations
    ]
    _write(
        _record_path(issue, check_step),
        {"check": check_step, "check_of": check_of, "head": head, "findings": findings},
    )


def clear_check_findings(issue: int, check_step: str) -> None:
    _record_path(issue, check_step).unlink(missing_ok=True)


def arm_for_resume(issue: int, steps: list, from_step: str) -> None:
    from issuesmith.resume import _downstream_steps

    cfg_steps = get_config().steps
    heads: list[str] = []
    findings: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for step in _downstream_steps(steps, from_step):
        if step.status == "success":
            continue
        step_cfg = cfg_steps.get(step.step_name)
        if step_cfg is None or step_cfg.check_of != from_step:
            continue
        record = _read_json(_record_path(issue, step.step_name))
        if record is None:
            continue
        head = record.get("head")
        if isinstance(head, str) and head and head not in heads:
            heads.append(head)
        for row in record.get("findings") or []:
            if not isinstance(row, dict):
                continue
            item = {
                "rule_id": str(row.get("rule_id") or ""),
                "message": str(row.get("message") or ""),
                "location": str(row.get("location") or ""),
            }
            key = (item["rule_id"], item["message"], item["location"])
            if key not in seen:
                seen.add(key)
                findings.append(item)
    if not findings and not heads:
        clear_pending(issue, from_step)
        return
    _write(
        _pending_path(issue, from_step),
        {"step": from_step, "heads": heads, "findings": findings},
    )


def pending_findings(issue: int, step: str) -> PendingFindings | None:
    data = _read_json(_pending_path(issue, step))
    if data is None:
        return None
    findings = tuple(
        {
            "rule_id": str(row.get("rule_id") or ""),
            "message": str(row.get("message") or ""),
            "location": str(row.get("location") or ""),
        }
        for row in data.get("findings") or []
        if isinstance(row, dict)
    )
    if not findings:
        return None
    heads = tuple(str(h) for h in data.get("heads") or [] if isinstance(h, str))
    return PendingFindings(step=step, heads=heads, findings=findings)


def clear_pending(issue: int, step: str) -> None:
    _pending_path(issue, step).unlink(missing_ok=True)


def reset_redo_counts(
    steps: list, from_step: str, *, downstream: Callable[[list, str], list] | None = None
) -> None:
    if downstream is None:
        from issuesmith.resume import _downstream_steps

        walk: Callable[[list, str], list] = _downstream_steps
    else:
        walk = downstream
    redo_dir = _jobs_dir() / "redo"
    for step in walk(steps, from_step):
        path = redo_dir / f"{step.uuid.lower()}.json"
        if not path.exists():
            continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"warning: unreadable redo state for {step.step_name}: {exc}", file=sys.stderr)
            continue
        if not isinstance(state, dict):
            print(f"warning: redo state for {step.step_name} is not an object", file=sys.stderr)
            continue
        state["used"] = 0
        atomic_write_json(path, state)
        print(f"reset redo count: {step.step_name} ({step.uuid})", file=sys.stderr)
