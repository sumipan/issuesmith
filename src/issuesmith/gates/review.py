"""LLM review gate for requires evaluation (#4986).

When ``steps.<id>.tier`` is ``pr_diff``, diff lines and unchecked AC count select
the review engine tier; otherwise the engine tier is ``None``.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Mapping

from issuesmith.config import ReviewConfig, TierConfig, get_config
from issuesmith.gate_registry import Violation
from issuesmith.gate_rules.ac_complete_rules import get_unchecked_count
from issuesmith.gates import GateBuildContext, GateBuildError
from issuesmith.pr_scope import DIFF_LINES_FALLBACK
from issuesmith.step_tier import pr_diff_tier

_DIFF_TIMEOUT_SEC = 30


def previous_findings(violations: Iterable[Violation], step_id: str) -> str:
    """Format prior review findings for the review template (exact ``review.<step_id>`` only)."""
    target = f"review.{step_id}"
    lines = [f"- {v.message}" for v in violations if v.rule_id == target]
    return "\n".join(lines)


class ReviewGate:
    """Runs a configured review template and maps failure output to violations."""

    def __init__(
        self,
        review_cfg: ReviewConfig,
        step_id: str,
        worktree_path: Path,
        variables: Mapping[str, str],
        *,
        tier_cfg: TierConfig | None = None,
        base_branch: str = "main",
    ) -> None:
        self._review_cfg = review_cfg
        self._step_id = step_id
        self._worktree_path = worktree_path
        self._variables = variables
        self._tier_cfg = tier_cfg
        self._base_branch = base_branch

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        from issuesmith.engine import run_guarded_output

        template_dir = get_config().paths.template_dir
        # Orders frozen before a template gained a variable lack its k=v (#5143).
        merged = dict(self._variables)
        filled: list[str] = []
        for key in self._review_cfg.optional_variables:
            if key not in merged:
                merged[key] = ""
                filled.append(key)
        if filled:
            print(
                f"[issuesmith-review] step={self._step_id} optional variables "
                f"missing from order, filled empty: {', '.join(filled)}",
                file=sys.stderr,
            )
        for key in ("previous_findings", "repair_diff"):
            if key not in merged:
                merged[key] = ""
        variables = [f"{k}={v}" for k, v in merged.items()]
        engine_tier = self._resolve_tier(body)
        rc, stdout = run_guarded_output(
            self._review_cfg.role,
            str(template_dir / self._review_cfg.template),
            variables,
            [self._review_cfg.success_status],
            self._review_cfg.failure_status,
            cwd=str(self._worktree_path),
            tier=engine_tier,
        )
        if rc == 0:
            return []
        block_violations = _violations_from_reply_block(stdout, self._step_id)
        if block_violations is not None:
            return block_violations
        return [_engine_error_violation(rc, stdout, self._step_id)]

    def _resolve_tier(self, body: str) -> str | None:
        if self._tier_cfg is None or self._tier_cfg.kind != "pr_diff":
            return None
        diff_lines, fallback = _worktree_diff_lines(
            self._worktree_path, self._base_branch
        )
        unchecked = get_unchecked_count(body)
        tier = pr_diff_tier(
            diff_lines,
            unchecked,
            True,
            light_max_diff_lines=self._tier_cfg.light_max_diff_lines,
        )
        msg = (
            f"[issuesmith-review] step={self._step_id} tier={tier} "
            f"diff_lines={diff_lines} unchecked_ac={unchecked}"
        )
        if fallback:
            msg = f"{msg} diff_fallback={fallback}"
        print(msg, file=sys.stderr)
        return tier


def _worktree_diff_lines(
    worktree: Path, base_branch: str
) -> tuple[int, str | None]:
    ref = f"origin/{base_branch}...HEAD"
    try:
        proc = subprocess.run(
            ["git", "diff", "--numstat", ref],
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
            timeout=_DIFF_TIMEOUT_SEC,
        )
    except (OSError, subprocess.TimeoutExpired):
        return DIFF_LINES_FALLBACK, "diff_command_failed"
    if proc.returncode != 0:
        return DIFF_LINES_FALLBACK, "diff_failed"
    total = 0
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            return DIFF_LINES_FALLBACK, "invalid_numstat"
        for count in parts[:2]:
            if count == "-":
                continue
            try:
                value = int(count)
            except ValueError:
                return DIFF_LINES_FALLBACK, "invalid_numstat"
            if value < 0:
                return DIFF_LINES_FALLBACK, "invalid_numstat"
            total += value
    return total, None


def _violations_from_reply_block(
    stdout: str, step_id: str
) -> list[Violation] | None:
    """Map a failed reply block's problems to violations; None when no failed reply block."""
    from ghdag.dag import ReplyBlockError, find_reply_block, parse_reply_block

    if find_reply_block(stdout) is None:
        return None
    try:
        block = parse_reply_block(stdout)
    except ReplyBlockError as exc:
        detail = f"review reply block invalid ({exc.code}): {exc.message}"
        if exc.hint:
            detail = f"{detail} (hint: {exc.hint})"
        rule_id = f"review.{step_id}.engine_error"
        return [
            Violation(
                rule_id=rule_id,
                severity="fail",
                message=detail,
                location=None,
                auto_fixable=False,
                fix_hint=detail,
            )
        ]
    if block is None or block.status != "failed":
        return None
    if not block.problems:
        msg = "review reply block has status: failed but no problems"
        hint = "add one finding per element in the reply block problems list"
        return [
            Violation(
                rule_id=f"review.{step_id}.reply_invalid",
                severity="fail",
                message=msg,
                location=None,
                auto_fixable=False,
                fix_hint=hint,
            )
        ]
    rule_id = f"review.{step_id}"
    return [
        Violation(
            rule_id=rule_id,
            severity="fail",
            message=msg,
            location=None,
            auto_fixable=False,
            fix_hint=msg,
        )
        for msg in block.problems
    ]


def _engine_error_violation(rc: int, stdout: str, step_id: str) -> Violation:
    if stdout:
        tail = stdout[-200:] if len(stdout) > 200 else stdout
        detail = f"review engine exited {rc}: {tail}"
    else:
        detail = "review failed without output"
    rule_id = f"review.{step_id}.engine_error"
    return Violation(
        rule_id=rule_id,
        severity="fail",
        message=detail,
        location=None,
        auto_fixable=False,
        fix_hint=detail,
    )


def build_review_gate(ctx: GateBuildContext) -> ReviewGate:
    if ctx.worktree_path is None:
        raise GateBuildError("gate 'review' requires worktree_path but context has none")
    if not ctx.step_id:
        raise GateBuildError("gate 'review' requires step_id in GateBuildContext")
    step = get_config().steps.get(ctx.step_id)
    if step is None or step.review is None:
        raise GateBuildError(
            f"steps.{ctx.step_id}.review is not configured"
        )
    return ReviewGate(
        step.review,
        ctx.step_id,
        ctx.worktree_path,
        ctx.variables,
        tier_cfg=step.tier,
        base_branch=ctx.base_branch,
    )
