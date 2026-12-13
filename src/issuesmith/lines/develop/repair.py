"""Repair step for requires violations in the reference develop line (#4276).

Runs a single LLM repair cycle when dispatch requires evaluation finds
non-auto-fixable violations.
"""

from __future__ import annotations

import fnmatch
import os
import subprocess
import sys
from pathlib import Path
from typing import Literal

import issuesmith.engine as engine
from issuesmith.config import StepConfig, get_config
from issuesmith.contract import Andon, StepContext, StepResult
from issuesmith.engine import run_guarded_output
from issuesmith.gates.worktree import count_commits_excluding_wip

_REPAIR_ACTIVE_ENV = "ISSUESMITH_REPAIR_ACTIVE"
_SUMMARY_MAX_LEN = 600
_RepairOutcome = Literal["done", "gave_up", "unreadable", "process_failed"]


def _get_previous_commits(worktree_path: str, base_branch: str) -> str:
    """Return git log --oneline for commits ahead of origin/<base>."""
    if not worktree_path:
        return ""
    try:
        proc = subprocess.run(
            ["git", "log", "--oneline", f"origin/{base_branch}..HEAD"],
            capture_output=True,
            text=True,
            check=False,
            cwd=worktree_path,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _parse_path_patterns(raw: str) -> list[str]:
    return [p.lstrip("- ").strip() for p in raw.splitlines() if p.strip()]


def _path_allowed(path: str, patterns: list[str]) -> bool:
    if not patterns:
        return False
    return any(fnmatch.fnmatch(path, pat) for pat in patterns)


def _lines_before_last_status(stdout: str) -> list[str]:
    lines = stdout.splitlines()
    last_status_idx: int | None = None
    for i, line in enumerate(lines):
        if engine._STATUS_LINE_PREFIX_RE.match(line):
            last_status_idx = i
    pool = lines[:last_status_idx] if last_status_idx is not None else lines
    non_empty = [ln.strip() for ln in pool if ln.strip()]
    return non_empty[-8:]


def _stdout_has_engine_failure(stdout: str) -> bool:
    return any(
        line.startswith("ENGINE_FAILURE:")
        for line in stdout.splitlines()
    )


def _engine_diagnostic_lines(stdout: str) -> list[str]:
    """Return ENGINE_FAILURE / ENGINE_STDERR_TAIL lines from stdout in file order."""
    prefixes = ("ENGINE_FAILURE:", "ENGINE_STDERR_TAIL:")
    return [
        line
        for line in stdout.splitlines()
        if any(line.startswith(prefix) for prefix in prefixes)
    ]


def _pre_head(worktree_path: str) -> str:
    if not worktree_path:
        return ""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            cwd=worktree_path,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except OSError:
        return ""


def _repair_facts(worktree_path: str, pre_head: str) -> tuple[bool, bool]:
    """Return (head_advanced, dirty) from git state after a repair run."""
    if not pre_head:
        return (False, False)
    if not worktree_path:
        return (False, False)

    rev_range = f"{pre_head}..HEAD"
    wt = Path(worktree_path)
    non_wip = count_commits_excluding_wip(wt, rev_range)
    head_advanced = non_wip > 0

    try:
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if status_proc.returncode != 0 or status_proc.stdout.strip():
            return (head_advanced, True)

        total_proc = subprocess.run(
            ["git", "rev-list", "--count", rev_range],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if total_proc.returncode != 0:
            return (head_advanced, True)
        total = int(total_proc.stdout.strip() or "0")
        dirty = total > non_wip
        return (head_advanced, dirty)
    except (OSError, ValueError):
        return (head_advanced, True)


def _outcome(
    rc: int,
    stdout: str,
    *,
    head_advanced: bool,
    dirty: bool,
) -> _RepairOutcome:
    if rc == 0:
        return "done"
    statuses = engine.extract_status_values(stdout)
    final_status = statuses[-1] if statuses else None
    if final_status == "REPAIR_FAILED":
        return "gave_up"
    if _stdout_has_engine_failure(stdout):
        return "process_failed"
    if head_advanced and not dirty:
        return "done"
    return "unreadable"


def _build_gave_up_summary(
    ctx: StepContext,
    stdout: str,
    *,
    lead: str | None = None,
) -> str:
    origin = ctx.repair_step_origin or "unknown"
    if lead is None:
        lead = f"repair gave up in step {origin}"
    parts = [lead]
    tail = _lines_before_last_status(stdout)
    if tail:
        parts.append("\n".join(tail))
    if ctx.repair_violation_summary.strip():
        parts.append(ctx.repair_violation_summary.strip())
    text = "\n".join(parts)
    if len(text) > _SUMMARY_MAX_LEN:
        return text[:_SUMMARY_MAX_LEN]
    return text


def _widen_path_candidates(ctx: StepContext) -> list[str]:
    allow_patterns = _parse_path_patterns(ctx.allow_paths)
    derived_patterns = _parse_path_patterns(ctx.derived_allow_paths)
    structured = {
        p.strip()
        for p in ctx.repair_widen_candidates.splitlines()
        if p.strip()
    }
    out: list[str] = []
    for path in sorted(structured):
        if path.startswith("/") or ".." in path.split("/"):
            continue
        if _path_allowed(path, allow_patterns) or _path_allowed(path, derived_patterns):
            continue
        out.append(path)
    return out


def _repair_gave_up_andon(
    ctx: StepContext,
    stdout: str,
    *,
    lead: str | None = None,
) -> StepResult:
    return StepResult(
        status="andon",
        andon=Andon(
            kind="decision",
            rule_id="repair.gave_up",
            summary=_build_gave_up_summary(ctx, stdout, lead=lead),
            options=_decision_options(ctx),
        ),
    )


def _decision_options(ctx: StepContext) -> list[str]:
    widen_paths = _widen_path_candidates(ctx)
    options: list[str] = []
    if widen_paths:
        options.append(f"widen:{','.join(widen_paths)}")
    options.extend(["split", "reject"])
    return options


def run(ctx: StepContext, step: StepConfig | None = None) -> StepResult:
    """Execute one LLM repair cycle.

    Returns andon(broken) when repair_violations is empty or repair is re-entered.
    Raises RetrySignal unchanged (not counted as a repair cycle).
    """
    if os.environ.get(_REPAIR_ACTIVE_ENV):
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="step.repair_reentered",
                summary="repair step re-entered itself (ISSUESMITH_REPAIR_ACTIVE is set)",
            ),
        )

    if not ctx.repair_violations.strip():
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="repair.no_violations",
                summary="repair launched without violations",
            ),
        )

    if step is None or not step.template:
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="repair.no_template",
                summary="repair step has no template configured",
            ),
        )

    template = str(get_config().paths.template_dir / step.template)
    worktree_path = ctx.worktree_path or ctx.target_worktree_path or ""

    previous_commits = _get_previous_commits(worktree_path, ctx.base_branch)
    variables = [
        f"repair_violations={ctx.repair_violations}",
        f"repair_step_origin={ctx.repair_step_origin}",
        f"issue_number={ctx.issue_number}",
        f"worktree_path={worktree_path}",
        f"branch={ctx.branch}",
        f"base_branch={ctx.base_branch}",
        f"previous_commits={previous_commits}",
    ]

    pre_head = _pre_head(worktree_path)

    old_env = os.environ.get(_REPAIR_ACTIVE_ENV)
    os.environ[_REPAIR_ACTIVE_ENV] = "1"
    try:
        rc, stdout = run_guarded_output(
            "implementation",
            template,
            variables,
            success_statuses=["REPAIR_DONE"],
            failure_status="REPAIR_FAILED",
            cwd=worktree_path or None,
        )
    finally:
        if old_env is None:
            os.environ.pop(_REPAIR_ACTIVE_ENV, None)
        else:
            os.environ[_REPAIR_ACTIVE_ENV] = old_env

    head_advanced = False
    dirty = False
    if rc != 0:
        statuses = engine.extract_status_values(stdout)
        final_status = statuses[-1] if statuses else None
        if final_status != "REPAIR_FAILED" and not _stdout_has_engine_failure(stdout):
            head_advanced, dirty = _repair_facts(worktree_path, pre_head)

    repair_outcome = _outcome(
        rc,
        stdout,
        head_advanced=head_advanced,
        dirty=dirty,
    )
    if repair_outcome == "done" and rc != 0 and pre_head:
        post_head = _pre_head(worktree_path)
        print(
            f"repair reply unreadable; HEAD advanced {pre_head}..{post_head}, treating as done",
            file=sys.stderr,
        )
    if repair_outcome == "gave_up":
        return _repair_gave_up_andon(ctx, stdout)
    if repair_outcome == "unreadable":
        origin = ctx.repair_step_origin or "unknown"
        return _repair_gave_up_andon(
            ctx,
            stdout,
            lead=f"repair reply unreadable in step {origin}",
        )
    if repair_outcome == "process_failed":
        origin = ctx.repair_step_origin or "unknown"
        lines = [f"repair engine process failed in step {origin}", *_engine_diagnostic_lines(stdout)]
        summary = "\n".join(lines)
        if len(summary) > _SUMMARY_MAX_LEN:
            summary = summary[:_SUMMARY_MAX_LEN]
        return StepResult(
            status="andon",
            andon=Andon(
                kind="blocked",
                rule_id="engine.process_failed",
                summary=summary,
            ),
        )

    origin_id = ctx.repair_step_origin or ""
    origin_step = get_config().steps.get(origin_id)
    if (
        origin_step is not None
        and origin_step.repair.push
        and worktree_path
    ):
        try:
            push_proc = subprocess.run(
                ["git", "push", "origin", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
                cwd=worktree_path,
            )
        except subprocess.TimeoutExpired:
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="repair.push_failed",
                    summary="repair push failed: timeout",
                ),
            )
        if push_proc.returncode != 0:
            err_tail = (push_proc.stderr or push_proc.stdout or "").strip()
            if len(err_tail) > 500:
                err_tail = err_tail[-500:]
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="repair.push_failed",
                    summary=f"repair push failed: {err_tail}",
                ),
            )

    return StepResult(status="done")
